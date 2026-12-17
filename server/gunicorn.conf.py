import os

bind = "0.0.0.0:5000"
# Exactly one worker: live meter WebSocket connections are kept in this process's memory.
workers = 1
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", "100"))
timeout = 120
# A meter downloading a firmware image on a weak link asks for the next 16 KB piece on the same (TLS) connection: do not close it after the
# default 2 s, a new TLS handshake costs the meter ~50 KB of heap (gthread keeps idle connections without a thread).
keepalive = 15
graceful_timeout = 10
accesslog = "-"
errorlog = "-"
