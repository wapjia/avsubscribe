import datetime
import unittest

from app.bin import mteam_promotions


class FreeleechPromotionTests(unittest.TestCase):
    now = datetime.datetime(2026, 11, 27, 4, tzinfo=datetime.timezone.utc).timestamp()

    def is_free(self, status, **scope):
        offer = {"status": status, **scope}
        return any(self.now < end for end in mteam_promotions.freeleech_expiries(offer, self.now))

    def test_base_free_discount_and_expiry(self):
        for discount in ("FREE", "_2X_FREE", "2XFREE"):
            with self.subTest(discount=discount):
                self.assertTrue(self.is_free({"discount": discount, "discountEndTime": None}))
                for end in ("2026-11-27 12:00:00", "invalid", 0):
                    self.assertFalse(self.is_free({"discount": discount, "discountEndTime": end}))
                self.assertTrue(self.is_free({"discount": discount, "discountEndTime": "2026-11-27T04:00:01Z"}))
        for discount in ("PERCENT_50", "_2X_UP", "UNKNOWN_FREE", None):
            self.assertFalse(self.is_free({"discount": discount}))

    def test_global_and_scoped_promotions_respect_both_time_and_scope(self):
        rule = {
            "discount": "FREE", "startTime": "2026-11-27 12:00:00", "endTime": "2026-11-28 12:00:00",
            "categories": [], "teams": [],
        }
        self.assertTrue(self.is_free({"discount": "PERCENT_50", "promotionRule": rule}))
        scoped = {**rule, "categories": [405], "teams": ["12"]}
        self.assertTrue(self.is_free({"promotionRule": scoped}, category="405", team=12))
        self.assertFalse(self.is_free({"promotionRule": scoped}, category="502", team=12))
        self.assertFalse(self.is_free({"promotionRule": scoped}, category="405", team=99))
        for update in (
            {"categories": "bad"},
            {"endTime": None},
            {"startTime": "2026-11-27 12:00:01"},
            {"startTime": "2026-11-27 11:00:00", "endTime": "2026-11-27 12:00:00"},
        ):
            with self.subTest(update=update):
                self.assertFalse(self.is_free({"promotionRule": {**rule, **update}}))

    def test_single_torrent_free_requires_ongoing_status_and_valid_window(self):
        promo = {"status": "ONGOING", "startDate": "2026-11-26 10:26:55", "endDate": "2026-11-29 10:26:55"}
        self.assertTrue(self.is_free({"discount": "PERCENT_50", "mallSingleFree": promo}))
        for update in ({"status": "FINISHED"}, {"endDate": None}, {"startDate": "2026-11-28 10:26:55"}):
            with self.subTest(update=update):
                self.assertFalse(self.is_free({"discount": "PERCENT_50", "mallSingleFree": {**promo, **update}}))
