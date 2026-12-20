"""Nightly trade-market job: snapshot the averages into the archive, then drop the listings of the days that are over.

Run once a day shortly after 00:00 UTC (Heroku Scheduler). Three steps, each tried whatever happened to the others:

1. Copy MARKET_AVERAGES into MARKET_ARCHIVE under the day that just ended.
2. Delete every MARKET_LISTINGS document older than today's midnight.
3. Recalculate the averages of the items listed since midnight.

Why it is built this way (November/December 2026): the job used to load every averages document into one list,
bulk-write it, and only then delete the listings of exactly [yesterday, today). A bug had filled the averages with
duplicates (190,973 documents for 7,603 keys), the list outgrew the dyno (594 MB on 512 MB), and from 30 November
the job died before its first write on 13 nights of 21. Nothing ever went back for a day it had missed, so each of
those days stayed in the listings for good, and nobody saw it, because Heroku keeps about thirty seconds of logs.
"""
import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from modules.db import get_collection
from modules.models.collection_types import Collection
from modules.repositories.market_repo import update_moving_averages_complete

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

JOB_NAME = "archive_tm_items"

# Documents per read and per insert while copying the averages. The copy holds one batch
# at a time, so the job's memory no longer grows with the collection.
ARCHIVE_BATCH_SIZE = 1000

# A run still marked "running" after this long is taken for dead (a healthy run needs a few
# minutes) and the next one takes its day over. A younger one is left to finish: Heroku
# Scheduler may start a job twice, and two runs would archive the same day twice.
RUN_STALE_AFTER = timedelta(minutes=30)

# Document ids are stamped by the dyno that creates them, a run's start by the dyno that ran
# it. This much difference between two dynos' clocks is allowed for when the two are compared.
ID_CLOCK_SLACK = timedelta(minutes=5)


class _RunInFlight(Exception):
    """Another run holds the day: it started a short while ago and has not finished, or it took the day over first."""


def archive_and_summarize(offset: int = 0, force_update: bool = False) -> bool:
    """Run the job for the day that ended `offset` days before today's midnight (UTC).

    Returns True when every step succeeded (or another run for the day is in flight and
    this one had nothing to do), False when a step failed. A failed step never stops the
    ones after it: the snapshot of a day may be lost, its listings must still go. A lost
    snapshot is not made up for later (see _snapshot), and its day keeps reporting failure.
    """
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = today - timedelta(days=offset + 1)  # the day whose averages are archived
    cutoff = today - timedelta(days=offset)  # every listing before this belongs to a day that is over

    listings = get_collection(Collection.MARKET_LISTINGS)
    averages = get_collection(Collection.MARKET_AVERAGES)
    archive = get_collection(Collection.MARKET_ARCHIVE)
    runs = get_collection(Collection.JOB_RUNS)

    try:
        run = _claim_run(runs, day, now)
    except _RunInFlight as in_flight:
        logging.info("%s; this run does nothing.", in_flight)
        return True
    except Exception:
        # The record is how a failed night gets noticed, not a condition for the work: a
        # database that refuses inserts (a full storage quota) still accepts the delete.
        logging.exception("Could not record this run; going on without a record.")
        run = {"_id": None, "attempts": 1, "archive_done": False, "first_started_at": now}

    errors: List[str] = []

    # 1) Snapshot the averages, once per day.
    snapshot_error = _snapshot(runs, run, averages, archive, day)
    if snapshot_error:
        errors.append(snapshot_error)
    if not run.get("archive_done"):
        # From here on the averages stop being this day's: its listings go and every save
        # recalculates from the new day's. No later attempt may copy them under this day.
        _record(runs, run, {"averages_moved_on": True})

    # 2) Delete the listings of every day that is over: a cutoff, not yesterday's window, so
    #    a night this job missed is cleaned up by the next run that gets here.
    try:
        deleted = listings.delete_many({"timestamp": {"$lt": cutoff}}).deleted_count
        logging.info("Deleted %d MARKET_LISTINGS document(s) older than %s.", deleted, cutoff.isoformat())
        # Over all attempts for the day: a rerun finds nothing left and must not hide what was deleted.
        _record(runs, run, {"deleted": (run.get("deleted") or 0) + deleted})
    except Exception as exc:
        logging.exception("Deleting the listings older than %s failed.", cutoff.isoformat())
        errors.append(f"delete: {exc!r}")

    # 3) Recalculate the averages of the items listed since the cutoff.
    try:
        calc_end = cutoff + timedelta(days=1)
        logging.info("Recalculating moving averages for items listed between %s and %s.",
                     cutoff.isoformat(), calc_end.isoformat())
        update_moving_averages_complete(force_update=force_update, start_date=cutoff, end_date=calc_end)
    except Exception as exc:
        logging.exception("Recalculating the moving averages failed.")
        errors.append(f"recalculate: {exc!r}")

    _record(runs, run, {
        "status": "failed" if errors else "done",
        "error": "; ".join(errors) or None,
        "finished_at": datetime.now(timezone.utc),
    })
    if errors:
        logging.error("Archive job finished with errors: %s", "; ".join(errors))
    else:
        logging.info("Archive job finished.")
    return not errors


def _snapshot(runs, run: Dict[str, Any], averages, archive, day: datetime) -> Optional[str]:
    """Step 1: archive the averages under `day`, once. Returns the error to report, or None.

    A snapshot can only be taken while the averages are still that day's. An attempt whose
    snapshot failed went on to delete the day's listings and recalculate, and a later
    attempt that copied the averages then would file the new day's prices under the old
    date (review of PR #190: 100 at midnight, 900 by the rerun, archived as yesterday's
    900). So that snapshot stays lost: what the failed attempt did write is kept, nothing
    is added, and every run for the day reports it. An attempt that died while copying,
    before it went on, is different: its part is removed and the copy is made again.
    """
    if run.get("archive_done"):
        logging.info("The averages of %s are archived already; not copying them again.", day.date())
        return None
    if run.get("averages_moved_on"):
        logging.error("The snapshot of %s was lost when an earlier attempt failed. The averages have moved on "
                      "since, so it is not rebuilt.", day.date())
        return f"archive: the snapshot of {day:%Y-%m-%d} was lost by an earlier attempt and is not rebuilt"
    try:
        if run["attempts"] > 1:
            removed = _remove_partial_snapshot(archive, day, run["first_started_at"])
            logging.info("Removed %d archive document(s) an earlier attempt left for %s.", removed, day.date())
        archived = _copy_averages(averages, archive, day)
        logging.info("Archived %d averages document(s) for %s.", archived, day.date())
        _record(runs, run, {"archived": archived, "archive_done": True})
        return None
    except Exception as exc:
        logging.exception("Archiving the averages of %s failed.", day.date())
        return f"archive: {exc!r}"


def _claim_run(runs, day: datetime, now: datetime) -> Dict[str, Any]:
    """This run's record for `day`: a new one, or an earlier attempt's taken over.

    One record per archived day, keyed by job and day, so the insert decides between two
    runs started together, and a conditional update between two that take an earlier
    attempt over. Raises _RunInFlight when another run holds the day.
    """
    run_id = f"{JOB_NAME}:{day:%Y-%m-%d}"
    record = {
        "_id": run_id, "job": JOB_NAME, "day": day, "status": "running", "attempts": 1,
        "first_started_at": now, "started_at": now, "finished_at": None,
        "archive_done": False, "averages_moved_on": False, "archived": None, "deleted": None, "error": None,
    }
    try:
        runs.insert_one(record)
        return record
    except DuplicateKeyError:
        pass

    earlier = runs.find_one({"_id": run_id})
    if earlier["status"] == "running" and now - earlier["started_at"] < RUN_STALE_AFTER:
        raise _RunInFlight(
            f"A run for {day:%Y-%m-%d} that started at {earlier['started_at']:%H:%M:%S} UTC is still in flight")

    # Taken over only if the record is still as it was read: of two runs that both read a
    # failed or dead attempt, the second finds the attempt count moved and stands down.
    restart = {"status": "running", "started_at": now, "finished_at": None, "error": None}
    as_read = {"_id": run_id, "attempts": earlier["attempts"], "started_at": earlier["started_at"]}
    if runs.update_one(as_read, {"$set": restart, "$inc": {"attempts": 1}}).matched_count != 1:
        raise _RunInFlight(f"Another run took the run for {day:%Y-%m-%d} over first")
    return {**earlier, **restart, "attempts": earlier["attempts"] + 1}


def _record(runs, run: Dict[str, Any], fields: Dict[str, Any]) -> None:
    """Note `fields` on the run's record. Never raises: the record must not cost the work."""
    run.update(fields)
    if run.get("_id") is None:
        return
    try:
        runs.update_one({"_id": run["_id"]}, {"$set": fields})
    except Exception:
        logging.exception("Could not update the record of this run.")


def _copy_averages(averages, archive, day: datetime) -> int:
    """Copy the averages into the archive under `day`, a batch at a time. Returns how many.

    One document per (name, tier, shiny). The averages should hold each key once; when they
    do not, the newest document of the key is the one archived (newest first by _id, which
    walks the _id index and sorts nothing), so duplicates there no longer multiply here.
    """
    copied = 0
    seen = set()
    batch: List[Dict[str, Any]] = []
    # Left to itself the driver fetches up to 16 MB per round trip and decodes all of it at once.
    for doc in averages.find({}).sort("_id", -1).batch_size(ARCHIVE_BATCH_SIZE):
        key = (doc.get("name"), doc.get("tier"), doc.get("shiny"))
        if key in seen:
            continue
        seen.add(key)
        doc.pop("_id", None)  # the archive document gets an id of its own
        doc["timestamp"] = day
        batch.append(doc)
        if len(batch) >= ARCHIVE_BATCH_SIZE:
            archive.insert_many(batch, ordered=False)
            copied += len(batch)
            batch = []
    if batch:
        archive.insert_many(batch, ordered=False)
        copied += len(batch)
    return copied


def _remove_partial_snapshot(archive, day: datetime, first_started_at: datetime) -> int:
    """Delete what earlier attempts of this day's run wrote before they stopped.

    Only a run for `day` writes archive documents labelled `day`, and every one it wrote
    has an id created after the first attempt began. The id bound is what keeps this off a
    scan of the whole archive, which has no index on timestamp.
    """
    written_since = ObjectId.from_datetime(first_started_at - ID_CLOCK_SLACK)
    return archive.delete_many({"_id": {"$gte": written_since}, "timestamp": day}).deleted_count


def main() -> int:
    """Exit status of the process: non-zero when a step failed, so the dyno's exit line says so."""
    return 0 if archive_and_summarize() else 1


if __name__ == "__main__":
    sys.exit(main())
