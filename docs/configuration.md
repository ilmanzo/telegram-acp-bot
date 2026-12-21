# Configuration

telegram-acp-bot uses a three-layer configuration model. Settings are resolved in this order:

```
CLI flags  >  Environment variables  >  Config file  >  Built-in defaults
```

You can mix layers freely. A typical setup uses a config file for static values and environment variables for secrets that should not live on disk.

## Config file

The bot automatically loads configuration from the following locations (in order):

1. `./.telegram_acp_bot/config.json` (project-local)
2. `{envvar}`XDG_CONFIG_HOME`/telegram_acp_bot/config.json` (or `~/.config/telegram_acp_bot/config.json` when unset)
3. `~/.telegram_acp_bot/config.json` (legacy)

The first readable file is used. You can also specify an explicit path with `--config`.

```bash
# Automatic discovery (no --config needed if file exists)
telegram-acp-bot

# Explicit path (overrides automatic discovery)
telegram-acp-bot --config ./telegram-acp-bot.json
```

The file must be a JSON object. All keys are optional. Missing keys fall back to environment variables or built-in defaults.

### Schema

```json
{
  "telegram": {
    "bot_token": "123456:abc",
    "allowed_user_ids": [123456789],
    "allowed_usernames": ["alice", "@bob"],
    "schedule_languages": ["en", "es"]
  },
  "acp": {
    "agent_command": "npx @zed-industries/codex-acp",
    "restart_command": "uv run telegram-acp-bot --config ./telegram-acp-bot.json",
    "permission_mode": "ask",
    "permission_event_output": "stdout",
    "stdio_limit": 8388608,
    "connect_timeout": 30,
    "prompt_timeout": 900,
    "max_scheduled_tasks_per_chat": 20,
    "log_format": "text",
    "log_level": "INFO",
    "activity_mode": "normal",
    "scheduled_tasks_db": "/home/alice/.local/state/telegram-acp-bot/scheduled-tasks.sqlite3",
    "workspace": "/home/alice/projects",
    "workspace_roots": ["/home/alice/projects", "/srv/shared"]
  },
  "workspaces": {
    "job-radar": "/home/alice/projects/job-radar",
    "docs": "/srv/shared/docs"
  }
}
```

`workspaces` maps short aliases to workspace paths for the `/ws` command (also accepted under `acp.workspaces`). Without an argument, `/ws` shows a picker of the configured aliases; `/ws <alias>` starts a session in that workspace. The CLI flag `--workspace-alias ALIAS=PATH` adds or overrides an alias. Every target must still be inside the workspace roots.

### Validation

The config file is validated at startup. Invalid values (wrong types, unknown enum values) are reported as clear error messages and the bot does not start.

## Environment variables

Environment variables override any matching config file value. They are the recommended way to pass secrets like the bot token in container or CI environments.

### `.env` file

On startup the bot (and the standalone `register-commands` entrypoint) also reads a `.env` file from the **current working directory** and exports its entries as environment variables. Only `./.env` is read: parent directories are not searched, and the location of the installed package is irrelevant, so this works the same for `pip`, `uvx` and source checkouts. A missing file is ignored.

`.env` entries sit in the environment layer, below real environment variables: a variable already set in the process is never overridden by `.env`.

```{glossary}
TELEGRAM_BOT_TOKEN
  Telegram bot token (from BotFather). Required unless set via config file or `--telegram-token`.
  Prefer this variable (or the config file) over `--telegram-token`: command-line arguments are visible to
  other local users in `ps` and in shell history. See {ref}`token-hygiene`.

TELEGRAM_ALLOWED_USER_IDS
  Comma-separated allowlist of Telegram numeric user IDs.
  Example: `123456,987654`.
  This is the only authorization check, in private chats and in groups alike: it is applied to the user who
  writes or presses a button, never to the chat. Everyone else is ignored (silently in groups). At least one
  allowed user ID or username is required: the bot refuses to start with an empty allowlist. CLI flags take
  precedence over these variables, which take precedence over the config file.
  See {ref}`groups-and-topics`.

TELEGRAM_ALLOWED_USERNAMES
  Comma-separated allowlist of Telegram usernames.
  Usernames are normalized to lowercase and can include or omit `@`.
  Example: `alice,@bob`.

ACP_SCHEDULE_LANGUAGES
  Comma-separated language codes used when parsing natural-language `/schedule` times.
  Default: `en,es`.
  Example: `es,en`.

ACP_AGENT_COMMAND
  Command line used to launch the ACP agent process.
  Examples: `npx @zed-industries/codex-acp`, `uv run examples/echo_agent.py`.
  Required unless set via config file or `--agent-command`.

ACP_RESTART_COMMAND
  Optional command used by `/restart` to relaunch the bot process.
  Recommended when you run with `uv run ...` and need to preserve its flags.

ACP_PERMISSION_MODE
  Default permission policy for ACP tool calls.
  Allowed values: `ask`, `approve`, `deny`.
  In `ask` mode, tool calls the bot classifies as read-only (read/search/think kinds, or simple read-only shell commands such as `cat`, `grep` or `git status`) run without a prompt. `deny` rejects every tool call that is not already auto-approved, including those read-only calls. Read-only classification is a convenience, not a sandbox.

ACP_PERMISSION_EVENT_OUTPUT
  Permission/tool event log output mode.
  Allowed values: `stdout`, `off`.

ACP_STDIO_LIMIT
  Maximum size in bytes of a single JSON line the agent may write to stdout.
  The bot enforces it itself, whatever `agent-client-protocol` version is installed.
  A longer line closes the ACP connection and the prompt fails with an "Agent output exceeded ACP stdio limit" message.
  Increase this if the agent emits very large JSON lines.
  Must be a positive integer (default `8388608`); anything else, such as `8M`, is rejected at startup with an error naming the variable.

ACP_CONNECT_TIMEOUT
  Timeout in seconds for ACP initialize/new_session handshake.
  Must be a positive, finite number (default `30`); `0`, negative values, `nan`, `inf` or non-numeric text are rejected at startup with an error naming the variable.

ACP_PROMPT_TIMEOUT
  Optional inactivity timeout in seconds for a running prompt. Default: unset, which means **off** (a hung agent then holds its conversation until `/cancel` or `/stop`).
  When the agent shows no sign of life for this long, the bot sends ACP `session/cancel`. An agent that honours it ends the prompt and the session stays usable.
  An agent that is still stuck 10 seconds later is considered hung: its process group is stopped and the session is closed, so the user must run `/new` or `/resume`. Either way the user gets a message in the conversation, and a prompt queued behind the stuck one runs next.
  "Activity" is any ACP `session/update` (message chunk, tool call, plan, ...). The clock restarts on each of them, so an agent that streams for an hour is never cut off. It does not run while a permission request waits for the user's answer, and restarts when the answer arrives.
  A long silent step, such as one build or test run that reports nothing for ten minutes, does look idle: pick a value above the longest silence you expect (for example `900`).
  Must be a positive, finite number; `0`, negative values, `nan`, `inf` or non-numeric text are rejected at startup with an error naming the variable.

ACP_WORKSPACE_ROOTS
  Directories under which every workspace must live, separated by the OS path separator (`:` on Linux and macOS).
  Applies to `/new`, `/resume`, `/restart N [workspace]`, to sessions listed for resuming, and to the files the MCP attachment tool may read.
  Symlinks, `..` and `~` are resolved first, so a path is allowed only if its real location is a root or inside one.
  Default: the default workspace (`--workspace`) alone.
  Set a root of `/` to disable confinement. See {ref}`workspace-roots`.

ACP_LOG_LEVEL
  Application log level.
  Common values: `DEBUG`, `INFO`, `WARNING`, `ERROR`.

ACP_LOG_FORMAT
  Application log format.
  Allowed values: `text`, `json`.

ACP_ACTIVITY_MODE
  Controls how intermediate agent activity events are shown in Telegram.
  Allowed values: `normal`, `compact`, `verbose`.
  `normal` (default) emits each visible activity event as its own message.
  `compact` collapses all events into a single in-place status message
  that is replaced by the final answer when the agent responds.
  `verbose` streams append-only updates in place for active reply text and
  tool activity, and then finalizes those messages when the prompt completes.

ACP_SCHEDULED_TASKS_DB
  Path to the SQLite database used for deferred follow-up tasks.

ACP_MAX_SCHEDULED_TASKS_PER_CHAT
  Maximum number of scheduled tasks per chat that may be `pending` or `running` at the same time.
  The cap counts the whole chat: the topics of a group share it.
  The cap covers tasks created by the agent through the MCP `schedule_task` tool and by the `/schedule` command; a task that finished or was cancelled no longer counts.
  A request over the cap is refused with an error that states the limit. See {ref}`scheduling-limits`.
  Must be a positive integer (default `20`); anything else is rejected at startup with an error naming the variable.
  The bot passes the value on to the internal MCP server, so you do not set it there yourself.

ACP_TELEGRAM_CHANNEL_ALLOW_PATH
  Enables `path` inputs for the internal MCP `telegram_send_attachment` tool.
  Disabled by default. Set to `1` (or `true`/`yes`/`on`) only when file-path inputs are trusted.

ACP_TELEGRAM_CHANNEL_STATE_FILE
  Path to the MCP channel shared state file (`session_id -> chat_id`, plus last active session).
  Usually injected by the bot runtime for the internal MCP server.

ACP_TELEGRAM_BOT_TOKEN
  Telegram bot token used by the internal MCP server when sending attachments.
  Usually injected by the bot runtime for the internal MCP server.
```

## CLI flags

CLI flags take the highest priority and override both environment variables and the config file. Run `telegram-acp-bot --help` for the full list.

Key flags that map to config file or environment variable equivalents:

| CLI flag | Env var | Config key |
|---|---|---|
| `--config` | — | — |
| `--telegram-token` | `TELEGRAM_BOT_TOKEN` | `telegram.bot_token` |
| `--allowed-user-id` | `TELEGRAM_ALLOWED_USER_IDS` | `telegram.allowed_user_ids` |
| `--allowed-username` | `TELEGRAM_ALLOWED_USERNAMES` | `telegram.allowed_usernames` |
| `--schedule-language` | `ACP_SCHEDULE_LANGUAGES` | `telegram.schedule_languages` |
| `--workspace` | — | `acp.workspace` |
| `--workspace-roots` | `ACP_WORKSPACE_ROOTS` | `acp.workspace_roots` |
| `--workspace-alias` | — | `workspaces` |
| `--scheduled-tasks-db` | `ACP_SCHEDULED_TASKS_DB` | `acp.scheduled_tasks_db` |
| `--agent-command` | `ACP_AGENT_COMMAND` | `acp.agent_command` |
| `--restart-command` | `ACP_RESTART_COMMAND` | `acp.restart_command` |
| `--permission-mode` | `ACP_PERMISSION_MODE` | `acp.permission_mode` |
| `--permission-event-output` | `ACP_PERMISSION_EVENT_OUTPUT` | `acp.permission_event_output` |
| `--acp-stdio-limit` | `ACP_STDIO_LIMIT` | `acp.stdio_limit` |
| `--acp-connect-timeout` | `ACP_CONNECT_TIMEOUT` | `acp.connect_timeout` |
| `--acp-prompt-timeout` | `ACP_PROMPT_TIMEOUT` | `acp.prompt_timeout` |
| `--log-format` | `ACP_LOG_FORMAT` | `acp.log_format` |
| — | `ACP_LOG_LEVEL` | `acp.log_level` |
| `--max-scheduled-tasks-per-chat` | `ACP_MAX_SCHEDULED_TASKS_PER_CHAT` | `acp.max_scheduled_tasks_per_chat` |
| `--activity-mode` / `-m` | `ACP_ACTIVITY_MODE` | `acp.activity_mode` |

(workspace-roots)=
## Workspace roots

Workspaces are confined. A workspace chosen with `/new`, `/resume` or `/restart N [workspace]` is accepted only if its real location, after resolving `~`, relative paths, `..` and symlinks, is one of the configured roots or inside one. A rejected path creates nothing on disk, and the reply lists the allowed roots.

```text
/new /
Invalid workspace: `/` is outside the allowed workspace roots: `/home/alice/projects`
```

Rules:

- **Default**: when nothing is configured, the only root is the default workspace (`--workspace` / `acp.workspace`, the current directory if unset). Directories created by `/new` therefore live under it.
- **Several roots**: repeat `--workspace-roots`, separate paths with the OS path separator in {term}`ACP_WORKSPACE_ROOTS` or in one `--workspace-roots` value, or use a list in `acp.workspace_roots`. Precedence is CLI flag, then environment variable, then config file, then the default.
- **Default workspace**: it must be inside the roots. The bot refuses to start otherwise.
- **Missing roots** are fine: a root that does not exist yet is created on first use like any other workspace.
- **Resuming**: sessions whose stored workspace is outside the roots are not listed, and loading one is refused.
- **Attachments**: with {term}`ACP_TELEGRAM_CHANNEL_ALLOW_PATH` enabled, the MCP `path` input may only read files inside the roots and only up to 50 MiB. Larger files, or files outside the roots, are refused; use `data_base64` otherwise.

```{warning}
Breaking change: earlier versions accepted any path. If you relied on `/new /some/where/else`, add that directory to the roots. To restore the old unrestricted behaviour, set a root of `/` (for example `ACP_WORKSPACE_ROOTS=/`). That lets any allowed Telegram user, and the agent through approved tool calls, use any directory the bot user can access, and makes the `file://` attachment guard and the MCP `path` guard meaningless.
```

Known limits: confinement covers where the agent is started and which files the bot sends on its behalf. It does not sandbox the agent process itself, which can still read whatever the bot user can read through its own tools. Use the agent's own sandbox for that. The path check and the directory creation are not atomic; the bot re-checks the path after creating it, but another process of the same user racing with symlinks could still leave an empty directory outside the roots.

## Migration guide

### From `.env` to `config.json`

If you currently use a `.env` file:

```ini
TELEGRAM_BOT_TOKEN=123456:abc
TELEGRAM_ALLOWED_USER_IDS=123456789
ACP_AGENT_COMMAND=npx @zed-industries/codex-acp
ACP_PERMISSION_MODE=approve
```

The equivalent config file is:

```json
{
  "telegram": {
    "bot_token": "123456:abc",
    "allowed_user_ids": [123456789]
  },
  "acp": {
    "agent_command": "npx @zed-industries/codex-acp",
    "permission_mode": "approve"
  }
}
```

Then run:

```bash
telegram-acp-bot --config ./telegram-acp-bot.json
```

### Mixed setup (env override for secrets)

Keep the token in the environment and everything else in the config file:

```json
{
  "telegram": {
    "allowed_user_ids": [123456789]
  },
  "acp": {
    "agent_command": "npx @zed-industries/codex-acp"
  }
}
```

```bash
TELEGRAM_BOT_TOKEN=123456:abc telegram-acp-bot --config ./telegram-acp-bot.json
```

The environment variable wins over the config file for `bot_token`, so you can rotate the token without touching the file.

(token-hygiene)=
## Keeping the bot token out of logs

The bot masks the Telegram token (as `<redacted>`) before it writes logs:

- The restart messages logged on `/restart` hide the value of `--telegram-token` (also in the
  `--telegram-token=VALUE` form and as an abbreviated flag), `NAME=value` arguments whose name contains
  `TOKEN`, `SECRET` or `PASSWORD`, and any occurrence of the configured token in the restart command.
- Every log handler configured by the bot also masks the configured token and Telegram `bot<token>` URL
  segments in messages and tracebacks. `httpx` request lines, which contain such URLs, are additionally
  kept at warning level.

Redaction cannot hide the token from `ps`, shell history or a service manager's unit file. Set
{term}`TELEGRAM_BOT_TOKEN` in the environment, a `.env` file or the config file instead of passing `--telegram-token`.

## MCP behavior

The bot always advertises an internal MCP stdio server named `telegram-channel`
to the ACP agent. No extra configuration is required.

For adding external MCP servers, see {doc}`mcp`.

(mcp-channel-environment-variables)=
## MCP channel environment variables

- {term}`ACP_TELEGRAM_CHANNEL_ALLOW_PATH` controls whether MCP attachment delivery accepts `path` input.
  Default behavior is disabled, so agents must use `data_base64`.
- {term}`ACP_TELEGRAM_CHANNEL_STATE_FILE` points to runtime state used to resolve session routing for MCP calls.
- {term}`ACP_TELEGRAM_BOT_TOKEN` is the token consumed by the MCP server when calling Telegram Bot API.
- {term}`ACP_MAX_SCHEDULED_TASKS_PER_CHAT` is injected by the bot so the `schedule_task` tool applies the same cap as `/schedule`. When it is missing, the default applies; an invalid value makes the tool return an error.
- `ACP_TELEGRAM_CHANNEL_WORKSPACE_ROOTS` holds the resolved workspace roots (see {ref}`workspace-roots`), separated by the OS path separator. The bot injects it into the internal MCP server; do not set it yourself. When it is missing or empty, `path` input is refused.

Security notes:

- Keep {term}`ACP_TELEGRAM_CHANNEL_ALLOW_PATH` disabled unless your agent is trusted to read local files. When enabled, reads are limited to the {ref}`workspace roots <workspace-roots>` and to 50 MiB per file.
- {term}`ACP_TELEGRAM_CHANNEL_STATE_FILE` and {term}`ACP_TELEGRAM_BOT_TOKEN` are typically managed by the bot process and should not be shared across unrelated runtimes.
