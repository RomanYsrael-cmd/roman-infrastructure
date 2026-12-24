import unittest

from romandrive_quota.protocol import ProtocolError, parse_request


class ProtocolTests(unittest.TestCase):
    def test_status_is_exact_allowlisted_request(self):
        self.assertEqual(parse_request(b'{"op":"status"}\n'), {"op": "status"})

    def test_set_quota_accepts_only_integer_bytes(self):
        self.assertEqual(
            parse_request(b'{"op":"set_quota","configured_bytes":300000000000}\n'),
            {"op": "set_quota", "configured_bytes": 300000000000},
        )

    def test_write_reservations_accept_only_fixed_scope_operations(self):
        self.assertEqual(
            parse_request(b'{"op":"reserve_write","reserved_bytes":1024}\n'),
            {"op": "reserve_write", "reserved_bytes": 1024},
        )
        self.assertEqual(
            parse_request(b'{"op":"reserve_write","reserved_bytes":null}\n'),
            {"op": "reserve_write", "reserved_bytes": None},
        )
        self.assertEqual(parse_request(b'{"op":"reserve_all_write"}\n'), {"op": "reserve_all_write"})
        self.assertEqual(
            parse_request(b'{"op":"release_write","lease_id":"0123456789abcdef0123456789abcdef"}\n'),
            {"op": "release_write", "lease_id": "0123456789abcdef0123456789abcdef"},
        )
        self.assertEqual(
            parse_request(b'{"op":"renew_write","lease_id":"0123456789abcdef0123456789abcdef"}\n'),
            {"op": "renew_write", "lease_id": "0123456789abcdef0123456789abcdef"},
        )
        self.assertEqual(
            parse_request(b'{"op":"grow_write","lease_id":"0123456789abcdef0123456789abcdef","additional_bytes":4096}\n'),
            {"op": "grow_write", "lease_id": "0123456789abcdef0123456789abcdef", "additional_bytes": 4096},
        )
        self.assertEqual(
            parse_request(b'{"op":"consume_write","lease_id":"0123456789abcdef0123456789abcdef","consumed_bytes":4096}\n'),
            {"op": "consume_write", "lease_id": "0123456789abcdef0123456789abcdef", "consumed_bytes": 4096},
        )

    def test_arbitrary_operations_and_extra_fields_are_rejected(self):
        invalid = (
            b'{"op":"shell","command":"id"}\n',
            b'{"op":"status","path":"/"}\n',
            b'{"op":"set_quota","configured_bytes":true}\n',
            b'{"op":"set_quota","configured_bytes":1000000000001}\n',
            b'{"op":"reserve_write","reserved_bytes":true}\n',
            b'{"op":"reserve_write","reserved_bytes":0}\n',
            b'{"op":"grow_write","lease_id":"0123456789abcdef0123456789abcdef","additional_bytes":true}\n',
            b'{"op":"grow_write","lease_id":"0123456789abcdef0123456789abcdef","additional_bytes":0}\n',
            b'{"op":"consume_write","lease_id":"0123456789abcdef0123456789abcdef","consumed_bytes":false}\n',
            b'{"op":"consume_write","lease_id":"0123456789abcdef0123456789abcdef","consumed_bytes":0}\n',
            b'{"op":"reserve_all_write","path":"/srv/data"}\n',
            b'{"op":"release_write","lease_id":"../etc/passwd"}\n',
            b'{"op":"renew_write","lease_id":"../etc/passwd"}\n',
            b'{"op":"renew_write","lease_id":"0123456789abcdef0123456789abcdef","path":"/"}\n',
            b'{"op":"status"}',
        )
        for request in invalid:
            with self.subTest(request=request), self.assertRaises(ProtocolError):
                parse_request(request)

    def test_oversized_request_is_rejected(self):
        with self.assertRaises(ProtocolError):
            parse_request(b'{"op":"status","padding":"' + b"x" * 600 + b'"}\n')

    def test_duplicate_json_fields_are_rejected(self):
        with self.assertRaises(ProtocolError):
            parse_request(b'{"op":"status","op":"set_quota","configured_bytes":1}\n')


if __name__ == "__main__":
    unittest.main()
