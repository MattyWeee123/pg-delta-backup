"""pgdelta.threadnames: each thread gets its Python name in the OS (Linux, before Python 3.14)."""

import sys
import threading
import unittest
from unittest import mock

from pgdelta import threadnames


class ThreadNameTests(unittest.TestCase):
    def test_threads_are_named_in_the_os_where_it_applies(self):
        current = threading.Thread.run
        self.addCleanup(setattr, threading.Thread, 'run', current)
        # Another test (the command line's) may have installed the names already: start from the plain run.
        threading.Thread.run = getattr(current, 'pgdelta_original', current)
        calls = []

        class Libc:
            @staticmethod
            def prctl(option, name, *rest):
                calls.append((option, name.value))

        with mock.patch.object(threadnames.sys, 'platform', 'linux'), \
                mock.patch.object(threadnames.sys, 'version_info', (3, 13, 5)), \
                mock.patch.object(threadnames.ctypes, 'CDLL', return_value=Libc()):
            self.assertTrue(threadnames.install())
            self.assertTrue(threadnames.install())  # once only
        thread = threading.Thread(target=lambda: None, name='pgdelta-stall-watch')
        thread.start()
        thread.join()
        self.assertEqual(calls, [(threadnames.PR_SET_NAME, b'pgdelta-stall-w')])

    def test_nothing_changes_elsewhere(self):
        with mock.patch.object(threadnames.sys, 'platform', 'darwin'):
            self.assertFalse(threadnames.install())
        with mock.patch.object(threadnames.sys, 'platform', 'linux'), \
                mock.patch.object(threadnames.sys, 'version_info', (3, 14, 0)):
            self.assertFalse(threadnames.install())


if __name__ == '__main__':
    unittest.main()
