# -*- coding: utf-8 -*-
"""TangleWorkspace — sandboxed workspace backed by Tangle Sandbox.

Mirrors :class:`DaytonaWorkspace` at the AgentScope boundary and uses
the documented ``tangle-sandbox`` Python SDK:

* **Lifecycle.** ``initialize()`` lists sandboxes, matches
  ``agentscope.workspace.id`` in metadata, resumes a stopped sandbox
  or creates a new one with ``agent=False``. ``close()`` calls
  ``stop()`` so the disk under ``/home/agent`` survives.
* **Persistence.** Only ``/home/agent`` is saved across stop/resume.
* **Bootstrap.** Sandbox commands run without root, so bootstrap
  installs uv and ripgrep under ``~/.local/bin`` and does not use apt.
* **MCP gateway.** Same in-sandbox gateway as the other remote
  backends. Host calls go through :class:`GatewayClient` and
  ``exec_shell``.
* **Reattachment.** ``GET /v1/sandboxes`` documents status, limit,
  offset, scope, run, and createdByKey. It does not document a
  metadata filter, so this workspace lists pages and matches
  ``agentscope.workspace.id`` locally.

TODO: Tangle does not document a lease-renewal call. Idle and lifetime
timers stop the sandbox; the next tool call resumes it. The Python
SDK also does not yet expose ``box.lifetime``.
"""

from __future__ import annotations

import shlex
from typing import Any

from ..._logging import logger
from ...mcp import MCPClient
from .._sandboxed_base import SandboxedWorkspaceBase
from .._utils import (
    UV_VERSION,
    _GATEWAY_BASE_REQUIREMENTS,
    DEFAULT_WORKSPACE_INSTRUCTIONS,
)
from ._constants import (
    BOOTSTRAP_COMMAND_TIMEOUT,
    DEFAULT_ENVIRONMENT,
    DEFAULT_GATEWAY_PORT,
    DEFAULT_TIMEOUT,
    GATEWAY_HOME,
    LIST_PAGE_SIZE,
    LOCAL_BIN,
    METADATA_WORKSPACE_ID_KEY,
    RIPGREP_VERSION,
    SANDBOX_WORKDIR,
)
from ._tangle_backend import TangleBackend


def _status_value(status: Any) -> str:
    """Normalize SDK enum or string sandbox states."""
    value = getattr(status, "value", status)
    return "" if value is None else str(value).lower()


def _metadata_of(sandbox: Any) -> dict[str, Any]:
    """Return sandbox metadata as a dict."""
    metadata = getattr(sandbox, "metadata", None)
    return dict(metadata) if isinstance(metadata, dict) else {}


class TangleWorkspace(SandboxedWorkspaceBase):
    """Workspace backed by a Tangle cloud sandbox.

    ``default_mcps`` and ``skill_paths`` are seed-time inputs and are
    not retained as instance state past :meth:`initialize`.
    """

    _gateway_home = GATEWAY_HOME
    _bootstrap_cmd_timeout = BOOTSTRAP_COMMAND_TIMEOUT

    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        environment: str = DEFAULT_ENVIRONMENT,
        api_key: str = "",
        base_url: str = "",
        timeout_seconds: int = DEFAULT_TIMEOUT,
        gateway_port: int = DEFAULT_GATEWAY_PORT,
        env: dict[str, str] | None = None,
        sandbox_metadata: dict[str, str] | None = None,
        extra_pip: list[str] | None = None,
        runtime: str = "",
        idle_timeout_seconds: int | None = None,
        max_lifetime_seconds: int | None = None,
        max_spend_usd: float | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
        default_mcps: list[MCPClient] | None = None,
        skill_paths: list[str] | None = None,
    ) -> None:
        """Construct a :class:`TangleWorkspace`.

        The sandbox is not started here. Call :meth:`initialize` or use
        the workspace as an async context manager.

        Args:
            workspace_id (`str | None`, optional):
                Stable identifier stored in sandbox metadata.
            environment (`str`, defaults to `DEFAULT_ENVIRONMENT`):
                Catalog environment, ``template:<id>``, or image ref.
            api_key (`str`, defaults to `""`):
                Tangle API key. Empty string lets the SDK read
                ``TANGLE_API_KEY``.
            base_url (`str`, defaults to `""`):
                Optional Sandbox API base URL. Empty string lets the
                SDK use ``TANGLE_BASE_URL``, ``SANDBOX_BASE_URL``, or
                ``https://sandbox.tangle.tools``.
            timeout_seconds (`int`, defaults to `DEFAULT_TIMEOUT`):
                Seconds to wait for create, resume, and readiness.
            gateway_port (`int`, defaults to `DEFAULT_GATEWAY_PORT`):
                TCP port the in-sandbox gateway listens on.
            env (`dict[str, str] | None`, optional):
                Environment variables baked into a new sandbox. Also
                passed to ``resume`` when the platform asks for them.
            sandbox_metadata (`dict[str, str] | None`, optional):
                Extra metadata merged with the workspace-id tag.
            extra_pip (`list[str] | None`, optional):
                Extra packages installed into the gateway venv.
            runtime (`str`, defaults to `""`):
                ``docker`` or ``firecracker``. Empty omits the field.
            idle_timeout_seconds (`int | None`, optional):
                Stop after this much inactivity. ``None`` leaves the
                platform default.
            max_lifetime_seconds (`int | None`, optional):
                Wall-clock limit. Create and resume start a new
                interval. ``None`` leaves the platform default.
            max_spend_usd (`float | None`, optional):
                Spend cap for compute and Router calls.
            instructions (`str`, defaults to `DEFAULT_WORKSPACE_INSTRUCTIONS`):
                System-prompt fragment template.
            default_mcps (`list[MCPClient] | None`, optional):
                MCPs registered on first init when no ``.mcp`` exists.
            skill_paths (`list[str] | None`, optional):
                Local skill dirs seeded into ``skills/`` on first init.
        """
        super().__init__(
            workspace_id=workspace_id,
            default_mcps=default_mcps,
            skill_paths=skill_paths,
        )
        self.workdir = SANDBOX_WORKDIR
        self.environment = environment
        self.api_key = api_key
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.gateway_port = gateway_port
        self.env: dict[str, str] = dict(env or {})
        self.sandbox_metadata: dict[str, str] = dict(sandbox_metadata or {})
        self.extra_pip: list[str] = list(extra_pip or [])
        self.runtime = runtime
        self.idle_timeout_seconds = idle_timeout_seconds
        self.max_lifetime_seconds = max_lifetime_seconds
        self.max_spend_usd = max_spend_usd
        self.instructions = instructions.format(
            backend="Tangle-based",
            workdir=self.workdir,
        )

        self._client: Any = None
        self._sandbox: Any = None
        self._sandbox_created = False
        self._backend: TangleBackend | None = None

    @property
    def sandbox_id(self) -> str | None:
        """Tangle sandbox id, or ``None`` if not started."""
        return self._sandbox.id if self._sandbox is not None else None

    async def prepare_for_reuse(self) -> bool:
        """Resume a stopped sandbox, or report that it is gone.

        Tangle has no documented lease-renewal call. Readiness means
        the sandbox still exists and is running, resuming it when the
        platform stopped it for idle or lifetime expiry.
        """
        if self._sandbox is None:
            return False
        try:
            await self._sandbox.refresh()
        except Exception as exc:
            if _is_gone(exc):
                logger.warning(
                    "Tangle sandbox %r is gone",
                    self.sandbox_id,
                )
                return False
            logger.warning(
                "Failed to refresh Tangle workspace %r: %s",
                self.workspace_id,
                exc,
            )
            return True
        status = _status_value(self._sandbox.status)
        if status in {"deleted", "expired", "failed"}:
            return False
        if status == "stopped":
            try:
                await self._resume_sandbox(self._sandbox)
            except Exception as exc:
                logger.warning(
                    "Failed to resume Tangle workspace %r: %s",
                    self.workspace_id,
                    exc,
                )
                return False
        elif status != "running":
            try:
                await self._wait_until_running(self._sandbox)
            except Exception as exc:
                logger.warning(
                    "Tangle sandbox %r did not become ready: %s",
                    self.sandbox_id,
                    exc,
                )
                return False
        return True

    async def _provision_backend(self) -> None:
        """Reattach or create the sandbox and bind the backend."""
        await self._attach_or_create_sandbox()
        self._backend = TangleBackend(
            self._sandbox,
            workdir=SANDBOX_WORKDIR,
            prepare_for_reuse=self.prepare_for_reuse,
        )

    async def _teardown_backend(self) -> None:
        """Stop the sandbox, keep the disk, and close the client."""
        if self._sandbox is not None:
            try:
                await self._sandbox.stop()
            except Exception as exc:
                logger.warning("TangleWorkspace: stop failed: %s", exc)
            self._sandbox = None
        self._sandbox_created = False
        if self._client is not None:
            try:
                await self._client.close()
            except Exception as exc:
                logger.warning(
                    "TangleWorkspace: client close failed: %s",
                    exc,
                )
            self._client = None

    async def get_instructions(self) -> str:
        """Return the system-prompt fragment for this workspace."""
        return self.instructions.format(workdir=SANDBOX_WORKDIR)

    async def _get_client(self) -> Any:
        """Return the per-workspace async SDK client."""
        if self._client is not None:
            return self._client
        try:
            from tangle_sandbox import AsyncSandbox
        except ModuleNotFoundError as error:
            raise ImportError(
                "TangleWorkspace requires tangle-sandbox. "
                'Install it with: pip install "agentscope[workspace-tangle]"',
            ) from error

        kwargs: dict[str, Any] = {
            "timeout_ms": max(30_000, self.timeout_seconds * 1000),
        }
        if self.api_key:
            kwargs["api_key"] = self.api_key
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self._client = AsyncSandbox(**kwargs)
        return self._client

    async def _attach_or_create_sandbox(self) -> None:
        """Reattach by metadata, or create a new sandbox."""
        self._sandbox_created = False
        client = await self._get_client()
        existing = await self._find_existing_sandbox()
        if existing is not None:
            self._sandbox = existing
            await self._ensure_existing_ready(existing)
            return

        # tangle-sandbox 0.2.1 CreateSandboxOptions has no privilege
        # field, so create stays on the documented keys only.
        create_kwargs: dict[str, Any] = {
            "name": f"agentscope-{self.workspace_id}",
            "agent": False,
            "environment": self.environment,
            "metadata": {
                METADATA_WORKSPACE_ID_KEY: self.workspace_id,
                **self.sandbox_metadata,
            },
        }
        if self.env:
            create_kwargs["env"] = self.env
        if self.runtime:
            create_kwargs["runtime"] = self.runtime
        if self.idle_timeout_seconds is not None:
            create_kwargs["idle_timeout_seconds"] = self.idle_timeout_seconds
        if self.max_lifetime_seconds is not None:
            create_kwargs["max_lifetime_seconds"] = self.max_lifetime_seconds
        if self.max_spend_usd is not None:
            create_kwargs["max_spend_usd"] = self.max_spend_usd

        try:
            self._sandbox = await client.create(**create_kwargs)
            self._sandbox_created = True
        except Exception as exc:
            resource_id = getattr(exc, "resource_id", None)
            if resource_id:
                recovered = await client.get(str(resource_id))
                if recovered is not None:
                    self._sandbox = recovered
                    self._sandbox_created = True
            raise
        await self._wait_until_running(self._sandbox)

    async def _ensure_existing_ready(self, sandbox: Any) -> None:
        """Resume or wait until an existing sandbox is running."""
        status = _status_value(sandbox.status)
        if status == "stopped":
            await self._resume_sandbox(sandbox)
            return
        if status != "running":
            await self._wait_until_running(sandbox)

    async def _resume_sandbox(self, sandbox: Any) -> None:
        """Resume a stopped sandbox and wait until it is running."""
        from tangle_sandbox import SandboxError

        try:
            await sandbox.resume()
        except SandboxError as exc:
            if getattr(exc, "code", None) != "RESUME_ENV_REQUIRED":
                raise
            if not self.env:
                raise
            missing = getattr(exc, "missing_env_keys", None) or []
            resume_env = {
                key: self.env[key] for key in missing if key in self.env
            }
            if not resume_env:
                resume_env = dict(self.env)
            from tangle_sandbox import ResumeOptions

            await sandbox.resume(ResumeOptions(env=resume_env))
        await self._wait_until_running(sandbox)

    async def _wait_until_running(self, sandbox: Any) -> None:
        """Wait until the sandbox reports ``running``."""
        from tangle_sandbox import SandboxStatus, WaitForOptions

        await sandbox.wait_for(
            SandboxStatus.RUNNING,
            WaitForOptions(timeout_ms=self.timeout_seconds * 1000),
        )

    async def _find_existing_sandbox(self) -> Any:
        """List sandboxes and return the newest metadata match."""
        from tangle_sandbox import SandboxStatus

        client = await self._get_client()
        statuses = [
            SandboxStatus.PENDING,
            SandboxStatus.PROVISIONING,
            SandboxStatus.RUNNING,
            SandboxStatus.STOPPED,
        ]
        candidates: list[Any] = []
        offset = 0
        while True:
            page = await client.list(
                status=statuses,
                limit=LIST_PAGE_SIZE,
                offset=offset,
            )
            for sandbox in page:
                metadata = _metadata_of(sandbox)
                matched = metadata.get(METADATA_WORKSPACE_ID_KEY)
                if matched == self.workspace_id:
                    candidates.append(sandbox)
            if len(page) < LIST_PAGE_SIZE:
                break
            offset += len(page)

        if not candidates:
            return None
        if len(candidates) > 1:
            logger.warning(
                "TangleWorkspace: %d sandboxes match workspace_id=%r; "
                "attaching to most recent",
                len(candidates),
                self.workspace_id,
            )
        candidates.sort(key=_candidate_sort_key, reverse=True)
        return candidates[0]

    def _bootstrap_commands(self) -> list[str]:
        """User-space bootstrap commands for a fresh Tangle sandbox.

        Tangle documents that sandbox commands run without root, so
        this sequence does not call apt or sudo. uv and, when needed,
        ripgrep are installed under ``/home/agent/.local/bin``.

        TODO: The default image docs confirm Python and pip. They do
        not confirm that ``curl``, CA certificates, or ``rg`` are
        already present.
        """
        pip_pkgs = list(_GATEWAY_BASE_REQUIREMENTS) + list(self.extra_pip)
        pip_args = " ".join(shlex.quote(pkg) for pkg in pip_pkgs)
        uv_bin = f"{LOCAL_BIN}/uv"
        path_export = f'export PATH="{LOCAL_BIN}:$PATH"'
        rg_install = (
            f"{path_export} && "
            "if ! command -v rg >/dev/null 2>&1; then "
            "arch=$(uname -m) && "
            'case "$arch" in '
            "x86_64) target=x86_64-unknown-linux-musl ;; "
            "aarch64|arm64) target=aarch64-unknown-linux-gnu ;; "
            '*) echo "unsupported arch $arch" >&2; exit 1 ;; '
            "esac && "
            f"mkdir -p {shlex.quote(LOCAL_BIN)} && "
            "curl -LsSf "
            f"https://github.com/BurntSushi/ripgrep/releases/download/"
            f"{RIPGREP_VERSION}/ripgrep-{RIPGREP_VERSION}-"
            "${target}.tar.gz "
            "| tar -xz -C /tmp && "
            f"mv /tmp/ripgrep-{RIPGREP_VERSION}-"
            "${target}/rg "
            f"{shlex.quote(LOCAL_BIN)}/rg; "
            "fi"
        )
        return [
            f"{path_export} && command -v curl >/dev/null",
            rg_install,
            (
                f"{path_export} && "
                f"if ! test -x {shlex.quote(uv_bin)}; then "
                f"curl -LsSf https://astral.sh/uv/{UV_VERSION}/install.sh "
                f"| env UV_INSTALL_DIR={shlex.quote(LOCAL_BIN)} "
                "INSTALLER_NO_MODIFY_PATH=1 sh; fi"
            ),
            f"{path_export} && {shlex.quote(uv_bin)} venv "
            f"{shlex.quote(self._gateway_venv)}",
            f"{path_export} && {shlex.quote(uv_bin)} pip install --python "
            f"{shlex.quote(self._gateway_python)} {pip_args}",
            f"{path_export} && {shlex.quote(uv_bin)} pip install --python "
            f"{shlex.quote(self._gateway_python)} --no-deps 'agentscope'",
        ]


def _is_gone(error: BaseException) -> bool:
    """Return whether a refresh error means the sandbox is gone."""
    status = getattr(error, "status", None)
    code = str(getattr(error, "code", "") or "")
    return status in (404, "404") or code == "NOT_FOUND"


def _candidate_sort_key(sandbox: Any) -> str:
    """Newest-first sort key for duplicate metadata matches."""
    return str(
        getattr(sandbox, "last_activity_at", None)
        or getattr(sandbox, "started_at", None)
        or getattr(sandbox, "created_at", None)
        or getattr(sandbox, "id", ""),
    )
