import unittest

from codex_usage_guard.policy import GuardPolicy, UsageUnavailable, WeeklyReading, weekly_reading


class WeeklyReadingTests(unittest.TestCase):
    def test_selects_weekly_window_by_duration(self):
        response = {
            "accountId": "acct-1",
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": 1},
                    "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 2},
                }
            },
        }
        self.assertEqual(weekly_reading(response), WeeklyReading("acct-1", 40, 2))

    def test_missing_weekly_window_fails_closed(self):
        with self.assertRaises(UsageUnavailable):
            weekly_reading(
                {"rateLimits": {"primary": {"usedPercent": 5, "windowDurationMins": 300}}}
            )


class GuardPolicyTests(unittest.TestCase):
    def test_five_point_quota_reserves_one_visible_point_for_wrap(self):
        start = WeeklyReading("acct-1", 40, 123)
        guard = GuardPolicy(start)
        self.assertEqual(guard.evaluate(WeeklyReading("acct-1", 43, 123)), [])
        self.assertEqual(guard.evaluate(WeeklyReading("acct-1", 44, 123)), ["warn", "wrap"])
        self.assertEqual(guard.evaluate(WeeklyReading("acct-1", 44, 123)), [])
        self.assertEqual(guard.evaluate(WeeklyReading("acct-1", 45, 123)), ["stop"])

    def test_token_budget_can_trigger_before_weekly_quota(self):
        start = WeeklyReading("acct-1", 40, 123)
        guard = GuardPolicy(start, token_budget=100, token_start=200)
        self.assertEqual(guard.evaluate(start, total_tokens=280), ["warn"])
        self.assertEqual(guard.evaluate(start, total_tokens=290), ["wrap"])
        self.assertEqual(guard.evaluate(start, total_tokens=300), ["stop"])

    def test_account_or_window_change_is_not_rebased_silently(self):
        guard = GuardPolicy(WeeklyReading("acct-1", 40, 123))
        for reading in [WeeklyReading("acct-2", 40, 123), WeeklyReading("acct-1", 40, 124)]:
            with self.subTest(reading=reading), self.assertRaises(UsageUnavailable):
                guard.evaluate(reading)

    def test_missing_account_id_is_treated_as_unknown(self):
        for start, current in [
            (WeeklyReading(None, 40, 123), WeeklyReading("acct-1", 41, 123)),
            (WeeklyReading("acct-1", 40, 123), WeeklyReading(None, 41, 123)),
            (WeeklyReading(None, 40, 123), WeeklyReading(None, 41, 123)),
        ]:
            with self.subTest(start=start, current=current):
                self.assertEqual(GuardPolicy(start).evaluate(current), [])


if __name__ == "__main__":
    unittest.main()
