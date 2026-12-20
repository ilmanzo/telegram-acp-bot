# Deployment

This guide shows how to keep the bot running on a server or a workstation: as a container, or as a systemd user service. Both recipes live in the repository (the [`Dockerfile`](https://github.com/mgaitan/telegram-acp-bot/blob/main/Dockerfile) and the [`deploy/`](https://github.com/mgaitan/telegram-acp-bot/tree/main/deploy) directory) and share one settings file.

(deployment-facts)=
## What the bot needs from its host

| What | Where | Persist it? |
|---|---|---|
| Bot token, allowed users, agent command | Environment variables ({term}`TELEGRAM_BOT_TOKEN`, {term}`TELEGRAM_ALLOWED_USER_IDS`, {term}`ACP_AGENT_COMMAND`) or a config file | In a file with mode `0600` |
| Scheduled tasks (SQLite) | `$XDG_STATE_HOME/telegram-acp-bot/scheduled-tasks.sqlite3`, or `~/.local/state/telegram-acp-bot/...` when unset; override with {term}`ACP_SCHEDULED_TASKS_DB` | **Yes.** Pending follow-ups are lost without it |
| Optional config file | `$XDG_CONFIG_HOME/telegram_acp_bot/config.json` (note the underscores) | Yes, if you use one |
| MCP channel state | `telegram-acp-bot-mcp-state-<pid>.json` in the temporary directory (`$TMPDIR`, `/tmp`) | No. Rewritten for each process |
| Workspaces | Any directory inside {term}`ACP_WORKSPACE_ROOTS`. The default workspace is the current directory unless you pass `--workspace` | Yes, it is the agent's work |
| Agent login and sessions | Whatever the agent keeps in the home directory (for example `~/.codex`, `~/.claude`, `~/.npm`) | **Yes.** `/resume` is answered by the agent from its own storage |

The bot keeps the mapping from chats to active sessions in memory only. After a restart, a chat has no active session until it sends a prompt or uses `/resume`.

(deployment-restart)=
### `/restart` and process supervisors

`/restart` does not make the process exit. The bot stops polling and replaces itself with `execv` (or runs {term}`ACP_RESTART_COMMAND` when set), so the process keeps its PID and a supervisor sees nothing. The exit code `75` that the bot uses internally never reaches the supervisor.

What a supervisor does see:

| Exit | Cause |
|---|---|
| `0` | Normal stop (`SIGTERM`, `SIGINT`) |
| `1` | Runtime failure: a token rejected by Telegram, a crash, or a failed re-exec after `/restart` |
| `2` | Missing or invalid settings (reported on the command line) |

So both recipes restart on failure only: `Restart=on-failure` in systemd, `restart: unless-stopped` for containers. A stop you asked for stays stopped. A wrong token or a missing setting fails at every start, so the recipes delay restarts, and systemd gives up after five failures in five minutes.

The re-exec inherits the process environment, so changes to `bot.env` need a service restart, not `/restart`. It also upgrades nothing in a container: to upgrade, rebuild the image and recreate the container. Do not set {term}`ACP_RESTART_COMMAND` for these recipes.

## Settings file

Both recipes read the same file, [`deploy/bot.env.example`](https://github.com/mgaitan/telegram-acp-bot/blob/main/deploy/bot.env.example). Lines are plain `KEY=value`, with no `export` and no quotes. See {doc}`configuration` for every variable.

```{literalinclude} ../deploy/bot.env.example
:language: bash
```

An allowlist ({term}`TELEGRAM_ALLOWED_USER_IDS` or {term}`TELEGRAM_ALLOWED_USERNAMES`) is required: the bot refuses to start without one. `ACP_LOG_FORMAT=json` is recommended: the default text format is laid out for a terminal and wraps at 80 columns in a log collector.

(deployment-container)=
## Container

The image is built from the repository; no image is published yet. It works with Podman and Docker.

```bash
git clone https://github.com/mgaitan/telegram-acp-bot && cd telegram-acp-bot
podman build -t telegram-acp-bot .

install -m 0600 deploy/bot.env.example bot.env    # then edit bot.env
podman run -d --name telegram-acp-bot --init \
  --env-file bot.env \
  -v bot-home:/home/bot -v bot-workspace:/workspace \
  --restart unless-stopped \
  telegram-acp-bot
```

The image:

- is based on `python:3.14-slim-trixie`, and takes `uv` from its official image. Both are pinned by tag and digest: update them together when you bump a tag. Python 3.14 is the version the project develops against; 3.12 and later are supported;
- installs the project and its locked, non-development dependencies (`uv sync --locked --no-dev`) in a build stage, and copies only the virtual environment to the final image. No `uv`, build cache or build tool is left in it;
- runs as the non-root user `bot` (UID 1000), with `ENTRYPOINT ["telegram-acp-bot"]` and `CMD ["--workspace", "/workspace"]`, so `--help` and `--version` work as usual;
- contains no secret: pass the settings at run time;
- declares two volumes: `/home/bot` and `/workspace`.

| Path in the container | Content | Variable |
|---|---|---|
| `/home/bot` | `HOME`. Holds `.local/state/telegram-acp-bot/` (scheduled-tasks DB), `.config/telegram_acp_bot/config.json` and the agent's own data | `XDG_STATE_HOME`, `XDG_CONFIG_HOME` |
| `/workspace` | Default workspace and the only workspace root | `ACP_WORKSPACE_ROOTS=/workspace` |
| `/tmp` | MCP state file | `TMPDIR` |
| `/app` | Working directory, owned by root. The bot reads `./.env` and `./.telegram_acp_bot/config.json` from it, so keeping it read-only stops the agent from planting them | |

The default workspace comes from `CMD`. If you pass your own arguments (`command:` in compose), repeat `--workspace /workspace`.

To use a host directory instead of a named volume, mind who owns it: the user inside is UID 1000.

```bash
# rootless Podman: re-own the directory for the container user (Z relabels it on SELinux hosts)
podman run ... -v ./projects:/workspace:U,Z telegram-acp-bot
# Docker: make UID 1000 the owner of the host directory
sudo chown 1000:1000 ./projects
```

The root file system can be read-only: the bot writes only to `/home/bot`, `/workspace` and `/tmp`, so `--read-only --tmpfs /tmp` works. Podman mounts a `/tmp` tmpfs by itself, Docker does not.

### Compose

[`deploy/compose.yaml`](https://github.com/mgaitan/telegram-acp-bot/blob/main/deploy/compose.yaml) is the same recipe, plus a read-only root file system, no capabilities and `no-new-privileges`.

```{literalinclude} ../deploy/compose.yaml
:language: yaml
```

```bash
install -m 0600 deploy/bot.env.example deploy/bot.env    # then edit deploy/bot.env
docker compose -f deploy/compose.yaml up -d --build     # or: podman compose -f ...
docker compose -f deploy/compose.yaml logs -f
```

`init: true` (`--init`) matters: the agent starts child processes, and the bot, as PID 1, would not reap the ones that outlive their parent.

(deployment-agent-image)=
### Add an agent

The image holds the bot only. The agent in {term}`ACP_AGENT_COMMAND` must exist inside the container, and most adapters need Node.js (`npx`). Derive an image from the base one:

```dockerfile
FROM telegram-acp-bot
USER root
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nodejs npm git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
USER bot
```

```bash
podman build -t telegram-acp-bot-node -f Dockerfile.node .
```

Then run `telegram-acp-bot-node`, or set `image:` in the compose file. Debian trixie ships Node.js 20: if your agent needs a newer one, install it from the vendor's repository in the same `RUN`. For an agent distributed as a binary, `COPY` it to `/usr/local/bin`. Put the agent's API keys in `bot.env` and keep `/home/bot` on a volume, so `npx` caches and agent logins survive a restart of the container.

Agents that sandbox themselves (for example with `bubblewrap`) often cannot do so inside a container, and the default seccomp profile or `no-new-privileges` may add to that. See {doc}`agents` for the agent's own sandbox options. The container is then the sandbox: loosen the agent's own setting, not the container's.

(deployment-systemd)=
## systemd user service

Run the bot as your own user, with no root and no system-wide unit.

```bash
uv tool install telegram-acp-bot                     # puts the executable in ~/.local/bin
install -D -m 0644 deploy/systemd/telegram-acp-bot.service ~/.config/systemd/user/telegram-acp-bot.service
install -D -m 0600 deploy/bot.env.example ~/.config/telegram-acp-bot/env      # then edit it
systemctl --user daemon-reload
systemctl --user enable --now telegram-acp-bot
loginctl enable-linger "$USER"                       # start at boot, keep running after logout
```

Without `enable-linger`, your user manager and the bot stop when your last session ends. Run the `uv tool install` and `install` commands from a clone of the repository, or fetch the two files from it.

```{literalinclude} ../deploy/systemd/telegram-acp-bot.service
:language: ini
```

Notes:

- **Restart policy.** `Restart=on-failure` with `RestartSec=10` follows {ref}`the exit codes above <deployment-restart>`. `Restart=always` would also restart the bot after a clean exit, such as a `SIGTERM` sent from outside systemd, and the bot never exits cleanly by itself. After the start limit trips, run `systemctl --user reset-failed telegram-acp-bot` and start it again.
- **State directory.** `StateDirectory=telegram-acp-bot` creates `$XDG_STATE_HOME/telegram-acp-bot` (`~/.local/state/telegram-acp-bot`), where the bot looks for its database. It needs systemd 254 or newer. On older versions, drop the line and run `mkdir -p ~/.local/state/telegram-acp-bot`.
- **Settings file.** `EnvironmentFile=` keeps the token out of the unit file and the command line. Its values override the `Environment=` lines of the unit. Keep it at mode `0600`.
- **Workspace.** `--workspace` and `ACP_WORKSPACE_ROOTS` in the unit must agree: the default workspace has to be inside the roots, or the bot refuses to start. Separate several roots with `:`. The directory is created by `/new` when it does not exist.
- **Hardening.** The sandbox options in the unit work in a user manager without privileges. `ProtectHome=`, `ProtectSystem=strict`, `MemoryDenyWriteExecute=` and `RestrictNamespaces=` are left out on purpose: they would stop the agent from writing to your home, running Node.js, or sandboxing its own tools. The agent still has all your permissions inside your home directory.
- **Working directory.** It is the state directory, so a `.env` or a `.telegram_acp_bot/` in your home directory is not picked up by mistake.

## Logging

| Where | Command |
|---|---|
| systemd | `journalctl --user -u telegram-acp-bot -f`. For structured logs: `journalctl --user -u telegram-acp-bot -o cat \| jq .` |
| Container | `podman logs -f telegram-acp-bot`, or `docker compose logs -f` |

Both runtimes capture the output of the bot. With `ACP_LOG_FORMAT=json`, each line is a JSON object with the fields described in {ref}`logging-and-traceability` (`chat_id`, `session_id`, `prompt_cycle_id`, ...). Set {term}`ACP_LOG_LEVEL` to `DEBUG` to diagnose the start of the agent. The bot masks the Telegram token in its own log lines (see {ref}`token-hygiene`).

## Health

The bot has no health or readiness endpoint, heartbeat file or metrics, and the image defines no `HEALTHCHECK`. A process check would add nothing: the container stops when the process dies, and the restart policy handles that. A process that runs but no longer receives Telegram updates is not detected by either recipe. The Telegram library retries network errors on its own. For more, the only end-to-end check today is a periodic message sent to the bot from a monitoring account.

## Security notes

- **Token.** Keep it in the `0600` settings file, a `.env` file or a secret store. Do not pass it with `-e TELEGRAM_BOT_TOKEN=...`, `--telegram-token`, `Environment=` or the `environment:` key of the compose file: those end up in shell history, `ps`, `systemctl show` or your repository. Anyone who can run `docker inspect` or `podman inspect` still sees the environment of a container. The repository ignores `deploy/bot.env`.
- **The agent inherits the environment.** The bot starts the agent with its whole environment, token included, and the agent can run commands as the same user. Treat everyone who can talk to the agent as holding the token, and keep the allowlist short. Rotate the token with BotFather if you suspect a leak.
- **Non-root.** The container user has no sudo and no capabilities, and the root file system and `/app` are not writable by it. The agent still has full access to `/home/bot`, `/workspace` and the network, with the privileges of the container.
- **Workspace roots.** The container sets {term}`ACP_WORKSPACE_ROOTS` to `/workspace`, so `/new` cannot point elsewhere. Confinement covers where the agent starts, not what it can read: the container boundary does that. Do not set a root of `/`, and do not mount the Docker or Podman socket or sensitive host directories into the container.
- **Permission mode.** {term}`ACP_PERMISSION_MODE` `ask` (the default) makes you approve each tool call. `approve` leaves those decisions to the agent: use it only inside a boundary you trust.
- **Bind mounts.** The agent reads and writes any host directory you mount as `/workspace`. Mount only what it should touch.
