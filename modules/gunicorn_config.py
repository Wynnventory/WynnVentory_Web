# ------------------------------------------------------
# 1) Enable INFO-level logging for both your app and Gunicorn
loglevel = "info"

# 2) Ship Gunicorn’s error- and access-logs to stdout (Heroku captures stdout)
errorlog = "-"
accesslog = "-"

# ------------------------------------------------------
# 3) Concurrency. Every worker is a full copy of the app, so memory scales with
#    workers, while requests mostly wait on MongoDB, which threads handle well.
#    `workers` here takes precedence over the WEB_CONCURRENCY config var.
worker_class = "gthread"
workers = 4
threads = 4

# Close each connection after its response, as the sync workers did. With
# keep-alive on, a recycled worker would drop connections the router still reuses.
keepalive = 0

# 4) Replace each worker after this many requests so slow memory growth cannot
#    accumulate. The jitter keeps the workers from restarting together.
max_requests = 20000
max_requests_jitter = 4000

# ------------------------------------------------------

def worker_exit(server, worker):
    """
    Called whenever a Gunicorn worker is about to exit.
    This is the safest place to flush any in‐memory buffers.
    """
    from modules.utils.queue_worker import shutdown_workers
    shutdown_workers()
