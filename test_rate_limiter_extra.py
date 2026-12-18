"""
My extra tests for rate_limiter.py (the public tests are in test_rate_limiter.py).

Most of these tests replace time.monotonic() with a mock, so each test can set
the current time by hand and check the README examples exactly, without
calling sleep(). fake_time.return_value is the current time in seconds.

Run with:  python -m unittest test_rate_limiter_extra
      or:  python -m pytest
"""

import sys
import threading
import unittest
from unittest import mock

from rate_limiter import RateLimiter


def check_a(limiter, limit, window_ms):
    """Send one request using policy A. (Policy B's arguments aren't used.)"""
    return limiter.check("alice", "/v1/chat", limit, window_ms, 0, 0)


def check_b(limiter, capacity, refill_rate):
    """Send one request using policy B. (Policy A's arguments aren't used.)"""
    return limiter.check("alice", "/v1/chat", 0, 0, capacity, refill_rate)


class TestPolicyA(unittest.TestCase):
    @mock.patch("time.monotonic")
    def test_readme_example_exact_limit(self, fake_time):
        limiter = RateLimiter("policy_a")

        fake_time.return_value = 0.0
        self.assertEqual(check_a(limiter, 2, 10000), (True, 1, 10000))

        fake_time.return_value = 3.0
        self.assertEqual(check_a(limiter, 2, 10000), (True, 0, 7000))

        fake_time.return_value = 3.5
        self.assertEqual(check_a(limiter, 2, 10000), (False, 0, 6500))

    @mock.patch("time.monotonic")
    def test_readme_example_recovery_after_expiry(self, fake_time):
        limiter = RateLimiter("policy_a")

        fake_time.return_value = 0.0
        check_a(limiter, 2, 120)
        check_a(limiter, 2, 120)

        # 140 ms later, both requests have left the 120 ms window
        fake_time.return_value = 0.14
        self.assertEqual(check_a(limiter, 2, 120), (True, 1, 120))

    @mock.patch("time.monotonic")
    def test_rejected_requests_do_not_count(self, fake_time):
        limiter = RateLimiter("policy_a")

        fake_time.return_value = 0.0
        self.assertEqual(check_a(limiter, 1, 1000), (True, 0, 1000))

        fake_time.return_value = 0.5
        self.assertEqual(check_a(limiter, 1, 1000), (False, 0, 500))

        # The first request expires at 1000 ms. If the rejected request had
        # been saved, it would still be in the window and block this one.
        fake_time.return_value = 1.0
        self.assertEqual(check_a(limiter, 1, 1000), (True, 0, 1000))

    @mock.patch("time.monotonic")
    def test_reset_time_is_truncated(self, fake_time):
        limiter = RateLimiter("policy_a")

        fake_time.return_value = 0.0
        check_a(limiter, 1, 1000)

        # 0.4 ms later there are 999.6 ms left, which should become 999
        fake_time.return_value = 0.0004
        self.assertEqual(check_a(limiter, 1, 1000), (False, 0, 999))


class TestPolicyB(unittest.TestCase):
    @mock.patch("time.monotonic")
    def test_readme_example_initial_burst(self, fake_time):
        limiter = RateLimiter("policy_b")
        fake_time.return_value = 0.0

        self.assertEqual(check_b(limiter, 3, 0.5), (True, 2, 0))
        self.assertEqual(check_b(limiter, 3, 0.5), (True, 1, 0))
        self.assertEqual(check_b(limiter, 3, 0.5), (True, 0, 0))
        self.assertEqual(check_b(limiter, 3, 0.5), (False, 0, 2000))

    @mock.patch("time.monotonic")
    def test_readme_example_partial_refill(self, fake_time):
        limiter = RateLimiter("policy_b")

        fake_time.return_value = 0.0
        for _ in range(3):
            check_b(limiter, 3, 0.5)  # empty the bucket

        # After 1.2 s the bucket has 0.6 tokens: not enough for a request
        fake_time.return_value = 1.2
        self.assertEqual(check_b(limiter, 3, 0.5), (False, 0, 800))

        # The rejection didn't spend anything, so 0.8 s later: 0.6 + 0.4 = 1 token
        fake_time.return_value = 2.0
        self.assertEqual(check_b(limiter, 3, 0.5), (True, 0, 0))

    @mock.patch("time.monotonic")
    def test_remaining_only_counts_whole_tokens(self, fake_time):
        limiter = RateLimiter("policy_b")

        fake_time.return_value = 0.0
        check_b(limiter, 3, 0.5)
        check_b(limiter, 3, 0.5)  # 1 token left

        # 1.2 s later there are 1.6 tokens. Spending one leaves 0.6,
        # which isn't a whole token, so remaining should be 0
        fake_time.return_value = 1.2
        self.assertEqual(check_b(limiter, 3, 0.5), (True, 0, 0))

    @mock.patch("time.monotonic")
    def test_bucket_never_goes_over_capacity(self, fake_time):
        limiter = RateLimiter("policy_b")

        fake_time.return_value = 0.0
        check_b(limiter, 2, 10)
        check_b(limiter, 2, 10)  # bucket is empty

        # 1 s at 10 tokens/s would be 10 tokens, but the bucket only holds 2
        fake_time.return_value = 1.0
        self.assertEqual(check_b(limiter, 2, 10), (True, 1, 0))
        self.assertEqual(check_b(limiter, 2, 10), (True, 0, 0))
        self.assertEqual(check_b(limiter, 2, 10), (False, 0, 100))

    @mock.patch("time.monotonic")
    def test_reset_time_is_truncated(self, fake_time):
        limiter = RateLimiter("policy_b")
        fake_time.return_value = 0.0

        check_b(limiter, 1, 1.5)
        # One token at 1.5 tokens/s takes 666.67 ms, which should become 666
        self.assertEqual(check_b(limiter, 1, 1.5), (False, 0, 666))


class TestThreadSafety(unittest.TestCase):
    def test_threads_cannot_go_over_the_limit(self):
        # Python normally switches between threads every 5 ms, which is long
        # enough for one thread to finish all of its requests alone. Switching
        # every microsecond makes the threads really overlap, so a missing
        # lock would actually cause wrong answers here.
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(0.000001)
        self.addCleanup(sys.setswitchinterval, old_interval)

        for strategy in ["policy_a", "policy_b"]:
            with self.subTest(strategy=strategy):
                limiter = RateLimiter(strategy)
                results = []
                start_line = threading.Barrier(8)  # all 8 threads start together

                def send_250_requests():
                    start_line.wait()
                    for _ in range(250):
                        result = limiter.check("alice", "/v1/chat", 500, 60000, 500, 0)
                        results.append(result)

                threads = [threading.Thread(target=send_250_requests) for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                # 8 threads x 250 = 2000 requests, but there are only 500 slots
                allowed_count = sum(1 for allowed, _, _ in results if allowed)
                self.assertEqual(allowed_count, 500)
                self.assertEqual(limiter.stats()["total_allowed"], 500)
                self.assertEqual(limiter.stats()["total_rejected"], 1500)


if __name__ == "__main__":
    unittest.main(verbosity=2)
