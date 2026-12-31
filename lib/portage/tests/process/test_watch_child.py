# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import os
import signal
import subprocess
from unittest import mock

from portage import process
from portage.tests import TestCase
from portage.util._eventloop.global_event_loop import global_event_loop


class WatchChildTestCase(TestCase):
    def _wait(self, args):
        loop = global_event_loop()
        popen = subprocess.Popen(args)
        try:
            proc = process.Process(popen.pid)
            # Two waiters must both see the exit status.
            first, second = loop.run_until_complete(
                self._wait_twice(proc),
            )
        finally:
            # The child has been reaped by now, so stop Popen from trying.
            popen.returncode = 0
        self.assertEqual(first, second)
        self.assertEqual(proc.returncode, first)
        return first

    @staticmethod
    async def _wait_twice(proc):
        loop = global_event_loop()
        first = loop.create_task(proc.wait())
        second = loop.create_task(proc.wait())
        return await first, await second

    def _check(self):
        self.assertEqual(self._wait(["true"]), 0)
        self.assertEqual(self._wait(["sh", "-c", "exit 3"]), 3)
        self.assertEqual(self._wait(["sh", "-c", "kill -TERM $$"]), -signal.SIGTERM)

    def testPidfd(self):
        if not hasattr(os, "pidfd_open"):
            self.skipTest("os.pidfd_open is not available")
        self._check()

    def testThreadFallback(self):
        with mock.patch.object(
            process.os, "pidfd_open", side_effect=OSError, create=True
        ):
            self._check()

    def testAlreadyReaped(self):
        popen = subprocess.Popen(["true"])
        popen.wait()
        proc = process.Process(popen.pid)
        self.assertEqual(global_event_loop().run_until_complete(proc.wait()), 255)
