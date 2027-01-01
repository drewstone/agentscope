# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""Test cases for :class:`TangleWorkspaceManager`."""

import asyncio
import unittest
from unittest.async_case import IsolatedAsyncioTestCase
from unittest.mock import patch

from agentscope.app.workspace_manager import TangleWorkspaceManager
from agentscope.workspace import TangleWorkspace


class _FakeSandbox:
    """Tangle sandbox double recording stop and delete."""

    def __init__(self) -> None:
        self.stopped = False
        self.deleted = False

    async def stop(self) -> None:
        """Record a disk-preserving stop."""
        self.stopped = True

    async def delete(self) -> None:
        """Record a permanent delete."""
        self.deleted = True


class _FakeWorkspace:
    """Workspace double whose ``close`` stops the sandbox."""

    created: list["_FakeWorkspace"] = []
    initialize_error: Exception | None = None

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.workspace_id = str(kwargs.get("workspace_id") or "new-id")
        self.initialized = False
        self.closed = False
        self._sandbox: _FakeSandbox | None = _FakeSandbox()
        self._sandbox_created = True
        self.sandbox = self._sandbox
        _FakeWorkspace.created.append(self)

    async def initialize(self) -> None:
        """Mark initialized, or raise the configured error."""
        await asyncio.sleep(0)
        if _FakeWorkspace.initialize_error is not None:
            raise _FakeWorkspace.initialize_error
        self.initialized = True

    async def close(self) -> None:
        """Stop the sandbox, as the real close does."""
        if self._sandbox is not None:
            await self._sandbox.stop()
            self._sandbox = None
        self.closed = True


class TestTangleWorkspaceManager(IsolatedAsyncioTestCase):
    """Manager cache, metadata, and failed-init disposal."""

    async def asyncSetUp(self) -> None:
        """Patch the workspace class used by the manager."""
        _FakeWorkspace.created.clear()
        _FakeWorkspace.initialize_error = None
        self.workspace_patch = patch(
            "agentscope.app.workspace_manager."
            "_tangle_workspace_manager.TangleWorkspace",
            _FakeWorkspace,
        )
        self.workspace_patch.start()

    async def asyncTearDown(self) -> None:
        """Undo patches."""
        self.workspace_patch.stop()

    async def test_get_workspace_forwards_config_and_metadata(self) -> None:
        """Manager forwards Tangle config and user/agent metadata."""
        manager = TangleWorkspaceManager(
            api_key="key",
            base_url="https://sandbox.example",
            env={"A": "B"},
            sandbox_metadata={"team": "agents"},
            extra_pip=["x"],
            runtime="docker",
        )
        workspace = await manager.get_workspace("u1", "a1", "s1", "wid")
        self.assertIs(workspace, _FakeWorkspace.created[0])
        self.assertTrue(workspace.initialized)
        self.assertEqual(workspace.kwargs["workspace_id"], "wid")
        self.assertEqual(workspace.kwargs["api_key"], "key")
        self.assertEqual(
            workspace.kwargs["sandbox_metadata"]["agentscope.user.id"],
            "u1",
        )
        self.assertEqual(
            workspace.kwargs["sandbox_metadata"]["team"],
            "agents",
        )

    async def test_cache_hit_reuses_workspace(self) -> None:
        """A second lookup returns the cached workspace."""
        manager = TangleWorkspaceManager()
        first = await manager.get_workspace("u1", "a1", "s1", "wid")
        second = await manager.get_workspace("u1", "a1", "s2", "wid")
        self.assertIs(first, second)
        self.assertEqual(len(_FakeWorkspace.created), 1)

    async def test_failed_initialize_deletes_created_sandbox(self) -> None:
        """A sandbox created by the failed attempt is deleted."""
        _FakeWorkspace.initialize_error = RuntimeError("sandbox failed")
        manager = TangleWorkspaceManager()
        with self.assertRaisesRegex(RuntimeError, "sandbox failed"):
            await manager.get_workspace("u1", "a1", "s1", "wid")
        workspace = _FakeWorkspace.created[0]
        self.assertTrue(workspace.sandbox.deleted)
        self.assertTrue(workspace.closed)

    async def test_close_stops_cached_workspace(self) -> None:
        """``close`` stops the sandbox and drops the cache entry."""
        manager = TangleWorkspaceManager()
        workspace = await manager.get_workspace("u1", "a1", "s1", "wid")
        await manager.close("wid")
        self.assertTrue(workspace.sandbox.stopped)
        self.assertTrue(workspace.closed)


class TestTangleWorkspaceImport(unittest.TestCase):
    """Public exports stay importable without constructing a client."""

    def test_public_exports(self) -> None:
        """Workspace and manager classes are exported."""
        self.assertTrue(issubclass(TangleWorkspace, object))
        self.assertTrue(issubclass(TangleWorkspaceManager, object))
