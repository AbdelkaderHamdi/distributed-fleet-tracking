"""Tests des durcissements : configuration, métriques bornées, arrêt propre, cas limites."""

import json
import threading
from datetime import datetime, timezone

import pytest
from pymongo.errors import BulkWriteError

from generator import config as cfg
from generator import weather_context
from generator.metrics import Metrics
from generator.producer import Producer, parse_write_concern
from generator.providers import weather
from generator.providers.cache import TTLCache, cache
from generator.route_network import RouteDataError, load_routes
from generator.vehicle import Vehicle

T0 = datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)
SETTINGS = {"batch_size": 50, "interval": 0.01, "duration": 0,
            "write_concern": "majority", "seed": 42}


# ------------------------------------------------------------------ configuration
@pytest.fixture
def clean_errors():
    saved = list(cfg._ERRORS)
    cfg._ERRORS.clear()
    yield
    cfg._ERRORS[:] = saved


def test_config_accepts_valid_and_rejects_invalid_values(monkeypatch, clean_errors):
    monkeypatch.setenv("T_INT", "250")
    assert cfg._number("T_INT", 1, int, 1, 1000) == 250
    for bad in ("abc", "0", "5000", "nan"):
        monkeypatch.setenv("T_BAD", bad)
        assert cfg._number("T_BAD", 7, float if bad == "nan" else int, 1, 1000) == 7
    assert len(cfg._ERRORS) == 4
    with pytest.raises(cfg.ConfigError):
        cfg.validate()


def test_config_flag_choice_and_write_concern(monkeypatch, clean_errors):
    monkeypatch.setenv("T_FLAG", "off")
    assert cfg._flag("T_FLAG", True) is False
    monkeypatch.setenv("T_FLAG", "peut-etre")
    assert cfg._flag("T_FLAG", True) is True
    monkeypatch.setenv("T_MODE", "BACKFILL")
    assert cfg._choice("T_MODE", "realtime", ("realtime", "backfill")) == "backfill"
    monkeypatch.setenv("T_WC", "Majority")
    assert cfg._write_concern("T_WC", "1") == "majority"
    monkeypatch.setenv("T_WC", "-1")
    cfg._write_concern("T_WC", "1")
    assert len(cfg._ERRORS) == 2


def test_default_config_is_valid():
    assert 1 <= cfg.TRUCK_COUNT <= cfg.MAX_TRUCKS
    assert cfg.MODE in ("realtime", "backfill")


# ------------------------------------------------------------------ cas limites
def test_vehicle_number_bounds_match_vehicle_id_pattern():
    routes = load_routes()
    assert Vehicle(cfg.MAX_TRUCKS, routes).vehicle_id == "VH-999999"
    for bad in (0, -1, cfg.MAX_TRUCKS + 1):
        with pytest.raises(ValueError):
            Vehicle(bad, routes)


def test_trip_id_follows_simulated_start_date():
    routes = load_routes()
    start = datetime(2020, 3, 4, 12, 0, tzinfo=timezone.utc)
    doc = Vehicle(1, routes, start_ts=start).step(5, start)
    assert doc["trip_id"].startswith("TR-20200304-")


def test_parse_write_concern_rejects_garbage():
    for bad in ("quorum", "-1", "", "1.5"):
        with pytest.raises(ValueError):
            parse_write_concern(bad)


# ------------------------------------------------------------------ métriques
def test_metrics_memory_is_bounded_but_totals_are_exact():
    m = Metrics(window=10)
    for i in range(1, 101):
        m.record_batch(5, float(i), state_latency_ms=2.0)
    s = m.summary()
    assert len(m.batch_latencies_ms) == 10
    assert s["batches"] == 100 and s["docs"] == 500
    assert s["latency_ms_mean"] == 50.5            # moyenne sur TOUS les lots
    assert s["state_latency_ms_mean"] == 2.0
    assert s["latency_ms_p95"] >= 91               # centile sur la fenêtre (91..100)


def test_metrics_empty_summary():
    s = Metrics().summary()
    assert s["latency_ms_mean"] is None and s["latency_ms_p95"] is None and s["batches"] == 0


# ------------------------------------------------------------------ producteur
class Result:
    def __init__(self, n):
        self.inserted_ids = list(range(n))


class Coll:
    def __init__(self, on_insert=None):
        self.docs, self.calls, self.on_insert = [], 0, on_insert

    def insert_many(self, docs, ordered=False):
        self.calls += 1
        if self.on_insert:
            self.on_insert(self.calls)
        self.docs.extend(docs)
        return Result(len(docs))

    def bulk_write(self, ops, ordered=False):
        pass


class DB:
    def __init__(self, telemetry):
        self.c = {"telemetry": telemetry, "vehicle_state": Coll(), "vehicles": Coll()}

    def get_collection(self, name, write_concern=None):
        return self.c[name]


def test_realtime_stops_cleanly_on_stop_event():
    stop = threading.Event()
    tel = Coll(on_insert=lambda n: stop.set() if n == 3 else None)
    p = Producer(DB(tel), range(1, 6), SETTINGS, stop_event=stop)
    summary = p.run_realtime(lambda: datetime.now(timezone.utc))
    assert tel.calls == 3 and summary["docs"] == 15 and summary["errors"] == 0


def test_backfill_interrupted_by_stop_event_returns_partial_summary():
    stop = threading.Event()
    tel = Coll(on_insert=lambda n: stop.set() if n == 2 else None)
    p = Producer(DB(tel), range(1, 6), SETTINGS, stop_event=stop)
    summary = p.run_backfill(T0, steps=10)
    assert summary["docs"] == 10                   # 2 cycles de 5 camions


def test_write_concern_error_is_counted():
    class WCColl(Coll):
        def insert_many(self, docs, ordered=False):
            raise BulkWriteError({"nInserted": len(docs), "writeErrors": [],
                                  "writeConcernErrors": [{"errmsg": "waiting for replication timed out"}]})

    p = Producer(DB(WCColl()), range(1, 4), SETTINGS)
    summary = p.run_backfill(T0, steps=1)
    assert summary["errors"] == 1 and summary["docs"] == 3


def test_same_trip_ids_regardless_of_wall_clock():
    p1 = Producer(DB(Coll()), range(1, 4), SETTINGS, start_ts=T0)
    p2 = Producer(DB(Coll()), range(1, 4), SETTINGS, start_ts=T0)
    a = [v.step(5, T0)["trip_id"] for v in p1.vehicles]
    b = [v.step(5, T0)["trip_id"] for v in p2.vehicles]
    assert a == b and all(t.startswith("TR-20261121-") for t in a)


# ------------------------------------------------------------------ météo
def _fake(payload):
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return payload
    return lambda *a, **k: R()


def _meteo(times, temps, rain, tz="Africa/Tunis"):
    return {"timezone": tz, "hourly": {"time": times, "temperature_2m": temps, "rain": rain,
                                       "wind_speed_10m": [0] * len(times), "snowfall": [0] * len(times)}}


def test_weather_none_temperature_region_is_skipped(monkeypatch):
    cache.clear()
    monkeypatch.setattr(weather.requests, "get",
                        _fake(_meteo(["2026-11-21T09:00"], [None], [0.0])))
    assert weather_context.load_weather(now=datetime(2026, 11, 21, 9, 30)) == {}


def test_weather_missing_hour_is_not_replaced_by_midnight(monkeypatch):
    cache.clear()
    monkeypatch.setattr(weather.requests, "get",
                        _fake(_meteo(["2026-11-21T00:00"], [5.0], [0.0])))
    assert weather_context.load_weather(now=datetime(2026, 11, 21, 9, 30)) == {}


def test_weather_none_rain_is_zero(monkeypatch):
    cache.clear()
    monkeypatch.setattr(weather.requests, "get",
                        _fake(_meteo(["2026-11-21T09:00"], [19.0], [None])))
    ctx = weather_context.load_weather(now=datetime(2026, 11, 21, 9, 5))
    assert ctx["Tunis"] == {"temperature": 19.0, "rain": 0.0}


def test_weather_incomplete_response_is_a_runtime_error(monkeypatch):
    cache.clear()
    monkeypatch.setattr(weather.requests, "get", _fake({"hourly": {"time": []}}))
    with pytest.raises(RuntimeError):
        weather.get_weather(36.8, 10.18)


# ------------------------------------------------------------------ routes
def test_corrupt_routes_file_is_an_error_not_a_silent_fallback(tmp_path):
    bad = tmp_path / "routes.json"
    bad.write_text("{pas du json", encoding="utf-8")
    with pytest.raises(RouteDataError):
        load_routes(str(bad))
    bad.write_text(json.dumps({"routes": []}), encoding="utf-8")
    with pytest.raises(RouteDataError):
        load_routes(str(bad))
    bad.write_text(json.dumps({"routes": [{"route_id": "R01"}]}), encoding="utf-8")
    with pytest.raises(RouteDataError):
        load_routes(str(bad))


# ------------------------------------------------------------------ cache
def test_cache_is_bounded_and_prefers_dropping_expired_entries():
    c = TTLCache(maxsize=3)
    c.set("old", 1, 0.0)               # déjà expirée
    c.set("a", 1, 60)
    c.set("b", 2, 60)
    c.set("c", 3, 60)                  # plein : « old » est purgée en premier
    assert c.get("a") == 1 and c.get("b") == 2 and c.get("c") == 3
    c.set("d", 4, 60)                  # encore plein : la plus ancienne (a) est évincée
    assert c.get("a") is None and c.get("d") == 4
