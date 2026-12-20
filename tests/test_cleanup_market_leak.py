"""Tests for scripts/cleanup_market_leak.py — the one-off cleanup after the December 2026 leak."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'scripts')))

import cleanup_market_leak as cleanup
from tests.fake_mongo import FakeCollection
from tests.test_base import BaseTestCase

TODAY = datetime(2026, 12, 20, tzinfo=timezone.utc)
NOW = TODAY + timedelta(hours=14)
SINCE = datetime(2026, 11, 12, tzinfo=timezone.utc)
KEY_INDEX = "name_1_tier_1_shiny_1"


def listing(at):
    return {"name": "Restitution", "item_type": "GearItem", "listing_price": 280000, "timestamp": at}


def average(name, tier=None, shiny=False, item_type="GearItem", p50=1000):
    return {"name": name, "tier": tier, "shiny": shiny, "item_type": item_type, "p50_price": p50}


def archived(name, day, total_count, written_seconds_after_midnight, tier=None):
    """An archive document as the nightly job wrote it: labelled `day`, created just after the next midnight."""
    written = day + timedelta(days=1, seconds=written_seconds_after_midnight)
    return {"_id": ObjectId.from_datetime(written), "name": name, "tier": tier, "shiny": False,
            "total_count": total_count, "timestamp": day}


class CleanupTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.listings = FakeCollection([
            listing(datetime(2026, 12, 2, 14, tzinfo=timezone.utc)),
            listing(datetime(2026, 12, 2, 20, tzinfo=timezone.utc)),
            listing(TODAY - timedelta(hours=2)),
            listing(TODAY + timedelta(hours=1)),
        ])
        self.averages = FakeCollection([
            # Two items under one key, as the bug wrote them: the wand's saves and the mount's.
            average("Warp", tier=1), average("Warp", tier=1, item_type="MountItem"), average("Warp", tier=1),
            average("Toxoplasmosis", tier=1, item_type="MountItem"), average("Toxoplasmosis", tier=1),
            # One item saved twice at once before a document existed: the same key, the same item.
            average("The Eviscerator", p50=100), average("The Eviscerator", p50=200), average("The Eviscerator", p50=300),
            average("Restitution"),
        ])
        self.averages.create_index([("name", 1), ("tier", 1), ("shiny", 1)])
        self.recent = datetime(2026, 12, 17, tzinfo=timezone.utc)
        self.before_the_leak = datetime(2026, 11, 10, tzinfo=timezone.utc)
        self.archive = FakeCollection([
            archived("Warp", self.recent, total_count=5, written_seconds_after_midnight=20, tier=1),
            archived("Warp", self.recent, total_count=9, written_seconds_after_midnight=21, tier=1),
            archived("Warp", self.recent, total_count=7, written_seconds_after_midnight=22, tier=1),
            archived("Restitution", self.recent, total_count=316, written_seconds_after_midnight=23),
            archived("Warp", self.before_the_leak, total_count=4, written_seconds_after_midnight=20),
            archived("Warp", self.before_the_leak, total_count=4, written_seconds_after_midnight=21),
        ])
        by_name = {
            "trademarket_listings": self.listings,
            "trademarket_averages": self.averages,
            "trademarket_archive": self.archive,
        }
        self.create_patch("cleanup_market_leak.get_collection", side_effect=lambda coll: by_name[coll.value])
        self.rebuild = self.create_patch("cleanup_market_leak.update_moving_averages_complete")
        self.setup_datetime_mock(NOW, "cleanup_market_leak")

    def listing_days(self):
        return sorted({doc["timestamp"].date().isoformat() for doc in self.listings.docs})

    def average_names(self):
        return sorted(doc["name"] for doc in self.averages.docs)

    def archived_counts(self, day):
        return sorted(doc["total_count"] for doc in self.archive.docs if doc["timestamp"] == day)


class TestListings(CleanupTestCase):
    def test_a_dry_run_deletes_no_listing_and_says_how_many_are_from_before_today(self):
        report = cleanup.clean_listings(apply=False)

        self.assertEqual(4, len(self.listings.docs))
        self.assertEqual(3, report["stale"])
        self.assertEqual(datetime(2026, 12, 2, 14, tzinfo=timezone.utc), report["oldest"])
        self.assertEqual(0, report["deleted"])

    def test_applying_deletes_every_listing_from_before_today(self):
        report = cleanup.clean_listings(apply=True)

        self.assertEqual(["2026-12-20"], self.listing_days())
        self.assertEqual(3, report["deleted"])

    def test_listings_that_go_while_the_script_looks_are_nothing_to_do(self):
        # The nightly job, or a second run of this script, can delete them between two reads
        # (SonarQube on PR #190: the oldest listing was read as None and then used).
        with patch.object(self.listings, "find_one", return_value=None):
            report = cleanup.clean_listings(apply=True)

        self.assertEqual({"stale": 0, "oldest": None, "deleted": 0}, report)
        self.assertEqual(4, len(self.listings.docs))

    def test_nothing_stale_is_nothing_to_do(self):
        self.listings.docs = [doc for doc in self.listings.docs if doc["timestamp"] >= TODAY]

        report = cleanup.clean_listings(apply=True)

        self.assertEqual({"stale": 0, "oldest": None, "deleted": 0}, report)
        self.assertEqual(1, len(self.listings.docs))


class TestAverages(CleanupTestCase):
    """One document per key. Production held two kinds of surplus on 20 December 2026:
    23 keys whose documents were of two item types (183,593 documents, the upsert bug),
    and 29 keys whose documents were all of one (68 documents, two first saves at once)."""

    def test_a_dry_run_leaves_the_averages_and_counts_the_surplus(self):
        report = cleanup.clean_averages(apply=False)

        self.assertEqual(9, len(self.averages.docs))
        self.assertEqual(9, report["documents"])
        self.assertEqual(4, report["keys"])
        self.assertEqual(3, report["duplicated_keys"])
        self.assertEqual(2, report["mixed_keys"])
        self.assertEqual(7, report["to_remove"])
        self.assertEqual(0, report["removed"])

    def test_no_document_is_kept_of_a_key_whose_documents_are_of_two_item_types(self):
        # They were written under one item's tier from both items' prices: none is the key's own average.
        cleanup.clean_averages(apply=True)

        self.assertEqual([], [doc for doc in self.averages.docs if doc["name"] in ("Warp", "Toxoplasmosis")])

    def test_the_newest_document_is_kept_of_a_key_whose_documents_are_of_one_item_type(self):
        # The same item's average, written more than once: the last one stands.
        cleanup.clean_averages(apply=True)

        self.assertEqual([300], [doc["p50_price"] for doc in self.averages.docs if doc["name"] == "The Eviscerator"])

    def test_applying_leaves_no_key_held_twice_and_reports_what_it_removed(self):
        report = cleanup.clean_averages(apply=True)

        self.assertEqual(["Restitution", "The Eviscerator"], self.average_names())
        self.assertEqual(7, report["removed"])

    def test_averages_without_duplicates_are_kept(self):
        self.averages.docs = [doc for doc in self.averages.docs if doc["name"] == "Restitution"]

        report = cleanup.clean_averages(apply=True)

        self.assertEqual(["Restitution"], self.average_names())
        self.assertEqual(0, report["removed"])


class TestRebuild(CleanupTestCase):
    """Every average is computed again from the listings that are left: each was computed
    over all listings in the collection, the stale ones included."""

    def unique_index(self):
        self.averages.docs = [average("Warp", tier=1), average("Restitution")]
        cleanup.ensure_unique_averages_index(apply=True)

    def test_applying_recomputes_every_average_that_still_has_a_listing(self):
        self.unique_index()

        report = cleanup.rebuild_averages(apply=True)

        self.rebuild.assert_called_once_with(force_update=True)
        self.assertEqual("rebuilt", report["state"])

    def test_a_dry_run_recomputes_nothing(self):
        self.unique_index()

        report = cleanup.rebuild_averages(apply=False)

        self.rebuild.assert_not_called()
        self.assertEqual("would_rebuild", report["state"])

    def test_nothing_is_recomputed_while_the_key_index_is_not_unique(self):
        # The rebuild upserts many keys at once. Without the unique index two upserts for
        # one key can each insert a document, which is the duplication this cleans up.
        report = cleanup.rebuild_averages(apply=True)

        self.rebuild.assert_not_called()
        self.assertEqual("blocked", report["state"])


class TestArchive(CleanupTestCase):
    def test_a_dry_run_deletes_nothing_and_counts_the_surplus_per_day(self):
        report = cleanup.clean_archive(apply=False, since=SINCE)

        self.assertEqual(6, len(self.archive.docs))
        self.assertEqual(2, report["to_remove"])
        self.assertEqual({"documents": 4, "keys": 2, "to_remove": 2}, report["days"]["2026-12-17"])
        self.assertEqual(0, report["removed"])

    def test_applying_keeps_one_document_per_key_and_day_the_one_with_the_most_listings(self):
        report = cleanup.clean_archive(apply=True, since=SINCE)

        self.assertEqual([9, 316], self.archived_counts(self.recent))
        self.assertEqual(2, report["removed"])

    def test_days_before_the_given_date_are_not_touched(self):
        cleanup.clean_archive(apply=True, since=SINCE)

        self.assertEqual([4, 4], self.archived_counts(self.before_the_leak))

    def test_of_documents_with_the_same_count_the_newest_is_kept(self):
        day = datetime(2026, 12, 14, tzinfo=timezone.utc)
        older = archived("Toxoplasmosis", day, total_count=807, written_seconds_after_midnight=17, tier=1)
        newer = archived("Toxoplasmosis", day, total_count=807, written_seconds_after_midnight=18, tier=1)
        self.archive.insert_many([older, newer])

        cleanup.clean_archive(apply=True, since=SINCE)

        self.assertEqual([newer["_id"]], [doc["_id"] for doc in self.archive.docs if doc["timestamp"] == day])

    def test_the_surplus_is_deleted_in_chunks(self):
        self.create_patch("cleanup_market_leak.DELETE_CHUNK", new=1)

        cleanup.clean_archive(apply=True, since=SINCE)

        self.assertEqual([9, 316], self.archived_counts(self.recent))


class TestUniqueIndex(CleanupTestCase):
    def one_document_per_key(self):
        self.averages.docs = [average("Warp", tier=1), average("Restitution")]

    def test_the_key_index_is_made_unique_once_no_key_is_held_twice(self):
        self.one_document_per_key()

        report = cleanup.ensure_unique_averages_index(apply=True)

        self.assertEqual("created", report["state"])
        self.assertTrue(self.averages.index_information()[KEY_INDEX]["unique"])
        self.assertEqual([("name", 1), ("tier", 1), ("shiny", 1)], self.averages.index_information()[KEY_INDEX]["key"])

    def test_the_index_is_left_alone_while_a_key_is_held_twice(self):
        report = cleanup.ensure_unique_averages_index(apply=True)

        self.assertEqual("blocked", report["state"])
        self.assertEqual(3, report["duplicated_keys"])
        self.assertNotIn("unique", self.averages.index_information()[KEY_INDEX])

    def test_a_dry_run_leaves_the_index_as_it_is(self):
        self.one_document_per_key()

        report = cleanup.ensure_unique_averages_index(apply=False)

        self.assertEqual("would_create", report["state"])
        self.assertNotIn("unique", self.averages.index_information()[KEY_INDEX])

    def test_the_plain_index_is_put_back_when_the_unique_one_cannot_be_built(self):
        # The plain index has to be dropped before the unique one is built. A key written
        # twice in between fails the build, and the averages must not be left without it.
        self.one_document_per_key()
        self.averages.fail("create_index", DuplicateKeyError("E11000 duplicate key"), times=1)

        report = cleanup.ensure_unique_averages_index(apply=True)

        self.assertEqual("blocked", report["state"])
        self.assertEqual({"key": [("name", 1), ("tier", 1), ("shiny", 1)]},
                         self.averages.index_information()[KEY_INDEX])

    def test_the_plain_index_is_put_back_when_the_build_fails_for_another_reason(self):
        self.one_document_per_key()
        self.averages.fail("create_index", ConnectionError("connection reset"), times=1)

        with self.assertRaises(ConnectionError):
            cleanup.ensure_unique_averages_index(apply=True)

        self.assertEqual({"key": [("name", 1), ("tier", 1), ("shiny", 1)]},
                         self.averages.index_information()[KEY_INDEX])

    def test_a_unique_index_that_is_already_there_is_kept(self):
        self.one_document_per_key()
        cleanup.ensure_unique_averages_index(apply=True)

        report = cleanup.ensure_unique_averages_index(apply=True)

        self.assertEqual("unique", report["state"])
        self.assertTrue(self.averages.index_information()[KEY_INDEX]["unique"])


class TestCommandLine(CleanupTestCase):
    def test_without_apply_nothing_is_changed(self):
        self.assertEqual(0, cleanup.main([]))

        self.assertEqual(4, len(self.listings.docs))
        self.assertEqual(9, len(self.averages.docs))
        self.assertEqual(6, len(self.archive.docs))
        self.assertNotIn("unique", self.averages.index_information()[KEY_INDEX])
        self.rebuild.assert_not_called()

    def test_apply_runs_every_step(self):
        self.assertEqual(0, cleanup.main(["--apply"]))

        self.assertEqual(["2026-12-20"], self.listing_days())
        self.assertEqual(["Restitution", "The Eviscerator"], self.average_names())
        self.assertEqual([9, 316], self.archived_counts(self.recent))
        self.assertTrue(self.averages.index_information()[KEY_INDEX]["unique"])
        self.rebuild.assert_called_once_with(force_update=True)

    def test_the_averages_are_rebuilt_after_the_stale_listings_are_gone_and_the_index_is_unique(self):
        seen = []
        self.rebuild.side_effect = lambda **_kwargs: seen.append(
            (self.listing_days(), self.averages.index_information()[KEY_INDEX].get("unique")))

        cleanup.main(["--apply"])

        self.assertEqual([(["2026-12-20"], True)], seen)

    def test_a_rebuild_that_was_refused_is_a_failure(self):
        self.assertEqual(1, cleanup.main(["--apply", "--only", "rebuild"]))

    def test_only_runs_the_named_step(self):
        self.assertEqual(0, cleanup.main(["--apply", "--only", "listings"]))

        self.assertEqual(["2026-12-20"], self.listing_days())
        self.assertEqual(9, len(self.averages.docs))
        self.assertEqual(6, len(self.archive.docs))

    def test_the_archive_is_cleaned_from_the_given_date(self):
        self.assertEqual(0, cleanup.main(["--apply", "--only", "archive", "--archive-since", "2026-11-01"]))

        self.assertEqual([4], self.archived_counts(self.before_the_leak))

    def test_an_index_that_could_not_be_made_unique_is_a_failure(self):
        self.assertEqual(1, cleanup.main(["--apply", "--only", "index"]))


if __name__ == "__main__":
    unittest.main()
