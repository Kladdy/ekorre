import unittest
from datetime import datetime, timezone

from umm import (
    _extract_event_from_description_html,
    _extract_events_from_message_api,
    build_umm_rss_url,
)


class OskarshamnUmmTests(unittest.TestCase):
    def test_rss_query_includes_okg_messages(self):
        url = build_umm_rss_url(event_stop_utc=datetime(2026, 12, 25, tzinfo=timezone.utc))

        self.assertIn("&companies=N01488", url)

    def test_extracts_oskarshamn_g3_event_from_rss_description(self):
        description = """
            <table><tr><th>Status:</th><td>Active</td></tr></table>
            <h3>Production Units</h3>
            <table>
              <tr>
                <th>Unit Name</th><th>Unit EIC</th><th>Area</th>
                <th>Installed Capacity</th><th>Available Capacity</th>
                <th>Unavailable Capacity</th><th>Fuel Type</th>
                <th>Power Feed-In</th><th>From</th><th>To</th>
              </tr>
              <tr><td>Oskarshamn 3</td><td>unit-eic</td><td>SE3</td>
                <td>1400 MW</td><td></td><td></td><td>Nuclear</td><td></td><td></td><td></td>
              </tr>
              <tr><td>G3</td><td>generator-eic</td><td></td>
                <td>1400 MW</td><td>0 MW</td><td>1400 MW</td><td></td><td></td>
                <td>06.10.2026 10:00</td><td>09.10.2026 13:00</td>
              </tr>
            </table>
        """

        events = list(_extract_event_from_description_html(description))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].unit_label, "O3")
        self.assertEqual(events[0].unit_suffix, "G3")
        self.assertEqual(events[0].available_mw, 0.0)
        self.assertEqual(events[0].unavailable_mw, 1400.0)

    def test_extracts_oskarshamn_g3_event_from_message_api(self):
        message = {
            "generationUnits": [
                {
                    "productionUnitName": "Oskarshamn 3",
                    "name": "G3",
                    "timePeriods": [
                        {
                            "availableCapacity": 0,
                            "unavailableCapacity": 1400,
                            "eventStart": "2026-10-06T08:00:00.0000000Z",
                            "eventStop": "2026-10-09T11:00:00.0000000Z",
                        }
                    ],
                }
            ]
        }

        events = _extract_events_from_message_api(message)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].unit_label, "O3")
        self.assertEqual(events[0].unit_suffix, "G3")


if __name__ == "__main__":
    unittest.main()
