"""
Live-view API for the browser UI.

  GET /api/status              one poll for the whole Live page: identity,
                               uptime, radio params, nodes, feed + logger summary
  GET /api/readings?after=SEQ  feed entries newer than SEQ (O(new))
  PUT /api/feed                {"size": N} - resize the feed, persisted to
                               gateway_config.json as web.feed_size
  PUT /api/nodes/order         {"ids": [...]} - node card order chosen by
                               dragging, persisted as web.node_order
  GET /api/params              params with UI metadata (legacy shape)
  GET /api/health              {ok, summary, since, radio}: is the radio
                               actually working (polled by the dashboard)
"""

from __future__ import annotations

import logging
import time

from gateway.web.core import HTTPError, Request, Router, json_response
from utils.config_persistence import update_config_file

logger = logging.getLogger(__name__)

# The radio loop beats at least every ~12 s (see gateway.server); the main
# loop restarts the gateway after TRANSCEIVER_STALL_S (120 s). Report a stall
# well before that so the dashboard shows it while it's happening.
LOOP_STALL_WARN_S = 45.0


def health_snapshot(ctx, now: float) -> dict:
    """The gateway's health in the dashboard's generic contract:

      ok       True (working) / False (needs attention) / None (unknown yet)
      summary  one short human phrase for the problem (or the good state)
      since    epoch the current problem started, or None

    A running gateway process is not a working gateway: on 2026-12-06 the
    Pi's USB controller died, the FT232H adapter vanished, and the gateway
    sat in radio-recovery mode for 3.7 days while systemd (and so the
    dashboard) reported it running. This is what surfaces that.
    """
    tx = ctx.transceiver
    if tx is None:
        if ctx.lora_error:
            return {"ok": False, "summary": "LoRa radio failed to start", "since": ctx.lora_error_at,
                    "detail": ctx.lora_error, "radio": None}
        # The web server comes up before the radio; don't call that a fault.
        return {"ok": None, "summary": "Radio starting", "since": None, "radio": None}

    radio = tx.health()
    if not radio["connected"]:
        return {"ok": False, "summary": "Radio disconnected", "since": radio["disconnected_since"],
                "radio": radio}
    if radio["loop_age_s"] > LOOP_STALL_WARN_S:
        return {"ok": False, "summary": "Radio loop not responding", "since": now - radio["loop_age_s"],
                "radio": radio}
    return {"ok": True, "summary": "Radio connected", "since": None, "radio": radio}


def register(router: Router, ctx) -> None:
    @router.route("GET", "/api/health")
    def get_health(req: Request):
        return json_response(health_snapshot(ctx, time.time()))

    @router.route("GET", "/api/status")
    def get_status(req: Request):
        now = time.time()
        gs = ctx.gateway_state
        collector = ctx.collector
        svc = ctx.logger_service
        return json_response({
            "now": now,
            "hostname": ctx.hostname,
            "node_id": gs.node_id if gs else "",
            "uptime_seconds": (now - gs.start_time) if gs else None,
            "dashboard_url": gs.dashboard_url if gs else "",
            "lora": ctx.transceiver is not None,
            "params": ctx.gateway_params.get_all_with_meta() if ctx.gateway_params else None,
            "nodes": collector.get_nodes(now) if collector else [],
            "node_order": ctx.node_order,
            "feed": collector.feed_info() if collector else None,
            "logger": svc.summary() if svc else None,
        })

    @router.route("GET", "/api/params")
    def get_params_meta(req: Request):
        registry = ctx.gateway_params
        if registry is None:
            raise HTTPError(503, "unavailable", message="Gateway parameter registry not initialized")
        gs = ctx.gateway_state
        return json_response({
            "params": registry.get_all_with_meta(),
            "uptime_seconds": (time.time() - gs.start_time) if gs else 0,
            "node_id": gs.node_id if gs else "",
        })

    @router.route("GET", "/api/readings")
    def get_readings(req: Request):
        collector = ctx.collector
        if collector is None:
            raise HTTPError(503, "unavailable", message="Sensor collector not initialized")
        after = req.int_arg("after", 0, lo=0)
        epoch = req.int_arg("epoch")
        return json_response(collector.get_feed(after=after, epoch=epoch))

    @router.route("PUT", "/api/feed")
    def put_feed(req: Request):
        collector = ctx.collector
        if collector is None:
            raise HTTPError(503, "unavailable", message="Sensor collector not initialized")
        data = req.json_object()
        size = data.get("size")
        if not isinstance(size, int) or isinstance(size, bool):
            raise HTTPError(400, "'size' must be an integer")
        applied = collector.set_feed_size(size)
        persisted = False
        if ctx.config_path:
            persisted = update_config_file(ctx.config_path, {"web.feed_size": applied})
        logger.info(f"Feed size set to {applied}{'' if persisted else ' (not persisted)'}")
        return json_response({"size": applied, "persisted": persisted})

    @router.route("PUT", "/api/nodes/order")
    def put_node_order(req: Request):
        ids = req.json_object().get("ids")
        if (
            not isinstance(ids, list)
            or len(ids) > 256
            or not all(isinstance(i, str) and 0 < len(i) <= 128 for i in ids)
        ):
            raise HTTPError(400, "'ids' must be a list of node ids")
        ids = list(dict.fromkeys(ids))  # de-duplicate, keep order
        ctx.node_order = ids
        persisted = False
        if ctx.config_path:
            persisted = update_config_file(ctx.config_path, {"web.node_order": ids})
        return json_response({"ids": ids, "persisted": persisted})
