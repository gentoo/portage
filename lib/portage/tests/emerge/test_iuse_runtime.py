# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import subprocess
import sys

import portage
from portage.const import PORTAGE_PYM_PATH, USER_CONFIG_PATH
from portage.process import find_binary
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground
from portage.util import ensure_dirs


class IuseRuntimeMergeTestCase(TestCase):
    def testIuseRuntimeMerge(self):
        """
        Build and merge a package with runtime-switchable USE flags
        (IUSE_RUNTIME, GLEP 62), then merge its binary package with a
        different value of a flag.
        """

        debug = False

        ebuilds = {
            "app-misc/foo-1": {
                "EAPI": "10-pre",
                "IUSE": "bar regular",
                "IUSE_RUNTIME": "bar",
                "RDEPEND": "bar? ( dev-libs/bar ) regular? ( dev-libs/base )",
                "MISC_CONTENT": "S=${WORKDIR}\n"
                "src_install() { use regular; :; }\n"
                "pkg_prerm() { use bar; :; }",
            },
            "app-misc/baz-1": {
                "EAPI": "10-pre",
                "IUSE": "bar",
                "IUSE_RUNTIME": "bar",
                "MISC_CONTENT": "S=${WORKDIR}\nsrc_install() { use bar; :; }",
            },
            "dev-libs/bar-1": {"EAPI": "8"},
            "dev-libs/base-1": {"EAPI": "8"},
        }

        playground = ResolverPlayground(ebuilds=ebuilds, debug=debug)
        settings = playground.settings
        eprefix = settings["EPREFIX"]
        eroot = settings["EROOT"]
        var_cache_edb = os.path.join(eprefix, "var", "cache", "edb")
        vdb = os.path.join(eroot, "var", "db", "pkg")
        package_use = os.path.join(eprefix, USER_CONFIG_PATH, "package.use")

        portage_python = portage._python_interpreter
        emerge_cmd = (
            portage_python,
            "-b",
            "-Wd",
            os.path.join(str(self.bindir), "emerge"),
        )

        distdir = playground.distdir
        fake_bin = os.path.join(eprefix, "bin")
        portage_tmpdir = os.path.join(eprefix, "var", "tmp", "portage")

        path = settings.get("PATH")
        if path is not None and not path.strip():
            path = None
        if path is None:
            path = ""
        else:
            path = ":" + path
        path = fake_bin + path

        pythonpath = os.environ.get("PYTHONPATH")
        if pythonpath is not None and not pythonpath.strip():
            pythonpath = None
        if pythonpath is not None and pythonpath.split(":")[0] == PORTAGE_PYM_PATH:
            pass
        else:
            if pythonpath is None:
                pythonpath = ""
            else:
                pythonpath = ":" + pythonpath
            pythonpath = PORTAGE_PYM_PATH + pythonpath

        env = {
            "PORTAGE_OVERRIDE_EPREFIX": eprefix,
            "CLEAN_DELAY": "0",
            "DISTDIR": distdir,
            "EMERGE_WARNING_DELAY": "0",
            "FEATURES": "buildpkg",
            "PATH": path,
            "PORTAGE_INST_GID": str(os.getgid()),
            "PORTAGE_INST_UID": str(os.getuid()),
            "PORTAGE_PYTHON": portage_python,
            "PORTAGE_REPOSITORIES": settings.repositories.config_string(),
            "PORTAGE_TMPDIR": portage_tmpdir,
            "PYTHONDONTWRITEBYTECODE": os.environ.get("PYTHONDONTWRITEBYTECODE", "1"),
            "PYTHONPATH": pythonpath,
            "__PORTAGE_TEST_PATH_OVERRIDE": fake_bin,
        }

        if "__PORTAGE_TEST_HARDLINK_LOCKS" in os.environ:
            env["__PORTAGE_TEST_HARDLINK_LOCKS"] = os.environ[
                "__PORTAGE_TEST_HARDLINK_LOCKS"
            ]

        dirs = [distdir, fake_bin, portage_tmpdir, var_cache_edb]
        true_symlinks = ["prepstrip", "scanelf"]
        true_binary = find_binary("true")
        self.assertEqual(true_binary is None, False, "true command not found")

        def run_cmd(args, success=True):
            proc = subprocess.Popen(
                args,
                env=env,
                stdout=None if debug else subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            output = b"" if debug else proc.stdout.read()
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if (proc.returncode == os.EX_OK) != success:
                sys.stderr.write(output.decode("utf-8", "replace"))
            self.assertEqual(
                proc.returncode == os.EX_OK, success, f"unexpected result: {args}"
            )
            return output.decode("utf-8", "replace")

        def vdb_get(cpv, key):
            try:
                with open(os.path.join(vdb, cpv, key), encoding="utf-8") as f:
                    return f.read().strip()
            except FileNotFoundError:
                return None

        def vdb_use(cpv):
            # aux_update() removes the file of an empty value.
            return (vdb_get(cpv, "USE") or "").split()

        def set_package_use(line):
            with open(package_use, "w", encoding="utf-8") as f:
                f.write(f"{line}\n")

        try:
            for d in dirs:
                ensure_dirs(d)
            for x in true_symlinks:
                os.symlink(true_binary, os.path.join(fake_bin, x))
            with open(os.path.join(var_cache_edb, "counter"), "wb") as f:
                f.write(b"100")
            ensure_dirs(os.path.dirname(package_use))

            # Phase functions must not use runtime-switchable flags.
            output = run_cmd(emerge_cmd + ("app-misc/baz",), success=False)
            self.assertIn("USE Flag 'bar' is listed in IUSE_RUNTIME", output)

            output = run_cmd(emerge_cmd + ("app-misc/foo",))
            self.assertNotIn("is listed in IUSE_RUNTIME", output)
            self.assertEqual(vdb_get("app-misc/foo-1", "IUSE_RUNTIME"), "bar")
            # The conditional on the runtime-switchable flag is kept,
            # while the one on the regular flag is evaluated.
            self.assertEqual(
                vdb_get("app-misc/foo-1", "RDEPEND"), "bar? ( dev-libs/bar )"
            )
            self.assertNotIn("bar", vdb_use("app-misc/foo-1"))

            # Dying in pkg_prerm would block the removal, so it only warns.
            output = run_cmd(emerge_cmd + ("-C", "app-misc/foo"))
            self.assertIn("QA Notice: USE Flag 'bar' is listed in IUSE_RUNTIME", output)

            # The binary package built without the flag is merged with
            # it, along with its dependency.
            run_cmd(emerge_cmd + ("--buildpkgonly", "dev-libs/bar"))
            set_package_use("app-misc/foo bar")
            run_cmd(emerge_cmd + ("--usepkgonly", "app-misc/foo"))
            self.assertIn("bar", vdb_use("app-misc/foo-1"))
            self.assertEqual(
                vdb_get("app-misc/foo-1", "RDEPEND"), "bar? ( dev-libs/bar )"
            )
            self.assertIsNotNone(vdb_get("dev-libs/bar-1", "COUNTER"))
        finally:
            playground.cleanup()
