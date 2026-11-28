"""
Node aliases: the name a node's readings are published under.

A node keeps its radio id (the ``n`` field of its LoRa packets, which
commands are addressed to, and what link sensors and the UI's node order
refer to). Its *name* is what readings carry everywhere they go: the series
id, display name and tags POSTed to the dashboard, the live feed and node
cards, and the history logger. Without an alias the name is the radio id.

Aliases live in gateway_config.json as ``"node_aliases": {radio_id: name}``
and are edited from the web UI's Settings dialog, which saves the whole table
at once (so two nodes can swap names).

A new name applies to new readings immediately, and the logger's charts are
pointed at the node's new series ids at once so recording never silently
stops. History stored under an older name stays under it until the user asks
for it to be renamed (NodeAliases.rename_history), which moves it into the
series the node now publishes.
"""

from __future__ import annotations

import logging
import re
import threading
import time

from utils.config_persistence import update_config_file
from utils.protocol import sensor_id_part

logger = logging.getLogger(__name__)

CONFIG_KEY = "node_aliases"
ALIAS_MAX_LEN = 32
MAX_ALIASES = 256  # matches the collector's MAX_NODES
RADIO_ID_MAX_LEN = 128

# Letters, digits, spaces, '-' and '_', starting and ending with a letter or
# digit. Names become part of series ids, CSV headers and dashboard ids, so
# anything fancier (quotes, slashes, dots, emoji) is refused up front.
_ALIAS_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 _-]*[A-Za-z0-9])?")


class AliasError(ValueError):
    """An alias table was refused. ``node`` is the radio id at fault, if any."""

    def __init__(self, message: str, node: str | None = None):
        super().__init__(message)
        self.node = node


def name_key(name: str) -> str:
    """What a node name contributes to its series ids (equal keys collide)."""
    return sensor_id_part(name)


def rekey(key: str, old_name: str, new_name: str) -> str | None:
    """
    A series key moved from one node name to another, or None if the key
    wasn't made from ``old_name``. Exact: a key is
    ``{name part}_{class part}_{reading part}``, so only the prefix changes.
    """
    prefix = name_key(old_name) + "_"
    if not key.startswith(prefix):
        return None
    return name_key(new_name) + "_" + key[len(prefix):]


def clean_alias(value, node: str | None = None) -> str | None:
    """
    Validate one alias. Returns the cleaned name (surrounding whitespace
    stripped, runs of spaces collapsed), or None when it clears the alias
    (None or blank). Raises AliasError if it can't be used.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise AliasError("a name must be text", node)
    name = " ".join(value.split())
    if not name:
        return None
    if len(name) > ALIAS_MAX_LEN:
        raise AliasError(f"names can be at most {ALIAS_MAX_LEN} characters", node)
    if not _ALIAS_RE.fullmatch(name):
        raise AliasError(
            "use letters, numbers, spaces, '-' or '_', starting and ending with a letter or number",
            node,
        )
    return name


def _check_radio_id(radio) -> str:
    if not isinstance(radio, str) or not radio or len(radio) > RADIO_ID_MAX_LEN:
        raise AliasError("node ids must be non-empty text")
    return radio


def validate_table(table, known_radios=()) -> dict[str, str]:
    """
    Clean a complete {radio_id: alias} table.

    Blank aliases (and an alias identical to its own radio id) are dropped.
    Raises AliasError naming the node at fault if an alias is unusable or two
    nodes - among those in the table and ``known_radios`` - would publish
    under the same name. Their readings would merge into one series.
    """
    if not isinstance(table, dict):
        raise AliasError("'aliases' must be an object of node id -> name")
    if len(table) > MAX_ALIASES:
        raise AliasError(f"at most {MAX_ALIASES} node names")
    out: dict[str, str] = {}
    for radio, value in table.items():
        radio = _check_radio_id(radio)
        name = clean_alias(value, radio)
        if name is not None and name != radio:
            out[radio] = name

    owner: dict[str, str] = {}  # name key -> radio publishing under it
    # Aliased nodes last, so a clash is reported against the alias, not the
    # plain radio id it collides with
    radios = sorted(set(known_radios) | set(table), key=lambda r: (r in out, r))
    for radio in radios:
        name = out.get(radio, radio)
        key = name_key(name)
        other = owner.get(key)
        if other is not None:
            other_name = out.get(other, other)
            if other_name == other:
                msg = f"“{name}” is already the id of node {other}"
            else:
                msg = f"“{name}” is already the name of {other}"
            raise AliasError(msg, radio)
        owner[key] = radio
    return out


class NodeAliases:
    """
    The alias table and the operations the Settings dialog drives.

    Thread-safe: updates and renames are serialized by a lock, and the
    collector keeps its own immutable snapshot for the ingest path.
    """

    def __init__(self, collector, logger_service=None, config_path: str = "", aliases=None):
        self._collector = collector
        self._logger = logger_service
        self._config_path = config_path
        self._lock = threading.Lock()
        self._table = self._load(aliases)
        collector.set_aliases(self._table)
        for radio, name in sorted(self._table.items()):
            logger.info(f"Node {radio} publishes as “{name}”")
        if logger_service is not None:
            # Charts catch up with a hand-edited table, or a rename that a
            # restart interrupted before its charts were saved
            try:
                if logger_service.follow_names(self.name_of):
                    logger.info("History charts now follow the current node names")
            except Exception as e:  # noqa: BLE001 - never stop the gateway starting
                logger.error(f"Could not point charts at the current node names: {e}")

    @staticmethod
    def _load(raw) -> dict[str, str]:
        """Config entries one by one: a bad entry is skipped with an error,
        never allowed to stop the gateway from starting."""
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            logger.error(f"Ignoring '{CONFIG_KEY}' in the gateway config: not an object")
            return {}
        table: dict[str, str] = {}
        for radio, value in raw.items():
            try:
                candidate = dict(table)
                candidate[radio] = value
                table = validate_table(candidate)
            except AliasError as e:
                logger.error(f"Ignoring node alias {radio!r} -> {value!r}: {e}")
        return table

    # -- reads ---------------------------------------------------------------

    @property
    def table(self) -> dict[str, str]:
        return dict(self._table)

    def name_of(self, radio: str) -> str:
        return self._table.get(radio, radio)

    def overview(self, now: float | None = None) -> dict:
        """
        Everything the Settings dialog shows: every node the gateway knows
        (heard since start, aliased, or with stored history), its name, and
        history still stored under one of its older names.
        """
        now = time.time() if now is None else now
        table = self.table
        live = {n["id"]: n for n in self._collector.get_nodes(now)}
        history = {"radios": set(), "stale": {}}
        if self._logger is not None:
            try:
                history = self._logger.history_overview(lambda r: table.get(r, r))
            except Exception as e:  # noqa: BLE001 - names stay editable without history
                logger.error(f"Could not read stored history for node names: {e}")
        gateway = self._collector.gateway_id
        radios = set(live) | set(table) | history["radios"]
        nodes = []
        for radio in radios:
            n = live.get(radio)
            nodes.append({
                "id": radio,
                "alias": table.get(radio),
                "name": table.get(radio, radio),
                "local": n["local"] if n else radio == gateway,
                "live": n is not None,
                "age_s": n["age_s"] if n else None,
                "interval_s": n["interval_s"] if n else None,
                "packets": n["packets"] if n else 0,
                "history": history["stale"].get(radio, []),
            })
        nodes.sort(key=lambda n: (not n["local"], not n["live"], n["name"].lower(), n["id"]))
        return {
            "now": now,
            "gateway": gateway,
            "aliases": table,
            "nodes": nodes,
            "max_len": ALIAS_MAX_LEN,
            "history": self._logger is not None,
        }

    # -- writes --------------------------------------------------------------

    def update(self, table) -> dict:
        """
        Replace the whole alias table. New readings use the new names at
        once and the logger's charts follow them. Returns the nodes whose
        name changed and whether the table reached the config file.
        """
        with self._lock:
            known = {n["id"] for n in self._collector.get_nodes()}
            if self._logger is not None:
                # A node that is away still owns its radio id: taking it would
                # file new readings into that node's history
                try:
                    known |= self._logger.stored_radios()
                except Exception as e:  # noqa: BLE001 - check what we can
                    logger.warning(f"Could not read stored nodes for the name check: {e}")
            new = validate_table(table, known)
            old = self._table
            changed = [
                {"id": radio, "from": old.get(radio, radio), "to": new.get(radio, radio)}
                for radio in sorted(set(old) | set(new))
                if old.get(radio, radio) != new.get(radio, radio)
            ]
            if not changed:
                return {"changed": [], "persisted": True}
            persisted = bool(self._config_path) and update_config_file(self._config_path, {CONFIG_KEY: new})
            self._table = new
            self._collector.set_aliases(new)
            for c in changed:
                logger.info(f"Node {c['id']} now publishes as “{c['to']}” (was “{c['from']}”)")
                if self._logger is not None:
                    try:
                        self._logger.follow_node(c["id"], c["to"])
                    except Exception as e:  # noqa: BLE001 - the rename itself has happened
                        logger.error(f"Could not point charts at {c['id']}'s new name: {e}")
            return {"changed": changed, "persisted": persisted}

    def rename_history(self, radio: str, from_name: str) -> dict:
        """Move history stored for ``radio`` under ``from_name`` to its current name."""
        _check_radio_id(radio)
        if not isinstance(from_name, str) or not from_name:
            raise AliasError("'from' must be the name the history is stored under", radio)
        if self._logger is None:
            raise AliasError("the history logger is not configured")
        with self._lock:
            to_name = self.name_of(radio)
            result = self._logger.rename_history(radio, from_name, to_name)
        logger.info(
            f"Renamed {result['series']} stored series of {radio} from “{from_name}” to “{to_name}”"
            f" ({result['merged']} merged into existing ones)"
        )
        return {**result, "to": to_name}
