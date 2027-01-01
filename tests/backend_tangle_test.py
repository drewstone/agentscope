# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""Unit tests for :class:`TangleBackend`."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentscope.tool import ExecResult
from agentscope.workspace import TangleBackend
from agentscope.workspace._lease import SandboxLeaseLost
from agentscope.workspace._tangle._constants import SANDBOX_WORKDIR


class _FakeFs:
    """Minimal ``box.fs`` double."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.download = AsyncMock(side_effect=self._download)
        self.upload_data = AsyncMock(side_effect=self._upload)

    async def _download(self, path: str) -> bytes:
        if path not in self.files:
            error = Exception("missing")
            error.status = 404  # type: ignore[attr-defined]
            error.code = "NOT_FOUND"  # type: ignore[attr-defined]
            raise error
        return self.files[path]

    async def _upload(self, path: str, data: bytes) -> None:
        self.files[path] = data


class _FakeSandbox:
    """Minimal async sandbox double."""

    def __init__(self) -> None:
        self.fs = _FakeFs()
        self.exec = AsyncMock(
            return_value=SimpleNamespace(
                exit_code=0,
                stdout="ok\n",
                stderr="",
            ),
        )


class TestTangleBackend(unittest.IsolatedAsyncioTestCase):
    """Backend primitives against a mocked sandbox."""

    def setUp(self) -> None:
        self.sandbox = _FakeSandbox()
        self.backend = TangleBackend(self.sandbox, SANDBOX_WORKDIR)

    async def test_exec_quotes_argv_and_uses_workdir(self) -> None:
        """Argv is POSIX-quoted and cwd defaults to the workspace."""
        result = await self.backend.exec_shell(["echo", "a b"])
        self.assertEqual(result, ExecResult(0, b"ok\n", b""))
        self.sandbox.exec.assert_awaited_once()
        awaited = self.sandbox.exec.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        args, kwargs = awaited
        self.assertEqual(args[0], "echo 'a b'")
        self.assertEqual(kwargs["cwd"], SANDBOX_WORKDIR)

    async def test_exec_timeout_maps_to_milliseconds(self) -> None:
        """Caller timeouts are converted to ``timeout_ms``."""
        await self.backend.exec_shell(["true"], timeout=1.2)
        awaited = self.sandbox.exec.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        self.assertEqual(awaited.kwargs["timeout_ms"], 1200)

    async def test_exec_timeout_error(self) -> None:
        """SDK timeouts become a ``timed out`` exec result."""
        error = Exception("command timed out")
        error.code = "TIMEOUT"  # type: ignore[attr-defined]
        self.sandbox.exec.side_effect = error
        result = await self.backend.exec_shell(["sleep", "9"], timeout=1)
        self.assertEqual(result.exit_code, -1)
        self.assertEqual(result.stderr, b"timed out")

    async def test_exec_transport_error(self) -> None:
        """Transport errors yield exit code -1 and the message."""
        self.sandbox.exec.side_effect = RuntimeError("network down")
        result = await self.backend.exec_shell(["true"])
        self.assertEqual(result.exit_code, -1)
        self.assertIn(b"network down", result.stderr)

    async def test_read_write_binary(self) -> None:
        """Binary files round-trip through fs helpers."""
        payload = b"\x00\xffhello"
        await self.backend.write_file("/home/agent/workspace/a.bin", payload)
        data = await self.backend.read_file("/home/agent/workspace/a.bin")
        self.assertEqual(data, payload)

    async def test_read_missing_file(self) -> None:
        """A 404 from download becomes ``FileNotFoundError``."""
        with self.assertRaises(FileNotFoundError):
            await self.backend.read_file("/home/agent/workspace/missing")

    async def test_prepare_for_reuse_false_raises(self) -> None:
        """A lost sandbox fails the next backend call."""

        async def _gone() -> bool:
            return False

        backend = TangleBackend(
            self.sandbox,
            SANDBOX_WORKDIR,
            prepare_for_reuse=_gone,
        )
        with self.assertRaises(SandboxLeaseLost):
            await backend.exec_shell(["true"])
