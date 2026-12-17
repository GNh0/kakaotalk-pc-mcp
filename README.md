# kakaotalk-pc-mcp

> Unofficial. Not affiliated with or endorsed by Kakao Corp. Use it only with
> your own KakaoTalk account on your own PC — see [Disclaimer](#disclaimer).
> 한국어 안내: [설치방법.md](설치방법.md)

A **local, read-only** MCP server that reads your own KakaoTalk (Windows) chat
history directly from the app's encrypted local database — no window scraping,
no focus stealing, no "read" receipts. It decrypts everything itself, so any
MCP client (Claude Code, Codex, Antigravity) just calls a tool and gets back
plaintext: rooms, sender names, message text, and attachment download URLs.

It also installs a small agent skill that tells the AI how to use the tools.

## Requirements

- Windows, KakaoTalk for Windows **running and logged in** (v26.x, SQLCipher 4
  "v2" scheme).
- Python 3.11+ with `cryptography` and `numpy`:
  ```
  pip install cryptography numpy
  ```
- `mcp` (the Python MCP SDK) for the server:
  ```
  pip install mcp
  ```

The per-room decryption keys live only in the running KakaoTalk process, so the
app must be running and logged in. A room becomes readable once it has been
**active this session** — a message arrived or you opened it — which loads its
key into memory.

## Get it

Download the zip from [Releases](../../releases) and unzip it, or
`git clone` this repository. Easiest: open the folder in Claude Code or Codex
and say "install this following INSTALL_FOR_AI.md" — the assistant does the
steps below and checks the result.

## Register with the three hosts

```
python install.py add       # add/update in Claude, Codex, Antigravity
python install.py status    # show where it is registered
python install.py remove    # remove from all three
python install.py sync-on   # optional: scheduled capture every 3 min
python install.py sync-off
```

`add` also installs the `kakaotalk` skill (`skill/kakaotalk/SKILL.md`) into
each host's skills folder that exists. Install from a requirements file with
`pip install -r requirements.txt`. Korean setup guide: `설치방법.md`.
AI assistants installing or updating it should follow `INSTALL_FOR_AI.md`;
`python install.py doctor` checks the whole install and prints a fix for
each problem.

Restart any open Claude / Codex / Antigravity session afterwards.

Config locations touched (only the `kakaotalk` entry, each backed up first):
`~/.claude.json`, `~/.codex/config.toml`, `~/.gemini/config/mcp_config.json`.

## Tools (read-only)

| tool | what it does |
|------|--------------|
| `status()` | is KakaoTalk running, how many rooms are readable now |
| `list_rooms()` | rooms readable right now (id, name, last active) |
| `read_room(room, limit=30)` | recent messages (room = id or name substring) |
| `search_room(room, keyword, sender, limit=50)` | search within a room |
| `new_messages(since, room="")` | messages after a unix time, for polling |
| `download_attachment(room, log_id, save_dir="")` | save an image/video/file under a readable name (saved copy first, else the live link) |
| `register_account(label="")` | allow the logged-in account to be read and logged (own accounts only) |
| `unregister_account()` | stop reading/logging the logged-in account |
| `label_account(label)` | rename the logged-in account (default: its profile nickname) |
| `track(room, auto=True)` / `untrack(room, account="")` | mark a room for continuous recording (opt-in) / remove a saved room |
| `sync(rooms="")` | capture new messages of tracked rooms into the logs now |
| `list_tracked()` | tracked rooms of every registered account, with counts |
| `read_log(room, limit, account, keyword, sender, since, until)` | read/search a saved log (works with KakaoTalk closed) |
| `export_log(room, save_dir="")` | a readable .txt of a saved room plus its saved attachments |
| `settings(encrypt_logs, save_attachments, attachment_types, max_attachment_mb, room)` | how logs and attachments are kept |
| `usage()` | disk used per account, room and attachment type |
| `backup_key(save_path, password="")` / `restore_key(path, password="")` | optional recovery file for the log key (key file, or password-protected) |

Capture is on demand by default: `read_log` saves a room and captures its new
messages when you read it. Continuous recording is opt-in: only rooms marked
`auto` (via `track`) are captured by the scheduled task (`sync-on`) and the
watcher, and the scheduled task itself is off until you run `sync-on`.

Captures never skip messages: after the first capture (which starts from a
room's latest 1000 messages) everything since the last capture is taken,
oldest first, page by page. Each account's log is one SQLite database (WAL,
short write transactions), so the scheduled task, several servers and the
watcher can write at once.

The first call pays a ~30s memory scan; keys are then cached for the session
and later calls are fast.

## Watcher (automatic new-message feed)

```
python watcher.py --interval 3 --out watch.log
```

Watches `chatLogs_*.edb-wal` for incoming messages (rooms need not be open) and
prints each new message as one JSON line (NDJSON). Decryption happens inside
the watcher; consumers only see plaintext.

## How it works

1. Find the running `KakaoTalk.exe` and the active user data directory.
2. Scan the process's private memory for 32-byte SQLCipher page keys and
   confirm each against a room's page-1 header signature.
3. Decrypt the room's `*.edb` (SQLCipher 4, AES-256-CBC, 4096-byte pages,
   80-byte reserve) and apply its `-wal` so the newest messages are included.
4. Resolve `authorId` -> name via `TalkUserDB.edb` and `chatId` -> room title
   via `chatListInfo.edb` (both decrypted the same way).
5. Attachments: the message JSON carries a signed CDN url; modern KakaoTalk
   media is served plaintext, so it is fetched directly (urls expire).

## Multiple accounts

Only **registered** accounts are read. Log in with your own account and call
`register_account()` once per account. If anyone logs in to KakaoTalk on this
PC with an unregistered account, the tools refuse, and `sync_cli.py` and the
watcher read and log nothing until a registered account is back.

Each registered account has its own folder and database, so logs never mix,
even for a room both accounts are in. See [Storage](#storage).

The server, watcher and `sync_cli.py` follow whichever account is logged in
(the most recently active KakaoTalk user folder). An account shows as its
profile nickname, or a name set with `label_account`; two accounts with the
same nickname show as `name` and `name(2)`. `read_log`, `untrack` and
`list_tracked` work across registered accounts; pass `account=` when a room
is tracked under more than one.

## Storage

Saved logs live in `%LOCALAPPDATA%\kakaotalk-pc-mcp` (override with the
`KAKAOTALK_MCP_DATA` environment variable), outside the program folder, so
sharing the program folder never shares chats. Older versions' `data` folder
is moved there by `install.py add`, imported and checked message by message.

```
settings.json                   settings (no chat data)
key.dpapi                       log key, protected by Windows for this user
accounts.enc | accounts.json    registered accounts
accounts/<random>/store.db      one SQLite database per account
accounts/<random>/files/        encrypted attachments (random names)
readable/<account>/<room>_<id>/ plain mode only: <YYYY-MM>.jsonl + attachments/
```

- **Encrypted (default):** message text, room and account names, and
  attachments are sealed with AES-256-GCM under a key protected by Windows
  (DPAPI) for the current user. Message times and sizes stay in clear for
  range queries and usage reports. A new Windows install or another PC cannot
  open the logs without the key. If you keep a copy of the data folder
  elsewhere, make a recovery file with `backup_key` (offered as a choice at
  first setup: none, a key file, or a password-protected file) and keep it
  apart from that copy. Restoring requires one of the accounts registered
  when it was made to be logged in to KakaoTalk — a guard against mix-ups,
  not a protection; the file itself is what must be kept safe.
- **Plain:** the database keeps readable rows, and each room also gets
  monthly `.jsonl` files and its attachments under their original names.
  Switching modes converts everything already saved, room by room; an
  interrupted switch resumes on the next start.
- **Attachments** (asked once at first use; recommended: images and files up
  to 25 MB, videos off) are saved right after capture, because KakaoTalk's
  links expire (images in about 3 days). Each download is checked against the
  size and SHA-1 KakaoTalk declared for it, so two files with the same name
  are always kept and told apart. Nothing is deleted automatically; `usage`
  shows what takes space.

## Privacy

Read-only; it never sends messages, and nothing is uploaded anywhere.
Live reads decrypt in memory; when a temporary SQLite file is needed it is
written to the OS temp dir and deleted right after the query. Saved logs are
kept until you delete them (unregistering an account keeps its logs); delete
the data folder above to remove everything. `export_log` and plain mode write
readable copies — protect them like the chats themselves.

## Limitations

- KakaoTalk must be running and logged in.
- Only rooms active this session are readable (others have no key in memory).
- Attachment urls expire, so media that was not saved in time can no longer
  be downloaded.
- Tested on KakaoTalk for Windows 26.10.x; a future client may change the
  key scheme.

## Disclaimer

- This is an unofficial tool. KakaoTalk is a trademark of Kakao Corp.; this
  project is not affiliated with, sponsored or endorsed by Kakao Corp.
- Use it only to read **your own** account's chats on **your own** PC.
  Reading or recording other people's communications without their consent
  can be a crime (e.g. Korea's Protection of Communications Secrets Act and
  Information and Communications Network Act). Registering someone else's
  account is not supported and not allowed.
- It works by reading the KakaoTalk client's local data, which may conflict
  with KakaoTalk's terms of service. You decide whether to use it and bear
  the responsibility for doing so.
- Saved logs are encrypted by default, but plain mode and exports are
  readable files; protect them like the chats themselves.
- Provided "as is", without warranty of any kind (see LICENSE).

## License

MIT — see [LICENSE](LICENSE).
