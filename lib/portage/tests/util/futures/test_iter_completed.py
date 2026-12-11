# Copyright 2018-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

from portage.tests import TestCase
from portage.util._eventloop.global_event_loop import global_event_loop
from portage.util.futures import asyncio
from portage.util.futures.iter_completed import (
    async_iter_completed,
    iter_completed,
)


class IterCompletedTestCase(TestCase):
    def testIterCompleted(self):
        loop = global_event_loop()
        futures = [loop.create_future() for _ in range(3)]

        # Complete the futures in the reverse of the order they were
        # submitted in. Each one is completed only after the consumer has
        # received the one after it, so the order does not depend on timing.
        futures[2].set_result(2)

        # If iter_completed waited for the futures in submission order,
        # it would wait forever. Cancel them so that the test errors out
        # instead of hanging.
        def cancel_all():
            for future in futures:
                future.cancel()

        timeout = loop.call_later(10, cancel_all)

        # max_load=True disables the load limit, so all three futures are
        # waited on at once even when the load is high (pytest -n).
        received = []
        try:
            for future in iter_completed(
                futures, max_jobs=True, max_load=True, loop=loop
            ):
                i = future.result()
                received.append(i)
                if i > 0:
                    futures[i - 1].set_result(i - 1)
        finally:
            timeout.cancel()

        self.assertEqual(received, [2, 1, 0])

    def testAsyncCancel(self):
        loop = global_event_loop()
        input_futures = set()
        future_count = 3

        def future_generator():
            for i in range(future_count):
                future = loop.create_future()
                loop.call_soon(
                    lambda future: None if future.done() else future.set_result(None),
                    future,
                )
                input_futures.add(future)
                yield future

        for future_done_set in async_iter_completed(
            future_generator(), max_jobs=True, max_load=True, loop=loop
        ):
            future_done_set.cancel()
            break

        # With max_jobs=True, async_iter_completed should have executed
        # the generator until it raised StopIteration.
        self.assertEqual(future_count, len(input_futures))

        loop.run_until_complete(asyncio.wait(input_futures, loop=loop))

        # The futures may have results or they may have been cancelled
        # by TaskScheduler, and behavior varies depending on the python
        # interpreter.
        for future in input_futures:
            future.cancelled() or future.result()
