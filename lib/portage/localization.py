# localization.py -- Code to manage/help portage localization.
# Copyright 2004-2020 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import locale
import math


# Deprecated: a gettext-style stub that returns its argument unchanged,
# kept for third-party callers. Portage has no message catalogs.
def _(mystr):
    import warnings

    warnings.warn(
        "portage.localization._ is deprecated",
        DeprecationWarning,
        stacklevel=2,
    )
    return mystr


def localized_size(num_bytes):
    """
    Return pretty localized size string for num_bytes size
    (given in bytes). The output will be in kibibytes.
    """

    # always round up, so that small files don't end up as '0 KiB'
    num_kib = math.ceil(num_bytes / 1024)
    try:
        formatted_num = locale.format_string("%d", num_kib, grouping=True)
    except UnicodeDecodeError:
        # failure to decode locale data
        formatted_num = str(num_kib)
    return f"{formatted_num} KiB"
