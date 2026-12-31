# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import re
import shutil
import subprocess

import portage
from portage.const import PORTAGE_PYM_PATH, USER_CONFIG_PATH
from portage.process import find_binary
from portage.tests import TestCase
from portage.tests.resolver.ResolverPlayground import ResolverPlayground
from portage.util import ensure_dirs

NAMES = ("A", "B", "C", "D")


class QuickpkgJobsTestCase(TestCase):
    """
    quickpkg --jobs builds packages concurrently but reports them in the
    order they were requested (bugs #898648 and #685378).
    """

    def testQuickpkgJobs(self):
        ebuilds = {f"dev-libs/{name}-1": {"EAPI": "8", "SLOT": "0"} for name in NAMES}
        ebuilds["app-misc/E-1"] = {"EAPI": "8", "SLOT": "0"}
        playground = ResolverPlayground(ebuilds=ebuilds)
        try:
            self._test(playground)
        finally:
            playground.cleanup()

    def _test(self, playground):
        settings = playground.settings
        eprefix = settings["EPREFIX"]
        bintree = playground.trees[settings["EROOT"]]["bintree"]
        fake_bin = os.path.join(eprefix, "bin")

        for d in (
            playground.distdir,
            fake_bin,
            os.path.join(eprefix, "var", "tmp", "portage"),
            os.path.join(eprefix, USER_CONFIG_PATH),
            os.path.join(eprefix, "var", "cache", "edb"),
        ):
            ensure_dirs(d)
        for x in ("chown", "chgrp"):
            os.symlink(find_binary("true"), os.path.join(fake_bin, x))
        with open(os.path.join(eprefix, "var", "cache", "edb", "counter"), "wb") as f:
            f.write(b"100")

        env = {
            "PORTAGE_OVERRIDE_EPREFIX": eprefix,
            "PATH": fake_bin + ":" + settings.get("PATH", ""),
            "PORTAGE_PYTHON": portage._python_interpreter,
            "PORTAGE_REPOSITORIES": settings.repositories.config_string(),
            "PYTHONDONTWRITEBYTECODE": os.environ.get("PYTHONDONTWRITEBYTECODE", ""),
            "PYTHONPATH": PORTAGE_PYM_PATH,
            "PORTAGE_INST_GID": str(os.getgid()),
            "PORTAGE_INST_UID": str(os.getuid()),
            "FEATURES": "-pkgdir-index-trusted",
            "NOCOLOR": "true",
        }

        def run(name, *args, extra_env=None):
            proc = subprocess.run(
                (
                    portage._python_interpreter,
                    "-b",
                    "-Wd",
                    os.path.join(str(self.bindir), name),
                )
                + args,
                env=dict(env, **(extra_env or {})),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            return proc.returncode, re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout)

        atoms = tuple(f"dev-libs/{name}" for name in NAMES)
        returncode, output = run(
            "emerge", "--oneshot", "--buildpkg=n", *atoms, "app-misc/E"
        )
        self.assertEqual(returncode, os.EX_OK, output)

        for binpkg_format in ("gpkg", "xpak"):
            for jobs in ("1", "3"):
                with self.subTest(binpkg_format=binpkg_format, jobs=jobs):
                    shutil.rmtree(bintree.pkgdir, ignore_errors=True)
                    returncode, output = run(
                        "quickpkg",
                        "--jobs",
                        jobs,
                        *atoms,
                        "dev-libs/Missing",
                        extra_env={"BINPKG_FORMAT": binpkg_format},
                    )
                    # Missing packages give exit status 2.
                    self.assertEqual(returncode, 2, output)
                    self._check_output(output)
                    self._check_index(bintree, binpkg_format)

        # A file in place of the category directory makes one build raise an
        # exception.
        category_dir = os.path.join(bintree.pkgdir, "app-misc")
        with open(category_dir, "w"):
            pass
        for jobs in ("1", "3"):
            with self.subTest(exception=True, jobs=jobs):
                returncode, output = run(
                    "quickpkg", "--jobs", jobs, "app-misc/E", *atoms
                )
                self.assertEqual(returncode, 1, output)
                if jobs != "1":
                    self.assertIn("Failed to create package: 'app-misc/E-1'", output)
                    self.assertIn("Packages now in", output)
        os.unlink(category_dir)

        # Without a SLOT, the binary package is invalid.
        slot = os.path.join(eprefix, "var", "db", "pkg", "dev-libs", "A-1", "SLOT")
        os.unlink(slot)
        for jobs in ("1", "3"):
            with self.subTest(invalid=True, jobs=jobs):
                returncode, output = run("quickpkg", "--jobs", jobs, "=dev-libs/A-1")
                self.assertEqual(returncode, 1, output)
                self.assertEqual(output.count("Invalid binary package"), 1, output)

    def _check_output(self, output):
        """Each package's messages are together and in the requested order."""
        events = re.findall(
            r"Building package for dev-libs/(\w)-1 \.\.\.\s+\[ ok \]"
            r"|Could not find anything to match '(dev-libs/Missing)'",
            output,
        )
        self.assertEqual(
            [a or b for a, b in events],
            [*NAMES, "dev-libs/Missing"],
            output,
        )
        summary = output[output.index("Packages now in") :]
        self.assertEqual(re.findall(r"dev-libs/(\w)-1: ", summary), list(NAMES))

    def _check_index(self, bintree, binpkg_format):
        pkgindex = bintree._load_pkgindex()
        self.assertEqual(
            sorted(d["CPV"] for d in pkgindex.packages),
            [f"dev-libs/{name}-1" for name in NAMES],
        )
        for d in pkgindex.packages:
            path = os.path.join(bintree.pkgdir, d["PATH"])
            self.assertEqual(portage.binpkg.get_binpkg_format(path), binpkg_format)
            self.assertEqual(int(d["SIZE"]), os.stat(path).st_size)
        # No temporary files are left behind.
        leftovers = [
            name
            for _, _, files in os.walk(bintree.pkgdir)
            for name in files
            if re.search(r"\.\d+$", name)
        ]
        self.assertEqual(leftovers, [])
