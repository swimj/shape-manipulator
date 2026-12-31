"""Typed v1 app writes. Never dispatch a handle name or arguments supplied by the network."""

from __future__ import annotations

import os
import re
import time
from contextlib import closing, nullcontext, suppress

from starlette.background import BackgroundTasks

from . import agents, app_actions, client_timing, config, dispatch, inspection, landing, launchd, projector, restack
from .client_store import ClientStore, WriteRefused, WriteRequest
from .core import Core, HandleError, HandinReviewed, PacketChanged
from .store import Store

PATH = re.compile(r"/v1/projects/([^/]+)/(?:packets/(pkt_[A-Za-z0-9_-]{1,128})/decision"
                  r"|handins/(hin_[A-Za-z0-9_-]{1,128})/review|settings)")


def _require(condition: bool) -> None:
    if not condition:
        raise WriteRefused(400, "invalid_request")


def _call(data: dict, packet: str | None, handin: str | None) -> tuple[str, dict]:
    key = data.get("request_id")
    _require(isinstance(key, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)))
    _require(data.get("confirmed") is True)
    fields = data.keys() - {"request_id", "confirmed", "mini_id"}
    delivery = {"device_id", "history_id", "deliver_by"}
    if fields & delivery:
        _require(bool(packet or handin) and "mini_id" in data and delivery <= fields)
        _require(isinstance(data["history_id"], str) and bool(re.fullmatch("[0-9a-f]{32}", data["history_id"])))
        _require(type(data["deliver_by"]) is int and 0 < data["deliver_by"] < 2**63)
        fields -= delivery
    action = data.get("action")
    if packet:
        seen = data.get("seen_through")
        _require(type(seen) is int and 0 <= seen < 2**63)
        if action == "land":
            _require(fields == {"action", "seen_through", "revision"})
            revision = data["revision"]
            _require(isinstance(revision, str) and bool(landing.REVIEW.fullmatch(revision)
                                                        or re.fullmatch("[0-9a-f]{64}", revision)))
            return app_actions.decision(packet, action, seen, revision=data["revision"])
        _require(action in app_actions.PACKET_ACTIONS and fields <= {"action", "note", "seen_through"})
        _require(isinstance(data.get("note", ""), str))
        try:
            return app_actions.decision(packet, action, seen, data.get("note"))
        except ValueError:
            raise WriteRefused(400, "invalid_request") from None
    if handin:
        _require(action in ("accept", "dismiss"))
        field = "summary" if action == "accept" else "reason"
        value = data.get(field, "")
        _require(fields <= {"action", field} and isinstance(value, str))
        return app_actions.review(handin, action, value)

    _require(fields <= {"revision", "edits", "restart"})
    revision = data.get("revision")
    _require(isinstance(revision, str) and bool(re.fullmatch(r"[0-9a-f]{64}", revision)))
    _require(isinstance(data.get("edits"), dict) and type(data.get("restart", False)) is bool)
    return "settings", {}


def change(registry: ClientStore, digest: bytes, device: str, project: str,
           packet: str | None, handin: str | None, data: dict, *, replay_only: bool = False,
           background: BackgroundTasks | None = None) -> tuple[int, dict]:
    # Macs include this optional field on both sends. A pre-replay service
    # rejects the unknown field even if it ignores the recovery header.
    _require(data.get("mini_id", registry.mini_id) == registry.mini_id)
    name, kwargs = _call(data, packet, handin)
    if data.get("device_id", device) != device:
        raise WriteRefused(401, "unauthorized")
    if project not in config.instances(include_unreadable=True):
        raise WriteRefused(404, "unknown_project")
    home = config.root() / project
    operation = "settings" if name == "settings" else ("packet." if packet else "handin.") + data["action"]
    req = WriteRequest.create(device, project, operation, {**data, "target": packet or handin})
    if name == "settings":
        from .client_settings import save

        return save(registry, digest, req, home, data, replay_only=replay_only, background=background)

    # Never hold a project writer across a harvester wait, Git or a worker wake.
    with client_timing.acquire(agents.locked(home, "harvester", wait=True)) if name == "pr_rebase" else nullcontext():
        cfg = config.load(home / "config.toml")
        if not cfg.db_path.is_file():
            raise WriteRefused(503, "project_unavailable")
        _require(inspection.client_public(data, cfg) == data)
        original = cfg.db_path.stat() if "history_id" in data else None
        with closing(Store(cfg.db_path.resolve(), initialize=False, timeout=2)) as store:
            store.conn.execute("PRAGMA synchronous=FULL")
            core = Core(store, policy=cfg.policy, project=cfg.project, instance_dir=home)
            # A receipt must remain readable even when the PR has since merged.
            # Only released Macs send a revision without the reviewed heads.
            # Keep their live confirmation outside both writers.
            plan = None
            if (name == "pr_land" and not kwargs["revision"].startswith("v2.")
                    and not replay_only and not registry.request(digest, req)):
                try:
                    with client_timing.measure("git"):
                        plan = core.pr_land_preview(app_actions.CALLER, kwargs["id"])
                except (HandleError, ValueError):
                    pass  # Record a stale confirmation unless another request won the race.
            with client_timing.acquire(store.transaction()) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != projector.INDEX_VERSION:
                    raise WriteRefused(503, "project_unavailable")
                prior = registry.request(digest, req, admit=True)
                if receipt := req.event_receipt(db):
                    return receipt
                if prior:
                    # Interrupted admission or a replaced database. Never guess
                    # that the previous project didn't commit the operation.
                    raise WriteRefused(409, "receipt_missing")
                if replay_only:
                    # A lost connection may have prevented delivery entirely.
                    # Reserve this ID even against a late original POST.
                    result = {"error": "request_not_received"}
                    req.record_event(db, 409, result)
                    return 409, result

                # A saved decision may have waited through a database swap
                # or a long harvester lock. Only check new work, never a receipt.
                if original is not None:
                    history = registry.history(project, original, store.max_seq())
                    if not os.path.samestat(original, cfg.db_path.stat()):
                        history = None
                    if history != data["history_id"] or time.time_ns() // 1_000_000 >= data["deliver_by"]:
                        result = {"error": "history_changed" if history != data["history_id"] else "delivery_expired"}
                        req.record_event(db, 409, result)
                        return 409, result

                db.execute("SAVEPOINT action")
                status, result, stack = _apply(core, cfg, name, kwargs, plan)
                if status != 200:
                    db.execute("ROLLBACK TO action")
                db.execute("RELEASE action")
                req.record_event(db, status, result)

            conflict = False
            if stack:
                # The receipt acknowledges the durable request. Subsequent
                # progress and any attention needed are in the packet snapshot.
                with suppress(Exception):
                    _, conflict = restack.finish_rebase(stack, kwargs["id"])
            if status == 200 and result["applied"]:
                agents.wake_after(core, cfg, name, kwargs, result)
    if conflict:
        launchd.kick_dispatcher(home)
    return status, result


def _command(*args, **kwargs) -> str:
    try:
        with client_timing.measure("git"):
            return dispatch.run_cmd(*args, **kwargs)
    except (dispatch.CommandError, OSError) as exc:
        # Restack can persist command diagnostics in a project event.
        raise dispatch.CommandError("Git or GitHub command failed", returncode=getattr(exc, "returncode", None)) from None


def _apply(core: Core, cfg: config.Config, name: str, kwargs: dict, plan: dict | None = None) -> tuple[int, dict, restack.Restack | None]:
    """Produce a minimal public result. Never replay titles, notes or provider diagnostics."""
    try:
        if kwargs.get("seen_through", 0) > core.store.max_seq():
            return 409, {"error": "stale_packet"}, None
        if name == "pr_rebase":
            packet = core._packet(kwargs["id"], seen_through=kwargs["seen_through"])
            stack, _ = restack.admit_rebase(cfg, core.store, core.instance_dir, packet, app_actions.CALLER.actor, _command)
            if not stack:
                return 200, {"state": "pending", "applied": False}, None
            return 200, {"state": "requested", "applied": True, "seq": core.store.max_seq()}, stack

        if name == "pr_land" and kwargs["revision"].startswith("v2."):
            raw = landing.approve_review(cfg, core, app_actions.CALLER.actor, kwargs["id"],
                                         kwargs["revision"], kwargs["seen_through"])
        elif name == "pr_land":
            if not plan:
                return 409, {"error": "stale_packet"}, None
            raw = landing.approve(core, app_actions.CALLER.actor, plan, kwargs["revision"], kwargs["seen_through"])
        else:
            raw = core.call(app_actions.CALLER, name, **kwargs)
        if name == "pr_land_cancel" and (raw["state"] != "cancelled" or raw.get("submitted")):
            state = "already submitted" if raw.get("submitted") else raw["state"]
            return 200, {"state": state, "applied": "seq" in raw}, None
        if name == "handin_accept":
            # Acceptance can also copy the submitted summary, refs and labels.
            event, = core.store.events(after=raw["seq"] - 1, through=raw["seq"])
            if inspection.client_public(event.payload, cfg) != event.payload:
                return 400, {"error": "invalid_request"}, None
            return 200, {"state": "accepted", "item_id": raw["id"], "applied": True, "seq": raw["seq"]}, None
        return 200, {"state": raw["state"], "applied": True, "seq": raw["seq"]}, None
    except PacketChanged:
        if name == "pr_land" and kwargs["revision"].startswith("v2."):
            return 409, {"error": "stale_landing"}, None
        return 409, {"error": "stale_packet"}, None
    except HandinReviewed as exc:
        return 409, {"error": "handin_reviewed", "state": exc.state, "applied": False}, None
    except (HandleError, dispatch.CommandError):
        return 400, {"error": "invalid_request"}, None
