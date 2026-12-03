"""Compteurs du générateur : documents insérés, erreurs, débit, latence par lot.

Mémoire bornée : en exécution continue (DURATION_SECONDS=0), les latences ne sont
conservées que sur une fenêtre glissante (le centile 95 porte sur cette fenêtre) ;
les moyennes et les compteurs, eux, portent sur toute l'exécution.
"""

import logging
import time
from collections import deque

log = logging.getLogger(__name__)

LATENCY_WINDOW = 50_000     # derniers lots conservés pour le centile 95


class Metrics:
    def __init__(self, label="", window=LATENCY_WINDOW):
        self.label = label
        self.start_time = time.perf_counter()
        self.messages_sent = 0
        self.errors = 0
        self.retries = 0
        self.batches = 0
        self.batch_latencies_ms = deque(maxlen=window)   # insert_many seul (plan : < 100 ms)
        self.state_latencies_ms = deque(maxlen=window)   # mise à jour de vehicle_state
        self._insert_total_ms = 0.0
        self._state_total_ms = 0.0
        self._state_batches = 0

    def record_batch(self, inserted, latency_ms, state_latency_ms=None):
        self.messages_sent += inserted
        self.batches += 1
        self.batch_latencies_ms.append(latency_ms)
        self._insert_total_ms += latency_ms
        if state_latency_ms is not None:
            self.state_latencies_ms.append(state_latency_ms)
            self._state_total_ms += state_latency_ms
            self._state_batches += 1

    def record_error(self):
        self.errors += 1

    def record_retry(self):
        self.retries += 1

    def elapsed(self):
        return max(time.perf_counter() - self.start_time, 0.001)

    def summary(self):
        lat = sorted(self.batch_latencies_ms)
        elapsed = self.elapsed()
        return {
            "label": self.label,
            "docs": self.messages_sent,
            "errors": self.errors,
            "retries": self.retries,
            "elapsed_s": round(elapsed, 2),
            "throughput_docs_s": round(self.messages_sent / elapsed, 1),
            "batches": self.batches,
            "latency_ms_mean": (round(self._insert_total_ms / self.batches, 1)
                                if self.batches else None),
            "latency_ms_p95": round(lat[int(0.95 * (len(lat) - 1))], 1) if lat else None,
            "state_latency_ms_mean": (round(self._state_total_ms / self._state_batches, 1)
                                      if self._state_batches else None),
        }

    def report(self, prefix=""):
        s = self.summary()
        lat = f"{s['latency_ms_mean']} ms" if s["latency_ms_mean"] is not None else "-"
        if s["state_latency_ms_mean"] is not None:
            lat += f" (+ vehicle_state {s['state_latency_ms_mean']} ms)"
        log.info(
            f"{self.label}{prefix}Messages insérés : {s['docs']} | Erreurs : {s['errors']} | "
            f"Reprises : {s['retries']} | Temps : {s['elapsed_s']:.1f} s | "
            f"Débit moyen : {s['throughput_docs_s']:.1f} msg/s | Latence insert_many : {lat}"
        )
