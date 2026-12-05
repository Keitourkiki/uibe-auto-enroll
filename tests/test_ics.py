from datetime import datetime
import unittest

from enroll.ics import parse_ics

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART:20261205T010000Z
DTEND:20261205T020000Z
SUMMARY:会议
END:VEVENT
BEGIN:VTODO
DTSTART:20261206T140000
DUE:20261206T160000
SUMMARY:交作业
END:VTODO
BEGIN:VTODO
DUE:20261207T160000
SUMMARY:只有截止时间
END:VTODO
END:VCALENDAR
"""


class TestIcs(unittest.TestCase):
    def test_vevent_and_vtodo(self):
        self.assertEqual(parse_ics(ICS), [
            (datetime(2026, 12, 5, 9, 0), datetime(2026, 12, 5, 10, 0), "会议"),
            (datetime(2026, 12, 6, 14, 0), datetime(2026, 12, 6, 16, 0), "交作业"),
        ])


if __name__ == "__main__":
    unittest.main()
