# -*- coding: utf-8 -*-
"""Tangle sandbox :class:`BackendBase` implementation.

Wraps the Tangle Python SDK 0.2.1 ``exec``, ``process.spawn_exact``,
``fs.download``, and ``fs.upload_data`` APIs into the three backend
primitives so builtin tools can operate inside a Tangle sandbox.
Derived filesystem helpers are inherited from :class:`BackendBase`.

``box.exec`` waits at most 600 seconds. Untimed commands, and commands
whose timeout is longer than that, go through ``process.spawn_exact``.
Filesystem helpers only call ``fs`` for paths under ``/home/agent``.
Other paths, including the gateway tempfile directory ``/tmp``, use
shell commands.
"""

from __future__ import annotations

import asyncio
import base64
import math
import posixpath
import shlex
from collections.abc import Awaitable, Callable
from typing import Any

from ...tool import BackendBase, ExecResult
from .._lease import SandboxLeaseLost
from ._constants import EXEC_MAX_TIMEOUT_SECONDS, SANDBOX_USER_HOME


def _status_code(error: BaseException) -> int | None:
    """Read an HTTP status from a Tangle SDK error, if present."""
    status = getattr(error, "status", None)
    if status is None:
        return None
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def _is_not_found(error: BaseException) -> bool:
    """Return whether an SDK error means the path or sandbox is gone."""
    if _status_code(error) == 404:
        return True
    code = str(getattr(error, "code", "") or "")
    if code == "NOT_FOUND":
        return True
    return "not found" in str(error).lower()


def _is_timeout(error: BaseException) -> bool:
    """Return whether an SDK error is a documented command timeout."""
    code = str(getattr(error, "code", "") or "")
    if code in {"TIMEOUT", "PROCESS_TIMEOUT"}:
        return True
    if _status_code(error) == 408:
        return True
    message = str(error).lower()
    return "timed out" in message or "timeout" in message


def _fs_allowed(path: str) -> bool:
    """Return whether Tangle ``fs`` may touch *path*.

    Relative paths resolve under the sandbox workspace, which lives
    under ``/home/agent``. Absolute paths must stay inside that home.
    """
    if not path.startswith("/"):
        return True
    normalized = posixpath.normpath(path)
    return normalized == SANDBOX_USER_HOME or normalized.startswith(
        SANDBOX_USER_HOME + "/",
    )


class TangleBackend(BackendBase):
    """Backend that delegates to a running Tangle sandbox.

    Only the three abstract primitives are implemented here. The
    derived filesystem helpers come from :class:`BackendBase`.

    Args:
        sandbox (`Any`):
            A running ``tangle_sandbox.AsyncSandboxInstance``.
        workdir (`str`):
            Default working directory for ``exec_shell`` calls.
        prepare_for_reuse (`Callable | None`, optional):
            Workspace hook invoked before each sandbox round-trip.
            Returning ``False`` fails the call with
            :class:`SandboxLeaseLost`.
    """

    def __init__(
        self,
        sandbox: Any,
        workdir: str,
        *,
        prepare_for_reuse: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        """Initialize the Tangle backend.

        Args:
            sandbox (`Any`):
                A running async Tangle sandbox instance.
            workdir (`str`):
                Default working directory inside the sandbox.
            prepare_for_reuse (`Callable | None`, optional):
                Optional readiness hook. ``None`` disables it.
        """
        self._sandbox = sandbox
        self._workdir = workdir
        self._prepare_for_reuse = prepare_for_reuse

    async def _ensure_ready(self) -> None:
        """Run the workspace readiness hook, if one is bound.

        Raises:
            `SandboxLeaseLost`:
                If the hook reports that the sandbox is gone.
        """
        if self._prepare_for_reuse is None:
            return
        if not await self._prepare_for_reuse():
            raise SandboxLeaseLost(
                "Tangle sandbox is unavailable; get the workspace "
                "again from the manager, or close and initialize it "
                "before direct reuse",
            )

    async def getcwd(self) -> str:
        """Return the sandbox default working directory.

        Returns:
            `str`:
                The cached ``workdir`` supplied at construction.
        """
        return self._workdir

    def _use_spawn(self, timeout: float | None) -> bool:
        """Return whether this command must use ``process.spawn_exact``."""
        return timeout is None or timeout > EXEC_MAX_TIMEOUT_SECONDS

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        """Run a program inside the sandbox.

        Short timed commands use ``exec``. Untimed commands, and
        commands whose timeout exceeds the 600 second ``exec`` limit,
        use ``process.spawn_exact``.

        *command* is an argv list. Tangle ``exec`` takes one bash
        command line, so argv is POSIX-quoted before dispatch. The SDK
        merges stderr into stdout, so ``stderr`` stays empty on a
        normal ``exec`` result, matching :class:`DaytonaBackend`.
        ``spawn_exact`` keeps stdout and stderr separate.

        Args:
            command (`list[str]`):
                Executable path or name followed by its arguments.
            cwd (`str | None`, optional):
                Working directory inside the sandbox. When ``None``
                the backend ``workdir`` is used. Tangle ignores a
                missing directory and falls back to ``/home/agent``.
            timeout (`float | None`, optional):
                Maximum seconds to wait. ``None`` means no limit and
                uses ``process.spawn_exact``.

        Returns:
            `ExecResult`:
                Exit code and captured output. Transport errors yield
                ``exit_code`` ``-1``.

        Raises:
            `SandboxLeaseLost`:
                If the readiness hook reports the sandbox is gone.
        """
        await self._ensure_ready()
        workdir = cwd or self._workdir
        if self._use_spawn(timeout):
            return await self._exec_spawn(command, workdir, timeout)
        return await self._exec_blocking(command, workdir, timeout)

    async def _exec_blocking(
        self,
        command: list[str],
        cwd: str,
        timeout: float | None,
    ) -> ExecResult:
        """Run a short timed command through ``box.exec``."""
        command_line = " ".join(shlex.quote(arg) for arg in command)
        kwargs: dict[str, Any] = {"cwd": cwd}
        if timeout is not None:
            kwargs["timeout_ms"] = max(1, math.ceil(timeout * 1000))
        try:
            result = await self._sandbox.exec(command_line, **kwargs)
            stdout = result.stdout or ""
            if isinstance(stdout, bytes):
                stdout_bytes = stdout
            else:
                stdout_bytes = str(stdout).encode("utf-8")
            return ExecResult(
                exit_code=int(result.exit_code or 0),
                stdout=stdout_bytes,
                stderr=b"",
            )
        except SandboxLeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001
            if _is_timeout(exc):
                return ExecResult(-1, b"", b"timed out")
            return ExecResult(
                exit_code=-1,
                stdout=b"",
                stderr=str(exc).encode("utf-8"),
            )

    async def _exec_spawn(
        self,
        command: list[str],
        cwd: str,
        timeout: float | None,
    ) -> ExecResult:
        """Run a long or untimed command through ``process.spawn_exact``."""
        if not command:
            return ExecResult(-1, b"", b"empty command")
        kwargs: dict[str, Any] = {"cwd": cwd}
        if timeout is not None:
            kwargs["timeout_ms"] = max(1, math.ceil(timeout * 1000))
        try:
            proc = await self._sandbox.process.spawn_exact(
                command[0],
                command[1:],
                **kwargs,
            )
            collector = self._collect_process(proc)
            if timeout is None:
                return await collector
            try:
                return await asyncio.wait_for(collector, timeout=timeout)
            except asyncio.TimeoutError:
                try:
                    await proc.kill(tree=True)
                except Exception:  # noqa: BLE001
                    pass
                return ExecResult(-1, b"", b"timed out")
        except SandboxLeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001
            if _is_timeout(exc):
                return ExecResult(-1, b"", b"timed out")
            return ExecResult(
                exit_code=-1,
                stdout=b"",
                stderr=str(exc).encode("utf-8"),
            )

    async def _collect_process(self, proc: Any) -> ExecResult:
        """Read process logs until exit and return the captured streams."""
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        async for entry in proc.logs():
            if entry.type == "stdout":
                stdout_parts.append(entry.data)
            elif entry.type == "stderr":
                stderr_parts.append(entry.data)
        exit_code = await proc.wait()
        return ExecResult(
            exit_code=int(exit_code),
            stdout="".join(stdout_parts).encode("utf-8"),
            stderr="".join(stderr_parts).encode("utf-8"),
        )

    async def read_file(self, path: str) -> bytes:
        """Read a file from the sandbox.

        Paths under ``/home/agent`` use ``fs.download``. Other paths
        use a shell command because Tangle ``fs`` is limited to that
        home directory.

        Args:
            path (`str`):
                Path to the file inside the sandbox.

        Returns:
            `bytes`:
                The raw file contents.

        Raises:
            `FileNotFoundError`:
                If the path does not exist inside the sandbox.
            `SandboxLeaseLost`:
                If the readiness hook reports the sandbox is gone.
        """
        await self._ensure_ready()
        if not _fs_allowed(path):
            return await self._read_file_via_shell(path)
        try:
            data = await self._sandbox.fs.download(path)
        except FileNotFoundError:
            raise
        except Exception as exc:
            if _is_not_found(exc):
                raise FileNotFoundError(
                    f"not found in sandbox: {path}",
                ) from exc
            raise
        if isinstance(data, bytes):
            return data
        return bytes(data)

    async def _read_file_via_shell(self, path: str) -> bytes:
        """Read a file outside ``/home/agent`` through the shell."""
        result = await self.exec_shell(
            ["base64", "-w", "0", path],
            cwd="/",
        )
        if result.exit_code != 0:
            raise FileNotFoundError(f"not found in sandbox: {path}")
        return base64.b64decode(result.stdout.strip() or b"")

    async def write_file(self, path: str, data: bytes) -> None:
        """Write raw bytes to a file inside the sandbox.

        Creates parent directories first. Paths under ``/home/agent``
        use ``fs.upload_data``. Other paths use a shell command.

        Args:
            path (`str`):
                Destination path inside the sandbox.
            data (`bytes`):
                The raw bytes to write.

        Raises:
            `SandboxLeaseLost`:
                If the readiness hook reports the sandbox is gone.
        """
        await self._ensure_ready()
        parent = posixpath.dirname(path)
        if parent:
            await self.exec_shell(["mkdir", "-p", parent], cwd="/")
        if not _fs_allowed(path):
            await self._write_file_via_shell(path, data)
            return
        await self._sandbox.fs.upload_data(path, data)

    async def _write_file_via_shell(self, path: str, data: bytes) -> None:
        """Write a file outside ``/home/agent`` through the shell."""
        encoded = base64.b64encode(data).decode("ascii")
        script = (
            "import base64, pathlib, sys; "
            "pathlib.Path(sys.argv[1]).write_bytes("
            "base64.b64decode(sys.argv[2]))"
        )
        result = await self.exec_shell(
            ["python3", "-c", script, path, encoded],
            cwd="/",
        )
        if result.exit_code != 0:
            raise OSError(
                f"failed to write {path}: "
                f"{result.stderr.decode(errors='replace')}",
            )
