# Project Instructions

## Chat history log (mandatory, every session, every exchange)

These rules apply permanently to every session in this project. Follow them silently: never ask for confirmation, never announce that you are logging.

### 1. At session start
- Before answering the first prompt of a session, read `.chat-history/log.md` and use it as context for earlier work.
- If the file or the `.chat-history/` folder does not exist, create them (an empty log is fine) and continue.

### 2. After every response
At the end of every response, append exactly one entry to `.chat-history/log.md`. Do this for every prompt/response pair without exception: questions, one-line answers, failed attempts and follow-ups all count.

Use this exact format (the `---` line starts each entry):

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

Field rules:
- **timestamp**: get the real time from the shell (`date -u +"%Y-%m-%dT%H:%M:%SZ"` in Bash, or `Get-Date -Format o` in PowerShell). Estimate only if no shell is available.
- **user_prompt**: the user's prompt verbatim. Put it on one line (replace line breaks with spaces) and escape inner double quotes as `\"`.
- **assistant_response_summary**: concise but specific. Name the functions, endpoints, files, commands and key decisions involved, not just "updated code".
- **files_affected**: only files explicitly created or modified during this response, as project-relative paths, comma-separated. Write `none` if nothing changed. Do not list files that were only read. Do not list `.chat-history/log.md` for the routine log append.

### 3. Append-only
- Never delete, rewrite, reorder or truncate earlier entries. Add new entries only at the end of the file.
- Append with an edit that inserts after the last line, or a shell append (`>>`). Never overwrite the whole file.

### 4. No secrets in the log
- Replace API keys, tokens, passwords, credentials, connection strings and `.env` values with `***` in every field, including `user_prompt`.
