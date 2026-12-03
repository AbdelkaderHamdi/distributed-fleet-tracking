"""Lancement du générateur de télémétrie (v2).

Exemples (depuis la racine du dépôt) :
  python -m generator.main                                   # realtime, paramètres du .env
  python -m generator.main --mode backfill --docs 1000000 --trucks 5000 --workers 4
  python -m generator.main --mode realtime --trucks 2000 --duration 600
  WRITE_CONCERN=1 python -m generator.main --mode backfill --docs 200000

Dans Docker :
  docker compose -f infra/docker-compose.rs.yml --profile app run --rm generator \\
      python -m generator.main --mode backfill --docs 1000000 --trucks 5000 --workers 4

Code de sortie : 0 = exécution terminée (les erreurs d'écriture éventuelles sont comptées dans
le résumé), 1 = démarrage ou écriture impossible, 2 = configuration invalide.

Le bloc « === Résumé === » est imprimé tel quel sur la sortie standard : les scripts
infra/scripts/bench_*.sh et shard-experiment.sh en extraient les chiffres par expression
régulière. Ne pas modifier son format sans adapter ces scripts.
"""

import argparse
import logging
import math
import multiprocessing as mp
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from pymongo import MongoClient
from pymongo.errors import PyMongoError

from . import config as cfg
from .logging_setup import setup_logging
from .producer import parse_write_concern, request_stop, run_worker
from .route_network import RouteDataError, load_routes
from .weather_context import load_weather

log = logging.getLogger("generator")

MAX_SIMULATED_SPAN_S = 10 * 365 * 86400     # au-delà, la date de départ du backfill déborde


def _int_arg(minimum, maximum=None):
    def parse(text):
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"entier attendu, reçu {text!r}") from None
        if value < minimum or (maximum is not None and value > maximum):
            bound = f"entre {minimum} et {maximum}" if maximum is not None else f">= {minimum}"
            raise argparse.ArgumentTypeError(f"doit être {bound}, reçu {value}")
        return value
    return parse


def _positive_float(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"nombre attendu, reçu {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"doit être > 0, reçu {text!r}")
    return value


def _write_concern_arg(text):
    try:
        parse_write_concern(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return text


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Générateur de télémétrie de camions")
    p.add_argument("--mode", choices=["realtime", "backfill"], default=cfg.MODE)
    p.add_argument("--docs", type=_int_arg(1), default=cfg.DOCS,
                   help="backfill : documents à produire")
    p.add_argument("--trucks", type=_int_arg(1, cfg.MAX_TRUCKS), default=cfg.TRUCK_COUNT,
                   help=f"nombre de camions (1 à {cfg.MAX_TRUCKS} : vehicle_id sur 6 chiffres)")
    p.add_argument("--workers", type=_int_arg(1), default=cfg.WORKERS)
    p.add_argument("--batch", type=_int_arg(1), default=cfg.BATCH_SIZE)
    p.add_argument("--interval", type=_positive_float, default=cfg.INTERVAL_SECONDS)
    p.add_argument("--duration", type=_int_arg(0), default=cfg.DURATION_SECONDS,
                   help="realtime : durée en s (0 = continu)")
    p.add_argument("--write-concern", type=_write_concern_arg, default=cfg.WRITE_CONCERN)
    p.add_argument("--seed", type=int, default=cfg.SEED)
    p.add_argument("--no-weather", action="store_true", help="météo neutre, sans appel API")
    return p.parse_args(argv)


def _forward_stop(signum, frame):
    """Processus principal : arrête proprement les workers au lieu de les tuer."""
    request_stop()
    if os.name == "nt":     # Windows : Ctrl-C atteint déjà tous les processus de la console
        return
    for child in mp.active_children():
        try:
            os.kill(child.pid, signum)
        except OSError:
            pass


def main(argv=None):
    setup_logging(cfg.LOG_LEVEL)
    try:
        cfg.validate()
    except cfg.ConfigError as exc:
        log.error(str(exc))
        return 2
    args = parse_args(argv)
    settings = {
        "mongo_uri": cfg.MONGO_URI, "db_name": cfg.DB_NAME, "mode": args.mode,
        "trucks": args.trucks, "batch_size": args.batch, "interval": args.interval,
        "duration": args.duration, "write_concern": args.write_concern, "seed": args.seed,
        "log_level": cfg.LOG_LEVEL,
    }
    workers = max(1, min(args.workers, args.trucks))

    # Vérifie la connexion avant de lancer les processus (l'URI n'est jamais journalisée)
    client = MongoClient(cfg.MONGO_URI, serverSelectionTimeoutMS=5000, appname="fleet-generator")
    try:
        client.admin.command("ping")
    except PyMongoError as exc:
        log.error(f"Connexion MongoDB impossible ({type(exc).__name__}) : vérifier MONGO_URI et "
                  f"l'état du cluster. Détail : {str(exc)[:300]}")
        return 1
    finally:
        client.close()
    log.info("Connexion MongoDB réussie.")

    try:
        routes = load_routes()
    except RouteDataError as exc:
        log.error(str(exc))
        return 1
    src = routes[0].source
    log.info(f"Itinéraires : {len(routes)} ({'routes réelles OSRM' if src == 'osrm' else 'simplifiés'}), "
             f"{sum(len(r.fuel_stops_km) for r in routes)} stations-service")

    weather = load_weather(enabled=cfg.WEATHER and not args.no_weather)
    if weather:
        rainy = [r for r, w in weather.items() if w["rain"] > 0.5]
        log.info(f"Météo : {len(weather)} régions" + (f", pluie à {', '.join(rainy)}" if rainy else ""))
    else:
        log.info("Météo : neutre")

    start_iso, steps = None, None
    if args.mode == "backfill":
        steps = math.ceil(args.docs / args.trucks)
        span_s = (steps - 1) * args.interval
        if span_s > MAX_SIMULATED_SPAN_S:
            log.error(f"Backfill trop long : {span_s / 86400:.0f} jours simulés (maximum "
                      f"{MAX_SIMULATED_SPAN_S // 86400}). Réduire --docs ou augmenter --trucks.")
            return 2
        end = datetime.now(timezone.utc)
        start = end - timedelta(seconds=span_s)
        start_iso = start.isoformat()
        log.info(f"Backfill : {args.trucks} camions x {steps} cycles = {args.trucks * steps} docs, "
                 f"de {start:%Y-%m-%d %H:%M:%S} à {end:%H:%M:%S} UTC")
    log.info(f"Démarrage : {args.trucks} camions, {workers} processus, lots de {args.batch}, "
             f"w={args.write_concern}, mode={args.mode}")

    t0 = time.perf_counter()
    jobs = [(i, workers, settings, weather, start_iso, steps) for i in range(workers)]
    try:
        if workers == 1:
            results = [run_worker(*jobs[0])]
        else:
            for name in ("SIGINT", "SIGTERM"):
                signal.signal(getattr(signal, name), _forward_stop)
            with mp.get_context("spawn").Pool(workers) as pool:
                results = pool.starmap(run_worker, jobs)
    except PyMongoError as exc:     # ex. remplissage de vehicles impossible après les reprises
        log.error(f"Arrêt : écriture impossible ({type(exc).__name__}: {str(exc)[:300]})")
        return 1
    wall = time.perf_counter() - t0

    docs = sum(r["docs"] for r in results)
    errors = sum(r["errors"] for r in results)
    retries = sum(r["retries"] for r in results)
    lat = [r["latency_ms_mean"] for r in results if r["latency_ms_mean"] is not None]
    st = [r["state_latency_ms_mean"] for r in results if r["state_latency_ms_mean"] is not None]
    print("\n=== Résumé ===")
    print(f"Documents insérés : {docs} | Erreurs : {errors} | Reprises : {retries}")
    print(f"Durée : {wall:.1f} s | Débit global : {docs / wall:.0f} msg/s")
    if lat:
        print(f"Latence moyenne d'un insert_many : {sum(lat) / len(lat):.1f} ms"
              + (f" | mise à jour vehicle_state : {sum(st) / len(st):.1f} ms" if st else ""))
    print("Simulation terminée.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
