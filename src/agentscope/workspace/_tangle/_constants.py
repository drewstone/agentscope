# -*- coding: utf-8 -*-
"""Constants for :class:`TangleWorkspace`.

Only defaults that cannot be derived on the shared sandbox base live
here: environment, timeouts, gateway port, sandbox metadata key, and
the sandbox-side anchors. Bootstrap commands live on the workspace.
"""

#: Default Tangle catalog environment. Docs name ``universal`` as the
#: default image: Python, pip, and Node.js are present, and user data
#: under ``/home/agent`` survives stop/resume.
DEFAULT_ENVIRONMENT = "universal"

#: Default wait / create timeout in seconds.
DEFAULT_TIMEOUT = 300

#: Per-command timeout for first-time bootstrap shell commands.
BOOTSTRAP_COMMAND_TIMEOUT = 600.0

#: Default port the in-sandbox gateway listens on.
DEFAULT_GATEWAY_PORT = 5600

#: Default interval for the manager-side TTL sweeper.
DEFAULT_SWEEP_INTERVAL = 300.0

#: Documented default working directory inside a Tangle sandbox.
SANDBOX_USER_HOME = "/home/agent"

#: Agent-visible workspace root. Tangle persists ``/home/agent``.
SANDBOX_WORKDIR = f"{SANDBOX_USER_HOME}/workspace"

#: Gateway home under the persisted sandbox home directory.
GATEWAY_HOME = f"{SANDBOX_USER_HOME}/.agentscope"

#: User-local bin directory used because sandbox commands have no root.
LOCAL_BIN = f"{SANDBOX_USER_HOME}/.local/bin"

#: Sandbox metadata key used to map workspace_id to a Tangle sandbox.
#: ``GET /v1/sandboxes`` has no metadata filter, so lookup lists
#: sandboxes and matches this key on the client.
METADATA_WORKSPACE_ID_KEY = "agentscope.workspace.id"

#: Page size used when listing sandboxes for reattachment.
LIST_PAGE_SIZE = 100

#: Official ripgrep release used when ``rg`` is missing. Sandbox
#: commands cannot install system packages with apt.
RIPGREP_VERSION = "14.1.1"

#: Python ``box.exec`` waits at most this many seconds. Longer or
#: untimed commands go through ``box.process.spawn_exact``.
EXEC_MAX_TIMEOUT_SECONDS = 600.0
