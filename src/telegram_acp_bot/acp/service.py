"""AcpAgentService: manages one live ACP agent session per conversation (a Telegram chat or forum topic)."""

from __future__ import annotations

import asyncio
import asyncio.subprocess as aio_subprocess
import base64
import contextlib
import errno
import logging
import mimetypes
import os
import signal
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import cast
from urllib.parse import unquote, urlparse
from uuid import uuid4

from acp import PROTOCOL_VERSION, connect_to_agent, text_block
from acp.core import ClientSideConnection
from acp.schema import (
    AgentCapabilities,
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    HttpMcpServer,
    ImageContentBlock,
    Implementation,
    McpServerStdio,
    PermissionOption,
    PromptResponse,
    RequestPermissionResponse,
    SessionInfo,
    ToolCall,
)

from telegram_acp_bot.acp.bounded_reader import BoundedLineReader
from telegram_acp_bot.acp.client import _AcpClient
from telegram_acp_bot.acp.models import (
    AgentActivityBlock,
    AgentOutputLimitExceededError,
    AgentPromptTimeoutError,
    AgentReply,
    FilePayload,
    ImagePayload,
    PermissionDecisionAction,
    PermissionEventOutput,
    PermissionMode,
    PermissionPolicy,
    PermissionRequest,
    PromptFile,
    PromptImage,
    ResumableSession,
    SessionStatus,
)
from telegram_acp_bot.acp.permissions import is_read_only_tool_call
from telegram_acp_bot.acp.process_info import read_rss_bytes
from telegram_acp_bot.acp.protocols import (
    AcpConnectionFactory,
    AcpHandshakeTimeoutError,
    AcpSpawnFn,
    ProcessLike,
    PromptContentBlock,
    SessionLoadNotSupportedError,
    _package_version,
)
from telegram_acp_bot.acp.session import _LiveSession, _PendingPermission
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.core.session_registry import SessionRegistry
from telegram_acp_bot.core.workspace_roots import is_within_roots, resolve_roots, resolve_within_roots
from telegram_acp_bot.logging_context import bind_log_context, log_text_preview
from telegram_acp_bot.mcp.state import (
    load_last_session_id,
    load_session_chat_map,
    load_session_thread_map,
    save_last_session_id,
    save_prompt_message_id,
    save_session_chat_map,
)

logger = logging.getLogger(__name__)

PROCESS_SHUTDOWN_TIMEOUT_SECONDS = 3
PROMPT_CANCEL_GRACE_SECONDS = 10


def _is_missing_process_error(exc: OSError) -> bool:
    return isinstance(exc, ProcessLookupError) or exc.errno == errno.ESRCH


def _killpg_if_present(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError as exc:
        if not _is_missing_process_error(exc):
            raise


def _terminate_process(process: ProcessLike) -> None:
    try:
        process.terminate()
    except OSError as exc:
        if not _is_missing_process_error(exc):
            raise


def _kill_process(process: ProcessLike) -> None:
    try:
        process.kill()
    except OSError as exc:
        if not _is_missing_process_error(exc):
            raise


def _send_signal_to_process(process: ProcessLike, sig: signal.Signals) -> None:
    sender = getattr(process, "send_signal", None)
    if callable(sender):
        try:
            sender(sig)
        except OSError as exc:
            if not _is_missing_process_error(exc):
                raise
    elif sig == signal.SIGKILL:
        _kill_process(process)
    else:
        _terminate_process(process)


class AcpAgentService:
    """ACP-backed service to manage one running agent session per conversation.

    A conversation is a {py:class}`~telegram_acp_bot.core.conversation.ConversationKey`: a chat, or one forum
    topic of a chat. Every method that takes a `key` acts on that conversation only.

    Concurrency: {py:meth}`new_session`, {py:meth}`load_session` and {py:meth}`stop` (and so
    {py:meth}`clear`) are serialized per conversation by a non-reentrant lock; conversations do not block each
    other. A replacement starts the new agent first and swaps it in only once it is ready, so
    a failed start leaves the previous session untouched. Everything else (`prompt`, `cancel`,
    permission handling, {py:meth}`list_resumable_sessions`) takes no lock and keeps using the
    current live session while a replacement is starting. Nothing running under the lock calls
    back into these methods.
    """

    def __init__(  # noqa: PLR0913
        self,
        registry: SessionRegistry,
        *,
        program: str,
        args: list[str],
        default_permission_mode: PermissionMode = "approve",
        permission_event_output: PermissionEventOutput = "stdout",
        mcp_servers: tuple[McpServerStdio | HttpMcpServer, ...] = (),
        channel_state_file: Path | None = None,
        stdio_limit: int = 8_388_608,
        connect_timeout: float = 30.0,
        prompt_timeout: float | None = None,
        workspace_roots: Iterable[Path] | None = None,
        connector: AcpConnectionFactory | None = None,
        spawner: AcpSpawnFn | None = None,
    ) -> None:
        if stdio_limit <= 0:
            raise ValueError(stdio_limit)
        if connect_timeout <= 0:
            raise ValueError(connect_timeout)
        if prompt_timeout is not None and prompt_timeout <= 0:
            raise ValueError(prompt_timeout)
        self._workspace_roots = None if workspace_roots is None else resolve_roots(workspace_roots)
        if self._workspace_roots is not None and not self._workspace_roots:
            msg = "workspace_roots must not be empty; pass None to disable confinement"
            raise ValueError(msg)
        self._registry = registry
        self._program = program
        self._args = args
        self._default_permission_mode = default_permission_mode
        self._permission_event_output = permission_event_output
        self._mcp_servers = mcp_servers
        self._channel_state_file = channel_state_file
        self._stdio_limit = stdio_limit
        self._connect_timeout = connect_timeout
        self._prompt_timeout = prompt_timeout
        self._connector = connector or cast(AcpConnectionFactory, connect_to_agent)
        self._spawner = spawner or cast(AcpSpawnFn, asyncio.create_subprocess_exec)
        self._live_by_key: dict[ConversationKey, _LiveSession] = {}
        self._key_by_session: dict[str, ConversationKey] = {}
        self._pending_permissions: dict[str, _PendingPermission] = {}
        self._permission_prompt_handler: Callable[[PermissionRequest], Awaitable[None]] | None = None
        self._activity_event_handler: Callable[[ConversationKey, AgentActivityBlock], Awaitable[None]] | None = None
        self._channel_state_lock = asyncio.Lock()
        self._key_locks: defaultdict[ConversationKey, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def new_session(self, *, key: ConversationKey, workspace: Path) -> str:
        workspace = self._normalize_workspace(workspace)
        with bind_log_context(key=key):
            logger.info("Starting ACP session for key=%s workspace=%s", key, workspace)
        workspace = self._ensure_workspace_dir(workspace)

        async with self._key_locks[key]:
            process, connection, client, output_reader, capabilities = await self._start_initialized_connection(key=key)
            async with self._shutdown_on_error(process, connection):
                logger.debug("Requesting ACP new_session for key=%s", key)
                session = await asyncio.wait_for(
                    connection.new_session(cwd=str(workspace), mcp_servers=list(self._mcp_servers)),
                    timeout=self._connect_timeout,
                )
                previous = await self._install_session(
                    key=key,
                    live=self._build_live_session(
                        session_id=session.session_id,
                        workspace=workspace,
                        process=process,
                        connection=connection,
                        client=client,
                        output_reader=output_reader,
                        capabilities=capabilities,
                    ),
                )
            if previous is not None:
                await self._retire_session(previous, replaced_by=session.session_id)
        with bind_log_context(key=key, session_id=session.session_id):
            logger.info("ACP session started for key=%s session_id=%s", key, session.session_id)
        return session.session_id

    async def load_session(self, *, key: ConversationKey, session_id: str, workspace: Path) -> str:
        workspace = self._normalize_workspace(workspace)
        with bind_log_context(key=key, session_id=session_id):
            logger.info("Loading ACP session for key=%s session_id=%s workspace=%s", key, session_id, workspace)
        workspace = self._ensure_workspace_dir(workspace)

        async with self._key_locks[key]:
            process, connection, client, output_reader, capabilities = await self._start_initialized_connection(key=key)
            async with self._shutdown_on_error(process, connection):
                if not self._supports_load_session(capabilities):
                    raise SessionLoadNotSupportedError()
                await asyncio.wait_for(
                    connection.load_session(
                        cwd=str(workspace),
                        session_id=session_id,
                        mcp_servers=list(self._mcp_servers),
                    ),
                    timeout=self._connect_timeout,
                )
                previous = await self._install_session(
                    key=key,
                    live=self._build_live_session(
                        session_id=session_id,
                        workspace=workspace,
                        process=process,
                        connection=connection,
                        client=client,
                        output_reader=output_reader,
                        capabilities=capabilities,
                    ),
                )
            if previous is not None:
                await self._retire_session(previous, replaced_by=session_id)
        with bind_log_context(key=key, session_id=session_id):
            logger.info("ACP session loaded for key=%s session_id=%s", key, session_id)
        return session_id

    async def list_resumable_sessions(
        self,
        *,
        key: ConversationKey,
        workspace: Path | None = None,
    ) -> tuple[ResumableSession, ...] | None:
        normalized_workspace = None if workspace is None else self._normalize_workspace(workspace)
        live = self._live_by_key.get(key)
        if live is not None:
            if not live.supports_session_list:
                return None
            return await self._list_sessions_from_connection(
                connection=live.connection,
                workspace=normalized_workspace,
            )

        process, connection, _client, _reader, capabilities = await self._start_initialized_connection(key=key)
        try:
            if not self._supports_session_list(capabilities):
                return None
            return await self._list_sessions_from_connection(connection=connection, workspace=normalized_workspace)
        finally:
            await self._shutdown(process, connection)

    async def prompt(
        self,
        *,
        key: ConversationKey,
        text: str,
        images: tuple[PromptImage, ...] = (),
        files: tuple[PromptFile, ...] = (),
    ) -> AgentReply | None:
        live = self._live_by_key.get(key)
        if live is None:
            with bind_log_context(key=key):
                logger.warning("Prompt ignored because no live session exists for key=%s", key)
            return None

        with bind_log_context(key=key, session_id=live.acp_session_id):
            logger.info("Prompt to ACP: %s", log_text_preview(text))
            async with live.prompt_lock:
                if live.next_prompt_auto_approve:
                    live.active_prompt_auto_approve = True
                    live.next_prompt_auto_approve = False
                live.client.start_capture(live.acp_session_id)
                prompt_blocks: list[PromptContentBlock] = []
                if text:
                    prompt_blocks.append(text_block(text))
                prompt_blocks.extend(
                    [
                        ImageContentBlock(data=image.data_base64, mime_type=image.mime_type, type="image")
                        for image in images
                    ]
                )
                for file in files:
                    if file.text_content is not None:
                        text_payload = f"File: {file.name}\n\n{file.text_content}"
                        prompt_blocks.append(text_block(text_payload))
                        continue
                    if file.data_base64 is not None:
                        prompt_blocks.append(
                            text_block(f"Binary file attached: {file.name} ({file.mime_type or 'unknown'})")
                        )

                try:
                    try:
                        await self._await_prompt(key=key, live=live, prompt_blocks=prompt_blocks)
                    except AgentPromptTimeoutError:
                        raise
                    except Exception as exc:
                        if live.output_reader is not None and live.output_reader.overflowed:
                            raise AgentOutputLimitExceededError from exc
                        raise
                    response = await live.client.finish_capture(live.acp_session_id)
                    response = self._resolve_file_uri_resources(response=response, workspace=live.workspace)
                    logger.debug("Reply from ACP: %s", log_text_preview(response.text))
                    return AgentReply(
                        text=response.text,
                        images=response.images,
                        files=response.files,
                    )
                finally:
                    live.active_prompt_auto_approve = False

    def get_workspace(self, *, key: ConversationKey) -> Path | None:
        session = self._registry.get(key)
        return None if session is None else session.workspace

    def get_active_session_context(self, *, key: ConversationKey) -> tuple[str, Path] | None:
        session = self._registry.get(key)
        if session is None:
            return None
        return session.session_id, session.workspace

    def supports_session_loading(self, *, key: ConversationKey) -> bool | None:
        live = self._live_by_key.get(key)
        if live is None:
            return None
        return live.supports_load_session

    async def abort(self, *, key: ConversationKey, sig: signal.Signals = signal.SIGINT) -> bool:
        live = self._live_by_key.get(key)
        if live is None:
            return False

        self._signal_group(live.process, sig=sig)
        self._cancel_pending_permissions(key)
        with contextlib.suppress(Exception):
            await self._send_cancel(live)
        return True

    async def cancel(self, *, key: ConversationKey) -> bool:
        live = self._live_by_key.get(key)
        if live is None:
            return False

        self._cancel_pending_permissions(key)
        await self._send_cancel(live)
        return True

    @staticmethod
    async def _send_cancel(live: _LiveSession) -> None:
        await live.connection.cancel(session_id=live.acp_session_id)

    async def stop(self, *, key: ConversationKey) -> bool:
        async with self._key_locks[key]:
            live = self._live_by_key.get(key)
            if live is None:
                return False
            await self._discard_live(key, live)
            return True

    async def _discard_live(self, key: ConversationKey, live: _LiveSession) -> None:
        """Forget `live` as the conversation's session and stop its agent. Call with the key lock held."""
        self._live_by_key.pop(key, None)
        self._cancel_pending_permissions(key)
        self._registry.clear(key)
        self._key_by_session.pop(live.acp_session_id, None)
        await self._shutdown(live.process, live.connection)
        await self._drop_channel_session_mapping(session_id=live.acp_session_id)

    async def _await_prompt(
        self,
        *,
        key: ConversationKey,
        live: _LiveSession,
        prompt_blocks: list[PromptContentBlock],
    ) -> None:
        """Run `session/prompt`; with a prompt timeout, give up once the agent has been silent for that long.

        The timeout is an *inactivity* timeout: every `session/update` restarts it, and it does not run
        while a permission request waits for the user (see `_AcpClient.idle_seconds`). On expiry the prompt
        is cancelled with `session/cancel`. An agent that then completes the prompt (ACP asks for
        `stopReason: cancelled`) keeps its session; one that does not within
        `PROMPT_CANCEL_GRACE_SECONDS` is considered hung and is shut down, which also releases
        `prompt_lock`. Either way {py:class}`~telegram_acp_bot.acp.models.AgentPromptTimeoutError` is raised.
        """
        timeout = self._prompt_timeout
        if timeout is None:
            await live.connection.prompt(session_id=live.acp_session_id, prompt=prompt_blocks)
            return
        task = asyncio.ensure_future(live.connection.prompt(session_id=live.acp_session_id, prompt=prompt_blocks))
        try:
            delay = timeout
            while True:
                done, _ = await asyncio.wait({task}, timeout=delay)
                if done:
                    await task
                    return
                delay = timeout - live.client.idle_seconds(live.acp_session_id)
                if delay <= 0:
                    break
            with bind_log_context(key=key, session_id=live.acp_session_id):
                logger.warning("Prompt timed out after %gs without agent activity; cancelling", timeout)
            self._cancel_pending_permissions(key)
            if not await self._cancel_and_wait(live, task):
                await self._discard_hung_session(key, live)
                raise AgentPromptTimeoutError(timeout, session_stopped=True)
            raise AgentPromptTimeoutError(timeout, session_stopped=self._live_by_key.get(key) is not live)
        finally:
            if not task.done():
                task.cancel()
            if task.done() and not task.cancelled():
                task.exception()

    async def _cancel_and_wait(self, live: _LiveSession, task: asyncio.Future[PromptResponse]) -> bool:
        """Send `session/cancel` and wait up to the grace period for the prompt to end; tell whether it did."""
        try:
            async with asyncio.timeout(PROMPT_CANCEL_GRACE_SECONDS):
                with contextlib.suppress(Exception):
                    await self._send_cancel(live)
                await asyncio.wait({task})
        except TimeoutError:
            return False
        return True

    async def _discard_hung_session(self, key: ConversationKey, live: _LiveSession) -> None:
        """Stop the agent that ignored `session/cancel`, unless the session was replaced or stopped meanwhile."""
        with bind_log_context(key=key, session_id=live.acp_session_id):
            logger.error("Agent ignored cancellation for %ss; stopping its session", PROMPT_CANCEL_GRACE_SECONDS)
        async with self._key_locks[key]:
            if self._live_by_key.get(key) is live:
                await self._discard_live(key, live)

    async def clear(self, *, key: ConversationKey) -> bool:
        async with self._key_locks[key]:
            live = self._live_by_key.get(key)
            if live is None:
                return False
            workspace = live.workspace
            permission_mode = live.permission_mode

            process, connection, client, output_reader, capabilities = await self._start_initialized_connection(key=key)
            async with self._shutdown_on_error(process, connection):
                logger.debug("Requesting ACP new_session to clear context for key=%s", key)
                session = await asyncio.wait_for(
                    connection.new_session(cwd=str(workspace), mcp_servers=list(self._mcp_servers)),
                    timeout=self._connect_timeout,
                )
                new_live = self._build_live_session(
                    session_id=session.session_id,
                    workspace=workspace,
                    process=process,
                    connection=connection,
                    client=client,
                    output_reader=output_reader,
                    capabilities=capabilities,
                )
                new_live.permission_mode = permission_mode
                previous = await self._install_session(key=key, live=new_live)
            if previous is not None:
                await self._retire_session(previous, replaced_by=session.session_id)
        with bind_log_context(key=key, session_id=session.session_id):
            logger.info("ACP context cleared for key=%s session_id=%s", key, session.session_id)
        return True

    async def reset(self, *, key: ConversationKey) -> bool:
        return await self.clear(key=key)

    def get_session_status(self, *, key: ConversationKey) -> SessionStatus | None:
        """Return a runtime snapshot of the conversation's live session, or `None` without one."""
        live = self._live_by_key.get(key)
        if live is None:
            return None
        pid: int | None = getattr(live.process, "pid", None)
        return SessionStatus(
            session_id=live.acp_session_id,
            workspace=live.workspace,
            permission_mode=live.permission_mode,
            prompt_running=live.prompt_lock.locked(),
            pending_permission_requests=sum(1 for pending in self._pending_permissions.values() if pending.key == key),
            prompt_timeout_seconds=self._prompt_timeout,
            agent_program=Path(self._program).name,
            agent_pid=pid,
            uptime_seconds=time.monotonic() - live.started_at,
            rss_bytes=read_rss_bytes(pid),
        )

    def get_permission_policy(self, *, key: ConversationKey) -> PermissionPolicy | None:
        live = self._live_by_key.get(key)
        if live is None:
            return None
        return PermissionPolicy(
            session_mode=live.permission_mode,
            next_prompt_auto_approve=live.next_prompt_auto_approve,
        )

    async def set_session_permission_mode(self, *, key: ConversationKey, mode: PermissionMode) -> bool:
        live = self._live_by_key.get(key)
        if live is None:
            return False
        live.permission_mode = mode
        return True

    async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool) -> bool:
        live = self._live_by_key.get(key)
        if live is None:
            return False
        live.next_prompt_auto_approve = enabled
        return True

    def set_permission_request_handler(
        self,
        handler: Callable[[PermissionRequest], Awaitable[None]] | None,
    ) -> None:
        self._permission_prompt_handler = handler

    def set_activity_event_handler(
        self,
        handler: Callable[[ConversationKey, AgentActivityBlock], Awaitable[None]] | None,
    ) -> None:
        self._activity_event_handler = handler

    async def respond_permission_request(
        self,
        *,
        key: ConversationKey,
        request_id: str,
        action: PermissionDecisionAction,
    ) -> bool:
        pending = self._pending_permissions.get(request_id)
        if pending is None or pending.key != key or pending.future.done():
            with bind_log_context(key=key):
                logger.warning(
                    "Permission response ignored: request_id=%s key=%s pending=%s",
                    request_id,
                    key,
                    pending is not None,
                )
            return False

        with bind_log_context(key=key, session_id=pending.acp_session_id):
            logger.info("Permission response received: request_id=%s action=%s", request_id, action)
        available_actions = self._available_actions(pending.options)
        if action not in available_actions:
            with bind_log_context(key=key, session_id=pending.acp_session_id):
                logger.warning(
                    "Permission response rejected: unavailable action request_id=%s key=%s action=%s available=%s",
                    request_id,
                    key,
                    action,
                    ",".join(available_actions),
                )
            return False

        response = self._build_permission_response(
            options=pending.options,
            action=action,
        )
        if action == "always":
            live = self._live_by_key.get(key)
            if live is not None:
                live.permission_mode = "approve"
        with bind_log_context(key=key, session_id=pending.acp_session_id):
            logger.info("Permission response accepted: request_id=%s key=%s action=%s", request_id, key, action)
        pending.future.set_result(response)
        return True

    def _build_live_session(  # noqa: PLR0913
        self,
        *,
        session_id: str,
        workspace: Path,
        process: ProcessLike,
        connection: ClientSideConnection,
        client: _AcpClient,
        output_reader: BoundedLineReader,
        capabilities: AgentCapabilities,
    ) -> _LiveSession:
        return _LiveSession(
            acp_session_id=session_id,
            workspace=workspace,
            process=process,
            connection=connection,
            client=client,
            output_reader=output_reader,
            supports_load_session=self._supports_load_session(capabilities),
            supports_session_list=self._supports_session_list(capabilities),
            permission_mode=self._default_permission_mode,
        )

    async def _install_session(self, *, key: ConversationKey, live: _LiveSession) -> _LiveSession | None:
        """Make `live` the chat's session and return the session it replaced, if any.

        The state file is written first, because that can fail. Everything after it is
        synchronous, so no other task observes a half-swapped registry, and the replaced
        session's pending permission prompts are cancelled in the same step: its buttons stop
        working at the moment the new session becomes current. The caller must shut the
        returned session down with {py:meth}`_retire_session`, outside of any error handling
        for the new agent.
        """
        await self._save_channel_session_mapping(key=key, session_id=live.acp_session_id)
        previous = self._live_by_key.get(key)
        self._registry.create_or_replace(key=key, workspace=live.workspace, session_id=live.acp_session_id)
        self._live_by_key[key] = live
        if previous is not None:
            self._key_by_session.pop(previous.acp_session_id, None)
        self._key_by_session[live.acp_session_id] = key
        self._cancel_pending_permissions(key)
        return previous

    async def _retire_session(self, previous: _LiveSession, *, replaced_by: str) -> None:
        """Shut down a replaced session; failures are logged, never raised (the replacement is live).

        An in-flight prompt on the replaced session is not awaited: closing its connection makes
        that prompt fail. The state file mapping is kept when the replacement reuses the same
        ACP session id.
        """
        try:
            await self._shutdown(previous.process, previous.connection)
        except Exception:
            logger.exception("Failed to shut down replaced ACP session %s", previous.acp_session_id)
        if previous.acp_session_id == replaced_by:
            return
        try:
            await self._drop_channel_session_mapping(session_id=previous.acp_session_id)
        except Exception:
            logger.exception("Failed to drop state of replaced ACP session %s", previous.acp_session_id)

    def _cancel_pending_permissions(self, key: ConversationKey) -> None:
        """Resolve every pending permission prompt of the chat as cancelled and forget it."""
        stale = [request_id for request_id, pending in self._pending_permissions.items() if pending.key == key]
        for request_id in stale:
            pending = self._pending_permissions.pop(request_id)
            if not pending.future.done():
                pending.future.set_result(RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled")))

    @contextlib.asynccontextmanager
    async def _shutdown_on_error(
        self,
        process: ProcessLike,
        connection: ClientSideConnection | None = None,
    ) -> AsyncGenerator[None]:
        """Tear down the agent if the wrapped startup step fails, then re-raise.

        Timeouts become {py:class}`AcpHandshakeTimeoutError`; any other failure (including
        cancellation) propagates unchanged after cleanup.
        """
        try:
            yield
        except TimeoutError as exc:
            await self._shutdown(process, connection)
            raise AcpHandshakeTimeoutError(self._connect_timeout) from exc
        except BaseException:
            await self._shutdown(process, connection)
            raise

    async def _shutdown(self, process: ProcessLike, connection: ClientSideConnection | None = None) -> None:
        """Close the ACP connection and stop the agent's whole process group.

        The agent is spawned with `start_new_session=True`, so its process group id equals its pid.
        The group is signalled even when the leader is already gone, because children (MCP servers)
        can outlive it. Termination always ends with SIGKILL for the group.

        PID reuse: the kernel never hands out a pid that is still used as a process group id, so
        while any child survives, `killpg(pid)` can only hit our own group. If the group is empty
        and the leader was reaped, `killpg` normally fails with `ESRCH`; the residual risk is an
        unrelated process that reused the pid *and* became a group leader. It is limited to
        agents that died on their own earlier, since the SIGKILL below follows the leader's reaping
        by milliseconds.
        """
        if connection is not None:
            await self._close_connection(connection)

        if process.returncode is None:
            self._signal_group(process, force=False)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=PROCESS_SHUTDOWN_TIMEOUT_SECONDS)

        self._signal_group(process, force=True)
        if process.returncode is not None:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=PROCESS_SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning(
                "ACP process did not exit after SIGKILL fallback within %ss: pid=%s",
                PROCESS_SHUTDOWN_TIMEOUT_SECONDS,
                getattr(process, "pid", None),
            )

    @staticmethod
    async def _close_connection(connection: ClientSideConnection) -> None:
        try:
            await asyncio.wait_for(connection.close(), timeout=PROCESS_SHUTDOWN_TIMEOUT_SECONDS)
        except Exception:
            logger.debug("Ignoring error while closing ACP connection", exc_info=True)

    @staticmethod
    def _signal_group(
        process: ProcessLike,
        *,
        force: bool = False,
        sig: signal.Signals = signal.SIGTERM,
    ) -> None:
        """Send signal (SIGTERM or `sig`, or SIGKILL if `force`) to the agent's process group.

        Falls back to signalling only the process when the group cannot be signalled
        (or on platforms without process groups).
        """
        target_sig = signal.SIGKILL if force else sig
        pid: int | None = getattr(process, "pid", None)
        if hasattr(os, "killpg") and pid is not None:
            try:
                _killpg_if_present(pid, target_sig)
            except OSError:
                if process.returncode is not None:
                    logger.warning("Could not signal ACP process group: pid=%s force=%s", pid, force, exc_info=True)
                    return
            else:
                return
        if process.returncode is not None:
            return
        if force or target_sig == signal.SIGKILL:
            _kill_process(process)
        elif target_sig == signal.SIGTERM:
            _terminate_process(process)
        else:
            _send_signal_to_process(process, target_sig)

    async def _start_initialized_connection(
        self,
        *,
        key: ConversationKey,
    ) -> tuple[ProcessLike, ClientSideConnection, _AcpClient, BoundedLineReader, AgentCapabilities]:
        process = await self._spawner(
            self._program,
            *self._args,
            stdin=aio_subprocess.PIPE,
            stdout=aio_subprocess.PIPE,
            limit=self._stdio_limit,
            start_new_session=True,
        )
        with bind_log_context(key=key):
            logger.debug("Spawned ACP process for key=%s pid=%s", key, getattr(process, "pid", "unknown"))
        async with self._shutdown_on_error(process):
            if process.stdin is None or process.stdout is None:
                raise RuntimeError
            client = _AcpClient(
                permission_decider=self._decide_permission,
                event_reporter=self._report_permission_event,
                activity_reporter=self._forward_activity_event,
            )
            output_reader = BoundedLineReader(process.stdout, self._stdio_limit)
            connection = self._connector(client, process.stdin, output_reader)
        async with self._shutdown_on_error(process, connection):
            with bind_log_context(key=key):
                logger.debug("Initializing ACP connection for key=%s", key)
            initialized = await asyncio.wait_for(
                connection.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(),
                    client_info=Implementation(
                        name="telegram-acp-bot",
                        title="Telegram ACP Bot",
                        version=_package_version(),
                    ),
                ),
                timeout=self._connect_timeout,
            )
        capabilities = (
            initialized.agent_capabilities
            if initialized is not None and hasattr(initialized, "agent_capabilities")
            else AgentCapabilities()
        )
        return process, connection, client, output_reader, capabilities

    async def _list_sessions_from_connection(
        self,
        *,
        connection: ClientSideConnection,
        workspace: Path | None,
    ) -> tuple[ResumableSession, ...]:
        cursor: str | None = None
        sessions: list[SessionInfo] = []
        for _ in range(5):
            result = await asyncio.wait_for(
                connection.list_sessions(cursor=cursor, cwd=None if workspace is None else str(workspace)),
                timeout=self._connect_timeout,
            )
            sessions.extend(result.sessions or [])
            cursor = result.next_cursor
            if cursor is None:
                break
        normalized_target = self._resolved_workspace_or_none(workspace)
        mapped: list[ResumableSession] = []
        for info in sessions:
            item_workspace = self._workspace_from_session_cwd(info.cwd)
            if not self._is_allowed_workspace(item_workspace):
                continue
            if normalized_target is not None and item_workspace != normalized_target:
                continue
            mapped.append(
                ResumableSession(
                    session_id=info.session_id,
                    workspace=item_workspace,
                    title=(info.title or "").strip() or "(untitled session)",
                    updated_at=info.updated_at or "",
                )
            )
        mapped.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(mapped)

    @staticmethod
    def _supports_load_session(capabilities: AgentCapabilities) -> bool:
        # Some agents expose capabilities with partial/empty values; treat
        # explicit False as unsupported and probe otherwise.
        return capabilities.load_session is not False

    @staticmethod
    def _supports_session_list(capabilities: AgentCapabilities) -> bool:
        session_capabilities = capabilities.session_capabilities
        if session_capabilities is None:
            return False
        # Some agents expose `session_capabilities.list` as null/empty metadata
        # while still implementing `session/list`.
        return session_capabilities.list is not False

    def _normalize_workspace(self, workspace: Path) -> Path:
        """Resolve *workspace* and refuse it when it is outside the configured workspace roots."""
        if self._workspace_roots is None:
            return workspace.expanduser().resolve()
        return resolve_within_roots(workspace, self._workspace_roots)

    def _ensure_workspace_dir(self, workspace: Path) -> Path:
        """Create the already-validated *workspace* and validate it once more.

        The directory is created through its resolved path and re-resolved afterwards, so a
        symlink swapped in between the check and `mkdir` cannot lead outside the roots.
        """
        if workspace.exists() and not workspace.is_dir():
            raise ValueError(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        return self._normalize_workspace(workspace)

    def _is_allowed_workspace(self, workspace: Path) -> bool:
        return self._workspace_roots is None or is_within_roots(workspace, self._workspace_roots)

    @staticmethod
    def _resolved_workspace_or_none(workspace: Path | None) -> Path | None:
        return None if workspace is None else workspace.resolve()

    @staticmethod
    def _workspace_from_session_cwd(cwd: str | None) -> Path:
        raw_cwd = cwd or "."
        return Path(raw_cwd).expanduser().resolve()

    async def _decide_permission(
        self,
        session_id: str,
        options: list[PermissionOption],
        tool_call: ToolCall,
    ) -> RequestPermissionResponse:
        if not options:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

        for key, live in self._live_by_key.items():
            if live.acp_session_id != session_id:
                continue
            auto_approved = live.permission_mode == "approve" or live.active_prompt_auto_approve
            if live.permission_mode == "deny" and not auto_approved:
                return self._build_permission_response(options=tuple(options), action="deny")
            if auto_approved or is_read_only_tool_call(tool_call):
                auto_action = self._auto_approve_action(tuple(options))
                return self._build_permission_response(options=tuple(options), action=auto_action)

            request_id = uuid4().hex[:12]
            future: asyncio.Future[RequestPermissionResponse] = asyncio.get_running_loop().create_future()
            pending = _PendingPermission(
                request_id=request_id,
                key=key,
                acp_session_id=session_id,
                tool_title=tool_call.title,
                tool_call_id=tool_call.tool_call_id,
                options=tuple(options),
                future=future,
            )
            self._pending_permissions[request_id] = pending
            if self._permission_prompt_handler is None:
                self._pending_permissions.pop(request_id, None)
                return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
            request = PermissionRequest(
                key=pending.key,
                request_id=request_id,
                tool_title=pending.tool_title,
                tool_call_id=pending.tool_call_id,
                available_actions=self._available_actions(options=pending.options),
            )
            try:
                await self._permission_prompt_handler(request)
                response = await asyncio.wait_for(future, timeout=300)
            except TimeoutError:
                response = RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
            except Exception:
                with bind_log_context(key=key, session_id=session_id):
                    logger.warning("Failed to deliver permission prompt: request_id=%s", request_id, exc_info=True)
                response = RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
            finally:
                self._pending_permissions.pop(request_id, None)
            return response

        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    @staticmethod
    def _available_actions(options: tuple[PermissionOption, ...]) -> tuple[PermissionDecisionAction, ...]:
        kinds = {option.kind for option in options}
        actions: list[PermissionDecisionAction] = []
        if "allow_always" in kinds:
            actions.append("always")
        if "allow_once" in kinds:
            actions.append("once")
        actions.append("deny")
        return tuple(actions)

    @staticmethod
    def _build_permission_response(
        *,
        options: tuple[PermissionOption, ...],
        action: PermissionDecisionAction,
    ) -> RequestPermissionResponse:
        if action == "deny":
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

        target_kind = "allow_always" if action == "always" else "allow_once"
        for option in options:
            if option.kind == target_kind:
                return RequestPermissionResponse(outcome=AllowedOutcome(option_id=option.option_id, outcome="selected"))
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    @staticmethod
    def _auto_approve_action(options: tuple[PermissionOption, ...]) -> PermissionDecisionAction:
        kinds = {option.kind for option in options}
        if "allow_once" in kinds:
            return "once"
        if "allow_always" in kinds:
            return "always"
        return "deny"

    def _report_permission_event(self, session_id: str, event: str) -> None:
        if self._permission_event_output != "stdout":
            return
        key = self._key_for_session(session_id)
        with bind_log_context(
            key=key,
            session_id=session_id,
        ):
            logger.info("ACP permission event: %s", event)

    async def _forward_activity_event(self, session_id: str, block: AgentActivityBlock) -> None:
        handler = self._activity_event_handler
        if handler is None:
            return
        key = self._key_for_session(session_id)
        if key is None:
            return
        await handler(key, block)

    def _key_for_session(self, session_id: str) -> ConversationKey | None:
        return self._key_by_session.get(session_id)

    def _resolve_file_uri_resources(self, *, response: AgentReply, workspace: Path) -> AgentReply:
        """Resolve `file://` resources from ACP into binary payloads for Telegram delivery."""
        images = list(response.images)
        files: list[FilePayload] = []
        warnings: list[str] = []
        workspace_root = workspace.resolve()

        for payload in response.files:
            if payload.data_base64 is not None or payload.text_content is None:
                files.append(payload)
                continue
            if not payload.text_content.startswith("file://"):
                files.append(payload)
                continue

            resolved_path, warning = self._resolve_local_file_uri(payload.text_content, workspace_root)
            if warning is not None:
                warnings.append(f"{payload.name}: {warning}")
                continue

            assert resolved_path is not None
            try:
                raw = resolved_path.read_bytes()
            except OSError as exc:
                warnings.append(f"{payload.name}: unreadable file ({exc})")
                continue

            mime_type = payload.mime_type or mimetypes.guess_type(resolved_path.name)[0] or "application/octet-stream"
            if mime_type.startswith("image/"):
                images.append(ImagePayload(data_base64=base64.b64encode(raw).decode("ascii"), mime_type=mime_type))
                continue

            files.append(
                FilePayload(
                    name=payload.name or resolved_path.name,
                    mime_type=mime_type,
                    data_base64=base64.b64encode(raw).decode("ascii"),
                )
            )

        text = response.text
        if warnings:
            warning_text = "\n".join(f"Attachment warning: {warning}" for warning in warnings)
            text = f"{text}\n{warning_text}".strip() if text else warning_text

        return AgentReply(
            text=text,
            activity_blocks=response.activity_blocks,
            images=tuple(images),
            files=tuple(files),
        )

    async def _save_channel_session_mapping(self, *, key: ConversationKey, session_id: str) -> None:
        if self._channel_state_file is None:
            return
        async with self._channel_state_lock:
            await asyncio.to_thread(self._write_channel_session_mapping, key=key, session_id=session_id)

    async def _drop_channel_session_mapping(self, *, session_id: str) -> None:
        if self._channel_state_file is None:
            return
        async with self._channel_state_lock:
            await asyncio.to_thread(self._remove_channel_session_mapping, session_id=session_id)

    async def _set_last_channel_session(self, *, session_id: str) -> None:
        if self._channel_state_file is None:
            return
        async with self._channel_state_lock:
            await asyncio.to_thread(save_last_session_id, self._channel_state_file, session_id)

    async def set_prompt_message_context(self, *, session_id: str, message_id: int | None) -> None:
        """Persist the active Telegram prompt message id for the current turn."""

        if self._channel_state_file is None:
            return
        async with self._channel_state_lock:
            await asyncio.to_thread(save_prompt_message_id, self._channel_state_file, session_id, message_id)

    def _write_channel_session_mapping(self, *, key: ConversationKey, session_id: str) -> None:
        assert self._channel_state_file is not None
        mapping = load_session_chat_map(self._channel_state_file)
        threads = load_session_thread_map(self._channel_state_file)
        mapping[session_id] = key.chat_id
        if key.thread_id is None:
            threads.pop(session_id, None)
        else:
            threads[session_id] = key.thread_id
        save_session_chat_map(self._channel_state_file, mapping, threads)
        save_last_session_id(self._channel_state_file, session_id)

    def _remove_channel_session_mapping(self, *, session_id: str) -> None:
        assert self._channel_state_file is not None
        mapping = load_session_chat_map(self._channel_state_file)
        if session_id not in mapping:
            return
        mapping.pop(session_id, None)
        save_session_chat_map(self._channel_state_file, mapping)
        save_prompt_message_id(self._channel_state_file, session_id, None)
        if load_last_session_id(self._channel_state_file) == session_id:
            save_last_session_id(self._channel_state_file, None)

    @staticmethod
    def _resolve_local_file_uri(uri: str, workspace_root: Path) -> tuple[Path | None, str | None]:
        parsed = urlparse(uri)
        warning: str | None = None
        resolved_path: Path | None = None

        if parsed.scheme != "file":
            warning = f"unsupported URI scheme `{parsed.scheme}`"
        elif parsed.netloc not in {"", "localhost"}:
            warning = f"unsupported file URI host `{parsed.netloc}`"
        else:
            decoded_path = unquote(parsed.path)
            if not decoded_path:
                warning = "empty file URI path"
            else:
                try:
                    resolved = Path(decoded_path).resolve(strict=True)
                except FileNotFoundError:
                    warning = "file not found"
                except OSError as exc:
                    warning = f"invalid file path ({exc})"
                else:
                    if not resolved.is_file():
                        warning = "path is not a file"
                    else:
                        try:
                            resolved.relative_to(workspace_root)
                        except ValueError:
                            warning = "path is outside active workspace"
                        else:
                            resolved_path = resolved

        return resolved_path, warning
