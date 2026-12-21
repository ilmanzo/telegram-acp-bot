"""TelegramBridge: Telegram command and message dispatch for the ACP bot."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlparse
from uuid import uuid4

import dateparser
import httpx
from acp import RequestError
from telegram import (
    Bot,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telegram_acp_bot.acp.models import (
    ActivityMode,
    AgentActivityBlock,
    AgentOutputLimitExceededError,
    AgentPromptTimeoutError,
    AgentReply,
    PermissionDecisionAction,
    PermissionMode,
    PermissionRequest,
    PromptFile,
    PromptImage,
    ResumableSession,
    SessionStatus,
)
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.logging_context import bind_log_context, log_text_preview
from telegram_acp_bot.mcp.state import load_and_clear_quick_replies
from telegram_acp_bot.scheduled_tasks import (
    ScheduledTask,
    ScheduledTaskDeferredError,
    ScheduledTaskExecutionError,
    ScheduledTaskRejectedError,
    ScheduledTaskStore,
)
from telegram_acp_bot.scheduled_tasks.store import ensure_run_at_not_in_past, parse_utc_timestamp, utc_now
from telegram_acp_bot.telegram.activity import (
    _ActivityModeHandler,
    _CompactActivityModeHandler,
    _NormalActivityModeHandler,
    _VerboseActivityModeHandler,
)
from telegram_acp_bot.telegram.config import BotConfig
from telegram_acp_bot.telegram.constants import (
    ACTIVITY_MODE_CHOICES,
    ACTIVITY_MODE_HELP,
    BUSY_CALLBACK_PARTS,
    BUSY_CALLBACK_PREFIX,
    BUSY_NOT_QUEUED_TEXT,
    BUSY_QUEUED_TEXT,
    BUSY_SENT_TEXT,
    BUSY_STILL_QUEUED_TEXT,
    CALLBACK_DATA_PARTS,
    KIND_LABELS,
    MAX_RESTART_ARGS,
    MAX_RESUME_ARGS,
    PERMISSION_CALLBACK_PARTS,
    PERMISSION_CALLBACK_PREFIX,
    QR_GRID_COLUMNS,
    REPLY_LABEL,
    RESUME_CALLBACK_PARTS,
    RESUME_CALLBACK_PREFIX,
    RESUME_EXPIRED_TEXT,
    RESUME_INVALID_TEXT,
    RESUME_KEYBOARD_MAX_ROWS,
    SCHEDULE_COMMAND_USAGE,
    SCHEDULED_CALLBACK_PARTS,
    SCHEDULED_CALLBACK_PREFIX,
    SCHEDULED_KEYBOARD_MAX_ROWS,
    SEARCH_LABEL_NEUTRAL,
    SEARCH_LABEL_WEB,
    WS_GRID_COLUMNS,
)
from telegram_acp_bot.telegram.models import (
    AgentService,
    ChatRequiredError,
    _PendingPrompt,
    _PendingResumeChoices,
    _PromptInput,
    _RestartArgs,
    _ResumeArgs,
)
from telegram_acp_bot.telegram.prompt_queue import PromptQueue
from telegram_acp_bot.telegram.sender import Sender, SendTarget

logger = logging.getLogger(__name__)

# Only fresh messages are handled: editing a command or message must not run it again.
MESSAGE_FILTER = filters.UpdateType.MESSAGE
APP_NOT_RUNNING_ERROR = "application is not running"
SCHEDULED_CHAT_BUSY_ERROR = "chat is busy"
SCHEDULED_PROMPT_TRY_LOCK_TIMEOUT_SECONDS = 1e-9
# `mimetypes.guess_extension("image/jpeg")` is ".jpe" on some platforms and Python versions.
_IMAGE_EXTENSION_OVERRIDES = {"image/jpeg": "jpg"}
SCHEDULED_MISSING_ANCHOR_ERROR = "scheduled task is missing an anchor message"
SCHEDULED_TASK_PREVIEW_MAX_CHARS = 72
SCHEDULE_COMMAND_MIN_ARGS = 2
_SCHEDULE_DELAY_RE = re.compile(r"^(\d+)(s|m|h|d)$", re.IGNORECASE)


class TelegramBridge:
    """Telegram command and message handlers for the MVP bot."""

    def __init__(
        self,
        config: BotConfig,
        agent_service: AgentService,
        *,
        scheduled_task_store: ScheduledTaskStore | None = None,
    ) -> None:
        self._config = config
        self._agent_service = agent_service
        self._scheduled_task_store = scheduled_task_store
        self._app: Application | None = None
        self._restart_requested = False
        self._activity_mode_by_key: dict[ConversationKey, ActivityMode] = {}
        self._quick_reply_tokens: dict[str, str] = {}
        self._implicit_start_locks_by_key: dict[ConversationKey, asyncio.Lock] = {}
        self._pending_resume_choices_by_key: dict[ConversationKey, _PendingResumeChoices] = {}
        self._prompt_queue = PromptQueue(run=self._drain_prompt_queue, clear_notice=self._clear_busy_button)
        self._suppressed_activity_keys: set[ConversationKey] = set()
        self._activity_handlers: dict[ActivityMode, _ActivityModeHandler] = {
            "normal": _NormalActivityModeHandler(self),
            "compact": _CompactActivityModeHandler(self),
            "verbose": _VerboseActivityModeHandler(self),
        }
        if hasattr(self._agent_service, "set_permission_request_handler"):
            self._agent_service.set_permission_request_handler(self.on_permission_request)
        if hasattr(self._agent_service, "set_activity_event_handler"):
            self._agent_service.set_activity_event_handler(self.on_activity_event)

    def install(self, app: Application) -> None:
        self._app = app
        app.add_handler(CommandHandler("start", self.start, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("help", self.help, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("new", self.new_session, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("resume", self.resume_session, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("schedule", self.schedule_prompt, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("scheduled", self.scheduled, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("mode", self.mode, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("yolo", self.yolo, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("ws", self.ws, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("git", self.git, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("session", self.session, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("status", self.status, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("abort", self.abort, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("cancel", self.cancel, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("stop", self.stop, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("clear", self.clear, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("reset", self.reset, filters=MESSAGE_FILTER))
        app.add_handler(CommandHandler("restart", self.restart, filters=MESSAGE_FILTER))
        app.add_handler(CallbackQueryHandler(self.on_permission_callback, pattern=r"^perm\|"))
        app.add_handler(CallbackQueryHandler(self.on_resume_callback, pattern=r"^resume\|"))
        app.add_handler(CallbackQueryHandler(self.on_scheduled_callback, pattern=r"^scheduled\|"))
        app.add_handler(CallbackQueryHandler(self.on_busy_callback, pattern=r"^busy\|"))
        app.add_handler(CallbackQueryHandler(self.on_ws_callback, pattern=r"^ws\|"))
        app.add_handler(CallbackQueryHandler(self.on_quick_reply_callback, pattern=r"^qr\|"))
        app.add_handler(CallbackQueryHandler(self.on_abort_callback, pattern=r"^abort\|"))
        app.add_handler(
            MessageHandler(
                (filters.TEXT | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND & MESSAGE_FILTER,
                self.on_message,
            )
        )
        app.add_error_handler(self.on_error)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log errors that escape every handler so they never pass silently."""
        del update
        if isinstance(
            context.error,
            (
                httpx.TimeoutException,
                httpx.NetworkError,
                NetworkError,
                TimedOut,
            ),
        ):
            logger.warning("Telegram network glitch (handled): %s", context.error)
            return
        logger.error("Unhandled error in Telegram handler", exc_info=context.error)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return
        await self._reply(
            update,
            "Send a message to start in the default workspace, or use /new [workspace] or /resume [N|workspace].",
        )

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return
        await self._reply(
            update,
            "Commands: /new [workspace], /resume [N|workspace], /ws [alias], /git [status|diff|log|commit], "
            "/schedule <time> <prompt>, /scheduled, /mode [normal|compact|verbose], /yolo [on|off], "
            "/session, /status, /abort, /cancel, /stop, /clear, /reset, /restart [N [workspace]], /help",
        )

    async def mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return
        key = self._key(update)
        args = self._context_args(context)
        if not args:
            await self._reply(
                update,
                f"Current activity mode: `{self._activity_mode(key=key)}`\nUsage: `/mode {ACTIVITY_MODE_HELP}`",
            )
            return
        if len(args) != 1 or args[0] not in ACTIVITY_MODE_CHOICES:
            await self._reply(update, f"Usage: `/mode {ACTIVITY_MODE_HELP}`")
            return
        mode = cast(ActivityMode, args[0])
        await self._set_activity_mode(key=key, mode=mode)
        await self._reply(update, f"Activity mode set to `{mode}`.")

    async def yolo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return
        key = self._key(update)
        session_status = self._agent_service.get_session_status(key=key)
        args = self._context_args(context)
        if not args:
            if session_status is None:
                await self._reply(update, "No active session. Use /new first.")
                return
            mode = session_status.permission_mode
            status_text = "enabled (auto-approving all tools)" if mode == "approve" else f"disabled (`{mode}` mode)"
            await self._reply(
                update,
                f"YOLO mode is currently {status_text}.\nUsage: `/yolo [on|off]`",
            )
            return
        if len(args) != 1 or args[0].lower() not in ("on", "off"):
            await self._reply(update, "Usage: `/yolo [on|off]`")
            return
        target_mode: PermissionMode = "approve" if args[0].lower() == "on" else "ask"
        updated = await self._agent_service.set_session_permission_mode(key=key, mode=target_mode)
        if not updated:
            await self._reply(update, "No active session to update. Use /new first.")
            return
        if target_mode == "approve":
            await self._reply(update, "YOLO mode enabled (all tool requests will be auto-approved).")
        else:
            await self._reply(
                update,
                "YOLO mode disabled (`ask` mode). "
                "Read-only operations remain auto-approved; destructive operations will require confirmation.",
            )

    async def ws(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return

        key = self._key(update)
        args = self._context_args(context)
        if not args:
            await self._show_workspace_picker(update=update, key=key)
            return

        target = args[0].strip()
        workspace_path = self._config.workspaces.get(target)
        if workspace_path is None:
            workspace_path = self._workspace_from_args([target])

        started = await self._start_session(
            update=update,
            key=key,
            workspace=workspace_path,
            invalid_workspace_label="Invalid workspace",
        )
        if started is None:
            return
        session_id, active_workspace = started
        await self._reply(update, f"Workspace switched to `{active_workspace}` (session `{session_id}`)")

    async def _show_workspace_picker(self, *, update: Update, key: ConversationKey) -> None:
        workspaces = self._config.workspaces
        if not workspaces:
            active = self._agent_service.get_session_status(key=key)
            current = active.workspace if active else self._config.default_workspace
            msg = (
                f"Current workspace: `{current}`\n"
                "No workspace aliases configured. Use `/ws <path>` or configure workspaces."
            )
            await self._reply(update, msg)
            return

        active = self._agent_service.get_session_status(key=key)
        current_path = active.workspace.resolve() if active else None
        buttons: list[list[InlineKeyboardButton]] = []
        row: list[InlineKeyboardButton] = []
        for alias, ws_path in sorted(workspaces.items()):
            is_active = current_path == ws_path.resolve() if current_path else False
            label = f"✓ {alias}" if is_active else alias
            row.append(InlineKeyboardButton(text=label, callback_data=f"ws|{alias}"))
            if len(row) == WS_GRID_COLUMNS:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        current_text = f"Active: `{current_path}`\n\n" if current_path else ""
        await self._reply(
            update,
            f"{current_text}Select a workspace:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    async def on_ws_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        if query is None:
            return

        if not await self._require_access(update):
            await query.answer("Access denied.")
            return

        data = query.data or ""
        parts = data.split("|", maxsplit=1)
        if len(parts) != CALLBACK_DATA_PARTS:
            await query.answer("Invalid workspace action.")
            return
        alias = parts[1]
        workspace_path = self._config.workspaces.get(alias)
        if workspace_path is None:
            await query.answer(f"Unknown workspace alias '{alias}'")
            return

        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return

        started = await self._start_session(
            update=update,
            key=key,
            workspace=workspace_path,
            invalid_workspace_label="Invalid workspace",
        )
        if started is None:
            await query.answer("Failed to switch workspace.")
            return
        session_id, active_workspace = started
        await query.answer(f"Switched to {alias}")
        with suppress(TelegramError):
            await query.edit_message_text(
                f"Workspace switched to `{alias}`: `{active_workspace}` (session `{session_id}`)"
            )

    async def git(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return

        key = self._key(update)
        session_status = self._agent_service.get_session_status(key=key)
        if session_status is None:
            await self._reply(update, "No active session. Use /new first.")
            return

        cwd = session_status.workspace
        args = self._context_args(context)
        subcmd = args[0].lower() if args else "status"

        if subcmd in ("status", "st"):
            await self._git_status(update=update, cwd=cwd)
        elif subcmd in ("diff", "df"):
            await self._git_diff(update=update, cwd=cwd, args=args)
        elif subcmd in ("log", "history"):
            await self._git_log(update=update, cwd=cwd)
        elif subcmd in ("commit", "ci"):
            await self._git_commit(update=update, cwd=cwd, args=args)
        else:
            await self._reply(
                update,
                "Git shortcuts: `/git status`, `/git diff [--staged]`, `/git log`, `/git commit <message>`",
            )

    async def _git_status(self, *, update: Update, cwd: Path) -> None:
        cmd = ["git", "status", "--short"]
        result = await self._run_git_command(cwd, cmd)
        if not result.strip():
            await self._reply(update, f"Git status in `{cwd}`:\nWorking tree clean.")
            return
        await self._reply(update, f"Git status in `{cwd}`:\n```\n{result}\n```")

    async def _git_diff(self, *, update: Update, cwd: Path, args: list[str]) -> None:
        is_staged = "--staged" in args or "--cached" in args
        cmd = ["git", "diff", "--staged"] if is_staged else ["git", "diff"]
        result = await self._run_git_command(cwd, cmd)
        if not result.strip():
            await self._reply(update, f"Git diff in `{cwd}`:\nNo changes.")
            return
        label = "staged changes" if is_staged else "unstaged changes"
        await self._reply(update, f"Git diff ({label}) in `{cwd}`:\n```diff\n{result}\n```")

    async def _git_log(self, *, update: Update, cwd: Path) -> None:
        cmd = ["git", "log", "-n", "5", "--oneline"]
        result = await self._run_git_command(cwd, cmd)
        await self._reply(update, f"Git log in `{cwd}`:\n```\n{result}\n```")

    async def _git_commit(self, *, update: Update, cwd: Path, args: list[str]) -> None:
        commit_msg = " ".join(args[1:]).strip() if len(args) > 1 else ""
        if not commit_msg:
            await self._reply(update, "Usage: `/git commit <commit message>`")
            return
        cmd = ["git", "commit", "-m", commit_msg]
        result = await self._run_git_command(cwd, cmd)
        await self._reply(update, f"Git commit in `{cwd}`:\n```\n{result}\n```")

    @staticmethod
    async def _run_git_command(cwd: Path, cmd: list[str]) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
        except OSError as exc:
            return f"Git execution error: {exc}"
        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            return f"Error (exit {proc.returncode}):\n{err or out}"
        return out or err

    def _build_quick_replies_keyboard(self, buttons: list[dict[str, str]]) -> InlineKeyboardMarkup:
        keyboard: list[list[InlineKeyboardButton]] = []
        row: list[InlineKeyboardButton] = []
        for btn in buttons:
            token = uuid4().hex[:10]
            self._quick_reply_tokens[token] = btn["prompt"]
            row.append(InlineKeyboardButton(text=btn["text"], callback_data=f"qr|{token}"))
            if len(row) == QR_GRID_COLUMNS:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        return InlineKeyboardMarkup(keyboard)

    async def on_quick_reply_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return

        if not await self._require_access(update):
            await query.answer("Access denied.")
            return

        data = query.data or ""
        parts = data.split("|", maxsplit=1)
        if len(parts) != CALLBACK_DATA_PARTS:
            await query.answer("Invalid quick reply.")
            return
        token = parts[1]
        prompt_text = self._quick_reply_tokens.get(token)
        if not prompt_text:
            await query.answer("Quick reply expired.")
            return

        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return

        await query.answer(f"Queued: {prompt_text[:20]}...")
        prompt_input = _PromptInput(key=key, text=prompt_text, cycle_id=uuid4().hex[:12], images=(), files=())
        lock = self._prompt_queue.lock(key)
        with bind_log_context(key=key, prompt_cycle_id=prompt_input.cycle_id):
            logger.info("Prompt received via quick reply: %s", log_text_preview(prompt_input.text))

        if lock.locked():
            await self._queue_busy_prompt(key=key, prompt_input=prompt_input, update=update)
            return

        try:
            async with lock:
                await self._drain_prompt_queue(
                    key=key,
                    update=update,
                    bot=context.bot,
                    prompt_input=prompt_input,
                )
        finally:
            self._prompt_queue.schedule_drain(key=key, bot=context.bot)

    async def new_session(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return

        key = self._key(update)
        workspace = self._workspace_from_args(self._context_args(context))
        workspace_was_missing = not workspace.exists()
        started = await self._start_session(
            update=update,
            key=key,
            workspace=workspace,
            invalid_workspace_label="Invalid workspace",
        )
        if started is None:
            return
        session_id, active_workspace = started
        response = f"Session started: `{session_id}` in `{active_workspace}`"
        if workspace_was_missing:
            response = f"{response}\nCreated workspace: `{active_workspace}`"
        await self._reply(update, response)

    async def resume_session(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:  # noqa: PLR0911
        if not await self._require_access(update):
            return

        key = self._key(update)
        parsed_args = self._parse_resume_args(self._context_args(context))
        if parsed_args is None:
            await self._reply(update, "Usage: /resume, /resume N, or /resume [workspace]")
            return
        candidates = await self._list_candidates(update=update, key=key, workspace=parsed_args.workspace)
        if candidates is None:
            return

        if parsed_args.workspace is not None:
            await self._resume_candidate(update=update, key=key, candidate=candidates[0])
            return

        if parsed_args.resume_index is not None:
            if parsed_args.resume_index < 0 or parsed_args.resume_index >= len(candidates):
                await self._reply(
                    update,
                    f"Invalid resume index `{parsed_args.resume_index}`. Choose 0..{len(candidates) - 1}.",
                )
                return
            await self._resume_candidate(update=update, key=key, candidate=candidates[parsed_args.resume_index])
            return

        if self._app is None:
            await self._resume_candidate(update=update, key=key, candidate=candidates[0])
            return

        pending = _PendingResumeChoices(candidates=candidates)
        self._pending_resume_choices_by_key[key] = pending
        keyboard = self._resume_keyboard(pending=pending)
        message = "Pick a session to resume:"
        await self._app.bot.send_message(
            chat_id=key.chat_id,
            text=message,
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN,
            **Sender.thread_kwargs(key),
        )

    async def session(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        workspace = self._agent_service.get_workspace(key=self._key(update))
        if workspace is None:
            await self._reply(update, "No active session. Use /new first.")
            return

        await self._reply(update, f"Active session workspace: `{workspace}`")

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        key = self._key(update)
        session_status = self._agent_service.get_session_status(key=key)
        if session_status is None:
            await self._reply(update, "No active session. Use /new first.")
            return

        scheduled_count = await self._count_scheduled_tasks(key=key)
        queued = 1 if key in self._prompt_queue.pending_by_key else 0
        await self._reply(
            update,
            self._format_status_text(status=session_status, queued=queued, scheduled_count=scheduled_count),
        )

    async def _count_scheduled_tasks(self, *, key: ConversationKey) -> int | None:
        if self._scheduled_task_store is None:
            return None
        return await asyncio.to_thread(
            self._scheduled_task_store.count_tasks_for_chat,
            chat_id=key.chat_id,
            message_thread_id=key.thread_id,
        )

    @staticmethod
    def _format_status_text(*, status: SessionStatus, queued: int, scheduled_count: int | None) -> str:
        agent = "n/a" if status.agent_program is None else f"`{status.agent_program}`"
        if status.agent_pid is not None:
            agent = f"{agent} (PID {status.agent_pid})"
        timeout = (
            "off"
            if status.prompt_timeout_seconds is None
            else f"{status.prompt_timeout_seconds:g}s without agent activity"
        )
        lines = [
            f"Session: `{status.session_id}`",
            f"Workspace: `{status.workspace}`",
            f"Agent: {agent}",
            f"Uptime: {TelegramBridge._format_duration(status.uptime_seconds)}",
            f"Memory (RSS): {TelegramBridge._format_bytes(status.rss_bytes)}",
            f"Prompt: {'running' if status.prompt_running else 'idle'}",
            f"Queued prompts: {queued}/1",
            f"Scheduled tasks: {'n/a' if scheduled_count is None else scheduled_count}",
            f"Prompt timeout: {timeout}",
            f"Permission mode: `{status.permission_mode}`",
        ]
        if status.pending_permission_requests:
            lines.append(f"Pending permission requests: {status.pending_permission_requests}")
        return "\n".join(lines)

    @staticmethod
    def _format_duration(seconds: float | None) -> str:
        if seconds is None:
            return "n/a"
        total = int(seconds)
        days, rest = divmod(total, 86_400)
        hours, rest = divmod(rest, 3_600)
        minutes, secs = divmod(rest, 60)
        parts = [f"{days}d"] if days else []
        if days or hours:
            parts.append(f"{hours}h")
        if days or hours or minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}s")
        return " ".join(parts)

    @staticmethod
    def _format_bytes(size: int | None) -> str:
        if size is None:
            return "n/a"
        return f"{size / (1024 * 1024):.1f} MiB"

    async def scheduled(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return
        if self._scheduled_task_store is None:
            await self._reply(update, "Scheduled tasks are unavailable.")
            return

        key = self._key(update)
        tasks = await self._list_visible_scheduled_tasks(key=key)
        text = self._format_scheduled_tasks_text(tasks=tasks)
        keyboard = self._scheduled_keyboard(tasks=tasks)
        if update.message is None:
            return
        await update.message.reply_text(text, reply_markup=keyboard)

    async def schedule_prompt(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:  # noqa: PLR0911
        """Handle `/schedule <time> <prompt>` to queue a deferred agent prompt directly."""
        if not await self._require_access(update):
            return
        message = cast(Message | None, getattr(update, "effective_message", None) or update.message)
        if self._scheduled_task_store is None:
            await self._reply_message(message, "Scheduled tasks are unavailable.")
            return

        key = self._key(update)
        parsed_command = self._parse_schedule_command(update=update, context=context)
        if parsed_command is None:
            await self._reply_message(message, SCHEDULE_COMMAND_USAGE)
            return
        time_spec, prompt_text = parsed_command

        run_at = TelegramBridge._parse_schedule_time(time_spec, languages=self._config.schedule_languages)
        if run_at is None:
            await self._reply_message(message, SCHEDULE_COMMAND_USAGE)
            return

        try:
            ensure_run_at_not_in_past(run_at)
        except ScheduledTaskRejectedError as exc:
            await self._reply_message(message, f"Could not schedule: {exc}.")
            return

        if message is None:
            return
        anchor_message_id = message.message_id

        session_context = self._active_session_context(key=key)
        session_id = None if session_context is None else session_context[0]

        try:
            task = await asyncio.to_thread(
                self._scheduled_task_store.create_task,
                chat_id=key.chat_id,
                message_thread_id=key.thread_id,
                session_id=session_id,
                anchor_message_id=anchor_message_id,
                mode="prompt_agent",
                prompt_text=prompt_text,
                run_at=run_at,
            )
        except ScheduledTaskRejectedError as exc:
            await self._reply_message(message, f"Could not schedule: {exc}.")
            return
        except Exception:
            logger.exception("Failed to create scheduled task for conversation %s", key)
            await self._reply_message(message, "Could not save scheduled task.")
            return

        timestamp = task.run_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        await self._reply_message(message, f"Scheduled for {timestamp}. Use /scheduled to view or cancel.")

    def _parse_schedule_command(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> tuple[str, str] | None:
        """Extract the time spec and prompt text from `/schedule` input."""

        message = cast(Message | None, getattr(update, "effective_message", None) or update.message)
        raw_text = "" if message is None else (message.text or "")
        if raw_text.strip():
            command_match = re.match(r"^\s*\S+\s+([\s\S]*)$", raw_text)
            if command_match is None:
                return None
            return self._split_schedule_spec_and_prompt(command_match.group(1))

        args = self._context_args(context)
        if len(args) < SCHEDULE_COMMAND_MIN_ARGS:
            return None
        return self._split_schedule_spec_and_prompt(" ".join(args))

    def _split_schedule_spec_and_prompt(self, remainder: str) -> tuple[str, str] | None:
        """Infer the `/schedule` time span and prompt body from *remainder*."""

        token_matches = tuple(re.finditer(r"\S+", remainder))
        for token_count in range(len(token_matches) - 1, 0, -1):
            time_spec = remainder[: token_matches[token_count - 1].end()].strip()
            prompt_text = remainder[token_matches[token_count - 1].end() :].strip()
            if self._parse_schedule_time(time_spec, languages=self._config.schedule_languages) is not None:
                return time_spec, prompt_text
        return None

    @staticmethod
    def _parse_schedule_time(spec: str, *, languages: tuple[str, ...] = ("en", "es")) -> datetime | None:
        """Parse a time spec like `30s`, `10m`, `2h`, `1d` or an ISO timestamp.

        Returns a timezone-aware UTC datetime, or `None` when the spec is
        not recognised. See also :py:class:`~telegram_acp_bot.scheduled_tasks.store.ScheduledTaskStore`.
        """
        normalized_spec = spec.strip()
        if relative_time := TelegramBridge._parse_relative_schedule_time(normalized_spec):
            return relative_time

        try:
            return parse_utc_timestamp(normalized_spec)
        except ValueError:
            pass

        if normalized_spec.isdigit():
            return None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", normalized_spec):
            return None

        try:
            parsed_natural_time = dateparser.parse(
                normalized_spec,
                languages=list(languages),
                settings={
                    "RETURN_AS_TIMEZONE_AWARE": True,
                    "TIMEZONE": "UTC",
                    "TO_TIMEZONE": "UTC",
                    "PREFER_DATES_FROM": "future",
                    "RELATIVE_BASE": utc_now(),
                },
            )
        except OverflowError:
            return None
        return None if parsed_natural_time is None else parsed_natural_time.astimezone(UTC)

    @staticmethod
    def _parse_relative_schedule_time(spec: str) -> datetime | None:
        """Parse `<amount><unit>` schedule delays into an absolute UTC timestamp."""

        match = _SCHEDULE_DELAY_RE.match(spec)
        if match is None:
            return None
        try:
            value = int(match.group(1))
            unit = match.group(2).lower()
            match unit:
                case "s":
                    delta = timedelta(seconds=value)
                case "m":
                    delta = timedelta(minutes=value)
                case "h":
                    delta = timedelta(hours=value)
                case "d":
                    delta = timedelta(days=value)
                case _:  # pragma: no cover
                    return None
            return utc_now() + delta
        except OverflowError:
            return None

    async def abort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        key = self._key(update)
        dropped = await self._prompt_queue.drop_pending(key)
        aborted = await self._agent_service.abort(key=key)
        await self._activity_handler(key=key).clear_chat_state(key=key)
        if aborted or dropped:
            await self._reply(update, "Aborted current operation.")
            return
        await self._reply(update, "No active session. Use /new first.")

    async def on_abort_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        if query is None or not await self._require_access(update):
            return

        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return

        await query.answer("Aborted.")
        await self._prompt_queue.drop_pending(key)
        await self._agent_service.abort(key=key)
        await self._activity_handler(key=key).clear_chat_state(key=key)
        if query.message is not None:
            with suppress(TelegramError):
                await query.edit_message_text("🛑 Aborted current operation.")
        else:
            await self._reply(update, "Aborted current operation.")

    async def cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        cancelled = await self._agent_service.cancel(key=self._key(update))
        if cancelled:
            await self._reply(update, "Cancelled current operation.")
            return
        await self._reply(update, "No active session. Use /new first.")

    async def stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        stopped = await self._agent_service.stop(key=self._key(update))
        if stopped:
            await self._reply(update, "Stopped current session.")
            return
        await self._reply(update, "No active session. Use /new first.")

    async def clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if not await self._require_access(update):
            return

        key = self._key(update)
        cleared = await self._agent_service.clear(key=key)
        if cleared:
            await self._activity_handler(key=key).clear_chat_state(key=key)
            workspace = self._agent_service.get_workspace(key=key)
            if workspace is not None:
                await self._reply(update, f"Cleared agent context in `{workspace}`.")
            else:
                await self._reply(update, "Cleared agent context.")
            return
        await self._reply(update, "No active session. Use /new first.")

    async def reset(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.clear(update, context)

    async def restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return

        key = self._key(update)
        parsed_args = self._parse_restart_args(self._context_args(context))
        if parsed_args is None:
            await self._reply(update, "Usage: /restart or /restart N [workspace]")
            return
        if parsed_args.workspace is not None and parsed_args.resume_index is None:
            await self._reply(update, "Usage: /restart or /restart N [workspace]")
            return
        if parsed_args.resume_index is not None:
            await self._restart_with_index(
                update=update,
                key=key,
                resume_index=parsed_args.resume_index,
                workspace=parsed_args.workspace,
            )
            return

        await self._restart_process(update=update, key=key)

    async def _restart_with_index(
        self,
        *,
        update: Update,
        key: ConversationKey,
        resume_index: int,
        workspace: Path | None,
    ) -> None:
        candidates = await self._list_candidates(update=update, key=key, workspace=workspace)
        if candidates is None:
            return
        if resume_index < 0 or resume_index >= len(candidates):
            await self._reply(
                update,
                f"Invalid restart index `{resume_index}`. Choose 0..{len(candidates) - 1}.",
            )
            return
        await self._resume_candidate(
            update=update,
            key=key,
            candidate=candidates[resume_index],
            success_label="Session resumed",
        )

    async def _list_candidates(
        self,
        *,
        update: Update,
        key: ConversationKey,
        workspace: Path | None,
    ) -> tuple[ResumableSession, ...] | None:
        """List resumable sessions, or reply why there are none and return `None`."""
        try:
            candidates = await self._agent_service.list_resumable_sessions(
                key=key,
                workspace=workspace,
            )
        except Exception as exc:  # noqa: BLE001
            await self._reply(update, f"Failed to list resumable sessions: {exc}")
            return None
        if candidates is None:
            await self._reply(update, "Agent does not support ACP `session/list`.")
            return None
        if not candidates:
            await self._reply(update, "No resumable sessions found.")
            return None
        return candidates

    async def _restart_process(self, *, update: Update, key: ConversationKey) -> None:
        if self._app is None:
            await self._reply(update, "Restart is unavailable: application is not running.")
            return
        active_session = self._active_session_context(key=key)
        if active_session is None:
            await self._reply(update, "No active session. Use /new first.")
            return
        session_id, workspace = active_session
        await self._reply(update, self._format_restart_response(session_id=session_id, workspace=workspace))
        self._restart_requested = True
        self._app.stop_running()

    async def on_permission_request(self, request: PermissionRequest) -> None:
        if self._app is None:
            return

        keyboard = self._permission_keyboard(request)
        message = TelegramBridge._format_permission_request_text(request.tool_title)
        await self._activity_handler(key=request.key).on_permission_request(
            request=request,
            message=message,
            keyboard=keyboard,
        )

    async def on_activity_event(self, key: ConversationKey, block: AgentActivityBlock) -> None:
        if self._app is None:
            return
        if key in self._suppressed_activity_keys:
            return
        await self._activity_handler(key=key).on_activity_event(key=key, block=block)

    async def execute_scheduled_task(self, task: ScheduledTask) -> None:
        """Execute one due scheduled task in the current bot runtime."""

        if task.mode == "notify":
            await self._execute_scheduled_notification(task)
            return
        await self._execute_scheduled_prompt(task)

    async def _edit_permission_decision_message(self, query: CallbackQuery, *, decision_label: str) -> None:
        try:
            query_message = getattr(query, "message", None)
            original = getattr(query_message, "text", None) if query_message is not None else None
            base_text = original or "Permission request"
            edited_text = f"{base_text}\nDecision: {decision_label}"
            original_entities = getattr(query_message, "entities", None) if query_message is not None else None
            if original_entities:
                await query.edit_message_text(edited_text, entities=list(original_entities))
                return
            await query.edit_message_text(edited_text)
        except TelegramError:
            await query.edit_message_reply_markup(reply_markup=None)

    async def on_permission_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        if query is None:
            return
        try:
            if not await self._require_access(update):
                await query.answer("Access denied.")
                return

            data = query.data or ""
            parts = data.split("|", maxsplit=2)
            if len(parts) != PERMISSION_CALLBACK_PARTS:
                await query.answer("Invalid action.")
                return
            _, request_id, raw_action = parts
            if raw_action not in {"once", "always", "deny"}:
                await query.answer("Invalid action.")
                return

            key = self._key_from_update_or_query(update=update, query=query)
            if key is None:
                await query.answer("Missing chat.")
                return

            with bind_log_context(key=key):
                logger.info("Permission callback received: %s", data)
                accepted = await self._agent_service.respond_permission_request(
                    key=key,
                    request_id=request_id,
                    action=cast(PermissionDecisionAction, raw_action),
                )
                if not accepted:
                    logger.warning("Permission callback rejected: request_id=%s key=%s", request_id, key)
                    await query.answer("Request expired.")
                    return

                labels = {"once": "Approved this time.", "always": "Approved for this session.", "deny": "Denied."}
                logger.info("Permission callback accepted: request_id=%s action=%s", request_id, raw_action)
                await query.answer(labels[raw_action])
                await self._edit_permission_decision_message(query, decision_label=labels[raw_action])
        except Exception:
            logger.exception("Unhandled error while processing permission callback")
            await query.answer("Permission action failed.")

    async def on_resume_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        if query is None:
            return
        if not await self._require_access(update):
            await query.answer("Access denied.")
            return
        selection = await self._resolve_resume_selection(update=update, query=query)
        if selection is None:
            return
        key, pending, candidate = selection

        try:
            with bind_log_context(key=key, session_id=candidate.session_id):
                session_id = await self._agent_service.load_session(
                    key=key,
                    session_id=candidate.session_id,
                    workspace=candidate.workspace,
                )
        except Exception as exc:
            with bind_log_context(key=key, session_id=candidate.session_id):
                logger.exception(
                    "Resume failed for key=%s session_id=%s workspace=%s",
                    key,
                    candidate.session_id,
                    candidate.workspace,
                )
            self._pending_resume_choices_by_key.setdefault(key, pending)
            await query.answer("Failed to resume.")
            await self._reply(update, f"Failed to resume session `{candidate.session_id}`: {exc}")
            return

        await query.answer("Session resumed.")
        selected_message = f"Resumed session: {session_id}\nWorkspace: {candidate.workspace}\nTitle: {candidate.title}"
        try:
            await query.edit_message_text(selected_message)
        except TelegramError:
            await query.edit_message_reply_markup(reply_markup=None)
        await self._reply(update, f"Session resumed: `{session_id}` in `{candidate.workspace}`")

    async def on_scheduled_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        query = update.callback_query
        if query is None:
            return
        if not await self._require_access(update):
            await query.answer("Access denied.")
            return
        if self._scheduled_task_store is None:
            await query.answer("Scheduled tasks are unavailable.")
            return

        parsed = self._parse_scheduled_callback(query.data or "")
        if parsed is None:
            await query.answer("Invalid action.")
            return
        action, task_id = parsed
        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return

        if action == "cancel_all":
            cancelled = await asyncio.to_thread(
                self._scheduled_task_store.cancel_pending_tasks_for_chat,
                chat_id=key.chat_id,
                message_thread_id=key.thread_id,
            )
            await query.answer("No pending tasks." if cancelled == 0 else f"Cancelled {cancelled} task(s).")
            await self._refresh_scheduled_callback_message(query=query, key=key)
            return

        cancelled = await asyncio.to_thread(
            self._scheduled_task_store.cancel_task,
            chat_id=key.chat_id,
            message_thread_id=key.thread_id,
            task_id=task_id,
        )
        await query.answer("Task cancelled." if cancelled else "Task is no longer pending.")
        await self._refresh_scheduled_callback_message(query=query, key=key)

    async def on_busy_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle the *Send now* inline button shown when the agent is busy."""
        del context
        query = update.callback_query
        if query is None:
            return

        if not await self._require_access(update):
            await query.answer("Access denied.")
            return

        data = query.data or ""
        parts = data.split("|", maxsplit=1)
        if len(parts) != BUSY_CALLBACK_PARTS:
            await query.answer("Invalid action.")
            return
        _, token = parts

        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return

        pending, already_dequeued = self._prompt_queue.for_token(key=key, token=token)
        if pending is None:
            await query.answer(BUSY_NOT_QUEUED_TEXT)
            await self._dismiss_busy_notification(key=key, pending=None, query=query)
            return

        await self._handle_busy_prompt_selection(
            key=key,
            pending=pending,
            already_dequeued=already_dequeued,
            query=query,
        )

    async def _handle_busy_prompt_selection(
        self,
        *,
        key: ConversationKey,
        pending: _PendingPrompt,
        already_dequeued: bool,
        query: CallbackQuery,
    ) -> None:
        if not already_dequeued:
            with bind_log_context(
                chat_id=key.chat_id, thread_id=key.thread_id, prompt_cycle_id=pending.prompt_input.cycle_id
            ):
                try:
                    cancelled = await self._agent_service.cancel(key=key)
                except Exception:
                    logger.exception("Unhandled error while cancelling prompt in busy callback")
                    await self._dismiss_busy_notification(key=key, pending=pending, query=query)
                    await query.answer("Cancel failed.")
                    return
                if not cancelled:
                    await query.answer(BUSY_STILL_QUEUED_TEXT)
                    return
                await query.answer(BUSY_SENT_TEXT)
                await self._update_busy_notification(
                    key=key,
                    pending=pending,
                    query=query,
                    text=BUSY_SENT_TEXT,
                )
                pending.notify_msg_id = None
            return

        await query.answer(BUSY_SENT_TEXT)
        await self._update_busy_notification(
            key=key,
            pending=pending,
            query=query,
            text=BUSY_SENT_TEXT,
        )
        pending.notify_msg_id = None

    async def _resolve_resume_selection(
        self,
        *,
        update: Update,
        query: CallbackQuery,
    ) -> tuple[ConversationKey, _PendingResumeChoices, ResumableSession] | None:
        """Claim the picker choice a callback refers to, or answer why it cannot be used.

        The pending choices are removed on success so a second click cannot resume twice;
        the caller restores them if loading fails.
        """
        choice = self._resume_choice(query.data or "")
        if choice is None:
            await query.answer(RESUME_INVALID_TEXT, show_alert=True)
            return None
        nonce, index = choice

        key = self._key_from_update_or_query(update=update, query=query)
        if key is None:
            await query.answer("Missing chat.")
            return None

        pending = self._pending_resume_choices_by_key.get(key)
        if pending is None or pending.nonce != nonce:
            await query.answer(RESUME_EXPIRED_TEXT, show_alert=True)
            return None
        if index >= len(pending.candidates):
            await query.answer("Invalid selection.")
            return None

        del self._pending_resume_choices_by_key[key]
        return key, pending, pending.candidates[index]

    async def _resume_candidate(
        self,
        *,
        update: Update,
        key: ConversationKey,
        candidate: ResumableSession,
        success_label: str = "Session resumed",
        include_restart_notice: bool = False,
    ) -> bool:
        try:
            session_id = await self._agent_service.load_session(
                key=key,
                session_id=candidate.session_id,
                workspace=candidate.workspace,
            )
        except Exception as exc:  # noqa: BLE001
            await self._reply(update, f"Failed to resume session `{candidate.session_id}`: {exc}")
            return False
        response = f"{success_label}: `{session_id}` in `{candidate.workspace}`"
        if include_restart_notice:
            response = f"Restart requested. Re-launching process...\n{response}"
        await self._reply(update, response)
        return True

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_access(update):
            return

        prompt_input = await self._prompt_input(update=update, context=context)
        if prompt_input is None:
            return

        if not await self._ensure_session_for_chat(update=update, key=prompt_input.key):
            return

        key = prompt_input.key
        lock = self._prompt_queue.lock(key)
        with bind_log_context(key=key, prompt_cycle_id=prompt_input.cycle_id):
            logger.info("Prompt received: %s", log_text_preview(prompt_input.text))

        if lock.locked():
            await self._queue_busy_prompt(key=key, prompt_input=prompt_input, update=update)
            return

        try:
            async with lock:
                await self._drain_prompt_queue(
                    key=key,
                    update=update,
                    bot=context.bot,
                    prompt_input=prompt_input,
                )
        finally:
            self._prompt_queue.schedule_drain(key=key, bot=context.bot)

    async def _drain_prompt_queue(
        self,
        *,
        key: ConversationKey,
        update: Update,
        bot: Bot,
        prompt_input: _PromptInput,
    ) -> None:
        current_input = prompt_input
        current_update = update

        while True:
            pending = None
            try:
                try:
                    with bind_log_context(
                        chat_id=key.chat_id, thread_id=key.thread_id, prompt_cycle_id=current_input.cycle_id
                    ):
                        logger.info("Prompt cycle started")
                        reply = await self._request_reply(
                            update=current_update,
                            bot=bot,
                            prompt_input=current_input,
                        )

                    # Pop any pending prompt before sending the reply. A concurrent
                    # on_message for this chat cannot interfere here because the
                    # per-chat lock is still held; new messages observe lock.locked()
                    # and take the queue path.
                    pending = self._prompt_queue.take_pending(key)

                    if reply is not None:
                        await self._dispatch_reply(key=key, update=current_update, reply=reply)
                        with bind_log_context(
                            chat_id=key.chat_id, thread_id=key.thread_id, prompt_cycle_id=current_input.cycle_id
                        ):
                            logger.info("Prompt cycle completed")
                finally:
                    await self._activity_handler(key=key).clear_chat_state(key=key)

                if pending is None:
                    return
                if self._prompt_queue.dequeued_by_key.get(key) is not pending:
                    # /abort dropped the dequeued prompt while the previous reply was being dispatched.
                    return

                await self._clear_busy_button(pending)
            except BaseException:
                if pending is not None:
                    await self._prompt_queue.restore(key=key, pending=pending)
                raise
            finally:
                self._prompt_queue.finish_dequeue(key)

            with bind_log_context(
                chat_id=key.chat_id, thread_id=key.thread_id, prompt_cycle_id=pending.prompt_input.cycle_id
            ):
                logger.info("Dequeued pending prompt cycle")
            current_input = pending.prompt_input
            current_update = pending.update

    async def _dispatch_reply(self, *, key: ConversationKey, update: Update, reply: AgentReply) -> None:
        if self._app is None:
            workspace = self._activity_workspace(key=key)
            for block in reply.activity_blocks:
                await self._reply_activity_block(update, block, workspace=workspace)
        await self._send_attachments(update, reply)
        reply_markup: InlineKeyboardMarkup | None = None
        state_file = getattr(self._agent_service, "_channel_state_file", None)
        if state_file is not None:
            session_status = self._agent_service.get_session_status(key=key)
            if session_status is not None:
                buttons = load_and_clear_quick_replies(state_file, session_status.session_id)
                if buttons:
                    reply_markup = self._build_quick_replies_keyboard(buttons)

        if reply.text.strip():
            anchor_message_id = await self._activity_handler(key=key).finalize_reply(
                key=key,
                update=update,
                text=reply.text,
                reply_markup=reply_markup,
            )
            if anchor_message_id is None:
                sent_message = await self._reply(update, reply.text, reply_markup=reply_markup)
                anchor_message_id = None if sent_message is None else sent_message.message_id
            if anchor_message_id is not None:
                await self._bind_pending_scheduled_tasks(key=key, anchor_message_id=anchor_message_id)
        else:
            await self._activity_handler(key=key).handle_empty_reply(key=key)

    async def _set_activity_mode(self, *, key: ConversationKey, mode: ActivityMode) -> None:
        await self._clear_activity_mode_state(key=key)
        self._activity_mode_by_key[key] = mode

    async def _clear_activity_mode_state(self, *, key: ConversationKey) -> None:
        for handler in self._activity_handlers.values():
            await handler.clear_chat_state(key=key)

    def _activity_mode(self, *, key: ConversationKey) -> ActivityMode:
        return self._activity_mode_by_key.get(key, self._config.activity_mode)

    def _activity_handler(self, *, key: ConversationKey) -> _ActivityModeHandler:
        return self._activity_handlers[self._activity_mode(key=key)]

    async def _start_implicit_session(self, *, update: Update, key: ConversationKey) -> bool:
        workspace = self._config.default_workspace
        started = await self._start_session(
            update=update,
            key=key,
            workspace=workspace,
            invalid_workspace_label="Invalid default workspace",
        )
        return started is not None

    async def _prompt_input(self, *, update: Update, context: ContextTypes.DEFAULT_TYPE) -> _PromptInput | None:
        message = update.message
        if message is None:
            return None
        text = (message.text or message.caption or "").strip()
        images = await self._extract_prompt_images(message=message, context=context)
        files = await self._extract_prompt_files(message=message, context=context)
        if not text and not images and not files:
            return None
        return _PromptInput(key=self._key(update), text=text, images=images, files=files)

    async def _ensure_session_for_chat(self, *, update: Update, key: ConversationKey) -> bool:
        if self._agent_service.get_workspace(key=key) is not None:
            self._drop_implicit_start_lock(key=key)
            return True
        lock = self._implicit_start_lock(key)
        async with lock:
            if self._agent_service.get_workspace(key=key) is not None:
                self._drop_implicit_start_lock(key=key, expected_lock=lock)
                return True
            started = await self._start_implicit_session(update=update, key=key)
            if self._agent_service.get_workspace(key=key) is not None:
                self._drop_implicit_start_lock(key=key, expected_lock=lock)
            return started

    async def _start_session(
        self,
        *,
        update: Update,
        key: ConversationKey,
        workspace: Path,
        invalid_workspace_label: str,
    ) -> tuple[str, Path] | None:
        try:
            with bind_log_context(key=key):
                session_id = await self._agent_service.new_session(key=key, workspace=workspace)
        except ValueError as exc:
            message = str(exc) or str(workspace)
            await self._reply(update, f"{invalid_workspace_label}: {message}")
            return None
        except RuntimeError:
            await self._reply(update, "Failed to start session: agent process did not expose stdio pipes.")
            return None
        except Exception as exc:  # noqa: BLE001
            await self._reply(update, f"Failed to start session: {exc}")
            return None
        active_workspace = self._agent_service.get_workspace(key=key) or workspace
        return session_id, active_workspace

    def _active_session_context(self, *, key: ConversationKey) -> tuple[str, Path] | None:
        context_provider = getattr(self._agent_service, "get_active_session_context", None)
        if not callable(context_provider):
            return None
        context = context_provider(key=key)
        if context is None:
            return None
        session_id, workspace = context
        return session_id, workspace

    @staticmethod
    def _format_restart_response(*, session_id: str, workspace: Path) -> str:
        return f"Restart requested. Re-launching process...\nSession restarted: `{session_id}` in `{workspace}`"

    def _implicit_start_lock(self, key: ConversationKey) -> asyncio.Lock:
        lock = self._implicit_start_locks_by_key.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._implicit_start_locks_by_key[key] = lock
        return lock

    def _drop_implicit_start_lock(self, *, key: ConversationKey, expected_lock: asyncio.Lock | None = None) -> None:
        current_lock = self._implicit_start_locks_by_key.get(key)
        if current_lock is None:
            return
        if expected_lock is not None and current_lock is not expected_lock:
            return
        self._implicit_start_locks_by_key.pop(key, None)

    async def _queue_busy_prompt(
        self,
        *,
        key: ConversationKey,
        prompt_input: _PromptInput,
        update: Update,
    ) -> None:
        """Queue a prompt while the agent is busy and show a *Send now* inline button."""
        with bind_log_context(key=key, prompt_cycle_id=prompt_input.cycle_id):
            token = str(uuid4())
            pending = _PendingPrompt(prompt_input=prompt_input, update=update, token=token)
            await self._prompt_queue.replace_pending(key, pending)
            logger.info("Queued prompt cycle while conversation lock is busy")

            if self._app is not None:
                keyboard = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(text="Send now", callback_data=f"{BUSY_CALLBACK_PREFIX}|{token}")]]
                )
                queued_message = update.message
                reply_to_message_id = (
                    queued_message.message_id
                    if queued_message is not None and isinstance(queued_message.message_id, int)
                    else None
                )
                try:
                    notify_msg = await Sender.chat(self._app.bot, key, reply_to_message_id=reply_to_message_id).text(
                        BUSY_QUEUED_TEXT, reply_markup=keyboard
                    )
                    pending.notify_msg_id = getattr(notify_msg, "message_id", None)
                except TelegramError:
                    logger.exception("Failed to send busy notification for key=%s", key)

    async def _clear_busy_button(self, pending: _PendingPrompt | None, *, text: str = BUSY_SENT_TEXT) -> None:
        """Update the busy notification to `text` (default `BUSY_SENT_TEXT`).

        Also remove the *Send now* button, either because the queued prompt is
        about to be processed or because a newer prompt replaced it. If the text
        edit fails, at least the button is removed.
        """
        if pending is None or pending.notify_msg_id is None or self._app is None:
            return
        try:
            with suppress(TelegramError):
                await self._app.bot.edit_message_text(
                    chat_id=pending.prompt_input.key.chat_id,
                    message_id=pending.notify_msg_id,
                    text=text,
                    reply_markup=None,
                )
                return
            with suppress(TelegramError):
                await self._app.bot.edit_message_reply_markup(
                    chat_id=pending.prompt_input.key.chat_id,
                    message_id=pending.notify_msg_id,
                    reply_markup=None,
                )
        except Exception:
            logger.exception("Failed to update busy notification")

    async def _update_busy_notification(
        self,
        *,
        key: ConversationKey,
        pending: _PendingPrompt,
        query: CallbackQuery,
        text: str,
    ) -> None:
        if pending.notify_msg_id is not None and self._app is not None:
            with suppress(TelegramError):
                await self._app.bot.edit_message_text(
                    chat_id=key.chat_id,
                    message_id=pending.notify_msg_id,
                    text=text,
                    reply_markup=None,
                )
                return
        with suppress(TelegramError):
            await query.edit_message_text(text, reply_markup=None)
            return
        await self._dismiss_busy_notification(key=key, pending=pending, query=query)

    async def _dismiss_busy_notification(
        self,
        *,
        key: ConversationKey,
        pending: _PendingPrompt | None,
        query: CallbackQuery,
    ) -> None:
        notify_msg_id = None if pending is None else pending.notify_msg_id
        if notify_msg_id is not None and self._app is not None:
            with suppress(TelegramError):
                await self._app.bot.edit_message_reply_markup(
                    chat_id=key.chat_id,
                    message_id=notify_msg_id,
                    reply_markup=None,
                )
                return
        with suppress(TelegramError):
            await query.edit_message_reply_markup(reply_markup=None)

    async def _request_reply(
        self,
        *,
        update: Update,
        bot: Bot,
        prompt_input: _PromptInput,
    ) -> AgentReply | None:
        session_context = self._active_session_context(key=prompt_input.key)
        session_id = None if session_context is None else session_context[0]
        with (
            bind_log_context(
                key=prompt_input.key,
                prompt_cycle_id=prompt_input.cycle_id,
                session_id=session_id,
            ),
            suppress(TelegramError),
        ):
            await Sender.send_typing(bot, prompt_input.key)
        source_message_id = getattr(update.message, "message_id", None)
        try:
            await self._set_prompt_message_context(
                session_id=session_id,
                message_id=source_message_id,
            )
            with bind_log_context(
                key=prompt_input.key,
                prompt_cycle_id=prompt_input.cycle_id,
                session_id=session_id,
            ):
                reply = await self._agent_service.prompt(
                    key=prompt_input.key,
                    text=prompt_input.text,
                    images=prompt_input.images,
                    files=prompt_input.files,
                )
        except AgentOutputLimitExceededError:
            await self._reply(
                update,
                "Agent output exceeded ACP stdio limit. Restart with a higher `--acp-stdio-limit` "
                "(or `ACP_STDIO_LIMIT`).",
            )
            return None
        except AgentPromptTimeoutError as exc:
            await self._reply(update, str(exc))
            return None
        except RequestError as exc:
            logger.exception("Agent prompt failed")
            err_msg = str(exc)
            with suppress(Exception):
                err_data = json.loads(err_msg)
                if isinstance(err_data, list) and err_data and "error" in err_data[0]:
                    err_msg = err_data[0]["error"].get("message", err_msg)
                elif isinstance(err_data, dict) and "error" in err_data:
                    err_msg = err_data["error"].get("message", err_msg)
            await self._reply(
                update,
                f"Agent prompt failed: {err_msg}",
            )
            return None
        finally:
            await self._set_prompt_message_context(session_id=session_id, message_id=None)
        if reply is not None:
            with bind_log_context(
                key=prompt_input.key,
                prompt_cycle_id=prompt_input.cycle_id,
                session_id=session_id,
            ):
                logger.info("Reply sent: %s", log_text_preview(reply.text))
            return reply
        await self._reply(update, "No active session. Send a message again or use /new [workspace].")
        return None

    async def _set_prompt_message_context(self, *, session_id: str | None, message_id: int | None) -> None:
        if session_id is None:
            return
        prompt_context_setter = getattr(self._agent_service, "set_prompt_message_context", None)
        if not callable(prompt_context_setter):
            return
        try:
            await prompt_context_setter(session_id=session_id, message_id=message_id)
        except Exception:
            logger.exception(
                "Failed to persist prompt message context: session_id=%s message_id=%s",
                session_id,
                message_id,
            )

    async def _extract_prompt_images(
        self,
        *,
        message: Message,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> tuple[PromptImage, ...]:
        images: list[PromptImage] = []
        if message.photo:
            photo = message.photo[-1]
            tg_file = await context.bot.get_file(photo.file_id)
            raw = bytes(await tg_file.download_as_bytearray())
            images.append(PromptImage(data_base64=base64.b64encode(raw).decode("ascii"), mime_type="image/jpeg"))

        document = message.document
        if document is not None and document.mime_type and document.mime_type.startswith("image/"):
            tg_file = await context.bot.get_file(document.file_id)
            raw = bytes(await tg_file.download_as_bytearray())
            images.append(PromptImage(data_base64=base64.b64encode(raw).decode("ascii"), mime_type=document.mime_type))

        return tuple(images)

    async def _extract_prompt_files(
        self,
        *,
        message: Message,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> tuple[PromptFile, ...]:
        document = message.document
        if document is None:
            return ()
        if document.mime_type and document.mime_type.startswith("image/"):
            return ()

        tg_file = await context.bot.get_file(document.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        name = document.file_name or "attachment.bin"
        try:
            text_content = raw.decode("utf-8")
            return (PromptFile(name=name, mime_type=document.mime_type, text_content=text_content),)
        except UnicodeDecodeError:
            return (
                PromptFile(
                    name=name,
                    mime_type=document.mime_type,
                    data_base64=base64.b64encode(raw).decode("ascii"),
                ),
            )

    async def _send_attachments(self, update: Update, reply: AgentReply) -> None:
        target = self._target_for_update(update)
        if target is None:
            return
        await Sender.send_attachments(target, reply)

    @staticmethod
    def _permission_keyboard(request: PermissionRequest) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        buttons: list[InlineKeyboardButton] = []
        for action in request.available_actions:
            label = {"always": "Always", "once": "This time", "deny": "Deny"}[action]
            callback_data = f"{PERMISSION_CALLBACK_PREFIX}|{request.request_id}|{action}"
            buttons.append(InlineKeyboardButton(text=label, callback_data=callback_data))
        rows.append(buttons)
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _resume_keyboard(*, pending: _PendingResumeChoices) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for index, candidate in enumerate(pending.candidates[:RESUME_KEYBOARD_MAX_ROWS]):
            title = candidate.title.strip() or candidate.session_id
            label = f"{index}. {title}"[:48]
            callback_data = f"{RESUME_CALLBACK_PREFIX}|{pending.nonce}|{index}"
            rows.append([InlineKeyboardButton(text=label, callback_data=callback_data)])
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _scheduled_keyboard(*, tasks: list[ScheduledTask]) -> InlineKeyboardMarkup | None:
        pending_tasks = [
            (index, task)
            for index, task in enumerate(tasks[:SCHEDULED_KEYBOARD_MAX_ROWS], start=1)
            if task.status == "pending"
        ]
        if not pending_tasks:
            return None
        show_cancel_all = len(pending_tasks) > 1
        visible_pending_tasks = (
            pending_tasks[: SCHEDULED_KEYBOARD_MAX_ROWS - 1]
            if show_cancel_all
            else pending_tasks[:SCHEDULED_KEYBOARD_MAX_ROWS]
        )

        rows = [
            [
                InlineKeyboardButton(
                    text=f"Cancel {index}",
                    callback_data=f"{SCHEDULED_CALLBACK_PREFIX}|cancel|{task.id}",
                )
            ]
            for index, task in visible_pending_tasks
        ]
        if show_cancel_all:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Cancel all pending",
                        callback_data=f"{SCHEDULED_CALLBACK_PREFIX}|cancel_all|_",
                    )
                ]
            )
        return InlineKeyboardMarkup(rows)

    async def _require_access(self, update: Update) -> bool:
        allowed_ids = self._config.allowed_user_ids
        allowed_usernames = self._config.allowed_usernames
        if not allowed_ids and not allowed_usernames:
            return True

        user_id = update.effective_user.id if update.effective_user else None
        if user_id in allowed_ids:
            return True
        username_raw = getattr(update.effective_user, "username", None)
        if isinstance(username_raw, str):
            username = username_raw.lstrip("@").strip().lower()
            if username in allowed_usernames:
                return True

        if self._is_group_chat(update):
            return False
        await self._reply(update, "Access denied for this bot.")
        return False

    @staticmethod
    def _is_group_chat(update: Update) -> bool:
        """Whether `update` comes from a group or supergroup, where a refusal must stay silent."""
        chat_type = getattr(update.effective_chat, "type", None)
        return chat_type in {ChatType.GROUP, ChatType.SUPERGROUP}

    @staticmethod
    def _topic_thread_id(message: object | None) -> int | None:
        """Return the forum topic of `message`, or `None` when it is not in a topic.

        `message_thread_id` alone is not a topic: in an ordinary group Telegram sets it on replies to
        start a reply chain. Only `is_topic_message` marks a real topic, the same test python-telegram-bot
        applies when `Message.reply_*` picks the thread to answer in. The General topic of a forum has no
        thread id, so it shares the conversation of the chat.
        """
        if message is None or not getattr(message, "is_topic_message", False):
            return None
        return getattr(message, "message_thread_id", None)

    @staticmethod
    def _key(update: Update) -> ConversationKey:
        chat = update.effective_chat
        if chat is None:
            raise ChatRequiredError
        message = getattr(update, "effective_message", None) or getattr(update, "message", None)
        return ConversationKey(chat.id, TelegramBridge._topic_thread_id(message))

    @staticmethod
    def _key_from_update_or_query(*, update: Update, query: object) -> ConversationKey | None:
        query_message = getattr(query, "message", None)
        chat = update.effective_chat
        if chat is not None:
            message = getattr(update, "effective_message", None) or query_message
            return ConversationKey(chat.id, TelegramBridge._topic_thread_id(message))
        if query_message is None:
            return None
        return ConversationKey(query_message.chat.id, TelegramBridge._topic_thread_id(query_message))

    @staticmethod
    def _parse_scheduled_callback(data: str) -> tuple[str, str] | None:
        parts = data.split("|", maxsplit=2)
        if len(parts) != SCHEDULED_CALLBACK_PARTS or parts[0] != SCHEDULED_CALLBACK_PREFIX:
            return None
        action, value = parts[1], parts[2]
        if action == "cancel" and value:
            return action, value
        if action == "cancel_all" and value == "_":
            return action, value
        return None

    @staticmethod
    def _resume_choice(data: str) -> tuple[str, int] | None:
        """Parse `resume|<nonce>|<index>`; older `resume|<index>` keyboards yield `None`."""
        parts = data.split("|")
        if len(parts) != RESUME_CALLBACK_PARTS:
            return None
        _, nonce, raw_index = parts
        if not nonce or not (raw_index.isascii() and raw_index.isdigit()):
            return None
        return nonce, int(raw_index)

    async def _list_visible_scheduled_tasks(self, *, key: ConversationKey) -> list[ScheduledTask]:
        if self._scheduled_task_store is None:
            return []
        tasks = await asyncio.to_thread(
            self._scheduled_task_store.list_tasks_for_chat,
            chat_id=key.chat_id,
            message_thread_id=key.thread_id,
            limit=SCHEDULED_KEYBOARD_MAX_ROWS + 1,
        )
        return tasks[:SCHEDULED_KEYBOARD_MAX_ROWS]

    async def _refresh_scheduled_callback_message(self, *, query: CallbackQuery, key: ConversationKey) -> None:
        tasks = await self._list_visible_scheduled_tasks(key=key)
        text = self._format_scheduled_tasks_text(tasks=tasks)
        reply_markup = self._scheduled_keyboard(tasks=tasks)
        try:
            await query.edit_message_text(text, reply_markup=reply_markup)
        except TelegramError:
            with suppress(TelegramError):
                await query.edit_message_reply_markup(reply_markup=reply_markup)

    @staticmethod
    def _format_scheduled_tasks_text(*, tasks: list[ScheduledTask]) -> str:
        if not tasks:
            return "No pending or running scheduled tasks for this chat."

        indexed_tasks = list(enumerate(tasks, start=1))
        pending_lines = TelegramBridge._format_scheduled_task_group(
            heading="Pending",
            tasks=[item for item in indexed_tasks if item[1].status == "pending"],
        )
        running_lines = TelegramBridge._format_scheduled_task_group(
            heading="Running",
            tasks=[item for item in indexed_tasks if item[1].status == "running"],
        )

        lines = ["Scheduled tasks for this chat:"]
        if pending_lines:
            lines.extend(["", *pending_lines])
        if running_lines:
            lines.extend(["", *running_lines])
        return "\n".join(lines)

    @staticmethod
    def _format_scheduled_task_group(*, heading: str, tasks: list[tuple[int, ScheduledTask]]) -> list[str]:
        if not tasks:
            return []
        lines = [f"{heading}:"]
        for index, task in tasks:
            lines.append(f"{index}. {task.mode} | {TelegramBridge._format_scheduled_task_run_at(task)}")
            lines.append(f"  {TelegramBridge._scheduled_task_preview(task)}")
        return lines

    @staticmethod
    def _scheduled_task_preview(task: ScheduledTask) -> str:
        raw = task.prompt_text if task.mode == "prompt_agent" else task.notify_text
        text = " ".join((raw or "").split())
        if not text:
            fallback = "prompt" if task.mode == "prompt_agent" else "notification"
            return f"(empty {fallback})"
        if len(text) <= SCHEDULED_TASK_PREVIEW_MAX_CHARS:
            return text
        return f"{text[: SCHEDULED_TASK_PREVIEW_MAX_CHARS - 3].rstrip()}..."

    @staticmethod
    def _format_scheduled_task_run_at(task: ScheduledTask) -> str:
        return task.run_at.strftime("%Y-%m-%d %H:%M:%S UTC")

    def _workspace_from_args(self, args: list[str]) -> Path:
        if not args:
            return self._config.default_workspace

        candidate = Path(args[0]).expanduser()
        if candidate.is_absolute():
            return candidate
        return self._config.default_workspace / candidate

    @staticmethod
    def _context_args(context: ContextTypes.DEFAULT_TYPE) -> list[str]:
        args = context.args
        if not args:
            return []
        return list(args)

    def _parse_resume_args(self, args: list[str]) -> _ResumeArgs | None:
        if len(args) > MAX_RESUME_ARGS:
            return None
        if not args:
            return _ResumeArgs(resume_index=None, workspace=None)
        arg = args[0]
        if arg.isdigit():
            raw_index = int(arg)
            return _ResumeArgs(resume_index=raw_index, workspace=None)
        return _ResumeArgs(resume_index=None, workspace=self._workspace_from_args([arg]))

    def _parse_restart_args(self, args: list[str]) -> _RestartArgs | None:
        if len(args) > MAX_RESTART_ARGS:
            return None
        raw_index: int | None = None
        workspace_arg: str | None = None
        for arg in args:
            if arg.isdigit():
                if raw_index is not None:
                    return None
                raw_index = int(arg)
                continue
            if workspace_arg is not None:
                return None
            workspace_arg = arg
        workspace = self._workspace_from_args([workspace_arg]) if workspace_arg is not None else None
        resume_index = raw_index
        return _RestartArgs(resume_index=resume_index, workspace=workspace)

    def _target_for_update(self, update: Update) -> SendTarget | None:
        """Where to send a reply for `update`: the message itself, or the chat for callback updates."""
        if update.message is not None:
            return Sender.reply_to(update.message)
        if self._app is None:
            return None
        try:
            key = self._key(update)
        except ChatRequiredError:
            return None
        return Sender.chat(self._app.bot, key)

    async def _reply(
        self,
        update: Update,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        target = self._target_for_update(update)
        if target is None:
            return None
        return await Sender.send_markdown(target, text, reply_markup=reply_markup)

    @staticmethod
    async def _reply_message(
        message: Message | None,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        if message is None:
            return None
        return await Sender.reply_markdown(message, text=text, reply_markup=reply_markup)

    @staticmethod
    async def _reply_activity_block(
        update: Update, block: AgentActivityBlock, *, workspace: Path | None = None
    ) -> None:
        if update.message is None:
            return

        text = TelegramBridge._format_activity_block(block, workspace=workspace)
        await Sender.reply_markdown(update.message, text=text)

    @staticmethod
    def _format_activity_block(block: AgentActivityBlock, *, workspace: Path | None = None) -> str:
        if block.kind == "reply":
            return block.text
        label = TelegramBridge._activity_label(block)
        text_parts = [f"*{label}*"]
        normalized_title = TelegramBridge._normalize_activity_title(block, workspace=workspace)
        normalized_text = TelegramBridge._normalize_activity_text(block, workspace=workspace)
        if normalized_title and normalized_text and normalized_title == normalized_text:
            normalized_title = ""
        if normalized_title:
            text_parts.append(
                TelegramBridge._render_activity_part(normalized_title, allow_basic_markdown=block.kind == "think")
            )
        if normalized_text:
            text_parts.append(
                TelegramBridge._render_activity_part(normalized_text, allow_basic_markdown=block.kind == "think")
            )
        if block.status == "failed":
            text_parts.append("_Failed_")
        return "\n\n".join(text_parts)

    @staticmethod
    def _activity_label(block: AgentActivityBlock) -> str:
        if block.kind == "reply":
            return REPLY_LABEL
        if block.kind != "search":
            return KIND_LABELS.get(block.kind, "⚙️ Tool call")
        if TelegramBridge._search_source(block) == "web":
            return SEARCH_LABEL_WEB
        return SEARCH_LABEL_NEUTRAL

    @staticmethod
    def _search_source(block: AgentActivityBlock) -> str | None:
        content = f"{block.title}\n{block.text}".lower()
        if any(token in content for token in ("http://", "https://", "url:", "web search", "internet")):
            return "web"
        return None

    @staticmethod
    def _normalize_activity_title(block: AgentActivityBlock, *, workspace: Path | None = None) -> str:
        title = block.title.strip()
        if block.kind == "think":
            return ""
        if block.kind == "search":
            return TelegramBridge._normalize_search_activity_part(title, workspace=workspace)
        if block.kind == "execute" and title.startswith("Run "):
            command = title[4:].strip()
            if command:
                commands = TelegramBridge._split_execute_commands(command)
                return "\n".join(TelegramBridge._format_fenced_code(item) for item in commands)
        path_prefix = TelegramBridge._path_prefix_for_kind(block.kind)
        if path_prefix and title.startswith(path_prefix):
            return TelegramBridge._format_read_path(title[len(path_prefix) :], workspace=workspace)
        return title

    @staticmethod
    def _normalize_activity_text(block: AgentActivityBlock, *, workspace: Path | None = None) -> str:
        text = block.text.strip()
        if block.kind == "search":
            return TelegramBridge._normalize_search_activity_part(text, workspace=workspace)
        path_prefix = TelegramBridge._path_prefix_for_kind(block.kind)
        if path_prefix and text.startswith(path_prefix) and "\n" not in text:
            return TelegramBridge._format_read_path(text[len(path_prefix) :], workspace=workspace)
        return text

    @staticmethod
    def _normalize_search_activity_part(text: str, *, workspace: Path | None = None) -> str:
        stripped = text.strip()
        if not stripped:
            return ""
        if stripped.startswith("List "):
            paths = TelegramBridge._split_prefixed_items(stripped, prefix="List ")
            if not paths:
                return stripped
            seen: set[str] = set()
            rendered: list[str] = []
            for path in paths:
                normalized = TelegramBridge._format_search_path(path, workspace=workspace)
                if normalized in seen:
                    continue
                seen.add(normalized)
                rendered.append(f"List {normalized}")
            return ", ".join(rendered)
        if stripped.startswith("Search "):
            pattern = stripped[len("Search ") :].strip().replace("`", "\\`")
            if pattern:
                return f"Search `{pattern}`"
        return stripped

    @staticmethod
    def _split_prefixed_items(text: str, *, prefix: str) -> list[str]:
        if not text.startswith(prefix):
            return []
        remainder = text[len(prefix) :]
        separator = f", {prefix}"
        return [item.strip() for item in remainder.split(separator) if item.strip()]

    @staticmethod
    def _format_search_path(raw_path: str, *, workspace: Path | None) -> str:
        raw = raw_path.strip()
        if workspace is not None and raw == workspace.name:
            return TelegramBridge._format_read_path(".", workspace=workspace)
        return TelegramBridge._format_read_path(raw, workspace=workspace)

    @staticmethod
    def _escape_markdown_preserving_code(text: str, *, allow_basic_markdown: bool = False) -> str:
        escaped: list[str] = []
        in_code = False
        previous_char = ""
        for char in text:
            if char == "`":
                if previous_char != "\\":
                    in_code = not in_code
                escaped.append(char)
                previous_char = char
                continue
            if in_code:
                escaped.append(char)
                previous_char = char
                continue
            if char in {"\\", "["}:
                escaped.append(f"\\{char}")
                previous_char = char
                continue
            if not allow_basic_markdown and char in {"_", "*"}:
                escaped.append(f"\\{char}")
                previous_char = char
                continue
            escaped.append(char)
            previous_char = char
        return "".join(escaped)

    @staticmethod
    def _render_activity_part(text: str, *, allow_basic_markdown: bool = False) -> str:
        if "```" in text:
            return text
        return TelegramBridge._escape_markdown_preserving_code(text, allow_basic_markdown=allow_basic_markdown)

    @staticmethod
    def _format_read_path(raw_path: str, *, workspace: Path | None) -> str:
        raw = raw_path.strip()
        if not raw:
            return ""

        # Prefer explicit file URIs when present in tool titles/text.
        if "file://" in raw:
            parsed = urlparse(raw[raw.index("file://") :])
            if parsed.scheme == "file" and parsed.path:
                safe_uri_path = parsed.path.rstrip(")").replace("`", "\\`")
                return f"`{safe_uri_path}`"

        path = Path(raw).expanduser()
        if path.is_absolute():
            safe_abs_path = str(path.resolve(strict=False)).replace("`", "\\`")
            return f"`{safe_abs_path}`"
        base_workspace = workspace or Path.cwd()
        workspace_path = (base_workspace / path).resolve(strict=False)
        safe_workspace_path = str(workspace_path).replace("`", "\\`")
        return f"`{safe_workspace_path}`"

    @staticmethod
    def _path_prefix_for_kind(kind: str) -> str | None:
        if kind == "read":
            return "Read "
        if kind == "edit":
            return "Edit "
        return None

    @staticmethod
    def _format_permission_tool_title(tool_title: str) -> str:
        title = tool_title.strip()
        if not title:
            return ""
        if title.startswith("Run "):
            return TelegramBridge._normalize_activity_title(
                AgentActivityBlock(kind="execute", title=title, status="in_progress")
            )
        return title

    @staticmethod
    def _format_permission_request_text(tool_title: str) -> str:
        title = TelegramBridge._format_permission_tool_title(tool_title)
        message_parts = ["*⚠️ Permission required*"]
        if title:
            message_parts.append(TelegramBridge._render_activity_part(title))
        return "\n\n".join(message_parts)

    @staticmethod
    def _split_execute_commands(command: str) -> list[str]:
        if ", Run " not in command:
            return [command]
        commands = [part.strip() for part in command.split(", Run ")]
        if commands and all(commands):
            return commands
        return [command]

    @staticmethod
    def _format_fenced_code(text: str) -> str:
        max_backtick_run = 0
        current_run = 0
        for char in text:
            if char == "`":
                current_run += 1
                max_backtick_run = max(max_backtick_run, current_run)
                continue
            current_run = 0

        fence = "`" * max(3, max_backtick_run + 1)
        return f"{fence}\n{text}\n{fence}"

    def _activity_workspace(self, *, key: ConversationKey) -> Path:
        return self._agent_service.get_workspace(key=key) or self._config.default_workspace

    async def _bind_pending_scheduled_tasks(self, *, key: ConversationKey, anchor_message_id: int) -> None:
        if self._scheduled_task_store is None:
            return
        session_context = self._active_session_context(key=key)
        session_id = None if session_context is None else session_context[0]
        try:
            await asyncio.to_thread(
                self._scheduled_task_store.bind_unanchored_tasks,
                chat_id=key.chat_id,
                message_thread_id=key.thread_id,
                session_id=session_id,
                anchor_message_id=anchor_message_id,
            )
        except Exception:
            logger.exception(
                "Failed to bind pending scheduled tasks",
                extra={"chat_id": key.chat_id, "anchor_message_id": anchor_message_id},
            )

    @staticmethod
    def _scheduled_anchor_message_id(task: ScheduledTask) -> int:
        anchor_message_id = task.anchor_message_id
        if anchor_message_id is None:
            raise ScheduledTaskExecutionError(SCHEDULED_MISSING_ANCHOR_ERROR)
        return anchor_message_id

    async def _send_scheduled_status_message(self, *, task: ScheduledTask, text: str) -> None:
        app = self._app
        if app is None:
            raise ScheduledTaskExecutionError(APP_NOT_RUNNING_ERROR)
        await Sender.send_markdown_to_chat(
            bot=app.bot,
            key=task.key,
            text=text,
            reply_to_message_id=self._scheduled_anchor_message_id(task),
        )

    async def _execute_scheduled_notification(self, task: ScheduledTask) -> None:
        app = self._app
        if app is None:
            raise ScheduledTaskExecutionError(APP_NOT_RUNNING_ERROR)
        final_text = (task.notify_text or "Completed.").strip()
        await Sender.send_markdown_to_chat(
            bot=app.bot,
            key=task.key,
            text=final_text,
            reply_to_message_id=self._scheduled_anchor_message_id(task),
        )

    async def _execute_scheduled_prompt(self, task: ScheduledTask) -> None:
        app = self._app
        if app is None:
            raise ScheduledTaskExecutionError(APP_NOT_RUNNING_ERROR)
        if self._active_session_context(key=task.key) is None:
            message = "Could not run automatically: no active session."
            await self._send_scheduled_status_message(task=task, text=message)
            raise ScheduledTaskExecutionError(message)
        prompt_text = (task.prompt_text or "").strip()
        if not prompt_text:
            message = "Could not run automatically: scheduled prompt is empty."
            await self._send_scheduled_status_message(task=task, text=message)
            raise ScheduledTaskExecutionError(message)
        anchor_message_id = self._scheduled_anchor_message_id(task)
        lock = await self._acquire_scheduled_prompt_lock(task.key)
        try:
            session_context = self._active_session_context(key=task.key)
            session_id = None if session_context is None else session_context[0]
            with bind_log_context(key=task.key, session_id=session_id):
                logger.info("Executing scheduled prompt: %s", log_text_preview(prompt_text))
            await Sender.send_typing(app.bot, task.key)
            self._suppressed_activity_keys.add(task.key)
            try:
                reply = await self._agent_service.prompt(key=task.key, text=prompt_text)
            except AgentOutputLimitExceededError as exc:
                message = "Could not run automatically: agent output exceeded ACP stdio limit."
                await self._send_scheduled_status_message(task=task, text=message)
                raise ScheduledTaskExecutionError(message) from exc
            except Exception as exc:
                message = f"Could not run automatically: {exc}"
                await self._send_scheduled_status_message(task=task, text=message)
                raise ScheduledTaskExecutionError(message) from exc
            finally:
                self._suppressed_activity_keys.discard(task.key)

            if reply is None:
                message = "Could not run automatically: no active session."
                await self._send_scheduled_status_message(task=task, text=message)
                raise ScheduledTaskExecutionError(message)
            try:
                await self._send_agent_reply_to_chat(
                    key=task.key,
                    reply_to_message_id=anchor_message_id,
                    reply=reply,
                )
            except Exception as exc:
                message = f"Could not deliver scheduled reply: {exc}"
                await self._send_scheduled_status_message(task=task, text=message)
                raise ScheduledTaskExecutionError(message) from exc
        finally:
            lock.release()
            self._prompt_queue.schedule_drain(key=task.key, bot=app.bot)

    async def _acquire_scheduled_prompt_lock(self, key: ConversationKey) -> asyncio.Lock:
        lock = self._prompt_queue.lock(key)
        try:
            # `asyncio.Lock` has no try-acquire API. A tiny positive timeout gives
            # us effective non-blocking behavior without the race in `lock.locked()`.
            await asyncio.wait_for(lock.acquire(), timeout=SCHEDULED_PROMPT_TRY_LOCK_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise ScheduledTaskDeferredError(SCHEDULED_CHAT_BUSY_ERROR) from exc
        return lock

    async def _send_agent_reply_to_chat(
        self,
        *,
        key: ConversationKey,
        reply_to_message_id: int,
        reply: AgentReply,
    ) -> None:
        app = self._app
        if app is None:
            raise ScheduledTaskExecutionError(APP_NOT_RUNNING_ERROR)
        await Sender.send_attachments(Sender.chat(app.bot, key, reply_to_message_id=reply_to_message_id), reply)
        if reply.text.strip():
            await Sender.send_markdown_to_chat(
                bot=app.bot,
                key=key,
                text=reply.text,
                reply_to_message_id=reply_to_message_id,
            )

    @staticmethod
    def _activity_id(block: AgentActivityBlock) -> str:
        if block.activity_id:
            return block.activity_id
        return f"{block.kind}:{block.title}"
