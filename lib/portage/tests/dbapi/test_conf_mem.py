# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
from unittest import mock

from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground
from portage.util import ensure_dirs, grabdict, writedict


class ConfMemTestCase(TestCase):
    """
    A merge reads the config memory file before it merges anything, and
    writes it afterward.
    """

    def setUp(self):
        self.playground = ResolverPlayground(
            installed={"dev-libs/A-1": {"EAPI": "8", "SLOT": "0"}}
        )
        self.vardb = self.playground.trees[self.playground.eroot]["vartree"].dbapi
        self.conf_mem_file = self.vardb._conf_mem_file
        ensure_dirs(os.path.dirname(self.conf_mem_file))

    def tearDown(self):
        self.playground.cleanup()

    def testMergeKeepsConcurrentChanges(self):
        before = {
            "/etc/accepted": ["old"],
            "/etc/changed": ["old"],
            "/etc/kept": ["old"],
            "/etc/unmerged": ["old"],
        }
        writedict(before, self.conf_mem_file)
        cfgfiledict = grabdict(self.conf_mem_file)
        cfgfiledict["IGNORE"] = 0

        dblnk = self.vardb._dblink("dev-libs/A-1")
        dblnk.dbtmpdir = os.path.join(self.playground.eroot, "dbtmpdir")
        ensure_dirs(dblnk.dbtmpdir)

        def mergeme(*args):
            cfgfiledict["/etc/added"] = ["new"]
            cfgfiledict["/etc/changed"] = ["new"]
            del cfgfiledict["/etc/accepted"]

            # Meanwhile, another process writes the file.
            other = before.copy()
            other["/etc/other"] = ["other"]
            del other["/etc/unmerged"]
            writedict(other, self.conf_mem_file)
            return 0

        with mock.patch.object(dblnk, "mergeme", mergeme):
            self.assertEqual(
                dblnk._merge_contents("/src", "/dest", cfgfiledict), os.EX_OK
            )

        self.assertEqual(
            grabdict(self.conf_mem_file),
            {
                "/etc/added": ["new"],
                "/etc/changed": ["new"],
                "/etc/kept": ["old"],
                "/etc/other": ["other"],
            },
        )
