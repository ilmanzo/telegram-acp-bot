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

## `Sender` (`telegram/sender.py`)

Renders Markdown into Telegram entities, splits it to the 4096 UTF-16 unit limit, and delivers text, images and files. Every outbound path goes through a *target* that exposes the same three operations (text, photo, document):

- `Sender.reply_to(message)` replies to an incoming message (`Message.reply_*`).
- `Sender.chat(bot, chat_id, reply_to_message_id=None)` sends to a chat (`Bot.send_*`), optionally anchored to an earlier message.

Chunking, the entities-then-plain-text retry, the photo-then-document fallback and "`reply_markup` only on the first chunk" are implemented once in `Sender.send_chunks`, `Sender.send_image` and `Sender.send_file`, and work for both targets. Editing helpers (`edit_markdown_in_chat`, `edit_rendered_chunk_in_chat`) live here too. `Sender` is stateless.

## `PromptQueue` (`telegram/prompt_queue.py`)

Serializes prompts per chat: one lock per chat and a single queue slot. A prompt that arrives while the lock is held waits in the slot, and a newer prompt replaces it (the replaced prompt's notice is marked as replaced).

Whoever holds the chat lock must run the queued prompt. Lock holders that do not drain the queue themselves (a scheduled prompt, a failed prompt) call `PromptQueue.schedule_drain` after releasing the lock, so a queued prompt is never stranded. If running a dequeued prompt fails, `PromptQueue.restore` puts it back unless a newer prompt took the slot.

The queue is policy-free about Telegram: the bridge injects `run` (execute a prompt while holding the lock) and `clear_notice` (rewrite the *busy* notification) at construction.

## Activity handlers (`telegram/activity.py`)

One handler per activity mode (`normal`, `compact`, `verbose`) decides how agent activity is shown. Each handler owns its per-chat state: the compact handler holds the status message id, label, lock and animation task; the verbose handler holds its stream messages and queues. The bridge only calls the handler interface (`on_activity_event`, `on_permission_request`, `finalize_reply`, `handle_empty_reply`, `clear_chat_state`).

## Where does new code go?

| Change | Place |
| --- | --- |
| New way to send or edit a message, retry or fallback behaviour | `Sender` |
| Anything about the busy queue, locks or draining | `PromptQueue` |
| New way to present agent activity | an activity handler |
| New command, callback or user-facing flow | `TelegramBridge` |
