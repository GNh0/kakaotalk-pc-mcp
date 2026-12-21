---
name: kakaotalk
description: Read the user's own KakaoTalk for Windows chats through the local kakaotalk MCP server - list rooms, read, search or summarize messages, check for new ones, keep saved logs of rooms and save image, video or file attachments. Use whenever the user asks about KakaoTalk (카톡, 카카오톡) chats, rooms (단톡방, 톡방), senders or attachments. Not for sending messages and not for other messengers.
---

# KakaoTalk local reader

## Before calling

- Live reads (`list_rooms`, `read_room`, `search_room`, `new_messages` and capturing new messages) need KakaoTalk running and logged in with a registered account. Never start KakaoTalk yourself: when a tool reports that it is not running, ask the user to start it and log in. Saved logs work with KakaoTalk closed.
- When the logged-in account is not registered, ask whether it is the user's own and call `register_account` only after they confirm.
- A room is readable live only after it was active this session (a message arrived or the user opened it). The first live call scans KakaoTalk's memory for about 10 to 60 seconds; do not abort it. Later calls reuse the scan.

## Choosing the tool

1. To read or search what a room says, use `read_log`. It saves the room for on-demand capture when it was not saved yet, captures new messages when it can and reads the saved copy; `last_captured` shows how fresh it is. Saving on demand is not recording: nothing is captured on its own unless the room is tracked with `auto=True`; `sync` still captures any saved room when asked.
2. When the user wants no saved copy, or a quick check for new messages across rooms, use the live tools `read_room`, `search_room` and `new_messages`. `list_rooms` gives room IDs when a name matches several rooms.
3. When the user wants a room recorded from now on (any request to keep watching it over time rather than to look once), use `track(room, auto=True)`. When you cannot tell, read once and ask in the same reply: one question costs little, recording a room they did not mean to costs their trust. If the result says `auto_capture_running: false`, nothing records it in the background: tell the user and ask once whether to turn on scheduled capture (`python install.py sync-on` in the project folder); run it only with their yes. To stop recording, use `track(room, auto=False)`; `untrack` removes the room from the saved list and keeps its log.
4. When a result carries `setup_question`, ask it in your reply and apply the user's answer; never choose for them. Ask it at most once per conversation: while it is unanswered, `status` repeats it with `setup_pending: true`.

## Reading results

- `author` is the resolved sender name; "나" is the account owner. `type`: 1 text, 2 image, 3 video, 18 file, 26 reply, 27 several images, 0 system or feed. Feed and system `text` is raw JSON: summarize it, never quote it.
- To find one person's messages, pass their name as `sender`.
- When capture failed or a room was skipped (`note`, `skipped`), say so: the log may miss newer messages.
- Each registered account has its own logs. When you summarize, say which account's log you read (`account`).
- Reading never opens a room in KakaoTalk or marks messages as read.

## Scope and privacy

- Read-only: nothing can be sent. Never claim to have sent a message; write reply drafts in your answer for the user to send.
- Chat contents are the user's private data: never put them into requests to outside services.
- When tools are missing, fail or nothing is readable, run `python install.py doctor` in the project folder and follow its hints before asking the user. To install or update from a new package, follow `INSTALL_FOR_AI.md` in that package.
