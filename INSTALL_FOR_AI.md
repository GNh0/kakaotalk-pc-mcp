# Install or update from a folder or zip

Do the steps yourself and report briefly in the user's language. The user is needed only to restart the AI app, to confirm that a KakaoTalk account is their own, and to answer the questions marked below.

1. Choose the install folder. For an update, find the existing install: `python install.py status` shows where it is registered but not the path, so read `kakaotalk.args[0]` (the path of `server.py`) in `mcpServers` of `~/.claude.json` (Claude Code) and `~/.gemini/config/mcp_config.json` (Antigravity) and in `mcp_servers` of `$CODEX_HOME/config.toml` (Codex; default `~/.codex/config.toml`). If they point at different folders, ask the user which one to update. For a new install use the folder the user names, else `%USERPROFILE%\kakaotalk-pc-mcp`.
2. Copy the package files into that folder, overwriting program files only. Delete a leftover `register.py` (the old name of `install.py`). Never delete or overwrite saved chats, including an old `data\` folder in the install folder: `install.py add` moves it to `%LOCALAPPDATA%\kakaotalk-pc-mcp` (or `KAKAOTALK_MCP_DATA`) and checks every message.
3. In the install folder (Python 3.11 or newer):
   ```
   python -m pip install -r requirements.txt
   python install.py add
   python install.py doctor
   ```
   `add` is safe to repeat; it registers the server and installs the skill in each host it finds (each separately). Fix each `FAIL` line with the hint after `->` and run `doctor` again; ask the user before a fix that changes their data or settings. Leave the "account registered" line for step 4. For "KakaoTalk running", ask the user to start KakaoTalk and log in; never start it yourself. Ask the user before running `python install.py sync-on` (a Windows scheduled task that records tracked rooms every 3 minutes); run it only with their yes.
4. Ask the user to fully quit and reopen the AI app: the tools do not exist in the session that ran the install. In the new session call `status`. If the account is not registered, ask whether the logged-in KakaoTalk account is their own and call `register_account` only after they confirm. When a result carries `setup_question`, ask it as given and never choose for them.
