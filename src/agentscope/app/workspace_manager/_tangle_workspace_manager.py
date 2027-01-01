# -*- coding: utf-8 -*-
"""TangleWorkspaceManager — lifecycle manager for Tangle workspaces.

Mirrors :class:`DaytonaWorkspaceManager` in its public surface so
service-layer callers do not branch on backend.

Tangle-specific behavior:

* Reattachment uses sandbox metadata. The workspace writes
  ``agentscope.workspace.id`` at create time and looks it up inside
  :meth:`TangleWorkspace.initialize`.
* ``user_id`` / ``agent_id`` are forwarded as extra metadata. They do
  not participate in cache resolution.
* Each workspace owns its ``AsyncSandbox`` client.
* Idle workspaces are evicted by a background sweeper.
* ``close_all`` fans calls out because ``stop()`` is a remote call.
"""

import asyncio
import time
from typing import Self, cast

from ..._logging import logger
from ...mcp import MCPClient
from ...workspace import TangleWorkspace, WorkspaceBase
from ...workspace._tangle._constants import (
    DEFAULT_ENVIRONMENT,
    DEFAULT_GATEWAY_PORT,
    DEFAULT_SWEEP_INTERVAL,
    DEFAULT_TIMEOUT,
)
from ._base import IsolationPolicy, WorkspaceManagerBase


class TangleWorkspaceManager(WorkspaceManagerBase):
    """Manages :class:`TangleWorkspace` instances with TTL caching.

    Use the manager as an async context manager: entering it starts
    the TTL sweeper, exiting it stops the sweeper and closes every
    cached workspace.
    """

    def __init__(
        self,
        *,
        isolation: IsolationPolicy = IsolationPolicy.PER_AGENT,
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
        default_mcps: list[MCPClient] | None = None,
        skill_paths: list[str] | None = None,
        ttl: float = 3600.0,
        sweep_interval: float = DEFAULT_SWEEP_INTERVAL,
    ) -> None:
        """Initialize the Tangle workspace manager.

        Args:
            isolation (`IsolationPolicy`, defaults to `PER_AGENT`):
                Isolation grain for :meth:`assign_workspace_id`.
            environment (`str`, defaults to `DEFAULT_ENVIRONMENT`):
                Catalog environment or image passed to every workspace.
            api_key (`str`, defaults to `""`):
                Tangle API key. Empty string lets the SDK read
                ``TANGLE_API_KEY``.
            base_url (`str`, defaults to `""`):
                Optional Sandbox API base URL.
            timeout_seconds (`int`, defaults to `DEFAULT_TIMEOUT`):
                Seconds to wait for create, resume, and readiness.
            gateway_port (`int`, defaults to `DEFAULT_GATEWAY_PORT`):
                TCP port the in-sandbox gateway listens on.
            env (`dict[str, str] | None`, optional):
                Environment variables baked into new sandboxes.
            sandbox_metadata (`dict[str, str] | None`, optional):
                Extra metadata merged with workspace, user, and agent
                keys.
            extra_pip (`list[str] | None`, optional):
                Extra packages installed into the gateway venv.
            runtime (`str`, defaults to `""`):
                ``docker`` or ``firecracker``. Empty omits the field.
            idle_timeout_seconds (`int | None`, optional):
                Idle stop interval forwarded to each workspace.
            max_lifetime_seconds (`int | None`, optional):
                Lifetime stop interval forwarded to each workspace.
            max_spend_usd (`float | None`, optional):
                Spend cap forwarded to each workspace.
            default_mcps (`list[MCPClient] | None`, optional):
                MCP clients seeded into brand-new workspaces.
            skill_paths (`list[str] | None`, optional):
                Skill directories seeded into brand-new workspaces.
            ttl (`float`, defaults to `3600.0`):
                Seconds before an idle cached workspace is stopped.
            sweep_interval (`float`, defaults to `DEFAULT_SWEEP_INTERVAL`):
                How often the background sweeper looks for idle
                workspaces.
        """
        self._environment = environment
        self._api_key = api_key
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds
        self._gateway_port = gateway_port
        self._env = dict(env or {})
        self._sandbox_metadata = dict(sandbox_metadata or {})
        self._extra_pip = list(extra_pip or [])
        self._runtime = runtime
        self._idle_timeout_seconds = idle_timeout_seconds
        self._max_lifetime_seconds = max_lifetime_seconds
        self._max_spend_usd = max_spend_usd
        self._default_mcps = list(default_mcps or [])
        self._skill_paths = list(skill_paths or [])
        self._ttl = ttl
        self._sweep_interval = sweep_interval
        super().__init__(isolation=isolation)

        self._cache: dict[str, tuple[TangleWorkspace, float]] = {}
        self._lock = asyncio.Lock()
        self._sweep_task: asyncio.Task | None = None

    def _metadata_for(
        self,
        user_id: str,
        agent_id: str,
    ) -> dict[str, str]:
        """Build user and agent metadata for dashboard filtering."""
        return {
            "agentscope.user.id": user_id,
            "agentscope.agent.id": agent_id,
            **self._sandbox_metadata,
        }

    async def _build_and_start(
        self,
        *,
        workspace_id: str | None,
        user_id: str,
        agent_id: str,
    ) -> TangleWorkspace:
        """Construct a :class:`TangleWorkspace` and initialize it."""
        ws = TangleWorkspace(
            workspace_id=workspace_id,
            environment=self._environment,
            api_key=self._api_key,
            base_url=self._base_url,
            timeout_seconds=self._timeout_seconds,
            gateway_port=self._gateway_port,
            env=self._env,
            sandbox_metadata=self._metadata_for(user_id, agent_id),
            extra_pip=self._extra_pip,
            runtime=self._runtime,
            idle_timeout_seconds=self._idle_timeout_seconds,
            max_lifetime_seconds=self._max_lifetime_seconds,
            max_spend_usd=self._max_spend_usd,
            default_mcps=self._default_mcps,
            skill_paths=self._skill_paths,
        )
        try:
            await ws.initialize()
        except BaseException:
            await self._dispose_uninitialized(ws)
            raise
        return ws

    async def _dispose_uninitialized(
        self,
        workspace: WorkspaceBase,
    ) -> None:
        """Delete a new sandbox, or stop an existing one for retry."""
        ws = cast(TangleWorkspace, workspace)
        sandbox = ws._sandbox  # pylint: disable=protected-access
        if (
            sandbox is not None
            and ws._sandbox_created  # pylint: disable=protected-access
        ):
            try:
                await sandbox.delete()
                # pylint: disable-next=protected-access
                ws._sandbox = None
            except Exception as exc:
                logger.warning(
                    "TangleWorkspaceManager: failed to delete unclaimed "
                    "sandbox %s: %s",
                    ws.workspace_id,
                    exc,
                )
        await super()._dispose_uninitialized(ws)

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str | None = None,
    ) -> TangleWorkspace:
        """Return an initialized workspace, reattaching on cache miss.

        Args:
            user_id (`str`):
                Owning user identifier, forwarded as sandbox metadata.
            agent_id (`str`):
                Agent identifier, forwarded as sandbox metadata.
            session_id (`str`):
                Session identifier. Unused; sessions partition under
                ``sessions/<session_id>/``.
            workspace_id (`str | None`, optional):
                Stable workspace identifier and cache key.

        Returns:
            `TangleWorkspace`:
                A live, initialized workspace.
        """
        del session_id

        if not workspace_id:
            workspace_id = await self.assign_workspace_id(
                user_id=user_id,
                agent_id=agent_id,
                session_id="",
            )
        workspace_id = cast(str, workspace_id)

        async with self._lock:
            cached = self._cache.get(workspace_id)
            if cached is not None:
                ws, _ = cached
                self._cache[workspace_id] = (ws, time.monotonic())
                return ws

        async with self._workspace_lock(workspace_id), self._lock:
            cached = self._cache.get(workspace_id)
            if cached is not None:
                ws, _ = cached
                self._cache[workspace_id] = (ws, time.monotonic())
                return ws

            ws = await self._build_and_start(
                workspace_id=workspace_id,
                user_id=user_id,
                agent_id=agent_id,
            )
            self._cache[workspace_id] = (ws, time.monotonic())
            return ws

    async def close(self, workspace_id: str) -> None:
        """Stop the sandbox and evict a single workspace."""
        async with self._lock:
            entry = self._cache.pop(workspace_id, None)
        if entry is None:
            return
        ws, _ = entry
        await self._safe_close(ws)

    async def close_all(self) -> None:
        """Stop every cached workspace in parallel."""
        async with self._lock:
            entries = list(self._cache.values())
            self._cache.clear()
        if not entries:
            return
        await asyncio.gather(
            *(self._safe_close(ws) for ws, _ in entries),
            return_exceptions=True,
        )

    async def __aenter__(self) -> Self:
        """Start the TTL sweeper task."""
        if self._sweep_task is None:
            self._sweep_task = asyncio.create_task(self._sweep_loop())
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Stop the sweeper, then close every workspace."""
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            try:
                await self._sweep_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sweep_task = None
        await self.close_all()

    async def _sweep_loop(self) -> None:
        """Periodically stop idle workspaces."""
        while True:
            try:
                await asyncio.sleep(self._sweep_interval)
            except asyncio.CancelledError:
                return
            try:
                await self._sweep_once()
            except Exception:
                logger.exception("Tangle workspace sweeper tick failed")

    async def _sweep_once(self) -> None:
        """Evict idle workspaces that no run holds."""
        await self._sweep_expired(
            self._cache,
            self._lock,
            time.monotonic() - self._ttl,
            self._safe_close,
        )

    @staticmethod
    async def _safe_close(ws: TangleWorkspace) -> None:
        """Close a workspace, logging any failure instead of raising."""
        try:
            await ws.close()
        except Exception:
            logger.exception(
                "Failed to close TangleWorkspace %s",
                ws.workspace_id,
            )
