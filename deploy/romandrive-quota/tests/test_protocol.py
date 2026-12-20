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

    def test_arbitrary_operations_and_extra_fields_are_rejected(self):
        invalid = (
            b'{"op":"shell","command":"id"}\n',
            b'{"op":"status","path":"/"}\n',
            b'{"op":"set_quota","configured_bytes":true}\n',
            b'{"op":"set_quota","configured_bytes":1000000000001}\n',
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
