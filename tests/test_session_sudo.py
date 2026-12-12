import unittest
from unittest.mock import patch

from test_raw_inspection import de_common


class SessionSudoTests(unittest.TestCase):
    def test_admin_group_is_privileged(self):
        with patch.object(de_common, "is_admin", return_value=True), patch.object(de_common, "run") as run:
            self.assertIs(de_common.session_has_sudo("test"), True)
            run.assert_not_called()

    def test_direct_policy_grant_denial_and_errors(self):
        cases = [
            (0, "User test may run the following commands on school-pc:\n", True),
            (0, "User test is not allowed to run sudo on school-pc.\n", False),
            (0, "", None),
            (1, "User test is not allowed to run sudo on school-pc.\n", False),
            (1, "sudo: unable to open /etc/sudoers", None),
            (124, "", None),
        ]
        for code, output, expected in cases:
            with self.subTest(code=code, output=output):
                with patch.object(de_common, "is_admin", return_value=False), \
                        patch.object(de_common, "run", return_value=(code, output)):
                    self.assertIs(de_common.session_has_sudo("test"), expected)
