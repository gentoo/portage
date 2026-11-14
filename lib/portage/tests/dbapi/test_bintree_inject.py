# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import shutil
from unittest.mock import patch

from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground

ATOMS = ("dev-libs/A", "dev-libs/B", "dev-libs/C")


class BinarytreeInjectTestCase(TestCase):
    """
    binarytree.inject() reuses the Packages index it wrote last, unless
    the file has been rewritten since.
    """

    def setUp(self):
        self.playground = ResolverPlayground(
            binpkgs={f"{atom}-1": {"EAPI": "8"} for atom in ATOMS}
        )
        self.bintree = self.playground.trees[self.playground.eroot]["bintree"]
        self.bintree.populate()

    def tearDown(self):
        self.playground.cleanup()

    def _copy(self, atom, suffix):
        """Copy an existing binpkg to a temporary file, as quickpkg would."""
        (cpv,) = self.bintree.dbapi.match(atom)
        tmp = self.bintree.getname(cpv) + suffix
        shutil.copy2(self.bintree.getname(cpv), tmp)
        return cpv, tmp

    def _index_paths(self):
        return [d["PATH"] for d in self.bintree._load_pkgindex().packages]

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
