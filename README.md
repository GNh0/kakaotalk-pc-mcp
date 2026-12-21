# kakaotalk-pc-mcp

> Unofficial. Not affiliated with or endorsed by Kakao Corp. Use it only with
> your own KakaoTalk account on your own PC — see [Disclaimer](#disclaimer).
> 한국어 안내: [설치방법.md](설치방법.md)

A **local, read-only** MCP server that reads your own KakaoTalk (Windows) chat
history directly from the app's encrypted local database — no window scraping,
no focus stealing, no "read" receipts. It decrypts everything itself, so any
MCP client (Claude Code, Codex, Antigravity) just calls a tool and gets back
plaintext: rooms, sender names, message text, and attachment download URLs.

The installer can also add a small skill that guides the AI.

## Requirements

- Windows, Python 3.11+ with SQLite support for `sqlite3.Connection.deserialize`,
  and the dependencies in `requirements.txt`.
  The server runs on MCP SDK 1.23+ (`mcp.server.fastmcp`) and 2.x
  (`mcp.server.mcpserver`); `requirements.txt` pins `mcp>=1.23,<3`, so an installed 1.x SDK is kept.
- For **live reads**, run KakaoTalk for Windows (v26.x) and log in with a
  registered account. A room normally becomes readable after you open it or
  receive a message in it this session. Saved logs can be read with the app
  closed; new captures cannot.

## Get it

Download the zip from [Releases](../../releases) and unzip it, or
`git clone` this repository. Easiest: open the folder in Claude Code or Codex
and ask it to follow `INSTALL_FOR_AI.md` — the assistant does the
steps below and checks the result.

## Register with the three hosts

```
python install.py add       # add/update in Claude, Codex, Antigravity
python install.py status    # registration by host, not server paths
python install.py remove    # remove from all three
python install.py sync-on   # optional: scheduled capture every 3 min
python install.py sync-off
```

Install dependencies first with `python -m pip install -r requirements.txt`.
`add` updates existing host configs and installs the `kakaotalk` skill
where the host's skills parent folder exists. These checks are independent.
It also points an existing scheduled task at this folder; only the command
changes, so its enabled state, schedule and other settings stay as they are.
Use `python install.py doctor` to check paths, skill files and data access.
Fully restart open AI apps, then check the MCP tools in a new session.

Config locations (the installer backs up files before editing):
`~/.claude.json`, `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`),
`~/.gemini/config/mcp_config.json`. See [AI installation](INSTALL_FOR_AI.md)
or [Korean setup guide](설치방법.md).

## Tools (read-only)

| tool | what it does |
|------|--------------|
| `status()` | running state, account, registration, scheduled capture and readable room count where available |
| `list_rooms()` | readable rooms by recent activity (ID, name and time) |
| `read_room(room, limit=30)` | latest messages (limit 1–300; room ID or partial name) |
| `search_room(room, keyword="", sender="", limit=50)` | search the latest 2,000 messages (result limit 1–300) |
| `new_messages(since, room="")` | up to 200 newest messages per readable room after a Unix timestamp, plus any failures |
| `download_attachment(room, log_id, save_dir="", account="")` | write a readable file from a saved copy or a link in the latest 2,000 messages. With `account`, use a link only if that account is logged in |
| `register_account(label="")` | allow reading and logging after confirming the current login is yours |
| `unregister_account()` | stop reading and logging that account; hide but retain its logs |
| `label_account(label)` | set the current registered account's display name |
| `track(room, auto=True)` / `untrack(room, account="")` | mark a room for ongoing or on-demand recording / delist it without erasing its log |
| `sync(rooms="")` | capture all tracked rooms of the current login or specify IDs/names separated by commas or whitespace (use IDs for names containing spaces) |
| `list_tracked()` | saved rooms by registered account, recording mode, counts and last message time |
| `read_log(room, limit=50, account="", keyword="", sender="", since="", until="")` | latest saved matches (limit 1–1,000), oldest first; start inclusive, end exclusive |
| `export_log(room, save_dir="", account="")` | export readable TXT and any saved attachments |
| `settings(encrypt_logs="", save_attachments="", attachment_types="", max_attachment_mb=0, room="", account="")` | show or change global settings; for a room only attachment saving applies (on/off/default). Global types accept a list or comma/space-separated names |
| `usage()` | disk use by account, room and attachment type/year |
| `backup_key(save_path, password="")` / `restore_key(path, password="")` | optional log key recovery; only a verified match can replace a nonworking key |

For a one-time look without saving a log, use the live room, search or
new-message tools. The first live memory scan takes about 10 to 60 seconds, depending on the PC.
Later calls reuse it and return in under a second; one new scan runs when a room
whose key was missing becomes active (at most every 30 seconds) or is read directly.
For a saved copy, `read_log` checks tracked rooms across registered accounts.
If no room matches, it adds an on-demand room under the current registered
login **only when account is omitted**. With an explicit account it requires
a match. It tries to refresh non-auto rooms only when that account is active.
Check `last_captured` and any note before assuming a log is current.

Continuous recording needs a separate choice for the room (`track` with
`auto=True`). This does not start the scheduled task. Enable that separately
with `sync-on` only if wanted. Auto rooms refresh on `read_log` only while the
scheduled task is off; use `sync` to request a capture now. The first capture starts with up to 1,000
recent messages. Later captures overlap and page by time and log ID,
including messages in the same second. Each account has a
separate SQLite database with WAL and short write transactions.

## Watcher (automatic new-message feed)

```
python watcher.py --interval 3 --out watch.log
```

By default, the watcher follows auto rooms of the current registered account.
It emits events as JSON lines (NDJSON). A room starts at its newest saved
message the first time the watcher sees it (and when it becomes auto again);
a room with nothing saved yet starts at that moment, so older messages in its
first capture are not emitted. After that, messages saved by any process since the last delivery are emitted,
also after a restart. An unreadable row is skipped and reported as a
`damaged` event. `--out` appends messages, account and
room names in **plaintext** even with `encrypt_logs` on. Protect it like an export.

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
PC with an unregistered account, live chat reads and captures for that
account are refused. Existing logs of other registered accounts remain available.

Each registered account has its own folder and database, so logs never mix,
even for a room both accounts are in. See [Storage](#storage).

Live reads, the watcher and `sync_cli.py` follow the current login
(the most recently active KakaoTalk user folder). An account shows as its
profile nickname when known, otherwise a temporary identifier. A custom label
overrides both. Duplicate names are numbered.
`list_tracked` lists rooms across accounts. To disambiguate saved rooms, pass
`account` (full or partial label) to `read_log`, `untrack`, `export_log`,
`download_attachment` or room-specific `settings`.

## Storage

Saved logs live in `%LOCALAPPDATA%\kakaotalk-pc-mcp` (override with the
`KAKAOTALK_MCP_DATA` environment variable), normally outside the program folder.
When the target does not exist, `install.py add` migrates an old `data` folder.
If the move fails, copying can leave a `data.moved-*` backup in the project.
`python install.py doctor` flags both leftover `data` and `data.moved-*` paths
without moving them. Exclude them and watcher output before sharing the folder.
Imported rooms are checked. If no encrypted line in a file opens, import stops
and keeps the originals; other unreadable lines go to quarantine.

```
settings.json                   settings (no chat data)
key.dpapi                       log key, protected by Windows for this user
accounts.enc | accounts.json    registered accounts
accounts/<random>/store.db      one SQLite database per account
accounts/<random>/files/        encrypted attachments (random names)
readable/<account>_<id>/<room>_<id>/ plain mode only: <YYYY-MM>.jsonl + attachments/
```

- **Encrypted (default):** message text, room and account names, and
  attachments are sealed with AES-256-GCM under a key protected by Windows
  (DPAPI) for the current user. Message times and sizes stay in clear for
  range queries and usage reports. A new Windows install or another PC cannot
  open the logs without the key. If you keep a copy of the data folder
  elsewhere, make a recovery file with `backup_key` (offered as a choice at
  first setup: none, a key file, or a password-protected file) and keep it
  apart from that copy. Without a password, anyone with the key file can
  open the logs. A password must have at least eight characters and goes
  through the chat if supplied there. A recovery file with an account list
  requires a matching login. Older KTRK1 files and KTRK2 files without
  accounts do not check a login.
- **Plain:** the database keeps readable rows and each room has monthly
  `.jsonl` files and saved attachments with readable, timestamped names.
  Mode changes convert registered accounts only; `other_accounts_unconverted`
  counts skipped stores. Repeat the request to resume. One switch runs at a
  time across processes. After encrypting, the database file is rebuilt so no
  plain text stays in its free space. Re-encryption removes
  managed copies only. Check `files_kept` for retained files, `mirror_redirects`
  for alternate JSONL paths and `attachments_unconverted` for pending copies.
- **Attachments:** decide whether to keep copies when prompted. Other tools
  carry the setup question at most once per server process while unanswered;
  `status` repeats it with `setup_pending: true` until it is answered.
  Recommended: images and files up to 25 MB each, videos off. Links expire
  (photos in about three days). Automatic copies are checked against size
  and SHA-1 when provided; conflicting filenames are made unique.
- **Retention:** active logs and saved attachments do not expire. Only fully
  encrypted migration backup folders (`legacy-*`) older than 14 days are removed
  on store opening. Re-encryption lists plain backups in `files_kept`.
  This does not clean up `data.moved-*`.
  Use `usage` to check space.

## Privacy

Read-only refers to KakaoTalk: no sending or marking messages read. The AI
host receives plaintext results; check its data policy. Fetching attachments
uses network requests. Live reads hold the room's entire decrypted database in memory.

Removing the integration or unregistering an account does not erase logs.
If you want to erase them, stop capture and close the clients before
removing the actual data folder. Separately check recovery files, backups,
watcher output, downloaded files and `export_log` output (readable TXT and
attachments even when the store is encrypted).

## Limitations

- Live reads require a running, logged-in client and a room active this session.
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
