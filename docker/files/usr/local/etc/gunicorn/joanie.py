# Gunicorn-django settings
bind = ["0.0.0.0:8000"]
name = "joanie"
python_path = "/app"

# Run
graceful_timeout = 90
timeout = 90
workers = 3
# Threaded workers keep notifying the arbiter during long streaming responses
# (e.g. CSV exports), so they are not killed by `timeout` mid-stream.
worker_class = "gthread"
threads = 4

# Logging
# Using '-' for the access log file makes gunicorn log accesses to stdout
accesslog = "-"
# Using '-' for the error log file makes gunicorn log errors to stderr
errorlog = "-"
loglevel = "info"
