"""Redis ring-buffer log handler.

Pushes formatted log records to the Redis key ``korado:app_logs`` and keeps
the list capped at LOG_BUFFER_SIZE entries (newest first via LPUSH).
This gives in-container tools a reliable source of recent log output without
requiring a file sink or log driver configuration.
"""
import logging
import os

LOG_KEY = "korado:app_logs"
LOG_BUFFER_SIZE = 1000


class RedisLogHandler(logging.Handler):
    def __init__(self, redis_url: str | None = None):
        super().__init__()
        self._redis_url = redis_url or os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self._client = None

    def _get_client(self):
        if self._client is None:
            import redis
            self._client = redis.from_url(self._redis_url, decode_responses=True)
        return self._client

    def emit(self, record: logging.LogRecord):
        try:
            line = self.format(record)
            r = self._get_client()
            r.lpush(LOG_KEY, line)
            r.ltrim(LOG_KEY, 0, LOG_BUFFER_SIZE - 1)
        except Exception:
            # Never let logging errors crash the app
            self.handleError(record)


def install(level: int = logging.INFO):
    """Attach the Redis log handler to the root logger."""
    handler = RedisLogHandler()
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(handler)
