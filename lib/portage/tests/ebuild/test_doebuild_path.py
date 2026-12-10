# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import contextlib
import io
import os

from portage.package.ebuild.config import config
from portage.package.ebuild.doebuild import _doebuild_path
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground


class DoebuildPathTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.playground = ResolverPlayground()

    def tearDown(self):
        self.playground.cleanup()
        super().tearDown()

    def _settings(self, env_d_path=None, env_path=None):
        settings = config(clone=self.playground.settings)
        # The playground sets PATH in make.conf.
        settings.configdict["conf"].pop("PATH", None)
        for name, value in (("env.d", env_d_path), ("env", env_path)):
            settings.configdict[name].pop("PATH", None)
            if value is not None:
                settings.configdict[name]["PATH"] = value
        return settings

    def _path(self, settings):
        paths = []
        # doebuild_environment() calls this once per phase.
        for _ in range(2):
            _doebuild_path(settings)
            paths.append(settings["PATH"].split(":"))
        self.assertEqual(paths[0], paths[1])
        return paths[0]

    def _validate_output(self, settings):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            settings.validate()
        return stderr.getvalue()

    def testEnvD(self):
        settings = self._settings(env_d_path="/usr/bin", env_path="/from/caller")
        path = self._path(settings)
        self.assertIn("/usr/bin", path)
        self.assertNotIn("/from/caller", path)
        self.assertNotIn("PATH is not set", self._validate_output(settings))

    def testNoEnvD(self):
        settings = self._settings(env_path="/from/caller:/usr/bin")
        path = self._path(settings)
        self.assertNotIn("/from/caller", path)
        self.assertNotIn("/usr/bin", path)
        self.assertIn(
            os.path.join(settings["PORTAGE_BIN_PATH"], "ebuild-helpers"),
            path,
        )
        self.assertIn("PATH is not set", self._validate_output(settings))
