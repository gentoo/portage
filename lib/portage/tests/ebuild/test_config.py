# Copyright 2010-2020 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import shutil
import tempfile

import portage
from portage.const import USER_CONFIG_PATH
from portage.dep import Atom
from portage.package.ebuild._config.LicenseManager import LicenseManager
from portage.package.ebuild.config import config
from portage.tests import TestCase
from portage.tests.ebuild.MockUserPatches import MockUserPatches
from portage.tests.resolver.ResolverPlayground import (
    ResolverPlayground,
    ResolverPlaygroundTestCase,
)
from portage.util import normalize_path
from portage.versions import _pkg_str


class ConfigTestCase(TestCase):
    def testClone(self):
        """
        Test the clone via constructor.
        """

        ebuilds = {
            "dev-libs/A-1": {},
        }

        playground = ResolverPlayground(ebuilds=ebuilds)
        try:
            settings = config(clone=playground.settings)
            result = playground.run(["=dev-libs/A-1"])
            pkg, existing_node = result.depgraph._select_package(
                playground.eroot, Atom("=dev-libs/A-1")
            )
            settings.setcpv(pkg)

            # clone after setcpv tests deepcopy of LazyItemsDict
            settings2 = config(clone=settings)
        finally:
            playground.cleanup()

    def testFeaturesMutation(self):
        """
        Test whether mutation of config.features updates the FEATURES
        variable and persists through config.regenerate() calls. Also
        verify that features_set._prune_overrides() works correctly.
        """
        playground = ResolverPlayground()
        try:
            settings = config(clone=playground.settings)

            settings.features.add("noclean")
            self.assertEqual("noclean" in settings["FEATURES"].split(), True)
            settings.regenerate()
            self.assertEqual("noclean" in settings["FEATURES"].split(), True)

            settings.features.discard("noclean")
            self.assertEqual("noclean" in settings["FEATURES"].split(), False)
            settings.regenerate()
            self.assertEqual("noclean" in settings["FEATURES"].split(), False)

            settings.features.add("noclean")
            self.assertEqual("noclean" in settings["FEATURES"].split(), True)
            settings.regenerate()
            self.assertEqual("noclean" in settings["FEATURES"].split(), True)

            # before: ['noclean', '-noclean', 'noclean']
            settings.features._prune_overrides()
            #  after: ['noclean']
            self.assertEqual(settings._features_overrides.count("noclean"), 1)
            self.assertEqual(settings._features_overrides.count("-noclean"), 0)

            settings.features.remove("noclean")

            # before: ['noclean', '-noclean']
            settings.features._prune_overrides()
            #  after: ['-noclean']
            self.assertEqual(settings._features_overrides.count("noclean"), 0)
            self.assertEqual(settings._features_overrides.count("-noclean"), 1)
        finally:
            playground.cleanup()

    _testLicenseManagerPackageLicense = (
        "dev-libs/* TEST",
        "dev-libs/A -TEST2",
        "=dev-libs/A-2 TEST3 @TEST",
        "*/* @EULA TEST2",
        "=dev-libs/C-1 *",
        "=dev-libs/C-2 -*",
    )

    def _testLicenseManager(self, lic_man):
        self.assertEqual(lic_man._accept_license_str, None)
        self.assertEqual(lic_man._accept_license, None)
        self.assertEqual(lic_man._license_groups, {"EULA": frozenset(["TEST"])})
        self.assertEqual(lic_man._undef_lic_groups, {"TEST"})

        self.assertEqual(lic_man.extract_global_changes(), "TEST TEST2")
        self.assertEqual(lic_man.extract_global_changes(), "")

        lic_man.set_accept_license_str("TEST TEST2")
        self.assertEqual(
            lic_man._getPkgAcceptLicense("dev-libs/B-1", "0", None),
            ["TEST", "TEST2", "TEST"],
        )
        self.assertEqual(
            lic_man._getPkgAcceptLicense("dev-libs/A-1", "0", None),
            ["TEST", "TEST2", "TEST", "-TEST2"],
        )
        self.assertEqual(
            lic_man._getPkgAcceptLicense("dev-libs/A-2", "0", None),
            ["TEST", "TEST2", "TEST", "-TEST2", "TEST3", "@TEST"],
        )

        self.assertEqual(
            lic_man.get_pruned_accept_license("dev-libs/B-1", [], "TEST", "0", None),
            "TEST",
        )
        self.assertEqual(
            lic_man.get_pruned_accept_license("dev-libs/A-1", [], "-TEST2", "0", None),
            "",
        )
        self.assertEqual(
            lic_man.get_pruned_accept_license(
                "dev-libs/A-2", [], "|| ( TEST TEST2 )", "0", None
            ),
            "TEST",
        )
        self.assertEqual(
            lic_man.get_pruned_accept_license("dev-libs/C-1", [], "TEST5", "0", None),
            "TEST5",
        )
        self.assertEqual(
            lic_man.get_pruned_accept_license("dev-libs/C-2", [], "TEST2", "0", None),
            "",
        )

        self.assertEqual(
            lic_man.getMissingLicenses("dev-libs/B-1", [], "TEST", "0", None), []
        )
        self.assertEqual(
            lic_man.getMissingLicenses("dev-libs/A-1", [], "-TEST2", "0", None),
            ["-TEST2"],
        )
        self.assertEqual(
            lic_man.getMissingLicenses(
                "dev-libs/A-2", [], "|| ( TEST TEST2 )", "0", None
            ),
            [],
        )
        self.assertEqual(
            lic_man.getMissingLicenses(
                "dev-libs/A-3", [], "|| ( TEST2 || ( TEST3 TEST4 ) )", "0", None
            ),
            ["TEST2", "TEST3", "TEST4"],
        )
        self.assertEqual(
            lic_man.getMissingLicenses("dev-libs/C-1", [], "TEST5", "0", None), []
        )
        self.assertEqual(
            lic_man.getMissingLicenses("dev-libs/C-2", [], "TEST2", "0", None),
            ["TEST2"],
        )
        self.assertEqual(
            lic_man.getMissingLicenses("dev-libs/D-1", [], "", "0", None), []
        )

    def testLicenseManager(self):
        user_config = {
            "package.license": self._testLicenseManagerPackageLicense,
        }

        playground = ResolverPlayground(user_config=user_config)
        settings = config(clone=playground.settings)
        try:
            portage.util.noiselimit = -2

            lic_man = LicenseManager(settings._locations_manager)
            self._testLicenseManager(lic_man)

        finally:
            portage.util.noiselimit = 0
            playground.cleanup()

    def testLicenseManagerProfile(self):
        repo_configs = {
            "test_repo": {
                "layout.conf": ("profile-formats = profile-license",),
            }
        }
        profile_configs = {
            "package.license": self._testLicenseManagerPackageLicense,
        }

        playground = ResolverPlayground(
            repo_configs=repo_configs, profile=profile_configs
        )
        settings = config(clone=playground.settings)
        try:
            portage.util.noiselimit = -2

            lic_man = LicenseManager(settings._locations_manager)
            self._testLicenseManager(lic_man)

        finally:
            portage.util.noiselimit = 0
            playground.cleanup()

    def testLicenseManagerMixed(self):
        profile_configs = {
            "package.license": self._testLicenseManagerPackageLicense[:4],
        }
        user_configs = {
            "package.license": self._testLicenseManagerPackageLicense[4:],
        }
        repo_configs = {
            "test_repo": {
                "layout.conf": ("profile-formats = profile-license",),
            }
        }

        playground = ResolverPlayground(
            user_config=user_configs, repo_configs=repo_configs, profile=profile_configs
        )
        settings = config(clone=playground.settings)
        try:
            portage.util.noiselimit = -2

            lic_man = LicenseManager(settings._locations_manager)
            self._testLicenseManager(lic_man)

        finally:
            portage.util.noiselimit = 0
            playground.cleanup()

    def testPackageMaskOrder(self):
        ebuilds = {
            "dev-libs/A-1": {},
            "dev-libs/B-1": {},
            "dev-libs/C-1": {},
            "dev-libs/D-1": {},
            "dev-libs/E-1": {},
        }

        repo_configs = {
            "test_repo": {
                "package.mask": (
                    "dev-libs/A",
                    "dev-libs/C",
                ),
            }
        }

        profile = {
            "package.mask": (
                "-dev-libs/A",
                "dev-libs/B",
                "-dev-libs/B",
                "dev-libs/D",
            ),
        }

        user_config = {
            "package.mask": (
                "-dev-libs/C",
                "-dev-libs/D",
                "dev-libs/E",
            ),
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["dev-libs/A"], options={"--autounmask": "n"}, success=False
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/B"], success=True, mergelist=["dev-libs/B-1"]
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/C"], success=True, mergelist=["dev-libs/C-1"]
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/D"], success=True, mergelist=["dev-libs/D-1"]
            ),
            ResolverPlaygroundTestCase(
                ["dev-libs/E"], options={"--autounmask": "n"}, success=False
            ),
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds,
            repo_configs=repo_configs,
            profile=profile,
            user_config=user_config,
        )
        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

    def testManifest(self):
        distfiles = {
            "B-2.tar.bz2": b"binary\0content",
            "C-2.zip": b"binary\0content",
            "C-2.tar.bz2": b"binary\0content",
        }

        ebuilds = {
            "dev-libs/A-1::old_repo": {},
            "dev-libs/A-2::new_repo": {},
            "dev-libs/B-2::new_repo": {"SRC_URI": "B-2.tar.bz2"},
            "dev-libs/C-2::new_repo": {"SRC_URI": "C-2.zip C-2.tar.bz2"},
        }

        repo_configs = {
            "new_repo": {
                "layout.conf": (
                    "profile-formats = pms",
                    "thin-manifests = true",
                    "manifest-hashes = SHA256 SHA512 WHIRLPOOL",
                    "manifest-required-hashes = SHA512",
                    "# use implicit masters",
                ),
            }
        }

        test_cases = (
            ResolverPlaygroundTestCase(
                ["=dev-libs/A-1"], mergelist=["dev-libs/A-1"], success=True
            ),
            ResolverPlaygroundTestCase(
                ["=dev-libs/A-2"], mergelist=["dev-libs/A-2"], success=True
            ),
        )

        playground = ResolverPlayground(
            ebuilds=ebuilds, repo_configs=repo_configs, distfiles=distfiles
        )
        settings = playground.settings

        new_repo_config = settings.repositories["new_repo"]
        old_repo_config = settings.repositories["old_repo"]
        self.assertTrue(
            len(new_repo_config.masters) > 0, "new_repo has no default master"
        )
        self.assertEqual(
            new_repo_config.masters[0].location,
            playground.settings.repositories["test_repo"].location,
            "new_repo default master is not test_repo",
        )
        self.assertEqual(
            new_repo_config.thin_manifest, True, "new_repo_config.thin_manifest != True"
        )

        new_manifest_file = os.path.join(
            new_repo_config.location, "dev-libs", "A", "Manifest"
        )
        self.assertNotExists(new_manifest_file)

        new_manifest_file = os.path.join(
            new_repo_config.location, "dev-libs", "B", "Manifest"
        )
        f = open(new_manifest_file)
        self.assertEqual(len(list(f)), 1)
        f.close()

        new_manifest_file = os.path.join(
            new_repo_config.location, "dev-libs", "C", "Manifest"
        )
        f = open(new_manifest_file)
        self.assertEqual(len(list(f)), 2)
        f.close()

        old_manifest_file = os.path.join(
            old_repo_config.location, "dev-libs", "A", "Manifest"
        )
        f = open(old_manifest_file)
        self.assertEqual(len(list(f)), 1)
        f.close()

        try:
            for test_case in test_cases:
                playground.run_TestCase(test_case)
                self.assertEqual(test_case.test_success, True, test_case.fail_msg)
        finally:
            playground.cleanup()

    def testSetCpv(self):
        """
        Test the clone via constructor.
        """

        ebuilds = {
            "dev-libs/A-1": {"IUSE": "static-libs"},
            "dev-libs/B-1": {"IUSE": "static-libs"},
        }

        env_files = {"A": ('USE="static-libs"',)}

        package_env = ("dev-libs/A A",)

        eprefix = normalize_path(tempfile.mkdtemp())
        playground = None
        try:
            user_config_dir = os.path.join(eprefix, USER_CONFIG_PATH)
            os.makedirs(user_config_dir)

            with open(
                os.path.join(user_config_dir, "package.env"),
                mode="w",
                encoding="utf-8",
            ) as f:
                f.writelines(line + "\n" for line in package_env)

            env_dir = os.path.join(user_config_dir, "env")
            os.makedirs(env_dir)
            for k, v in env_files.items():
                with open(os.path.join(env_dir, k), mode="w", encoding="utf-8") as f:
                    f.writelines(line + "\n" for line in v)

            playground = ResolverPlayground(eprefix=eprefix, ebuilds=ebuilds)
            settings = config(clone=playground.settings)

            result = playground.run(["=dev-libs/A-1"])
            pkg, existing_node = result.depgraph._select_package(
                playground.eroot, Atom("=dev-libs/A-1")
            )
            settings.setcpv(pkg)
            self.assertTrue("static-libs" in settings["PORTAGE_USE"].split())

            # Test bug #522362, where a USE=static-libs package.env
            # setting leaked from one setcpv call to the next.
            pkg, existing_node = result.depgraph._select_package(
                playground.eroot, Atom("=dev-libs/B-1")
            )
            settings.setcpv(pkg)
            self.assertTrue("static-libs" not in settings["PORTAGE_USE"].split())

        finally:
            if playground is None:
                shutil.rmtree(eprefix)
            else:
                playground.cleanup()

    def testPackageEnvCache(self):
        """
        Test that an env file shared by several packages is parsed once
        (bug 980779), with the same result as parsing it each time.
        """

        ebuilds = {"dev-libs/A-1": {}, "dev-libs/B-1": {}, "dev-libs/C-1": {}}

        env_files = {
            "foo": ('MYFLAGS="${MYFLAGS} -g"',),
            "bar": ('MYFLAGS="${MYFLAGS} -O2"',),
        }

        package_env = (
            "*/* foo",
            "dev-libs/A foo",
            "dev-libs/B foo",
            "dev-libs/C foo bar",
        )

        eprefix = normalize_path(tempfile.mkdtemp())
        playground = None
        try:
            user_config_dir = os.path.join(eprefix, USER_CONFIG_PATH)
            os.makedirs(user_config_dir)

            with open(
                os.path.join(user_config_dir, "package.env"),
                mode="w",
                encoding="utf-8",
            ) as f:
                f.writelines(line + "\n" for line in package_env)

            env_dir = os.path.join(user_config_dir, "env")
            os.makedirs(env_dir)
            for k, v in env_files.items():
                with open(os.path.join(env_dir, k), mode="w", encoding="utf-8") as f:
                    f.writelines(line + "\n" for line in v)

            playground = ResolverPlayground(eprefix=eprefix, ebuilds=ebuilds)
            settings = config(clone=playground.settings)
            portdb = playground.trees[playground.eroot]["porttree"].dbapi

            parsed = []
            orig_getconfig = portage.package.ebuild.config.getconfig

            def counting_getconfig(mycfg, *args, **kwargs):
                parsed.append(os.path.basename(mycfg))
                return orig_getconfig(mycfg, *args, **kwargs)

            portage.package.ebuild.config.getconfig = counting_getconfig
            try:
                # foo expands MYFLAGS as set by */* foo.
                for cpv in ("dev-libs/A-1", "dev-libs/B-1"):
                    settings.setcpv(cpv, mydb=portdb)
                    self.assertEqual(settings["MYFLAGS"], " -g -g")

                settings.setcpv("dev-libs/C-1", mydb=portdb)
                self.assertEqual(settings["MYFLAGS"], " -g -g -O2")

                # A clone shares the cache.
                settings = config(clone=settings)
                settings.setcpv("dev-libs/C-1", mydb=portdb)
                self.assertEqual(settings["MYFLAGS"], " -g -g -O2")
            finally:
                portage.package.ebuild.config.getconfig = orig_getconfig

            self.assertEqual(sorted(parsed), ["bar", "foo", "foo"])

        finally:
            if playground is None:
                shutil.rmtree(eprefix)
            else:
                playground.cleanup()

    # exercise UserPatches.__contains__() directly to detect user patches
    def testUserPatchesExist(self):
        # do not care about the content of patche files *or* their hashes
        files = {"user.patch": b"foo", "random.diff": b"bar"}
        patches = {
            "dev-libs/A": files,
            "dev-libs/B-1": files,
            "dev-libs/C:1": files,
            "dev-libs/D-1:2": files,
            "dev-libs/E": {},
        }

        playground = ResolverPlayground(patches=patches)
        self.addCleanup(playground.cleanup)
        user_patches = config(clone=playground.settings)._user_patches

        # patches under ${PN} apply for all versions and slots
        self.assertIn(_pkg_str("dev-libs/A-1"), user_patches)
        self.assertIn(_pkg_str("dev-libs/A-1", slot="3"), user_patches)
        self.assertIn(_pkg_str("dev-libs/A-2"), user_patches)
        self.assertIn(_pkg_str("dev-libs/A-1", slot="3"), user_patches)

        # patches under ${P} apply to specified version regardless of slot
        self.assertIn(_pkg_str("dev-libs/B-1"), user_patches)
        self.assertIn(_pkg_str("dev-libs/B-1", slot="3"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/B-2"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/B-2", slot="3"), user_patches)

        # ${PN}:${SLOT} apply to all versions of slot
        self.assertNotIn(_pkg_str("dev-libs/C-1"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/C-1", slot="2"), user_patches)
        self.assertIn(_pkg_str("dev-libs/C-1", slot="1"), user_patches)
        self.assertIn(_pkg_str("dev-libs/C-2", slot="1"), user_patches)

        # patches under ${P}:${SLOT} apply to specific version and slot
        self.assertIn(_pkg_str("dev-libs/D-1", slot="2"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/D-2", slot="2"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/D-2", slot="1"), user_patches)
        self.assertNotIn(_pkg_str("dev-libs/D-1"), user_patches)

        # empty user patch folder to not be visible

        self.assertNotIn(_pkg_str("dev-libs/E-1"), user_patches)

    # exercise UserPatches.patches() to query applicable user patch files
    def testUserPatchesFiles(self):
        patches = {
            "dev-libs/A": {"user.patch": b"foo", "random.diff": b"bar"},
            "dev-libs/B": {"user.patch": b"foo"},
            "dev-libs/B-1": {"random.diff": b"bar"},
            "dev-libs/C": {"random.diff": b"bar"},
            "dev-libs/C:3": {"user.patch": b"foo"},
            # stray files not in a pkg folder should be ignored (see bug #982999)
            "sys-apps": {"foo.patch": b"foo"},
        }

        playground = ResolverPlayground(patches=patches)
        self.addCleanup(playground.cleanup)
        settings = config(clone=playground.settings)

        files = lambda d: {os.path.join(d, f) for f in patches[d]}

        # dev-libs/A has the same patches for all versions and slots
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/A-1")),
            files("dev-libs/A"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/A-1", slot="3")),
            files("dev-libs/A"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/A-2")),
            files("dev-libs/A"),
        )

        # dev-libs/B has extra patches for that version 1 only (all slots)
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/B-1")),
            files("dev-libs/B") | files("dev-libs/B-1"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/B-1", slot="2")),
            files("dev-libs/B") | files("dev-libs/B-1"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/B-2")),
            files("dev-libs/B"),
        )

        # dev-libs/C has extra patches for slot 3 only
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/C-1")),
            files("dev-libs/C"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/C-1", slot="3")),
            files("dev-libs/C") | files("dev-libs/C:3"),
        )
        self.assertSetEqual(
            settings.userPatchFiles(_pkg_str("dev-libs/C-2", slot="3")),
            files("dev-libs/C") | files("dev-libs/C:3"),
        )

        # expect empty set where no user patches exists
        self.assertSetEqual(settings.userPatchFiles(_pkg_str("dev-libs/E-1")), set())

    # exercise UserPatches.__getitem__() via digest()
    def testUserPatchesMatch(self):
        patches = {
            "dev-libs/A": {
                "A.patch": MockUserPatches.Patch1,
                "A.diff": MockUserPatches.Patch2,
            },
            "dev-libs/A-1": {
                "A-1.patch": MockUserPatches.Patch3,
            },
            "dev-libs/A:13": {
                "A:13.diff": MockUserPatches.Patch4,
            },
            "dev-libs/B": {
                "B.diff": MockUserPatches.Patch1,
                "B.patch": MockUserPatches.Patch5,
            },
            "dev-libs/B-1": {
                "B.diff": MockUserPatches.NullPatch,
            },
            "dev-libs/B-1:foo": {
                "B-1:foo.patch": MockUserPatches.Patch6,
            },
        }

        playground = ResolverPlayground(patches=patches)
        self.addCleanup(playground.cleanup)
        settings = config(clone=playground.settings)

        # application of non-versioned patches only (no v2 patches)
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/A-2")),
            MockUserPatches.expected_hash(
                patches,
                ["dev-libs/A/A.patch", "dev-libs/A/A.diff"],
            ),
        )
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/B-2")),
            MockUserPatches.expected_hash(
                patches,
                ["dev-libs/B/B.patch", "dev-libs/B/B.diff"],
            ),
        )

        # composition of non-versioned patches and versioned (v1) patches
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/A-1")),
            MockUserPatches.expected_hash(
                patches,
                ["dev-libs/A/A.patch", "dev-libs/A/A.diff", "dev-libs/A-1/A-1.patch"],
            ),
        )
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/A-1", slot="1")),
            MockUserPatches.expected_hash(
                patches,
                ["dev-libs/A/A.patch", "dev-libs/A/A.diff", "dev-libs/A-1/A-1.patch"],
            ),
        )
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/A-1", slot="13")),
            MockUserPatches.expected_hash(
                patches,
                [
                    "dev-libs/A/A.patch",
                    "dev-libs/A/A.diff",
                    "dev-libs/A-1/A-1.patch",
                    "dev-libs/A:13/A:13.diff",
                ],
            ),
        )
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/B-1", slot="foo")),
            MockUserPatches.expected_hash(
                patches,
                ["dev-libs/B/B.patch", "dev-libs/B-1:foo/B-1:foo.patch"],
            ),
        )

        # omission of non-versioned patches for empty versioned patch of matching basename
        self.assertEqual(
            settings.userPatchDigest(_pkg_str("dev-libs/B-1")),
            MockUserPatches.expected_hash(patches, ["dev-libs/B/B.patch"]),
        )
