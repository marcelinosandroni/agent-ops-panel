# Claude Code → Agent Ops Panel

Claude Code calls shell hooks on lifecycle events. `hook.sh` reads the hook
JSON from stdin (uses `session_id` as the task id) and posts to the panel via
`scripts/report.sh`.

## Setup

1. Export the panel env (in your shell profile or `.claude/settings.json` `"env"`):

   ```bash
   export PANEL_URL=http://127.0.0.1:8766
   export PANEL_TOKEN="<your token>"   # omit when PANEL_AUTH=none
   ```

2. Copy the hooks block from `settings.json` into `.claude/settings.json`
   (project) or `~/.claude/settings.json` (user) and replace `/ABS/PATH`
   with the absolute path of this repository.

3. Start a session. Each tool call reports `running` (25%), and `Stop`
   reports `done` (100%).

## Test manually

```bash
echo '{"session_id":"abc123","cwd":"/tmp"}' | PANEL_URL=http://127.0.0.1:8766 ./hook.sh running 30
```

`PreToolUse` + `Stop` is the minimal set; add `PostToolUse` with a custom
progress if you want finer updates. Hook failures are non-fatal to Claude
Code — the command should still exit 0; `hook.sh` exits with `report.sh`'s
status (0 ok, 1 HTTP error, 2 network error), so prefix with
`|| true` if you want hooks to never surface errors in the session.
