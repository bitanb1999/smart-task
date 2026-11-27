import datetime

from django.test import SimpleTestCase

from tasks.ai import parse_task_text

FRI = datetime.date(2026, 11, 27)  # a Friday


class ParserTests(SimpleTestCase):
    def check(self, text, title, due, recurrence=None, priority="medium", today=FRI):
        out = parse_task_text(text, today)
        self.assertEqual((out["title"], out["due_date"], out["recurrence"], out["priority"]),
                         (title, due, recurrence, priority))
        self.assertEqual(out["description"], text)

    def test_examples(self):
        self.check("Remind me to pay rent on the 1st of every month", "Pay rent", "2026-12-01", "monthly")
        self.check("Call mom tomorrow", "Call mom", "2026-11-28")
        self.check("Dentist day after tomorrow", "Dentist", "2026-11-29")
        self.check("Water plants every day", "Water plants", "2026-11-27", "daily")
        self.check("Gym every monday", "Gym", "2026-11-30", "weekly")
        self.check("Submit report next friday, urgent", "Submit report", "2026-12-04", priority="high")
        self.check("Clean garage in 2 weeks", "Clean garage", "2026-12-11")
        self.check("Buy gifts before December 20th", "Buy gifts", "2026-12-20")
        self.check("Renew passport on 15 March", "Renew passport", "2027-03-15")
        self.check("Read a book someday", "Read a book", None, priority="low")
        self.check("Pay insurance yearly", "Pay insurance", None, "yearly")

    def test_month_rollover_and_short_months(self):
        self.check("Pay card on the 31st", "Pay card", "2027-01-31",
                   today=datetime.date(2026, 12, 31) + datetime.timedelta(days=1))
        self.check("Pay card on the 30th", "Pay card", "2027-03-30", today=datetime.date(2027, 2, 1))
        self.check("Ship it on the 1st", "Ship it", "2027-01-01", today=datetime.date(2026, 12, 31))

    def test_impossible_iso_date_is_passed_through_for_the_serializer(self):
        self.assertEqual(parse_task_text("Renew on 2026-02-30", FRI)["due_date"], "2026-02-30")

    def test_empty_text_raises(self):
        with self.assertRaises(ValueError):
            parse_task_text("   ", FRI)
