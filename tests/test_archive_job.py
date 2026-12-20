import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bson import ObjectId

from jobs import archive_tm_items
from jobs.archive_tm_items import archive_and_summarize
from tests.fake_mongo import FakeCollection
from tests.test_base import BaseTestCase

DAY = datetime(2026, 12, 19, tzinfo=timezone.utc)  # the day a run at NOW archives
TODAY = DAY + timedelta(days=1)
NOW = TODAY + timedelta(seconds=15)
RUN_ID = "archive_tm_items:2026-12-19"


def listing(at, name="Restitution"):
    return {"name": name, "item_type": "GearItem", "tier": None, "shiny_stat": None,
            "listing_price": 280000, "amount": 1, "timestamp": at}


def average(name, tier=None, shiny=False, p50=1000):
    return {"name": name, "tier": tier, "shiny": shiny, "item_type": "GearItem", "p50_price": p50,
            "total_count": 5, "timestamp": TODAY - timedelta(hours=3)}


class ArchiveJobTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.listings = FakeCollection()
        self.averages = FakeCollection([average("Restitution"), average("Warp"), average("Oak Wood", tier=2)])
        self.archive = FakeCollection()
        self.runs = FakeCollection()
        by_name = {
            "trademarket_listings": self.listings,
            "trademarket_averages": self.averages,
            "trademarket_archive": self.archive,
            "job_runs": self.runs,
        }
        self.create_patch("jobs.archive_tm_items.get_collection", side_effect=lambda coll: by_name[coll.value])
        self.recalculate = self.create_patch("jobs.archive_tm_items.update_moving_averages_complete")
        self.clock = self.setup_datetime_mock(NOW, "jobs.archive_tm_items")

    def listing_days(self):
        return sorted({doc["timestamp"].date().isoformat() for doc in self.listings.docs})

    def snapshot(self, day=DAY):
        return [doc for doc in self.archive.docs if doc["timestamp"] == day]


class TestWhatTheNightlyRunDeletes(ArchiveJobTestCase):
    """A listing lives until the first run after its day, whichever run that is.

    The job used to delete only [yesterday, today). From 30 November 2026 it died
    before its first write on 13 nights of 21, and each of those days stayed for
    good: 284,000 listings of 290,000 were older than the day they were read on.
    """

    def setUp(self):
        super().setUp()
        for at in (datetime(2026, 12, 2, 14, tzinfo=timezone.utc), datetime(2026, 12, 16, 9, tzinfo=timezone.utc),
                   DAY + timedelta(hours=22), TODAY + timedelta(seconds=5)):
            self.listings.insert_one(listing(at))

    def test_listings_of_every_earlier_day_are_deleted_not_only_yesterday_s(self):
        archive_and_summarize()

        self.assertEqual(["2026-12-20"], self.listing_days())

    def test_listings_are_deleted_when_the_snapshot_cannot_be_written(self):
        self.archive.fail("insert_many", RuntimeError("over your space quota"))

        archive_and_summarize()

        self.assertEqual(["2026-12-20"], self.listing_days())

    def test_listings_are_deleted_when_there_are_no_averages(self):
        self.averages.docs.clear()

        archive_and_summarize()

        self.assertEqual(["2026-12-20"], self.listing_days())

    def test_listings_are_deleted_when_the_run_cannot_be_recorded(self):
        self.runs.fail("insert_one", RuntimeError("over your space quota"))

        archive_and_summarize()

        self.assertEqual(["2026-12-20"], self.listing_days())

    def test_listings_are_deleted_when_the_recalculation_fails(self):
        self.recalculate.side_effect = RuntimeError("aggregation timed out")

        self.assertFalse(archive_and_summarize())

        self.assertEqual(["2026-12-20"], self.listing_days())

    def test_an_offset_moves_the_cutoff_back_by_that_many_days(self):
        self.listings.insert_one(listing(TODAY - timedelta(days=2, hours=-1)))  # 18 December, 01:00

        archive_and_summarize(offset=2)

        self.assertEqual(["2026-12-18", "2026-12-19", "2026-12-20"], self.listing_days())


class TestTheSnapshot(ArchiveJobTestCase):
    """The averages as they stood at midnight, copied once per day."""

    def test_every_average_is_copied_under_the_day_that_ended(self):
        archive_and_summarize()

        self.assertEqual(["Oak Wood", "Restitution", "Warp"], sorted(doc["name"] for doc in self.snapshot()))
        self.assertEqual(3, len(self.archive.docs))

    def test_a_copy_is_a_new_document_and_the_average_stays_as_it_was(self):
        before = [dict(doc) for doc in self.averages.docs]

        archive_and_summarize()

        self.assertEqual(before, self.averages.docs)
        self.assertFalse({doc["_id"] for doc in before} & {doc["_id"] for doc in self.archive.docs})

    def test_the_copy_is_written_in_batches(self):
        # The whole collection used to be held in one list: 594 MB on a 512 MB dyno by December 2026.
        self.averages.insert_many([average(f"Item {number}") for number in range(2)])
        self.create_patch("jobs.archive_tm_items.ARCHIVE_BATCH_SIZE", new=2)

        archive_and_summarize()

        self.assertEqual([2, 2, 1], self.archive.insert_many_sizes)
        self.assertEqual(5, len(self.snapshot()))

    def test_the_averages_are_read_a_batch_at_a_time(self):
        # Left to itself the driver fetches up to 16 MB per round trip and decodes all of it at once.
        archive_and_summarize()

        self.assertEqual([archive_tm_items.ARCHIVE_BATCH_SIZE], self.averages.read_batch_sizes)

    def test_a_key_held_more_than_once_is_archived_once_from_its_newest_row(self):
        self.averages.insert_many([average("Warp", p50=2000), average("Warp", p50=3000)])

        archive_and_summarize()

        warp = [doc for doc in self.snapshot() if doc["name"] == "Warp"]
        self.assertEqual([3000], [doc["p50_price"] for doc in warp])
        self.assertEqual(3, len(self.snapshot()))

    def test_a_second_run_for_the_same_day_archives_nothing_more(self):
        archive_and_summarize()
        self.clock.now.return_value = NOW + timedelta(hours=2)

        self.assertTrue(archive_and_summarize())

        self.assertEqual(3, len(self.archive.docs))

    def test_a_run_started_while_another_is_in_flight_does_nothing(self):
        self.listings.insert_one(listing(DAY + timedelta(hours=22)))
        self.runs.insert_one({"_id": RUN_ID, "job": "archive_tm_items", "day": DAY, "status": "running",
                              "attempts": 1, "first_started_at": NOW - timedelta(seconds=40),
                              "started_at": NOW - timedelta(seconds=40), "archive_done": False})

        self.assertTrue(archive_and_summarize())

        self.assertEqual([], self.archive.docs)
        self.assertEqual(["2026-12-19"], self.listing_days())
        self.recalculate.assert_not_called()
        self.assertEqual(1, self.runs.find_one({"_id": RUN_ID})["attempts"])

    def test_a_run_after_one_that_died_while_copying_replaces_the_part_it_left(self):
        # Killed during the copy, so it never went on to delete or recalculate.
        died_at = NOW - timedelta(hours=2)
        self.runs.insert_one({"_id": RUN_ID, "job": "archive_tm_items", "day": DAY, "status": "running",
                              "attempts": 1, "first_started_at": died_at, "started_at": died_at,
                              "archive_done": False})
        self.archive.insert_many([
            {**average("Restitution"), "timestamp": DAY, "_id": ObjectId.from_datetime(died_at + timedelta(seconds=5))},
            {**average("Warp"), "timestamp": DAY, "_id": ObjectId.from_datetime(died_at + timedelta(seconds=6))},
            {**average("Restitution"), "timestamp": DAY - timedelta(days=1),
             "_id": ObjectId.from_datetime(died_at - timedelta(days=1))},
        ])

        self.assertTrue(archive_and_summarize())

        self.assertEqual(["Oak Wood", "Restitution", "Warp"], sorted(doc["name"] for doc in self.snapshot()))
        self.assertEqual(1, len(self.snapshot(DAY - timedelta(days=1))))
        self.assertEqual(2, self.runs.find_one({"_id": RUN_ID})["attempts"])


class TestTwoRunsTakingOverTheSameDay(ArchiveJobTestCase):
    """The first run of a day is decided by its insert. A takeover is decided by a
    conditional update: of two runs that both read a failed or dead record, both used to
    go on (review of PR #190), each removing and copying the same day's snapshot."""

    def a_run_that_died_while_copying(self):
        died_at = NOW - timedelta(hours=2)
        record = {"_id": RUN_ID, "job": "archive_tm_items", "day": DAY, "status": "running", "attempts": 1,
                  "first_started_at": died_at, "started_at": died_at, "archive_done": False}
        self.runs.insert_one(record)
        return record

    def test_a_run_that_lost_the_takeover_does_nothing(self):
        self.listings.insert_one(listing(DAY + timedelta(hours=22)))
        read_before_the_other_run_wrote = dict(self.a_run_that_died_while_copying())
        # The other run takes the day over first.
        self.runs.update_one({"_id": RUN_ID}, {"$set": {"started_at": NOW - timedelta(seconds=1)}, "$inc": {"attempts": 1}})

        with patch.object(self.runs, "find_one", return_value=read_before_the_other_run_wrote):
            self.assertTrue(archive_and_summarize())

        self.assertEqual([], self.archive.docs)
        self.assertEqual(["2026-12-19"], self.listing_days())
        self.recalculate.assert_not_called()
        self.assertEqual(2, self.runs.docs[0]["attempts"])

    def test_a_run_that_wins_the_takeover_goes_on(self):
        self.a_run_that_died_while_copying()

        self.assertTrue(archive_and_summarize())

        self.assertEqual(3, len(self.snapshot()))
        self.assertEqual(2, self.runs.docs[0]["attempts"])


class TestASnapshotThatWasLost(ArchiveJobTestCase):
    """A day's snapshot can only be taken while the averages are still that day's.

    A run whose snapshot fails still deletes the day's listings and recalculates, and
    from then on every save moves the averages into the new day. A later attempt that
    copied them would file the new day's prices under the old date (review of PR #190:
    an average of 100 at midnight, 900 by the rerun, archived as yesterday's 900).
    The snapshot stays lost instead, as the days the old job missed did.
    """

    def a_run_whose_snapshot_fails(self):
        self.archive.fail("insert_many", RuntimeError("write refused"), times=1)
        self.assertFalse(archive_and_summarize())

    def the_new_day_moves_an_average(self):
        self.averages.docs[0]["p50_price"] = 900
        self.clock.now.return_value = NOW + timedelta(hours=9)

    def test_a_rerun_does_not_archive_averages_that_have_moved_on(self):
        self.a_run_whose_snapshot_fails()
        self.the_new_day_moves_an_average()

        archive_and_summarize()

        self.assertEqual([], self.snapshot())

    def test_a_rerun_reports_the_lost_snapshot_and_the_day_stays_failed(self):
        self.a_run_whose_snapshot_fails()
        self.the_new_day_moves_an_average()

        self.assertFalse(archive_and_summarize())

        run = self.runs.find_one({"_id": RUN_ID})
        self.assertEqual("failed", run["status"])
        self.assertIn("lost", run["error"])
        self.assertFalse(run["archive_done"])
        self.assertEqual(2, run["attempts"])

    def test_a_rerun_still_deletes_and_recalculates(self):
        self.a_run_whose_snapshot_fails()
        self.listings.insert_one(listing(DAY + timedelta(hours=5)))
        self.the_new_day_moves_an_average()

        archive_and_summarize()

        self.assertEqual([], self.listing_days())
        self.assertEqual(2, self.recalculate.call_count)

    def test_what_the_failed_attempt_did_write_is_kept(self):
        # Those documents were copied at midnight: they are the day's values for their keys.
        failed_at = NOW - timedelta(hours=9)
        self.runs.insert_one({"_id": RUN_ID, "job": "archive_tm_items", "day": DAY, "status": "failed",
                              "attempts": 1, "first_started_at": failed_at, "started_at": failed_at,
                              "archive_done": False, "averages_moved_on": True, "deleted": 0})
        written = [
            {**average("Restitution"), "timestamp": DAY, "_id": ObjectId.from_datetime(failed_at + timedelta(seconds=5))},
            {**average("Warp"), "timestamp": DAY, "_id": ObjectId.from_datetime(failed_at + timedelta(seconds=6))},
        ]
        self.archive.insert_many(written)

        archive_and_summarize()

        self.assertEqual(written, self.snapshot())


class TestTheRunRecord(ArchiveJobTestCase):
    """Every run leaves a record: Heroku keeps about thirty seconds of this app's logs,
    and thirteen failed nights went unseen until an API user counted the listings."""

    def test_a_run_is_recorded_with_what_it_did(self):
        self.listings.insert_many([listing(DAY + timedelta(hours=1)), listing(DAY + timedelta(hours=2))])

        self.assertTrue(archive_and_summarize())

        run = self.runs.find_one({"_id": RUN_ID})
        self.assertEqual("done", run["status"])
        self.assertEqual(DAY, run["day"])
        self.assertEqual(3, run["archived"])
        self.assertEqual(2, run["deleted"])
        self.assertEqual(NOW, run["started_at"])
        self.assertIsNone(run["error"])

    def test_a_later_attempt_adds_to_what_the_earlier_ones_deleted(self):
        # A rerun finds nothing left to delete. The day's record must still say what was deleted.
        self.listings.insert_many([listing(DAY + timedelta(hours=1)), listing(DAY + timedelta(hours=2))])
        archive_and_summarize()
        self.clock.now.return_value = NOW + timedelta(hours=2)

        archive_and_summarize()

        self.assertEqual(2, self.runs.find_one({"_id": RUN_ID})["deleted"])

    def test_a_failed_step_is_recorded_and_the_run_reports_failure(self):
        self.archive.fail("insert_many", RuntimeError("over your space quota"))

        self.assertFalse(archive_and_summarize())

        run = self.runs.find_one({"_id": RUN_ID})
        self.assertEqual("failed", run["status"])
        self.assertIn("archive", run["error"])
        self.assertIn("over your space quota", run["error"])
        self.assertFalse(run["archive_done"])

    def test_the_averages_of_the_new_day_are_recalculated(self):
        archive_and_summarize(force_update=True)

        self.recalculate.assert_called_once_with(
            force_update=True, start_date=TODAY, end_date=TODAY + timedelta(days=1))

    def test_the_process_exits_non_zero_when_the_run_failed(self):
        run = self.create_patch("jobs.archive_tm_items.archive_and_summarize")

        run.return_value = False
        self.assertEqual(1, archive_tm_items.main())
        run.return_value = True
        self.assertEqual(0, archive_tm_items.main())


if __name__ == "__main__":
    unittest.main()
