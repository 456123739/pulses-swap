import threading
import unittest

from pulses_web.events import BusyError, EventBus, JobRunner


class JobBusyTests(unittest.TestCase):
    def test_second_submit_is_rejected_until_first_finishes(self):
        bus = EventBus()
        runner = JobRunner(bus)
        started = threading.Event()
        release = threading.Event()

        def slow(ctx):
            started.set()
            release.wait(2)
            return "ok"

        first = runner.submit("first", slow)
        self.assertTrue(started.wait(1))
        with self.assertRaises(BusyError):
            runner.submit("second", lambda ctx: None)
        release.set()
        while runner.get_status(first)["status"] not in ("done", "error"):
            pass
        second = runner.submit("third", lambda ctx: "ok")
        while runner.get_status(second)["status"] not in ("done", "error"):
            pass
        self.assertEqual(runner.get_status(second)["result"], "ok")

    def test_failed_job_releases_busy(self):
        bus = EventBus()
        runner = JobRunner(bus)

        def fail(ctx):
            raise ValueError("boom")

        first = runner.submit("bad", fail)
        while runner.get_status(first)["status"] not in ("done", "error"):
            pass
        second = runner.submit("good", lambda ctx: 1)
        while runner.get_status(second)["status"] not in ("done", "error"):
            pass
        self.assertEqual(runner.get_status(second)["status"], "done")


if __name__ == "__main__":
    unittest.main()
