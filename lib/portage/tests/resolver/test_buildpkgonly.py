# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import (
    ResolverPlayground,
    ResolverPlaygroundTestCase,
)


class BuildPkgTestCase(TestCase):
    def testBuildPkgOnly(self):
        ebuilds = {
            "app-misc/A-0": {
                "DEPEND": "dev-libs/X dev-libs/D",
                "RDEPEND": "dev-libs/X dev-libs/R",
                "BDEPEND": "app-misc/B",
            },
            "app-misc/B-0": {},
            "dev-libs/D-0": {
                "DEPEND": "dev-libs/DD",
                "RDEPEND": "app-misc/DR",
            },
            "dev-libs/R-0": {
                "DEPEND": "dev-libs/RD",
                "RDEPEND": "app-misc/RR",
            },
            "dev-libs/X-0": {},
            "app-misc/DR-0": {},
            "app-misc/RR-0": {},
            "dev-libs/DD-0": {},
            "dev-libs/RD-0": {},
            "app-misc/C-0": {
                "DEPEND": "dev-libs/BP",
            },
            "dev-libs/BP-0": {},
            "app-misc/E-0": {
                "RDEPEND": "=dev-libs/SS-1",
            },
            "dev-libs/SS-1": {
                "EAPI": "5",
                "SLOT": "0/1",
            },
            "dev-libs/SS-2": {
                "EAPI": "5",
                "SLOT": "0/2",
            },
        }

        binpkgs = {
            "dev-libs/BP-0": {
                "BUILD_ID": "1",
                "BUILD_TIME": "1",
            },
        }

        user_config = {
            "make.conf": ('FEATURES="buildpkg"',),
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["app-misc/B"],
                success=True,
                options={"--buildpkgonly": True},
                mergelist=["app-misc/B-0{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=False,
                options={"--buildpkgonly": True},
                mergelist=[
                    "dev-libs/X-0{buildpkgonly}",
                    "dev-libs/DD-0{buildpkgonly}",
                    "dev-libs/D-0{buildpkgonly}",
                    "app-misc/A-0{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "n"},
                mergelist=[
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0",
                    "dev-libs/RD-0",
                    "dev-libs/R-0",
                    "dev-libs/D-0",
                    "app-misc/A-0",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True},
                mergelist=["dev-libs/BP-0{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True, "--usepkg": True},
                mergelist=[],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True, "--usepkg": True, "--fetchonly": True},
                mergelist=["[binary]dev-libs/BP-0-1{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "if-possible"},
                mergelist=[
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "dev-libs/D-0",
                    "app-misc/A-0{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "if-possible", "--deep": True},
                mergelist=[
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0{buildpkgonly}",
                    "dev-libs/RD-0",
                    "dev-libs/R-0{buildpkgonly}",
                    "dev-libs/D-0",
                    "app-misc/A-0{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--deep": True,
                    "--buildpkg-exclude": ["dev-libs/R"],
                },
                mergelist=[
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0",
                    "dev-libs/RD-0",
                    "dev-libs/R-0",
                    "dev-libs/D-0",
                    "app-misc/A-0{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/R"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--onlydeps": True,
                },
                mergelist=[
                    "dev-libs/RD-0",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/C"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--onlydeps": True,
                    "--usepkg": True,
                },
                mergelist=["[binary]dev-libs/BP-0-1"],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                },
                mergelist=[
                    "dev-libs/SS-1{buildpkgonly}",
                    "dev-libs/SS-2{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2"],
                success=False,
                options={
                    "--buildpkgonly": "if-possible",
                    "--buildpkg-exclude": ["=dev-libs/SS-2"],
                },
                mergelist=[
                    "dev-libs/SS-1{buildpkgonly}",
                    "dev-libs/SS-2",
                ],
                slot_collision_solutions=[],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2", "app-misc/E"],
                success=False,
                options={
                    "--buildpkgonly": "if-possible",
                },
                mergelist=[
                    "dev-libs/SS-1{buildpkgonly}",
                    "dev-libs/SS-2{buildpkgonly}",
                    "app-misc/E-0{buildpkgonly}",
                ],
                slot_collision_solutions=[],
            ),
        )

        playground = ResolverPlayground(
            binpkgs=binpkgs,
            ebuilds=ebuilds,
            user_config=user_config,
            targetroot=False,
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.debug = False
            playground.cleanup()

        test_cases = (
            ResolverPlaygroundTestCase(
                ["app-misc/B"],
                success=True,
                options={"--buildpkgonly": True},
                mergelist=["app-misc/B-0{targetroot}{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=False,
                options={"--buildpkgonly": True},
                mergelist=[
                    "dev-libs/X-0{buildpkgonly}",
                    "dev-libs/DD-0{buildpkgonly}",
                    "dev-libs/D-0{buildpkgonly}",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "n"},
                mergelist=[
                    "dev-libs/X-0{targetroot}",
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0{targetroot}",
                    "dev-libs/RD-0",
                    "dev-libs/R-0{targetroot}",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True},
                mergelist=["dev-libs/BP-0{targetroot}{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True, "--usepkg": True},
                mergelist=[],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/BP"],
                success=True,
                options={"--buildpkgonly": True, "--usepkg": True, "--fetchonly": True},
                mergelist=["[binary]dev-libs/BP-0-1{targetroot}{buildpkgonly}"],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "if-possible"},
                mergelist=[
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "if-possible", "--deep": True},
                mergelist=[
                    "dev-libs/X-0{targetroot}{buildpkgonly}",
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0{targetroot}{buildpkgonly}",
                    "dev-libs/RD-0",
                    "dev-libs/R-0{targetroot}{buildpkgonly}",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--deep": True,
                    "--buildpkg-exclude": ["dev-libs/R"],
                },
                mergelist=[
                    "dev-libs/X-0{targetroot}{buildpkgonly}",
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0",
                    "app-misc/RR-0{targetroot}",
                    "dev-libs/RD-0",
                    "dev-libs/R-0{targetroot}",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={"--buildpkgonly": "if-possible", "--root-deps": True},
                mergelist=[
                    "dev-libs/DD-0",
                    "dev-libs/X-0{targetroot}{buildpkgonly}",
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/DD-0{targetroot}{buildpkgonly}",
                    "app-misc/DR-0{targetroot}{buildpkgonly}",
                    "dev-libs/D-0{targetroot}{buildpkgonly}",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/A"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--root-deps": True,
                    "--deep": True,
                },
                mergelist=[
                    "dev-libs/DD-0",
                    "dev-libs/X-0{targetroot}{buildpkgonly}",
                    "dev-libs/X-0",
                    "app-misc/DR-0",
                    "dev-libs/RD-0{targetroot}{buildpkgonly}",
                    "app-misc/RR-0{targetroot}{buildpkgonly}",
                    "dev-libs/RD-0",
                    "dev-libs/DD-0{targetroot}{buildpkgonly}",
                    "app-misc/DR-0{targetroot}{buildpkgonly}",
                    "dev-libs/D-0{targetroot}{buildpkgonly}",
                    "dev-libs/R-0{targetroot}{buildpkgonly}",
                    "dev-libs/D-0",
                    "app-misc/A-0{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/R"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--onlydeps": True,
                },
                mergelist=[
                    "dev-libs/RD-0",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["app-misc/C"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                    "--onlydeps": True,
                    "--usepkg": True,
                },
                mergelist=[
                    "[binary]dev-libs/BP-0-1",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2"],
                success=True,
                options={
                    "--buildpkgonly": "if-possible",
                },
                mergelist=[
                    "dev-libs/SS-1{targetroot}{buildpkgonly}",
                    "dev-libs/SS-2{targetroot}{buildpkgonly}",
                ],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2"],
                success=False,
                options={
                    "--buildpkgonly": "if-possible",
                    "--buildpkg-exclude": ["=dev-libs/SS-2"],
                },
                mergelist=[
                    "dev-libs/SS-1{targetroot}{buildpkgonly}",
                    "dev-libs/SS-2{targetroot}",
                ],
                slot_collision_solutions=[],
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/SS:0/1", "dev-libs/SS:0/2", "app-misc/E"],
                success=False,
                options={
                    "--buildpkgonly": "if-possible",
                },
                mergelist=[
                    "dev-libs/SS-1{targetroot}{buildpkgonly}",
                    "dev-libs/SS-2{targetroot}{buildpkgonly}",
                    "app-misc/E-0{targetroot}{buildpkgonly}",
                ],
                slot_collision_solutions=[],
            ),
        )

        playground = ResolverPlayground(
            binpkgs=binpkgs,
            ebuilds=ebuilds,
            user_config=user_config,
            targetroot=True,
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.debug = False
            playground.cleanup()
