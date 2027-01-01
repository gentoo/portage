# Copyright 1999-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import functools
import gc
import gzip
import io
import logging
import os
import signal
import sys
import tempfile
import textwrap
import time
import weakref
import zlib
from collections import deque

import portage
from portage import installation
from portage.cache.mappings import slot_dict_class
from portage.elog.messages import eerror
from portage.output import colorize, create_color_func, red

bad = create_color_func("BAD")
from portage._sets import SETPREFIX
from portage._sets.base import InternalPackageSet
from portage.package.ebuild.digestcheck import digestcheck
from portage.package.ebuild.digestgen import digestgen
from portage.package.ebuild.doebuild import _check_temp_dir, _prepare_self_update
from portage.package.ebuild.prepare_build_dirs import prepare_build_dirs
from portage.util import ensure_dirs, writemsg, writemsg_level, writemsg_stdout
from portage.util._async.SchedulerInterface import SchedulerInterface
from portage.util.cgroup import DEFAULT_CGROUP_ROOT, CgroupManager
from portage.util.futures import asyncio
from portage.util.futures.iter_completed import async_iter_completed
from portage.util.human_readable import bytes_to_human
from portage.util.path import first_existing
from portage.util.SlotObject import SlotObject

import _emerge
from _emerge._find_deep_system_runtime_deps import _find_deep_system_runtime_deps
from _emerge._flush_elog_mod_echo import _flush_elog_mod_echo
from _emerge._observability import (
    ObservabilityMonitor,
    format_resources,
    freeze_resources,
)
from _emerge.BinpkgFetcher import BinpkgFetcher
from _emerge.BinpkgPrefetcher import BinpkgPrefetcher
from _emerge.BinpkgVerifier import BinpkgVerifier
from _emerge.Blocker import Blocker
from _emerge.BlockerDB import BlockerDB
from _emerge.clear_caches import clear_caches
from _emerge.create_depgraph_params import create_depgraph_params
from _emerge.create_world_atom import create_world_atom
from _emerge.DepPrioritySatisfiedRange import DepPrioritySatisfiedRange
from _emerge.depgraph import depgraph, resume_depgraph
from _emerge.DepPriority import DepPriority
from _emerge.EbuildBuildDir import EbuildBuildDir
from _emerge.EbuildFetcher import EbuildFetcher
from _emerge.EbuildPhase import EbuildPhase
from _emerge.emergelog import emergelog
from _emerge.FakeVartree import FakeVartree, fake_vartree_options
from _emerge.getloadavg import getloadavg
from _emerge.JobStatusDisplay import JobStatusDisplay
from _emerge.MergeListItem import MergeListItem
from _emerge.Package import Package
from _emerge.PackageMerge import PackageMerge
from _emerge.PollScheduler import PollScheduler
from _emerge.SequentialTaskQueue import SequentialTaskQueue

# enums
FAILURE = 1


class Scheduler(PollScheduler):
    # max time between loadavg and tmpdir statvfs checks (seconds)
    _loadavg_latency = 30

    # max time between display status updates (seconds)
    _max_display_latency = 3

    _opts_ignore_blockers = frozenset(
        ["--buildpkgonly", "--fetchonly", "--fetch-all-uri", "--nodeps", "--pretend"]
    )

    _opts_no_background = frozenset(["--pretend", "--fetchonly", "--fetch-all-uri"])

    _opts_no_self_update = frozenset(
        ["--buildpkgonly", "--fetchonly", "--fetch-all-uri", "--pretend"]
    )

    class _iface_class(SchedulerInterface):
        __slots__ = ("fetch", "notifyPhase", "scheduleSetup", "scheduleUnpack")

    class _fetch_iface_class(SlotObject):
        __slots__ = ("log_file", "schedule")

    _task_queues_class = slot_dict_class(
        ("merge", "jobs", "ebuild_locks", "fetch", "unpack"), prefix=""
    )

    class _build_opts_class(SlotObject):
        __slots__ = (
            "buildpkg",
            "buildpkg_exclude",
            "fetch_all_uri",
            "fetchonly",
            "pretend",
        )

    class _binpkg_opts_class(SlotObject):
        __slots__ = ("fetchonly", "getbinpkg", "pretend")

    class _pkg_count_class(SlotObject):
        __slots__ = ("curval", "maxval")

    class _emerge_log_class(SlotObject):
        __slots__ = ("xterm_titles",)

        def log(self, *pargs, **kwargs):
            if not self.xterm_titles:
                # Avoid interference with the scheduler's status display.
                kwargs.pop("short_msg", None)
            emergelog(self.xterm_titles, *pargs, **kwargs)

    class _failed_pkg(SlotObject):
        __slots__ = (
            "build_dir",
            "build_log",
            "pkg",
            "postinst_failure",
            "replaced_unmerge_failure",
            "returncode",
        )

    class _pretend_result(SlotObject):
        __slots__ = (
            "build_dir",
            "build_log",
            "index",
            "msgs",
            "output",
            "pkg",
            "returncode",
        )

    class _ConfigPool:
        """Interface for a task to temporarily allocate a config
        instance from a pool. This allows a task to be constructed
        long before the config instance actually becomes needed, like
        when prefetchers are constructed for the whole merge list."""

        __slots__ = ("_allocate", "_deallocate", "_root")

        def __init__(self, root, allocate, deallocate):
            self._root = root
            self._allocate = allocate
            self._deallocate = deallocate

        def allocate(self):
            return self._allocate(self._root)

        def deallocate(self, settings):
            self._deallocate(settings)

    class _unknown_internal_error(portage.exception.PortageException):
        """
        Used internally to terminate scheduling. The specific reason for
        the failure should have been dumped to stderr.
        """

        def __init__(self, value=""):
            portage.exception.PortageException.__init__(self, value)

    def __init__(
        self,
        settings,
        trees,
        mtimedb,
        myopts,
        spinner,
        favorites=None,
        graph_config=None,
    ):
        PollScheduler.__init__(self, main=True)

        self.settings = settings
        self.target_root = settings["EROOT"]
        self.trees = trees
        self.myopts = myopts
        self._spinner = spinner
        self._mtimedb = mtimedb
        self._favorites = favorites
        self._args_set = InternalPackageSet(favorites, allow_repo=True)
        self._build_opts = self._build_opts_class()

        for k in self._build_opts.__slots__:
            setattr(self._build_opts, k, myopts.get("--" + k.replace("_", "-")))
        self._build_opts.buildpkg_exclude = InternalPackageSet(
            initial_atoms=" ".join(myopts.get("--buildpkg-exclude", [])).split(),
            allow_wildcard=True,
            allow_repo=True,
        )
        if "mirror" in self.settings.features:
            self._build_opts.fetch_all_uri = True

        self._binpkg_opts = self._binpkg_opts_class()
        for k in self._binpkg_opts.__slots__:
            setattr(self._binpkg_opts, k, "--" + k.replace("_", "-") in myopts)

        self.curval = 0
        self._logger = self._emerge_log_class()
        self._task_queues = self._task_queues_class()
        for k in self._task_queues.allowed_keys:
            setattr(self._task_queues, k, SequentialTaskQueue())

        # Holds merges that will wait to be executed when no builds are
        # executing. This is useful for system packages since dependencies
        # on system packages are frequently unspecified. For example, see
        # bug #256616.
        self._merge_wait_queue = deque()
        # Holds merges that have been transfered from the merge_wait_queue to
        # the actual merge queue. They are removed from this list upon
        # completion. Other packages can start building only when this list is
        # empty.
        self._merge_wait_scheduled = []

        self._flush_merge_wait_queue = False

        # Holds system packages and their deep runtime dependencies. Before
        # being merged, these packages go to merge_wait_queue, to be merged
        # when no other packages are building.
        self._deep_system_deps = set()
        # Packages that are part of a dependency cycle.
        self._cyclic_nodes = set()

        # Holds packages to merge which will satisfy currently unsatisfied
        # deep runtime dependencies of system packages. If this is not empty
        # then no parallel builds will be spawned until it is empty. This
        # minimizes the possibility that a build will fail due to the system
        # being in a fragile state. For example, see bug #259954.
        self._unsatisfied_system_deps = set()

        self._buildpkgonly_bdeps = None

        self._status_display = JobStatusDisplay(
            xterm_titles=("notitles" not in settings.features)
        )
        self._observability = ObservabilityMonitor(self)
        self._cgroup = None
        if "cgroup" in settings.features:
            cg = CgroupManager(settings.get("PORTAGE_CGROUP_ROOT", DEFAULT_CGROUP_ROOT))
            if cg.setup():
                self._cgroup = cg
                settings.unlock()
                settings["PORTAGE_CGROUP_ROOT"] = cg.emerge_root
                settings.backup_changes("PORTAGE_CGROUP_ROOT")
                settings.lock()
        self._max_load = myopts.get("--load-average")
        max_jobs = myopts.get("--jobs", 1)
        self._set_max_jobs(max_jobs)
        self._running_root = trees[trees._running_eroot]["root_config"]
        self._merge_wait_scope = myopts.get("--merge-wait-scope", "deep")
        self._jobs_tmpdir_require_free_gb = myopts.get("--jobs-tmpdir-require-free-gb")
        if self._jobs_tmpdir_require_free_gb is None:
            # dev-lang/rust-1.77.1: ~16 GiB
            # www-client/chromium-126.0.6478.57: ~18 GiB
            self._jobs_tmpdir_require_free_gb = 18
        self.edebug = 0
        if settings.get("PORTAGE_DEBUG", "") == "1":
            self.edebug = 1
        self.pkgsettings = {}
        self._config_pool = {}
        for root in self.trees:
            self._config_pool[root] = []

        features = self.settings.features
        self._jobserver_fd = None
        self._jobserver_has_implicit_token = False
        self._jobserver_tokens = {}

        self._fetch_log = os.path.join(
            _emerge.emergelog._emerge_log_dir, "emerge-fetch.log"
        )
        fetch_iface = self._fetch_iface_class(
            log_file=self._fetch_log, schedule=self._schedule_fetch
        )
        self._sched_iface = self._iface_class(
            self._event_loop,
            is_background=self._is_background,
            fetch=fetch_iface,
            scheduleSetup=self._schedule_setup,
            scheduleUnpack=self._schedule_unpack,
            notifyPhase=self._observability_phase,
        )

        self._prefetchers = weakref.WeakValueDictionary()
        self._pkg_queue = []
        self._jobs = 0
        # Running jobs that build from source. Binary package jobs
        # don't count, since merge-wait exists to protect builds.
        self._source_jobs = 0
        self._running_tasks = {}
        self._job_tokens = {}
        self._completed_tasks = set()
        self._main_exit = None
        self._main_loadavg_handle = None
        self._schedule_merge_wakeup_task = None

        self._failed_pkgs = []
        self._failed_pkgs_all = []
        self._failed_pkgs_die_msgs = []
        self._post_mod_echo_msgs = []
        # Transient --cycle-break builds whose final build has not been
        # merged yet.
        self._pending_rebuilds = {}
        self._parallel_fetch = False
        self._fetch_log_announced = False
        self._init_graph(graph_config)
        merge_count = len(
            [
                x
                for x in self._mergelist
                if isinstance(x, Package) and x.operation == "merge"
            ]
        )
        self._pkg_count = self._pkg_count_class(curval=0, maxval=merge_count)
        self._status_display.maxval = self._pkg_count.maxval

        # The load average takes some time to respond when new
        # jobs are added, so we need to limit the rate of adding
        # new jobs.
        self._job_delay_max = 5
        self._previous_job_start_time = None
        self._job_delay_timeout_id = None

        # The load average takes some time to respond when after
        # a SIGSTOP/SIGCONT cycle, so delay scheduling for some
        # time after SIGCONT is received.
        self._sigcont_delay = 5
        self._sigcont_time = None

        # This is used to memoize the _choose_pkg() result when
        # no packages can be chosen until one of the existing
        # jobs completes.
        self._choose_pkg_return_early = False

        if "parallel-fetch" in features and not (
            "--pretend" in self.myopts
            or "--fetch-all-uri" in self.myopts
            or "--fetchonly" in self.myopts
        ):
            if "distlocks" not in features:
                portage.writemsg(red("!!!") + "\n", noiselevel=-1)
                portage.writemsg(
                    red("!!!")
                    + " parallel-fetching "
                    + "requires the distlocks feature enabled"
                    + "\n",
                    noiselevel=-1,
                )
                portage.writemsg(
                    red("!!!")
                    + " you have it disabled, "
                    + "thus parallel-fetching is being disabled"
                    + "\n",
                    noiselevel=-1,
                )
                portage.writemsg(red("!!!") + "\n", noiselevel=-1)
            elif merge_count > 1:
                self._parallel_fetch = True

        if self._parallel_fetch:
            # clear out existing fetch log if it exists
            try:
                open(self._fetch_log, "w").close()
            except OSError:
                pass

    def _handle_self_update(self):
        if installation.TYPE != installation.TYPES.SYSTEM:
            return os.EX_OK

        if any(self.myopts.get(opt) is True for opt in self._opts_no_self_update):
            return os.EX_OK

        for x in self._mergelist:
            if not isinstance(x, Package):
                continue
            if x.operation != "merge":
                continue
            if x.root != self._running_root.root:
                continue
            if not portage.dep.match_from_list(portage.const.PORTAGE_PACKAGE_ATOM, [x]):
                continue
            rval = _check_temp_dir(self.settings)
            if rval != os.EX_OK:
                return rval
            _prepare_self_update(self.settings)
            break

        return os.EX_OK

    def _terminate_tasks(self):
        self._status_display.quiet = True
        for task in list(self._running_tasks.values()):
            if task.isAlive():
                # This task should keep the main loop running until
                # it has had an opportunity to clean up after itself.
                # Rely on its exit hook to remove it from
                # self._running_tasks when it has finished cleaning up.
                task.cancel()
            else:
                # This task has been waiting to be started in one of
                # self._task_queues which are all cleared below. It
                # will never be started, so purged it from
                # self._running_tasks so that it won't keep the main
                # loop running.
                self._release_job_token(id(task))
                del self._running_tasks[id(task)]

        for q in self._task_queues.values():
            q.clear()

    def _observability_phase(self, cpv, phase, root):
        """Record that the given package has entered the named ebuild phase.

        Invoked by EbuildPhase via the scheduler interface's notifyPhase
        callback so the observability snapshot reflects the live phase.
        """
        self._observability.note_phase(cpv, phase, root)

    def _cgroup_finish(self, build, action="build", record=True):
        """Log the final cgroup resource summary for a build or merge and remove it."""
        if self._cgroup is None:
            return
        cpv = build.pkg.cpv
        root = build.pkg.root
        # The only read of these counters: the cgroup goes away below, and
        # what the monitor keeps is what the merge goes on reporting. Log
        # exactly that, rendered the way "emerge --status" renders it.
        stats = self._cgroup.read_stats(cpv)
        resources = (
            self._observability.note_build_resources(cpv, stats, root)
            if record
            else freeze_resources(stats)
        )
        elapsed = self._observability.build_elapsed(cpv, root) if record else None
        rendered = format_resources(resources, elapsed)
        if rendered:
            msg = f"=== Resource usage for {action} of {cpv}: {rendered}"
            log_path = build.settings.get("PORTAGE_LOG_FILE")
            if log_path is not None and not os.path.exists(log_path):
                # Removed with $T by the post-merge clean. output() would
                # write to stdout instead, even in background mode.
                log_path = None
            self._sched_iface.output(f"{msg}\n", log_path=log_path)
            self._logger.log(f" {msg}")
            # Echo it past the status display only for -vv, since plain -v
            # is common in EMERGE_DEFAULT_OPTS.
            if self._background and self.myopts.get("--verbose", 0) >= 2:
                self._status_display.displayMessage(msg, raw=True)
        self._cgroup.destroy(cpv)

    def _init_graph(self, graph_config):
        """
        Initialization structures used for dependency calculations
        involving currently installed packages.
        """
        self._set_graph_config(graph_config)
        self._blocker_db = {}
        fake_vartree_kwargs = fake_vartree_options(self.myopts)
        for root in self.trees:
            if graph_config is None:
                fake_vartree = FakeVartree(
                    self.trees[root]["root_config"],
                    pkg_cache=self._pkg_cache,
                    **fake_vartree_kwargs,
                )
                fake_vartree.sync()
            else:
                fake_vartree = graph_config.trees[root]["vartree"]

            if not any(
                self.myopts.get(opt) is True for opt in self._opts_ignore_blockers
            ):
                # findInstalledBlockers() runs from inside the event loop,
                # where the lazy apply cannot run (bug 982753). When blockers
                # are ignored, the only BlockerDB caller left is
                # discardBlocker(), which drops the instances it touches.
                fake_vartree.apply_dynamic_deps(
                    self.myopts, notice=self._dynamic_deps_notice
                )

            self._blocker_db[root] = BlockerDB(fake_vartree)

    def _dynamic_deps_notice(self):
        if "--quiet" not in self.myopts:
            writemsg_stdout(">>> Applying dynamic dependencies...\n")

    def _destroy_graph(self):
        """
        Use this to free memory at the beginning of _calc_resume_list().
        After _calc_resume_list(), the _init_graph() method
        must to be called in order to re-generate the structures that
        this method destroys.
        """
        self._blocker_db = None
        self._set_graph_config(None)
        gc.collect()

    def _set_max_jobs(self, max_jobs):
        self._max_jobs = max_jobs
        self._task_queues.jobs.max_jobs = max_jobs
        if "parallel-install" in self.settings.features:
            self._task_queues.merge.max_jobs = max_jobs

    def _background_mode(self):
        """
        Check if background mode is enabled and adjust states as necessary.

        @rtype: bool
        @return: True if background mode is enabled, False otherwise.
        """
        parallel_jobs = self._max_jobs is True or self._max_jobs > 1
        quiet = "--quiet" in self.myopts or self.myopts.get("--quiet-build") == "y"
        background = (parallel_jobs or quiet) and not bool(
            self._opts_no_background.intersection(self.myopts)
        )

        if background:
            interactive_tasks = self._get_interactive_tasks()
            if interactive_tasks:
                background = False
                writemsg_level(
                    ">>> Sending package output to stdio due "
                    + "to interactive package(s):\n",
                    level=logging.INFO,
                    noiselevel=-1,
                )
                msg = [""]
                for pkg in interactive_tasks:
                    pkg_str = "  " + colorize("INFORM", str(pkg.cpv))
                    if pkg.root_config.settings["ROOT"] != "/":
                        pkg_str += " for " + pkg.root
                    msg.append(pkg_str)
                msg.append("")
                writemsg_level(
                    "".join(f"{l}\n" for l in msg),
                    level=logging.INFO,
                    noiselevel=-1,
                )
                if parallel_jobs:
                    self._set_max_jobs(1)
                    writemsg_level(
                        ">>> Setting --jobs=1 due "
                        + "to the above interactive package(s)\n",
                        level=logging.INFO,
                        noiselevel=-1,
                    )
                    writemsg_level(
                        ">>> In order to temporarily mask "
                        + "interactive updates, you may\n"
                        + ">>> specify --accept-properties=-interactive\n",
                        level=logging.INFO,
                        noiselevel=-1,
                    )
            elif len(self._mergelist) <= 1 and not quiet:
                self._set_max_jobs(1)
                background = False

        self._status_display.quiet = not background or (
            "--quiet" in self.myopts and "--verbose" not in self.myopts
        )

        self._logger.xterm_titles = (
            "notitles" not in self.settings.features and self._status_display.quiet
        )

        return background

    def _get_interactive_tasks(self):
        interactive_tasks = []
        for task in self._mergelist:
            if not (isinstance(task, Package) and task.operation == "merge"):
                continue
            if "interactive" in task.properties:
                interactive_tasks.append(task)
        return interactive_tasks

    def _set_graph_config(self, graph_config):
        if graph_config is None:
            self._graph_config = None
            self._pkg_cache = {}
            self._digraph = None
            self._mergelist = []
            self._world_atoms = None
            self._deep_system_deps.clear()
            self._cyclic_nodes.clear()
            self._buildpkgonly_bdeps = None
            return

        self._graph_config = graph_config
        self._pkg_cache = graph_config.pkg_cache
        self._digraph = graph_config.graph
        self._mergelist = graph_config.mergelist
        self._buildpkgonly_bdeps = graph_config.buildpkgonly_bdeps

        # Generate world atoms while the event loop is not running,
        # since otherwise portdbapi match calls in the create_world_atom
        # function could trigger event loop recursion.
        self._world_atoms = {}
        for pkg in self._mergelist:
            if getattr(pkg, "operation", None) != "merge":
                continue
            if pkg.cycle_use_changes:
                continue
            atom = create_world_atom(
                pkg, self._args_set, pkg.root_config, before_install=True
            )
            if atom is not None:
                self._world_atoms[pkg] = atom

        if "--nodeps" in self.myopts or (
            self._max_jobs is not True and self._max_jobs < 2
        ):
            # save some memory
            self._digraph = None
            graph_config.graph = None
            graph_config.pkg_cache.clear()
            self._deep_system_deps.clear()
            for pkg in self._mergelist:
                self._pkg_cache[pkg] = pkg
            return

        self._find_system_deps()
        self._prune_digraph()
        self._find_cyclic_nodes()
        self._prevent_builddir_collisions()
        if "--debug" in self.myopts:
            writemsg("\nscheduler digraph:\n\n", noiselevel=-1)
            self._digraph.debug_print()
            writemsg("\n", noiselevel=-1)

    def _find_system_deps(self):
        """
        Find system packages and their deep runtime dependencies. Before being
        merged, these packages go to merge_wait_queue, to be merged when no
        other packages are building.
        NOTE: This can only find deep system deps if the system set has been
        added to the graph and traversed deeply (the depgraph "complete"
        parameter will do this, triggered by emerge --complete-graph option).
        """
        params = create_depgraph_params(self.myopts, None)
        if not params["implicit_system_deps"]:
            return

        # A partially merged package can only break a running job if the job
        # executes it or builds against it. Jobs execute what is installed in
        # the running root, and source builds also build against their
        # SYSROOT. Packages merged into any other ROOT are invisible to the
        # running jobs, so they need not wait.
        roots = {self._running_root.root}
        for pkg in self._mergelist:
            if isinstance(pkg, Package) and pkg.operation == "merge" and not pkg.built:
                roots.add(pkg.root_config.settings["ESYSROOT"])

        deep_system_deps = self._deep_system_deps
        deep_system_deps.clear()
        deep_system_deps.update(
            _find_deep_system_runtime_deps(
                self._digraph, scope=self._merge_wait_scope, roots=roots
            )
        )
        deep_system_deps.difference_update(
            [pkg for pkg in deep_system_deps if pkg.operation != "merge"]
        )

    def _prune_digraph(self):
        """
        Prune any root nodes that are irrelevant.
        """

        graph = self._digraph
        completed_tasks = self._completed_tasks
        removed_nodes = set()
        while True:
            for node in graph.root_nodes():
                if (
                    not isinstance(node, Package)
                    or (node.installed and node.operation == "nomerge")
                    or node.onlydeps
                    or node in completed_tasks
                ):
                    removed_nodes.add(node)
            if removed_nodes:
                graph.difference_update(removed_nodes)
            if not removed_nodes:
                break
            removed_nodes.clear()

    def _find_cyclic_nodes(self):
        """
        Find the packages that are part of a dependency cycle. Within a
        cycle, post-merge dependencies do not have to delay a build,
        since the merge order has already decided to ignore them, and
        waiting for them serializes builds that could run in parallel
        (bug 452172).
        """
        self._cyclic_nodes.clear()
        if self._digraph is None:
            return
        for component in self._digraph.strongly_connected_components(
            ignore_priority=DepPrioritySatisfiedRange.ignore_soft
        ):
            if len(component) > 1:
                self._cyclic_nodes.update(component)

    def _prevent_builddir_collisions(self):
        """
        When building stages, sometimes the same exact cpv needs to be merged
        to both $ROOTs. Add edges to the digraph in order to avoid collisions
        in the builddir. Currently, normal file locks would be inappropriate
        for this purpose since emerge holds all of it's build dir locks from
        the main process.
        """
        cpv_map = {}
        for pkg in self._mergelist:
            if not isinstance(pkg, Package):
                # a satisfied blocker
                continue
            if pkg.installed:
                continue
            if pkg.cpv not in cpv_map:
                cpv_map[pkg.cpv] = [pkg]
                continue
            for earlier_pkg in cpv_map[pkg.cpv]:
                self._digraph.add(
                    earlier_pkg, pkg, priority=DepPriority(buildtime=True)
                )
            cpv_map[pkg.cpv].append(pkg)

    class _pkg_failure(portage.exception.PortageException):
        """
        An instance of this class is raised by unmerge() when
        an uninstallation fails.
        """

        status = 1

        def __init__(self, *pargs):
            portage.exception.PortageException.__init__(self, pargs)
            if pargs:
                self.status = pargs[0]

    def _schedule_fetch(self, fetcher, force_queue=False):
        """
        Schedule a fetcher, in order to control the number of concurrent
        fetchers. If self._max_jobs is greater than 1 then the fetch
        queue is bypassed and the fetcher is started immediately,
        otherwise it is added to the front of the parallel-fetch queue.
        NOTE: The parallel-fetch queue is currently used to serialize
        access to the parallel-fetch log, so changes in the log handling
        would be required before it would be possible to enable
        concurrent fetching within the parallel-fetch queue.
        """
        if self._max_jobs > 1 and not force_queue:
            fetcher.start()
        else:
            self._task_queues.fetch.addFront(fetcher)

    def _schedule_setup(self, setup_phase):
        """
        Schedule a setup phase on the merge or ebuild_locks queue, in
        order to serialize unsandboxed access to the live filesystem.
        A setup phase that runs no ebuild code is started right away.
        """
        if not setup_phase._phase_runs_code():
            setup_phase.start()
        elif (
            self._task_queues.merge.max_jobs > 1
            and "ebuild-locks" in self.settings.features
        ):
            # Use a separate queue for ebuild-locks when the merge
            # queue allows more than 1 job (due to parallel-install),
            # since the portage.locks module does not behave as desired
            # if we try to lock the same file multiple times
            # concurrently from the same process.
            self._task_queues.ebuild_locks.add(setup_phase)
        else:
            self._task_queues.merge.add(setup_phase)
        self._schedule()

    def _schedule_unpack(self, unpack_phase):
        """
        Schedule an unpack phase on the unpack queue, in order
        to serialize $DISTDIR access for live ebuilds.
        """
        self._task_queues.unpack.add(unpack_phase)

    def _find_blockers(self, new_pkg):
        """
        Returns a callable.
        """

        def get_blockers():
            return self._find_blockers_impl(new_pkg)

        return get_blockers

    def _find_blockers_impl(self, new_pkg):
        if any(self.myopts.get(opt) is True for opt in self._opts_ignore_blockers):
            return None

        blocker_db = self._blocker_db[new_pkg.root]

        blocked_pkgs = []
        for blocking_pkg in blocker_db.findInstalledBlockers(new_pkg):
            if new_pkg.slot_atom == blocking_pkg.slot_atom:
                continue
            if new_pkg.cpv == blocking_pkg.cpv:
                continue
            blocked_pkgs.append(blocking_pkg)

        return blocked_pkgs

    def _generate_digests(self):
        """
        Generate digests if necessary for --digests or FEATURES=digest.
        In order to avoid interference, this must done before parallel
        tasks are started.
        """

        digest = "--digest" in self.myopts
        if not digest:
            for pkgsettings in self.pkgsettings.values():
                if pkgsettings.mycpv is not None:
                    # ensure that we are using global features
                    # settings rather than those from package.env
                    pkgsettings.reset()
                if "digest" in pkgsettings.features:
                    digest = True
                    break

        if not digest:
            return os.EX_OK

        for x in self._mergelist:
            if (
                not isinstance(x, Package)
                or x.type_name != "ebuild"
                or x.operation != "merge"
            ):
                continue
            pkgsettings = self.pkgsettings[x.root]
            if pkgsettings.mycpv is not None:
                # ensure that we are using global features
                # settings rather than those from package.env
                pkgsettings.reset()
            if "--digest" not in self.myopts and "digest" not in pkgsettings.features:
                continue
            portdb = x.root_config.trees["porttree"].dbapi
            ebuild_path = portdb.findname(x.cpv, myrepo=x.repo)
            if ebuild_path is None:
                raise AssertionError(f"ebuild not found for '{x.cpv}'")
            pkgsettings["O"] = os.path.dirname(ebuild_path)
            if not digestgen(mysettings=pkgsettings, myportdb=portdb):
                writemsg_level(
                    f"!!! Unable to generate manifest for '{x.cpv}'.\n",
                    level=logging.ERROR,
                    noiselevel=-1,
                )
                return FAILURE

        return os.EX_OK

    def _check_manifests(self):
        # Verify all the manifests now so that the user is notified of failure
        # as soon as possible.
        if (
            "strict" not in self.settings.features
            or "--fetchonly" in self.myopts
            or "--fetch-all-uri" in self.myopts
        ):
            return os.EX_OK

        shown_verifying_msg = False
        quiet_settings = {}
        for myroot, pkgsettings in self.pkgsettings.items():
            quiet_config = portage.config(clone=pkgsettings)
            quiet_config["PORTAGE_QUIET"] = "1"
            quiet_config.backup_changes("PORTAGE_QUIET")
            quiet_settings[myroot] = quiet_config
            del quiet_config

        failures = 0

        for x in self._mergelist:
            if not isinstance(x, Package) or x.type_name != "ebuild":
                continue

            if x.operation == "uninstall":
                continue

            if not shown_verifying_msg:
                shown_verifying_msg = True
                self._status_msg("Verifying ebuild manifests")

            root_config = x.root_config
            portdb = root_config.trees["porttree"].dbapi
            quiet_config = quiet_settings[root_config.root]
            ebuild_path = portdb.findname(x.cpv, myrepo=x.repo)
            if ebuild_path is None:
                raise AssertionError(f"ebuild not found for '{x.cpv}'")
            quiet_config["O"] = os.path.dirname(ebuild_path)
            if not digestcheck([], quiet_config, strict=True):
                failures |= 1

        if failures:
            return FAILURE
        return os.EX_OK

    def _add_prefetchers(self):
        if not self._parallel_fetch:
            return

        if self._parallel_fetch:
            prefetchers = self._prefetchers

            for pkg in self._mergelist:
                # mergelist can contain solved Blocker instances
                if not isinstance(pkg, Package) or pkg.operation == "uninstall":
                    continue
                prefetcher = self._create_prefetcher(pkg)
                if prefetcher is not None:
                    # This will start the first prefetcher immediately, so that
                    # self._task() won't discard it. This avoids a case where
                    # the first prefetcher is discarded, causing the second
                    # prefetcher to occupy the fetch queue before the first
                    # fetcher has an opportunity to execute.
                    prefetchers[pkg] = prefetcher
                    self._task_queues.fetch.add(prefetcher)

    def _create_prefetcher(self, pkg):
        """
        @return: a prefetcher, or None if not applicable
        """
        prefetcher = None

        if not isinstance(pkg, Package):
            pass

        elif pkg.type_name == "ebuild":
            prefetcher = EbuildFetcher(
                background=True,
                config_pool=self._ConfigPool(
                    pkg.root, self._allocate_config, self._deallocate_config
                ),
                fetchonly=1,
                fetchall=self._build_opts.fetch_all_uri,
                logfile=self._fetch_log,
                pkg=pkg,
                prefetch=True,
                scheduler=self._sched_iface,
            )

        elif (
            pkg.type_name == "binary"
            and self.myopts.get("--getbinpkg") is True
            and pkg.root_config.trees["bintree"].download_required(pkg.cpv)
        ):
            prefetcher = BinpkgPrefetcher(
                background=True, pkg=pkg, scheduler=self._sched_iface
            )

        return prefetcher

    def _pkg_needs_pretend(self, pkg):
        return (
            isinstance(pkg, Package)
            and pkg.operation != "uninstall"
            and pkg.eapi not in ("0", "1", "2", "3")
            and "pretend" in pkg.defined_phases
            and not self._will_buildpkgonly(pkg)
        )

    async def _run_pkg_pretend(self, loop=None):
        """
        Since pkg_pretend output may be important, this method sends all
        output directly to stdout (regardless of options like --quiet or
        --jobs).

        When more than one job is allowed, the phases run concurrently and
        their output is buffered, then replayed in mergelist order.
        """
        loop = asyncio._wrap_loop(loop or self._sched_iface)

        pretend_pkgs = [x for x in self._mergelist if self._pkg_needs_pretend(x)]
        if not pretend_pkgs:
            return os.EX_OK

        max_jobs = self._max_jobs
        if max_jobs is True:
            max_jobs = len(pretend_pkgs)
        max_jobs = max(1, min(max_jobs, len(pretend_pkgs)))

        # A max_load of True disables load average throttling, which is
        # what we want when the user has not requested --load-average.
        max_load = True if self._max_load is None else self._max_load

        # With a single job there is nothing to interleave. A
        # PROPERTIES=interactive package needs the terminal to itself, and
        # _background_mode() has already forced --jobs=1 for those, so they
        # take the unbuffered path here.
        buffered = max_jobs > 1

        def future_generator():
            for index, pkg in enumerate(pretend_pkgs):
                yield asyncio.ensure_future(
                    self._run_pkg_pretend_one(index, pkg, buffered, loop), loop=loop
                )

        failures = 0
        results = {}
        next_index = 0

        for done_set_future in async_iter_completed(
            future_generator(),
            max_jobs=max_jobs,
            max_load=max_load,
            loop=loop,
        ):
            for future in await done_set_future:
                result = future.result()
                results[result.index] = result

            while next_index in results:
                failures += self._emit_pkg_pretend_result(results.pop(next_index))
                next_index += 1

            self._termination_check()
            if self._terminated_tasks:
                raise asyncio.CancelledError

        if failures:
            return FAILURE
        return os.EX_OK

    def _emit_pkg_pretend_result(self, result):
        """
        Send buffered pkg_pretend output to stdout and record a failure if
        the job failed.

        @rtype: int
        @return: the number of failures (0 or 1)
        """
        for msg in result.msgs:
            msg()

        if result.output:
            # Use the file descriptor that unbuffered phase output would
            # have gone to, and flush first so that pending output does not
            # appear afterwards.
            sys.stdout.flush()
            sys.stderr.flush()
            sys.__stdout__.buffer.write(result.output)
            sys.__stdout__.buffer.flush()

        if result.returncode == os.EX_OK:
            return 0

        self._record_pkg_failure(
            result.pkg, result.build_dir, result.build_log, result.returncode
        )
        return 1

    def _read_pretend_log(self, capture_path):
        """
        Return the contents of a buffered pkg_pretend log, and remove it.
        """
        try:
            with open(capture_path, "rb") as f:
                return f.read()
        finally:
            os.unlink(capture_path)

    async def _run_pkg_pretend_one(self, index, x, buffered, loop):
        """
        Run the pkg_pretend phase for a single package. If buffered is True
        then all output is captured in the returned result, so that the
        caller can replay it in mergelist order.

        @rtype: Scheduler._pretend_result
        """
        sched_iface = loop

        self._termination_check()
        if self._terminated_tasks:
            raise asyncio.CancelledError

        msgs = []
        capture_path = None
        real_log_path = None
        result = self._pretend_result(index=index, msgs=msgs, output=b"", pkg=x)

        def add_msg(func, *args, **kwargs):
            if buffered:
                msgs.append(functools.partial(func, *args, **kwargs))
            else:
                func(*args, **kwargs)

        def finish(returncode, settings):
            result.build_dir = settings.get("PORTAGE_BUILDDIR")
            result.build_log = (
                real_log_path if buffered else settings.get("PORTAGE_LOG_FILE")
            )
            result.returncode = returncode
            return result

        root_config = x.root_config
        settings = self._allocate_config(root_config.root)
        settings.setcpv(x)

        color = "PKG_BINARY_MERGE" if x.built else "INFORM"
        add_msg(
            self._status_msg, f"Running pre-merge checks for {colorize(color, x.cpv)}"
        )

        if not x.built:
            # Get required SRC_URI metadata (it's not cached in x.metadata
            # because some packages have an extremely large SRC_URI value).
            portdb = root_config.trees["porttree"].dbapi
            (settings.configdict["pkg"]["SRC_URI"],) = await portdb.async_aux_get(
                x.cpv, ["SRC_URI"], myrepo=x.repo, loop=loop
            )

        # setcpv/package.env allows for per-package PORTAGE_TMPDIR so we
        # have to validate it for each package
        rval = _check_temp_dir(settings)
        if rval != os.EX_OK:
            finish(FAILURE, settings)
            self._deallocate_config(settings)
            return result

        build_dir_path = os.path.join(
            os.path.realpath(settings["PORTAGE_TMPDIR"]),
            "portage",
            x.category,
            x.pf,
        )
        existing_builddir = os.path.isdir(build_dir_path)
        settings["PORTAGE_BUILDDIR"] = build_dir_path
        build_dir = EbuildBuildDir(scheduler=sched_iface, settings=settings)
        await build_dir.async_lock()
        current_task = None

        try:
            # Clean up the existing build dir, in case pkg_pretend
            # checks for available space (bug #390711).
            if existing_builddir:
                if x.built:
                    tree = "bintree"
                    infloc = os.path.join(build_dir_path, "build-info")
                    ebuild_path = os.path.join(infloc, x.pf + ".ebuild")
                else:
                    tree = "porttree"
                    portdb = root_config.trees["porttree"].dbapi
                    ebuild_path = portdb.findname(x.cpv, myrepo=x.repo)
                    if ebuild_path is None:
                        raise AssertionError(f"ebuild not found for '{x.cpv}'")
                portage.package.ebuild.doebuild.doebuild_environment(
                    ebuild_path,
                    "clean",
                    settings=settings,
                    db=self.trees[settings["EROOT"]][tree].dbapi,
                )
                clean_phase = EbuildPhase(
                    background=buffered,
                    phase="clean",
                    scheduler=sched_iface,
                    settings=settings,
                )
                current_task = clean_phase
                clean_phase.start()
                await clean_phase.async_wait()
                current_task = None

            if x.built:
                tree = "bintree"
                bintree = root_config.trees["bintree"].dbapi.bintree
                fetched = False

                # Display fetch on stdout, or say where its output is, so
                # that it's always clear what is consuming time here.
                if bintree.download_required(x.cpv):
                    fetcher = self._get_prefetcher(x)
                    if fetcher is not None and not fetcher.isAlive():
                        # Cancel it because it hasn't started yet.
                        fetcher.cancel()
                        fetcher = None
                    if fetcher is None:
                        background = buffered and os.access(
                            first_existing(self._fetch_log), os.W_OK
                        )
                        fetcher = BinpkgFetcher(
                            background=background,
                            logfile=self._fetch_log if background else None,
                            pkg=x,
                            scheduler=loop,
                        )
                        if buffered:
                            # Fetch one package at a time, so that output
                            # in the fetch log is not interleaved.
                            self._schedule_fetch(fetcher, force_queue=True)
                        else:
                            fetcher.start()
                        # We only set the fetched value when fetcher
                        # is a BinpkgFetcher, since BinpkgPrefetcher
                        # handles fetch, verification, and the
                        # bintree.inject call which moves the file.
                        fetched = fetcher.pkg_path
                    else:
                        background = True
                    if background:
                        # Not buffered, since buffered output is only shown
                        # once pkg_pretend has finished.
                        out = portage.output.EOutput()
                        out.einfo(f"Fetching in the background: {fetcher.pkg_path}")
                        if not self._fetch_log_announced:
                            self._fetch_log_announced = True
                            out.einfo(
                                "To view fetch progress, run in another terminal:"
                            )
                            out.einfo(f"tail -f {self._fetch_log}")
                    if await fetcher.async_wait() != os.EX_OK:
                        if background:
                            add_msg(
                                portage.output.EOutput().eerror,
                                f"Fetch of {x.cpv} failed, see {self._fetch_log}",
                            )
                        return finish(fetcher.returncode, settings)

                if fetched is False:
                    filename = bintree.getname(x.cpv)
                else:
                    filename = fetched
                verifier = BinpkgVerifier(
                    pkg=x, scheduler=sched_iface, _pkg_path=filename
                )
                current_task = verifier
                verifier.start()
                if await verifier.async_wait() != os.EX_OK:
                    return finish(verifier.returncode, settings)

                current_task = None
                if fetched and bintree.get_local_repo_location(x.cpv):
                    os.rename(fetched, fetcher.pkg_allocated_path)
                elif fetched:
                    injected_pkg = None
                    stdout_orig = sys.stdout
                    stderr_orig = sys.stderr
                    out = io.StringIO()
                    try:
                        sys.stdout = out
                        sys.stderr = out

                        injected_pkg = bintree.inject(
                            x.cpv,
                            current_pkg_path=fetched,
                            allocated_pkg_path=fetcher.pkg_allocated_path,
                        )
                    finally:
                        sys.stdout = stdout_orig
                        sys.stderr = stderr_orig

                    output_value = out.getvalue()
                    if injected_pkg is None:
                        msg = ["Binary package is not usable:"]
                        if output_value:
                            msg.extend(
                                "\t" + line for line in output_value.splitlines()
                            )
                        add_msg(
                            writemsg,
                            "".join(f"!!! {line}\n" for line in msg),
                            noiselevel=-1,
                        )

                        return finish(1, settings)

                infloc = os.path.join(build_dir_path, "build-info")
                ensure_dirs(infloc)
                try:
                    await bintree.dbapi.unpack_metadata(settings, infloc, loop=loop)
                except portage.exception.SignatureException as e:
                    add_msg(
                        writemsg,
                        f"!!! Invalid binary package: '{bintree.getname(x.cpv)}', {e}\n",
                        noiselevel=-1,
                    )
                    return finish(1, settings)
                ebuild_path = os.path.join(infloc, x.pf + ".ebuild")
                settings.configdict["pkg"]["EMERGE_FROM"] = "binary"
                settings.configdict["pkg"]["MERGE_TYPE"] = "binary"

            else:
                tree = "porttree"
                portdb = root_config.trees["porttree"].dbapi
                ebuild_path = portdb.findname(x.cpv, myrepo=x.repo)
                if ebuild_path is None:
                    raise AssertionError(f"ebuild not found for '{x.cpv}'")
                settings.configdict["pkg"]["EMERGE_FROM"] = "ebuild"
                if self._will_buildpkgonly(x):
                    settings.configdict["pkg"]["MERGE_TYPE"] = "buildonly"
                else:
                    settings.configdict["pkg"]["MERGE_TYPE"] = "source"

            portage.package.ebuild.doebuild.doebuild_environment(
                ebuild_path,
                "pretend",
                settings=settings,
                db=self.trees[settings["EROOT"]][tree].dbapi,
            )

            prepare_build_dirs(root_config.root, settings, cleanup=0)

            if buffered:
                # Redirect phase output to a temporary file, so that it can
                # be replayed in mergelist order once this job completes.
                real_log_path = settings.get("PORTAGE_LOG_FILE")
                fd, capture_path = tempfile.mkstemp(
                    dir=settings["T"], suffix=".pretend.log"
                )
                os.close(fd)
                settings["PORTAGE_LOG_FILE"] = capture_path

            vardb = root_config.trees["vartree"].dbapi
            settings["REPLACING_VERSIONS"] = " ".join(
                {
                    portage.versions.cpv_getversion(match)
                    for match in vardb.match(x.slot_atom) + vardb.match("=" + x.cpv)
                }
            )
            pretend_phase = EbuildPhase(
                background=buffered,
                phase="pretend",
                scheduler=sched_iface,
                settings=settings,
            )

            current_task = pretend_phase
            pretend_phase.start()
            ret = await pretend_phase.async_wait()
            # Leave current_task assigned in order to trigger clean
            # on success in the below finally block.
            return finish(ret, settings)
        finally:
            if current_task is not None:
                if current_task.isAlive():
                    current_task.cancel()

            if capture_path is not None:
                # Collect the phase output before the clean phase below
                # removes it, and restore the real log file before settings
                # is returned to the config pool.
                result.output = self._read_pretend_log(capture_path)
                if real_log_path is None:
                    settings.pop("PORTAGE_LOG_FILE", None)
                else:
                    settings["PORTAGE_LOG_FILE"] = real_log_path
                    if result.output:
                        self._sched_iface.output(
                            result.output.decode("utf-8", "replace"),
                            log_path=real_log_path,
                            background=True,
                        )

            portage.elog.elog_process(x.cpv, settings)

            if current_task is not None and current_task.returncode == os.EX_OK:
                clean_phase = EbuildPhase(
                    background=buffered,
                    phase="clean",
                    scheduler=sched_iface,
                    settings=settings,
                )
                clean_phase.start()
                await clean_phase.async_wait()

            await build_dir.async_unlock()
            self._deallocate_config(settings)

    def _record_pkg_failure(self, pkg, build_dir, build_log, ret):
        """Record a package failure. This eliminates the package
        from the --keep-going merge list, and immediately calls
        _failed_pkg_msg if we have not been terminated."""
        self._failed_pkgs.append(
            self._failed_pkg(
                build_dir=build_dir,
                build_log=build_log,
                pkg=pkg,
                returncode=ret,
            )
        )
        if not self._terminated_tasks:
            self._failed_pkg_msg(self._failed_pkgs[-1], "emerge", "for")
            self._status_display.failed = len(self._failed_pkgs)

    def merge(self):
        if "--resume" in self.myopts:
            # We're resuming.
            portage.writemsg_stdout(
                colorize("GOOD", "*** Resuming merge...\n"), noiselevel=-1
            )
            self._logger.log(" *** Resuming merge...")

        self._save_resume_list()

        try:
            self._background = self._background_mode()
        except self._unknown_internal_error:
            return FAILURE

        rval = self._handle_self_update()
        if rval != os.EX_OK:
            return rval

        for root in self.trees:
            root_config = self.trees[root]["root_config"]

            # Even for --pretend --fetch mode, PORTAGE_TMPDIR is required
            # since it might spawn pkg_nofetch which requires PORTAGE_BUILDDIR
            # for ensuring sane $PWD (bug #239560) and storing elog messages.
            tmpdir = root_config.settings.get("PORTAGE_TMPDIR", "")
            if not tmpdir or not os.path.isdir(tmpdir):
                msg = (
                    "The directory specified in your PORTAGE_TMPDIR variable does not exist:",
                    tmpdir,
                    "Please create this directory or correct your PORTAGE_TMPDIR setting.",
                )
                out = portage.output.EOutput()
                for l in msg:
                    out.eerror(l)
                return FAILURE

            if self._background:
                root_config.settings.unlock()
                root_config.settings["PORTAGE_BACKGROUND"] = "1"
                root_config.settings.backup_changes("PORTAGE_BACKGROUND")
                root_config.settings.lock()

            self.pkgsettings[root] = portage.config(clone=root_config.settings)

        keep_going = "--keep-going" in self.myopts
        fetchonly = self._build_opts.fetchonly
        mtimedb = self._mtimedb
        failed_pkgs = self._failed_pkgs

        rval = self._generate_digests()
        if rval != os.EX_OK:
            return rval

        # TODO: Immediately recalculate deps here if --keep-going
        #       is enabled and corrupt manifests are detected.
        rval = self._check_manifests()
        if rval != os.EX_OK and not keep_going:
            return rval

        try:
            while True:
                received_signal = []

                def sighandler(signum, frame):
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    portage.util.writemsg(f"\n\nExiting on signal {signum}\n")
                    self.terminate()
                    received_signal.append(128 + signum)

                def sigusr2handler(signum, frame):
                    self._flush_merge_wait_queue = True

                earlier_sigint_handler = signal.signal(signal.SIGINT, sighandler)
                earlier_sigterm_handler = signal.signal(signal.SIGTERM, sighandler)
                earlier_sigcont_handler = signal.signal(
                    signal.SIGCONT, self._sigcont_handler
                )
                signal.siginterrupt(signal.SIGCONT, False)
                earlier_sigusr2_handler = signal.signal(signal.SIGUSR2, sigusr2handler)

                earlier_sigwinch_handler = signal.signal(
                    signal.SIGWINCH, self._sigwinch_handler
                )
                try:
                    rval = self._merge()
                finally:
                    # Restore previous handlers
                    if earlier_sigint_handler is not None:
                        signal.signal(signal.SIGINT, earlier_sigint_handler)
                    else:
                        signal.signal(signal.SIGINT, signal.SIG_DFL)
                    if earlier_sigterm_handler is not None:
                        signal.signal(signal.SIGTERM, earlier_sigterm_handler)
                    else:
                        signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    if earlier_sigcont_handler is not None:
                        signal.signal(signal.SIGCONT, earlier_sigcont_handler)
                    else:
                        signal.signal(signal.SIGCONT, signal.SIG_DFL)
                    if earlier_sigusr2_handler is not None:
                        signal.signal(signal.SIGUSR2, earlier_sigusr2_handler)
                    else:
                        signal.signal(signal.SIGUSR2, signal.SIG_DFL)

                    if earlier_sigwinch_handler is not None:
                        signal.signal(signal.SIGWINCH, earlier_sigwinch_handler)
                    else:
                        signal.signal(signal.SIGWINCH, signal.SIG_DFL)

                self._termination_check()
                if received_signal:
                    sys.exit(received_signal[0])

                if rval == os.EX_OK or fetchonly or not keep_going:
                    break
                if "resume" not in mtimedb:
                    break
                mergelist = self._mtimedb["resume"].get("mergelist")
                if not mergelist:
                    break

                if not failed_pkgs:
                    break

                for failed_pkg in failed_pkgs:
                    # A failed --cycle-break build has the same entry as
                    # the final build, which has to be dropped as well.
                    entry = list(failed_pkg.pkg)
                    while entry in mergelist:
                        mergelist.remove(entry)

                self._failed_pkgs_all.extend(failed_pkgs)
                del failed_pkgs[:]

                if not mergelist:
                    break

                if not self._calc_resume_list():
                    break

                clear_caches(self.trees)
                if not self._mergelist:
                    break

                self._save_resume_list()
                self._pkg_count.curval = 0
                self._pkg_count.maxval = len(
                    [
                        x
                        for x in self._mergelist
                        if isinstance(x, Package) and x.operation == "merge"
                    ]
                )
                self._status_display.maxval = self._pkg_count.maxval
        finally:
            # _merge() runs once per --keep-going pass, but the monitor and
            # the cgroup manager are created once per Scheduler and nothing
            # recreates them, so they can only be torn down out here.
            self._observability.close()
            if self._cgroup is not None:
                self._cgroup.close()

        # Cleanup any callbacks that have been registered with the global
        # event loop by calls to the terminate method.
        self._cleanup()

        self._logger.log(" *** Finished. Cleaning up...")

        if failed_pkgs:
            self._failed_pkgs_all.extend(failed_pkgs)
            del failed_pkgs[:]

        printer = portage.output.EOutput()
        background = self._background
        failure_log_shown = False
        if (
            background
            and len(self._failed_pkgs_all) == 1
            and self.myopts.get("--quiet-fail", "n") != "y"
        ):
            # If only one package failed then just show it's
            # whole log for easy viewing.
            failed_pkg = self._failed_pkgs_all[-1]
            log_file = None
            log_file_real = None

            log_path = self._locate_failure_log(failed_pkg)
            if log_path is not None:
                try:
                    log_file = open(
                        log_path,
                        mode="rb",
                    )
                except OSError:
                    pass
                else:
                    if log_path.endswith(".gz"):
                        log_file_real = log_file
                        log_file = gzip.GzipFile(
                            filename="", mode="rb", fileobj=log_file
                        )

            if log_file is not None:
                try:
                    for line in log_file:
                        writemsg_level(line, noiselevel=-1)
                except zlib.error as e:
                    writemsg_level(f"{e}\n", level=logging.ERROR, noiselevel=-1)
                finally:
                    log_file.close()
                    if log_file_real is not None:
                        log_file_real.close()
                failure_log_shown = True

        # Dump mod_echo output now since it tends to flood the terminal.
        # This allows us to avoid having more important output, generated
        # later, from being swept away by the mod_echo output.
        mod_echo_output = _flush_elog_mod_echo()

        if (
            background
            and not failure_log_shown
            and self._failed_pkgs_all
            and self._failed_pkgs_die_msgs
            and not mod_echo_output
        ):
            failed_pkg_map = {}
            for failed_pkg in self._failed_pkgs_all:
                pkg = failed_pkg.pkg
                failed_pkg_map[(pkg.cpv, pkg.root)] = pkg

            for mysettings, key, logentries in self._failed_pkgs_die_msgs:
                pkg = failed_pkg_map.get((key, mysettings["EROOT"]))
                color = "PKG_BINARY_MERGE" if pkg and pkg.built else "INFORM"

                root_msg = ""
                if mysettings["ROOT"] != "/":
                    root_msg = f" merged to {mysettings['ROOT']}"
                print()
                printer.einfo(
                    f"Error messages for package {colorize(color, key)}{root_msg}:"
                )
                print()
                for phase in portage.const.EBUILD_PHASES:
                    if phase not in logentries:
                        continue
                    for msgtype, msgcontent in logentries[phase]:
                        if isinstance(msgcontent, str):
                            msgcontent = [msgcontent]
                        for line in msgcontent:
                            printer.eerror(line.strip("\n"))

        if self._post_mod_echo_msgs:
            for msg in self._post_mod_echo_msgs:
                msg()

        if len(self._failed_pkgs_all) > 1 or (self._failed_pkgs_all and keep_going):
            if len(self._failed_pkgs_all) > 1:
                msg = (
                    f"The following {len(self._failed_pkgs_all)} packages have "
                    + "failed to build, install, or execute postinst:"
                )
            else:
                msg = (
                    "The following package has "
                    + "failed to build, install, or execute postinst:"
                )

            printer.eerror("")
            for line in textwrap.wrap(msg, 72):
                printer.eerror(line)
            printer.eerror("")
            for failed_pkg in self._failed_pkgs_all:
                msg = f" {failed_pkg.pkg}"
                if failed_pkg.postinst_failure:
                    msg += " (postinst failed)"
                elif failed_pkg.replaced_unmerge_failure:
                    msg += " (unmerge failed)"
                log_path = self._locate_failure_log(failed_pkg)
                if log_path is not None:
                    msg += ", Log file:"
                printer.eerror(msg)
                if log_path is not None:
                    printer.eerror(f"  '{colorize('INFORM', log_path)}'")
            printer.eerror("")

        if self._pending_rebuilds:
            msg = (
                "The following packages were installed with a reduced USE "
                + "configuration, in order to break a circular dependency, "
                + "and still have to be rebuilt:"
            )
            printer.ewarn("")
            for line in textwrap.wrap(msg, 72):
                printer.ewarn(line)
            printer.ewarn("")
            for pkg in self._pending_rebuilds.values():
                printer.ewarn(f" {pkg.cpv}")
            printer.ewarn("")

        if self._failed_pkgs_all:
            return FAILURE
        return os.EX_OK

    def _elog_listener(self, mysettings, key, logentries, fulltext):
        errors = portage.elog.filter_loglevels(logentries, ["ERROR"])
        if errors:
            self._failed_pkgs_die_msgs.append((mysettings, key, errors))

    def _locate_failure_log(self, failed_pkg):
        log_paths = [failed_pkg.build_log]

        for log_path in log_paths:
            if not log_path:
                continue

            try:
                log_size = os.stat(log_path).st_size
            except OSError:
                continue

            if log_size == 0:
                continue

            return log_path

        return None

    def _add_packages(self):
        pkg_queue = self._pkg_queue
        for pkg in self._mergelist:
            if isinstance(pkg, Package):
                pkg_queue.append(pkg)
            elif isinstance(pkg, Blocker):
                pass

    def _system_merge_started(self, merge):
        """
        Add any unsatisfied runtime deps to self._unsatisfied_system_deps.
        In general, this keeps track of installed system packages with
        unsatisfied RDEPEND or PDEPEND (circular dependencies). It can be
        a fragile situation, so we don't execute any unrelated builds until
        the circular dependencies are built and installed.
        """
        graph = self._digraph
        if graph is None:
            return
        pkg = merge.merge.pkg

        # Skip this if $ROOT != / since it shouldn't matter if there
        # are unsatisfied system runtime deps in this case.
        if pkg.root_config.settings["ROOT"] != "/":
            return

        completed_tasks = self._completed_tasks
        unsatisfied = self._unsatisfied_system_deps

        def ignore_non_runtime_or_satisfied(priority):
            """
            Ignore non-runtime and satisfied runtime priorities.
            """
            if (
                isinstance(priority, DepPriority)
                and not priority.satisfied
                and (priority.runtime or priority.runtime_post)
            ):
                return False
            return True

        # When checking for unsatisfied runtime deps, only check
        # direct deps since indirect deps are checked when the
        # corresponding parent is merged.
        for child in graph.child_nodes(
            pkg, ignore_priority=ignore_non_runtime_or_satisfied
        ):
            if not isinstance(child, Package) or child.operation == "uninstall":
                continue
            if child is pkg:
                continue
            if child.operation == "merge" and child not in completed_tasks:
                unsatisfied.add(child)

    def _merge_wait_exit_handler(self, task):
        self._merge_wait_scheduled.remove(task)
        self._merge_exit(task)

    def _merge_exit(self, merge):
        self._running_tasks.pop(id(merge), None)
        self._observability.note_task_finished(merge)
        self._do_merge_exit(merge)
        self._cgroup_finish(merge.merge, action="install", record=False)
        self._deallocate_config(merge.merge.settings)
        if merge.returncode == os.EX_OK and not merge.merge.pkg.installed:
            self._status_display.curval += 1
        self._status_display.merges = len(self._task_queues.merge)
        self._observability.update()
        self._schedule()

    def _do_merge_exit(self, merge):
        pkg = merge.merge.pkg
        if merge.returncode != os.EX_OK:
            settings = merge.merge.settings
            build_dir = settings.get("PORTAGE_BUILDDIR")
            build_log = settings.get("PORTAGE_LOG_FILE")

            self._failed_pkgs.append(
                self._failed_pkg(
                    build_dir=build_dir,
                    build_log=build_log,
                    pkg=pkg,
                    returncode=merge.returncode,
                )
            )
            if not self._terminated_tasks:
                self._failed_pkg_msg(self._failed_pkgs[-1], "install", "to")
                self._status_display.failed = len(self._failed_pkgs)
            return

        if merge.postinst_failure:
            # Append directly to _failed_pkgs_all for non-critical errors.
            self._failed_pkgs_all.append(
                self._failed_pkg(
                    build_dir=merge.merge.settings.get("PORTAGE_BUILDDIR"),
                    build_log=merge.merge.settings.get("PORTAGE_LOG_FILE"),
                    pkg=pkg,
                    postinst_failure=True,
                    returncode=merge.returncode,
                )
            )
            self._failed_pkg_msg(
                self._failed_pkgs_all[-1], "execute postinst for", "for"
            )
        if merge.replaced_unmerge_failure:
            # The removal phase that failed logged its own build log path.
            self._failed_pkgs_all.append(
                self._failed_pkg(
                    pkg=merge.merge.pkg_to_replace or pkg,
                    replaced_unmerge_failure=True,
                    returncode=merge.returncode,
                )
            )
            self._failed_pkg_msg(self._failed_pkgs_all[-1], "unmerge", "from")

        self._task_complete(pkg)
        pkg_to_replace = merge.merge.pkg_to_replace
        if pkg_to_replace is not None:
            # When a package is replaced, mark it's uninstall
            # task complete (if any).
            if self._digraph is not None and pkg_to_replace in self._digraph:
                try:
                    self._pkg_queue.remove(pkg_to_replace)
                except ValueError:
                    pass
                self._task_complete(pkg_to_replace)
            else:
                self._pkg_cache.pop(pkg_to_replace, None)

        if pkg.installed:
            return

        # Call mtimedb.commit() after each merge so that
        # --resume still works after being interrupted
        # by reboot, sigkill or similar.
        mtimedb = self._mtimedb
        mtimedb["resume"]["mergelist"].remove(list(pkg))
        if pkg.cycle_use_changes:
            record = [pkg.root, str(pkg.cpv), dict(pkg.cycle_use_changes)]
            cycle_break = mtimedb["resume"].get("cycle_break", [])
            if record in cycle_break:
                cycle_break.remove(record)
        if not mtimedb["resume"]["mergelist"]:
            del mtimedb["resume"]
        mtimedb.commit()

    def _build_exit(self, build):
        self._running_tasks.pop(id(build), None)
        self._observability.note_task_finished(build)
        self._cgroup_finish(build)
        self._release_job_token(id(build))
        if build.returncode == os.EX_OK and self._terminated_tasks:
            # We've been interrupted, so we won't
            # add this to the merge queue.
            self._observability.forget_build(build)
            self.curval += 1
            self._deallocate_config(build.settings)
        elif build.returncode == os.EX_OK:
            self.curval += 1
            merge = PackageMerge(
                is_system_pkg=(build.pkg in self._deep_system_deps),
                merge=build,
                scheduler=self._sched_iface,
            )
            # move the job token to the merge task
            self._running_tasks[id(merge)] = merge
            self._observability.note_task_started(merge)
            # By default, merge-wait only allows merge when no builds are executing.
            # As a special exception, dependencies on system packages are frequently
            # unspecified and will therefore force merge-wait.
            if not build.buildpkgonly and (
                "merge-wait" in build.settings.features or merge.is_system_pkg
            ):
                self._merge_wait_queue.append(merge)
                if merge.is_system_pkg:
                    merge.addStartListener(self._system_merge_started)
            else:
                self._task_queues.merge.add(merge)
                merge.addExitListener(self._merge_exit)
                self._status_display.merges = len(self._task_queues.merge)
        else:
            self._observability.forget_build(build)
            settings = build.settings
            build_dir = settings.get("PORTAGE_BUILDDIR")
            build_log = settings.get("PORTAGE_LOG_FILE")

            self._failed_pkgs.append(
                self._failed_pkg(
                    build_dir=build_dir,
                    build_log=build_log,
                    pkg=build.pkg,
                    returncode=build.returncode,
                )
            )
            if not self._terminated_tasks:
                self._failed_pkg_msg(self._failed_pkgs[-1], "emerge", "for")
                self._status_display.failed = len(self._failed_pkgs)
            self._deallocate_config(build.settings)
        self._jobs -= 1
        if not build.pkg.built:
            self._source_jobs -= 1
        self._status_display.running = self._jobs
        self._status_display.merge_wait = len(self._merge_wait_queue)
        self._observability.update()
        self._schedule()

    def _extract_exit(self, build):
        self._build_exit(build)

    def _task_complete(self, pkg):
        if (
            pkg.operation == "merge"
            and not pkg.installed
            and not self._will_buildpkgonly(pkg)
        ):
            if pkg.cycle_use_changes:
                self._pending_rebuilds[(pkg.root, pkg.slot_atom)] = pkg
            else:
                self._pending_rebuilds.pop((pkg.root, pkg.slot_atom), None)
        self._completed_tasks.add(pkg)
        self._unsatisfied_system_deps.discard(pkg)
        self._choose_pkg_return_early = False
        blocker_db = self._blocker_db[pkg.root]
        blocker_db.discardBlocker(pkg)

    def _main_loop(self):
        self._main_exit = self._event_loop.create_future()

        if "jobserver-token" in self.settings.features:
            makeflags = self.settings.get("MAKEFLAGS", "").split()
            jobserver_path = None
            for flag in makeflags:
                if flag.startswith("--jobserver-auth="):
                    value = flag.removeprefix("--jobserver-auth=")
                    if value.startswith("fifo:"):
                        jobserver_path = value.removeprefix("fifo:")
                    else:
                        jobserver_path = None
                        print()
                        out = portage.output.EOutput()
                        out.ewarn(f"Unsupported jobserver type: {flag}")
            if jobserver_path is not None:
                # If MAKEFLAGS were passed via environment, we're likely running
                # under a jobserver client (make, stevie) and a token was acquired
                # for us, so use an implicit slot. If they were set via make.conf,
                # we are the top-level process and need to acquire tokens for all
                # jobs.
                if "MAKEFLAGS" in os.environ:
                    self._jobserver_has_implicit_token = True
                try:
                    self._jobserver_fd = os.open(
                        jobserver_path, os.O_RDWR | os.O_NONBLOCK
                    )
                except OSError as exception:
                    out = portage.output.EOutput()
                    print()
                    out.eerror("")
                    out.eerror(f"Unable to connect to jobserver: {exception}")
                    out.eerror("")
                    self.terminate()

        if (
            self._max_load is not None
            and self._loadavg_latency is not None
            and (self._max_jobs is True or self._max_jobs > 1)
        ):
            # We have to schedule periodically, in case the load
            # average has changed since the last call.
            self._main_loadavg_handle = self._event_loop.call_later(
                self._loadavg_latency, self._schedule
            )

        self._schedule()
        self._event_loop.run_until_complete(self._main_exit)

    def _merge(self):
        if self._opts_no_background.intersection(self.myopts):
            self._set_max_jobs(1)

        failed_pkgs = self._failed_pkgs
        portage.locks._quiet = self._background
        portage.elog.add_listener(self._elog_listener)

        def display_callback():
            self._status_display.display()
            display_callback.handle = self._event_loop.call_later(
                self._max_display_latency, display_callback
            )

        display_callback.handle = None

        if self._status_display._isatty and not self._status_display.quiet:
            display_callback()
        rval = os.EX_OK

        try:
            self._add_prefetchers()
            if not self._build_opts.fetchonly:
                # Run pkg_pretend concurrently with parallel-fetch, and be careful
                # to respond appropriately to termination, so that we don't start
                # any new tasks after we've been terminated. Temporarily make the
                # status display quiet so that its output is not interleaved with
                # pkg_pretend output.
                status_quiet = self._status_display.quiet
                self._status_display.quiet = True
                try:
                    rval = self._sched_iface.run_until_complete(
                        self._run_pkg_pretend(loop=self._sched_iface)
                    )
                except asyncio.CancelledError:
                    self.terminate()
                finally:
                    self._status_display.quiet = status_quiet
                self._termination_check()
                if self._terminated_tasks:
                    rval = 128 + signal.SIGINT
                if rval != os.EX_OK:
                    return rval

            self._add_packages()
            self._main_loop()
        finally:
            self._main_loop_cleanup()
            portage.locks._quiet = False
            portage.elog.remove_listener(self._elog_listener)
            if display_callback.handle is not None:
                display_callback.handle.cancel()
            if failed_pkgs:
                rval = failed_pkgs[-1].returncode

        return rval

    def _main_loop_cleanup(self):
        del self._pkg_queue[:]
        self._completed_tasks.clear()
        self._deep_system_deps.clear()
        self._unsatisfied_system_deps.clear()
        self._choose_pkg_return_early = False
        self._status_display.reset()
        self._digraph = None
        self._task_queues.fetch.clear()
        self._prefetchers.clear()
        self._main_exit = None
        if self._main_loadavg_handle is not None:
            self._main_loadavg_handle.cancel()
            self._main_loadavg_handle = None
        if self._job_delay_timeout_id is not None:
            self._job_delay_timeout_id.cancel()
            self._job_delay_timeout_id = None
        if self._schedule_merge_wakeup_task is not None:
            self._schedule_merge_wakeup_task.cancel()
            self._schedule_merge_wakeup_task = None
        if self._jobserver_fd is not None:
            os.close(self._jobserver_fd)
            self._jobserver_fd = None

    def _choose_pkg(self):
        """
        Choose a task that has all its dependencies satisfied. This is used
        for parallel build scheduling, and ensures that we don't build
        anything with deep dependencies that have yet to be merged.
        """

        if self._choose_pkg_return_early:
            return None

        if self._digraph is None:
            if self._is_work_scheduled() and not (
                "--nodeps" in self.myopts
                and (self._max_jobs is True or self._max_jobs > 1)
            ):
                self._choose_pkg_return_early = True
                return None
            return self._pkg_queue.pop(0)

        if not self._is_work_scheduled():
            return self._pkg_queue.pop(0)

        self._prune_digraph()

        chosen_pkg = None

        # Prefer uninstall operations when available.
        graph = self._digraph
        for pkg in self._pkg_queue:
            if pkg.operation == "uninstall" and not graph.child_nodes(pkg):
                chosen_pkg = pkg
                break

        if chosen_pkg is None:
            later = set(self._pkg_queue)
            for pkg in self._pkg_queue:
                later.remove(pkg)
                if not self._dependent_on_scheduled_merges(pkg, later):
                    chosen_pkg = pkg
                    break

        if chosen_pkg is not None:
            self._pkg_queue.remove(chosen_pkg)

        if chosen_pkg is None:
            # There's no point in searching for a package to
            # choose until at least one of the existing jobs
            # completes.
            self._choose_pkg_return_early = True

        return chosen_pkg

    def _ignore_priority(self, pkg):
        """
        Return the ignore_priority to use for the dependencies of pkg
        when deciding whether its build can start. Post-merge
        dependencies within a cycle are ignored, since the merge order
        already ignores them.
        """
        if pkg in self._cyclic_nodes:
            return DepPrioritySatisfiedRange.ignore_medium_post
        return None

    def _dependent_on_scheduled_merges(self, pkg, later):
        """
        Traverse the subgraph of the given packages deep dependencies
        to see if it contains any scheduled merges.
        @param pkg: a package to check dependencies for
        @type pkg: Package
        @param later: packages for which dependence should be ignored
                since they will be merged later than pkg anyway and therefore
                delaying the merge of pkg will not result in a more optimal
                merge order
        @type later: set
        @rtype: bool
        @return: True if the package is dependent, False otherwise.
        """

        graph = self._digraph
        completed_tasks = self._completed_tasks

        dependent = False
        traversed_nodes = {pkg}
        direct_deps = graph.child_nodes(pkg, ignore_priority=self._ignore_priority(pkg))
        node_stack = direct_deps
        direct_deps = frozenset(direct_deps)
        while node_stack:
            node = node_stack.pop()
            if node in traversed_nodes:
                continue
            traversed_nodes.add(node)
            if not (
                (node.installed and node.operation == "nomerge")
                or (node.operation == "uninstall" and node not in direct_deps)
                or node in completed_tasks
                or node in later
            ):
                dependent = True
                break

            # Don't traverse children of uninstall nodes since
            # those aren't dependencies in the usual sense.
            if node.operation != "uninstall":
                node_stack.extend(
                    graph.child_nodes(node, ignore_priority=self._ignore_priority(node))
                )

        return dependent

    def _allocate_config(self, root):
        """
        Allocate a unique config instance for a task in order
        to prevent interference between parallel tasks.
        """
        if self._config_pool[root]:
            temp_settings = self._config_pool[root].pop()
        else:
            temp_settings = portage.config(clone=self.pkgsettings[root])
        # Since config.setcpv() isn't guaranteed to call config.reset() due to
        # performance reasons, call it here to make sure all settings from the
        # previous package get flushed out (such as PORTAGE_LOG_FILE).
        temp_settings.reload()
        temp_settings.reset()
        return temp_settings

    def _deallocate_config(self, settings):
        self._config_pool[settings["EROOT"]].append(settings)

    def _keep_scheduling(self):
        return bool(
            not self._terminated.is_set()
            and self._pkg_queue
            and not (self._failed_pkgs and not self._build_opts.fetchonly)
        )

    def _is_work_scheduled(self):
        return bool(self._running_tasks)

    def _running_job_count(self):
        return self._jobs

    _warned_tmpdir_free_space = False

    def _tmpdir_has_room(self):
        running_job_count = self._running_job_count()
        if running_job_count == 0 and not self._merge_wait_queue:
            # Ensure there is forward progress if there are no running
            # jobs and no jobs in the _merge_wait_queue.
            return True

        if self._jobs_tmpdir_require_free_gb and hasattr(os, "statvfs"):
            tmpdirs = set()
            for root in self.trees:
                settings = self.trees[root]["root_config"].settings
                if settings["PORTAGE_TMPDIR"] in tmpdirs:
                    continue
                tmpdirs.add(settings["PORTAGE_TMPDIR"])
                tmpdir = first_existing(
                    os.path.join(settings["PORTAGE_TMPDIR"], "portage")
                )
                try:
                    vfs_stat = os.statvfs(tmpdir)
                except OSError as e:
                    writemsg_level(
                        f"!!! statvfs('{tmpdir}'): {e}\n",
                        noiselevel=-1,
                        level=logging.ERROR,
                    )
                else:
                    # Use a function to take potential future PORTAGE_TMPDIR consumption
                    # of currently running jobs and the new job into account.
                    def scale_to_jobs(num, p90):
                        # The newly started job is fully taken into account.
                        res = num
                        res += running_job_count * p90
                        return res

                    if (
                        self._jobs_tmpdir_require_free_gb
                        and self._jobs_tmpdir_require_free_gb != 0
                    ):
                        required_free_bytes = (
                            self._jobs_tmpdir_require_free_gb * 1024 * 1024 * 1024
                        )
                        p90_bytes = (
                            1 * 1024 * 1024 * 1024
                        )  # Assume 1 GiB for 90th percentile job size
                        required_free_bytes = scale_to_jobs(
                            required_free_bytes, p90_bytes
                        )

                        actual_free_bytes = vfs_stat.f_bsize * vfs_stat.f_bavail

                        if actual_free_bytes < required_free_bytes:
                            if not self._warned_tmpdir_free_space:
                                actual_free_bytes_hr = bytes_to_human(actual_free_bytes)
                                required_free_bytes_hr = bytes_to_human(
                                    required_free_bytes
                                )

                                actual_free_bytes_debug = ""
                                required_free_bytes_debug = ""
                                if "--debug" in self.myopts:
                                    actual_free_bytes_debug = (
                                        f" ({actual_free_bytes} bytes)"
                                    )
                                    required_free_bytes_debug = (
                                        f" ({required_free_bytes} bytes)"
                                    )

                                msg = f"--- {tmpdir} has insufficient free space, emerge job parallelism reduced. free: {actual_free_bytes_hr}{actual_free_bytes_debug}, required {required_free_bytes_hr}{required_free_bytes_debug}"
                                portage.writemsg_stdout(
                                    colorize("WARN", f"\n{msg}\n"), noiselevel=-1
                                )
                                self._logger.log(msg)

                                self._warned_tmpdir_free_space = True
                            return False

        return True

    def _merge_wait_ready(self):
        """
        Return True if a merge at the head of _merge_wait_queue may start.
        """
        if not self._merge_wait_queue:
            return False
        if self._flush_merge_wait_queue:
            return True
        if any(task.is_system_pkg for task in self._merge_wait_scheduled):
            return False
        if self._merge_wait_queue[0].is_system_pkg:
            return not self._jobs and not self._task_queues.merge
        return not self._source_jobs

    def _system_merge_holds_jobs(self):
        """
        Return True if no job may start because of a system package in
        merge-wait.

        A system package merges only once no other job is running. While
        one is waiting for that, starting more jobs only puts it off, and
        with it every package that depends on it, so let the running jobs
        drain instead. That is left to binary package jobs, which are
        short: while a source build runs, more jobs start as before.
        """
        if any(task.is_system_pkg for task in self._merge_wait_scheduled):
            return True
        return not self._source_jobs and any(
            task.is_system_pkg for task in self._merge_wait_queue
        )

    def _schedule_tasks(self):
        if self._terminated.is_set():
            self._merge_wait_queue.clear()

        while True:
            state_change = 0

            # Release merges from _merge_wait_queue once nothing is
            # building from source. A system package also waits for
            # every other job and merge to finish, and nothing leaves
            # the queue while it merges, so that parallel-install never
            # merges one alongside anything else.
            if self._merge_wait_ready():
                if self._flush_merge_wait_queue:
                    self._status_msg(
                        "Manual flush of the merge-wait queue requested (e.g., via SIGUSR2)"
                    )
                    self._flush_merge_wait_queue = False

                while self._merge_wait_queue:
                    # If we added non-system packages to the merge queue in a
                    # previous iteration of this loop, then for system packages we
                    # need to come back later when the merge queue is empty.
                    # TODO: Maybe promote non-system packages to the front of the
                    # queue and process them within the current loop, though that
                    # causes merge order to differ from the order builds finish.
                    if (
                        self._task_queues.merge
                        and self._merge_wait_queue[0].is_system_pkg
                    ):
                        break
                    task = self._merge_wait_queue.popleft()
                    task.scheduler = self._sched_iface
                    # Not a new task: restart the phase clock so the row
                    # sorts by when it left merge-wait.
                    self._observability.note_task_started(task)
                    self._merge_wait_scheduled.append(task)
                    self._task_queues.merge.add(task)
                    task.addExitListener(self._merge_wait_exit_handler)
                    self._status_display.merges = len(self._task_queues.merge)
                    state_change += 1
                    # For system packages, always serialize install regardless of
                    # parallel-install, in order to mitigate failures triggered
                    # by fragile states as in bug 256616. For other packages,
                    # continue to populate self._task_queues.merge, which will
                    # serialize install unless parallel-install is enabled.
                    if task.is_system_pkg:
                        break

                self._status_display.merge_wait = len(self._merge_wait_queue)

            if self._schedule_tasks_imp():
                state_change += 1

            self._status_display.display()

            # Cancel prefetchers if they're the only reason
            # the main poll loop is still running.
            if (
                self._failed_pkgs
                and not self._build_opts.fetchonly
                and not self._is_work_scheduled()
                and self._task_queues.fetch
            ):
                # Since this happens asynchronously, it doesn't count in
                # state_change (counting it triggers an infinite loop).
                self._task_queues.fetch.clear()

            if not (state_change or self._merge_wait_ready()):
                break

        if not (
            self._is_work_scheduled()
            or self._keep_scheduling()
            or self._main_exit.done()
        ):
            self._main_exit.set_result(None)
        elif self._main_loadavg_handle is not None:
            self._main_loadavg_handle.cancel()
            self._main_loadavg_handle = self._event_loop.call_later(
                self._loadavg_latency, self._schedule
            )

        # Failure to schedule *after* self._task_queues.merge becomes
        # empty will cause the scheduler to hang as in bug 711322.
        # Do not rely on scheduling which occurs via the _merge_exit
        # method, since the order of callback invocation may cause
        # self._task_queues.merge to appear non-empty when it is
        # about to become empty.
        if self._task_queues.merge and (
            self._schedule_merge_wakeup_task is None
            or self._schedule_merge_wakeup_task.done()
        ):
            self._schedule_merge_wakeup_task = asyncio.ensure_future(
                self._task_queues.merge.wait(loop=self._event_loop),
                loop=self._event_loop,
            )
            self._schedule_merge_wakeup_task.add_done_callback(
                self._schedule_merge_wakeup
            )

    def _schedule_merge_wakeup(self, future):
        if not future.cancelled():
            future.result()
            if self._main_exit is not None and not self._main_exit.done():
                self._schedule()

    def _sigcont_handler(self, signum, frame):
        self._sigcont_time = time.time()

    def _sigwinch_handler(self, signum, frame):
        self._status_display.sigwinch()

    def _job_delay(self):
        """
        @rtype: bool
        @return: True if job scheduling should be delayed, False otherwise.
        """

        if self._jobs and self._max_load is not None:
            current_time = time.time()

            if self._sigcont_time is not None:
                elapsed_seconds = current_time - self._sigcont_time
                # elapsed_seconds < 0 means the system clock has been adjusted
                if elapsed_seconds > 0 and elapsed_seconds < self._sigcont_delay:
                    if self._job_delay_timeout_id is not None:
                        self._job_delay_timeout_id.cancel()

                    self._job_delay_timeout_id = self._event_loop.call_later(
                        self._sigcont_delay - elapsed_seconds, self._schedule
                    )
                    return True

                # Only set this to None after the delay has expired,
                # since this method may be called again before the
                # delay has expired.
                self._sigcont_time = None

            try:
                avg1, avg5, avg15 = getloadavg()
            except OSError:
                return False

            delay = self._job_delay_max * avg1 / self._max_load
            delay = min(delay, self._job_delay_max)
            elapsed_seconds = current_time - self._previous_job_start_time
            # elapsed_seconds < 0 means the system clock has been adjusted
            if elapsed_seconds > 0 and elapsed_seconds < delay:
                if self._job_delay_timeout_id is not None:
                    self._job_delay_timeout_id.cancel()

                self._job_delay_timeout_id = self._event_loop.call_later(
                    delay - elapsed_seconds, self._schedule
                )
                return True

        return False

    def _acquire_job_token(self) -> bytes:
        """
        Acquire a job token. Returns the token if available, or an empty value
        if no jobserver is used (or the jobserver died). Raises BlockingIOError
        if no tokens are available.
        """
        if self._jobserver_fd is None:
            return b""
        if self._jobserver_has_implicit_token:
            # If our implicit slot is free, use it.
            self._jobserver_has_implicit_token = False
            return b""
        try:
            return os.read(self._jobserver_fd, 1)
        except BlockingIOError:
            raise
        except OSError as exception:
            # If something failed (say, jobserver died), disable its usage
            # and terminate the build (as sub-builds will likely fail too).
            os.close(self._jobserver_fd)
            self._jobserver_fd = None
            out = portage.output.EOutput()
            print()
            out.eerror("")
            out.eerror(f"Jobserver I/O failed, terminating: {exception}")
            out.eerror("")
            self.terminate()
            return b""

    def _release_job_token(self, task_id: int) -> None:
        """
        Release a job token for given task. If no jobserver is running, does
        nothing.
        """
        token = self._jobserver_tokens.pop(task_id, None)
        if token is not None and self._jobserver_fd is not None:
            if token == b"":
                # This job was running in our implicit slot.
                assert not self._jobserver_has_implicit_token
                self._jobserver_has_implicit_token = True
                return
            try:
                os.write(self._jobserver_fd, token)
            except OSError as exception:
                # If something failed (say, jobserver died), disable its usage
                # and terminate the build (as sub-builds will likely fail too).
                os.close(self._jobserver_fd)
                self._jobserver_fd = None
                out = portage.output.EOutput()
                out.eerror("")
                out.eerror(f"Jobserver I/O failed, terminating: {exception}")
                out.eerror("")
                self.terminate()

    def _unblock_jobs(self) -> None:
        self._sched_iface.remove_reader(self._jobserver_fd)
        self._schedule()

    def _schedule_tasks_imp(self):
        """
        @rtype: bool
        @return: True if state changed, False otherwise.
        """

        state_change = False

        while True:
            if not self._keep_scheduling():
                return state_change

            if (
                self._choose_pkg_return_early
                or self._system_merge_holds_jobs()
                or (self._jobs and self._unsatisfied_system_deps)
                or not self._can_add_job()
                or self._job_delay()
            ):
                return state_change

            pkg = self._choose_pkg()
            if pkg is None:
                return state_change

            # Source builds wait for merges released from merge-wait.
            if self._merge_wait_scheduled and not pkg.built:
                self._pkg_queue.insert(0, pkg)
                return state_change

            # --jobs-tmpdir-require-free-gb is sized for source builds. A
            # binary package only needs room for its image.
            if not pkg.built and not self._tmpdir_has_room():
                self._pkg_queue.insert(0, pkg)
                return state_change

            if not pkg.installed:
                try:
                    token = self._acquire_job_token()
                except BlockingIOError:
                    # no job tokens available right now
                    self._pkg_queue.insert(0, pkg)
                    self._sched_iface.add_reader(self._jobserver_fd, self._unblock_jobs)
                    return state_change

            state_change = True

            if not pkg.installed:
                self._pkg_count.curval += 1

            task = self._task(pkg)

            if pkg.installed:
                merge = PackageMerge(merge=task, scheduler=self._sched_iface)
                self._running_tasks[id(merge)] = merge
                self._observability.note_task_started(merge)
                self._task_queues.merge.addFront(merge)
                merge.addExitListener(self._merge_exit)

            else:
                self._jobs += 1
                if not pkg.built:
                    self._source_jobs += 1
                self._previous_job_start_time = time.time()
                self._status_display.running = self._jobs
                self._jobserver_tokens[id(task)] = token
                self._running_tasks[id(task)] = task
                self._observability.note_task_started(task)
                task.scheduler = self._sched_iface
                self._task_queues.jobs.add(task)

                if pkg.built:
                    task.addExitListener(self._extract_exit)
                else:
                    task.addExitListener(self._build_exit)

            self._observability.update()

    def _get_prefetcher(self, pkg):
        try:
            prefetcher = self._prefetchers.pop(pkg, None)
        except KeyError:
            # KeyError observed with PyPy 1.8, despite None given as default.
            # Note that PyPy 1.8 has the same WeakValueDictionary code as
            # CPython 2.7, so it may be possible for CPython to raise KeyError
            # here as well.
            prefetcher = None
        if prefetcher is not None and (
            prefetcher.cancelled or not prefetcher.isAlive()
        ):
            try:
                self._task_queues.fetch._task_queue.remove(prefetcher)
            except ValueError:
                pass
            prefetcher = None
        return prefetcher

    def _task(self, pkg):
        pkg_to_replace = None
        if pkg.operation != "uninstall":
            vardb = pkg.root_config.trees["vartree"].dbapi
            previous_cpv = [
                x for x in vardb.match(pkg.slot_atom) if portage.cpv_getkey(x) == pkg.cp
            ]
            if not previous_cpv and vardb.cpv_exists(pkg.cpv):
                # same cpv, different SLOT
                previous_cpv = [pkg.cpv]
            if previous_cpv:
                previous_cpv = previous_cpv.pop()
                pkg_to_replace = self._pkg(
                    previous_cpv,
                    "installed",
                    pkg.root_config,
                    installed=True,
                    operation="uninstall",
                )

        buildpkgonly = self._will_buildpkgonly(pkg)
        prefetcher = self._get_prefetcher(pkg)

        task = MergeListItem(
            args_set=self._args_set,
            background=self._background,
            binpkg_opts=self._binpkg_opts,
            build_opts=self._build_opts,
            buildpkgonly=buildpkgonly,
            config_pool=self._ConfigPool(
                pkg.root, self._allocate_config, self._deallocate_config
            ),
            emerge_opts=self.myopts,
            find_blockers=self._find_blockers(pkg),
            logger=self._logger,
            mtimedb=self._mtimedb,
            pkg=pkg,
            pkg_count=self._pkg_count.copy(),
            pkg_to_replace=pkg_to_replace,
            prefetcher=prefetcher,
            scheduler=self._sched_iface,
            settings=self._allocate_config(pkg.root),
            statusMessage=self._status_msg,
            world_atom=self._world_atom,
        )

        return task

    def _failed_pkg_msg(self, failed_pkg, action, preposition):
        pkg = failed_pkg.pkg

        color = "PKG_BINARY_MERGE" if failed_pkg.pkg.built else "INFORM"

        msg = f"{bad('Failed')} to {action} {colorize(color, pkg.cpv)}"
        if pkg.root_config.settings["ROOT"] != "/":
            msg += f" {preposition} {pkg.root}"

        log_path = self._locate_failure_log(failed_pkg)
        if log_path is not None:
            msg += ", Log file:"
        self._status_msg(msg)

        if log_path is not None:
            self._status_msg(f" '{colorize('INFORM', log_path)}'")

    def _status_msg(self, msg):
        """
        Display a brief status message (no newlines) in the status display.
        This is called by tasks to provide feedback to the user. This
        delegates the resposibility of generating \r and \n control characters,
        to guarantee that lines are created or erased when necessary and
        appropriate.

        @type msg: str
        @param msg: a brief status message (no newlines allowed)
        """
        if not self._background:
            writemsg_level("\n")
        self._status_display.displayMessage(msg)

    def _save_resume_list(self):
        """
        Do this before verifying the ebuild Manifests since it might
        be possible for the user to use --resume --skipfirst get past
        a non-essential package with a broken digest.
        """
        mtimedb = self._mtimedb

        mtimedb["resume"] = {}
        # Stored as a dict starting with portage-2.1.6_rc1, and supported
        # by >=portage-2.1.3_rc8. Versions <portage-2.1.3_rc8 only support
        # a list type for options.
        mtimedb["resume"]["myopts"] = self.myopts.copy()

        # Convert Atom instances to plain str.
        mtimedb["resume"]["favorites"] = [str(x) for x in self._favorites]
        mtimedb["resume"]["mergelist"] = [
            list(x)
            for x in self._mergelist
            if isinstance(x, Package) and x.operation == "merge"
        ]
        # Store binpkgs using the same keys as $PKGDIR/Packages plus EROOT.
        mtimedb["resume"]["binpkgs"] = [
            {
                "CPV": str(x.cpv),
                "BUILD_ID": x.cpv.build_id,
                "BUILD_TIME": x.cpv.build_time,
                "MTIME": x.cpv.mtime,
                "SIZE": x.cpv.file_size,
                "EROOT": x.root,
            }
            for x in self._mergelist
            if isinstance(x, Package) and x.type_name == "binary"
        ]
        # The merge list entries cannot tell a --cycle-break build from
        # the final one, so its USE changes are stored here.
        cycle_break = [
            [x.root, str(x.cpv), dict(x.cycle_use_changes)]
            for x in self._mergelist
            if isinstance(x, Package) and x.cycle_use_changes
        ]
        if cycle_break:
            mtimedb["resume"]["cycle_break"] = cycle_break

        mtimedb.commit()

    def _calc_resume_list(self):
        """
        Use the current resume list to calculate a new one,
        dropping any packages with unsatisfied deps.
        @rtype: bool
        @return: True if successful, False otherwise.
        """
        print(colorize("GOOD", "*** Resuming merge..."))

        # free some memory before creating
        # the resume depgraph
        self._destroy_graph()

        myparams = create_depgraph_params(self.myopts, None)
        success = False
        e = None
        try:
            success, mydepgraph, dropped_tasks = resume_depgraph(
                self.settings,
                self.trees,
                self._mtimedb,
                self.myopts,
                myparams,
                self._spinner,
            )
        except depgraph.UnsatisfiedResumeDep as exc:
            # rename variable to avoid python-3.0 error:
            # SyntaxError: can not delete variable 'e' referenced in nested
            #              scope
            e = exc
            mydepgraph = e.depgraph
            dropped_tasks = {}

        if e is not None:

            def unsatisfied_resume_dep_msg():
                mydepgraph.display_problems()
                out = portage.output.EOutput()
                out.eerror(
                    "One or more packages are either masked or "
                    + "have missing dependencies:"
                )
                out.eerror("")
                indent = "  "
                show_parents = set()
                for dep in e.value:
                    if dep.parent in show_parents:
                        continue
                    show_parents.add(dep.parent)
                    if dep.atom is None:
                        out.eerror(indent + "Masked package:")
                        out.eerror(2 * indent + str(dep.parent))
                        out.eerror("")
                    else:
                        out.eerror(indent + str(dep.atom) + " pulled in by:")
                        out.eerror(2 * indent + str(dep.parent))
                        out.eerror("")
                msg = (
                    "The resume list contains packages "
                    + "that are either masked or have "
                    + "unsatisfied dependencies. "
                    + "Please restart/continue "
                    + "the operation manually, or use --skipfirst "
                    + "to skip the first package in the list and "
                    + "any other packages that may be "
                    + "masked or have missing dependencies."
                )
                for line in textwrap.wrap(msg, 72):
                    out.eerror(line)

            self._post_mod_echo_msgs.append(unsatisfied_resume_dep_msg)
            return False

        if success and self._show_list():
            mydepgraph.display(mydepgraph.altlist(), favorites=self._favorites)

        if not success:
            self._post_mod_echo_msgs.append(mydepgraph.display_problems)
            return False
        mydepgraph.display_problems()
        self._init_graph(mydepgraph.schedulerGraph())

        msg_width = 75
        for task, atoms in dropped_tasks.items():
            if not (isinstance(task, Package) and task.operation == "merge"):
                continue
            pkg = task
            msg = "emerge --keep-going:" + f" {pkg.cpv}"
            if pkg.root_config.settings["ROOT"] != "/":
                msg += f" for {pkg.root}"
            if not atoms:
                msg += " dropped because it is masked or unavailable"
            else:
                msg += f" dropped because it requires {', '.join(str(a) for a in set(atoms))}"
            for line in textwrap.wrap(msg, msg_width):
                eerror(line, phase="other", key=pkg.cpv)
            settings = self.pkgsettings[pkg.root]
            # Ensure that log collection from $T is disabled inside
            # elog_process(), since any logs that might exist are
            # not valid here.
            settings.pop("T", None)
            portage.elog.elog_process(pkg.cpv, settings)
            self._failed_pkgs_all.append(self._failed_pkg(pkg=pkg))

        return True

    def _show_list(self):
        myopts = self.myopts
        if "--quiet" not in myopts and (
            "--ask" in myopts or "--tree" in myopts or "--verbose" in myopts
        ):
            return True
        return False

    def _world_atom(self, pkg):
        """
        Add or remove the package to the world file, but only if
        it's supposed to be added or removed. Otherwise, do nothing.
        """

        if any(
            self.myopts.get(opt) is True
            for opt in {
                "--buildpkgonly",
                "--fetchonly",
                "--fetch-all-uri",
                "--oneshot",
                "--onlydeps",
                "--pretend",
            }
        ):
            return

        if pkg.root != self.target_root:
            return

        args_set = self._args_set
        if not args_set.findAtomForPackage(pkg):
            return

        logger = self._logger
        pkg_count = self._pkg_count
        root_config = pkg.root_config
        world_set = root_config.sets["selected"]
        world_locked = False
        atom = None

        if pkg.operation != "uninstall":
            atom = self._world_atoms.get(pkg)

        try:
            if hasattr(world_set, "lock"):
                world_set.lock()
                world_locked = True

            if hasattr(world_set, "load"):
                world_set.load()  # maybe it's changed on disk

            if pkg.operation == "uninstall":
                if hasattr(world_set, "cleanPackage"):
                    world_set.cleanPackage(
                        pkg.root_config.trees["vartree"].dbapi, pkg.cpv
                    )
                if hasattr(world_set, "remove"):
                    for s in pkg.root_config.setconfig.active:
                        world_set.remove(SETPREFIX + s)
            else:
                if atom is not None:
                    if hasattr(world_set, "add"):
                        self._status_msg(
                            f'Recording {atom} in "world" favorites file...'
                        )
                        logger.log(
                            f" === ({pkg_count.curval} of {pkg_count.maxval}) "
                            f"Updating world file ({pkg.cpv})"
                        )
                        world_set.add(atom)
                    else:
                        writemsg_level(
                            f'\n!!! Unable to record {atom} in "world"\n',
                            level=logging.WARNING,
                            noiselevel=-1,
                        )
        finally:
            if world_locked:
                world_set.unlock()

    def _pkg(
        self, cpv, type_name, root_config, installed=False, operation=None, myrepo=None
    ):
        """
        Get a package instance from the cache, or create a new
        one if necessary. Raises KeyError from aux_get if it
        failures for some reason (package does not exist or is
        corrupt).
        """

        # Reuse existing instance when available.
        pkg = self._pkg_cache.get(
            Package._gen_hash_key(
                cpv=cpv,
                type_name=type_name,
                repo_name=myrepo,
                root_config=root_config,
                installed=installed,
                operation=operation,
            )
        )

        if pkg is not None:
            return pkg

        tree_type = depgraph.pkg_tree_map[type_name]
        db = root_config.trees[tree_type].dbapi
        db_keys = list(self.trees[root_config.root][tree_type].dbapi._aux_cache_keys)
        metadata = zip(db_keys, db.aux_get(cpv, db_keys, myrepo=myrepo))
        pkg = Package(
            built=(type_name != "ebuild"),
            cpv=cpv,
            installed=installed,
            metadata=metadata,
            root_config=root_config,
            type_name=type_name,
        )
        self._pkg_cache[pkg] = pkg
        return pkg

    def _will_buildpkgonly(self, pkg: Package):
        if isinstance(pkg, Package) and pkg.operation == "merge":
            deps = self._buildpkgonly_bdeps
            return deps is not None and pkg not in deps
        else:
            return False
