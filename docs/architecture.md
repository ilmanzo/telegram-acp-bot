# Telegram transport architecture

This page is for contributors. It describes how the Telegram side of the bot (`telegram_acp_bot.telegram`) is split, and where to put new code.

`TelegramBridge` (`telegram/bridge.py`) is the entry point. It owns the Telegram handlers (commands, callbacks, messages) and decides *what* to do. Three collaborators own *how* it is done:

```{mermaid}
:align: center
flowchart LR
    TG[Telegram update] --> B[TelegramBridge]
    B --> Q[PromptQueue]
    B --> S[Sender]
    B --> H[Activity handlers]
    Q -- runs prompts via --> B
    H --> S
    S --> API[Telegram Bot API]
    B --> AG[AgentService]
```

(conversation-key)=
## Conversations: `ConversationKey` (`core/conversation.py`)

Everything that used to be keyed by `chat_id` is keyed by a frozen `ConversationKey(chat_id, thread_id)`: live ACP sessions, the `SessionRegistry`, per-session locks, permission requests, the prompt queue and its locks, activity state (compact status message, verbose streams), the `/mode` choice, the `/resume` picker and implicit-start locks. `thread_id` is the Telegram `message_thread_id` of a **forum topic**, and `None` for a private chat, a group without topics and the *General* topic of a forum.

How a key is built (`TelegramBridge._key`, `_key_from_update_or_query`):

- The thread id is used **only when `message.is_topic_message` is true**. In an ordinary group Telegram also sets `message_thread_id` on replies, as the id of the first message of a reply chain; that is not a topic and must not split the session. This is the same test python-telegram-bot applies in `Message.reply_*` when it picks the thread to answer in.
- For a callback query the key comes from the message the button is attached to, so a button only works in the conversation it was sent to.

How outgoing messages reach the right topic:

- `Message.reply_*` already answers in the topic of the incoming message (PTB 22), so `Sender.reply_to` needs nothing.
- `Bot.send_*` does not infer anything. All of those calls go through `Sender.chat(bot, key, ...)`, `Sender.thread_kwargs(key)` or `Sender.send_typing`, which add `message_thread_id` when the key has one and nothing otherwise, so private chats are called exactly as before. Edits and deletions address a message by id and need no thread.

Where else the key travels:

| Place | What it carries |
| --- | --- |
| `AgentService` (`acp/service.py`) | every method takes `key`; `PermissionRequest.key` |
| MCP state file | `sessions` (`session_id -> chat_id`, unchanged) plus `threads` (`session_id -> message_thread_id`, only for topics). A file without `threads` loads as "no topics". |
| Scheduled tasks | nullable `message_thread_id` column (schema version 2, added in place by `ScheduledTaskStore.initialize`; old rows keep `NULL`). `/scheduled`, cancel, binding of unanchored tasks and the "no prompt from a prompt" rule are per conversation; the task cap stays **per chat**. |
| Logging | `thread_id` next to `chat_id`; `bind_log_context(key=key)` sets both. |

Authorization is not part of the key: `TelegramBridge._require_access` checks the *user* against the allowlist for every command, message and callback. In a group a refused user gets no reply at all.

## `Sender` (`telegram/sender.py`)

Renders Markdown into Telegram entities, splits it to the 4096 UTF-16 unit limit, and delivers text, images and files. When the rendered text needs more than `MAX_INLINE_MESSAGES` messages, `Sender.send_markdown` sends only the first one inline and attaches the full output as a document. Every outbound path goes through a *target* that exposes the same three operations (text, photo, document):

- `Sender.reply_to(message)` replies to an incoming message (`Message.reply_*`).
- `Sender.chat(bot, key, reply_to_message_id=None)` sends to a conversation (`Bot.send_*`, with the topic of `key`), optionally anchored to an earlier message.

Chunking, the entities-then-plain-text retry, the photo-then-document fallback and "`reply_markup` only on the first chunk" are implemented once in `Sender.send_chunks`, `Sender.send_image` and `Sender.send_file`, and work for both targets. Editing helpers (`edit_markdown_in_chat`, `edit_rendered_chunk_in_chat`) live here too. `Sender` is stateless.

## `PromptQueue` (`telegram/prompt_queue.py`)

Serializes prompts per conversation: one lock per `ConversationKey` and a single queue slot, so two topics of a group run at the same time. A prompt that arrives while the lock is held waits in the slot, and a newer prompt replaces it (the replaced prompt's notice is marked as replaced).

Whoever holds the chat lock must run the queued prompt. Lock holders that do not drain the queue themselves (a scheduled prompt, a failed prompt) call `PromptQueue.schedule_drain` after releasing the lock, so a queued prompt is never stranded. If running a dequeued prompt fails, `PromptQueue.restore` puts it back unless a newer prompt took the slot.

The queue is policy-free about Telegram: the bridge injects `run` (execute a prompt while holding the lock) and `clear_notice` (rewrite the *busy* notification) at construction.

## Activity handlers (`telegram/activity.py`)

One handler per activity mode (`normal`, `compact`, `verbose`) decides how agent activity is shown. Each handler owns its per-conversation state: the compact handler holds the status message id, label, lock and animation task; the verbose handler holds its stream messages and queues. The bridge only calls the handler interface (`on_activity_event`, `on_permission_request`, `finalize_reply`, `handle_empty_reply`, `clear_chat_state`, which all take the conversation key).

## Prompt timeout and `/status`

Both live in `AcpAgentService`; the bridge only formats and reports.

- `ACP_PROMPT_TIMEOUT` is an *inactivity* timeout. `_AcpClient` stamps every `session/update` (and the end of every permission request) and counts permission requests that wait for the user; `idle_seconds` is `0` while one waits. `AcpAgentService._await_prompt` wakes after the timeout, re-arms itself for the remaining time if the agent was active, and otherwise sends `session/cancel` and waits `PROMPT_CANCEL_GRACE_SECONDS` for the prompt to end. A prompt that ended keeps the session; one that did not gets its process group shut down through the same path as `/stop` (`_discard_live`, under the conversation lock, and only if that session is still the current one). Both outcomes raise `AgentPromptTimeoutError`, which `TelegramBridge._request_reply` turns into a chat message. Because the error is handled like any other failed prompt, `PromptQueue` still drains the queued prompt afterwards.
- `AcpAgentService.get_session_status` returns a frozen `SessionStatus`: agent program basename (never its arguments), PID, uptime since the session became ready (`_LiveSession.started_at`, monotonic), RSS from `/proc/<pid>/status` (`acp/process_info.py`, `None` off Linux) and the permission and timeout settings. The bridge adds what it owns: queue depth (`PromptQueue.pending_by_key`) and the scheduled-task count (`ScheduledTaskStore.count_tasks_for_chat`).

## Where does new code go?

| Change | Place |
| --- | --- |
| New way to send or edit a message, retry or fallback behaviour | `Sender` |
| Anything about the busy queue, locks or draining | `PromptQueue` |
| New way to present agent activity | an activity handler |
| New command, callback or user-facing flow | `TelegramBridge` |
