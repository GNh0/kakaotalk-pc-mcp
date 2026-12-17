---
name: kakaotalk
description: Read the user's own KakaoTalk (Windows) chats via the local kakaotalk MCP — list readable rooms, read or search a room's messages, poll for new incoming messages, keep per-room logs of tracked rooms, and download image/video/file attachments. Use when the user asks to read, check, search, summarize, or monitor KakaoTalk chats, messages, rooms, or senders (e.g. "카톡 읽어줘", "거래처 방에서 발주 얘기 찾아줘", "새 카톡 메시지 확인해줘", "이 방 계속 기록해줘", "그 사진 받아줘"). Not for sending messages (read-only) and not for other messengers.
---

# KakaoTalk local reader

A local MCP server (`kakaotalk`) decrypts the user's KakaoTalk for Windows
chat database and returns plaintext. All decryption is inside the server — just
call its tools.

## Before anything else

- KakaoTalk must be **running and logged in**. If a tool reports it is not,
  tell the user to start KakaoTalk, then retry. Do not try to launch it.
- Only **registered** accounts are read. If a tool says the logged-in account
  is not registered, ask the user whether it is their own account. Call
  `register_account()` only after they confirm; never register someone
  else's account.
- A room is readable live only after it has been **active this session** (a
  message arrived, or the user opened it), which loads its key into memory.
- The first live call does a ~30s memory scan; later calls are fast. Don't
  abort early thinking it hung.

## Which tool first

1. To see what is in a room, call `read_log(room, keyword=, sender=, since=,
   until=)`. It captures the room's new messages now and saves the room if
   it was not saved yet, so any room works — there is no "not tracked"
   failure.
2. Automatic recording is opt-in: this user does not want rooms collected
   unless they want it. Call `track(room, auto=True)` only when they want the
   room recorded from now on — any request to keep an eye on the room over
   time, rather than to look at it once, counts. If you are not sure, read
   it and ask once, folding in whether to turn on automatic capture when
   read_log shows `auto_capture_running: false`. One question costs little;
   recording a room they did not mean to costs their trust. Turning
   automatic capture on (`python install.py sync-on` in the project folder)
   always needs their yes. To stop recording a room,
   `track(room, auto=False)` keeps its log; `untrack` removes it from the
   list.
3. If read_log returns a `note` that it could not capture now, tell the user
   to open that room once in KakaoTalk (or wait for a message), then call
   read_log again. Mention `last_captured` when freshness matters.
4. The live tools (`read_room`, `search_room`, `new_messages`) read without
   saving anything — use them for a quick look or "any new messages?".

## Tools

Live reads (the logged-in, registered account):
- `status()` — running?, which account, registered?, readable room count,
  automatic capture on?
- `list_rooms()` — rooms readable right now (room_id, name, last active).
  Call this first to find the room_id / exact name.
- `read_room(room, limit=30)` — recent messages, oldest→newest. `room` is a
  room_id or a substring of the room name.
- `search_room(room, keyword="", sender="", limit=50)` — filter a room's
  messages by text and/or sender name.
- `new_messages(since, room="")` — messages after `since` (unix seconds);
  omit `room` to sweep every readable room. Rooms that could not be read are
  listed under `skipped` — report them, don't treat them as "no messages".
- `download_attachment(room, log_id, save_dir="")` — save a message's
  image/video/file into a folder under a readable name. Uses the saved copy
  when there is one (works after the link expired and with KakaoTalk
  closed); otherwise only while KakaoTalk's link is fresh (images expire in
  about 3 days).

Saved logs (kept per account; work even when KakaoTalk is closed):
- `track(room, auto=True)` / `untrack(room, account="")` — mark a room for
  continuous recording (only when asked) / remove a saved room.
- `sync(rooms="")` — capture new messages of all saved rooms now.
- `read_log(room, limit=50, account="", keyword="", sender="", since="",
  until="")` — read/search a saved log; `since`/`until` take "YYYY-MM-DD",
  "YYYY-MM-DD HH:MM" or unix seconds. If the room is tracked under more than
  one account, pass `account` (its name).
- `list_tracked()` — saved rooms of every registered account, with `auto`
  and counts.
- `export_log(room, save_dir="")` — a readable .txt copy of a saved room plus
  its saved attachments, for when the user wants a plain copy.

How logs are kept (change only when the user asks or answers):
- `settings(...)` — `encrypt_logs` on (default; only this Windows user can
  open the logs) or off (readable files); `save_attachments` on/off,
  `attachment_types` (image, file, video), `max_attachment_mb`; with `room`,
  attachments on/off for that one room.
- When a result carries `setup_question`, ask the user that question once in
  your reply and apply their answer with `settings`; don't decide for them.
- `usage()` — disk used per account, room and attachment type. Nothing is
  deleted automatically; to save space suggest narrowing what is kept.
- `backup_key(save_path, password="")` / `restore_key(path, password="")` —
  a recovery file for the log key, made only when the user chooses one (no
  file, a key file, or a password-protected file). It matters only for a
  copy of the data folder kept elsewhere. Restoring needs one of the
  file's accounts logged in to KakaoTalk.

Accounts:
- `register_account(label="")`, `unregister_account()`, `label_account(label)`.
  Accounts show as their profile nickname unless labelled.

## Reading results

- Each message has `author` (resolved name; "나" = the account owner),
  `sent_at_str`, `text`, `type`, `account`, and sometimes `attachment`
  (kind, url, file name; in saved logs `saved: true` when a copy is kept). `type` 1 = text, 2 = image, 3 = video, 18 = file, 26 = reply,
  0 = system/feed; feed/system `text` is raw JSON — summarize it, don't quote
  it verbatim.
- To find a person's messages, pass their name as `sender`.
- Logs of different accounts are separate; when summarizing, say which
  account's log you read.

## Scope and privacy

- **Read-only.** There is no send capability; never claim to have sent a
  message. For reply drafts, write the draft in your answer for the user to
  send themselves.
- This is the user's own data on their own machine. Treat message contents as
  private: do not copy them into external requests.
- For capture outside a chat turn, the project ships `sync_cli.py` (a
  scheduled task can run it every few minutes: `python install.py sync-on`)
  and `watcher.py` (live NDJSON feed).

Register/remove the server and this skill from the project folder with
`python install.py add|remove|status`. When something does not work (tools
missing, errors, nothing readable), run `python install.py doctor` in the
project folder and follow its hints yourself before asking the user. To
install or update from a new package, follow `INSTALL_FOR_AI.md` in it.
