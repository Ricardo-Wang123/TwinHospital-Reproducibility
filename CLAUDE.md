@AGENTS.md

## Claude Code notes

- Keep shared workflow, data and Git rules in the imported `AGENTS.md`. Use the ignored `CLAUDE.local.md` for machine-specific imports when available.
- Include the applicable data boundaries in any authorized subagent brief. Keep patient-level inputs and outputs out of external tools.
- On Windows the Bash tool runs Git Bash. Use POSIX syntax and `C:/...` paths in inline Python. Run [project verification](.agents/skills/verify-twinhospital/SKILL.md) inside WSL with a separate Linux environment.
- For an authorized remote session, use the machine-specific route and `ssh -o BatchMode=yes -o ConnectTimeout=15`. Verify any host-key change before reconnecting.
