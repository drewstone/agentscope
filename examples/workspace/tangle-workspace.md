# Tangle Workspace

AgentScope workspace backed by [Tangle Sandbox](https://tangle.tools).
Tool calls run inside a Tangle sandbox through `TangleBackend`.

This provider lives in-tree, matching the other remote sandbox
backends (`E2BWorkspace`, `DaytonaWorkspace`, `OpenSandboxWorkspace`).
AgentScope does not currently ship community workspace providers as
separate packages.

## Prerequisites

- Python 3.11+
- `pip install "agentscope[workspace-tangle]"`
- A Tangle API key in `TANGLE_API_KEY`, created at
  https://id.tangle.tools/app/keys

The implementation targets `tangle-sandbox` 0.2.1 and these routes:

- `POST /v1/sandboxes`
- `GET /v1/sandboxes`
- `GET /v1/sandboxes/{id}`
- `POST /v1/sandboxes/{id}/stop`
- `POST /v1/sandboxes/{id}/resume`
- `DELETE /v1/sandboxes/{id}`
- sandbox `exec`, `fs.download`, and `fs.upload_data`

## Usage

```python
from agentscope.workspace import TangleWorkspace

ws = TangleWorkspace(
    workspace_id="my-workspace",
    api_key="",  # falls back to TANGLE_API_KEY
)
await ws.initialize()
backend = ws.get_backend()
result = await backend.exec_shell(["python3", "--version"])
print(result.stdout.decode())
await ws.close()  # stops the sandbox and keeps /home/agent
```

`close()` calls `stop()`, not `delete()`. The next `initialize()` with
the same `workspace_id` lists sandboxes, matches
`agentscope.workspace.id` in metadata, and resumes the stopped
sandbox.

`TangleWorkspaceManager` caches workspaces and stops idle ones.

## Notes

- New sandboxes are created with `agent=False`. AgentScope supplies
  its own agent loop; the sandbox is used for commands and files.
- Sandbox commands run without root. Bootstrap installs `uv` and, if
  needed, `rg` under `/home/agent/.local/bin`.
- Tangle does not document a lease-renewal API. Idle or lifetime
  timers stop the sandbox. The next backend call refreshes and
  resumes it.
- `GET /v1/sandboxes` has no documented metadata filter, so
  reattachment lists sandboxes and matches metadata locally.
- Python `box.exec` waits at most 600 seconds. Untimed commands and
  longer timeouts use `box.process.spawn_exact`.
- Filesystem helpers call `fs` only under `/home/agent`. Paths such
  as `/tmp` use shell commands.
- `CreateSandboxOptions` in 0.2.1 has no `privilege` field, so create
  does not send one.
