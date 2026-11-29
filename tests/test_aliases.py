"""
Tests for node aliases (gateway/aliases.py): the name a node's readings are
published under, and renaming history stored under an older name.

The invariants that matter most:
  - one name per node everywhere readings go (dashboard POST, live UI, history)
  - a rename never loses or double-counts a sample, and rollups stay exactly
    what the raw rows imply (assert_rollups_match_raw), even while recording
  - a merged-away series leaves no orphan rows behind, and nothing is ever
    buffered under its retired sid
"""

import http.server
import json
import sqlite3
import threading
import time
import urllib.request
from urllib.error import HTTPError as UrlHTTPError

import pytest

from gateway.aliases import (
    ALIAS_MAX_LEN,
    AliasError,
    NodeAliases,
    clean_alias,
    name_key,
    rekey,
    validate_table,
)
from gateway.command_queue import CommandQueue
from gateway.sensor_collection import DashboardClient, SensorDataCollector
from gateway.timeseries.recorder import Recorder
from gateway.timeseries.service import LoggerService
from gateway.timeseries.store import SCHEMA_VERSION, TimeSeriesStore
from gateway.web import WebServer
from tests.test_reliability import Background, assert_rollups_match_raw, run_concurrently
from utils.gateway_state import GatewayState
from utils.protocol import SensorReading

DAY = 86400
BASE = 1_700_000_000.0  # a fixed past instant (3-hour bucket aligned)
# For a running recorder (it prunes by retention): two days ago, bucket aligned
RECENT = float(int(time.time() - 2 * DAY) // 10800 * 10800)


def readings(*triples, cls="BME280", ts=0.0):
    return [SensorReading(name=n, units=u, value=v, sensor_class=cls, timestamp=ts) for n, u, v in triples]


def dp(key, value):
    return {"id": key, "value": value}


def raw_rows(store, key):
    sid = store.lookup([key]).get(key)
    if sid is None:
        return []
    with store._reader() as conn:
        return conn.execute("SELECT ts, v FROM raw WHERE sid = ? ORDER BY ts", (sid,)).fetchall()


def orphan_rows(store):
    """Samples or buckets whose series row is gone (would never be pruned)."""
    with store._reader() as conn:
        raw = conn.execute("SELECT count(*) FROM raw WHERE sid NOT IN (SELECT sid FROM series)").fetchone()[0]
        agg = conn.execute("SELECT count(*) FROM agg WHERE sid NOT IN (SELECT sid FROM series)").fetchone()[0]
    return raw + agg


def make_recorder(store, keys, retention=30 * DAY, radio="r"):
    rec = Recorder(store, flush_interval=3600)
    rec.set_series(store.ensure_series([(k, radio, k, "C", retention, radio) for k in keys]))
    return rec


@pytest.fixture
def store(tmp_path):
    s = TimeSeriesStore(tmp_path / "ts.db")
    s.open_writer()
    yield s
    s.close_writer()


# =============================================================================
# Validation
# =============================================================================


class TestValidation:
    def test_clean_alias(self):
        assert clean_alias("  Back   patio ") == "Back patio"
        assert clean_alias("ab01_7") == "ab01_7"
        assert clean_alias("a") == "a"
        assert clean_alias("x" * ALIAS_MAX_LEN) == "x" * ALIAS_MAX_LEN
        for blank in (None, "", "   "):
            assert clean_alias(blank) is None
        for bad in ("x" * (ALIAS_MAX_LEN + 1), "Patio!", "-patio", "patio-", "pa/tio", "café", "a.b"):
            with pytest.raises(AliasError):
                clean_alias(bad)
        with pytest.raises(AliasError):
            clean_alias(5)

    def test_name_key_and_rekey(self):
        assert name_key("Back patio") == name_key("back-patio") == "back_patio"
        assert rekey("ab01_7_bme280_temperature", "ab01-7", "Back patio") == "back_patio_bme280_temperature"
        assert rekey("ab01_7_bme280_temperature", "Patio", "x") is None
        # Only the node prefix changes, even if the reading repeats the name
        assert rekey("a_cls_a", "a", "b") == "b_cls_a"

    def test_table_drops_blank_and_identity_entries(self):
        table = {"ab01-7": "", "ab01-8": "ab01-8", "ab01-9": " Shed ", "ab01-10": None}
        assert validate_table(table) == {"ab01-9": "Shed"}

    def test_display_only_variant_of_own_id_is_kept(self):
        # Same series ids, different dashboard name
        assert validate_table({"ab01-7": "AB01-7"}) == {"ab01-7": "AB01-7"}

    def test_two_nodes_cannot_share_a_name(self):
        with pytest.raises(AliasError) as e:
            validate_table({"a": "Patio", "b": "patio"})
        assert e.value.node == "b" and "name of a" in str(e.value)
        # Spaces and hyphens collide too: they make the same series ids
        with pytest.raises(AliasError):
            validate_table({"a": "Back patio", "b": "back-patio"})

    def test_alias_cannot_take_another_nodes_radio_id(self):
        with pytest.raises(AliasError) as e:
            validate_table({"a": "B-1"}, known_radios=["b_1"])
        assert e.value.node == "a" and "id of node b_1" in str(e.value)
        # ...unless that node is renamed in the same table: a swap
        assert validate_table({"a": "b", "b": "a"}, known_radios=["a", "b"]) == {"a": "b", "b": "a"}

    def test_table_shape(self):
        with pytest.raises(AliasError):
            validate_table(["a"])
        with pytest.raises(AliasError):
            validate_table({"": "x"})
        with pytest.raises(AliasError):
            validate_table({f"n{i}": f"m{i}" for i in range(300)})


# =============================================================================
# Collector: one name everywhere readings go
# =============================================================================


class TestCollector:
    def test_datapoints_use_the_alias(self):
        c = SensorDataCollector("gw", dashboard_client=object())  # not started: posts stay queued
        c.set_aliases({"ab01-7": "Patio"})
        c.add_readings("ab01-7", readings(("Temperature", "C", 20.5)), rssi=-80)
        c.add_readings("ab01-8", readings(("Temperature", "C", 15.0)), rssi=-90)
        aliased = c._post_queue.get_nowait().datapoints[0]
        plain = c._post_queue.get_nowait().datapoints[0]
        assert aliased["id"] == "patio_bme280_temperature"
        assert aliased["name"] == "Patio Temperature"
        assert aliased["tags"] == ["Patio", "bme280", "lora", "ab01-7"]  # still findable by radio id
        assert plain["id"] == "ab01_8_bme280_temperature"
        assert plain["tags"] == ["ab01-8", "bme280", "lora"]

    def test_datapoints_carry_explicit_node_and_radio_id(self):
        """The dashboard keys node identity on these fields (not on tags), aliased or not."""
        c = SensorDataCollector("gw", dashboard_client=object())
        c.set_aliases({"ab01-7": "Patio"})
        c.add_readings("ab01-7", readings(("Temperature", "C", 20.5)), rssi=-80)
        c.add_readings("ab01-8", readings(("Temperature", "C", 15.0)), rssi=-90)
        aliased = c._post_queue.get_nowait().datapoints[0]
        plain = c._post_queue.get_nowait().datapoints[0]
        assert (aliased["node"], aliased["node_id"]) == ("Patio", "ab01-7")
        assert (plain["node"], plain["node_id"]) == ("ab01-8", "ab01-8")

    def test_live_state_keeps_radio_id_and_name(self):
        c = SensorDataCollector("gw", None)
        c.set_aliases({"ab01-7": "Patio"})
        c.add_readings("ab01-7", readings(("Temperature", "C", 20.5)), rssi=-80)
        (node,) = c.get_nodes()
        assert (node["id"], node["name"], node["alias"]) == ("ab01-7", "Patio", "Patio")
        assert [r["id"] for r in node["readings"]] == ["patio_bme280_temperature"]
        (s,) = c.get_series_catalog()
        assert (s["id"], s["node"], s["radio"]) == ("patio_bme280_temperature", "Patio", "ab01-7")
        (f,) = c.get_feed()["readings"]
        assert (f["node"], f["radio"], f["id"]) == ("Patio", "ab01-7", "patio_bme280_temperature")
        assert c.name_of("ab01-7") == "Patio" and c.name_of("other") == "other"

    def test_renaming_rekeys_live_series_in_place(self):
        c = SensorDataCollector("gw", None)
        c.add_readings("ab01-7", readings(("Temperature", "C", 20.0), ("Humidity", "%", 50.0)))
        c.set_aliases({"ab01-7": "Back patio"})
        ids = {s["id"]: s for s in c.get_series_catalog()}
        assert set(ids) == {"back_patio_bme280_temperature", "back_patio_bme280_humidity"}
        assert ids["back_patio_bme280_temperature"]["value"] == 20.0  # latest value kept
        c.add_readings("ab01-7", readings(("Temperature", "C", 21.0)))
        (node,) = c.get_nodes()
        assert len(node["readings"]) == 2  # no stale copy beside the renamed one
        temp = {s["id"]: s for s in c.get_series_catalog()}["back_patio_bme280_temperature"]
        assert temp["value"] == 21.0
        c.set_aliases({})
        assert {s["id"] for s in c.get_series_catalog()} == {"ab01_7_bme280_temperature", "ab01_7_bme280_humidity"}

    def test_display_only_rename_keeps_ids(self):
        c = SensorDataCollector("gw", None)
        c.set_aliases({"n": "patio"})
        c.add_readings("n", readings(("T", "C", 1.0)))
        c.set_aliases({"n": "Patio"})
        (s,) = c.get_series_catalog()
        assert (s["id"], s["node"]) == ("patio_bme280_t", "Patio")

    def test_batch_built_before_a_rename_is_filed_under_the_new_name(self):
        c = SensorDataCollector("gw", None)
        c.set_aliases({"n": "New"})
        rs = readings(("T", "C", 1.0))
        stale = [{"id": "n_bme280_t", "name": "n T", "units": "C", "value": 1.0}]
        c._update_live_state("n", "n", rs, stale, False, None, time.time())
        assert [s["id"] for s in c.get_series_catalog()] == ["new_bme280_t"]

    def test_link_quality_readings_follow_the_alias(self):
        c = SensorDataCollector("gw", None)
        c.set_aliases({"ab01-7": "Patio"})
        t = time.time() - 5
        c.add_readings("ab01-7", readings(("RSSI", "dBm", -80), cls="LoRaRSSI", ts=t), measured=True)
        (s,) = c.get_series_catalog()
        assert s["id"] == "patio_lorarssi_rssi" and s["ts"] == t

    def test_dashboard_receives_the_aliased_payload(self):
        posts = []

        class Capture(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = b'{"success": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = SensorDataCollector("gw", DashboardClient(f"http://127.0.0.1:{srv.server_address[1]}", "gw"))
        c.set_aliases({"ab01-7": "Patio"})
        c.start()
        try:
            c.add_readings("ab01-7", readings(("Temperature", "C", 20.5)), rssi=-80)
            deadline = time.monotonic() + 10
            while not posts and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            c.stop()
            srv.shutdown()
            srv.server_close()
        assert posts, "dashboard never received the post"
        assert posts[0]["gateway"] == "gw"
        (point,) = posts[0]["datapoints"]
        assert point["id"] == "patio_bme280_temperature"
        assert point["name"] == "Patio Temperature"
        assert "ab01-7" in point["tags"] and point["value"] == 20.5


# =============================================================================
# Store: schema migration and rename/merge
# =============================================================================

_V1_SCHEMA = (
    "CREATE TABLE series (sid INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, node TEXT NOT NULL DEFAULT '',"
    " name TEXT NOT NULL DEFAULT '', units TEXT NOT NULL DEFAULT '', retention_s INTEGER NOT NULL,"
    " created REAL NOT NULL)",
    "CREATE TABLE raw (sid INTEGER NOT NULL, ts INTEGER NOT NULL, v REAL NOT NULL, PRIMARY KEY (sid, ts)) WITHOUT ROWID",
    "CREATE TABLE agg (sid INTEGER NOT NULL, tier INTEGER NOT NULL, ts INTEGER NOT NULL, n INTEGER NOT NULL,"
    " vmin REAL NOT NULL, vmax REAL NOT NULL, vsum REAL NOT NULL, PRIMARY KEY (sid, tier, ts)) WITHOUT ROWID",
)


class TestMigration:
    def test_v1_database_gains_radio_ids(self, tmp_path):
        path = tmp_path / "v1.db"
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode=WAL")
        for stmt in _V1_SCHEMA:
            conn.execute(stmt)
        conn.execute("INSERT INTO series VALUES (1, 'ab01_7_bme280_t', 'ab01-7', 'T', 'C', 86400, 0)")
        conn.executemany("INSERT INTO raw VALUES (1, ?, ?)", [(int(BASE * 1000) + i * 1000, float(i)) for i in range(5)])
        conn.execute("PRAGMA user_version=1")
        conn.commit()
        conn.close()

        store = TimeSeriesStore(path)
        # Read-only access before any write (recording off) already understands it
        (row,) = store.list_series()
        assert (row["node"], row["radio"]) == ("ab01-7", "ab01-7")
        store.open_writer()
        try:
            with store._reader() as c:
                assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
                cols = [r[1] for r in c.execute("PRAGMA table_info(series)")]
            assert "radio" in cols
            (row,) = store.list_series()
            assert row["radio"] == "ab01-7" and row["first_ts"] == BASE
            assert len(raw_rows(store, "ab01_7_bme280_t")) == 5
            # New rows record their radio id; without one the node name stands in
            store.ensure_series([("patio_x_t", "Patio", "T", "C", 60, "ab01-9"), ("q_x_t", "q", "T", "C", 60)])
            radios = {s["id"]: s["radio"] for s in store.list_series()}
            assert radios["patio_x_t"] == "ab01-9" and radios["q_x_t"] == "q"
        finally:
            store.close_writer()


class TestStoreRename:
    def test_rename_without_a_target_only_rewrites_the_registry(self, store):
        rec = make_recorder(store, ["old_t"], radio="ab01-7")
        for i in range(100):
            rec.ingest([dp("old_t", float(i))], BASE + i * 37.0)
        rec.flush()
        sid = store.lookup(["old_t"])["old_t"]
        result = store.rename_series([("old_t", "new_t")], "Patio", "ab01-7")
        assert (result["renamed"], result["merged"], result["redirect"]) == (1, 0, {})
        assert store.lookup(["old_t", "new_t"]) == {"new_t": sid}  # same sid: no data moved
        (row,) = store.list_series()
        assert (row["id"], row["node"], row["radio"]) == ("new_t", "Patio", "ab01-7")
        assert len(assert_rollups_match_raw(store, "new_t")) == 100

    def test_merge_keeps_every_sample_and_exact_rollups(self, store):
        rec = make_recorder(store, ["old_t", "new_t"])
        # Interleaved in time, so many rollup buckets hold samples from both
        for i in range(400):
            rec.ingest([dp("old_t", float(i % 13))], BASE + i * 20.0)
            rec.ingest([dp("new_t", float(-(i % 7)))], BASE + i * 20.0 + 7.5)
        rec.flush()
        result = store.rename_series([("old_t", "new_t")], "Patio", "r")
        assert (result["renamed"], result["merged"]) == (1, 1)
        assert "old_t" not in store.lookup(["old_t"])
        raw = assert_rollups_match_raw(store, "new_t")
        assert len(raw) == 800
        assert orphan_rows(store) == 0
        assert [s["id"] for s in store.list_series()] == ["new_t"]

    @pytest.mark.parametrize("bigger", ["old_t", "new_t"])
    def test_merge_moves_the_smaller_side(self, store, bigger):
        smaller = "new_t" if bigger == "old_t" else "old_t"
        rec = make_recorder(store, ["old_t", "new_t"])
        for i in range(300):
            rec.ingest([dp(bigger, 1.0)], BASE + i * 10.0)
        for i in range(5):
            rec.ingest([dp(smaller, 2.0)], BASE + 5000 + i * 10.0)
        rec.flush()
        sids = store.lookup(["old_t", "new_t"])
        result = store.rename_series([("old_t", "new_t")], "Patio", "r")
        assert result["sids"]["new_t"] == sids[bigger]
        assert result["redirect"] == {sids[smaller]: sids[bigger]}
        assert len(assert_rollups_match_raw(store, "new_t")) == 305

    def test_samples_at_the_same_millisecond_are_both_kept(self, store):
        rec = make_recorder(store, ["old_t", "new_t"])
        times = [BASE + i * 60.25 for i in range(50)]
        for i, t in enumerate(times):
            rec.ingest([dp("old_t", float(i))], t)
            rec.ingest([dp("new_t", float(100 + i))], t)  # exactly the same instants
        rec.flush()
        store.rename_series([("old_t", "new_t")], "Patio", "r")
        raw = assert_rollups_match_raw(store, "new_t")
        assert len(raw) == 100
        assert sorted(v for _, v in raw) == sorted([float(i) for i in range(50)] + [100.0 + i for i in range(50)])
        # A moved sample stays within its second, so in the same rollup buckets
        seconds = sorted({ts // 1000 for ts, _ in raw})
        assert seconds == sorted({int(t * 1000) // 1000 for t in times})

    def test_merge_keeps_the_longer_retention(self, store):
        store.ensure_series([("old_t", "r", "T", "C", 0, "r"), ("new_t", "r", "T", "C", 7 * DAY, "r")])
        rec = make_recorder(store, [])
        rec.set_series(store.lookup(["old_t", "new_t"]))
        rec.ingest([dp("old_t", 1.0), dp("new_t", 2.0)], BASE)
        rec.flush()
        store.rename_series([("old_t", "new_t")], "Patio", "r")
        (row,) = store.list_series()
        assert row["retention_s"] == 0  # kept forever wins

    def test_rename_is_all_or_nothing(self, store, monkeypatch):
        rec = make_recorder(store, ["a_t", "b_t", "a2_t", "b2_t"])
        for i in range(20):
            rec.ingest([dp("a_t", 1.0), dp("b_t", 2.0), dp("a2_t", 3.0), dp("b2_t", 4.0)], BASE + i * 30.0)
        rec.flush()
        before = {s["id"]: s["first_ts"] for s in store.list_series()}
        calls = []
        real = TimeSeriesStore._fold

        def failing_fold(conn, src, dst):
            calls.append(src)
            if len(calls) == 2:
                raise RuntimeError("disk went away")
            real(conn, src, dst)

        monkeypatch.setattr(TimeSeriesStore, "_fold", staticmethod(failing_fold))
        with pytest.raises(RuntimeError):
            store.rename_series([("a_t", "a2_t"), ("b_t", "b2_t")], "X", "r")
        assert {s["id"]: s["first_ts"] for s in store.list_series()} == before
        assert len(raw_rows(store, "a_t")) == 20 and len(raw_rows(store, "a2_t")) == 20

    def test_rename_of_unknown_or_identical_keys_is_a_no_op(self, store):
        store.ensure_series([("a_t", "a", "T", "C", 60, "a")])
        result = store.rename_series([("missing_t", "x_t"), ("a_t", "a_t")], "a", "a")
        assert (result["renamed"], result["merged"]) == (0, 0)
        assert [s["id"] for s in store.list_series()] == ["a_t"]


# =============================================================================
# Recorder: renaming while recording
# =============================================================================


class TestRecorderRename:
    def test_buffered_samples_and_open_buckets_survive_a_merge(self, store):
        rec = make_recorder(store, ["old_t", "new_t"])
        # Both series have flushed samples in the same (still open) buckets...
        for i in range(30):
            rec.ingest([dp("old_t", 10.0 + i)], BASE + i * 30.0)
        rec.flush()
        for i in range(10):
            rec.ingest([dp("new_t", 50.0 + i)], BASE + 900 + i * 30.0 + 1)
        rec.flush()
        # ...and samples still in the write buffer
        rec.ingest([dp("old_t", -1.0)], BASE + 1300)
        rec.ingest([dp("new_t", -2.0)], BASE + 1301)
        rec.rename([("old_t", "new_t")], "Patio", "r")
        assert rec.recorded_keys == ["new_t"]
        # Recording carries on under the new key, into the merged open buckets
        for i in range(5):
            rec.ingest([dp("new_t", 99.0)], BASE + 1400 + i * 30.0)
        rec.ingest([dp("old_t", 7.0)], BASE + 1500)  # old key: no longer recorded
        rec.flush()
        raw = assert_rollups_match_raw(store, "new_t")
        assert len(raw) == 30 + 10 + 2 + 5
        assert orphan_rows(store) == 0
        assert rec.unflushed_snapshot() == {}

    def test_unflushed_samples_are_served_under_the_survivor(self, store):
        rec = make_recorder(store, ["old_t", "new_t"])
        for i in range(50):
            rec.ingest([dp("old_t", 1.0)], BASE + i * 10.0)
        rec.flush()
        rec.ingest([dp("new_t", 2.0)], BASE + 1000)  # buffered, never flushed
        result = rec.rename([("old_t", "new_t")], "Patio", "r")
        survivor = result["sids"]["new_t"]
        assert rec.sids_for(["new_t"]) == [survivor]
        assert rec.unflushed_snapshot([survivor]) == {survivor: [(int((BASE + 1000) * 1000), 2.0)]}

    def test_rename_racing_with_ingest_and_flushes(self, store):
        rec = make_recorder(store, ["old_t", "new_t"])
        n = 1500
        done = threading.Event()

        def produce(key, offset):
            def run():
                for i in range(n):
                    # Unique instants across both producers
                    rec.ingest([dp(key, float(i % 11))], BASE + i * 2.0 + offset)
            return run

        def flush():
            rec.flush()
            time.sleep(0.002)

        def rename():
            time.sleep(0.05)
            rec.rename([("old_t", "new_t")], "Patio", "r")
            done.set()

        with Background(flush):
            run_concurrently(produce("old_t", 0.0), produce("new_t", 1.0), rename)
        rec.flush()
        assert done.is_set()
        raw = assert_rollups_match_raw(store, "new_t")
        # Every new-key sample is kept; old-key ones until the rename too
        assert n <= len(raw) <= 2 * n
        assert sum(1 for ts, _ in raw if (ts // 1000) % 2 == int(BASE + 1) % 2) == n
        assert orphan_rows(store) == 0


# =============================================================================
# Logger service: charts follow names, history renames
# =============================================================================


@pytest.fixture
def collector():
    c = SensorDataCollector("gw", None)
    c.add_readings("ab01-7", readings(("Temperature", "C", 20.0), ("Humidity", "%", 50.0)), rssi=-80)
    c.add_readings("ab01-8", readings(("Temperature", "C", 15.0)), rssi=-90)
    return c


@pytest.fixture
def service(tmp_path, collector):
    svc = LoggerService(tmp_path / "logger", collector=collector, flush_interval=3600)
    yield svc
    svc.stop()


def record(service, key, values, start):
    """Feed samples straight into the running recorder at chosen instants."""
    rec = service._recorder
    for i, v in enumerate(values):
        rec.ingest([dp(key, v)], start + i * 60.0)
    rec.flush()


def stored(service, key):
    res = service.query([key], 0, time.time() + 60, 4000, tier=0)
    return res["series"].get(key, {}).get("v", [])


class TestServiceFollowsNames:
    def test_charts_switch_to_the_new_ids(self, service, collector):
        chart = service.create_chart({"series": ["ab01_7_bme280_temperature", "ab01_8_bme280_temperature"]})
        service.set_enabled(True)
        collector.set_aliases({"ab01-7": "Patio"})
        assert service.follow_node("ab01-7", "Patio") is True
        (c,) = service.state()["charts"]
        assert c["id"] == chart["id"]
        assert [s["id"] for s in c["series"]] == ["patio_bme280_temperature", "ab01_8_bme280_temperature"]
        assert [s["color"] for s in c["series"]] == [s["color"] for s in chart["series"]]  # colors kept
        meta = service._cfg["series_meta"]
        assert "ab01_7_bme280_temperature" not in meta
        assert meta["patio_bme280_temperature"]["node"] == "Patio"
        assert meta["patio_bme280_temperature"]["radio"] == "ab01-7"
        # ...and recording carries on under the new id
        assert "patio_bme280_temperature" in service._recorder.recorded_keys
        collector.add_readings("ab01-7", readings(("Temperature", "C", 22.0)))
        service._recorder.flush()
        assert stored(service, "patio_bme280_temperature") == [22.0]
        assert service.follow_node("ab01-7", "Patio") is False  # already there

    def test_display_only_change_updates_metadata(self, service):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        assert service.follow_node("ab01-7", "AB01-7") is True
        (c,) = service.state()["charts"]
        assert c["series"][0]["id"] == "ab01_7_bme280_temperature"
        assert service._cfg["series_meta"]["ab01_7_bme280_temperature"]["node"] == "AB01-7"

    def test_a_chart_holding_both_ids_keeps_one(self, service):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.follow_node("ab01-7", "Patio")
        cfg = service._cfg
        cfg["charts"][0]["series"].append({"id": "ab01_7_bme280_temperature", "color": 3})
        cfg["series_meta"]["ab01_7_bme280_temperature"] = {"node": "ab01-7", "radio": "ab01-7", "name": "Temperature", "units": "C"}
        assert service._remap_charts("ab01-7", "Patio")
        assert [s["id"] for s in cfg["charts"][0]["series"]] == ["patio_bme280_temperature"]

    def test_charts_saved_before_aliases_existed_follow_too(self, tmp_path, collector):
        data_dir = tmp_path / "old"
        data_dir.mkdir()
        (data_dir / "logger.json").write_text(json.dumps({
            "enabled": False,
            "charts": [{"id": "c1", "title": "T", "units": "C", "max_age_s": DAY,
                        "series": [{"id": "ab01_7_bme280_temperature", "color": 0}]}],
            # No "radio": written by an older version
            "series_meta": {"ab01_7_bme280_temperature": {"node": "ab01-7", "name": "Temperature", "units": "C"}},
        }))
        svc = LoggerService(data_dir, collector=collector)
        assert svc.follow_node("ab01-7", "Patio") is True
        assert svc.state()["charts"][0]["series"][0]["id"] == "patio_bme280_temperature"


class TestServiceRenamesHistory:
    def setup_recorded(self, service, collector):
        """Two charted series of ab01-7 recorded under its radio id, then the
        node is renamed and records a little under the new name."""
        service.create_chart({"series": ["ab01_7_bme280_temperature"], "max_age_s": 30 * DAY})
        service.create_chart({"series": ["ab01_7_bme280_humidity"], "max_age_s": 30 * DAY})
        service.set_enabled(True)
        record(service, "ab01_7_bme280_temperature", [1.0, 2.0, 3.0], RECENT)
        record(service, "ab01_7_bme280_humidity", [40.0, 41.0], RECENT)
        collector.set_aliases({"ab01-7": "Patio"})
        service.follow_node("ab01-7", "Patio")
        record(service, "patio_bme280_temperature", [4.0], RECENT + 3600)

    def test_overview_lists_history_under_old_names(self, service, collector):
        self.setup_recorded(service, collector)
        ov = service.history_overview(lambda r: collector.name_of(r))
        assert {"ab01-7"} <= ov["radios"]
        (group,) = ov["stale"]["ab01-7"]
        assert group["name"] == "ab01-7" and group["series"] == 2 and group["blocked"] is None
        assert group["first_ts"] == RECENT

    def test_rename_moves_history_into_the_new_series(self, service, collector):
        self.setup_recorded(service, collector)
        result = service.rename_history("ab01-7", "ab01-7", "Patio")
        assert result == {"series": 2, "merged": 1}  # temperature merged, humidity re-keyed
        assert stored(service, "patio_bme280_temperature") == [1.0, 2.0, 3.0, 4.0]
        assert stored(service, "patio_bme280_humidity") == [40.0, 41.0]
        assert stored(service, "ab01_7_bme280_temperature") == []
        assert service.history_overview(lambda r: collector.name_of(r))["stale"] == {}
        charts = service.state()["charts"]
        assert sorted(s["id"] for c in charts for s in c["series"]) == ["patio_bme280_humidity", "patio_bme280_temperature"]
        assert_rollups_match_raw(service._store, "patio_bme280_temperature")
        assert orphan_rows(service._store) == 0
        # Recording continues into the merged series
        collector.add_readings("ab01-7", readings(("Temperature", "C", 5.0)))
        service._recorder.flush()
        assert stored(service, "patio_bme280_temperature")[-1] == 5.0

    def test_rename_with_recording_off(self, service, collector):
        self.setup_recorded(service, collector)
        service.set_enabled(False)
        assert service.rename_history("ab01-7", "ab01-7", "Patio") == {"series": 2, "merged": 1}
        assert stored(service, "patio_bme280_temperature") == [1.0, 2.0, 3.0, 4.0]
        service.set_enabled(True)  # and the recorder picks up the merged series
        collector.add_readings("ab01-7", readings(("Temperature", "C", 6.0)))
        service._recorder.flush()
        assert stored(service, "patio_bme280_temperature")[-1] == 6.0

    def test_nothing_to_rename(self, service):
        assert service.rename_history("ab01-7", "ab01-7", "Patio") == {"series": 0, "merged": 0}

    def test_never_merges_into_another_nodes_history(self, service, collector):
        # ab01-8 recorded under its own id...
        service.create_chart({"series": ["ab01_8_bme280_temperature"]})
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_8_bme280_temperature", [15.0], RECENT)
        record(service, "ab01_7_bme280_temperature", [20.0], RECENT)
        # ...then (while it was away) ab01-7 took the name "ab01-8"
        names = {"ab01-7": "ab01-8"}
        (group,) = service.history_overview(lambda r: names.get(r, r))["stale"]["ab01-7"]
        assert "ab01-8" in group["blocked"]
        with pytest.raises(ValueError, match="another|already holds"):
            service.rename_history("ab01-7", "ab01-7", "ab01-8")
        assert stored(service, "ab01_8_bme280_temperature") == [15.0]
        assert stored(service, "ab01_7_bme280_temperature") == [20.0]


# =============================================================================
# NodeAliases: persistence and orchestration
# =============================================================================


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "gateway_config.json"
    path.write_text(json.dumps({"node_id": "gw", "web": {"feed_size": 100}}))
    return path


class TestNodeAliases:
    def test_update_persists_applies_and_charts_follow(self, service, collector, config_path):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        aliases = NodeAliases(collector, service, str(config_path))
        result = aliases.update({"ab01-7": " Patio "})
        assert result == {"changed": [{"id": "ab01-7", "from": "ab01-7", "to": "Patio"}], "persisted": True}
        saved = json.loads(config_path.read_text())
        assert saved["node_aliases"] == {"ab01-7": "Patio"} and saved["web"] == {"feed_size": 100}
        assert collector.name_of("ab01-7") == "Patio"
        assert service.state()["charts"][0]["series"][0]["id"] == "patio_bme280_temperature"
        # A restart reads the same table back
        again = NodeAliases(SensorDataCollector("gw", None), None, str(config_path), saved["node_aliases"])
        assert again.table == {"ab01-7": "Patio"}
        assert aliases.update({"ab01-7": "Patio"}) == {"changed": [], "persisted": True}

    def test_refused_update_changes_nothing(self, collector, config_path):
        aliases = NodeAliases(collector, None, str(config_path), {"ab01-7": "Patio"})
        with pytest.raises(AliasError) as e:
            aliases.update({"ab01-7": "Patio", "ab01-8": "patio"})
        assert e.value.node == "ab01-8"
        with pytest.raises(AliasError):
            aliases.update({"ab01-7": "ab01-8"})  # a live node's id
        assert aliases.table == {"ab01-7": "Patio"}
        assert collector.name_of("ab01-8") == "ab01-8"
        assert "node_aliases" not in json.loads(config_path.read_text())

    def test_two_nodes_can_swap_names(self, collector):
        aliases = NodeAliases(collector, None, "", {"ab01-7": "Front", "ab01-8": "Back"})
        result = aliases.update({"ab01-7": "Back", "ab01-8": "Front"})
        assert {c["id"] for c in result["changed"]} == {"ab01-7", "ab01-8"}
        assert result["persisted"] is False  # no config file (e.g. the web demo)
        assert {s["id"] for s in collector.get_series_catalog()} == {
            "back_bme280_temperature", "back_bme280_humidity", "front_bme280_temperature",
        }

    def test_boot_points_charts_at_hand_edited_names(self, service, collector):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        # e.g. node_aliases edited in the config file while the gateway was off
        NodeAliases(collector, service, "", {"ab01-7": "Patio"})
        assert service.state()["charts"][0]["series"][0]["id"] == "patio_bme280_temperature"
        assert "patio_bme280_temperature" in service._recorder.recorded_keys

    def test_boot_skips_bad_entries(self, collector):
        aliases = NodeAliases(collector, None, "", {"a": "Patio", "b": "bad!", "c": "patio", "d": ""})
        assert aliases.table == {"a": "Patio"}
        assert NodeAliases(collector, None, "", ["junk"]).table == {}

    def test_overview(self, service, collector):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_7_bme280_temperature", [1.0, 2.0], RECENT)
        aliases = NodeAliases(collector, service, "", {"ab01-7": "Patio", "away": "Trail"})
        collector.add_readings("gw", readings(("Pressure", "hPa", 1013.0)), is_local=True)
        ov = aliases.overview()
        assert [n["id"] for n in ov["nodes"]] == ["gw", "ab01-8", "ab01-7", "away"]  # gateway, live, not heard
        by_id = {n["id"]: n for n in ov["nodes"]}
        assert by_id["ab01-7"]["name"] == "Patio" and by_id["ab01-7"]["live"]
        assert by_id["away"]["live"] is False and by_id["away"]["age_s"] is None
        assert by_id["gw"]["local"] is True
        (group,) = by_id["ab01-7"]["history"]
        assert group["name"] == "ab01-7" and group["series"] == 1
        assert ov["aliases"] == {"ab01-7": "Patio", "away": "Trail"} and ov["history"] is True

    def test_a_node_that_is_away_keeps_its_radio_id(self, service, collector):
        service.create_chart({"series": ["ab01_8_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_8_bme280_temperature", [1.0], RECENT)
        # ab01-8 has history but hasn't been heard since this start
        aliases = NodeAliases(SensorDataCollector("gw", None), service, "")
        with pytest.raises(AliasError, match="ab01-8"):
            aliases.update({"ab01-7": "AB01-8"})
        assert aliases.update({"ab01-7": "Patio"})["changed"]

    def test_overview_lists_nodes_known_only_from_history(self, service, collector):
        service.create_chart({"series": ["ab01_8_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_8_bme280_temperature", [1.0], RECENT)
        aliases = NodeAliases(SensorDataCollector("gw", None), service, "")
        (node,) = aliases.overview()["nodes"]
        assert node["id"] == "ab01-8" and node["live"] is False and node["history"] == []

    def test_rename_history_uses_the_current_name(self, service, collector):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_7_bme280_temperature", [1.0, 2.0], RECENT)
        aliases = NodeAliases(collector, service, "")
        aliases.update({"ab01-7": "Patio"})
        result = aliases.rename_history("ab01-7", "ab01-7")
        assert result == {"series": 1, "merged": 0, "to": "Patio"}  # target registered, still empty
        assert stored(service, "patio_bme280_temperature") == [1.0, 2.0]
        with pytest.raises(AliasError):
            aliases.rename_history("ab01-7", "")
        with pytest.raises(AliasError):
            NodeAliases(collector, None, "").rename_history("ab01-7", "ab01-7")  # no logger

    def test_concurrent_updates_and_renames_stay_consistent(self, service, collector, config_path):
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        aliases = NodeAliases(collector, service, str(config_path))
        names = ["Patio", "Garden", "Shed", "Porch"]

        def flip(i):
            def run():
                for k in range(15):
                    name = names[(i + k) % len(names)]
                    aliases.update({"ab01-7": name})
                    aliases.rename_history("ab01-7", "ab01-7")
            return run

        def ingest():
            for k in range(200):
                collector.add_readings("ab01-7", readings(("Temperature", "C", float(k))))
                time.sleep(0.001)

        run_concurrently(flip(0), flip(1), ingest)
        service._recorder.flush()
        final = aliases.name_of("ab01-7")
        assert json.loads(config_path.read_text())["node_aliases"] == {"ab01-7": final}
        (c,) = service.state()["charts"]
        assert c["series"][0]["id"] == f"{name_key(final)}_bme280_temperature"
        assert orphan_rows(service._store) == 0


# =============================================================================
# HTTP API
# =============================================================================


@pytest.fixture
def web(tmp_path, config_path):
    state = GatewayState()
    state.node_id = "gw"
    queue = CommandQueue(wait_timeout=1.0)
    state.command_queue = queue
    collector = SensorDataCollector("gw", None)
    collector.add_readings("ab01-7", readings(("Temperature", "C", 20.0)), rssi=-80)
    collector.add_readings("ab01-8", readings(("Temperature", "C", 15.0)), rssi=-90)
    service = LoggerService(tmp_path / "logger", collector=collector, flush_interval=3600)
    aliases = NodeAliases(collector, service, str(config_path))
    server = WebServer(port=0, command_queue=queue, host="127.0.0.1", config_path=str(config_path))
    server.set_sensor_collector(collector)
    server.set_logger_service(service)
    server.set_aliases(aliases)
    server.set_gateway_state(state)
    server.start()
    assert server.wait_ready(10)
    yield f"http://127.0.0.1:{server.bound_port}", collector, service
    service.stop()
    server.stop()


def call(url, body=None, method="GET"):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except UrlHTTPError as e:
        return e.code, json.loads(e.read() or b"null")


class TestAliasApi:
    def test_round_trip(self, web, config_path):
        base, collector, _ = web
        status, ov = call(f"{base}/api/aliases")
        assert status == 200 and {n["id"] for n in ov["nodes"]} == {"ab01-7", "ab01-8"}
        assert ov["max_len"] == ALIAS_MAX_LEN

        status, res = call(f"{base}/api/aliases", {"aliases": {"ab01-7": "Patio"}}, "PUT")
        assert status == 200 and res["persisted"] is True
        assert res["changed"] == [{"id": "ab01-7", "from": "ab01-7", "to": "Patio"}]
        assert res["aliases"] == {"ab01-7": "Patio"}
        assert json.loads(config_path.read_text())["node_aliases"] == {"ab01-7": "Patio"}

        _, status_body = call(f"{base}/api/status")
        names = {n["id"]: n["name"] for n in status_body["nodes"]}
        assert names == {"ab01-7": "Patio", "ab01-8": "ab01-8"}

    def test_refusals_name_the_node(self, web):
        base, _, _ = web
        status, body = call(f"{base}/api/aliases", {"aliases": {"ab01-7": "ab01-8"}}, "PUT")
        assert status == 400 and body["node"] == "ab01-7"
        status, body = call(f"{base}/api/aliases", {"aliases": {"ab01-7": "no/slashes"}}, "PUT")
        assert status == 400 and body["node"] == "ab01-7"
        assert call(f"{base}/api/aliases", {"names": {}}, "PUT")[0] == 400
        assert call(f"{base}/api/aliases", {"aliases": ["x"]}, "PUT")[0] == 400
        assert call(f"{base}/api/aliases/rename", {"node": "ab01-7"}, "POST")[0] == 400
        assert call(f"{base}/api/aliases/rename", {"from": "x"}, "POST")[0] == 400

    def test_rename_history(self, web):
        base, collector, service = web
        service.create_chart({"series": ["ab01_7_bme280_temperature"]})
        service.set_enabled(True)
        record(service, "ab01_7_bme280_temperature", [1.0, 2.0, 3.0], RECENT)
        status, ov = call(f"{base}/api/aliases", {"aliases": {"ab01-7": "Patio"}}, "PUT")
        node = next(n for n in ov["nodes"] if n["id"] == "ab01-7")
        assert [g["name"] for g in node["history"]] == ["ab01-7"]

        status, res = call(f"{base}/api/aliases/rename", {"node": "ab01-7", "from": "ab01-7"}, "POST")
        assert status == 200 and (res["series"], res["to"]) == (1, "Patio")
        assert next(n for n in res["nodes"] if n["id"] == "ab01-7")["history"] == []
        assert stored(service, "patio_bme280_temperature") == [1.0, 2.0, 3.0]

    def test_unavailable_without_aliases(self, tmp_path):
        queue = CommandQueue(wait_timeout=1.0)
        server = WebServer(port=0, command_queue=queue, host="127.0.0.1")
        server.start()
        assert server.wait_ready(10)
        try:
            assert call(f"http://127.0.0.1:{server.bound_port}/api/aliases")[0] == 503
        finally:
            server.stop()
