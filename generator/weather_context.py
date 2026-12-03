"""Météo réelle par région (G11), lue une fois au démarrage via Open-Meteo.

Effet sur la simulation : la pluie réduit la vitesse de 15 %, la température
ambiante décale la température moteur. Sans Internet (ou WEATHER=off), la
simulation continue avec une météo neutre (22 °C, pas de pluie).

Les 12 régions sont interrogées en parallèle : le démarrage ne dépend plus de la somme
des délais d'expiration quand l'API est lente ou injoignable.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .providers.weather import get_weather
from .routes import CITIES

log = logging.getLogger(__name__)

MAX_PARALLEL_REQUESTS = 6


def _local_now(tz_name):
    """Heure courante dans le fuseau renvoyé par l'API (les heures sont locales à la région)."""
    try:
        return datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return datetime.now()


def _region_weather(region, lon, lat, now):
    try:
        w = get_weather(lat, lon)
        local = now or _local_now(w.get("timezone"))
        hour_prefix = local.strftime("%Y-%m-%dT%H")
        # Pas de repli sur l'index 0 (minuit) : une heure absente = données inutilisables
        idx = next((i for i, t in enumerate(w["time"]) if t.startswith(hour_prefix)), None)
        if idx is None:
            log.warning(f"Météo {region} : heure {hour_prefix} absente de la réponse, ignorée")
            return None
        temperature = w["temperature"][idx]
        if temperature is None:
            log.warning(f"Météo {region} : température absente, ignorée")
            return None
        return {"temperature": float(temperature), "rain": float(w["rain"][idx] or 0.0)}
    except (RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
        log.warning(f"Météo {region} indisponible ({type(exc).__name__}) : météo neutre")
        return None


def load_weather(enabled=True, now=None):
    """{région: {"temperature": °C, "rain": mm}} pour l'heure courante."""
    if not enabled:
        return {}
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_REQUESTS) as pool:
        futures = {region: pool.submit(_region_weather, region, lon, lat, now)
                   for region, (lon, lat) in CITIES.items()}
        results = {region: f.result() for region, f in futures.items()}
    return {region: w for region, w in results.items() if w is not None}
