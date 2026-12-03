import threading
import time


class TTLCache:
    """Cache en mémoire avec expiration, sûr entre threads, de taille bornée."""

    def __init__(self, maxsize=1024):
        self._store = {}
        self._maxsize = maxsize
        self._lock = threading.Lock()

    def get(self, key):
        """Return cached value if it exists and is not expired."""
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            value, expires_at = item
            if time.monotonic() >= expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key, value, ttl_seconds):
        """Store a value with an expiration time."""
        with self._lock:
            now = time.monotonic()
            if key not in self._store and len(self._store) >= self._maxsize:
                self._store = {k: v for k, v in self._store.items() if v[1] > now}
                while len(self._store) >= self._maxsize:      # encore plein : plus ancienne entrée
                    del self._store[next(iter(self._store))]
            self._store[key] = (value, now + ttl_seconds)

    def delete(self, key):
        with self._lock:
            self._store.pop(key, None)

    def clear(self):
        with self._lock:
            self._store.clear()


# Shared cache instance
cache = TTLCache()
