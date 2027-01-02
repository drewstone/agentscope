# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""Mocked lifecycle tests for :class:`TangleWorkspace`."""

import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.workspace import TangleBackend, TangleWorkspace
from agentscope.workspace._tangle._constants import (
    METADATA_WORKSPACE_ID_KEY,
    SANDBOX_WORKDIR,
)


class _Status:
    """Tiny stand-in for ``SandboxStatus``."""

    def __init__(self, value: str) -> None:
        self.value = value


class _FakeSandbox:
    """Sandbox double used by workspace lifecycle tests."""

    def __init__(
        self,
        sandbox_id: str,
        status: str,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.id = sandbox_id
        self.status = _Status(status)
        self.metadata = dict(metadata or {})
        self.created_at = "2027-01-01T00:00:00Z"
        self.started_at = self.created_at
        self.last_activity_at = self.created_at
        self.stop = AsyncMock()
        self.resume = AsyncMock(side_effect=self._resume)
        self.delete = AsyncMock()
        self.refresh = AsyncMock(side_effect=self._refresh)
        self.wait_for = AsyncMock(side_effect=self._wait)
        self.exec = AsyncMock(
            return_value=SimpleNamespace(exit_code=0, stdout="", stderr=""),
        )
        self.fs = SimpleNamespace(
            download=AsyncMock(return_value=b""),
            upload_data=AsyncMock(),
        )

    async def _resume(self, *_args: Any, **_kwargs: Any) -> None:
        self.status = _Status("running")

    async def _refresh(self) -> None:
        return None

    async def _wait(self, *_args: Any, **_kwargs: Any) -> None:
        self.status = _Status("running")


class _FakeClient:
    """``AsyncSandbox`` double."""

    def __init__(self) -> None:
        self.created: list[_FakeSandbox] = []
        self.listed: list[_FakeSandbox] = []
        self.closed = False
        self.create = AsyncMock(side_effect=self._create)
        self.list = AsyncMock(side_effect=self._list)
        self.get = AsyncMock(return_value=None)
        self.close = AsyncMock(side_effect=self._close)

    async def _create(self, **kwargs: Any) -> _FakeSandbox:
        sandbox = _FakeSandbox(
            "sbx-new",
            "running",
            kwargs.get("metadata"),
        )
        self.created.append(sandbox)
        return sandbox

    async def _list(self, **_kwargs: Any) -> list[_FakeSandbox]:
        return list(self.listed)

    async def _close(self) -> None:
        self.closed = True


@unittest.skipUnless(
    find_spec("tangle_sandbox"),
    "tangle-sandbox SDK is not installed",
)
class TestTangleWorkspaceLifecycle(unittest.IsolatedAsyncioTestCase):
    """Create, reattach, stop, and bootstrap command shape."""

    async def test_initialize_creates_when_none_match(self) -> None:
        """A missing metadata match creates a new sandbox."""
        client = _FakeClient()
        workspace = TangleWorkspace(workspace_id="wid-1")
        with patch.object(
            workspace,
            "_get_client",
            AsyncMock(return_value=client),
        ), patch.object(
            workspace,
            "_setup_mcp_gateway",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_restore_mcp_specs",
            AsyncMock(return_value={}),
        ), patch.object(
            workspace,
            "_ensure_workspace_layout",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_migrate_skill_layout",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_setup_skills",
            AsyncMock(),
        ):
            workspace._client = client
            await workspace.initialize()

        self.assertTrue(workspace._sandbox_created)
        self.assertEqual(workspace.sandbox_id, "sbx-new")
        awaited = client.create.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        create_kwargs = awaited.kwargs
        self.assertFalse(create_kwargs["agent"])
        self.assertNotIn("privilege", create_kwargs)
        self.assertEqual(
            create_kwargs["metadata"][METADATA_WORKSPACE_ID_KEY],
            "wid-1",
        )
        await workspace.close()
        client.created[0].stop.assert_awaited()
        self.assertTrue(client.closed)

    async def test_initialize_resumes_stopped_match(self) -> None:
        """A stopped sandbox with the same workspace id is resumed."""
        existing = _FakeSandbox(
            "sbx-old",
            "stopped",
            {METADATA_WORKSPACE_ID_KEY: "wid-2"},
        )
        client = _FakeClient()
        client.listed = [existing]
        workspace = TangleWorkspace(workspace_id="wid-2")
        with patch.object(
            workspace,
            "_get_client",
            AsyncMock(return_value=client),
        ), patch.object(
            workspace,
            "_setup_mcp_gateway",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_restore_mcp_specs",
            AsyncMock(return_value={}),
        ), patch.object(
            workspace,
            "_ensure_workspace_layout",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_migrate_skill_layout",
            AsyncMock(),
        ), patch.object(
            workspace,
            "_setup_skills",
            AsyncMock(),
        ):
            workspace._client = client
            await workspace.initialize()

        client.create.assert_not_awaited()
        existing.resume.assert_awaited()
        self.assertFalse(workspace._sandbox_created)
        self.assertEqual(workspace.sandbox_id, "sbx-old")
        await workspace.close()

    async def test_bootstrap_avoids_root_package_installs(self) -> None:
        """Bootstrap stays in user space because commands have no root."""
        workspace = TangleWorkspace(workspace_id="wid-3")
        workspace._backend = TangleBackend(
            _FakeSandbox("sbx", "running"),
            SANDBOX_WORKDIR,
        )
        commands = workspace._bootstrap_commands()
        joined = "\n".join(commands)
        self.assertNotIn("apt-get", joined)
        self.assertNotIn("sudo", joined)
        self.assertIn("/home/agent/.local/bin", joined)
        self.assertIn("astral.sh/uv/", joined)
        self.assertEqual(workspace.workdir, SANDBOX_WORKDIR)
