# -*- coding: utf-8 -*-
"""Tangle sandbox :class:`BackendBase` implementation.

Wraps the Tangle Python SDK (``tangle-sandbox``) ``exec`` and
``fs.download`` / ``fs.upload_data`` APIs into the three backend
primitives so builtin tools can operate inside a Tangle sandbox.
Derived filesystem helpers are inherited from :class:`BackendBase`.
"""

from __future__ import annotations

import math
import posixpath
import shlex
from collections.abc import Awaitable, Callable
from typing import Any

from ...tool import BackendBase, ExecResult
from .._lease import SandboxLeaseLost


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
    if code == "TIMEOUT":
        return True
    if _status_code(error) == 408:
        return True
    message = str(error).lower()
    return "timed out" in message or "timeout" in message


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

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        """Run a program inside the sandbox via ``exec``.

        *command* is an argv list. Tangle ``exec`` takes one bash
        command line, so argv is POSIX-quoted before dispatch. The SDK
        merges stderr into stdout, so ``stderr`` stays empty on a
        normal result, matching :class:`DaytonaBackend`.

        Args:
            command (`list[str]`):
                Executable path or name followed by its arguments.
            cwd (`str | None`, optional):
                Working directory inside the sandbox. When ``None``
                the backend ``workdir`` is used. Tangle ignores a
                missing directory and falls back to ``/home/agent``.
            timeout (`float | None`, optional):
                Maximum seconds to wait. Converted to ``timeout_ms``.

        Returns:
            `ExecResult`:
                Exit code and captured output. Transport errors yield
                ``exit_code`` ``-1``.

        Raises:
            `SandboxLeaseLost`:
                If the readiness hook reports the sandbox is gone.
        """
        await self._ensure_ready()
        command_line = " ".join(shlex.quote(arg) for arg in command)
        kwargs: dict[str, Any] = {"cwd": cwd or self._workdir}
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

    async def read_file(self, path: str) -> bytes:
        """Read a file from the sandbox via ``fs.download``.

        ``box.read`` is UTF-8 text only. Binary reads use the
        documented ``fs.download`` method, which returns bytes when no
        local path is given.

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

    async def write_file(self, path: str, data: bytes) -> None:
        """Write raw bytes to a file inside the sandbox.

        Creates parent directories first. ``box.write`` is UTF-8 text
        only, so binary writes use ``fs.upload_data``.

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
            await self.exec_shell(["mkdir", "-p", parent])
        await self._sandbox.fs.upload_data(path, data)
