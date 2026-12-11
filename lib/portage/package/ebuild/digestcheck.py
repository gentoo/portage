# Copyright 2010-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

__all__ = ["digestcheck"]

import os

from portage.checksum import _hash_filter
from portage.exception import DigestException, FileNotFound
from portage.output import EOutput
from portage.util import writemsg


def digestcheck(myfiles, mysettings, strict=False, mf=None):
    """
    Verifies checksums. Assumes all files have been downloaded.
    @rtype: int
    @return: 1 on success and 0 on failure
    """

    if mysettings.get("EBUILD_SKIP_MANIFEST") == "1":
        return 1
    pkgdir = mysettings["O"]
    hash_filter = _hash_filter(mysettings.get("PORTAGE_CHECKSUM_FILTER", ""))
    if hash_filter.transparent:
        hash_filter = None
    if mf is None:
        mf = mysettings.repositories.get_repo_for_location(
            os.path.dirname(os.path.dirname(pkgdir))
        )
        mf = mf.load_manifest(pkgdir, mysettings["DISTDIR"])
    eout = EOutput()
    eout.quiet = mysettings.get("PORTAGE_QUIET", None) == "1"
    try:
        if not mf.thin and strict and "PORTAGE_PARALLEL_FETCHONLY" not in mysettings:
            if mf.fhashdict.get("EBUILD"):
                eout.ebegin("checking ebuild checksums ;-)")
                mf.checkTypeHashes("EBUILD", hash_filter=hash_filter)
                eout.eend(0)
            if mf.fhashdict.get("AUX"):
                eout.ebegin("checking auxfile checksums ;-)")
                mf.checkTypeHashes("AUX", hash_filter=hash_filter)
                eout.eend(0)
            if mf.strict_misc_digests and mf.fhashdict.get("MISC"):
                eout.ebegin("checking miscfile checksums ;-)")
                mf.checkTypeHashes(
                    "MISC", ignoreMissingFiles=True, hash_filter=hash_filter
                )
                eout.eend(0)
        for f in myfiles:
            eout.ebegin(f"checking {f} ;-)")
            ftype = mf.findFile(f)
            if ftype is None:
                if mf.allow_missing:
                    continue
                eout.eend(1)
                writemsg(f"\n!!! Missing digest for '{f}'\n", noiselevel=-1)
                return 0
            mf.checkFileHashes(ftype, f, hash_filter=hash_filter)
            eout.eend(0)
    except FileNotFound as e:
        eout.eend(1)
        writemsg(
            f"\n!!! A file listed in the Manifest could not be found: {e!s}\n",
            noiselevel=-1,
        )
        return 0
    except DigestException as e:
        eout.eend(1)
        writemsg("\n!!! Digest verification failed:\n", noiselevel=-1)
        writemsg(f"!!! {e.value[0]}\n", noiselevel=-1)
        writemsg(f"!!! Reason: {e.value[1]}\n", noiselevel=-1)
        writemsg(f"!!! Got: {e.value[2]}\n", noiselevel=-1)
        writemsg(f"!!! Expected: {e.value[3]}\n", noiselevel=-1)
        return 0
    if mf.thin or mf.allow_missing:
        # In this case we ignore any missing digests that
        # would otherwise be detected below.
        return 1
    # Make sure that all of the ebuilds are actually listed in the Manifest.
    for f in os.listdir(pkgdir):
        pf = None
        if f[-7:] == ".ebuild":
            pf = f[:-7]
        if pf is not None and not mf.hasFile("EBUILD", f):
            writemsg(
                "!!! A file is not listed in the Manifest: '%s'\n"
                % os.path.join(pkgdir, f),
                noiselevel=-1,
            )
            if strict:
                return 0
    # epatch will just grab all the patches out of a directory, so we have to
    # make sure there aren't any foreign files that it might grab.
    filesdir = os.path.join(pkgdir, "files")

    for parent, dirs, files in os.walk(filesdir):
        try:
            if isinstance(parent, bytes):
                parent = parent.decode("utf-8", "strict")
        except UnicodeDecodeError:
            if isinstance(parent, bytes):
                parent = parent.decode("utf-8", "replace")
            writemsg(
                "!!! Path contains invalid "
                "character(s) for encoding '%s': '%s'" % ("utf-8", parent),
                noiselevel=-1,
            )
            if strict:
                return 0
            continue
        for d in dirs:
            d_bytes = d
            try:
                if isinstance(d, bytes):
                    d = d.decode("utf-8", "strict")
            except UnicodeDecodeError:
                if isinstance(d, bytes):
                    d = d.decode("utf-8", "replace")
                writemsg(
                    (
                        "!!! Path contains invalid "
                        "character(s) for encoding '%s': '%s'"
                    )
                    % ("utf-8", os.path.join(parent, d)),
                    noiselevel=-1,
                )
                if strict:
                    return 0
                dirs.remove(d_bytes)
                continue
            if d.startswith(".") or d == "CVS":
                dirs.remove(d_bytes)
        for f in files:
            try:
                if isinstance(f, bytes):
                    f = f.decode("utf-8", "strict")
            except UnicodeDecodeError:
                if isinstance(f, bytes):
                    f = f.decode("utf-8", "replace")
                if f.startswith("."):
                    continue
                f = os.path.join(parent, f)[len(filesdir) + 1 :]
                writemsg(
                    (
                        "!!! File name contains invalid "
                        "character(s) for encoding '%s': '%s'"
                    )
                    % ("utf-8", f),
                    noiselevel=-1,
                )
                if strict:
                    return 0
                continue
            if f.startswith("."):
                continue
            f = os.path.join(parent, f)[len(filesdir) + 1 :]
            file_type = mf.findFile(f)
            if file_type != "AUX" and not f.startswith("digest-"):
                writemsg(
                    "!!! A file is not listed in the Manifest: '%s'\n"
                    % os.path.join(filesdir, f),
                    noiselevel=-1,
                )
                if strict:
                    return 0
    return 1
