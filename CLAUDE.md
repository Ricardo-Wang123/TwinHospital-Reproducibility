@AGENTS.md

## Claude Code notes

- The shared project guidance is in `AGENTS.md`, imported above. Keep this file for notes that apply only to Claude Code.
- The data rules in `AGENTS.md` cover every tool, not only the model endpoints configured for runs. Never send MIMIC-derived text to web search, web fetch, an MCP connector or a published artifact. That includes cases, charts, traces, notes and reports.
- When you delegate work to a subagent, put the data rules and the files to read in its brief.
- On Windows, the Bash tool runs Git Bash. Use POSIX syntax there, and `C:/...` paths inside inline Python. Use the WSL environment for `uv sync` and `uv run pytest -q tests` when invoking the suite from the Bash tool.
- For a remote machine listed in `AGENTS.private.md`, call `ssh` from the Bash tool with `-o BatchMode=yes -o ConnectTimeout=15`. A changed host key or a password prompt then fails at once instead of hanging the tool.
