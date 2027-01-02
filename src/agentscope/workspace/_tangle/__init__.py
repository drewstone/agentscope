# -*- coding: utf-8 -*-
"""Tangle-backed workspace package.

Re-exports :class:`TangleWorkspace` so callers can write
``from agentscope.workspace._tangle import TangleWorkspace`` without
having to poke at the underlying module layout.
"""

from ._tangle_backend import TangleBackend
from ._tangle_workspace import TangleWorkspace

__all__ = [
    "TangleBackend",
    "TangleWorkspace",
]
