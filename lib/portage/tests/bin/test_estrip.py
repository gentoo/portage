# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import shutil
import subprocess
import tempfile

from portage.const import PORTAGE_BIN_PATH, PORTAGE_PYM_PATH
from portage.tests import TestCase

# The trailer of an appended kernel module signature.
MODULE_SIG_MAGIC = b"~Module signature appended~\n"


class EstripTestCase(TestCase):
    def setUp(self):
        super().setUp()
        for tool in (
            "cc",
            "ld",
            "debugedit",
            "file",
            "readelf",
            "rsync",
            "scanelf",
            "strip",
        ):
            if shutil.which(tool) is None:
                self.skipTest(f"{tool} not found")

        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)
        self.builddir = self.tmpdir
        self.image = os.path.join(self.tmpdir, "image")
        self.workdir = os.path.join(self.tmpdir, "work")
        for d in ("build-info", "image", "temp", "work"):
            os.mkdir(os.path.join(self.tmpdir, d))

        # The module and the library are built with debug information from
        # different sources, so the tests can tell whose sources were
        # installed.
        for name in ("foo", "bar"):
            with open(os.path.join(self.workdir, f"{name}.c"), "w") as f:
                f.write(f"int {name}(void) {{ return 1; }}\n")
        subprocess.run(
            ["cc", "-g", "-c", "foo.c", "-o", "foo.o"],
            cwd=self.workdir,
            check=True,
        )

        self.needed = []

    def install_module(self, path):
        """Install foo.o as a kernel module with an appended signature,
        like linux-mod-r1 does before excluding it with dostrip -x."""
        dest = self.image + path
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Kbuild links modules with --build-id=sha1.
        subprocess.run(
            ["ld", "-r", "--build-id=sha1", "foo.o", "-o", dest],
            cwd=self.workdir,
            check=True,
        )
        with open(dest, "ab") as f:
            f.write(b"\x00" * 64 + MODULE_SIG_MAGIC)
        self.needed.append(path)
        return dest

    def install_library(self, path):
        dest = self.image + path
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        subprocess.run(
            ["cc", "-g", "-shared", "-fPIC", "bar.c", "-o", dest],
            cwd=self.workdir,
            check=True,
        )
        self.needed.append(path)
        return dest

    def estrip(self, *args, features="installsources", restrict=""):
        # NEEDED lists every ELF object, as install_qa_check writes it.
        with open(os.path.join(self.builddir, "build-info", "NEEDED"), "w") as f:
            f.writelines(f"{path} \n" for path in self.needed)
        env = {
            "PATH": os.environ["PATH"],
            "EAPI": "8",
            "CATEGORY": "cat",
            "PF": "pkg-1",
            "SLOT": "0",
            "D": self.image + "/",
            "ED": self.image + "/",
            "T": os.path.join(self.tmpdir, "temp"),
            "WORKDIR": self.workdir,
            "PORTAGE_BUILDDIR": self.builddir,
            "PORTAGE_BIN_PATH": PORTAGE_BIN_PATH,
            "PORTAGE_PYM_PATH": PORTAGE_PYM_PATH,
            "FEATURES": features,
            "PORTAGE_RESTRICT": restrict,
            "MAKEOPTS": "-j1",
        }
        proc = subprocess.run(
            ["bash", os.path.join(PORTAGE_BIN_PATH, "estrip"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout.decode(errors="replace"))

    def has_debug_info(self, path):
        sections = subprocess.run(
            ["readelf", "-S", "-W", path], stdout=subprocess.PIPE, check=True
        ).stdout
        return b".debug_info" in sections

    def source_installed(self, name):
        return os.path.isfile(os.path.join(self.image, "usr/src/debug/cat/pkg-1", name))

    def testDostripExcludedUntouched(self):
        """An object excluded with dostrip -x must be left exactly as
        installed, even with FEATURES=installsources, or the signature of
        a kernel module is lost. Its sources are still installed
        (bug #799260)."""
        module = self.install_module("/lib/modules/6.1/extra/foo.ko")
        library = self.install_library("/usr/lib64/libfoo.so")
        with open(module, "rb") as f:
            module_contents = f.read()

        # As __dyn_instprep does for dostrip / and dostrip -x <module>.
        self.estrip("--queue", "/")
        self.estrip("--ignore", "/lib/modules/6.1/extra/foo.ko")
        self.estrip("--dequeue")

        with open(module, "rb") as f:
            self.assertEqual(f.read(), module_contents)
        self.assertTrue(self.source_installed("foo.c"))
        # The queued library is still stripped.
        self.assertFalse(self.has_debug_info(library))
        self.assertTrue(self.source_installed("bar.c"))

    def testRestrictStripUntouched(self):
        """With RESTRICT=strip, nothing is queued for stripping, so every
        object is left as installed, but its sources are installed."""
        module = self.install_module("/lib/modules/6.1/extra/foo.ko")
        library = self.install_library("/usr/lib64/libfoo.so")
        contents = {}
        for path in (module, library):
            with open(path, "rb") as f:
                contents[path] = f.read()

        # PORTAGE_DOSTRIP starts out empty with RESTRICT=strip.
        self.estrip("--dequeue", restrict="strip")

        for path, data in contents.items():
            with open(path, "rb") as f:
                self.assertEqual(f.read(), data, path)
        self.assertTrue(self.source_installed("foo.c"))
        self.assertTrue(self.source_installed("bar.c"))
