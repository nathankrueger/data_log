"""
Node names (aliases) for the Settings dialog. See gateway/aliases.py.

  GET  /api/aliases         every known node with its name, plus history still
                            stored under an older name
  PUT  /api/aliases         {"aliases": {radio_id: name}} - the whole table;
                            persisted to gateway_config.json as node_aliases
  POST /api/aliases/rename  {"node": radio_id, "from": old name} - move stored
                            history to the node's current name
"""

from __future__ import annotations

from gateway.web.core import HTTPError, Request, Router, json_response


def register(router: Router, ctx) -> None:
    def aliases():
        svc = ctx.aliases
        if svc is None:
            raise HTTPError(503, "unavailable", message="Node names are not available")
        return svc

    def call(fn, *args):
        from gateway.aliases import AliasError

        try:
            return fn(*args)
        except AliasError as e:
            raise HTTPError(400, str(e), **({"node": e.node} if e.node else {})) from None
        except ValueError as e:
            raise HTTPError(400, str(e)) from None

    @router.route("GET", "/api/aliases")
    def get_aliases(req: Request):
        return json_response(aliases().overview())

    @router.route("PUT", "/api/aliases")
    def put_aliases(req: Request):
        data = req.json_object()
        if "aliases" not in data:
            raise HTTPError(400, "'aliases' (node id -> name) is required")
        svc = aliases()
        result = call(svc.update, data["aliases"])
        return json_response({**result, **svc.overview()})

    @router.route("POST", "/api/aliases/rename")
    def post_rename(req: Request):
        data = req.json_object()
        svc = aliases()
        result = call(svc.rename_history, data.get("node"), data.get("from"))
        return json_response({**result, **svc.overview()})
