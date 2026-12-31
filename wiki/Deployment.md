# Deployment

**Sources:** `Procfile`, `modules/gunicorn_config.py`, `jobs/archive_tm_items.py`, `jobs/refresh_wynncraft_pools.py`, `app.py`

## Production (Heroku + Gunicorn)

### Process Configuration

The `Procfile` defines a single web dyno:

```
web: gunicorn 'modules:create_app()' -c modules/gunicorn_config.py
```

### Gunicorn Settings

**Source:** `modules/gunicorn_config.py`

| Setting | Value | Purpose |
|---------|-------|---------|
| Workers | 4 (`gthread`) | Separate processes; memory scales with these |
| Threads | 4 per worker | Concurrent request handling (16 requests at once) |
| Max requests | 20000 + up to 4000 jitter | Recycles workers so memory growth cannot accumulate |
| Keep-alive | 0 | Connections close after each response |
| Log level | INFO | Operational visibility |
| Error log | stdout (`"-"`) | Heroku log drain |
| Access log | stdout (`"-"`) | Heroku log drain |
| Access log format | Gunicorn's default plus `key_owner="..."` | Shows which API key's owner made the request (`-` without a key); the key itself is never logged |
| `worker_exit` hook | `shutdown_workers()` | Graceful queue/buffer shutdown |

### Worker Isolation

Each of the 4 Gunicorn workers is an independent process with its own:
- Flask application instance
- MongoDB connection pool (max 50 connections)
- Background queue worker thread
- Wynncraft API in-memory cache
- API usage buffer

Total maximum MongoDB connections: 4 workers x 50 pool size = 200 connections per database client.

### Worker Exit Hook

When a worker exits (due to recycling, scaling, or deployment):

```python
def worker_exit(server, worker):
    from modules.utils.queue_worker import shutdown_workers
    shutdown_workers()
```

This ensures:
1. Remaining queue items are processed
2. Buffered API usage counts are flushed to MongoDB
3. No data is lost during deployments

## Development Mode

```python
# app.py
app.run(
    host="0.0.0.0",
    port=int(os.environ.get("PORT", 5000)),
    debug=(Config.ENVIRONMENT != "prod")
)
```

- Port: 5000 (default) or `PORT` env var
- Debug mode: enabled when `ENVIRONMENT != "prod"`
- Single process, single thread (Flask dev server)
- Static file caching: `SEND_FILE_MAX_AGE_DEFAULT = 31536000` (1 year)
- Compact JSON: `JSON_SORT_KEYS = False`

## Nightly Archive Job

**Source:** `jobs/archive_tm_items.py`

The archive job is designed to be run once per day by an external scheduler (e.g., Heroku Scheduler). It is NOT a continuously running process.

### Execution

```bash
python -m jobs.archive_tm_items
```

Or called directly:

```python
archive_and_summarize(offset=0, force_update=False)
```

### What It Does

Given `offset=0` (default, meaning "yesterday"):

1. **Define the day and the cutoff:**
   - the archived day = yesterday midnight UTC
   - the cutoff = today midnight UTC

2. **Archive:** Copy the `MARKET_AVERAGES` documents into `MARKET_ARCHIVE` with `timestamp` = the archived day
   - Written in batches of `ARCHIVE_BATCH_SIZE` (1,000), so memory does not grow with the collection
   - One document per `(name, tier, shiny)`; removes `_id` so MongoDB generates new ones
   - Once per day: a second run for the same day does not copy again

3. **Cleanup:** Delete every `MARKET_LISTINGS` document with a timestamp before the cutoff
   - A cutoff, not one day's window: a night the job missed is cleaned up by the next run

4. **Recalculate:** Call `update_moving_averages_complete()` for the listings since the cutoff
   - Date window: `[cutoff, cutoff + 1 day)`
   - This advances the EMA by one day using the newly created archive entry as the prior

A step that fails does not stop the ones after it (the listings are deleted even when the archive could not be written), and the process then exits with status 1.

### Run Records

Each run writes one document to `job_runs`, keyed `archive_tm_items:<archived day>`: `status` (`running`, `done`, `failed`), `started_at`, `finished_at`, `attempts`, `archived`, `deleted` (over all attempts for the day) and `error`. Heroku keeps only a few seconds of this app's logs, so this record is where a failed night shows.

A run that finds the day's record still `running` and younger than 30 minutes does nothing (the scheduler may start a job twice). An older `running` record or a `failed` one is taken over, by a conditional update so that of two runs taking it over only one goes on.

What a taken-over run does about the snapshot depends on how far the earlier attempt got:

- It died while copying (never went on to delete or recalculate): what it left in the archive for that day is removed and the copy is made again.
- Its snapshot failed and it went on (`averages_moved_on: true`): the snapshot stays lost. The averages are the new day's by then, and copying them would file the new day's prices under the old date. What the failed attempt did write is kept, nothing is added, and every run for that day ends `failed` with an error naming the lost snapshot.

### Offset Parameter

The `offset` parameter shifts the archived day and the cutoff backwards:
- `offset=0` -- archives yesterday, deletes listings from before today (default)
- `offset=1` -- archives the day before yesterday, deletes listings from before yesterday

### force_update Parameter

When `True`, bypasses the staleness check in `update_moving_averages()` and recalculates all items regardless of whether their listings have changed.

## Official Wynncraft Pool Refresh

**Source:** `jobs/refresh_wynncraft_pools.py`

Run the job from an external scheduler (for example Heroku Scheduler):

```bash
python -m jobs.refresh_wynncraft_pools
```

**This job must be scheduled in every environment.** It is the only writer of
pool data: without it, the pool endpoints and pages are empty after the next
weekly reset. Every 10 minutes is enough; new pools then appear within about 10
minutes of a reset. Run it once by hand after the first deployment.

It fetches the official lootrun and raid pools from `GET /v3/map/loot-pools` and
updates the `lootpool` and `raidpool` collections. When rewards changed it also
downloads Wynncraft's item data (6 requests, about 6 MB). A MongoDB lease keeps
runs apart: after a success the next refresh is due in five minutes, after a
failure in one minute. The job exits with status 1 when a due refresh fails, and
with 0 when another run holds the lease.

See [Loot Pool](Loot-Pool.md#data-source) for how rewards are converted.

## Environment Variables

See [Configuration](Configuration.md) for the complete list.

## Dependencies

Core Python dependencies (from `requirements.txt`):

| Package | Purpose |
|---------|---------|
| Flask | Web framework |
| gunicorn | WSGI server |
| pymongo | MongoDB driver |
| requests | HTTP client (Wynncraft API) |
| python-decouple | Environment variable management |
| pydantic | Request validation |
