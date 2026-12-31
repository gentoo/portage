# Copyright 2009-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

__all__ = ["lazyimport"]

import warnings


def lazyimport(scope, *args):
    """
    Deprecated. Despite the name, this imports everything right away. It's
    only here for reverse dependencies that still call it.

    Syntax         Result
    foo            import foo
    foo:bar,baz    from foo import bar, baz
    foo:bar@baz    from foo import bar as baz

    @param scope: the scope in which to place the import, typically globals()
    @type scope: dict
    @param args: module names to import
    @type args: strings
    """
    warnings.warn(
        "portage.proxy.lazyimport is deprecated; use import statements",
        DeprecationWarning,
        stacklevel=2,
    )

    for s in args:
        name, sep, fromlist = s.partition(":")
        if not sep:
            scope[name.partition(".")[0]] = __import__(name)
            continue

        attrs = [item.partition("@") for item in fromlist.split(",")]
        module = __import__(name, fromlist=[attr for attr, _, _ in attrs])
        for attr, _, alias in attrs:
            scope[alias or attr] = getattr(module, attr)
