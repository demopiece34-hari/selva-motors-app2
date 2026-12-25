"""Compatibility dispatch for Job Card renderers across partial deployments."""
from __future__ import annotations

import inspect
from typing import Callable, Any


def invoke_jobcard_renderer(
    renderer: Callable[..., Any],
    read_source: Callable[..., Any],
    fallback_renderer: Callable[[Callable[..., Any]], Any],
) -> str:
    """Call a source-aware renderer or a legacy zero-argument renderer safely.

    Returns ``integrated`` when the renderer accepts the source keyword, or
    ``compatibility`` after calling the older renderer and mounting the finder
    through the supplied fallback callback.
    """
    try:
        parameters = inspect.signature(renderer).parameters
        supports_source = (
            "read_jobcard_duplicate_source" in parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        )
    except (TypeError, ValueError):
        supports_source = False

    if supports_source:
        renderer(read_jobcard_duplicate_source=read_source)
        return "integrated"

    renderer()
    fallback_renderer(read_source)
    return "compatibility"
