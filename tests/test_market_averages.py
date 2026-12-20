import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from modules.models.collection_types import Collection
from modules.repositories.market_repo import calculate_listing_averages, update_moving_averages
from tests.fake_mongo import FakeCollection
from tests.test_base import BaseTestCase

NOON = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def listing(name, tier=None, item_type="GearItem", minutes_after_noon=1):
    return {
        "name": name,
        "tier": tier,
        "shiny_stat": None,
        "icon": {"format": "attribute", "value": "wand.warp"},
        "item_type": item_type,
        "timestamp": NOON + timedelta(minutes=minutes_after_noon),
    }


class TestAveragesRowIdentity(BaseTestCase):
    """One averages row per (name, tier, shiny), whatever the listings behind it look like.

    Production, November 2026: a mount called "Warp" (tier 1) was listed below every
    Warp wand (no tier). The statistics came back carrying the mount's tier, that tier
    was written onto the wand's row, and from then on no save of a wand listing found
    its row again: each one inserted a new row. 90,944 rows for one item, 190,973 in a
    collection of 7,603 real keys, all of them copied into the archive every night.
    """

    def setUp(self):
        super().setUp()
        self.averages = FakeCollection()
        self.archive = FakeCollection()
        collections = {
            Collection.MARKET_AVERAGES: self.averages,
            Collection.MARKET_ARCHIVE: self.archive,
        }
        self.create_patch("modules.repositories.market_repo.get_collection", side_effect=collections.__getitem__)
        self.setup_datetime_mock(NOON, "modules.repositories.market_repo")
        # What the aggregation answers for a Warp wand while a cheaper mount of the same name is listed.
        self.calculate = self.create_patch(
            "modules.repositories.market_repo.calculate_listing_averages",
            side_effect=lambda **_kwargs: {"_id": None, "name": "Warp", "tier": 1, "p50_price": 61439, "total_count": 3},
        )

    def test_a_cheaper_namesake_with_another_tier_does_not_add_a_row_per_save(self):
        for minute in (1, 2, 3):
            update_moving_averages([listing("Warp", tier=None, minutes_after_noon=minute)])

        rows = list(self.averages.find({"name": "Warp"}))
        self.assertEqual(1, len(rows))

    def test_the_row_keeps_the_key_of_the_listing_it_was_written_for(self):
        update_moving_averages([listing("Warp", tier=None)])

        row = self.averages.find_one({"name": "Warp"})
        self.assertIsNone(row["tier"])
        self.assertFalse(row["shiny"])

    def test_the_statistics_are_stored_on_the_row(self):
        update_moving_averages([listing("Warp", tier=None)])

        row = self.averages.find_one({"name": "Warp"})
        self.assertEqual(61439, row["p50_price"])
        self.assertEqual(3, row["total_count"])
        self.assertEqual("GearItem", row["item_type"])
        self.assertEqual(NOON, row["timestamp"])

    def test_statistics_are_asked_for_the_listing_s_own_item_type(self):
        update_moving_averages([listing("Warp", tier=None, item_type="GearItem")])

        self.assertEqual("GearItem", self.calculate.call_args.kwargs["item_type"])


class TestWhichListingsAnItemsStatisticsCover(BaseTestCase):
    """The listings one averages row is computed from."""

    def setUp(self):
        super().setUp()
        self.listings = MagicMock()
        self.listings.aggregate.return_value.next.side_effect = StopIteration
        self.create_patch("modules.repositories.market_repo.get_collection", return_value=self.listings)

    def match_for(self, **kwargs):
        calculate_listing_averages(**kwargs)
        return self.listings.aggregate.call_args.args[0][0]["$match"]

    def test_only_listings_of_the_same_item_type_are_counted(self):
        # A mount and a wand that share a name are two items.
        match = self.match_for(item_name="Warp", shiny=False, tier=None, item_type="GearItem")

        self.assertEqual({"name": "Warp", "shiny_stat": {"$eq": None}, "item_type": "GearItem"}, match)

    def test_a_tiered_type_is_counted_per_tier(self):
        match = self.match_for(item_name="Oak Wood", shiny=False, tier=2, item_type="MaterialItem")

        self.assertEqual(
            {"name": "Oak Wood", "shiny_stat": {"$eq": None}, "item_type": "MaterialItem", "tier": 2}, match)

    def test_the_date_window_still_applies(self):
        start = datetime(2026, 12, 20, tzinfo=timezone.utc)
        end = start + timedelta(days=1)

        match = self.match_for(item_name="Warp", shiny=True, tier=None, item_type="GearItem",
                               start_date=start, end_date=end)

        self.assertEqual({"$gte": start, "$lt": end}, match["timestamp"])
        self.assertEqual({"$ne": None}, match["shiny_stat"])

    def test_without_an_item_type_listings_are_matched_by_name_as_before(self):
        match = self.match_for(item_name="Warp", shiny=False, tier=2)

        self.assertNotIn("item_type", match)
        self.assertEqual(
            [{"item_type": {"$nin": ["MaterialItem", "PowderItem", "AmplifierItem", "EmeraldPouchItem"]}},
             {"item_type": {"$in": ["MaterialItem", "PowderItem", "AmplifierItem", "EmeraldPouchItem"]}, "tier": 2}],
            match["$or"])


if __name__ == "__main__":
    unittest.main()
