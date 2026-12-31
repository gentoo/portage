# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os.path

import portage.dep
import portage.util.cpuinfo
from portage.proxy.lazyimport import lazyimport
from portage.tests import TestCase


class LazyImportShimTestCase(TestCase):
    def testLazyImportShim(self):
        """
        lazyimport() should still handle every form of its syntax, and warn.
        """
        scope = {}
        with self.assertWarns(DeprecationWarning):
            lazyimport(
                scope,
                "os.path",
                "portage.dep:Atom,use_reduce@ur",
                "portage.util:cpuinfo",
            )

        self.assertIs(scope["os"].path, os.path)
        self.assertIs(scope["Atom"], portage.dep.Atom)
        self.assertIs(scope["ur"], portage.dep.use_reduce)
        self.assertIs(scope["cpuinfo"], portage.util.cpuinfo)

        with self.assertWarns(DeprecationWarning):
            self.assertRaises(AttributeError, lazyimport, {}, "portage.dep:no_such")
