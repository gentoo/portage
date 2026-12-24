# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
from types import SimpleNamespace
from unittest import mock

from portage.emaint.modules.config import config
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground
from portage.util import ensure_dirs, grabdict, writedict


class EmaintCleanConfMemTestCase(TestCase):
    def testFixKeepsConcurrentChanges(self):
        playground = ResolverPlayground()
        self.addCleanup(playground.cleanup)

        installed = os.path.join(playground.eroot, "etc", "installed")
        missing = os.path.join(playground.eroot, "etc", "missing")
        ensure_dirs(os.path.dirname(installed))
        with open(installed, "w"):
            pass

        # Tests have no portage.settings or portage.db.
        fake_portage = SimpleNamespace(
            settings=playground.settings, db=playground.trees
        )
        with mock.patch.object(config, "portage", fake_portage):
            module = config.CleanConfig()
            ensure_dirs(os.path.dirname(module.target))
            before = {installed: ["0"], missing: ["0"]}
            writedict(before, module.target)

            def merge(maxval, curval):
                writedict({**before, "/etc/merged": ["1"]}, module.target)

            module.fix(onProgress=merge)

        self.assertEqual(
            grabdict(module.target), {installed: ["0"], "/etc/merged": ["1"]}
        )
