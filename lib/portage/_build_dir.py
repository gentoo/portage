# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import base64
import hashlib
import os.path
import subprocess

from portage.util import ensure_dirs

__all__ = ["get_secure_build_dir", "clean_secure_build_dir"]


def _get_secure_build_dir_path(identifier: str) -> str:
    id_hash = hashlib.blake2b(identifier.encode("utf-8")).digest()
    subdir = base64.b64encode(id_hash)[:6].decode()
    return f"/run/portage/{subdir}"


def get_secure_build_dir(real_build_dir: str) -> str:
    new_dir = _get_secure_build_dir_path(real_build_dir)
    # always unmount, in case the bound directory got removed
    clean_secure_build_dir(new_dir)
    ensure_dirs(new_dir)
    subprocess.run(["mount", "--bind", real_build_dir, new_dir])
    return new_dir


def clean_secure_build_dir(new_dir: str) -> None:
    if os.path.ismount(new_dir):
        subprocess.run(["umount", new_dir])
