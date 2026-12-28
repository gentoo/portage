# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

import asyncio
import os
import threading
import warnings

from portage.tests import TestCase
from portage.util._eventloop.global_event_loop import global_event_loop


class GlobalEventLoopTestCase(TestCase):
    def test_same_loop_for_thread(self):
        loop = global_event_loop()
        self.assertIsInstance(loop, asyncio.AbstractEventLoop)
        self.assertIs(global_event_loop(), loop)
        self.assertIs(global_event_loop(create=False), loop)

    def test_running_loop(self):
        """
        Inside a running loop, global_event_loop() must return that
        loop, whoever created it.
        """
        mainloop = global_event_loop()

        async def get_loop():
            return global_event_loop(), asyncio.get_running_loop()

        self.assertEqual(mainloop.run_until_complete(get_loop()), (mainloop,) * 2)

        loop, running_loop = asyncio.run(get_loop())
        self.assertIs(loop, running_loop)
        self.assertIsNot(loop, mainloop)

    def test_main_loop_after_asyncio_run(self):
        """
        asyncio.run() leaves the thread without a current event loop.
        global_event_loop() must return the thread's loop again
        afterwards, and make it the current one.
        """
        mainloop = global_event_loop()

        async def noop():
            pass

        asyncio.run(noop())

        self.assertIs(global_event_loop(), mainloop)
        self.assertFalse(mainloop.is_closed())
        self.assertIs(asyncio.get_event_loop(), mainloop)

    def test_thread_loop(self):
        mainloop = global_event_loop()
        result = []

        def target():
            result.append(global_event_loop(create=False))
            loop = global_event_loop()
            result.append(loop)
            result.append(loop.run_until_complete(asyncio.sleep(0, "done")))
            loop.close()
            result.append(global_event_loop(create=False))

        thread = threading.Thread(target=target)
        thread.start()
        thread.join()

        none, loop, done, closed = result
        self.assertIsNone(none)
        self.assertIsNot(loop, mainloop)
        self.assertEqual(done, "done")
        self.assertTrue(loop.is_closed())
        self.assertIsNone(closed)
        self.assertIs(global_event_loop(), mainloop)

    def test_deprecated_alias(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            from portage.util.futures import asyncio as alias

        self.assertIs(alias, asyncio)
        self.assertIn(DeprecationWarning, [w.category for w in caught])

    def test_fork(self):
        """
        A loop inherited through fork shares its selector with the
        parent, so the child must get a loop of its own.
        """
        mainloop = global_event_loop()
        pr, pw = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(pr)
                ok = global_event_loop(create=False) is None
                loop = global_event_loop()
                ok = ok and loop is not mainloop
                ok = ok and loop.run_until_complete(asyncio.sleep(0, True))
                os.write(pw, b"1" if ok else b"0")
            finally:
                os._exit(0)
        os.close(pw)
        with open(pr, "rb") as f:
            self.assertEqual(f.read(), b"1")
        os.waitpid(pid, 0)
        self.assertIs(global_event_loop(), mainloop)
