# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

from _emerge.Package import Package
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import (
    ResolverPlayground,
    ResolverPlaygroundTestCase,
)


class IuseRuntimeTestCase(TestCase):
    """
    Runtime-switchable USE flags (IUSE_RUNTIME, GLEP 62).
    """

    foo = {
        "EAPI": "10-pre",
        "IUSE": "bar baz regular",
        "IUSE_RUNTIME": "bar baz",
        "RDEPEND": "bar? ( dev-libs/bar ) baz? ( dev-libs/baz )",
    }

    def testBinpkg(self):
        """
        Binary packages are used regardless of the values that their
        runtime-switchable flags were built with, and their dependencies
        follow the current configuration.
        """
        ebuilds = {
            "app-misc/foo-1": self.foo,
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }
        binpkgs = {
            "app-misc/foo-1": dict(self.foo, USE="baz"),
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "[binary]app-misc/foo-1"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True, "--newuse": True},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "[binary]app-misc/foo-1"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True, "--reinstall": "changed-use"},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "[binary]app-misc/foo-1"],
            ),
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds,
            binpkgs=binpkgs,
            user_config={"package.use": ("app-misc/foo bar",)},
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

        # A difference in a regular flag still rejects the binary package.
        test_cases = (
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "app-misc/foo-1"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True, "--newuse": True},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "app-misc/foo-1"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkg": True, "--reinstall": "changed-use"},
                success=True,
                mergelist=["[binary]dev-libs/bar-1", "app-misc/foo-1"],
            ),
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds,
            binpkgs=binpkgs,
            user_config={"package.use": ("app-misc/foo bar regular",)},
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

    def testUnsupportedEapi(self):
        """
        Without FEATURES=iuse-runtime, the IUSE_RUNTIME flags of packages in
        other EAPIs are regular flags.
        """
        rebuild = ["[binary]dev-libs/bar-1", "app-misc/foo-1"]
        binary = ["[binary]dev-libs/bar-1", "[binary]app-misc/foo-1"]
        for eapi, features, mergelist in (
            ("7", "", rebuild),
            ("7", "iuse-runtime", binary),
            ("9", "", rebuild),
            ("9", "iuse-runtime", binary),
            ("10-pre", "", binary),
        ):
            with self.subTest(eapi=eapi, features=features):
                self._testUnsupportedEapi(eapi, features, mergelist)

    def _testUnsupportedEapi(self, eapi, features, mergelist):
        foo = dict(self.foo, EAPI=eapi)
        ebuilds = {
            "app-misc/foo-1": foo,
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }
        binpkgs = {
            "app-misc/foo-1": dict(foo, USE="baz"),
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }

        test_case = ResolverPlaygroundTestCase(
            ["app-misc/foo"],
            options={"--usepkg": True},
            success=True,
            mergelist=mergelist,
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds,
            binpkgs=binpkgs,
            user_config={
                "make.conf": (f'FEATURES="{features}"',),
                "package.use": ("app-misc/foo bar",),
            },
        )
        try:
            playground.run_TestCase(test_case)
            self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

    def testRequiredUse(self):
        """
        Configured values of runtime-switchable flags that violate
        REQUIRED_USE are reported like those of an ebuild.
        """
        foo = dict(self.foo, REQUIRED_USE="?? ( bar baz )")
        ebuilds = {
            "app-misc/foo-1": foo,
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }
        binpkgs = {
            "app-misc/foo-1": dict(foo, USE="baz"),
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["app-misc/foo"],
                options={"--usepkgonly": True},
                success=False,
                required_use_unsatisfied=["app-misc/foo"],
            ),
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds,
            binpkgs=binpkgs,
            user_config={"package.use": ("app-misc/foo bar baz",)},
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

    def testBuildTimeUse(self):
        """
        Runtime-switchable flags must not affect the build.
        """
        ebuilds = {
            "app-misc/foo-1": dict(self.foo, DEPEND="bar? ( dev-libs/bar )"),
            "app-misc/foo-2": dict(self.foo, IDEPEND="dev-libs/bar[baz?]"),
            "app-misc/foo-3": dict(self.foo, DEPEND="regular? ( dev-libs/bar )"),
            "app-misc/foo-4": dict(
                self.foo, SRC_URI="bar? ( https://example.org/bar.tar.gz )"
            ),
            "app-misc/foo-5": dict(self.foo, LICENSE="GPL-2 bar? ( MIT )"),
            "app-misc/foo-6": dict(self.foo, PROPERTIES="bar? ( live )"),
            "app-misc/foo-7": dict(self.foo, RESTRICT="bar? ( strip )"),
            "dev-libs/bar-1": {"EAPI": "8", "IUSE": "baz"},
            "dev-libs/baz-1": {"EAPI": "8"},
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["=app-misc/foo-1"],
                success=False,
            ),
            ResolverPlaygroundTestCase(
                ["=app-misc/foo-2"],
                success=False,
            ),
            ResolverPlaygroundTestCase(
                ["=app-misc/foo-3"],
                success=True,
                mergelist=["app-misc/foo-3"],
            ),
        )

        playground = ResolverPlayground(ebuilds=ebuilds)
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)

            # The resolver does not load SRC_URI, so check these the way
            # doebuild does.
            trees = playground.trees[playground.eroot]
            keys = list(Package.metadata_keys) + ["SRC_URI"]
            for cpv, key in (
                ("app-misc/foo-4", "SRC_URI"),
                ("app-misc/foo-5", "LICENSE"),
                ("app-misc/foo-6", "PROPERTIES"),
                ("app-misc/foo-7", "RESTRICT"),
            ):
                with self.subTest(key=key):
                    metadata = dict(
                        zip(keys, trees["porttree"].dbapi.aux_get(cpv, keys))
                    )
                    pkg = Package(
                        built=False,
                        cpv=cpv,
                        metadata=metadata,
                        root_config=trees["root_config"],
                        type_name="ebuild",
                    )
                    self.assertEqual(
                        pkg.invalid["IUSE_RUNTIME.invalid"],
                        [f"IUSE_RUNTIME: flags used in {key}: bar"],
                    )
        finally:
            playground.cleanup()
