import importlib.util
import io
import json
import struct
from pathlib import Path
import unittest
from unittest.mock import patch
import zlib

PATH = Path(__file__).resolve().parents[1] / "screens" / "support.py"
SPEC = importlib.util.spec_from_file_location("support_receiver", PATH)
support = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(support)


class Handler:
    def __init__(self, value=None, server=False):
        data = json.dumps(value).encode() if value is not None else b""
        self.headers = {"Content-Length": str(len(data))}
        self.rfile = io.BytesIO(data)
        self.server = server

    def allowed(self, _command):
        return self.server

    def reply(self, status, value):
        self.status = status
        self.value = value


class SupportTests(unittest.TestCase):
    def setUp(self):
        support.SESSIONS.clear()
        self.commands = []

    def request(self, action, *, value=None, computer="1k-101-1", owner="a" * 64, session="",
                server=True, agent=None, attachment="", background=""):
        handler = Handler(value, server)
        query = {"computer": [computer], "owner": [owner], "session": [session], "attachment": [attachment]}
        query["background"] = [background]
        post = action in {"open", "input", "state-in", "close"}
        assert support.handle(handler, "/support/" + action, query, post,
                              lambda name, command: self.commands.append((name, command)), lambda name: name,
                              lambda name: name == agent)
        return handler.status, handler.value

    def test_consent_and_session_binding(self):
        status, opened = self.request("open", value={"login": "student"})
        self.assertEqual(status, 200)
        sid = opened["session"]
        self.assertEqual(self.commands[0][1]["login"], "student")
        events = {"seq": 1, "events": [{"kind": "key", "code": "KeyA", "down": True}]}
        self.assertEqual(self.request("input", value=events, session=sid)[0], 409)
        self.assertEqual(self.request("state-in", value={"status": "active"}, session=sid)[0], 403)
        self.assertEqual(self.request("state-in", value={"status": "active"}, session=sid,
                                      agent="1k-101-1")[1]["status"], "active")
        self.assertEqual(self.request("input", value=events, session=sid, owner="b" * 64)[0], 404)
        self.assertEqual(self.request("input", value=events, session=sid)[0], 200)
        self.assertEqual(self.request("input", value=events, session=sid)[0], 200)
        self.assertEqual(self.request("poll", session=sid, agent="1k-101-1")[1]["events"], events["events"])
        self.assertEqual(self.request("close", session=sid)[1]["status"], "closed")
        self.assertEqual(self.request("poll", session=sid, agent="1k-101-1")[1]["events"], [])
        self.assertEqual(self.request("input", value=events, session=sid)[0], 409)

    def test_viewer_lease_and_background_deadline(self):
        state = support.Session("1k-101-1", "a" * 64, "b" * 32)
        state.status = "active"
        state.started = state.touched = 1000
        state.expire(1019)
        self.assertEqual(state.status, "active")
        state.expire(1021)
        self.assertEqual(state.status, "expired")

        _, opened = self.request("open", value={"login": "student", "request_id": "c" * 32})
        sid = opened["session"]
        state = support.SESSIONS[sid]
        state.status = "active"
        with patch.object(support, "send_frame", side_effect=lambda handler, *_: handler.reply(200, {})) as send:
            self.request("frame-out", session=sid, attachment="b" * 32, background="1")
            self.assertIsNone(state.background_since)
            self.request("frame-out", session=sid, attachment="c" * 32, background="1")
            self.assertIsNotNone(state.background_since)
            self.request("frame-out", session=sid, attachment="c" * 32)
            self.assertIsNone(state.background_since)
            self.request("frame-out", session=sid, attachment="c" * 32, background="1")
            with patch.object(support.time, "monotonic", return_value=state.background_since + 600):
                self.request("frame-out", session=sid, attachment="c" * 32)
            self.assertEqual(send.call_count, 5)
        self.assertEqual(state.status, "inactive")

    def test_late_close_cannot_end_replacement_tab(self):
        _, opened = self.request("open", value={"login": "student", "request_id": "a" * 32})
        sid = opened["session"]
        self.request("open", value={"login": "student", "request_id": "b" * 32})
        self.assertEqual(self.request("close", session=sid, attachment="a" * 32)[0], 404)
        self.assertEqual(self.request("close", session=sid, attachment="b" * 32)[1]["status"], "closed")

    def test_h264_negotiation_and_restart_from_recent_keyframe(self):
        status, opened = self.request("open", value={"login": "student", "h264": True})
        self.assertEqual(status, 200)
        self.assertTrue(self.commands[0][1]["h264"])
        state = support.SESSIONS[opened["session"]]
        key = b"AVC\x01\x00\x00\x01\x65"
        delta = b"AVC\x00\x00\x00\x01\x41"
        self.assertFalse(support.store_frame(support.Session("pc", "owner", ""), key, b""))
        self.assertFalse(support.store_frame(state, delta, b""))
        for frame in [key, *([delta] * 4), key, *([delta] * 4), key, delta]:
            self.assertTrue(support.store_frame(state, frame, b""))
        self.assertEqual(support.frame_after(state, 0), (11, key))
        self.assertEqual(support.frame_after(state, 4), (11, key))
        self.assertEqual(support.frame_after(state, 11), (12, delta))
        self.assertEqual(support.frame_after(state, 12), (12, b""))
        state.finish()
        self.assertFalse(state.video)

    def test_frame_packets_cross_http_chunk_boundaries(self):
        first = struct.pack("!II", 3, 0) + b"jpg"
        second = struct.pack("!II", 2, 3) + b"xx"
        chunks = [first[:5], first[5:] + struct.pack("!II", 0, 0) + second[:3], second[3:]]
        stream = io.BytesIO(b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks) + b"0\r\n\r\n")
        self.assertEqual(list(support.stream_packets(stream)), [(b"jpg", 0), (b"", 0), (b"xx", 3)])

    def test_masked_websocket_frame_and_close(self):
        packet = struct.pack("!I", 150) + bytes(150)
        mask = b"1234"
        encoded = bytes(value ^ mask[i % 4] for i, value in enumerate(packet))
        data = struct.pack("!BBH", 0x82, 0xfe, len(packet)) + mask + encoded + b"\x88\x80"
        self.assertEqual(list(support.websocket_packets(io.BytesIO(data))), [(bytes(150), 150)])
        with self.assertRaises(ValueError):
            list(support.websocket_packets(io.BytesIO(b"\x82")))

    def test_out_of_order_uploads_keep_independent_delta_bases(self):
        state = support.Session('1k-101-1', 'a' * 64, 'b' * 32)
        first = b"\xff\xd8first\xff\xd9"
        second = b"\xff\xd8other\xff\xd9"
        third = b"\xff\xd8third\xff\xd9"
        support.accept_upload({'X-De-Frame-Lane': '2', 'X-De-Capture-Id': '2'}, state, second, {})
        support.accept_upload({'X-De-Frame-Lane': '1', 'X-De-Capture-Id': '1'}, state, first, {})
        self.assertEqual((state.version, state.frame), (1, second))
        changed = zlib.compress(bytes(a ^ b for a, b in zip(first, third)))
        headers = {'X-De-Frame-Lane': '1', 'X-De-Capture-Id': '3', 'X-De-Frame-Delta': '1',
                   'X-De-Frame-Length': str(len(third))}
        support.accept_upload(headers, state, changed, {})
        self.assertEqual((state.version, state.frame, state.delta), (2, third, b''))

    def test_repeated_open_reuses_session_without_another_prompt(self):
        payload = {"login": "student", "request_id": "c" * 32}
        status, opened = self.request("open", value=payload)
        self.assertEqual(status, 200)
        self.assertEqual(self.request("open", value=payload), (200, opened))
        self.assertEqual(self.request("open", value=payload, owner="b" * 64)[0], 409)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.request("open", value={**payload, "request_id": "d" * 32})[1], opened)
        self.assertEqual(len(self.commands), 1)

    def test_active_assistance_resumes_for_same_operator(self):
        payload = {"login": "student", "request_id": "c" * 32}
        sid = self.request("open", value=payload)[1]["session"]
        self.request("state-in", value={"status": "active"}, session=sid, agent="1k-101-1")
        self.request("input", value={"seq": 1, "events": [{"kind": "key", "code": "KeyA", "down": True}]},
                     session=sid)
        resumed = self.request("open", value={**payload, "request_id": "d" * 32})[1]
        self.assertEqual(resumed, {"session": sid, "input_seq": 1})
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.request("poll", session=sid, agent="1k-101-1")[1]["events"], [{"kind": "release"}])
        self.assertEqual(support.busy_owner("1k-101-1"), "a" * 64)
        self.assertEqual(self.request("open", value=payload, owner="b" * 64)[0], 409)
        events = {"seq": 2, "events": [{"kind": "release"}]}
        self.assertEqual(self.request("open", value=payload)[1]["session"], sid)
        self.assertEqual(self.request("input", value=events, session=sid, attachment="c" * 32)[0], 404)
        self.assertEqual(self.request("input", value={**events, "seq": 3}, session=sid, attachment="d" * 32)[0], 409)
        self.assertEqual(self.request("input", value=events, session=sid, attachment="d" * 32)[0], 200)

    def test_one_pending_prompt_and_lease_expiry(self):
        sid = self.request("open", value={"login": "student"})[1]["session"]
        self.assertEqual(self.request("open", value={"login": "student"}, owner="b" * 64)[0], 409)
        support.SESSIONS[sid].touched -= support.LEASE + 1
        self.assertEqual(self.request("poll", session=sid, agent="1k-101-1")[1]["status"], "expired")
        privacy = self.request("state", session=sid)[1]
        self.assertIsNone(privacy["clipboard"])
        self.assertEqual(self.request("open", value={"login": "student"}, owner="b" * 64)[0], 200)
