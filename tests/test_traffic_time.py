import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_raw_inspection import ROOT, de_common
import de_support


class TrafficTimeTests(unittest.TestCase):
    def setUp(self):
        self.cli = runpy.run_path(str(ROOT / "bin/de"))

    def test_duration_units(self):
        parse = self.cli["traffic_duration"]
        for value in ("120s", "120с", "2m", "2м", "2 мин", "120"):
            self.assertEqual(parse(value), 120)
        for value in ("1h", "1ч", "1 час"):
            self.assertEqual(parse(value), 3600)
        for value in ("0s", "-10м", "3x"):
            with self.assertRaises(argparse.ArgumentTypeError):
                parse(value)

    def test_ten_segments_use_arithmetic_mean_of_four_samples(self):
        measure = self.cli["traffic_time"]
        clock = [0.0]
        requests = []

        def control(_):
            requests.append(clock[0])
            step = len(requests) - 1
            segment, substep = divmod(step, 4)
            tx = round((segment * 6 + sum(range(substep + 1))) * 375_000)
            return {"traffic": [1, clock[0], tx, 0]}

        def sleep(seconds):
            clock[0] += seconds

        fake_time = SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0],
                                    sleep=sleep, strftime=lambda *_: "00:00:00",
                                    localtime=lambda value: value)
        out = io.StringIO()
        with patch.dict(measure.__globals__, {"control": control, "time": fake_time}), redirect_stdout(out):
            measure(120)
        self.assertEqual(requests, list(range(0, 121, 3)))
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines[2:-1]), 10)
        for line in lines[2:-1]:
            self.assertEqual(line.split()[2:], ["12.00", "1.500", "0.000", "1.500"])
        self.assertEqual(lines[-1], "Среднее за 120.00 с: 1.500 Мбит/с")

    def test_history_expires_after_five_minutes(self):
        with TemporaryDirectory() as directory, patch.object(de_common, "RUN_DIR", directory), \
                patch.object(de_support.time, "time", return_value=1000) as time_now:
            path = Path(directory) / "support-traffic.json"
            path.write_text(json.dumps([[699, 3, 40, 20], [702, 3, 50, 30]]))
            traffic = de_support.SupportTraffic()
            traffic.retain([1000, 3, 60, 40])
            self.assertEqual([row[0] for row in json.loads(path.read_text())], [702, 1000])
            time_now.return_value = 1300
            traffic.retain()
            self.assertEqual(json.loads(path.read_text()), [])
