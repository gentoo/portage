# Copyright 2018-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2


def __getattr__(name):
    # Deprecated alias for third-party code that still imports this name.
    if name == "asyncio":
        import asyncio
        import warnings

        warnings.warn(
            "portage.util.futures.asyncio is deprecated, use asyncio and "
            "portage.util._eventloop.global_event_loop instead",
            DeprecationWarning,
            stacklevel=2,
        )
        return asyncio
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
