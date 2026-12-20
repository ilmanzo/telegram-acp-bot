# syntax=docker/dockerfile:1
#
# telegram-acp-bot container image. See docs/deployment.md.
#
#   podman build -t telegram-acp-bot .
#   podman run --rm --init --env-file bot.env -v tab-home:/home/bot -v tab-workspace:/workspace telegram-acp-bot

FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.14-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76 AS build

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /src

# Dependencies first: this layer is reused until pyproject.toml or uv.lock change.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# The project itself, installed as a regular (non-editable) package.
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.14-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

LABEL org.opencontainers.image.title="telegram-acp-bot" \
      org.opencontainers.image.description="Telegram bot that talks to AI agents over the Agent Client Protocol" \
      org.opencontainers.image.source="https://github.com/mgaitan/telegram-acp-bot" \
      org.opencontainers.image.licenses="BSD-3-Clause"

RUN useradd --uid 1000 --create-home --home-dir /home/bot --shell /usr/sbin/nologin bot \
    && install -d -o bot -g bot /workspace

COPY --from=build /opt/venv /opt/venv

# State (scheduled-tasks SQLite DB) goes to $XDG_STATE_HOME/telegram-acp-bot/ and the optional config
# file is looked up in $XDG_CONFIG_HOME/telegram_acp_bot/. Both live under the home volume, next to
# the login and session data of the ACP agent.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/bot \
    XDG_STATE_HOME=/home/bot/.local/state \
    XDG_CONFIG_HOME=/home/bot/.config \
    ACP_WORKSPACE_ROOTS=/workspace

# The working directory stays root-owned and read-only for the bot user: the bot reads `./.env` and
# `./.telegram_acp_bot/config.json` from it, so the agent must not be able to plant them. The
# workspace is passed explicitly instead.
WORKDIR /app
RUN chown root:root /app && chmod 755 /app

USER bot
VOLUME ["/home/bot", "/workspace"]

ENTRYPOINT ["telegram-acp-bot"]
CMD ["--workspace", "/workspace"]
