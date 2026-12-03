"""Boucle de génération et d'écriture dans MongoDB (un processus = un worker).

À chaque cycle :
  1. chaque camion du worker produit un document telemetry ;
  2. les documents sont insérés par lots : insert_many(ordered=False) ;
  3. vehicle_state reçoit la dernière position de chaque camion du lot
     (bulk_write d'UpdateOne(..., upsert=True)).

Modes :
  - realtime : un cycle toutes les INTERVAL_SECONDS, ts = maintenant ;
  - backfill : l'horloge simulée avance sans attendre et se termine à
    « maintenant » (fenêtres « dernière heure » non vides).

Pendant une bascule du primaire, les lots sont rejoués (5 tentatives) : les
documents gardent leur _id (ajouté par pymongo au premier envoi), donc un
document déjà inséré n'est pas dupliqué (erreur 11000 ignorée).

Arrêt propre : SIGINT / SIGTERM (docker stop) positionnent un drapeau ; le cycle en
cours se termine, puis le worker renvoie son résumé au lieu d'être tué en plein lot.
"""

import logging
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

from pymongo import MongoClient, ReplaceOne, UpdateOne
from pymongo.errors import AutoReconnect, BulkWriteError, PyMongoError
from pymongo.write_concern import WriteConcern

from .logging_setup import setup_logging
from .metrics import Metrics
from .route_network import load_routes
from .vehicle import Vehicle

log = logging.getLogger(__name__)

MAX_RETRIES = 5
DUPLICATE_KEY = 11000
REPORT_EVERY_S = 5          # période du point d'avancement (realtime)
OVERRUN_WARN_EVERY_S = 30   # période minimale entre deux alertes « cycle en retard »

# Drapeau d'arrêt du processus, positionné par les gestionnaires de signaux.
STOP = threading.Event()


def request_stop(signum=None, frame=None):
    STOP.set()


def install_signal_handlers():
    """SIGINT / SIGTERM : arrêt propre à la fin du cycle en cours."""
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, request_stop)
        except ValueError:      # hors du thread principal : rien à installer
            pass


def parse_write_concern(value):
    """« majority » ou un entier (« 1 »). Toute autre valeur est refusée."""
    text = str(value).strip().lower()
    if text == "majority":
        return WriteConcern(w="majority")
    if text.isdigit():
        return WriteConcern(w=int(text))
    raise ValueError(f"write concern invalide : {value!r} (entier ou 'majority' attendu)")


class Producer:
    def __init__(self, db, vehicle_numbers, settings, weather=None, label="",
                 start_ts=None, stop_event=None):
        self.settings = s = settings
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        wc = parse_write_concern(s["write_concern"])
        self.telemetry = db.get_collection("telemetry", write_concern=wc)
        self.state = db.get_collection("vehicle_state", write_concern=wc)
        self.vehicles_coll = db.get_collection("vehicles", write_concern=wc)

        routes = load_routes()
        # start_ts : date simulée de départ (backfill), pour des trip_id reproductibles
        self.vehicles = [Vehicle(n, routes, seed=s["seed"], weather=weather, start_ts=start_ts)
                         for n in vehicle_numbers]
        self.metrics = Metrics(label)

    # --------------------------------------------------------------- écriture
    def _with_retry(self, fn):
        """Exécute fn ; rejoue pendant une bascule du primaire."""
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return fn()
            except AutoReconnect as exc:      # inclut NotPrimaryError, timeouts réseau
                if attempt == MAX_RETRIES or self.stop_event.is_set():
                    raise
                self.metrics.record_retry()
                log.warning(f"{self.metrics.label}Bascule en cours ({type(exc).__name__}), "
                            f"nouvelle tentative {attempt}/{MAX_RETRIES - 1}")
                time.sleep(attempt)

    def _insert_batch(self, batch):
        label = self.metrics.label
        t0 = time.perf_counter()
        inserted = 0
        try:
            res = self._with_retry(lambda: self.telemetry.insert_many(batch, ordered=False))
            inserted = len(res.inserted_ids)
        except BulkWriteError as exc:
            details = exc.details or {}
            write_errors = details.get("writeErrors", [])
            # Documents insérés lors d'une tentative précédente : clé _id en double
            dups = sum(1 for e in write_errors if e.get("code") == DUPLICATE_KEY)
            inserted = details.get("nInserted", 0) + dups
            refused = [e for e in write_errors if e.get("code") != DUPLICATE_KEY]
            if refused:
                self.metrics.record_error()
                log.error(f"{label}Documents refusés : {refused[0].get('errmsg', '')[:160]}")
            wc_errors = details.get("writeConcernErrors")
            if wc_errors:       # insérés mais non confirmés au niveau demandé
                self.metrics.record_error()
                log.error(f"{label}Write concern non satisfait : "
                          f"{str(wc_errors[0].get('errmsg', ''))[:160]}")
        except PyMongoError as exc:
            self.metrics.record_error()
            log.error(f"{label}Erreur MongoDB : {type(exc).__name__}: {exc}")
            return

        insert_ms = (time.perf_counter() - t0) * 1000

        # Dernière position de chaque camion du lot
        last = {d["vehicle_id"]: d for d in batch}
        ops = [UpdateOne({"_id": vid}, {"$set": {
                   "last_ts": d["ts"], "location": d["location"], "region": d["region"],
                   "speed_kmh": d["speed_kmh"], "engine_temp_c": d["engine_temp_c"],
                   "fuel_level_pct": d["fuel_level_pct"], "route_id": d["route_id"]}},
                   upsert=True)
               for vid, d in last.items()]
        t1 = time.perf_counter()
        try:
            self._with_retry(lambda: self.state.bulk_write(ops, ordered=False))
        except PyMongoError as exc:
            self.metrics.record_error()
            log.error(f"{label}Erreur vehicle_state : {type(exc).__name__}: {exc}")

        self.metrics.record_batch(inserted, insert_ms, (time.perf_counter() - t1) * 1000)

    def _write_cycle(self, documents):
        size = self.settings["batch_size"]
        for start in range(0, len(documents), size):
            self._insert_batch(documents[start:start + size])

    def seed_vehicles(self, ts):
        """Remplit la collection vehicles (relançable sans doublon)."""
        ops = [ReplaceOne({"_id": v.vehicle_id}, v.reference_doc(ts), upsert=True)
               for v in self.vehicles]
        if ops:
            self._with_retry(lambda: self.vehicles_coll.bulk_write(ops, ordered=False))

    # ------------------------------------------------------------------ modes
    def run_backfill(self, start_ts, steps):
        interval = self.settings["interval"]
        report_every = max(1, steps // 10)
        for k in range(steps):
            if self.stop_event.is_set():
                log.warning(f"{self.metrics.label}Arrêt demandé : backfill interrompu "
                            f"au cycle {k}/{steps}")
                break
            ts = start_ts + timedelta(seconds=k * interval)
            self._write_cycle([v.step(interval, ts) for v in self.vehicles])
            if (k + 1) % report_every == 0 or k + 1 == steps:
                self.metrics.report(prefix=f"cycle {k + 1}/{steps} (ts={ts:%H:%M:%S}) ")
        return self.metrics.summary()

    def run_realtime(self, now_fn):
        interval = self.settings["interval"]
        duration = self.settings["duration"]
        last_report = time.perf_counter()
        last_overrun_warn = None
        while not self.stop_event.is_set():
            cycle_start = time.perf_counter()
            ts = now_fn()
            self._write_cycle([v.step(interval, ts) for v in self.vehicles])

            now = time.perf_counter()
            if now - last_report >= REPORT_EVERY_S:
                self.metrics.report()
                last_report = now
            if duration > 0 and self.metrics.elapsed() >= duration:
                break
            spent = now - cycle_start
            if spent > interval and (last_overrun_warn is None
                                     or now - last_overrun_warn >= OVERRUN_WARN_EVERY_S):
                log.warning(f"{self.metrics.label}Cycle en retard : {spent:.1f} s pour un "
                            f"intervalle de {interval:g} s (réduire --trucks ou ajouter des "
                            f"--workers)")
                last_overrun_warn = now
            # wait() et non sleep() : un arrêt demandé interrompt l'attente immédiatement
            self.stop_event.wait(max(0.0, interval - spent))
        if self.stop_event.is_set():
            log.info(f"{self.metrics.label}Arrêt demandé : fin propre du worker")
        self.metrics.report()
        return self.metrics.summary()


def run_worker(worker_id, workers, settings, weather, start_iso=None, steps=None):
    """Point d'entrée d'un processus : camions n tels que (n - 1) % workers == worker_id."""
    setup_logging(settings.get("log_level", "INFO"))     # un processus « spawn » repart de zéro
    install_signal_handlers()

    numbers = [n for n in range(1, settings["trucks"] + 1) if (n - 1) % workers == worker_id]
    label = f"[w{worker_id}] " if workers > 1 else ""
    start_ts = datetime.fromisoformat(start_iso) if start_iso else None
    if settings["mode"] == "backfill" and start_ts is None:
        raise ValueError("start_iso est obligatoire en mode backfill")

    client = MongoClient(settings["mongo_uri"], serverSelectionTimeoutMS=10000,
                         appname="fleet-generator")
    try:
        db = client[settings["db_name"]]
        producer = Producer(db, numbers, settings, weather=weather, label=label,
                            start_ts=start_ts, stop_event=STOP)
        if settings["mode"] == "backfill":
            producer.seed_vehicles(start_ts)
            return producer.run_backfill(start_ts, steps)
        producer.seed_vehicles(datetime.now(timezone.utc))
        return producer.run_realtime(lambda: datetime.now(timezone.utc))
    finally:
        client.close()
