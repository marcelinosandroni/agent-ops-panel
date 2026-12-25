# Agent Ops Panel reporting (Codex)

This repository reports progress to the Agent Ops Panel. Use the report CLI
when you start and finish a task, and when you are blocked.

```bash
# start (once per task)
scripts/report.sh --agent codex --task "$TASK_ID" --title "$TASK_TITLE" \
  --status running --progress 10

# milestone (optional, 0-100)
scripts/report.sh --agent codex --task "$TASK_ID" --title "$TASK_TITLE" \
  --status running --progress 60 --note "tests passing"

# finish
scripts/report.sh --agent codex --task "$TASK_ID" --title "$TASK_TITLE" \
  --status done --progress 100
```

Rules:
- `PANEL_URL` and `PANEL_TOKEN` come from the environment (the wrapper sets
  them; never hardcode or print the token).
- `--task` is the stable task id; re-sending the same id updates the entry.
- Statuses: `running | done | blocked | needs_input | waiting`.
- If the panel is unreachable, ignore the error (`|| true`) and keep working.
