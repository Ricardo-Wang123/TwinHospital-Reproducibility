"""Request pacing applies to remote shared accounts, not to operator-run loopback endpoints."""
import unittest

from sandbox.experiments.linked.provider_profile import is_loopback
from sandbox.experiments.linked.run_batch import (
    SHARED_ACCOUNT_INTERVAL_SECONDS, SHARED_ACCOUNT_WORKERS, shared_api_pacing,
)

LOOPBACK = ('http://127.0.0.1:18000', 'http://localhost:11434/', 'http://[::1]:8000')
REMOTE = ('https://api.example.test/v1', 'http://127.0.0.1.example.test:8000', 'https://10.0.0.5/v1')


class LoopbackEndpointTest(unittest.TestCase):
    def test_loopback_hosts_are_recognized(self):
        for endpoint in LOOPBACK:
            self.assertTrue(is_loopback(endpoint), endpoint)

    def test_other_hosts_and_missing_endpoints_are_not_loopback(self):
        for endpoint in (*REMOTE, '', None):
            self.assertFalse(is_loopback(endpoint), endpoint)


class SharedApiPacingTest(unittest.TestCase):
    def test_remote_endpoint_is_paced_only_above_five_workers(self):
        for endpoint in REMOTE:
            self.assertEqual(shared_api_pacing(SHARED_ACCOUNT_WORKERS, endpoint), 0.0)
            self.assertEqual(shared_api_pacing(SHARED_ACCOUNT_WORKERS + 1, endpoint),
                             SHARED_ACCOUNT_INTERVAL_SECONDS)
            self.assertEqual(shared_api_pacing(32, endpoint), 1.0)

    def test_loopback_endpoint_is_never_paced(self):
        for endpoint in LOOPBACK:
            for workers in (1, SHARED_ACCOUNT_WORKERS + 1, 32):
                self.assertEqual(shared_api_pacing(workers, endpoint), 0.0)


if __name__ == '__main__':
    unittest.main()
