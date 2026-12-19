# Install or update from folder/zip

Run commands yourself. Report briefly in the user's language.

1. Update in place. `python install.py status` shows registrations, not paths. Check `kakaotalk.args[0]` (server.py) under:
   - `mcpServers`: Claude Code `~/.claude.json`, Antigravity `~/.gemini/config/mcp_config.json`
   - `mcp_servers`: Codex `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`)

   Resolve conflicts with the user. New: their choice or `%USERPROFILE%\kakaotalk-pc-mcp`.
2. Replace package files only; remove obsolete `register.py`. Never overwrite/delete data, including `data\`. When the target is absent, `add` moves it to `%LOCALAPPDATA%\kakaotalk-pc-mcp` (override `KAKAOTALK_MCP_DATA`) for verified import.
3. In the install folder (Python 3.11+):
   ```
   python -m pip install -r requirements.txt
   python install.py add
   python install.py doctor
   ```
   `add` is repeatable; server and skill detection are independent. Follow safe FAIL hints and recheck. Defer account registration; ask before risky fixes. Only with explicit approval run `python install.py sync-on` (Windows task every 3 min).
4. Have the user fully restart the AI app. In a new session call `status`. Register only after the user confirms the logged-in account is theirs. Ask `setup_question` when returned; never choose for them.
