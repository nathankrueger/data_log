"""
History logger service: chart configuration, recording lifecycle, queries.

Model
-----
The user builds *charts*. Each chart has a title, 1-8 series that share units,
and a max age. A series is recorded while it appears in at least one chart;
its retention is the longest max age among those charts. Recording is a
single on/off switch that persists across restarts.

Footprint
---------
Nothing heavy happens until recording is turned on: this module does not
import sqlite3, no thread runs, and the collector's listener hook is None.
Viewing stored charts with recording off opens short-lived read connections
only while a request is being served.

State lives in <data_dir>/logger.json (config) and <data_dir>/timeseries.db.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Iterator

from gateway.aliases import name_key, rekey
from gateway.timeseries.constants import (
    MAX_CHARTS,
    MAX_SERIES_PER_CHART,
    POINTS_MAX,
    POINTS_MIN,
    QUERY_TIERS,
    RETENTION_DEFAULT_S,
    RETENTION_FOREVER,
    RETENTION_MAX_S,
    RETENTION_MIN_S,
    TIERS,
)
from utils.config_persistence import BACKUP_SUFFIX, write_json_durably

logger = logging.getLogger(__name__)

CONFIG_NAME = "logger.json"
DB_NAME = "timeseries.db"
CONFIG_VERSION = 1

# Watchdog restart backoff for a recorder that died or hit a damaged database
RESTART_BACKOFF_MIN_S = 30.0
RESTART_BACKOFF_MAX_S = 900.0
# A recorder that is alive but whose flushes keep failing (SD I/O errors,
# read-only remount, disk full) gets reopened after this many in a row
FLUSH_FAILURES_BEFORE_RESTART = 5


class NotFound(LookupError):
    pass


def _flag(value, default: bool) -> bool:
    return value if isinstance(value, bool) else default


_HEX_COLOR = re.compile(r"#[0-9a-f]{6}")


def _hex_color(value) -> str | None:
    """A custom series color: '#rrggbb' (lowercased), else None."""
    if isinstance(value, str) and _HEX_COLOR.fullmatch(value.lower()):
        return value.lower()
    return None


def _radio(meta: dict) -> str:
    """A series' radio id. Metadata saved before node aliases has none: back
    then a node published under its radio id, so the node name is it."""
    return str(meta.get("radio") or meta.get("node") or "")


def _age_rank(max_age_s: int) -> float:
    """Order max ages by how long they keep history (0 = forever)."""
    return math.inf if max_age_s == RETENTION_FOREVER else max_age_s


def _clamp_age(max_age_s: int) -> int:
    if max_age_s == RETENTION_FOREVER:
        return max_age_s
    return min(RETENTION_MAX_S, max(RETENTION_MIN_S, max_age_s))


def _clean_chart(raw) -> dict | None:
    """Validate/repair one chart from logger.json; None if unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    series: list[dict] = []
    used: set[int] = set()
    for item in raw.get("series") if isinstance(raw.get("series"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            continue
        if any(s["id"] == item["id"] for s in series) or len(series) >= MAX_SERIES_PER_CHART:
            continue
        color = item.get("color")
        ok = isinstance(color, int) and not isinstance(color, bool) and 0 <= color < MAX_SERIES_PER_CHART
        if ok and color not in used:
            used.add(color)
        else:
            color = None
        entry = {"id": item["id"], "color": color}
        custom = _hex_color(item.get("custom_color"))
        if custom:
            entry["custom_color"] = custom  # overrides the palette slot when drawn
        series.append(entry)
    if not series:
        return None
    for s in series:
        if s["color"] is None:
            s["color"] = next(i for i in range(MAX_SERIES_PER_CHART) if i not in used)
            used.add(s["color"])
    try:
        max_age = int(raw.get("max_age_s", RETENTION_DEFAULT_S))
    except (TypeError, ValueError):
        max_age = RETENTION_DEFAULT_S
    created = raw.get("created")
    return {
        "id": raw["id"],
        "title": str(raw.get("title") or "")[:80] or series[0]["id"],
        "units": str(raw.get("units") or ""),
        "max_age_s": _clamp_age(max_age),
        "series": series,
        "created": created if isinstance(created, (int, float)) and not isinstance(created, bool) else time.time(),
        # Layout: starts a new row in the chart grid (a chart alone in its row
        # spans the full width). View: fit the time axis to stored data.
        "new_row": raw.get("new_row") is True,
        "auto_range": raw.get("auto_range") is not False,
    }


class LoggerService:
    def __init__(
        self,
        data_dir: Path | str,
        collector=None,
        flush_interval: float = 30.0,
        prune_interval: float = 300.0,
    ):
        self.data_dir = Path(data_dir)
        self._config_path = self.data_dir / CONFIG_NAME
        self._db_path = self.data_dir / DB_NAME
        self._collector = collector
        self._flush_interval = flush_interval
        self._prune_interval = prune_interval
        self._lock = threading.RLock()
        self._store = None  # TimeSeriesStore, created on first use
        self._recorder = None  # Recorder thread while recording
        self._next_restart = 0.0
        self._restart_backoff = RESTART_BACKOFF_MIN_S
        self._read_corrupt = False  # a reader hit a damaged DB; watchdog recovers
        self._cfg = self._load()

    # -------------------------------------------------------------------------
    # Config persistence
    # -------------------------------------------------------------------------

    def _load(self) -> dict:
        """
        Load logger.json defensively: anything malformed is dropped or
        repaired rather than allowed to raise later. An unparseable file is
        moved aside (not overwritten) so chart setups can be recovered, and
        the previous save (logger.json.bak) is used instead, so the recording
        switch and charts survive a damaged file.
        """
        cfg = {"version": CONFIG_VERSION, "enabled": False, "charts": [], "series_meta": {}}
        try:
            raw = self._config_path.read_bytes()
        except FileNotFoundError:
            return cfg
        except OSError as e:
            logger.error(f"Could not read {self._config_path}: {e} (starting with empty config)")
            return cfg
        try:
            data = json.loads(raw)
            problem = None if isinstance(data, dict) else "does not hold an object"
        except ValueError as e:
            problem = f"is not valid JSON: {e}"
        if problem:
            logger.error(f"{self._config_path} {problem}")
            self._quarantine_config()
            data = self._load_backup()
            if data is None:
                return cfg

        cfg["enabled"] = data.get("enabled") is True
        charts = data.get("charts")
        seen: set[str] = set()
        for raw in charts if isinstance(charts, list) else []:
            chart = _clean_chart(raw)
            if chart is not None and chart["id"] not in seen and len(cfg["charts"]) < MAX_CHARTS:
                seen.add(chart["id"])
                cfg["charts"].append(chart)
        meta = data.get("series_meta")
        if isinstance(meta, dict):
            cfg["series_meta"] = {
                k: v for k, v in meta.items() if isinstance(k, str) and isinstance(v, dict)
            }
        return cfg

    def _load_backup(self) -> dict | None:
        bak = self._config_path.with_name(CONFIG_NAME + BACKUP_SUFFIX)
        try:
            data = json.loads(bak.read_bytes())
        except FileNotFoundError:
            data = None
        except (OSError, ValueError) as e:
            logger.error(f"Backup {bak} is unusable too: {e}")
            data = None
        if not isinstance(data, dict):
            logger.error("Starting the history logger with an empty config")
            return None
        logger.warning(f"Recovered the history logger config from {bak}")
        return data

    def _quarantine_config(self) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dst = self._config_path.with_name(f"{CONFIG_NAME}.corrupt-{stamp}")
        try:
            os.replace(self._config_path, dst)
            logger.error(f"Moved unreadable logger config to {dst}; starting with an empty one")
        except OSError as e:
            logger.error(f"Could not move aside {self._config_path}: {e}")

    def _save(self) -> None:
        # The recording switch must survive a power cut right after it is
        # flipped (fsync + rename + directory fsync), and a damaged file
        # falls back to the previous version (logger.json.bak) on load
        self.data_dir.mkdir(parents=True, exist_ok=True)
        write_json_durably(self._config_path, self._cfg, indent=2)

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    def _get_store(self):
        # Under the lock: two HTTP threads racing here must not create two
        # store objects (the writer would live on one, quarantine on the other)
        with self._lock:
            if self._store is None:
                from gateway.timeseries.store import TimeSeriesStore

                self._store = TimeSeriesStore(self._db_path)
            return self._store

    def _note_read_error(self, exc: BaseException) -> None:
        from gateway.timeseries.store import is_corruption

        if is_corruption(exc):
            self._read_corrupt = True

    def start(self) -> None:
        """Resume recording if it was on when the gateway last stopped."""
        with self._lock:
            if self._cfg["enabled"]:
                try:
                    self._start_recorder()
                except Exception as e:  # noqa: BLE001 - the watchdog retries
                    logger.error(f"Could not start history recorder: {e}")

    def check_health(self) -> None:
        """
        Watchdog, called periodically by the gateway main loop. If recording
        is switched on but the recorder thread is gone, or its database turned
        out to be damaged, restart it (moving a damaged file aside), with
        exponential backoff so a persistent fault doesn't spin.
        """
        with self._lock:
            rec = self._recorder
            corrupt = self._read_corrupt or (rec is not None and rec.corrupt)
            if not self._cfg["enabled"]:
                if corrupt and self._store is not None:
                    self._read_corrupt = False
                    self._store.quarantine()  # not recording: just set it aside
                return
            failing = rec is not None and rec.consecutive_failures >= FLUSH_FAILURES_BEFORE_RESTART
            if rec is not None and rec.is_alive() and not corrupt and not failing:
                self._restart_backoff = RESTART_BACKOFF_MIN_S
                return
            now = time.monotonic()
            if now < self._next_restart:
                return
            if corrupt:
                problem = "hit a damaged database"
            elif failing:
                problem = f"failed {rec.consecutive_failures} writes in a row ({rec.last_error})"
            else:
                problem = "is not running"
            logger.warning(f"History recorder {problem}; restarting it")
            try:
                self._stop_recorder()
                if corrupt:
                    self._read_corrupt = False
                    self._get_store().quarantine()
                self._start_recorder()
            except Exception as e:  # noqa: BLE001
                logger.error(f"History recorder restart failed: {e}")
            self._next_restart = now + self._restart_backoff
            self._restart_backoff = min(self._restart_backoff * 2, RESTART_BACKOFF_MAX_S)

    def stop(self) -> None:
        with self._lock:
            self._stop_recorder()

    @property
    def enabled(self) -> bool:
        return bool(self._cfg["enabled"])

    @property
    def recording(self) -> bool:
        rec = self._recorder
        return rec is not None and rec.is_alive()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if enabled:
                if not self.recording:
                    self._stop_recorder()  # clear out a recorder that died
                    self._start_recorder()
            else:
                self._stop_recorder()
            self._cfg["enabled"] = bool(enabled)
            self._save()
        logger.info(f"History recording {'enabled' if enabled else 'disabled'}")

    def _start_recorder(self) -> None:
        if self._recorder is not None:
            return
        from gateway.timeseries.recorder import Recorder
        from gateway.timeseries.store import is_corruption

        store = self._get_store()
        for attempt in (1, 2):
            recorder = Recorder(store, self._flush_interval, self._prune_interval)
            self._recorder = recorder
            try:
                store.open_writer()
                self._sync_series()
                break
            except Exception as e:
                self._recorder = None
                store.close_writer()
                if attempt == 1 and is_corruption(e):
                    store.quarantine()  # start over with a fresh database
                    continue
                raise
        store.set_owner(recorder)  # fence out any straggler from a previous recorder
        recorder.start()
        if self._collector is not None:
            self._collector.set_listener(recorder.ingest)

    def _stop_recorder(self) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        if self._collector is not None:
            self._collector.set_listener(None)
        recorder.stop()  # final flush; waits up to a minute for a slow disk
        if recorder.is_alive():
            logger.error("History recorder did not stop in time; fencing out its writes")
        self._recorder = None
        if self._store is not None:
            from gateway.timeseries.store import NO_WRITER

            # Waits for any write in progress, then refuses the old recorder
            self._store.set_owner(NO_WRITER)
            self._store.close_writer()

    # -------------------------------------------------------------------------
    # Series bookkeeping
    # -------------------------------------------------------------------------

    def _retention_map(self) -> dict[str, int]:
        """Recorded series -> retention (longest max age of charts using it; 0 = forever)."""
        out: dict[str, int] = {}
        for chart in self._cfg["charts"]:
            age = int(chart.get("max_age_s", RETENTION_DEFAULT_S))
            for s in chart.get("series", []):
                key = s.get("id")
                if key and (key not in out or _age_rank(age) > _age_rank(out[key])):
                    out[key] = age
        return out

    def _sync_series(self) -> None:
        """Push the recorded set and retentions to the store and recorder."""
        if self._recorder is None:
            return
        retention = self._retention_map()
        meta = self._cfg["series_meta"]
        entries = []
        for key, ret in retention.items():
            m = meta.get(key, {})
            entries.append((key, m.get("node", ""), m.get("name", ""), m.get("units", ""), ret, _radio(m)))
        sids = self._get_store().ensure_series(entries)
        self._recorder.set_series(sids)

    def _catalog(self) -> dict[str, dict]:
        """Live series (seen since boot) merged with remembered chart series."""
        out: dict[str, dict] = {}
        if self._collector is not None:
            for s in self._collector.get_series_catalog():
                s["live"] = True
                out[s["id"]] = s
        for key, m in self._cfg["series_meta"].items():
            if key not in out:
                out[key] = {
                    "id": key,
                    "node": m.get("node", ""),
                    "radio": _radio(m),
                    "name": m.get("name", key),
                    "units": m.get("units", ""),
                    "local": m.get("local", False),
                    "value": None,
                    "ts": None,
                    "interval_s": m.get("interval_s"),
                    "live": False,
                }
        return out

    # -------------------------------------------------------------------------
    # State for the UI
    # -------------------------------------------------------------------------

    def summary(self) -> dict:
        """Cheap status for the top bar (no database access)."""
        retention = self._retention_map()
        rec = self._recorder
        return {
            "enabled": self.enabled,
            "recording": self.recording,
            "error": rec.last_error if rec is not None else None,
            "series": len(retention),
            "charts": len(self._cfg["charts"]),
            "bytes": self._db_size(),
        }

    def _disk_size(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.stat(f"{self._db_path}{suffix}").st_size
            except OSError:
                pass
        return total

    def _db_size(self) -> int:
        """
        Bytes of history stored: the database's pages, not its files. The WAL
        holds whole-page copies of recent writes, so file sizes overstate a
        small history many times over. Measured after every write; until the
        first one (recording off since start-up) the file size stands in.
        """
        store = self._store
        used = store.used_bytes() if store is not None else None
        return self._disk_size() if used is None else used

    def state(self) -> dict:
        with self._lock:
            catalog = self._catalog()
            retention = self._retention_map()
            for key, entry in catalog.items():
                entry["retention_s"] = retention.get(key)
            rec = self._recorder
            return {
                "now": time.time(),
                "enabled": self.enabled,
                "recording": self.recording,
                "charts": self._cfg["charts"],
                "catalog": sorted(
                    catalog.values(),
                    key=lambda s: (not s.get("local"), str(s["node"]).lower(), str(s["name"]).lower()),
                ),
                "storage": {
                    "bytes": self._db_size(),
                    "path": str(self._db_path),
                    "series": len(retention),
                },
                "recorder": {
                    "flush_interval_s": self._flush_interval,
                    "last_flush": rec.last_flush if rec else None,
                    "samples_written": rec.samples_written if rec else 0,
                    "pending": rec.pending_count if rec else 0,
                    "dropped": rec.samples_dropped if rec else 0,
                    "last_error": rec.last_error if rec else None,
                    "failures": rec.consecutive_failures if rec else 0,
                },
                "limits": {
                    "max_series_per_chart": MAX_SERIES_PER_CHART,
                    "max_charts": MAX_CHARTS,
                    "retention_min_s": RETENTION_MIN_S,
                    "retention_max_s": RETENTION_MAX_S,
                    "retention_forever": RETENTION_FOREVER,
                },
                "tiers": list(TIERS),
            }

    # -------------------------------------------------------------------------
    # Charts
    # -------------------------------------------------------------------------

    def _find(self, chart_id: str) -> dict:
        for chart in self._cfg["charts"]:
            if chart.get("id") == chart_id:
                return chart
        raise NotFound(f"no chart with id '{chart_id}'")

    def _normalize(self, spec: dict, existing: dict | None) -> dict:
        if not isinstance(spec, dict):
            raise ValueError("chart must be an object")
        catalog = self._catalog()

        raw_series = spec.get("series", existing["series"] if existing else [])
        if not isinstance(raw_series, list):
            raise ValueError("'series' must be a list")
        ids: list[str] = []
        requested_colors: dict[str, int] = {}
        requested_custom: dict[str, str | None] = {}  # only series that sent the key
        for item in raw_series:
            sid = item.get("id") if isinstance(item, dict) else item
            if not isinstance(sid, str) or not sid:
                raise ValueError("each series must be a series id")
            if sid not in ids:
                ids.append(sid)
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("color"), int) and not isinstance(item.get("color"), bool):
                requested_colors[sid] = item["color"]
            if "custom_color" in item:
                custom = item["custom_color"]
                if custom is not None and _hex_color(custom) is None:
                    raise ValueError("'custom_color' must be a color like '#3a7bd5', or null")
                requested_custom[sid] = _hex_color(custom)
        if not ids:
            raise ValueError("pick at least one series")
        if len(ids) > MAX_SERIES_PER_CHART:
            raise ValueError(f"a chart holds at most {MAX_SERIES_PER_CHART} series")

        unknown = [i for i in ids if i not in catalog]
        if unknown:
            raise ValueError(f"unknown series: {', '.join(unknown)}")
        units = {catalog[i]["units"] for i in ids}
        if len(units) > 1:
            raise ValueError(f"series in one chart must share units (got {', '.join(sorted(units))})")

        try:
            max_age = int(spec.get("max_age_s", existing["max_age_s"] if existing else RETENTION_DEFAULT_S))
        except (TypeError, ValueError):
            raise ValueError("'max_age_s' must be a number of seconds") from None
        if max_age != RETENTION_FOREVER and not RETENTION_MIN_S <= max_age <= RETENTION_MAX_S:
            raise ValueError(
                f"max age must be between {RETENTION_MIN_S // 60} minutes and {RETENTION_MAX_S // 86400} days"
                f", or {RETENTION_FOREVER} to keep everything"
            )

        title = spec.get("title", existing["title"] if existing else "")
        title = str(title or "").strip()[:80] or catalog[ids[0]]["name"]

        # Color follows the series. Requested palette slots win (the editor
        # swaps two series' slots by requesting both), then existing
        # assignments are kept, then the lowest free slot is handed out.
        prior_series = (existing or {}).get("series", [])
        prior = {s["id"]: s.get("color") for s in prior_series}
        prior_custom = {s["id"]: s.get("custom_color") for s in prior_series}
        used: set[int] = set()
        colors: dict[str, int] = {}
        for source in (requested_colors, prior):
            for sid in ids:
                candidate = source.get(sid)
                if sid in colors or not isinstance(candidate, int):
                    continue
                if 0 <= candidate < MAX_SERIES_PER_CHART and candidate not in used:
                    colors[sid] = candidate
                    used.add(candidate)
        for sid in ids:
            if sid not in colors:
                slot = next(i for i in range(MAX_SERIES_PER_CHART) if i not in used)
                colors[sid] = slot
                used.add(slot)
        # A custom color overrides the slot when drawn; the slot is kept, so
        # clearing the custom color returns the series to its palette color
        custom = {sid: requested_custom.get(sid, prior_custom.get(sid)) for sid in ids}

        # Remember metadata so the chart still renders after a restart,
        # before its nodes transmit again
        for sid in ids:
            c = catalog[sid]
            self._cfg["series_meta"][sid] = {
                "node": c.get("node", ""),
                "radio": _radio(c),
                "name": c.get("name", sid),
                "units": c.get("units", ""),
                "local": bool(c.get("local", False)),
                "interval_s": c.get("interval_s"),
            }

        return {
            "id": existing["id"] if existing else secrets.token_hex(4),
            "title": title,
            "units": units.pop(),
            "max_age_s": max_age,
            "series": [
                {"id": sid, "color": colors[sid], **({"custom_color": custom[sid]} if custom[sid] else {})}
                for sid in ids
            ],
            "created": existing.get("created", time.time()) if existing else time.time(),
            "new_row": bool(existing.get("new_row", False)) if existing else False,
            "auto_range": _flag(spec.get("auto_range"), existing.get("auto_range", True) if existing else True),
        }

    def create_chart(self, spec: dict) -> dict:
        with self._lock:
            if len(self._cfg["charts"]) >= MAX_CHARTS:
                raise ValueError(f"at most {MAX_CHARTS} charts")
            chart = self._normalize(spec, None)
            self._cfg["charts"].append(chart)
            self._commit_charts()
            return chart

    def update_chart(self, chart_id: str, spec: dict) -> dict:
        with self._lock:
            existing = self._find(chart_id)
            chart = self._normalize(spec, existing)
            idx = self._cfg["charts"].index(existing)
            self._cfg["charts"][idx] = chart
            self._commit_charts()
            return chart

    def delete_chart(self, chart_id: str) -> None:
        with self._lock:
            chart = self._find(chart_id)
            self._cfg["charts"].remove(chart)
            self._commit_charts()

    def reorder(self, ids: list[str], new_rows: list[str] | None = None) -> None:
        """Set the display order; new_rows (if given) lists the charts that
        start a new grid row, and every other chart flows after its neighbour."""
        with self._lock:
            by_id = {c["id"]: c for c in self._cfg["charts"]}
            ordered = [by_id.pop(i) for i in ids if i in by_id]
            self._cfg["charts"] = ordered + list(by_id.values())
            if new_rows is not None:
                starts = set(new_rows)
                for c in self._cfg["charts"]:
                    c["new_row"] = c["id"] in starts
            self._save()

    def set_chart_options(self, chart_id: str, options: dict) -> dict:
        """View options that don't touch what is recorded (auto_range)."""
        with self._lock:
            chart = self._find(chart_id)
            if "auto_range" in options:
                if not isinstance(options["auto_range"], bool):
                    raise ValueError("'auto_range' must be true or false")
                chart["auto_range"] = options["auto_range"]
            self._save()
            return dict(chart)

    def _commit_charts(self) -> None:
        self._prune_series_meta()
        self._save()
        self._sync_series()

    def _prune_series_meta(self) -> None:
        used = {s["id"] for c in self._cfg["charts"] for s in c.get("series", [])}
        meta = self._cfg["series_meta"]
        for key in [k for k in meta if k not in used]:
            del meta[key]

    # -------------------------------------------------------------------------
    # Node names (gateway/aliases.py)
    # -------------------------------------------------------------------------

    def _remap_charts(self, radio: str, name: str) -> bool:
        """
        Point every chart series of node `radio` at the id it has when the
        node is named `name`. Returns True if anything changed (the caller
        commits). A chart already holding the new id drops the old entry.
        """
        meta = self._cfg["series_meta"]
        changed = False
        for chart in self._cfg["charts"]:
            series = []
            ids = {s["id"] for s in chart["series"]}
            for s in chart["series"]:
                key = s["id"]
                m = meta.get(key)
                if not m or _radio(m) != radio:
                    series.append(s)
                    continue
                new_key = rekey(key, m.get("node", ""), name) or key
                if new_key == key:
                    if m.get("node") != name:  # same ids, new display name
                        meta[key] = {**m, "node": name, "radio": radio}
                        changed = True
                    series.append(s)
                    continue
                changed = True
                meta.setdefault(new_key, {**m})
                meta[new_key].update(node=name, radio=radio)
                if new_key not in ids:
                    series.append({**s, "id": new_key})
                    ids.add(new_key)
            chart["series"] = series
        return changed

    def follow_node(self, radio: str, name: str) -> bool:
        """
        Node `radio` now publishes as `name`. Its charts switch to its new
        series ids at once, so recording carries on under the new name
        (history stored under the old one stays there until renamed).
        """
        with self._lock:
            if not self._remap_charts(radio, name):
                return False
            self._commit_charts()
            return True

    def follow_names(self, name_of) -> bool:
        """
        Point every chart at the ids its nodes publish under now (name_of:
        radio id -> name). Run at start-up, so charts catch up with a
        hand-edited alias table or a rename interrupted by a restart.
        """
        with self._lock:
            radios = {_radio(m) for m in self._cfg["series_meta"].values()}
            changed = False
            for radio in sorted(r for r in radios if r):
                changed = self._remap_charts(radio, name_of(radio)) or changed
            if changed:
                self._commit_charts()
            return changed

    def _stored_rows(self) -> list[dict]:
        store = self._get_store()
        if not store.exists():
            return []
        try:
            return store.list_series()
        except Exception as e:
            self._note_read_error(e)
            raise

    def stored_radios(self) -> set[str]:
        """Radio ids of every node with stored samples."""
        return {r["radio"] for r in self._stored_rows() if r["first_ts"] is not None and r["radio"]}

    def history_overview(self, name_of) -> dict:
        """
        Stored history by node, for the node-names settings. Returns
        {"radios": every radio id with stored samples,
         "stale": {radio: [groups of its series stored under a name other
                  than name_of(radio), the one it publishes as now]}}.
        A group is blocked if renaming it would merge into another node's
        history (two nodes' samples in one series).
        """
        rows = self._stored_rows()
        by_key = {r["id"]: r for r in rows}
        radios: set[str] = set()
        groups: dict[tuple[str, str], dict] = {}
        for r in rows:
            radio = r["radio"]
            if r["first_ts"] is None or not radio:
                continue  # nothing stored
            radios.add(radio)
            current = name_of(radio)
            if name_key(r["node"]) == name_key(current):
                continue
            g = groups.get((radio, r["node"]))
            if g is None:
                g = groups[(radio, r["node"])] = {
                    "name": r["node"],
                    "series": 0,
                    "first_ts": r["first_ts"],
                    "last_ts": r["last_ts"],
                    "blocked": None,
                }
            g["series"] += 1
            g["first_ts"] = min(g["first_ts"], r["first_ts"])
            g["last_ts"] = max(g["last_ts"], r["last_ts"])
            target = by_key.get(rekey(r["id"], r["node"], current) or "")
            if target and target["first_ts"] is not None and target["radio"] != radio:
                g["blocked"] = f"“{current}” already holds history from node {target['radio']}"
        stale: dict[str, list[dict]] = {}
        for (radio, _), g in sorted(groups.items(), key=lambda kv: -kv[1]["last_ts"]):
            stale.setdefault(radio, []).append(g)
        return {"radios": radios, "stale": stale}

    def rename_history(self, radio: str, from_name: str, to_name: str) -> dict:
        """
        Move the history node `radio` recorded as `from_name` to the series
        ids it publishes under as `to_name`, merging into whatever it has
        recorded under them since. Charts follow. Refused (ValueError) if a
        target id holds another node's samples.
        """
        with self._lock:
            rows = self._stored_rows()
            by_key = {r["id"]: r for r in rows}
            pairs = []
            for r in rows:
                if r["radio"] != radio or name_key(r["node"]) != name_key(from_name):
                    continue
                new_key = rekey(r["id"], r["node"], to_name)
                if new_key is None or new_key == r["id"]:
                    continue
                target = by_key.get(new_key)
                if target and target["first_ts"] is not None and target["radio"] != radio:
                    raise ValueError(
                        f"“{to_name}” already holds history from node {target['radio']} "
                        f"({target['name'] or new_key}). Clear it in Storage first."
                    )
                pairs.append((r["id"], new_key))
            result = {"series": 0, "merged": 0}
            if pairs:
                rec = self._recorder
                store = self._get_store()
                try:
                    if rec is not None:
                        done = rec.rename(pairs, to_name, radio)
                    else:
                        done = store.rename_series(pairs, to_name, radio)
                except Exception as e:
                    self._note_read_error(e)
                    raise
                result = {"series": done["renamed"], "merged": done["merged"]}
            if self._remap_charts(radio, to_name) or pairs:
                self._commit_charts()
            return result

    # -------------------------------------------------------------------------
    # Data
    # -------------------------------------------------------------------------

    def query(
        self,
        keys: list[str],
        start_s: float,
        end_s: float,
        points: int,
        tier: int | None = None,
        since_s: float | None = None,
        auto: bool = False,
    ) -> dict:
        if tier is not None and tier != 0 and tier not in QUERY_TIERS:
            raise ValueError(f"tier must be 0 or one of {list(QUERY_TIERS)}")
        points = max(POINTS_MIN, min(POINTS_MAX, points))
        rec = self._recorder
        # Snapshot unflushed samples *before* reading the DB: anything flushed
        # in between shows up in both and is de-duplicated by timestamp.
        unflushed = rec.unflushed_snapshot(rec.sids_for(keys)) if rec is not None else None
        store = self._get_store()
        try:
            result = store.query(
                keys, start_s, end_s, points, tier=tier, since_s=since_s, unflushed=unflushed, auto=auto
            )
        except Exception as e:
            self._note_read_error(e)
            raise
        result["now"] = time.time()
        return result

    def export_csv(
        self,
        keys: list[str] | None,
        start_s: float,
        end_s: float,
        tz_name: str | None,
        tz_offset_min: int | None,
        layout: str = "wide",
    ) -> Iterator[bytes]:
        from gateway.timeseries.export import csv_long, csv_wide, resolve_tz

        store = self._get_store()
        rec = self._recorder
        if rec is not None:
            try:
                rec.flush()  # include samples still in the write buffer
            except Exception as e:  # noqa: BLE001 - export what is on disk
                logger.warning(f"Pre-export flush failed: {e}")

        stored = {s["id"]: s for s in store.list_series()} if keys is None else {}
        with self._lock:
            catalog = self._catalog()
        if keys is None:
            keys = list(stored)
        series = []
        for key in keys:
            meta = catalog.get(key) or stored.get(key) or {"id": key}
            series.append({
                "id": key,
                "node": meta.get("node", ""),
                "name": meta.get("name", key),
                "units": meta.get("units", ""),
            })
        tz, tz_label = resolve_tz(tz_name, tz_offset_min)
        if layout == "long":
            return csv_long(store, series, start_s, end_s, tz, tz_label)
        return csv_wide(store, series, start_s, end_s, tz, tz_label)

    def storage(self) -> dict:
        with self._lock:
            retention = self._retention_map()
            usage: dict[str, list[str]] = {}
            for chart in self._cfg["charts"]:
                for s in chart.get("series", []):
                    usage.setdefault(s["id"], []).append(chart["title"])
        store = self._get_store()
        try:
            rows = store.list_series()
        except Exception as e:
            self._note_read_error(e)
            raise
        for row in rows:
            row["charts"] = usage.get(row["id"], [])
            row["recording"] = row["id"] in retention and self.recording
        rows.sort(key=lambda r: (str(r["node"]).lower(), str(r["name"]).lower()))
        used = store.used_bytes(refresh=True)
        return {
            "bytes": self._disk_size() if used is None else used,
            "disk_bytes": self._disk_size(),
            "path": str(self._db_path),
            "series": rows,
        }

    def purge(self, keys: list[str] | None) -> list[int]:
        """Delete stored samples for keys (all series when None)."""
        with self._lock:
            rec = self._recorder
            if rec is not None:
                return rec.purge(keys)
            store = self._get_store()
            if not store.exists():
                return []
            return store.purge(keys)
