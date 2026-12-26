# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import importlib

import portage
from portage.tests import TestCase


class LazyAttributesTestCase(TestCase):
    def testLazyAttributesResolve(self):
        """
        Every lazy attribute of portage should give us the thing it names.
        """
        for name in portage._lazy_modules:
            self.assertIs(
                getattr(portage, name), importlib.import_module(f"portage.{name}")
            )

        for name, (module, attr) in portage._lazy_attrs.items():
            self.assertEqual(
                getattr(portage, name),
                getattr(importlib.import_module(module), attr),
            )

        self.assertFalse(hasattr(portage, "no_such_attribute"))
