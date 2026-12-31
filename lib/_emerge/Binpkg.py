# Copyright 1999-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import functools
import io
import logging
import os
import re
import shutil
import sys

import portage
from portage.eapi import eapi_exports_replace_vars
from portage.output import colorize, renderPath
from portage.util import ensure_dirs
from portage.util._async.AsyncTaskFuture import AsyncTaskFuture
from portage.util._dyn_libs.dyn_libs import check_dyn_libs_inconsistent

import _emerge.emergelog
from _emerge.BinpkgEnvExtractor import BinpkgEnvExtractor
from _emerge.BinpkgFetcher import BinpkgFetcher
from _emerge.BinpkgVerifier import BinpkgVerifier
from _emerge.CompositeTask import CompositeTask
from _emerge.EbuildBuildDir import EbuildBuildDir
from _emerge.EbuildMerge import EbuildMerge
from _emerge.EbuildPhase import EbuildPhase
from _emerge.SpawnProcess import SpawnProcess


class Binpkg(CompositeTask):
    __slots__ = (
        "find_blockers",
        "ldpath_mtimes",
        "logger",
        "opts",
        "pkg",
        "pkg_count",
        "prefetcher",
        "settings",
        "world_atom",
    ) + (
        "_bintree",
        "_build_dir",
        "_build_prefix",
        "_ebuild_path",
        "_fetched_pkg",
        "_image_dir",
        "_infloc",
        "_pkg_path",
        "_tree",
        "_verify",
        "_pkg_allocated_path",
    )

    def _writemsg_level(self, msg, level=0, noiselevel=0):
        self.scheduler.output(
            msg,
            level=level,
            noiselevel=noiselevel,
            log_path=self.settings.get("PORTAGE_LOG_FILE"),
        )

    def _start(self):
        pkg = self.pkg
        settings = self.settings
        settings.setcpv(pkg)
        self._tree = "bintree"
        self._bintree = self.pkg.root_config.trees[self._tree]
        self._verify = not self.opts.pretend
        self._pkg_allocated_path = None

        # Use realpath like doebuild_environment() does, since we assert
        # that this path is literally identical to PORTAGE_BUILDDIR.
        dir_path = os.path.join(
            os.path.realpath(settings["PORTAGE_TMPDIR"]),
            "portage",
            pkg.category,
            pkg.pf,
        )
        self._image_dir = os.path.join(dir_path, "image")
        self._infloc = os.path.join(dir_path, "build-info")
        self._ebuild_path = os.path.join(self._infloc, pkg.pf + ".ebuild")
        settings["EBUILD"] = self._ebuild_path
        portage.doebuild_environment(
            self._ebuild_path, "setup", settings=self.settings, db=self._bintree.dbapi
        )
        if dir_path != self.settings["PORTAGE_BUILDDIR"]:
            raise AssertionError(
                f"'{dir_path}' != '{self.settings['PORTAGE_BUILDDIR']}'"
            )
        self._build_dir = EbuildBuildDir(scheduler=self.scheduler, settings=settings)
        settings.configdict["pkg"]["EMERGE_FROM"] = "binary"
        settings.configdict["pkg"]["MERGE_TYPE"] = "binary"

        if eapi_exports_replace_vars(settings["EAPI"]):
            vardb = self.pkg.root_config.trees["vartree"].dbapi
            settings["REPLACING_VERSIONS"] = " ".join(
                {
                    portage.versions.cpv_getversion(x)
                    for x in vardb.match(self.pkg.slot_atom)
                    + vardb.match("=" + self.pkg.cpv)
                }
            )

        # The prefetcher has already completed or it
        # could be running now. If it's running now,
        # wait for it to complete since it holds
        # a lock on the file being fetched. The
        # portage.locks functions are only designed
        # to work between separate processes. Since
        # the lock is held by the current process,
        # use the scheduler and fetcher methods to
        # synchronize with the fetcher.
        prefetcher = self.prefetcher
        if prefetcher is not None and not prefetcher.isAlive():
            # Cancel it because it hasn't started yet.
            prefetcher.cancel()
            self.prefetcher = prefetcher = None
        if prefetcher is None:
            pass
        elif prefetcher.isAlive() and prefetcher.poll() is None:
            if not self.background:
                fetch_log = os.path.join(
                    _emerge.emergelog._emerge_log_dir, "emerge-fetch.log"
                )
                msg = (
                    "Fetching in the background:",
                    prefetcher.pkg_path,
                    "To view fetch progress, run in another terminal:",
                    f"tail -f {fetch_log}",
                )
                out = portage.output.EOutput()
                for l in msg:
                    out.einfo(l)

            self._current_task = prefetcher
            prefetcher.addExitListener(self._prefetch_exit)
            return

        self._prefetch_exit(prefetcher)

    def _prefetch_exit(self, prefetcher):
        if self._was_cancelled():
            self.wait()
            return

        if not (self.opts.pretend or self.opts.fetchonly):
            self._start_task(
                AsyncTaskFuture(future=self._build_dir.async_lock()),
                self._start_fetcher,
            )
        else:
            self._start_fetcher()

    def _start_fetcher(self, lock_task=None):
        if lock_task is not None:
            self._assert_current(lock_task)
            if lock_task.cancelled:
                self._default_final_exit(lock_task)
                return

            lock_task.future.result()
            # Initialize PORTAGE_LOG_FILE (clean_log won't work without it).
            portage.prepare_build_dirs(self.settings["ROOT"], self.settings, 1)
            # If necessary, discard old log so that we don't
            # append to it.
            self._build_dir.clean_log()

        pkg = self.pkg
        pkg_count = self.pkg_count
        fetcher = None

        if self.opts.getbinpkg and self._bintree.download_required(pkg.cpv):
            fetcher = BinpkgFetcher(
                background=self.background,
                logfile=self.settings.get("PORTAGE_LOG_FILE"),
                pkg=self.pkg,
                pretend=self.opts.pretend,
                scheduler=self.scheduler,
            )

            msg = f" --- ({pkg_count.curval} of {pkg_count.maxval}) Fetching Binary ({pkg.cpv}::{fetcher.pkg_path})"
            short_msg = (
                f"emerge: ({pkg_count.curval} of {pkg_count.maxval}) {pkg.cpv} Fetch"
            )
            self.logger.log(msg, short_msg=short_msg)

            # Allow the Scheduler's fetch queue to control the
            # number of concurrent fetchers.
            fetcher.addExitListener(self._fetcher_exit)
            self._task_queued(fetcher)
            self.scheduler.fetch.schedule(fetcher)
            return

        self._fetcher_exit(fetcher)

    def _fetcher_exit(self, fetcher):
        # The fetcher only has a returncode when
        # --getbinpkg is enabled.
        if fetcher is not None:
            self._fetched_pkg = fetcher.pkg_path
            self._pkg_allocated_path = fetcher.pkg_allocated_path
            if self._default_exit(fetcher) != os.EX_OK:
                self._async_unlock_builddir(returncode=self.returncode)
                return

        if self.opts.pretend:
            self._current_task = None
            self.returncode = os.EX_OK
            self.wait()
            return

        verifier = None
        if self._verify:
            if self._fetched_pkg:
                path = self._fetched_pkg
            else:
                path = self.pkg.root_config.trees["bintree"].getname(self.pkg.cpv)
            logfile = self.settings.get("PORTAGE_LOG_FILE")
            verifier = BinpkgVerifier(
                background=self.background,
                logfile=logfile,
                pkg=self.pkg,
                scheduler=self.scheduler,
                _pkg_path=path,
            )
            self._start_task(verifier, self._verifier_exit)
            return

        self._verifier_exit(verifier)

    def _verifier_exit(self, verifier):
        if verifier is not None and self._default_exit(verifier) != os.EX_OK:
            self._async_unlock_builddir(returncode=self.returncode)
            return

        pkg = self.pkg

        if self._fetched_pkg and self._bintree.get_local_repo_location(pkg.cpv):
            os.rename(self._fetched_pkg, self._pkg_allocated_path)
            pkg_path = self._pkg_allocated_path
        elif self._fetched_pkg:
            stdout_orig = sys.stdout
            stderr_orig = sys.stderr
            out = io.StringIO()
            try:
                sys.stdout = out
                sys.stderr = out

                inject_future = self._bintree.async_inject(
                    pkg.cpv,
                    current_pkg_path=self._fetched_pkg,
                    allocated_pkg_path=self._pkg_allocated_path,
                    loop=self.scheduler,
                )
            finally:
                sys.stdout = stdout_orig
                sys.stderr = stderr_orig

                output_value = out.getvalue()
                if output_value:
                    self.scheduler.output(
                        output_value,
                        log_path=self.settings.get("PORTAGE_LOG_FILE"),
                        background=self.background,
                    )

            self._start_task(AsyncTaskFuture(future=inject_future), self._inject_exit)
            return
        else:
            pkg_path = self.pkg.root_config.trees["bintree"].getname(self.pkg.cpv)

        self._binpkg_ready(pkg_path)

    def _inject_exit(self, inject_task):
        if self._default_exit(inject_task) != os.EX_OK:
            if not inject_task.cancelled:
                # The package was valid, so this is an unexpected failure
                # while moving it into place or updating the index.
                self.scheduler.output(
                    f"!!! Failed to inject binary package '{self._fetched_pkg}': "
                    f"{inject_task.future.exception()}\n",
                    log_path=self.settings.get("PORTAGE_LOG_FILE"),
                    background=self.background,
                )
            self._async_unlock_builddir(returncode=self.returncode)
            return

        injected_pkg = inject_task.future.result()
        if injected_pkg is None:
            self._async_unlock_builddir(returncode=1)
            return

        self._binpkg_ready(
            self._bintree.getname(
                injected_pkg,
                allocate_new=False,
            )
        )

    def _binpkg_ready(self, pkg_path):
        logger = self.logger
        pkg = self.pkg
        pkg_count = self.pkg_count

        # This gives bashrc users an opportunity to do various things
        # such as remove binary packages after they're installed.
        if pkg_path is not None:
            self.settings["PORTAGE_BINPKG_FILE"] = pkg_path
        self._pkg_path = pkg_path

        logfile = self.settings.get("PORTAGE_LOG_FILE")
        if logfile is not None and os.path.isfile(logfile):
            # Remove fetch log after successful fetch.
            try:
                os.unlink(logfile)
            except OSError:
                pass

        if self.opts.fetchonly:
            self._current_task = None
            self.returncode = os.EX_OK
            self.wait()
            return

        msg = f" === ({pkg_count.curval} of {pkg_count.maxval}) Merging Binary ({pkg.cpv}::{pkg_path})"
        short_msg = (
            f"emerge: ({pkg_count.curval} of {pkg_count.maxval}) {pkg.cpv} Merge Binary"
        )
        logger.log(msg, short_msg=short_msg)

        phase = "clean"
        settings = self.settings
        ebuild_phase = EbuildPhase(
            background=self.background,
            phase=phase,
            scheduler=self.scheduler,
            settings=settings,
        )

        self._start_task(ebuild_phase, self._clean_exit)

    def _clean_exit(self, clean_phase):
        if self._default_exit(clean_phase) != os.EX_OK:
            self._async_unlock_builddir(returncode=self.returncode)
            return

        self._start_task(
            AsyncTaskFuture(future=self._unpack_metadata(loop=self.scheduler)),
            self._unpack_metadata_exit,
        )

    async def _unpack_metadata(self, loop=None):
        dir_path = self.settings["PORTAGE_BUILDDIR"]

        infloc = self._infloc
        pkg = self.pkg
        pkg_path = self._pkg_path

        dir_mode = 0o755
        for mydir in (dir_path, self._image_dir, infloc):
            portage.util.ensure_dirs(
                mydir,
                uid=portage.data.portage_uid,
                gid=portage.data.portage_gid,
                mode=dir_mode,
            )

        # This initializes PORTAGE_LOG_FILE.
        portage.prepare_build_dirs(self.settings["ROOT"], self.settings, 1)
        self._writemsg_level(">>> Extracting info\n")

        await self._bintree.dbapi.unpack_metadata(
            self.settings, infloc, loop=self.scheduler
        )
        check_missing_metadata = ("CATEGORY", "PF")
        for k, v in zip(
            check_missing_metadata,
            self._bintree.dbapi.aux_get(self.pkg.cpv, check_missing_metadata),
        ):
            if v:
                continue
            elif k == "CATEGORY":
                v = pkg.category
            elif k == "PF":
                v = pkg.pf
            else:
                continue

            f = open(
                os.path.join(infloc, k),
                mode="w",
                encoding="utf-8",
                errors="backslashreplace",
            )
            try:
                f.write(v + "\n")
            finally:
                f.close()

        if pkg.iuse_runtime:
            use_file = os.path.join(infloc, "USE")
            try:
                with open(use_file, encoding="utf-8", errors="replace") as f:
                    built_use = f.read().split()
            except FileNotFoundError:
                built_use = []
            # Record the IUSE_RUNTIME flags that the dependencies were
            # resolved for, rather than those the package was built with.
            with open(use_file, mode="w", encoding="utf-8", errors="strict") as f:
                f.write(pkg.apply_runtime_use(built_use) + "\n")

        # report any user patches applied when binary was built
        user_patch_digests = os.path.join(infloc, "user_patch.digests")
        if os.path.exists(user_patch_digests):
            with open(user_patch_digests, "rb") as f:
                tokens = f.read().strip(b"\0").split(b"\0")
            hashes = tokens[0::2]
            basenames = tokens[1::2]
            hashes_ok = all(re.match(rb"^[0-9A-Fa-f]{64}$", h) for h in hashes)
            basenames_ok = all(re.match(rb"[^/]+\.(patch|diff)$", b) for b in basenames)
            count_ok = len(hashes) == len(basenames) == len(tokens) / 2

            out = portage.output.EOutput()
            if count_ok and hashes_ok and basenames_ok:
                digests = {
                    h.decode().lower(): os.fsdecode(f)
                    for h, f in zip(hashes, basenames)
                }

                horiz_term_bar = lambda: out.ebinfo(
                    colorize("PKG_BINARY_MERGE", (out.term_columns - 3) * "=")
                )
                min_digest = 8
                min_basename = 25
                max_basename = max(out.term_columns - min_digest - 6, min_basename)

                out.ebinfo("This binary package was built with user patches applied:")
                horiz_term_bar()
                for digest, basename in digests.items():
                    basename = renderPath(basename)
                    max_digest = max(out.term_columns - len(basename) - 6, min_digest)
                    basename = basename[:max_basename]
                    digest = digest[:max_digest]
                    out.ebinfo(
                        "%s%*s%s"
                        % (
                            basename,
                            out.term_columns - len(basename) - len(digest) - 4,
                            "",
                            digest,
                        )
                    )
                horiz_term_bar()

                if (
                    self.pkg not in self.settings._user_patches
                    or self.settings._user_patches[self.pkg] != pkg.user_patches
                ):
                    out.ewarn("")
                    out.ewarn(
                        "User patches in binary package different than configured for ebuild!!!"
                    )
                    out.ewarn("")
                out.ebinfo("")
            else:
                out.ewarn("")
                out.ewarn(
                    "This binary package has invalid user patch digest metadata!!!"
                )
                out.ewarn("")

        # Store the md5sum in the vdb.
        if pkg_path is not None:
            (md5sum,) = self._bintree.dbapi.aux_get(self.pkg.cpv, ["MD5"])
            if not md5sum:
                md5sum = portage.checksum.perform_md5(pkg_path)
            with open(
                os.path.join(infloc, "BINPKGMD5"),
                mode="w",
                encoding="utf-8",
                errors="strict",
            ) as f:
                f.write(f"{md5sum}\n")

        env_extractor = BinpkgEnvExtractor(
            background=self.background, scheduler=self.scheduler, settings=self.settings
        )
        env_extractor.start()
        await env_extractor.async_wait()
        if env_extractor.returncode != os.EX_OK:
            raise portage.exception.PortageException(
                f"failed to extract environment for {self.pkg.cpv}"
            )

    def _unpack_metadata_exit(self, unpack_metadata):
        if self._default_exit(unpack_metadata) != os.EX_OK:
            try:
                unpack_metadata.future.result()
            except Exception as e:
                self._writemsg_level(
                    colorize(
                        "BAD",
                        f"!!! Error extracting '{self._pkg_path}', {e}\n",
                    ),
                    noiselevel=-1,
                    level=logging.ERROR,
                )
            self._async_unlock_builddir(returncode=self.returncode)
            return

        setup_phase = EbuildPhase(
            background=self.background,
            phase="setup",
            scheduler=self.scheduler,
            settings=self.settings,
        )

        setup_phase.addExitListener(self._setup_exit)
        self._task_queued(setup_phase)
        self.scheduler.scheduleSetup(setup_phase)

    def _setup_exit(self, setup_phase):
        if self._default_exit(setup_phase) != os.EX_OK:
            self._async_unlock_builddir(returncode=self.returncode)
            return

        self._writemsg_level(f">>> Extracting {self.pkg.cpv}\n")
        self._start_task(
            AsyncTaskFuture(
                future=self._bintree.dbapi.unpack_contents(
                    self.settings, self._image_dir, loop=self.scheduler
                )
            ),
            self._unpack_contents_exit,
        )

    def _unpack_contents_exit(self, unpack_contents):
        if self._default_exit(unpack_contents) != os.EX_OK:
            try:
                unpack_contents.future.result()
            except Exception as e:
                self._writemsg_level(
                    colorize(
                        "BAD",
                        f"!!! Error extracting '{self._pkg_path}', {e}\n",
                    ),
                    noiselevel=-1,
                    level=logging.ERROR,
                )
            self._async_unlock_builddir(returncode=self.returncode)
            return

        # Before anything else, let's do an integrity check.
        (provides,) = self._bintree.dbapi.aux_get(self.pkg.cpv, ["PROVIDES"])
        if check_dyn_libs_inconsistent(self.settings["D"], provides):
            self._writemsg_level(
                colorize(
                    "BAD",
                    "!!! Error! Installing dynamic libraries (.so) with blank PROVIDES!",
                ),
                noiselevel=-1,
                level=logging.ERROR,
            )

        try:
            with open(
                os.path.join(self._infloc, "EPREFIX"),
                encoding="utf-8",
                errors="replace",
            ) as f:
                self._build_prefix = f.read().rstrip("\n")
        except OSError:
            self._build_prefix = ""

        if self._build_prefix == self.settings["EPREFIX"]:
            ensure_dirs(self.settings["ED"])
            self._current_task = None
            self.returncode = os.EX_OK
            self.wait()
            return

        env = self.settings.environ()
        env["PYTHONPATH"] = self.settings["PORTAGE_PYTHONPATH"]
        chpathtool = SpawnProcess(
            args=[
                portage._python_interpreter,
                os.path.join(self.settings["PORTAGE_BIN_PATH"], "chpathtool.py"),
                self.settings["D"],
                self._build_prefix,
                self.settings["EPREFIX"],
            ],
            background=self.background,
            env=env,
            scheduler=self.scheduler,
            logfile=self.settings.get("PORTAGE_LOG_FILE"),
        )
        self._writemsg_level(f">>> Adjusting Prefix to {self.settings['EPREFIX']}\n")
        self._start_task(chpathtool, self._chpathtool_exit)

    def _chpathtool_exit(self, chpathtool):
        if self._final_exit(chpathtool) != os.EX_OK:
            self._writemsg_level(
                f"!!! Error Adjusting Prefix to {self.settings['EPREFIX']}\n",
                noiselevel=-1,
                level=logging.ERROR,
            )
            self._async_unlock_builddir(returncode=self.returncode)
            return

        # We want to install in "our" prefix, not the binary one
        with open(
            os.path.join(self._infloc, "EPREFIX"),
            mode="w",
            encoding="utf-8",
            errors="strict",
        ) as f:
            f.write(self.settings["EPREFIX"] + "\n")

        # Move the files to the correct location for merge.
        image_tmp_dir = os.path.join(self.settings["PORTAGE_BUILDDIR"], "image_tmp")
        build_d = os.path.join(
            self.settings["D"], self._build_prefix.lstrip(os.sep)
        ).rstrip(os.sep)
        if not os.path.isdir(build_d):
            # Assume this is a virtual package or something.
            shutil.rmtree(self._image_dir)
            ensure_dirs(self.settings["ED"])
        else:
            os.rename(build_d, image_tmp_dir)
            if build_d != self._image_dir:
                shutil.rmtree(self._image_dir)
            ensure_dirs(os.path.dirname(self.settings["ED"].rstrip(os.sep)))
            os.rename(image_tmp_dir, self.settings["ED"])

        self.wait()

    def _async_unlock_builddir(self, returncode=None):
        """
        Release the lock asynchronously, and if a returncode parameter
        is given then set self.returncode and notify exit listeners.
        """
        if self.opts.pretend or self.opts.fetchonly:
            if returncode is not None:
                self.returncode = returncode
                self._async_wait()
            return
        if returncode is not None:
            # The returncode will be set after unlock is complete.
            self.returncode = None
        portage.elog.elog_process(self.pkg.cpv, self.settings)
        self._start_task(
            AsyncTaskFuture(future=self._build_dir.async_unlock()),
            functools.partial(self._unlock_builddir_exit, returncode=returncode),
        )

    def _unlock_builddir_exit(self, unlock_task, returncode=None):
        self._assert_current(unlock_task)
        if unlock_task.cancelled and returncode is not None:
            self._default_final_exit(unlock_task)
            return

        # Normally, async_unlock should not raise an exception here.
        unlock_task.future.cancelled() or unlock_task.future.result()
        if returncode is not None:
            self.returncode = returncode
            self._async_wait()

    def create_install_task(self):
        task = EbuildMerge(
            exit_hook=self._install_exit,
            find_blockers=self.find_blockers,
            ldpath_mtimes=self.ldpath_mtimes,
            logger=self.logger,
            pkg=self.pkg,
            pkg_count=self.pkg_count,
            pkg_path=self._pkg_path,
            scheduler=self.scheduler,
            settings=self.settings,
            tree=self._tree,
            world_atom=self.world_atom,
        )
        return task

    def _install_exit(self, task):
        """
        @returns: Future, result is the returncode from an
                EbuildBuildDir.async_unlock() task
        """
        self.settings.pop("PORTAGE_BINPKG_FILE", None)
        if (
            task.returncode == os.EX_OK
            and "binpkg-logs" not in self.settings.features
            and self.settings.get("PORTAGE_LOG_FILE")
        ):
            try:
                os.unlink(self.settings["PORTAGE_LOG_FILE"])
            except OSError:
                pass
        self._async_unlock_builddir()
        if self._current_task is None:
            result = self.scheduler.create_future()
            self.scheduler.call_soon(result.set_result, os.EX_OK)
        else:
            result = self._current_task.async_wait()
        return result
