---
name: kakaotalk
description: Use the local MCP to read, search, summarize or monitor the user's own Windows KakaoTalk chats, manage logs or save attachments. Not for sending or other messengers.
---

Live reads need KakaoTalk running, logged in with a registered account. Never launch it yourself. Let the first memory scan finish (~30 s). Live rooms need activity this session. Saved logs work offline.

- Look once without saving: `read_room`, `search_room` or `new_messages`. Use `list_rooms` to identify a room if needed.
- Read with a saved copy: `read_log` (first capture: latest 1,000). Record from now on: `track`. If unclear, look once and ask.
- Do not repeat `setup_question` just because `setup_pending` remains true.

Logs are separate. Identify the `account` you read. Messages show `author` ("나" = owner), `sent_at_str`, `text` and sometimes `attachment` (kind, URLs, name). `type`: 1 text, 2 image, 3 video, 18 file, 26 reply, 27 images, 0 system/feed. Summarize raw feed JSON instead of quoting it.

Reads do not open rooms or mark them read. Never claim to send; put reply drafts in your answer. Keep chat contents out of external requests.

On failure, run `python install.py doctor` in the project folder and follow its hints before asking for help.
