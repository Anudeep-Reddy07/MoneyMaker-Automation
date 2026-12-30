import os
import sqlite3
import subprocess
import sys
import unittest
import tempfile
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "next_publish_slot.py"


class TestNextPublishSlot(unittest.TestCase):
    def run_script(self, now, slots=None, lead=None):
        env = os.environ.copy()
        env["ANIMAL_DB_PATH"] = str(Path(tempfile.gettempdir()) / "missing-publish-slot-test" / "db.sqlite")
        env.pop("PUBLISH_SLOTS_IST", None)
        env.pop("PUBLISH_MIN_LEAD_MINUTES", None)
        if slots is not None:
            env["PUBLISH_SLOTS_IST"] = slots
        if lead is not None:
            env["PUBLISH_MIN_LEAD_MINUTES"] = str(lead)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--now", now],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_default_publish_slots_from_scheduled_start_times(self):
        cases = {
            "2026-11-30T03:07:00Z": "2026-11-30T05:00:00Z",
            "2026-11-30T05:37:00Z": "2026-11-30T07:30:00Z",
            "2026-11-30T08:07:00Z": "2026-11-30T10:00:00Z",
            "2026-11-30T10:37:00Z": "2026-11-30T12:30:00Z",
            "2026-11-30T04:07:00Z": "2026-11-30T05:00:00Z",
            "2026-11-30T12:45:00Z": "2026-12-01T05:00:00Z",
            "2026-01-31T12:45:00Z": "2026-02-01T05:00:00Z",
            "2026-12-31T12:45:00Z": "2027-01-01T05:00:00Z",
        }
        for now, expected in cases.items():
            with self.subTest(now=now):
                result = self.run_script(now)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")
                self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_custom_slots_and_lead(self):
        result = self.run_script(
            "2026-11-30T03:07:00Z", slots="09:00,11:15", lead=90
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "2026-11-30T05:45:00Z\n")

    def test_two_daily_slots(self):
        cases = {
            "2026-12-31T10:37:00Z": "2026-12-31T12:30:00Z",  # 18:00 IST same day
            "2026-12-31T15:37:00Z": "2026-12-31T18:00:00Z",  # 23:30 IST
            "2026-12-31T12:07:00Z": "2026-12-31T12:30:00Z",  # delayed, still 18:00
            "2026-12-31T12:15:00Z": "2026-12-31T18:00:00Z",  # inside the 20 min lead
        }
        for now, expected in cases.items():
            with self.subTest(now=now):
                result = self.run_script(now, slots="18:00,23:30", lead=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")

    def test_two_daily_slots_successive_reservations(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "slots.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.commit()
            conn.close()
            env = {
                **os.environ,
                "ANIMAL_DB_PATH": str(db),
                "PUBLISH_SLOTS_IST": "18:00,23:30",
                "PUBLISH_MIN_LEAD_MINUTES": "20",
            }
            command = [sys.executable, str(SCRIPT), "--now", "2026-12-31T10:37:00Z"]
            picked = []
            for _ in range(3):
                slot = subprocess.run(
                    command, check=True, capture_output=True, text=True, env=env
                ).stdout.strip()
                picked.append(slot)
                subprocess.run([*command, "--reserve", slot], check=True, env=env)
        self.assertEqual(
            picked,
            ["2026-12-31T12:30:00Z", "2026-12-31T18:00:00Z", "2027-01-01T12:30:00Z"],
        )

    def test_invalid_inputs_exit_one_with_stderr_message(self):
        cases = [
            {"slots": "10:60"},
            {"slots": ""},
            {"lead": -1},
            {"lead": "not-a-number"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                result = self.run_script("2026-11-30T03:07:00Z", **changes)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.strip())


if __name__ == "__main__":
    unittest.main()
