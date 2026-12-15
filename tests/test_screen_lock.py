from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_raw_inspection import de_common
import de_screen_lock


class ScreenLockTests(TestCase):
    def setUp(self):
        self.state = de_screen_lock.ScreenLock("2k-419-6")
        self.session = {"Id": "12", "User": "1000", "Name": "student", "Type": "x11",
                        "Class": "user", "Seat": "seat0", "LockedHint": "no"}
        self.answer = {"ok": True, "computer": "2k-419-6", "screen_lock_probe": "current", "screen_locked": True}

    def test_only_matching_fresh_answer_can_start(self):
        process = Mock()
        process.poll.return_value = None
        with patch.object(de_screen_lock, "eligible_session", return_value=self.session), \
                patch.object(de_screen_lock, "launch", return_value=process) as launch, \
                patch.object(de_screen_lock.de_freeze, "frozen", return_value=False), \
                patch.object(de_screen_lock.threading, "Thread"):
            for answer in ({}, dict(self.answer, screen_locked=1),
                           dict(self.answer, screen_lock_probe="old"), dict(self.answer, computer="2k-419-7")):
                self.state.receive(answer, "current")
            launch.assert_not_called()
            self.state.receive(self.answer, "current")
            launch.assert_called_once_with(self.session)
            self.state.receive({}, "next")
            process.stdin.close.assert_not_called()
            self.state.receive(dict(self.answer, screen_lock_probe="next", screen_locked=False), "next")
            process.stdin.close.assert_called_once()
            self.assertIsNone(self.state.process)

    def test_freeze_closes_even_if_response_says_lock(self):
        self.state.process = Mock()
        with patch.object(de_screen_lock.de_freeze, "frozen", return_value=True):
            process = self.state.process
            self.state.receive(self.answer, "current")
            process.stdin.close.assert_called_once()
            self.assertIsNone(self.state.process)

    def test_exclusions_and_sudo_uncertainty(self):
        with patch.object(de_screen_lock.de_freeze, "frozen", return_value=False), \
                patch.object(de_screen_lock.socket, "gethostname", return_value="m1580-2-419-6") as hostname, \
                patch.object(de_screen_lock.pwd, "getpwnam", return_value=SimpleNamespace(
                    pw_uid=1000, pw_name="student")), \
                patch.object(de_common, "screen_session", return_value=self.session) as session, \
                patch.object(de_common, "session_has_sudo", return_value=False) as sudo:
            self.assertEqual(de_screen_lock.eligible_session(self.state.computer), self.session)
            for privilege in (True, None):
                sudo.return_value = privilege
                self.assertIsNone(de_screen_lock.eligible_session(self.state.computer))
            sudo.return_value = False
            for value, computer in (("m1580-2-419-0", "2k-419-0"), ("p1580-2-419-6", "p2k-419-6")):
                hostname.return_value = value
                self.assertIsNone(de_screen_lock.eligible_session(computer))
            hostname.return_value = "m1580-2-419-6"
            session.return_value = dict(self.session, Class="greeter")
            self.assertIsNone(de_screen_lock.eligible_session(self.state.computer))
