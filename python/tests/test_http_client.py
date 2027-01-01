import unittest
from koukou.http_client import fake_ip, public_ip


class FakeIpTests(unittest.TestCase):
    def test_clash_fake_ip_ranges_are_recognized(self):
        self.assertTrue(fake_ip('198.18.0.116'))
        self.assertTrue(fake_ip('2001:2::72'))
        self.assertFalse(fake_ip('203.0.113.10'))
        self.assertFalse(public_ip('198.18.0.116'))

    def test_public_ip_rejects_private_and_fake(self):
        self.assertFalse(public_ip('127.0.0.1'))
        self.assertFalse(public_ip('10.0.0.1'))
        self.assertTrue(public_ip('8.8.8.8'))


if __name__ == '__main__':
    unittest.main()
