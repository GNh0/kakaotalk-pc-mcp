# Install / update guide for AI assistants

The user should not have to type commands. When the user asks you (Claude
Code, Codex or Antigravity) to install or update this KakaoTalk MCP from a
folder or zip, do the steps below yourself and report briefly in the user's
language. Only two things need the user: fully restarting the AI app, and
confirming that a KakaoTalk account is their own.

## 1. Pick the install folder
- Update: if `python install.py status` (older packages: `register.py status`) or
  `~/.claude.json` → `mcpServers.kakaotalk.args[0]` shows an existing
  install, update THAT folder.
- New install: use `%USERPROFILE%\kakaotalk-pc-mcp` unless the user names one.

## 2. Copy files
- Copy every file from the new package into the install folder, overwriting.
- Older packages had `register.py` instead of `install.py`. If one is left in
  the install folder, delete it after copying (same tool, renamed).
- Saved chats live in `%LOCALAPPDATA%\kakaotalk-pc-mcp`, outside the install
  folder. Older versions kept them in the install folder's `data\`; **never
  delete or overwrite that folder** — `install.py add` moves it to the new
  place and checks every message.

## 3. Install and register (run inside the install folder)
```
python -m pip install -r requirements.txt
python install.py add
python install.py doctor
```
`add` is safe to re-run; it registers the MCP server in every AI host found
and installs/updates the `kakaotalk` skill. Fix every `FAIL` line from
`doctor` using the hint after `->`, then run `doctor` again. Ignore the
"logged-in account registered" line for now (step 5).
If the user wants rooms recorded automatically every 3 minutes, also run
`python install.py sync-on` (ask first; it creates a Windows scheduled task).

The first tool result after restart carries a one-time `setup_question`
(attachments, and an optional key recovery file); ask it as given.

## 4. Restart (user)
Tell the user to fully quit and reopen Claude Code / Codex / Antigravity.
The MCP tools do not exist in the session that ran the install.

## 5. After restart (new session)
- Call `status`. If it says the account is not registered, ask the user
  whether the logged-in KakaoTalk account is their own; only then call
  `register_account`. Never register someone else's account.
- To read a room: if it is not readable, ask the user to open that room once
  in KakaoTalk (or wait for a message), then retry — no restart is needed.
  The first read takes ~30-60 s; don't abort it.

## Troubleshooting
Run `python install.py doctor` in the install folder and follow its hints
before asking the user for anything.
