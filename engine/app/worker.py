"""Worker process: `python -m app.worker` (same image as the API, a second process / Cloud Run service)."""
import logging

from . import replay  # noqa: F401  (registers its job handlers)
from .jobs import worker_loop
from .privacy import install_log_filter

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    install_log_filter()
    worker_loop()
