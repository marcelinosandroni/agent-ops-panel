# OpenCode → Agent Ops Panel

OpenCode has no built-in lifecycle shell hook, so the portable integration is
a thin wrapper: it reports `running` before `opencode run` and `done`/`blocked`
afterwards.

## Setup

```bash
export PANEL_URL=http://127.0.0.1:8766
export PANEL_TOKEN="<your token>"   # omit when PANEL_AUTH=none

# instead of: opencode run "fix the login bug"
~/agent-ops-panel/examples/agents/opencode/opencode-report.sh login-fix "fix the login bug"
```

Optional alias:

```bash
alias oc='~/agent-ops-panel/examples/agents/opencode/opencode-report.sh'
oc login-fix "fix the login bug"
```

## Plugin alternative

If you drive OpenCode through its JS plugin API, call the same HTTP endpoint from
your plugin (or shell out to `report.sh`):

```js
// .opencode/plugin/agent-ops-panel.js (sketch)
import { $ } from "bun";
const report = "/ABS/PATH/agent-ops-panel/scripts/report.sh";
export default async () => ({
  event: async ({ event }) => {
    if (event?.type === "session.idle") {
      await $`${report} --agent opencode --task ${event.properties?.sessionID} --status done --progress 100 --quiet`.quiet();
    }
  },
});
```

Check your OpenCode version's plugin event names before relying on the sketch;
the wrapper above works everywhere because it only needs bash and python3.
