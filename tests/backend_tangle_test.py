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


class _FakeProcess:
    """Minimal spawned process double."""

    def __init__(self, stdout: str = "ok\n", exit_code: int = 0) -> None:
        self._stdout = stdout
        self._exit_code = exit_code
        self.killed = False

    async def logs(self) -> object:
        """Yield one stdout chunk."""
        yield SimpleNamespace(type="stdout", data=self._stdout)

    async def wait(self) -> int:
        """Return the configured exit code."""
        return self._exit_code

    async def kill(self, *_args: object, **_kwargs: object) -> None:
        """Record a kill request."""
        self.killed = True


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
        self.process = SimpleNamespace(
            spawn_exact=AsyncMock(return_value=_FakeProcess()),
        )


class TestTangleBackend(unittest.IsolatedAsyncioTestCase):
    """Backend primitives against a mocked sandbox."""

    def setUp(self) -> None:
        self.sandbox = _FakeSandbox()
        self.backend = TangleBackend(self.sandbox, SANDBOX_WORKDIR)

    async def test_untimed_exec_uses_spawn(self) -> None:
        """Untimed commands go through ``process.spawn_exact``."""
        result = await self.backend.exec_shell(["echo", "a b"])
        self.assertEqual(result, ExecResult(0, b"ok\n", b""))
        self.sandbox.exec.assert_not_awaited()
        self.sandbox.process.spawn_exact.assert_awaited_once()
        awaited = self.sandbox.process.spawn_exact.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        args, kwargs = awaited
        self.assertEqual(args[0], "echo")
        self.assertEqual(args[1], ["a b"])
        self.assertEqual(kwargs["cwd"], SANDBOX_WORKDIR)

    async def test_short_timeout_uses_exec(self) -> None:
        """A timeout within 600 seconds stays on ``exec``."""
        await self.backend.exec_shell(["true"], timeout=1.2)
        self.sandbox.exec.assert_awaited_once()
        self.sandbox.process.spawn_exact.assert_not_awaited()
        awaited = self.sandbox.exec.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        self.assertEqual(awaited.kwargs["timeout_ms"], 1200)
        self.assertEqual(awaited.args[0], "true")

    async def test_long_timeout_uses_spawn(self) -> None:
        """A timeout above 600 seconds uses ``process.spawn_exact``."""
        await self.backend.exec_shell(["sleep", "1"], timeout=601)
        self.sandbox.exec.assert_not_awaited()
        awaited = self.sandbox.process.spawn_exact.await_args
        self.assertIsNotNone(awaited)
        assert awaited is not None
        self.assertEqual(awaited.kwargs["timeout_ms"], 601000)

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
        result = await self.backend.exec_shell(["true"], timeout=5)
        self.assertEqual(result.exit_code, -1)
        self.assertIn(b"network down", result.stderr)

    async def test_read_write_binary(self) -> None:
        """Binary files under ``/home/agent`` round-trip through fs."""
        payload = b"\x00\xffhello"
        await self.backend.write_file("/home/agent/workspace/a.bin", payload)
        data = await self.backend.read_file("/home/agent/workspace/a.bin")
        self.assertEqual(data, payload)
        self.sandbox.fs.upload_data.assert_awaited()
        self.sandbox.fs.download.assert_awaited()

    async def test_tmp_paths_skip_fs(self) -> None:
        """Paths outside ``/home/agent`` do not call Tangle ``fs``."""
        self.sandbox.process.spawn_exact = AsyncMock(
            side_effect=[
                _FakeProcess(stdout=""),
                _FakeProcess(stdout=""),
                _FakeProcess(stdout="aGVsbG8="),
            ],
        )
        await self.backend.write_file("/tmp/body.json", b"hello")
        data = await self.backend.read_file("/tmp/body.json")
        self.assertEqual(data, b"hello")
        self.sandbox.fs.upload_data.assert_not_awaited()
        self.sandbox.fs.download.assert_not_awaited()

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
            await backend.exec_shell(["true"], timeout=5)
