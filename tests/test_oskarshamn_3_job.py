import os
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

os.environ.setdefault("NO_FETCH_REACTOR_DATA", "1")

from jobs import oskarshamn_3_job as job


class Oskarshamn3JobTests(unittest.TestCase):
    def test_parses_output_and_local_source_time(self):
        production_mw, observed_at = job.parse_oskarshamn_3_output(
            {"value": 1447, "valueDate": "2026-12-25T17:06:00"}
        )

        self.assertEqual(production_mw, 1447.0)
        self.assertEqual(
            observed_at,
            datetime(2026, 12, 25, 17, 6, tzinfo=ZoneInfo("Europe/Stockholm")),
        )

    def test_rejects_invalid_output(self):
        with self.assertRaises(ValueError):
            job.parse_oskarshamn_3_output({"value": float("nan"), "valueDate": "2026-12-25T17:06:00"})

    def test_source_failure_does_not_escape_optional_job(self):
        with patch.object(job, "fetch_oskarshamn_3_output", side_effect=RuntimeError("source offline")):
            job.oskarshamn_3_job()

    def test_writes_live_output_to_reactor_measurement(self):
        observed_at = datetime(2026, 12, 25, 17, 6, tzinfo=ZoneInfo("Europe/Stockholm"))
        with (
            patch.object(job, "fetch_oskarshamn_3_output", return_value=(1447.0, observed_at)),
            patch.object(job, "write_to_influx") as write_to_influx,
        ):
            job.oskarshamn_3_job()

        point, bucket = write_to_influx.call_args.args
        self.assertEqual(bucket, "reactor_operating_data")
        self.assertIn("block=O3", point.to_line_protocol())
        self.assertIn("MW=1447,", point.to_line_protocol())


if __name__ == "__main__":
    unittest.main()
