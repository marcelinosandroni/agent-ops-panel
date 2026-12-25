# Codex → Agent Ops Panel

Two complementary pieces:

1. **`AGENTS.md`** — instructions Codex reads in the repo; it tells the agent
   to report milestones itself with `scripts/report.sh` (`--agent codex`).
2. **`codex-report.sh`** — wrapper around `codex exec` that reports `running`
   before and `done`/`blocked` after, so updates happen even if the model
   forgets to report.

## Setup

```bash
export PANEL_URL=http://127.0.0.1:8766
export PANEL_TOKEN="<your token>"   # omit when PANEL_AUTH=none

cp examples/agents/codex/AGENTS.md ./AGENTS.md   # or append to your own

~/agent-ops-panel/examples/agents/codex/codex-report.sh parser-fix "refactor the parser"
```

`codex exec` is used non-interactively; if you run interactive Codex instead,
copy `AGENTS.md` and let the agent call `scripts/report.sh` directly.
