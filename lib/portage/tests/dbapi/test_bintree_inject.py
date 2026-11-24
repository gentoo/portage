# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import shutil
import subprocess
import sys
from unittest.mock import patch

from portage.checksum import perform_md5
from portage.exception import PermissionDenied
from portage.tests import TestCase, get_pythonpath
from portage.tests.resolver.ResolverPlayground import ResolverPlayground
from portage.util.futures import asyncio

ATOMS = ("dev-libs/A", "dev-libs/B", "dev-libs/C")


class BinarytreeInjectTestCase(TestCase):
    """
    binarytree.inject() reuses the Packages index it wrote last, unless
    the file has been rewritten since. async_inject() commits requests
    that arrive together with one rewrite of the index, and waits for
    the index lock without blocking the event loop.
    """

    def setUp(self):
        self.playground = ResolverPlayground(
            binpkgs={f"{atom}-1": {"EAPI": "8"} for atom in ATOMS}
        )
        self.bintree = self.playground.trees[self.playground.eroot]["bintree"]
        self.bintree.populate()
        self.loop = asyncio._wrap_loop()

    def tearDown(self):
        # Do not leave a commit running if a test failed.
        committer = self.bintree._inject_committer
        if committer is not None:
            committer.cancel()
            self.loop.run_until_complete(asyncio.wait([committer]))
        self.playground.cleanup()

    def _copy(self, atom, suffix):
        """Copy an existing binpkg to a temporary file, as quickpkg would."""
        (cpv,) = self.bintree.dbapi.match(atom)
        tmp = self.bintree.getname(cpv) + suffix
        shutil.copy2(self.bintree.getname(cpv), tmp)
        return cpv, tmp

    def _index_paths(self):
        return [d["PATH"] for d in self.bintree._load_pkgindex().packages]

    def test_batch(self):
        copies = [self._copy(atom, ".tmp") for atom in ATOMS]
        with patch.object(
            self.bintree, "_pkgindex_write", wraps=self.bintree._pkgindex_write
        ) as write:
            futures = [
                self.bintree.async_inject(cpv, current_pkg_path=tmp)
                for cpv, tmp in copies
            ]
            self.loop.run_until_complete(asyncio.wait(futures))
            results = [future.result() for future in futures]
            self.assertEqual(write.call_count, 1)

        for (cpv, tmp), pkg in zip(copies, results):
            self.assertEqual(pkg, cpv)
            self.assertFalse(os.path.exists(tmp))
            self.assertEqual(
                pkg._metadata["MD5"], perform_md5(self.bintree.getname(pkg))
            )
            self.assertIn(pkg, self.bintree.dbapi.match(f"={pkg}"))

        # binpkg-multi-instance is enabled, so each one is a new instance.
        paths = self._index_paths()
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len(paths), 2 * len(ATOMS))
        for pkg in results:
            self.assertIn(
                self.bintree.getname(pkg)[len(self.bintree.pkgdir) + 1 :], paths
            )

    def test_same_path_in_batch(self):
        """Two requests for one PATH in a batch leave one index entry."""
        first = self._copy("dev-libs/A", ".tmp1")
        second = self._copy("dev-libs/A", ".tmp2")
        target = os.path.join(self.bintree.pkgdir, "dev-libs/A/A-1-9.gpkg.tar")
        futures = [
            self.bintree.async_inject(
                cpv, current_pkg_path=tmp, allocated_pkg_path=target
            )
            for cpv, tmp in (first, second)
        ]
        self.loop.run_until_complete(asyncio.wait(futures))
        paths = self._index_paths()
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len(paths), len(ATOMS) + 1)
        self.assertIn("dev-libs/A/A-1-9.gpkg.tar", paths)

    def test_queue_restarts(self):
        with patch.object(
            self.bintree, "_pkgindex_write", wraps=self.bintree._pkgindex_write
        ) as write:
            for atom in ATOMS[:2]:
                cpv, tmp = self._copy(atom, ".tmp")
                pkg = self.loop.run_until_complete(
                    self.bintree.async_inject(cpv, current_pkg_path=tmp)
                )
                self.assertEqual(pkg, cpv)
            self.assertEqual(write.call_count, 2)
        self.assertIsNone(self.bintree._inject_committer)

    def test_invalid(self):
        (cpv,) = self.bintree.dbapi.match("dev-libs/A")
        missing = self.bintree.getname(cpv) + ".missing"
        with (
            patch.object(self.bintree, "_pkgindex_write") as write,
            patch.object(sys, "stderr"),
        ):
            future = self.bintree.async_inject(cpv, current_pkg_path=missing)
            self.assertTrue(future.done())
            self.assertIsNone(future.result())
            write.assert_not_called()

    def test_waits_for_lock(self):
        """While another process holds the lock, the loop keeps running."""
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from portage.locks import lockfile; "
                "lockfile(sys.argv[1], wantnewlockfile=True); "
                "print('locked', flush=True); sys.stdin.read()",
                self.bintree._pkgindex_file,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=dict(os.environ, PYTHONPATH=get_pythonpath()),
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline(), "locked\n")
            cpv, tmp = self._copy("dev-libs/A", ".tmp")
            future = self.bintree.async_inject(cpv, current_pkg_path=tmp)
            self.loop.run_until_complete(asyncio.sleep(0.3))
            self.assertFalse(future.done())
            self.assertTrue(os.path.exists(tmp))
        finally:
            holder.stdin.close()
            holder.wait()
        self.assertEqual(self.loop.run_until_complete(future), cpv)
        self.assertFalse(os.path.exists(tmp))

    def test_lock_error(self):
        """An error from taking the lock is passed to every request."""
        copies = [self._copy(atom, ".tmp") for atom in ATOMS]
        with patch("portage.locks.lockfile", side_effect=PermissionDenied("Packages")):
            futures = [
                self.bintree.async_inject(cpv, current_pkg_path=tmp)
                for cpv, tmp in copies
            ]
            self.loop.run_until_complete(asyncio.wait(futures))
        for future in futures:
            self.assertFalse(future.cancelled())
            self.assertIsInstance(future.exception(), PermissionDenied)

        # A later request is not affected.
        cpv, tmp = copies[0]
        future = self.bintree.async_inject(cpv, current_pkg_path=tmp)
        self.assertEqual(self.loop.run_until_complete(future), cpv)

    def _assert_cache_matches_file(self):
        """The index kept for the next commit is the same as parsing it."""
        key, cached = self.bintree._inject_pkgindex
        self.assertEqual(key, self.bintree._pkgindex_stat_key())
        parsed = self.bintree._new_pkgindex()
        with open(self.bintree._pkgindex_file, encoding="utf-8") as f:
            parsed.read(f)

        def header(pkgindex):
            return {k: v for k, v in pkgindex.header.items() if v}

        def packages(pkgindex):
            return sorted(pkgindex.packages, key=lambda d: d["PATH"])

        self.assertEqual(header(cached), header(parsed))
        self.assertEqual(packages(cached), packages(parsed))

    def test_reuse_index(self):
        """Commits after the first reuse the index instead of parsing it."""
        cpv, tmp = self._copy("dev-libs/A", ".tmp")
        self.bintree.inject(cpv, current_pkg_path=tmp)
        self._assert_cache_matches_file()

        with patch.object(
            self.bintree, "_load_pkgindex", wraps=self.bintree._load_pkgindex
        ) as load:
            for atom in ATOMS[1:]:
                cpv, tmp = self._copy(atom, ".tmp")
                self.bintree.inject(cpv, current_pkg_path=tmp)
                self._assert_cache_matches_file()
            load.assert_not_called()
        self.assertEqual(len(self._index_paths()), 2 * len(ATOMS))

    def test_reuse_index_rewritten(self):
        """An index rewritten by someone else is parsed again."""
        cpv, tmp = self._copy("dev-libs/A", ".tmp")
        self.bintree.inject(cpv, current_pkg_path=tmp)

        # Drop the entry for dev-libs/B, as another process might.
        other = self.bintree._load_pkgindex()
        other.packages = [d for d in other.packages if d["CPV"] != "dev-libs/B-1"]
        self.bintree._pkgindex_write(other)

        cpv, tmp = self._copy("dev-libs/C", ".tmp")
        self.bintree.inject(cpv, current_pkg_path=tmp)
        self._assert_cache_matches_file()
        cpvs = [d["CPV"] for d in self.bintree._load_pkgindex().packages]
        self.assertNotIn("dev-libs/B-1", cpvs)
        self.assertEqual(len(cpvs), len(ATOMS) + 1)

    def test_linger(self):
        """After a slow commit, the next one waits for more requests."""
        self.bintree._inject_commit_duration = 0.25
        copies = [self._copy(atom, ".tmp") for atom in ATOMS]

        async def inject_spread():
            futures = []
            for cpv, tmp in copies:
                futures.append(
                    self.bintree.async_inject(cpv, current_pkg_path=tmp, linger=True)
                )
                await asyncio.sleep(0.05)
            for future in futures:
                await future

        with patch.object(
            self.bintree, "_pkgindex_write", wraps=self.bintree._pkgindex_write
        ) as write:
            self.loop.run_until_complete(inject_spread())
            self.assertEqual(write.call_count, 1)
        self.assertEqual(len(self._index_paths()), 2 * len(ATOMS))

    def test_linger_not_allowed(self):
        """A request that does not allow lingering is committed at once."""
        self.bintree._inject_commit_duration = 10
        cpv, tmp = self._copy("dev-libs/A", ".tmp")
        future = self.bintree.async_inject(cpv, current_pkg_path=tmp)
        self.loop.run_until_complete(asyncio.wait([future], timeout=0.5))
        self.assertTrue(future.done())

    def test_linger_ended(self):
        """A request that does not allow lingering ends the wait."""
        self.bintree._inject_commit_duration = 10
        copies = [self._copy(atom, ".tmp") for atom in ATOMS[:2]]

        async def inject():
            first = self.bintree.async_inject(
                copies[0][0], current_pkg_path=copies[0][1], linger=True
            )
            await asyncio.sleep(0.1)
            self.assertFalse(first.done())
            second = self.bintree.async_inject(
                copies[1][0], current_pkg_path=copies[1][1]
            )
            await asyncio.wait([first, second], timeout=0.5)
            self.assertTrue(first.done())
            self.assertTrue(second.done())

        with patch.object(
            self.bintree, "_pkgindex_write", wraps=self.bintree._pkgindex_write
        ) as write:
            self.loop.run_until_complete(inject())
            self.assertEqual(write.call_count, 1)
