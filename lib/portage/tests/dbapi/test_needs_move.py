# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import types

from portage import config
from portage.checksum import _perform_md5_merge as perform_md5
from portage.dbapi.vartree import MoveReason, dblink
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground


class _InstalledInstance:
    """
    Provides the CONTENTS entry of the installed instance that
    dblink._needs_move() consults with FEATURES="merge-use-vdb".
    """

    def __init__(self, contents):
        self._contents = contents

    def _match_contents(self, path):
        return path if path in self._contents else False

    def getcontents(self):
        return self._contents


class NeedsMoveTestCase(TestCase):
    """
    dblink._needs_move() must not skip the merge of a regular file that is
    identical to the installed one, but has a different ownership, since
    the merge restores the ownership (bug #984068).
    """

    realdest = "/usr/bin/foo"

    def setUp(self):
        self.playground = ResolverPlayground(ebuilds={"dev-libs/foo-1": {}})
        settings = self.playground.settings
        self.settings = config(clone=settings)
        self.settings.features.discard("merge-use-vdb")
        self.settings.features.discard("xattr")
        vartree = self.playground.trees[settings["EROOT"]]["vartree"]
        self.link = dblink(
            "dev-libs",
            "foo-1",
            settings=self.settings,
            vartree=vartree,
            treetype="vartree",
        )

        tmpdir = os.path.join(self.playground.eroot, "needs_move")
        os.makedirs(tmpdir)
        self.src = os.path.join(tmpdir, "src")
        self.dest = os.path.join(tmpdir, "dest")
        for path in (self.src, self.dest):
            with open(path, "w", encoding="utf-8") as f:
                f.write("content\n")
        self.src_md5 = perform_md5(self.src)

    def tearDown(self):
        self.playground.cleanup()

    def needs_move(self, uid_offset=0, gid_offset=0):
        src_stat = os.lstat(self.src)
        mystat = types.SimpleNamespace(
            st_mode=src_stat.st_mode,
            st_uid=src_stat.st_uid + uid_offset,
            st_gid=src_stat.st_gid + gid_offset,
        )
        return self.link._needs_move(
            self.src,
            self.dest,
            mystat,
            os.lstat(self.dest).st_mode,
            self.src_md5,
            self.realdest,
        )

    def use_vdb(self):
        self.settings.features.add("merge-use-vdb")
        mtime = str(os.lstat(self.dest).st_mtime_ns // 1000000000)
        self.link._installed_instance = _InstalledInstance(
            {self.realdest: ("obj", mtime, self.src_md5)}
        )

    def testContentMatches(self):
        self.assertEqual(self.needs_move(), MoveReason.CONTENT_MATCHES)

    def testOwnerDiffers(self):
        self.assertEqual(self.needs_move(uid_offset=1), MoveReason.OWNER_DIFFERS)
        self.assertEqual(self.needs_move(gid_offset=1), MoveReason.OWNER_DIFFERS)
        self.assertTrue(self.needs_move(uid_offset=1))

    def testVdbHashMatches(self):
        self.use_vdb()
        self.assertEqual(self.needs_move(), MoveReason.VDB_HASH_MATCHES)

    def testVdbHashMatchesOwnerDiffers(self):
        self.use_vdb()
        self.assertEqual(self.needs_move(uid_offset=1), MoveReason.OWNER_DIFFERS)
        self.assertEqual(self.needs_move(gid_offset=1), MoveReason.OWNER_DIFFERS)
