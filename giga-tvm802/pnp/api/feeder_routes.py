"""Feeder, pick-and-place and head endpoints (see docs/phase3-design.md, section 6)."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from pnp.api.errors import status_for
from pnp.job.feeders import Feeder, FeederError, FeederStore
from pnp.job.head_ops import HeadOps, NotCalibrated, PickError
from pnp.machine.machine import MachineError
from pnp.vision.bottom import InspectError, inspect_nozzle


class FeederIn(BaseModel):
    """Body of PUT /api/feeders/{id}: the feeder fields (the id comes from the path)."""

    name: str = ""
    kind: str = "strip"
    pick: list[float] = [0.0, 0.0]
    direction: list[float] = [1.0, 0.0]
    pitch: float = 4.0
    count: int = 0
    capacity: int | None = None
    rotation: float = 0.0
    pick_depth: float = 3.0
    prick: list[float] | None = None
    tray_end: list[float] | None = None  # tray: the last part (teach it with teach/tray-end)
    tray_cols: int = 1
    tray_rows: int = 1
    needs_feed: bool = True
    enabled: bool = True
    value: str = ""
    package: str = ""
    bank: str | None = None  # None = keep the feeder's current bank and lane (loose for a new feeder)
    lane: int | None = None


class PickReq(BaseModel):
    nozzle: int
    vision: bool = True  # inspect on the up camera after picking (Feeders tab switch)


class PickAndPlaceReq(BaseModel):
    nozzle: int
    vision: bool = True  # inspect on the up camera after picking (Feeders tab switch)
    x: float | None = None  # default: current head (camera centre) X
    y: float | None = None  # default: current head (camera centre) Y
    rotation: float = 0.0
    depth: float | None = None


class PlaceReq(BaseModel):
    nozzle: int
    x: float | None = None  # default: current head (camera centre) X
    y: float | None = None  # default: current head (camera centre) Y
    rotation: float = 0.0
    depth: float | None = None


class DiscardReq(BaseModel):
    nozzle: int


class ResetReq(BaseModel):
    nozzle: int | None = None  # None = both nozzles


class InspectReq(BaseModel):
    nozzle: int


class ToolReq(BaseModel):
    """Optional body of the teach and goto routes: "camera" (the default) or a nozzle, 1 or 2."""

    tool: Any = "camera"  # validated by tool_no (anything else is a 400, not a 422)


@contextlib.contextmanager
def _mapped() -> Iterator[None]:
    """Translate feeder/head/machine errors into HTTP status codes."""
    try:
        yield
    except FeederError as exc:
        raise HTTPException(404 if "unknown" in str(exc) else 409, str(exc)) from exc
    except PickError as exc:
        raise HTTPException(422, str(exc)) from exc
    except NotCalibrated as exc:
        raise HTTPException(409, str(exc)) from exc
    except InspectError as exc:
        raise HTTPException(409, str(exc)) from exc
    except MachineError as exc:
        raise HTTPException(status_for(exc), str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def feeder_json(f: Feeder) -> dict:
    out = {fld.name: getattr(f, fld.name) for fld in dataclasses.fields(Feeder)}
    out["pick"] = list(f.pick)
    out["direction"] = list(f.direction)
    out["prick"] = list(f.prick) if f.prick is not None else None
    out["tray_end"] = list(f.tray_end) if f.tray_end is not None else None
    if f.kind == "tray":
        # The grid size for the form and the table: a tray's capacity is its cell count.
        out["tray_size"] = [f.tray_cols, f.tray_rows]
        out["capacity"] = f.tray_capacity()
    out["pick_location"] = list(f.pick_location())
    out["remaining"] = f.remaining()
    return out


def make_inspector(app: FastAPI, machine):
    """The head's inspector: measures from the "up" camera, or None when there is no up camera.

    The camera and the up calibration are read at call time (the calibration can change).
    """
    cameras = getattr(app.state, "cameras", None)
    if cameras is None or "up" not in cameras.names():
        return None

    async def inspector(nozzle: int):
        return await inspect_nozzle(machine, cameras.get("up"), app.state.calibration.A("up"),
                                    nozzle, machine.cfg.vision)

    return inspector


def add_feeder_routes(app: FastAPI, machine, feeders_path: Path) -> None:
    """Must run after add_vision_routes (uses app.state.calibration and app.state.cameras)."""
    calibration = app.state.calibration
    store = FeederStore(feeders_path)
    head = HeadOps(machine, calibration, machine.cfg.head, store, inspector=make_inspector(app, machine))
    app.state.feeders = store
    app.state.head = head

    def need_homed() -> None:
        if not machine.homed:
            raise HTTPException(409, "home the machine first")

    def idle() -> None:
        """Refuse feeder and head moves while a job runs or the head is busy."""
        runner = getattr(app.state, "runner", None)
        if runner is not None and runner.busy():
            raise HTTPException(409, "job running")
        if head.busy:
            raise HTTPException(409, f"head busy ({head.busy})")

    def head_xy() -> tuple[float, float]:
        pos = machine.position()
        return float(pos["x"]), float(pos["y"])

    def nozzle_no(n: int) -> int:
        if n not in (1, 2):
            raise HTTPException(400, "nozzle must be 1 or 2")
        return n

    def tool_no(req: ToolReq) -> int | None:
        """The nozzle a teach or goto body names (None = the down camera); anything else is a 400."""
        if req.tool == "camera":
            return None
        if type(req.tool) is int and req.tool in (1, 2):
            return req.tool
        raise HTTPException(400, 'tool must be "camera", 1 or 2')

    def taught_point(nozzle: int | None) -> tuple[float, float]:
        """The point a teach records: the down camera centre, or the world point under the nozzle."""
        x, y = head_xy()
        return (x, y) if nozzle is None else head.tool_point(nozzle, (x, y))

    def get_feeder(id: str) -> Feeder:
        with _mapped():
            return store.get(id)

    def reach(tool: int | str, W) -> None:
        """Refuse a target the head cannot reach, before anything moves (no part lost mid-way)."""
        if not machine.homed:
            return
        x, y = head.head_for(tool, W)
        lim = machine.cfg.limits
        if not (lim.x[0] <= x <= lim.x[1] and lim.y[0] <= y <= lim.y[1]):
            raise HTTPException(400, f"point ({W[0]:.2f}, {W[1]:.2f}) is out of reach: the head would go to "
                                     f"X {x:.2f} Y {y:.2f}, soft limits X {lim.x} Y {lim.y}")

    def holding() -> dict[str, str | None]:
        return {str(n): head.holding.get(n) for n in (1, 2)}

    # ------------------------------------------------------------ feeders

    @app.get("/api/feeders")
    async def list_feeders():
        return [feeder_json(f) for f in store.all()]

    @app.put("/api/feeders/{id}")
    async def put_feeder(id: str, body: FeederIn):
        idle()
        fields = body.model_dump()
        if fields["bank"] is None:
            # Editing a lane in the feeder form must not detach it from its bank.
            with contextlib.suppress(FeederError):
                old = store.get(id)
                fields["bank"], fields["lane"] = old.bank, old.lane
            if fields["bank"] is None:
                fields["bank"], fields["lane"] = "", None
        with _mapped():
            feeder = Feeder(id=id, **fields)
            store.upsert(feeder)
        return feeder_json(feeder)

    @app.delete("/api/feeders/{id}")
    async def delete_feeder(id: str):
        idle()
        with _mapped():
            store.delete(id)
        return {"ok": True}

    @app.post("/api/feeders/{id}/teach/pick")
    async def teach_pick(id: str, req: ToolReq = ToolReq()):
        """Record the pick point: the camera centre, or the point under nozzle 1 or 2 (body {"tool": ...})."""
        feeder = get_feeder(id)
        nozzle = tool_no(req)
        need_homed()
        idle()
        with _mapped():
            x, y = taught_point(nozzle)
            changes = {"pick": (x, y)}
            if feeder.kind in ("strip", "tray"):
                changes["count"] = 0
            updated = dataclasses.replace(feeder, **changes)
            store.upsert(updated)
        return feeder_json(updated)

    @app.post("/api/feeders/{id}/teach/prick")
    async def teach_prick(id: str, req: ToolReq = ToolReq()):
        feeder = get_feeder(id)
        nozzle = tool_no(req)
        need_homed()
        idle()
        with _mapped():
            x, y = taught_point(nozzle)
            updated = dataclasses.replace(feeder, prick=(x, y))
            store.upsert(updated)
        return feeder_json(updated)

    @app.post("/api/feeders/{id}/teach/tray-end")
    async def teach_tray_end(id: str, req: ToolReq = ToolReq()):
        feeder = get_feeder(id)
        nozzle = tool_no(req)
        if feeder.kind != "tray":
            raise HTTPException(409, f"feeder {id} is not a tray feeder")
        need_homed()
        idle()
        with _mapped():
            x, y = taught_point(nozzle)
            updated = dataclasses.replace(feeder, tray_end=(x, y))
            store.upsert(updated)
        return feeder_json(updated)

    @app.post("/api/feeders/{id}/goto")
    async def goto(id: str, req: ToolReq = ToolReq()):
        """Move the camera to the pick location, or (body {"tool": 1 | 2}) the nozzle over it."""
        feeder = get_feeder(id)
        nozzle = tool_no(req)
        idle()
        x, y = feeder.pick_location()
        with _mapped():
            if nozzle is not None:
                reach(nozzle, (x, y))
                x, y = head.head_for(nozzle, (x, y))
            pos = await machine.move_to(x=x, y=y)
        return {"position": pos}

    @app.post("/api/feeders/{id}/goto-prick")
    async def goto_prick(id: str):
        """Down camera over the feeder's needle (prick) point, to check where the needle goes."""
        feeder = get_feeder(id)
        idle()
        if feeder.prick is None:
            raise HTTPException(409, f"feeder {id} has no prick position")
        with _mapped():
            pos = await machine.move_to(x=float(feeder.prick[0]), y=float(feeder.prick[1]))
        return {"position": pos}

    @app.post("/api/feeders/{id}/feed")
    async def feed(id: str):
        idle()
        feeder = get_feeder(id)
        with _mapped():
            await head.feed(feeder)
        return feeder_json(feeder)

    @app.post("/api/feeders/{id}/pick")
    async def pick(id: str, req: PickReq):
        nozzle_no(req.nozzle)
        idle()
        feeder = get_feeder(id)
        with _mapped():
            reach(req.nozzle, feeder.pick_location())
            await head.pick(req.nozzle, feeder, vision=req.vision)
        return feeder_json(feeder)

    @app.post("/api/feeders/{id}/pick-and-place")
    async def pick_and_place(id: str, req: PickAndPlaceReq):
        nozzle_no(req.nozzle)
        feeder = get_feeder(id)
        need_homed()
        idle()
        cx, cy = head_xy()  # the camera crosshair, captured now, unless x/y are given
        target = (cx if req.x is None else req.x, cy if req.y is None else req.y)
        with _mapped():
            reach(req.nozzle, feeder.pick_location())
            reach(req.nozzle, target)
            await head.pick_and_place(req.nozzle, feeder, target, req.rotation, req.depth,
                                      vision=req.vision)
        return feeder_json(feeder)

    # ------------------------------------------------------------ head

    @app.get("/api/head")
    async def get_head():
        return {"busy": head.busy, "holding": holding(), "last_inspection": head.inspection_json()}

    @app.post("/api/head/inspect")
    async def inspect_part(req: InspectReq):
        nozzle_no(req.nozzle)
        need_homed()
        idle()
        if head.inspector is None:
            raise HTTPException(409, "no up camera: bottom vision needs an 'up' camera")
        if req.nozzle not in app.state.calibration.up_position:
            raise HTTPException(409, f"nozzle {req.nozzle} has no up position: calibrate the up camera first")
        with _mapped():
            result = await head.inspect(req.nozzle)
        return dataclasses.asdict(result)

    @app.post("/api/head/place")
    async def place(req: PlaceReq):
        nozzle_no(req.nozzle)
        if req.x is None or req.y is None:
            need_homed()
        idle()
        cx, cy = head_xy()
        target = (cx if req.x is None else req.x, cy if req.y is None else req.y)
        with _mapped():
            reach(req.nozzle, target)
            await head.place(req.nozzle, target, req.rotation, req.depth)
        return {"holding": holding()}

    @app.post("/api/head/reset")
    async def reset_nozzles(req: ResetReq):
        """Clear the nozzles' 'holding a part' state (vacuum off, nozzles up)."""
        if req.nozzle is not None:
            nozzle_no(req.nozzle)
        idle()
        with _mapped():
            await head.reset_nozzles((req.nozzle,) if req.nozzle else (1, 2))
        return {"holding": holding()}

    @app.post("/api/head/discard")
    async def discard(req: DiscardReq):
        nozzle_no(req.nozzle)
        idle()
        with _mapped():
            await head.discard(req.nozzle)
        return {"holding": holding()}
