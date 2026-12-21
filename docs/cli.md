# CLI Reference

The bot entrypoint is `telegram-acp-bot`.

```{richterm} env PYTHONPATH=../src uv run -m telegram_acp_bot --help
:hide-command: true
```

## Arguments

- `--telegram-token`
  Default: {term}`TELEGRAM_BOT_TOKEN`.
  Required if {term}`TELEGRAM_BOT_TOKEN` is not set.
  The value is visible in `ps`; prefer the environment variable. See {ref}`token-hygiene`.

- `--agent-command`
  Default: {term}`ACP_AGENT_COMMAND`.
  Required if {term}`ACP_AGENT_COMMAND` is not set.

- `--restart-command`
  Default: {term}`ACP_RESTART_COMMAND`.
  Optional command used by `/restart` to relaunch the process.

- `--scheduled-tasks-db`
  Default: {term}`ACP_SCHEDULED_TASKS_DB`.
  SQLite database path used for deferred scheduled follow-ups.

- `--allowed-user-id`
  Repeatable allowlist of Telegram user IDs.
  At least one allowlist entry is required across IDs/usernames.

- `--allowed-username`
  Repeatable allowlist of Telegram usernames.
  `@` prefix is optional; values are normalized to lowercase.
  At least one allowlist entry is required across IDs/usernames.

- `--workspace`
  Default workspace used by `/new` when no workspace path is provided.
  It must be inside the workspace roots.

- `--schedule-language`
  Default: {term}`ACP_SCHEDULE_LANGUAGES` (`en,es`).
  Repeatable language code accepted by natural-language `/schedule` parsing.

- `--workspace-alias`
  Repeatable `ALIAS=PATH` workspace alias for `/ws`, e.g. `--workspace-alias job-radar=/srv/job-radar`.
  Overrides an alias with the same name from the `workspaces` config key.

- `--workspace-roots`
  Default: {term}`ACP_WORKSPACE_ROOTS`, otherwise the default workspace alone.
  Directory under which every workspace must live; symlinks and `..` are resolved first.
  Repeat the flag or separate paths with the OS path separator. Use `/` to disable confinement.
  See {ref}`workspace-roots`.

- `--permission-mode`
  Default: {term}`ACP_PERMISSION_MODE`.
  Allowed values: `ask`, `approve`, `deny`.

- `--permission-event-output`
  Default: {term}`ACP_PERMISSION_EVENT_OUTPUT`.
  Allowed values: `stdout`, `off`.

- `--acp-stdio-limit`
  Default: {term}`ACP_STDIO_LIMIT`.
  Asyncio stdio reader limit in bytes. Must be a positive integer.

- `--acp-connect-timeout`
  Default: {term}`ACP_CONNECT_TIMEOUT`.
  Timeout in seconds for ACP `initialize` + `new_session` handshake. Must be a positive, finite number.

- `--acp-prompt-timeout`
  Default: {term}`ACP_PROMPT_TIMEOUT` (off when unset).
  Seconds without agent activity after which a prompt is cancelled; an agent that ignores the cancellation is stopped. Must be a positive, finite number. See {ref}`prompt-timeout`.

- `--max-scheduled-tasks-per-chat`
  Default: {term}`ACP_MAX_SCHEDULED_TASKS_PER_CHAT`.
  Maximum number of pending or running scheduled tasks per chat. Must be a positive integer. See {ref}`scheduling-limits`.

- `--log-format`
  Default: {term}`ACP_LOG_FORMAT`.
  Allowed values: `text`, `json`.

- `-m`, `--activity-mode`
  Default: {term}`ACP_ACTIVITY_MODE`.
  Allowed values: `normal`, `compact`, `verbose`.
  In `normal`, the bot sends activity/tool updates as separate messages without
  streaming edits.
  In `compact`, the bot keeps a single in-progress reply message per prompt,
  updates that message in place, and keeps the normal activity emoji in the
  message text while work is in progress.
  In `verbose`, the bot streams append-only updates in place for active reply
  text and tool activity, then finalizes the same message when possible.

- `-V`, `--version`
  Print CLI version and exit.

## Notes

- `/restart` behavior:
  - If {term}`ACP_RESTART_COMMAND` (or `--restart-command`) is set, that command is executed.
  - Otherwise, the bot re-execs itself using `sys.executable + sys.argv`.
  - It requires an active session and reports session context (`session_id`, `workspace`) in the response.
  - `/restart N [workspace]` selects and loads a resumable session in-process (no process relaunch) and replies with a resume acknowledgment instead of a relaunch message.
- Access control behavior:
  - Configure at least one allowlist entry via `--allowed-user-id`, `--allowed-username`,
    {term}`TELEGRAM_ALLOWED_USER_IDS`, or {term}`TELEGRAM_ALLOWED_USERNAMES`.
- MCP behavior:
  - `telegram-acp-bot` always advertises an internal MCP stdio server (`telegram-channel`) to the ACP agent.

## register-commands

Register (or delete) the bot's slash commands in Telegram via `setMyCommands`.

```bash
telegram-acp-bot register-commands --telegram-token <TOKEN> [options]
```

### Options

- `--telegram-token`
  Default: {term}`TELEGRAM_BOT_TOKEN`.
  Required if {term}`TELEGRAM_BOT_TOKEN` is not set.

- `--scope`
  BotCommandScope to target.
  Allowed values: `default`, `all_private_chats`, `all_group_chats`, `all_chat_administrators`.
  Default: `default` (global scope for all users).

- `--language-code`
  IETF language code for language-specific registration (e.g. `en`, `es`).
  Omit to register for all languages.

- `--dry-run`
  Print the commands that would be registered without calling the Telegram API.

- `--delete`
  Delete registered commands for the given scope/language instead of setting them
  (`deleteMyCommands`). Useful for cleanup flows.

### Examples

Register commands for all users (default scope):

```bash
telegram-acp-bot register-commands --telegram-token "$TELEGRAM_BOT_TOKEN"
```

Preview what would be registered without calling the API:

```bash
telegram-acp-bot register-commands --telegram-token "$TELEGRAM_BOT_TOKEN" --dry-run
```

Register commands only for private chats in English:

```bash
telegram-acp-bot register-commands \
  --telegram-token "$TELEGRAM_BOT_TOKEN" \
  --scope all_private_chats \
  --language-code en
```

Delete all registered commands for the default scope:

```bash
telegram-acp-bot register-commands --telegram-token "$TELEGRAM_BOT_TOKEN" --delete
```

### Notes

- Command definitions are sourced from the codebase constant
  `telegram_acp_bot.telegram.constants.BOT_COMMANDS`.  Running `register-commands` is idempotent —
  it is safe to call multiple times.
- Exit code `0` on success; `1` on Telegram API error.
