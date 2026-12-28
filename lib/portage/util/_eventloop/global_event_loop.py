# Copyright 2012-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

__all__ = ("global_event_loop",)

import asyncio
import os
import signal
import threading
import weakref

import portage


class _EventLoop(asyncio.SelectorEventLoop):
    """
    The event loop that global_event_loop() creates. Unlike a loop
    made by asyncio.run(), it lives as long as its thread does, so that
    synchronous code can call run_until_complete() on it any number of
    times and find its tasks, readers and timers still there.
    """

    def __init__(self):
        super().__init__()
        self._portage_wakeup_fd = -1
        # Used to drop recursive calls to close.
        self._portage_closing = False

        if portage._internal_caller:
            self.set_exception_handler(_internal_caller_exception_handler)

    def run_until_complete(self, future):
        """
        Suppress spurious error messages like the following reported in
        bug 655656, by taking away the signal wakeup fd for as long as
        the loop is not running to drain it:

            Exception ignored when trying to write to the signal wakeup fd:
            BlockingIOError: [Errno 11] Resource temporarily unavailable

        In order to avoid potential interference with API consumers, this
        is only done when portage._internal_caller is True.
        """
        if not portage._internal_caller:
            return super().run_until_complete(future)

        if self._portage_wakeup_fd != -1:
            signal.set_wakeup_fd(self._portage_wakeup_fd)
            self._portage_wakeup_fd = -1
            # Account for any signals that may have arrived between
            # set_wakeup_fd calls.
            os.kill(portage.getpid(), signal.SIGCHLD)
        try:
            return super().run_until_complete(future)
        finally:
            try:
                self._portage_wakeup_fd = signal.set_wakeup_fd(-1)
            except ValueError:
                # This is intended to fail when not called in the main thread.
                pass

    def close(self):
        """
        Before closing, run the coroutine exit handlers that
        portage.process.atexit_register() added for this loop, with the
        loop running so that anything attached can clean itself up (like
        the socks5 ProxyManager for bug 925240).
        """
        if self._portage_closing or self.is_closed():
            return
        self._portage_closing = True
        try:
            if portage.process._coroutine_exithandlers.get(self):
                self.run_until_complete(portage.process.run_coroutine_exitfuncs())
            super().close()
        finally:
            self._portage_closing = False


def _internal_caller_exception_handler(loop, context):
    """
    An exception handler which kills the process with SIGTERM after
    reporting an unhandled exception.

    In order to avoid potential interference with API consumers, this
    is only used when portage._internal_caller is True.
    """
    loop.default_exception_handler(context)
    if "exception" in context:
        # Normally emerge will wait for all coroutines to complete
        # after SIGTERM has been received. However, an unhandled
        # exception will prevent the interrupted coroutine from
        # completing, therefore use the default SIGTERM handler
        # in order to ensure that emerge exits immediately (though
        # uncleanly).
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(portage.getpid(), signal.SIGTERM)


# The loop of each thread.
_local = threading.local()

# Every loop that this process created, for _close_loops().
_loops = weakref.WeakSet()
_loops_lock = threading.Lock()

# Loops inherited through fork. These must never be finalized, since
# closing one unregisters the parent's file descriptors from the epoll
# instance that they share.
_inherited_loops = []


def _forget_loops():
    """
    Forget the loops inherited through fork, since they share their
    selectors with the parent process.
    """
    global _local, _loops, _loops_lock
    _inherited_loops.extend(_loops)
    _local = threading.local()
    _loops = weakref.WeakSet()
    _loops_lock = threading.Lock()


os.register_at_fork(after_in_child=_forget_loops)


def global_event_loop(create=True):
    """
    Return the event loop to use in the current context: the running
    loop if there is one, and otherwise a loop which belongs to the
    current thread and which is created on first use.

    @type create: bool
    @param create: If False, return None instead of creating a loop for
        the current thread.
    @rtype: asyncio.AbstractEventLoop or None
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        pass

    loop = getattr(_local, "loop", None)
    if loop is None or loop.is_closed():
        if not create:
            return None
        loop = _local.loop = _EventLoop()
        with _loops_lock:
            _loops.add(loop)

    # Make this the loop that asyncio uses when it is not told which
    # one to use. This is repeated on every call because asyncio.run()
    # clears the setting when it returns.
    asyncio.set_event_loop(loop)
    return loop


def _close_loops():
    """
    Close the loops that this process created and that are still open,
    which runs their coroutine exit handlers.
    """
    with _loops_lock:
        loops = list(_loops)

    for loop in loops:
        if not loop.is_running():
            loop.close()


portage.process.atexit_register(_close_loops)
