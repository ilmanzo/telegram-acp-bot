# How To Use The Bot From Telegram

This guide shows the main command flow for day-to-day usage.

## 1. Start working (implicit session)

Send a normal prompt. If the chat has no active session, the bot creates one automatically in the default workspace.

Example:

```text
Please review the latest commit and suggest a fix.
```

You can also attach images/documents; the bot forwards them to ACP prompt input.

Editing a message or command after sending it does not run it again; send a new message instead.

When the agent replies with images or files, each one is sent on its own before the text. If Telegram rejects an image as a photo (for example, too large), the bot sends it as a document instead. If an attachment still cannot be sent, the failure is logged and the text reply is delivered anyway. If a reply cannot be formatted as Markdown, it is sent as plain text split into messages that fit Telegram's length limit. Long replies stay in the chat, split across up to eight messages. Only when a reply needs more than eight messages does the bot send its first part inline and attach the full text as a `.txt` or `.diff` document.

## 2. Start or switch sessions with `/new`

Create a session in the default workspace:

```text
/new
```

Create a session in a specific workspace:

```text
/new /home/user/project
```

The bot will reply with the ACP `session_id` and workspace path.

The path must be inside the configured workspace roots (by default, the default workspace). Anything else, such as `/` or `../..`, is refused with a message listing the allowed roots. See {ref}`workspace-roots`.

Use `/new` when you want a different session/workspace than the current one.

The new agent is started first and replaces the current one only once it is ready.
If it fails to start, the current session stays active and keeps working.

### Switch workspaces with `/ws`

Configure workspace aliases in the config file:

```json
{
  "workspaces": {
    "job-radar": "/home/user/projects/job-radar",
    "docs": "/home/user/docs"
  }
}
```

or on the command line with `--workspace-alias job-radar=/home/user/projects/job-radar`.
Then `/ws` shows a picker of the aliases and `/ws job-radar` starts a new session in that workspace
(an absolute path inside the workspace roots works directly too).

## 3. Resume an existing ACP session

List resumable sessions and pick one from buttons:

```text
/resume
```

Resume by list index (0-based, where `0` is the most recent):

```text
/resume 0
```

List resumable sessions for a specific workspace:

```text
/resume /home/user/project
```

This resumes the most recent session in that workspace.

When you tap a button, the bot calls ACP `session/load` and switches the active conversation for that chat.

Only the buttons from the latest `/resume` in a chat work, and only once. If you tap a button from an older `/resume` message, or tap a second time after a session was resumed, the bot answers `Selection expired. Run /resume again.` and loads nothing. If loading fails, the same buttons stay usable so you can retry.

`/resume` accepts either an index or a workspace path (not both in the same command).

If your agent does not support ACP `session/list`, `/resume` will report it.

Like `/new`, `/resume` keeps the current session active if the selected session cannot be loaded.

## 4. Inspect current session

```text
/session
```

Shows the active session workspace.

Show what the agent of this conversation is doing:

```text
/status
```

Shows the session id and workspace, the agent program name, PID, uptime and memory (RSS), whether a prompt is running, the queued prompt (`0/1` or `1/1`), the pending scheduled tasks, the prompt timeout and the permission mode. In a forum topic it describes that topic's session only. It does not show the agent's arguments or environment. Uptime counts from the moment the session became ready. Memory is only read on Linux and is `n/a` elsewhere; it covers the agent process itself, not child processes such as MCP servers.

## 5. Cancel, stop, and clear

Cancel current in-flight operation:

```text
/cancel
```

Stop current session process:

```text
/stop
```

The bot closes the ACP connection and stops the agent and every process it started (for example MCP servers),
even if they ignore `SIGTERM`.
The same cleanup runs when starting or resuming a session fails.

Clear current session:

```text
/clear
```

(prompt-timeout)=
### Stop hung prompts automatically

Set {term}`ACP_PROMPT_TIMEOUT` (or `--acp-prompt-timeout`) to cancel prompts whose agent has gone silent:

```bash
ACP_PROMPT_TIMEOUT=900 uv run telegram-acp-bot
```

It is an **inactivity** timeout: every update the agent sends (text, tool calls, plans) restarts the clock, and the time spent waiting for your permission answer does not count. After the timeout the bot sends `session/cancel` and tells you in the chat. Two outcomes:

- The agent honours the cancellation: the session stays active and you can send the next prompt.
- The agent does nothing for 10 more seconds: the bot stops the agent and its child processes and says so. Use `/new` or `/resume` to continue.

A prompt waiting in the busy queue is sent afterwards in both cases. Without a session left, it is answered with the usual "no active session" notice.

## 6. Switch activity mode

Show the current mode:

```text
/mode
```

Set the mode explicitly:

```text
/mode normal
/mode compact
/mode verbose
```

The available modes are:

- `normal`: separate activity messages, no streaming edits.
- `compact`: one in-progress status message that becomes the final answer.
- `verbose`: in-place append-only streaming for reply text and active tool output.

(how-to-busy-queue)=
## 7. Busy-state handling

When you send a message while the agent is already processing a previous prompt, the bot:

- Queues your message automatically.
- Replies to that queued message with the busy notice.
- Shows a temporary **Send now** inline button.

### Send now

Pressing **Send now** immediately cancels the current in-flight operation and processes your queued message.
The queued notice is updated to `✅ Sent.` so chat state matches what happened.

If the current task finishes naturally before you press the button, your queued message runs automatically and the button is removed (pressing it after that shows "This message is no longer queued." with no side effects).

Only one message is queued per conversation (chat or topic). If you send another message while the first one is still queued, the newer message replaces the older one: the older notice changes to `↪️ Replaced by a newer message. This one was not sent.`, its **Send now** button is removed, and only the newer message runs. Send them one at a time (or combine them in one message) if you need both.

The same applies when the busy task is a scheduled prompt or when a prompt fails with an unexpected error: once the chat is free again, your queued message runs automatically.

## 8. Schedule a prompt directly

You can schedule a deferred agent prompt without going through the agent, using `/schedule`. This is useful when the model rejects your request due to quota limits or when you want to queue work for later without starting an agent session first.

```text
/schedule <time> <prompt text>
```

Supported time formats:

- `30s` — 30 seconds from now
- `10m` — 10 minutes from now
- `2h` — 2 hours from now
- `1d` — 1 day from now
- Natural-language dates such as `tomorrow 9am` or `mañana 9am`
- ISO timestamp with timezone, e.g. `2026-04-11T10:00:00+00:00`

Example:

```text
/schedule tomorrow 9am Check for new review comments on the open PR
Summarize what changed
Flag anything blocking merge

/schedule mañana 9am Generate the weekly summary report
Include pending reviews
Mention overdue follow-ups

/schedule 2026-04-12T09:00:00+00:00 Generate the weekly summary report
Include pending reviews
Mention overdue follow-ups
```

The bot replies with the scheduled execution time. When the time arrives, the stored prompt is sent to the agent and the reply is posted back to the chat as a reply to your `/schedule` message.

The prompt may also continue on following lines. Everything after the time spec is stored verbatim, so multiline prompts keep their line breaks.

Natural-language parsing uses English and Spanish by default. You can customize the accepted languages with {term}`ACP_SCHEDULE_LANGUAGES` or `telegram.schedule_languages` in the config file.

Single-line prompts still work too:

```text
/schedule 2h Generate the weekly summary report
```

If no active session exists when the scheduled time arrives, the bot will report that the task could not be run automatically.

The bot refuses a time in the past, a prompt over 4000 characters, and a new task when the chat already has the maximum number of pending or running tasks (20 by default, set by {term}`ACP_MAX_SCHEDULED_TASKS_PER_CHAT`). The reply names the limit, for example `Could not schedule: this chat already has 20 pending or running scheduled tasks (limit 20); cancel some with /scheduled or wait for them to run.` See {ref}`scheduling-limits`.

## 9. Inspect and cancel scheduled follow-ups

When the agent schedules a deferred follow-up, you can inspect the pending work directly from Telegram:

```text
/scheduled
```

The bot replies with a compact summary of the scheduled tasks for the current chat. Pending tasks are shown with inline **Cancel** buttons, so you do not have to copy or type task ids manually.

A typical interaction looks like this:

```text
/scheduled

Scheduled tasks for this chat:

Pending:
1. prompt_agent | 2026-03-30 22:10:00 UTC
  Check the PR again and report any new comments.
2. notify | 2026-03-30 22:30:00 UTC
  Remind me to restart the bot.
```

From there you can tap **Cancel 1**, **Cancel 2**, and so on, or use **Cancel all pending** if you want to clear the queue for that chat.

For this first version, cancellation is intentionally limited to tasks that are still `pending`. Tasks that are already `running` are visible for inspection, but they are not turned into interruptible jobs by this command.

## 10. Restart bot process (dev workflow)

```text
/restart
```

With an active session, the bot replies with:

```text
Restart requested. Re-launching process...
Session restarted: <session_id> in <workspace>
```

Then it exits polling and re-execs the process (or uses `ACP_RESTART_COMMAND` if configured).

If there is no active session, it replies:

```text
No active session. Use /new first.
```

Resume a specific saved session in-process with the restart command:

```text
/restart 0
```

You can combine index and workspace filter:

```text
/restart 2 /home/user/project
```

That path replies with:

```text
Session resumed: <session_id> in <workspace>
```

(groups-and-topics)=
## 11. Use the bot in a group or a forum topic

Add the bot to a group and talk to it there. In a group with **topics** (a forum), every topic is its own conversation with its own session, workspace, busy queue, `/mode` and scheduled tasks. Two topics of the same group never share state, and the bot always answers in the topic that asked.

```text
/new /home/user/api        # in topic "API": this topic works on the API repository
/new /home/user/website    # in topic "Website": a different session, running at the same time
/session                   # in any topic: shows that topic's workspace
/status                    # in any topic: that topic's agent PID, memory, queue
```

Rules to keep in mind:

- **One session per conversation.** A private chat, a group without topics and the *General* topic of a forum each count as one conversation, and each topic is another. Every allowed user who writes in that conversation talks to the **same** agent session, with the same permission mode. Replies to one person's prompt are visible to everyone in the group.
- **Only allowed users are served.** `TELEGRAM_ALLOWED_USER_IDS` and `TELEGRAM_ALLOWED_USERNAMES` ({term}`TELEGRAM_ALLOWED_USER_IDS`, {term}`TELEGRAM_ALLOWED_USERNAMES`) apply to the person who writes, not to the group. Messages, commands and inline buttons (permission requests, *Send now*, the `/resume` picker, `/scheduled` buttons) from anyone else are ignored without any reply, so the bot does not reveal itself or spam the group. In a private chat a refused user still gets `Access denied for this bot.`
- **Set an allowlist before adding the bot to a group.** With no allowlist the bot serves everybody, and in a group that means every member can drive an agent that can read and write files and run commands in your workspace. An allowed user in a group also lets the other allowed users of that group see, queue behind and approve what the agent is doing. Only add the bot to groups of people who may share that access.
- **Privacy mode.** By default Telegram only delivers to a bot in a group the commands addressed to it (`/new@your_bot`, or a plain `/new` when the bot was the last bot to write in the group), replies to the bot's own messages and a few service updates. Other messages are never delivered, so the bot cannot see them. The bot receives every message if you turn privacy mode off in BotFather (`/setprivacy` → *Disable*) and then remove and re-add the bot to the group, or if the bot is a group admin. In that case **every message of an allowed user is sent to the agent**, so keep privacy mode on unless the group is a dedicated workspace.
- **Commands.** `/cmd@your_bot` works like `/cmd`, and a command addressed to another bot is ignored.
- **Scheduled tasks** created in a topic reply in that topic, and `/scheduled` lists and cancels only that topic's tasks. The limit of pending tasks ({term}`ACP_MAX_SCHEDULED_TASKS_PER_CHAT`) counts the whole group, not each topic.
- **`/restart` is global.** It relaunches the whole bot process, so it affects every chat and topic, not just the one that sent it.
- **Workspace roots** ({ref}`workspace-roots`) are unchanged: they apply to every conversation alike.

## Notes

- Session scope is per Telegram conversation: a private chat, a group, or one topic of a forum group (see {ref}`groups-and-topics`).
- The first prompt creates a session implicitly when none is active (including after `/restart`).
- `/new` replaces the active session for that chat and is intended for explicitly switching to another workspace/session.
- `/resume` is ACP-native (`session/list` + `session/load`) and depends on agent capabilities.
- `/new`, `/resume` and `/stop` run one at a time per chat, in the order they arrive.
  For example, `/stop` sent while a slow `/new` is starting waits for it and then stops the new session.
- When a session is replaced, its pending permission prompts are cancelled (their buttons stop working)
  and a prompt still running on it is aborted. `/cancel` and a prompt timeout also cancel any pending
  permission prompt. A permission prompt that cannot be delivered is treated as denied.
- `/mode` is stored per conversation, so different chats and different topics can use different activity modes.

(logging-and-traceability)=
## Logging and traceability

Every application log line includes contextual identifiers:

- `chat_id`: Telegram chat id.
- `thread_id`: forum topic id (only present inside a topic).
- `session_id`: ACP session id (when a session is active).
- `prompt_cycle_id`: per-prompt cycle/task id generated for each incoming user prompt.

This lets you trace:

- all activity from one ACP session (`session_id`),
- all logs tied to a single prompt execution (including queued prompts) via `prompt_cycle_id`.

Use {term}`ACP_LOG_FORMAT`=`json` to emit structured logs for log aggregators.

By default, the bot also emits compact text previews for prompts and replies:

- `Prompt received: ...`
- `Reply sent: ...`

The human-oriented `text` log format uses `rich` output in the terminal to highlight the logger, chat/session/cycle ids, and the message preview.

To keep logs focused on auditability, verbose transport/framework logs (for example `httpx` Telegram API request lines) are downgraded to warning level by default.
