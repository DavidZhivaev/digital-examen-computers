import http.client
import json
import unittest
import urllib.error
from io import BytesIO
from unittest.mock import Mock, patch

from test_raw_inspection import de_common


class HeartbeatClientTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.invalid:8443/api/computers/device/heartbeat"
        self.payload = {"computer": "test", "online": True}
        for target, replacement in (
            ("urllib.request.getproxies", {}),
            ("de_common.computer", "test"),
            ("de_common.secret", "test-secret"),
        ):
            patcher = patch(target, return_value=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = de_common.HeartbeatClient()
        self.addCleanup(self.client.close)

    def response(self, status, body=b""):
        raw = f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        response = http.client.HTTPResponse(Mock(makefile=Mock(return_value=BytesIO(raw))))
        response.begin()
        return response

    def test_reuses_connection_and_reconnects_on_the_next_call(self):
        second = Mock(getresponse=Mock(return_value=self.response(200, b"{}")))
        first = Mock()
        first.getresponse.side_effect = [self.response(200, b"{}"), http.client.RemoteDisconnected()]
        with patch("de_common.http.client.HTTPSConnection", side_effect=[first, second]) as connect:
            self.assertEqual(self.client.send(self.url, self.payload, 6), {})
            with self.assertRaises(urllib.error.URLError):
                self.client.send(self.url, self.payload, 6)
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(first.request.call_count, 2)
            first.close.assert_called_once()
            self.assertEqual(self.client.send(self.url, self.payload, 6, identity="moved"), {})
            self.assertEqual(connect.call_count, 2)
        method, path, body, headers = second.request.call_args.args
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/api/computers/device/heartbeat")
        self.assertEqual(json.loads(body), self.payload)
        self.assertEqual(headers["X-de-computer"], "moved")
        self.assertEqual(headers["X-de-secret"], "test-secret")

    def test_http_statuses_reach_the_heartbeat_loop(self):
        for status in (403, 404, 409):
            with self.subTest(status=status):
                connection = Mock(getresponse=Mock(return_value=self.response(status)))
                with patch("de_common.http.client.HTTPSConnection", return_value=connection):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        self.client.send(self.url, self.payload, 6)
                self.assertEqual(caught.exception.code, status)
                connection.close.assert_called_once()
