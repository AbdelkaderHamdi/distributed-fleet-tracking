"""Paramètres du générateur, surchargeables par variables d'environnement (.env).

Les variables sont lues à l'import mais jamais validées à l'import : les erreurs
sont collectées puis signalées d'un seul coup par ``validate()``, appelée au
démarrage par ``generator.main``. Importer ce module ne lève donc jamais, et
l'opérateur voit toutes les valeurs invalides en une seule fois.
"""

import math
import os

from dotenv import load_dotenv

load_dotenv()

# Plus grand numéro de camion : vehicle_id = "VH-" + 6 chiffres (validateur init-db.js).
MAX_TRUCKS = 999_999

_ERRORS = []


class ConfigError(ValueError):
    """Une ou plusieurs variables d'environnement sont invalides."""


def _raw(name):
    value = os.getenv(name)
    return None if value is None or not value.strip() else value.strip()


def _number(name, default, cast, minimum=None, maximum=None):
    raw = _raw(name)
    if raw is None:
        return default
    kind = "entier" if cast is int else "nombre"
    try:
        value = cast(raw)
    except ValueError:
        _ERRORS.append(f"{name}={raw!r} : {kind} attendu")
        return default
    if isinstance(value, float) and not math.isfinite(value):
        _ERRORS.append(f"{name}={raw!r} : {kind} fini attendu")
        return default
    if minimum is not None and value < minimum:
        _ERRORS.append(f"{name}={raw!r} : doit être >= {minimum}")
        return default
    if maximum is not None and value > maximum:
        _ERRORS.append(f"{name}={raw!r} : doit être <= {maximum}")
        return default
    return value


def _choice(name, default, choices):
    raw = _raw(name)
    if raw is None:
        return default
    if raw.lower() not in choices:
        _ERRORS.append(f"{name}={raw!r} : valeurs possibles {', '.join(choices)}")
        return default
    return raw.lower()


def _flag(name, default):
    raw = _raw(name)
    if raw is None:
        return default
    if raw.lower() in ("on", "true", "1", "yes"):
        return True
    if raw.lower() in ("off", "false", "0", "no"):
        return False
    _ERRORS.append(f"{name}={raw!r} : on/off attendu")
    return default


def _write_concern(name, default):
    raw = _raw(name)
    if raw is None:
        return default
    if raw.lower() == "majority" or raw.isdigit():
        return raw.lower()
    _ERRORS.append(f"{name}={raw!r} : entier ou 'majority' attendu")
    return default


def validate():
    """Lève ConfigError si une variable d'environnement est invalide."""
    if _ERRORS:
        raise ConfigError("Configuration invalide :\n  - " + "\n  - ".join(_ERRORS))


# --- MongoDB -----------------------------------------------------------------
# L'URI peut contenir des identifiants (mongodb://user:motdepasse@hote/...) :
# elle ne doit jamais être écrite dans les journaux.
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
DB_NAME = os.getenv("DB_NAME", "fleet")
# "majority" (aucune écriture confirmée perdue) ou un entier, ex. "1" (plus rapide)
WRITE_CONCERN = _write_concern("WRITE_CONCERN", "majority")

# --- Simulation --------------------------------------------------------------
TRUCK_COUNT = _number("TRUCK_COUNT", 100, int, 1, MAX_TRUCKS)
# Intervalle entre deux messages d'un camion (secondes simulées)
INTERVAL_SECONDS = _number("INTERVAL_SECONDS", 5.0, float, 0.001)
BATCH_SIZE = _number("BATCH_SIZE", 500, int, 1)
# "realtime" : un cycle toutes les INTERVAL_SECONDS, ts = maintenant
# "backfill" : horloge simulée sans attente, se termine à maintenant
MODE = _choice("MODE", "realtime", ("realtime", "backfill"))
# Backfill : nombre total de documents à produire
DOCS = _number("DOCS", 1_000_000, int, 1)
# Realtime : durée totale en secondes ; 0 = exécution continue
DURATION_SECONDS = _number("DURATION_SECONDS", 0, int, 0)
# Graine aléatoire : même graine = même jeu de données
SEED = _number("SEED", 42, int)
# Nombre de processus de génération (multiprocessing)
WORKERS = _number("WORKERS", 1, int, 1)
# Météo réelle (Open-Meteo) au démarrage : "on" / "off"
WEATHER = _flag("WEATHER", True)
# Niveau de journalisation
LOG_LEVEL = _choice("LOG_LEVEL", "info", ("debug", "info", "warning", "error", "critical")).upper()

# --- Modèle physique -----------------------------------------------------------
# Vitesse maximale d'un camion (km/h)
TRUCK_MAX_SPEED = 100.0
# Accélération / freinage maximal (km/h par seconde)
ACCEL_KMH_PER_S = 2.0
BRAKE_KMH_PER_S = 4.0
# Écart-type du bruit de vitesse (km/h)
SPEED_NOISE = 2.0
# Réservoir (litres)
TANK_LITERS = 400.0
# Seuil de ravitaillement (%)
REFUEL_THRESHOLD_PCT = 15.0
# Seuil de surchauffe utilisé par le pipeline d (°C)
OVERHEAT_THRESHOLD_C = 105.0
# Part des camions sujets aux anomalies
OVERHEAT_PRONE_RATIO = 0.01
FUEL_LEAK_RATIO = 0.01

# Fichier des itinéraires pré-calculés (build_routes.py)
ROUTES_FILE = os.getenv(
    "ROUTES_FILE",
    os.path.join(os.path.dirname(__file__), "data", "routes_osrm.json"),
)
