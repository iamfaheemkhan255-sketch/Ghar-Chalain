"""
Office Routes — monthly fixed daily commute (Phase 1: post route, browse, subscribe with Captain approval).

Tables
  office_routes          one fixed route posted by a Captain (stops, times, days, seats, monthly price)
  office_subscriptions   a passenger's monthly seat on a route (PENDING → ACTIVE / DECLINED / CANCELLED)

Every change is broadcast as OFFICE_UPDATED so open pages refresh live.
"""
import json
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.database import db_execute, db_fetch_all, db_fetch_one, get_user_by_id
from backend.manager import manager

router = APIRouter()

LIVE_SUB = ("PENDING", "ACTIVE", "OFFERED", "EXPIRED")   # OFFERED = Captain invited a passenger from a commute request


def init_office_tables():
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_routes (
        id TEXT PRIMARY KEY,
        captain_id TEXT NOT NULL,
        captain_name TEXT,
        captain_phone TEXT,
        captain_avatar TEXT,
        vehicle TEXT,
        vehicle_type TEXT,
        city TEXT,
        title TEXT,
        stops_json TEXT,
        morning_time TEXT,
        evening_time TEXT,
        days TEXT,
        seats INTEGER DEFAULT 4,
        monthly_price INTEGER NOT NULL,
        gender TEXT DEFAULT 'MIXED',
        notes TEXT,
        status TEXT DEFAULT 'ACTIVE',
        created_at REAL
    );
    """)
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_subscriptions (
        id TEXT PRIMARY KEY,
        route_id TEXT NOT NULL,
        passenger_id TEXT NOT NULL,
        passenger_name TEXT,
        passenger_phone TEXT,
        passenger_avatar TEXT,
        stop TEXT,
        shift TEXT DEFAULT 'BOTH',
        status TEXT DEFAULT 'PENDING',
        start_date TEXT,
        created_at REAL
    );
    """)


try:
    init_office_tables()
except Exception as e:  # never block app start-up
    print(f"[office] table init failed: {e}")


# ---------------- models ----------------
class OfficeRouteCreate(BaseModel):
    captain_id: str
    title: str
    city: str = "Lahore"
    stops: List[str]
    morning_time: Optional[str] = "08:00"
    evening_time: Optional[str] = "18:00"
    days: List[str] = ["Mon", "Tue", "Wed", "Thu", "Fri"]
    vehicle_type: str = "CAR"
    seats: int = 4
    monthly_price: int
    gender: str = "MIXED"
    notes: Optional[str] = ""
    stops_geo: Optional[List[Optional[dict]]] = None   # [{lat,lng}|null] aligned with stops


class OfficeSubscribe(BaseModel):
    passenger_id: str
    stop: str
    shift: str = "BOTH"   # BOTH | MORNING | EVENING
    seats: int = 1
    amount: Optional[int] = None   # monthly total offered; None = Captain's price
    instant: bool = False          # True = accepting the Captain's price → confirmed immediately
    pickup_name: Optional[str] = None   # exact pickup picked from suggestions (may become a new stop)
    pickup_lat: Optional[float] = None
    pickup_lng: Optional[float] = None


class OfficeActor(BaseModel):
    user_id: str


# ---------------- helpers ----------------
def _route_out(r: dict, subs: List[dict]) -> dict:
    try:
        stops = json.loads(r.get("stops_json") or "[]")
    except Exception:
        stops = []
    my_subs = [_billing_view(s) for s in subs if s["route_id"] == r["id"]]
    taken = sum(int(s.get("seats") or 1) for s in my_subs if s["status"] == "ACTIVE")
    return {
        "id": r["id"], "captain_id": r["captain_id"], "captain_name": r.get("captain_name"),
        "captain_phone": r.get("captain_phone"), "captain_avatar": r.get("captain_avatar"),
        "vehicle": r.get("vehicle"), "vehicle_type": r.get("vehicle_type"), "city": r.get("city"),
        "title": r.get("title"), "stops": stops, "morning_time": r.get("morning_time"),
        "evening_time": r.get("evening_time"), "days": (r.get("days") or "").split(",") if r.get("days") else [],
        "seats": int(r.get("seats") or 0), "seats_taken": taken, "seats_left": max(0, int(r.get("seats") or 0) - taken),
        "monthly_price": int(r.get("monthly_price") or 0), "gender": r.get("gender") or "MIXED",
        "notes": r.get("notes") or "", "status": r.get("status") or "ACTIVE", "created_at": r.get("created_at"),
        "subscriptions": my_subs,
        "stops_geo": _stops_geo(r, stops)
    }


def _all_routes() -> List[dict]:
    _refresh_billing()
    routes = db_fetch_all("SELECT * FROM office_routes WHERE status = ? ORDER BY created_at DESC", ("ACTIVE",))
    subs = db_fetch_all("SELECT * FROM office_subscriptions WHERE status IN (?, ?, ?, ?)", LIVE_SUB)
    return [_route_out(r, subs) for r in routes]


def _get_route(route_id: str) -> Optional[dict]:
    _refresh_billing(route_id)
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (route_id,))
    if not r:
        return None
    subs = db_fetch_all("SELECT * FROM office_subscriptions WHERE route_id = ? AND status IN (?, ?, ?, ?)", (route_id,) + LIVE_SUB)
    return _route_out(r, subs)


async def _broadcast(event: str, route_id: str, extra: Optional[dict] = None):
    msg = {"type": "OFFICE_UPDATED", "event": event, "route_id": route_id, "route": _get_route(route_id)}
    if extra:
        msg.update(extra)
    await manager.broadcast(msg)


# ---------------- endpoints ----------------
@router.get("/api/office/routes")
def list_office_routes():
    return {"status": "success", "routes": _all_routes()}


@router.post("/api/office/routes")
async def create_office_route(req: OfficeRouteCreate):
    cap = get_user_by_id(req.captain_id)
    if not cap:
        raise HTTPException(status_code=404, detail="Captain not found")
    stops = [s.strip()[:60] for s in (req.stops or []) if s and s.strip()][:10]
    if len(stops) < 2:
        raise HTTPException(status_code=400, detail="Add at least 2 stops (pickup area and office)")
    if not req.title or not req.title.strip():
        raise HTTPException(status_code=400, detail="Route title is required")
    if req.monthly_price <= 0:
        raise HTTPException(status_code=400, detail="Monthly price must be more than 0")
    seats = max(1, min(int(req.seats or 4), 20))
    days = [d for d in (req.days or []) if d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")]
    if not days:
        raise HTTPException(status_code=400, detail="Pick at least one day")
    gender = req.gender if req.gender in ("MIXED", "LADIES", "MEN") else "MIXED"
    rid = f"OFF-{uuid.uuid4().hex[:6].upper()}"
    db_execute("""
    INSERT INTO office_routes (id, captain_id, captain_name, captain_phone, captain_avatar, vehicle, vehicle_type, city, title,
        stops_json, morning_time, evening_time, days, seats, monthly_price, gender, notes, status, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (rid, cap["id"], cap.get("name"), cap.get("phone"), cap.get("avatar"), cap.get("vehicle"),
          (req.vehicle_type or "CAR")[:10], (req.city or "Lahore")[:40], req.title.strip()[:80], json.dumps(stops),
          (req.morning_time or "")[:5], (req.evening_time or "")[:5], ",".join(days), seats, int(req.monthly_price),
          gender, (req.notes or "").strip()[:200], "ACTIVE", time.time()))
    if req.stops_geo:
        geo = [(g if isinstance(g, dict) and "lat" in g and "lng" in g else None) for g in req.stops_geo][:len(stops)]
        geo += [None] * (len(stops) - len(geo))
        db_execute("UPDATE office_routes SET stops_geo_json = ? WHERE id = ?", (json.dumps(geo), rid))
    await _broadcast("ROUTE_CREATED", rid)
    return {"status": "success", "route": _get_route(rid)}


@router.post("/api/office/routes/{route_id}/close")
async def close_office_route(route_id: str, req: OfficeActor):
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (route_id,))
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    if r["captain_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the Captain can close this route")
    db_execute("UPDATE office_routes SET status = ? WHERE id = ?", ("CLOSED", route_id))
    db_execute("UPDATE office_subscriptions SET status = ? WHERE route_id = ? AND status IN (?, ?, ?, ?)", ("CANCELLED", route_id) + LIVE_SUB)
    await manager.broadcast({"type": "OFFICE_UPDATED", "event": "ROUTE_CLOSED", "route_id": route_id, "route": None})
    return {"status": "success"}


@router.post("/api/office/routes/{route_id}/subscribe")
async def subscribe_office_route(route_id: str, req: OfficeSubscribe):
    route = _get_route(route_id)
    if not route or route["status"] != "ACTIVE":
        raise HTTPException(status_code=404, detail="Route not found")
    pas = get_user_by_id(req.passenger_id)
    if not pas:
        raise HTTPException(status_code=404, detail="Passenger not found")
    if any(s["passenger_id"] == pas["id"] for s in route["subscriptions"]):
        raise HTTPException(status_code=400, detail="You already have a request or seat on this route")
    seats = max(1, min(int(req.seats or 1), 4))
    if route["seats_left"] < seats:
        raise HTTPException(status_code=400, detail=f"Only {route['seats_left']} seat(s) left on this route")
    stop = (req.stop or "").strip()
    custom = bool(req.pickup_name and req.pickup_lat is not None and req.pickup_lng is not None)
    if custom:
        stop = req.pickup_name.strip()[:80]   # exact doorstep pickup — inserted as a stop when the seat is confirmed
    elif stop not in route["stops"]:
        raise HTTPException(status_code=400, detail="Pick one of the route's stops")
    shift = req.shift if req.shift in ("BOTH", "MORNING", "EVENING") else "BOTH"
    asking = route["monthly_price"] * seats
    amount = int(req.amount) if req.amount else asking
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Enter a valid monthly offer")
    # Same rule as Intercity: accepting the Captain's own price books instantly; a lower counter-bid waits for approval
    status = "ACTIVE" if (req.instant and amount >= asking) else "PENDING"
    sid = f"SUB-{uuid.uuid4().hex[:8].upper()}"
    db_execute("""
    INSERT INTO office_subscriptions (id, route_id, passenger_id, passenger_name, passenger_phone, passenger_avatar, stop, shift, status, start_date, created_at, amount, seats)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (sid, route_id, pas["id"], pas.get("name"), pas.get("phone"), pas.get("avatar"), stop, shift, status,
          time.strftime("%Y-%m-%d"), time.time(), amount, seats))
    if custom:
        db_execute("UPDATE office_subscriptions SET pickup_lat = ?, pickup_lng = ? WHERE id = ?", (float(req.pickup_lat), float(req.pickup_lng), sid))
    change = None
    if status == "ACTIVE":
        db_execute("UPDATE office_requests SET status = ? WHERE passenger_id = ? AND status = ?", ("MATCHED", pas["id"], "OPEN"))
        change = _apply_pickup(sid)
    await _broadcast("SUB_ACTIVE" if status == "ACTIVE" else "SUB_REQUESTED", route_id, {"route_change": change, "subscription_id": sid, "passenger_id": pas["id"], "passenger_name": pas.get("name"), "captain_id": route["captain_id"], "amount": amount, "seats": seats, "instant": status == "ACTIVE"})
    return {"status": "success", "route": _get_route(route_id)}


@router.post("/api/office/subscriptions/{sub_id}/{action}")
async def update_office_subscription(sub_id: str, action: str, req: OfficeActor):
    s = db_fetch_one("SELECT * FROM office_subscriptions WHERE id = ?", (sub_id,))
    if not s:
        raise HTTPException(status_code=404, detail="Subscription not found")
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (s["route_id"],))
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    if action in ("accept", "decline") and s["status"] == "OFFERED":
        # Captain invited this passenger from their commute request → the passenger decides
        if s["passenger_id"] != req.user_id:
            raise HTTPException(status_code=403, detail="Only the passenger can answer this offer")
        if action == "accept":
            route = _get_route(r["id"])
            if route and route["seats_left"] <= 0:
                raise HTTPException(status_code=400, detail="Sorry, this route just filled up")
            new_status = "ACTIVE"
            db_execute("UPDATE office_requests SET status = ? WHERE passenger_id = ? AND status = ?", ("MATCHED", s["passenger_id"], "OPEN"))
        else:
            new_status = "DECLINED"
    elif action in ("accept", "decline"):
        if r["captain_id"] != req.user_id:
            raise HTTPException(status_code=403, detail="Only the Captain can do this")
        if s["status"] != "PENDING":
            raise HTTPException(status_code=400, detail=f"Request is already {s['status'].lower()}")
        if action == "accept":
            route = _get_route(r["id"])
            if route and route["seats_left"] <= 0:
                raise HTTPException(status_code=400, detail="No seats left on this route")
            new_status = "ACTIVE"
        else:
            new_status = "DECLINED"
    elif action == "cancel":
        if s["passenger_id"] != req.user_id and r["captain_id"] != req.user_id:
            raise HTTPException(status_code=403, detail="Not allowed")
        if s["status"] not in LIVE_SUB:
            raise HTTPException(status_code=400, detail="Subscription is not active")
        new_status = "CANCELLED"
    else:
        raise HTTPException(status_code=400, detail="Unknown action")
    db_execute("UPDATE office_subscriptions SET status = ? WHERE id = ?", (new_status, sub_id))
    change = _apply_pickup(sub_id) if new_status == "ACTIVE" else None   # exact pickup → new stop
    if new_status == "ACTIVE":   # seat confirmed → the passenger's open commute request is fulfilled
        db_execute("UPDATE office_requests SET status = ? WHERE passenger_id = ? AND status = ?", ("MATCHED", s["passenger_id"], "OPEN"))
        await _broadcast_requests("REQUEST_MATCHED")
    await _broadcast(f"SUB_{new_status}", r["id"], {
        "route_change": change,
        "subscription_id": sub_id, "passenger_id": s["passenger_id"], "passenger_name": s.get("passenger_name"),
        "captain_id": r["captain_id"], "by": req.user_id
    })
    return {"status": "success", "route": _get_route(r["id"])}


# ================= COMMUTE REQUESTS (passenger says what they need; Captains offer a seat) =================
def init_office_requests_table():
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_requests (
        id TEXT PRIMARY KEY,
        passenger_id TEXT NOT NULL,
        passenger_name TEXT,
        passenger_phone TEXT,
        passenger_avatar TEXT,
        city TEXT,
        home TEXT,
        office TEXT,
        morning_time TEXT,
        evening_time TEXT,
        days TEXT,
        budget INTEGER,
        status TEXT DEFAULT 'OPEN',
        created_at REAL
    );
    """)


try:
    init_office_requests_table()
except Exception as e:
    print(f"[office] requests table init failed: {e}")


class OfficeRequestCreate(BaseModel):
    passenger_id: str
    city: str = "Lahore"
    home: str
    office: str
    morning_time: Optional[str] = "08:00"
    evening_time: Optional[str] = "18:00"
    days: List[str] = ["Mon", "Tue", "Wed", "Thu", "Fri"]
    budget: Optional[int] = None
    seats: int = 1
    offer: Optional[int] = None   # monthly offer (Phase A bidding); stored in budget
    home_lat: Optional[float] = None   # exact home point from place suggestions
    home_lng: Optional[float] = None


class OfficeOffer(BaseModel):
    captain_id: str
    route_id: str
    stop: str


def _request_out(q: dict) -> dict:
    return {
        "id": q["id"], "passenger_id": q["passenger_id"], "passenger_name": q.get("passenger_name"),
        "passenger_avatar": q.get("passenger_avatar"), "city": q.get("city"), "home": q.get("home"),
        "office": q.get("office"), "morning_time": q.get("morning_time"), "evening_time": q.get("evening_time"),
        "days": (q.get("days") or "").split(",") if q.get("days") else [], "budget": q.get("budget"),
        "offer": q.get("budget"), "seats": int(q.get("seats") or 1), "passenger_phone": q.get("passenger_phone"),
        "home_lat": q.get("home_lat"), "home_lng": q.get("home_lng"),
        "bids": _bids_for(q["id"]),
        "status": q.get("status"), "created_at": q.get("created_at")
    }


def _open_requests() -> List[dict]:
    return [_request_out(q) for q in db_fetch_all("SELECT * FROM office_requests WHERE status = ? ORDER BY created_at DESC", ("OPEN",))]


async def _broadcast_requests(event: str, extra: Optional[dict] = None):
    msg = {"type": "OFFICE_REQUESTS_UPDATED", "event": event, "requests": _open_requests()}
    if extra:
        msg.update(extra)
    await manager.broadcast(msg)


@router.get("/api/office/requests")
def list_office_requests():
    return {"status": "success", "requests": _open_requests()}


@router.post("/api/office/requests")
async def create_office_request(req: OfficeRequestCreate):
    pas = get_user_by_id(req.passenger_id)
    if not pas:
        raise HTTPException(status_code=404, detail="Passenger not found")
    home = (req.home or "").strip()[:60]
    office = (req.office or "").strip()[:60]
    if not home or not office:
        raise HTTPException(status_code=400, detail="Enter your home area and office area")
    days = [d for d in (req.days or []) if d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")] or ["Mon", "Tue", "Wed", "Thu", "Fri"]
    # One open request per passenger — a new one replaces the old
    db_execute("UPDATE office_requests SET status = ? WHERE passenger_id = ? AND status = ?", ("CLOSED", pas["id"], "OPEN"))
    qid = f"REQ-{uuid.uuid4().hex[:6].upper()}"
    db_execute("""
    INSERT INTO office_requests (id, passenger_id, passenger_name, passenger_phone, passenger_avatar, city, home, office,
        morning_time, evening_time, days, budget, status, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (qid, pas["id"], pas.get("name"), pas.get("phone"), pas.get("avatar"), (req.city or "Lahore")[:40], home, office,
          (req.morning_time or "")[:5], (req.evening_time or "")[:5], ",".join(days),
          int(req.offer or req.budget) if (req.offer or req.budget) else None, "OPEN", time.time()))
    db_execute("UPDATE office_requests SET seats = ? WHERE id = ?", (max(1, min(int(req.seats or 1), 4)), qid))
    if req.home_lat is not None and req.home_lng is not None:
        db_execute("UPDATE office_requests SET home_lat = ?, home_lng = ? WHERE id = ?", (float(req.home_lat), float(req.home_lng), qid))
    await _broadcast_requests("REQUEST_CREATED", {"request_id": qid, "passenger_name": pas.get("name"), "city": req.city})
    return {"status": "success", "request_id": qid, "requests": _open_requests()}


@router.post("/api/office/requests/{request_id}/close")
async def close_office_request(request_id: str, req: OfficeActor):
    q = db_fetch_one("SELECT * FROM office_requests WHERE id = ?", (request_id,))
    if not q:
        raise HTTPException(status_code=404, detail="Request not found")
    if q["passenger_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Not allowed")
    db_execute("UPDATE office_requests SET status = ? WHERE id = ?", ("CLOSED", request_id))
    await _broadcast_requests("REQUEST_CLOSED", {"request_id": request_id})
    return {"status": "success"}


@router.post("/api/office/requests/{request_id}/offer")
async def offer_office_seat(request_id: str, req: OfficeOffer):
    """Captain invites a passenger (from their commute request) to one of the Captain's routes."""
    q = db_fetch_one("SELECT * FROM office_requests WHERE id = ?", (request_id,))
    if not q or q.get("status") != "OPEN":
        raise HTTPException(status_code=404, detail="This commute request is no longer open")
    route = _get_route(req.route_id)
    if not route or route["status"] != "ACTIVE":
        raise HTTPException(status_code=404, detail="Route not found")
    if route["captain_id"] != req.captain_id:
        raise HTTPException(status_code=403, detail="You can only offer seats on your own routes")
    if route["seats_left"] <= 0:
        raise HTTPException(status_code=400, detail="This route is full")
    if any(s["passenger_id"] == q["passenger_id"] for s in route["subscriptions"]):
        raise HTTPException(status_code=400, detail="This passenger already has a request or seat on this route")
    if req.stop not in route["stops"]:
        raise HTTPException(status_code=400, detail="Pick one of the route's stops")
    sid = f"SUB-{uuid.uuid4().hex[:8].upper()}"
    db_execute("""
    INSERT INTO office_subscriptions (id, route_id, passenger_id, passenger_name, passenger_phone, passenger_avatar, stop, shift, status, start_date, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (sid, route["id"], q["passenger_id"], q.get("passenger_name"), q.get("passenger_phone"), q.get("passenger_avatar"),
          req.stop, "BOTH", "OFFERED", time.strftime("%Y-%m-%d"), time.time()))
    await _broadcast("SUB_OFFERED", route["id"], {"subscription_id": sid, "passenger_id": q["passenger_id"],
                                                 "captain_id": route["captain_id"], "captain_name": route.get("captain_name")})
    return {"status": "success", "route": _get_route(route["id"])}


# ================= PHASE A: BIDDING (same model as Intercity, monthly) =================
# Passenger commute request carries a monthly offer + seats; Captains counter-bid with one of their routes.
OFFICE_BID_TTL = 24 * 3600   # monthly decision → bids stay open for 24 h


def _office_migrations():
    for stmt in (
        "ALTER TABLE office_subscriptions ADD COLUMN amount INTEGER",
        "ALTER TABLE office_subscriptions ADD COLUMN seats INTEGER DEFAULT 1",
        "ALTER TABLE office_requests ADD COLUMN seats INTEGER DEFAULT 1",
    ):
        try:
            db_execute(stmt)
        except Exception:
            pass   # column already exists
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_bids (
        id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        captain_id TEXT NOT NULL,
        captain_name TEXT,
        captain_phone TEXT,
        captain_avatar TEXT,
        vehicle TEXT,
        route_id TEXT,
        stop TEXT,
        pickup_time TEXT,
        amount INTEGER NOT NULL,
        status TEXT DEFAULT 'PENDING',
        created_at REAL
    );
    """)


try:
    _office_migrations()
except Exception as e:
    print(f"[office] migrations failed: {e}")


class OfficeBidCreate(BaseModel):
    captain_id: str
    route_id: str
    stop: str
    amount: int


def _bids_for(request_id: str) -> List[dict]:
    now = time.time()
    rows = db_fetch_all("SELECT * FROM office_bids WHERE request_id = ? AND status = ? ORDER BY created_at DESC", (request_id, "PENDING"))
    return [b for b in rows if now - float(b.get("created_at") or now) < OFFICE_BID_TTL]


@router.post("/api/office/requests/{request_id}/bid")
async def bid_office_request(request_id: str, req: OfficeBidCreate):
    """Captain counter-bids (or accepts the passenger's offer) on a commute request using one of their routes."""
    q = db_fetch_one("SELECT * FROM office_requests WHERE id = ?", (request_id,))
    if not q or q.get("status") != "OPEN":
        raise HTTPException(status_code=404, detail="This commute request is no longer open")
    route = _get_route(req.route_id)
    if not route or route["status"] != "ACTIVE" or route["captain_id"] != req.captain_id:
        raise HTTPException(status_code=403, detail="Pick one of your own active office routes")
    seats = int(q.get("seats") or 1)
    if route["seats_left"] < seats:
        raise HTTPException(status_code=400, detail=f"Your route has only {route['seats_left']} seat(s) left")
    # "__HOME__" = pick the passenger up at their exact home point (becomes a new stop when accepted)
    if req.stop == "__HOME__":
        if q.get("home_lat") is None or q.get("home_lng") is None:
            raise HTTPException(status_code=400, detail="This passenger did not share an exact home point")
        req.stop = (q.get("home") or "Home")[:80]
    elif req.stop not in route["stops"]:
        raise HTTPException(status_code=400, detail="Pick one of the route's stops")
    if int(req.amount or 0) <= 0:
        raise HTTPException(status_code=400, detail="Enter a valid monthly price")
    cap = get_user_by_id(req.captain_id) or {}
    # One live bid per Captain per request — a new one replaces the old
    db_execute("UPDATE office_bids SET status = ? WHERE request_id = ? AND captain_id = ? AND status = ?", ("REPLACED", request_id, req.captain_id, "PENDING"))
    bid_id = f"OBID-{uuid.uuid4().hex[:8].upper()}"
    db_execute("""
    INSERT INTO office_bids (id, request_id, captain_id, captain_name, captain_phone, captain_avatar, vehicle, route_id, stop, pickup_time, amount, status, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (bid_id, request_id, req.captain_id, cap.get("name"), cap.get("phone"), cap.get("avatar"), cap.get("vehicle"),
          route["id"], req.stop, route.get("morning_time"), int(req.amount), "PENDING", time.time()))
    await _broadcast_requests("BID_CREATED", {"request_id": request_id, "passenger_id": q["passenger_id"],
                                              "captain_name": cap.get("name"), "amount": int(req.amount)})
    return {"status": "success", "requests": _open_requests()}


@router.post("/api/office/bids/{bid_id}/{action}")
async def answer_office_bid(bid_id: str, action: str, req: OfficeActor):
    """Passenger accepts / declines a Captain's bid; Captain can withdraw (cancel) their own bid."""
    b = db_fetch_one("SELECT * FROM office_bids WHERE id = ?", (bid_id,))
    if not b or b.get("status") != "PENDING":
        raise HTTPException(status_code=404, detail="This offer is no longer available")
    q = db_fetch_one("SELECT * FROM office_requests WHERE id = ?", (b["request_id"],))
    if not q:
        raise HTTPException(status_code=404, detail="Request not found")
    if action == "cancel":
        if b["captain_id"] != req.user_id:
            raise HTTPException(status_code=403, detail="Not allowed")
        db_execute("UPDATE office_bids SET status = ? WHERE id = ?", ("WITHDRAWN", bid_id))
        await _broadcast_requests("BID_WITHDRAWN", {"request_id": q["id"]})
        return {"status": "success"}
    if q["passenger_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the passenger can answer this offer")
    if action == "decline":
        db_execute("UPDATE office_bids SET status = ? WHERE id = ?", ("DECLINED", bid_id))
        await _broadcast_requests("BID_DECLINED", {"request_id": q["id"], "captain_id": b["captain_id"]})
        return {"status": "success"}
    if action != "accept":
        raise HTTPException(status_code=400, detail="Unknown action")
    route = _get_route(b["route_id"])
    seats = int(q.get("seats") or 1)
    if not route or route["status"] != "ACTIVE":
        raise HTTPException(status_code=404, detail="That route is no longer available")
    if route["seats_left"] < seats:
        raise HTTPException(status_code=400, detail="Sorry, that route just filled up")
    if any(s["passenger_id"] == q["passenger_id"] and s["status"] == "ACTIVE" for s in route["subscriptions"]):
        raise HTTPException(status_code=400, detail="You already have a seat on this route")
    sid = f"SUB-{uuid.uuid4().hex[:8].upper()}"
    db_execute("""
    INSERT INTO office_subscriptions (id, route_id, passenger_id, passenger_name, passenger_phone, passenger_avatar, stop, shift, status, start_date, created_at, amount, seats)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (sid, route["id"], q["passenger_id"], q.get("passenger_name"), q.get("passenger_phone"), q.get("passenger_avatar"),
          b.get("stop"), "BOTH", "ACTIVE", time.strftime("%Y-%m-%d"), time.time(), int(b["amount"]), seats))
    db_execute("UPDATE office_bids SET status = ? WHERE id = ?", ("ACCEPTED", bid_id))
    db_execute("UPDATE office_bids SET status = ? WHERE request_id = ? AND status = ?", ("DECLINED", q["id"], "PENDING"))
    db_execute("UPDATE office_requests SET status = ? WHERE id = ?", ("MATCHED", q["id"]))
    change = None
    if b.get("stop") not in route["stops"] and q.get("home_lat") is not None and q.get("home_lng") is not None:
        db_execute("UPDATE office_subscriptions SET pickup_lat = ?, pickup_lng = ? WHERE id = ?", (float(q["home_lat"]), float(q["home_lng"]), sid))
        change = _apply_pickup(sid)   # home pickup → new stop on the route
    await _broadcast("SUB_ACTIVE", route["id"], {"subscription_id": sid, "passenger_id": q["passenger_id"],
                                                "passenger_name": q.get("passenger_name"), "captain_id": route["captain_id"],
                                                "amount": int(b["amount"]), "via_bid": True, "route_change": change})
    await _broadcast_requests("REQUEST_MATCHED", {"request_id": q["id"]})
    return {"status": "success", "route": _get_route(route["id"])}


# ================= PHASE B: DAILY RIDE (attendance, pickup list, trip stages) =================
# One row per rider per day per shift; one trip row per route per day per shift.
SHIFTS = ("MORNING", "EVENING")
STAGES = ("WAITING", "ARRIVED", "ONBOARD", "DROPPED", "NO_SHOW")
WEEKDAY = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _init_daily_tables():
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_daily (
        id TEXT PRIMARY KEY,
        route_id TEXT NOT NULL,
        day TEXT NOT NULL,
        shift TEXT NOT NULL,
        sub_id TEXT NOT NULL,
        passenger_id TEXT,
        attendance TEXT DEFAULT 'COMING',
        stage TEXT DEFAULT 'WAITING',
        updated_at REAL
    );
    """)
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_trips (
        id TEXT PRIMARY KEY,
        route_id TEXT NOT NULL,
        day TEXT NOT NULL,
        shift TEXT NOT NULL,
        status TEXT DEFAULT 'NOT_STARTED',
        started_at REAL,
        completed_at REAL
    );
    """)


try:
    _init_daily_tables()
except Exception as e:
    print(f"[office] daily tables init failed: {e}")


class OfficeAttendance(BaseModel):
    user_id: str
    route_id: str
    sub_id: str
    day: str              # YYYY-MM-DD (passenger's local date)
    shift: str            # MORNING | EVENING | BOTH
    attendance: str       # COMING | SKIP


class OfficeStage(BaseModel):
    user_id: str          # Captain
    route_id: str
    day: str
    shift: str
    action: str           # START | ARRIVED | ONBOARD | NO_SHOW | COMPLETE
    sub_id: Optional[str] = None


def _runs_on(route: dict, day: str) -> bool:
    try:
        wd = WEEKDAY[time.strptime(day, "%Y-%m-%d").tm_wday]
    except Exception:
        return True
    return wd in (route.get("days") or [])


def _daily_payload(route_id: str, day: str, shift: str) -> dict:
    route = _get_route(route_id)
    if not route:
        return {"route_id": route_id, "day": day, "shift": shift, "riders": [], "trip_status": "NOT_STARTED", "runs_today": False}
    trip = db_fetch_one("SELECT * FROM office_trips WHERE id = ?", (f"{route_id}|{day}|{shift}",)) or {}
    rows = {r["sub_id"]: r for r in db_fetch_all("SELECT * FROM office_daily WHERE route_id = ? AND day = ? AND shift = ?", (route_id, day, shift))}
    riders = []
    for s in route["subscriptions"]:
        if s["status"] != "ACTIVE" or s.get("shift") not in ("BOTH", shift):
            continue
        d = rows.get(s["id"], {})
        riders.append({
            "sub_id": s["id"], "passenger_id": s["passenger_id"], "passenger_name": s.get("passenger_name"),
            "passenger_avatar": s.get("passenger_avatar"), "passenger_phone": s.get("passenger_phone"),
            "stop": s.get("stop"), "seats": int(s.get("seats") or 1),
            "attendance": d.get("attendance") or "COMING", "stage": d.get("stage") or "WAITING"
        })
    stops = route["stops"]
    # Morning: pick up in stop order. Evening: start at the office, drop in reverse order.
    riders.sort(key=lambda x: stops.index(x["stop"]) if x["stop"] in stops else 99, reverse=(shift == "EVENING"))
    return {"route_id": route_id, "day": day, "shift": shift, "riders": riders, "runs_today": _runs_on(route, day),
            "trip_status": trip.get("status") or "NOT_STARTED", "started_at": trip.get("started_at"),
            "time": route["morning_time"] if shift == "MORNING" else route["evening_time"]}


def _upsert_daily(route_id: str, day: str, shift: str, sub: dict, **fields):
    rid = f"{route_id}|{day}|{shift}|{sub['id']}"
    existing = db_fetch_one("SELECT * FROM office_daily WHERE id = ?", (rid,))
    if existing:
        sets = ", ".join(f"{k} = ?" for k in fields)
        db_execute(f"UPDATE office_daily SET {sets}, updated_at = ? WHERE id = ?", tuple(fields.values()) + (time.time(), rid))
    else:
        db_execute("""
        INSERT INTO office_daily (id, route_id, day, shift, sub_id, passenger_id, attendance, stage, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (rid, route_id, day, shift, sub["id"], sub.get("passenger_id"),
              fields.get("attendance", "COMING"), fields.get("stage", "WAITING"), time.time()))


async def _broadcast_daily(route_id: str, day: str, shift: str, event: str, extra: Optional[dict] = None):
    msg = {"type": "OFFICE_DAILY_UPDATED", "event": event, "route_id": route_id, "day": day, "shift": shift,
           "daily": _daily_payload(route_id, day, shift)}
    if extra:
        msg.update(extra)
    await manager.broadcast(msg)


@router.get("/api/office/daily/{route_id}")
def get_office_daily(route_id: str, day: str, shift: str = "MORNING"):
    shift = shift if shift in SHIFTS else "MORNING"
    return {"status": "success", "daily": _daily_payload(route_id, day, shift)}


@router.post("/api/office/daily/attendance")
async def set_office_attendance(req: OfficeAttendance):
    s = db_fetch_one("SELECT * FROM office_subscriptions WHERE id = ?", (req.sub_id,))
    if not s or s["route_id"] != req.route_id or s["status"] != "ACTIVE":
        raise HTTPException(status_code=404, detail="Seat not found")
    if s["passenger_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the rider can change attendance")
    att = "SKIP" if req.attendance == "SKIP" else "COMING"
    shifts = SHIFTS if req.shift == "BOTH" else ((req.shift,) if req.shift in SHIFTS else ())
    for sh in shifts:
        trip = db_fetch_one("SELECT status FROM office_trips WHERE id = ?", (f"{req.route_id}|{req.day}|{sh}",))
        if trip and trip.get("status") in ("STARTED", "COMPLETED") and req.shift != "BOTH":
            raise HTTPException(status_code=400, detail="This ride has already started")
        _upsert_daily(req.route_id, req.day, sh, s, attendance=att)
        await _broadcast_daily(req.route_id, req.day, sh, "ATTENDANCE", {
            "passenger_id": s["passenger_id"], "passenger_name": s.get("passenger_name"), "attendance": att,
            "captain_id": (db_fetch_one("SELECT captain_id FROM office_routes WHERE id = ?", (req.route_id,)) or {}).get("captain_id")})
    return {"status": "success"}


@router.post("/api/office/daily/stage")
async def set_office_stage(req: OfficeStage):
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (req.route_id,))
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    if r["captain_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the Captain can update the trip")
    shift = req.shift if req.shift in SHIFTS else "MORNING"
    tid = f"{req.route_id}|{req.day}|{shift}"
    action = (req.action or "").upper()
    extra = {"captain_id": r["captain_id"], "captain_name": r.get("captain_name")}
    if action in ("START", "COMPLETE"):
        trip = db_fetch_one("SELECT * FROM office_trips WHERE id = ?", (tid,))
        status = "STARTED" if action == "START" else "COMPLETED"
        if trip:
            col = "started_at" if action == "START" else "completed_at"
            db_execute(f"UPDATE office_trips SET status = ?, {col} = ? WHERE id = ?", (status, time.time(), tid))
        else:
            db_execute("INSERT INTO office_trips (id, route_id, day, shift, status, started_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (tid, req.route_id, req.day, shift, status, time.time() if action == "START" else None,
                        time.time() if action == "COMPLETE" else None))
        if action == "COMPLETE":
            # Everyone on board is dropped off
            for d in db_fetch_all("SELECT * FROM office_daily WHERE route_id = ? AND day = ? AND shift = ? AND stage = ?", (req.route_id, req.day, shift, "ONBOARD")):
                db_execute("UPDATE office_daily SET stage = ?, updated_at = ? WHERE id = ?", ("DROPPED", time.time(), d["id"]))
        await _broadcast_daily(req.route_id, req.day, shift, "TRIP_" + status, extra)
        return {"status": "success", "daily": _daily_payload(req.route_id, req.day, shift)}
    if action not in ("ARRIVED", "ONBOARD", "NO_SHOW", "WAITING"):
        raise HTTPException(status_code=400, detail="Unknown action")
    s = db_fetch_one("SELECT * FROM office_subscriptions WHERE id = ?", (req.sub_id or "",))
    if not s or s["route_id"] != req.route_id:
        raise HTTPException(status_code=404, detail="Rider not found")
    _upsert_daily(req.route_id, req.day, shift, s, stage=action)
    extra.update({"passenger_id": s["passenger_id"], "passenger_name": s.get("passenger_name"), "stage": action, "stop": s.get("stop")})
    await _broadcast_daily(req.route_id, req.day, shift, "STAGE_" + action, extra)
    return {"status": "success", "daily": _daily_payload(req.route_id, req.day, shift)}


# ================= PHASE C: MONTHLY BILLING, RENEWALS & PAYMENTS =================
# Each ACTIVE seat has a 30-day period. Auto-renew (default on) rolls it forward; the Captain marks
# each period as paid (cash / bank / Easypaisa / JazzCash). Payments are recorded for history.
from datetime import date as _date, timedelta as _timedelta

PERIOD_DAYS = 30
PAY_METHODS = ("CASH", "BANK", "EASYPAISA", "JAZZCASH")


def _billing_migrations():
    for stmt in (
        "ALTER TABLE office_subscriptions ADD COLUMN period_start TEXT",
        "ALTER TABLE office_subscriptions ADD COLUMN period_end TEXT",
        "ALTER TABLE office_subscriptions ADD COLUMN payment_status TEXT",
        "ALTER TABLE office_subscriptions ADD COLUMN auto_renew INTEGER DEFAULT 1",
        "ALTER TABLE office_subscriptions ADD COLUMN paid_at REAL",
    ):
        try:
            db_execute(stmt)
        except Exception:
            pass
    db_execute("""
    CREATE TABLE IF NOT EXISTS office_payments (
        id TEXT PRIMARY KEY,
        sub_id TEXT NOT NULL,
        route_id TEXT,
        passenger_id TEXT,
        passenger_name TEXT,
        amount INTEGER,
        period_start TEXT,
        period_end TEXT,
        method TEXT,
        note TEXT,
        marked_by TEXT,
        created_at REAL
    );
    """)


try:
    _billing_migrations()
except Exception as e:
    print(f"[office] billing migrations failed: {e}")


def _d(s: Optional[str]) -> Optional[_date]:
    try:
        return _date.fromisoformat(str(s)[:10]) if s else None
    except Exception:
        return None


def _refresh_billing(route_id: Optional[str] = None):
    """Give every ACTIVE seat a billing period and roll periods forward when they end."""
    today = _date.today()
    if route_id:
        subs = db_fetch_all("SELECT * FROM office_subscriptions WHERE route_id = ? AND status = ?", (route_id, "ACTIVE"))
    else:
        subs = db_fetch_all("SELECT * FROM office_subscriptions WHERE status = ?", ("ACTIVE",))
    for s in subs:
        start, end = _d(s.get("period_start")), _d(s.get("period_end"))
        status = s.get("payment_status") or "DUE"
        changed = False
        if not start or not end:
            start = _d(s.get("start_date")) or today
            end = start + _timedelta(days=PERIOD_DAYS)
            changed = True
        new_status_sub = "ACTIVE"
        while today >= end:
            if int(s.get("auto_renew") if s.get("auto_renew") is not None else 1):
                status = "OVERDUE" if status in ("DUE", "OVERDUE") else "DUE"
                start, end = end, end + _timedelta(days=PERIOD_DAYS)
                changed = True
            else:
                new_status_sub = "EXPIRED"
                changed = True
                break
        if changed:
            db_execute("UPDATE office_subscriptions SET period_start = ?, period_end = ?, payment_status = ?, status = ? WHERE id = ?",
                       (start.isoformat(), end.isoformat(), status, new_status_sub, s["id"]))


def _billing_view(s: dict) -> dict:
    out = dict(s)
    end = _d(s.get("period_end"))
    out["days_left"] = (end - _date.today()).days if end else None
    out["payment_status"] = s.get("payment_status") or ("DUE" if s.get("status") == "ACTIVE" else None)
    out["auto_renew"] = int(s.get("auto_renew") if s.get("auto_renew") is not None else 1)
    return out


class OfficePay(BaseModel):
    user_id: str
    method: str = "CASH"
    amount: Optional[int] = None
    note: Optional[str] = ""


class OfficeToggle(BaseModel):
    user_id: str
    on: bool = True


def _sub_and_route(sub_id: str):
    s = db_fetch_one("SELECT * FROM office_subscriptions WHERE id = ?", (sub_id,))
    if not s:
        raise HTTPException(status_code=404, detail="Seat not found")
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (s["route_id"],))
    if not r:
        raise HTTPException(status_code=404, detail="Route not found")
    return s, r


@router.post("/api/office/subscriptions/{sub_id}/pay")
async def mark_office_paid(sub_id: str, req: OfficePay):
    """Captain marks the current month as paid (cash / bank / Easypaisa / JazzCash)."""
    _refresh_billing()
    s, r = _sub_and_route(sub_id)
    if r["captain_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the Captain can mark payments")
    if s["status"] != "ACTIVE":
        raise HTTPException(status_code=400, detail="This seat is not active")
    method = req.method if req.method in PAY_METHODS else "CASH"
    amount = int(req.amount or s.get("amount") or r.get("monthly_price") or 0)
    db_execute("""
    INSERT INTO office_payments (id, sub_id, route_id, passenger_id, passenger_name, amount, period_start, period_end, method, note, marked_by, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (f"PAY-{uuid.uuid4().hex[:8].upper()}", sub_id, r["id"], s["passenger_id"], s.get("passenger_name"), amount,
          s.get("period_start"), s.get("period_end"), method, (req.note or "")[:120], req.user_id, time.time()))
    db_execute("UPDATE office_subscriptions SET payment_status = ?, paid_at = ? WHERE id = ?", ("PAID", time.time(), sub_id))
    await _broadcast("PAYMENT_MARKED", r["id"], {"subscription_id": sub_id, "passenger_id": s["passenger_id"],
                                                "passenger_name": s.get("passenger_name"), "captain_id": r["captain_id"],
                                                "amount": amount, "method": method})
    return {"status": "success", "route": _get_route(r["id"])}


@router.post("/api/office/subscriptions/{sub_id}/renew")
async def renew_office_seat(sub_id: str, req: OfficeActor):
    """Renew an expired seat (or one with auto-renew off) for another 30 days."""
    s, r = _sub_and_route(sub_id)
    if req.user_id not in (s["passenger_id"], r["captain_id"]):
        raise HTTPException(status_code=403, detail="Not allowed")
    if s["status"] not in ("ACTIVE", "EXPIRED"):
        raise HTTPException(status_code=400, detail="This seat can't be renewed")
    route = _get_route(r["id"])
    if s["status"] == "EXPIRED" and route and route["seats_left"] < int(s.get("seats") or 1):
        raise HTTPException(status_code=400, detail="Sorry, the route is full now")
    today = _date.today()
    end = _d(s.get("period_end"))
    start = end if (end and end > today and s["status"] == "ACTIVE") else today
    db_execute("UPDATE office_subscriptions SET status = ?, period_start = ?, period_end = ?, payment_status = ?, auto_renew = ? WHERE id = ?",
               ("ACTIVE", start.isoformat(), (start + _timedelta(days=PERIOD_DAYS)).isoformat(), "DUE", 1, sub_id))
    await _broadcast("SEAT_RENEWED", r["id"], {"subscription_id": sub_id, "passenger_id": s["passenger_id"],
                                              "passenger_name": s.get("passenger_name"), "captain_id": r["captain_id"]})
    return {"status": "success", "route": _get_route(r["id"])}


@router.post("/api/office/subscriptions/{sub_id}/autorenew")
async def toggle_office_autorenew(sub_id: str, req: OfficeToggle):
    s, r = _sub_and_route(sub_id)
    if s["passenger_id"] != req.user_id:
        raise HTTPException(status_code=403, detail="Only the rider can change auto-renew")
    db_execute("UPDATE office_subscriptions SET auto_renew = ? WHERE id = ?", (1 if req.on else 0, sub_id))
    await _broadcast("AUTORENEW_CHANGED", r["id"], {"subscription_id": sub_id, "passenger_id": s["passenger_id"],
                                                   "captain_id": r["captain_id"], "on": bool(req.on)})
    return {"status": "success", "route": _get_route(r["id"])}


@router.get("/api/office/payments/{sub_id}")
def office_payment_history(sub_id: str, user_id: str):
    s, r = _sub_and_route(sub_id)
    if user_id not in (s["passenger_id"], r["captain_id"]):
        raise HTTPException(status_code=403, detail="Not allowed")
    rows = db_fetch_all("SELECT * FROM office_payments WHERE sub_id = ? ORDER BY created_at DESC", (sub_id,))
    return {"status": "success", "payments": rows}


# ================= ROUTE LINE: week strip (riders coming each day) =================
@router.get("/api/office/week/{route_id}")
def office_week(route_id: str, start: str):
    """Coming / skipping counts for 7 days from `start` (YYYY-MM-DD), per shift."""
    route = _get_route(route_id)
    if not route:
        raise HTTPException(status_code=404, detail="Route not found")
    try:
        d0 = _date.fromisoformat(start[:10])
    except Exception:
        d0 = _date.today()
    days = []
    for i in range(7):
        day = (d0 + _timedelta(days=i)).isoformat()
        runs = _runs_on(route, day)
        out = {"day": day, "runs": runs, "MORNING": 0, "EVENING": 0}
        if runs:
            for sh in SHIFTS:
                p = _daily_payload(route_id, day, sh)
                out[sh] = sum(x["seats"] for x in p["riders"] if x["attendance"] == "COMING")
        days.append(out)
    return {"status": "success", "days": days}


# ================= DYNAMIC PICKUPS: a rider's exact pickup becomes a stop (within a detour limit) =================
import math as _math

MAX_DETOUR_KM = 2.0   # per new stop (straight-line × road factor); above this → nearest existing stop instead
ROAD_FACTOR = 1.3


def _pickup_migrations():
    for stmt in (
        "ALTER TABLE office_routes ADD COLUMN stops_geo_json TEXT",
        "ALTER TABLE office_subscriptions ADD COLUMN pickup_lat REAL",
        "ALTER TABLE office_subscriptions ADD COLUMN pickup_lng REAL",
        "ALTER TABLE office_requests ADD COLUMN home_lat REAL",
        "ALTER TABLE office_requests ADD COLUMN home_lng REAL",
    ):
        try:
            db_execute(stmt)
        except Exception:
            pass


try:
    _pickup_migrations()
except Exception as e:
    print(f"[office] pickup migrations failed: {e}")


def _stops_geo(r: dict, stops: List[str]) -> List[Optional[dict]]:
    try:
        geo = json.loads(r.get("stops_geo_json") or "[]")
    except Exception:
        geo = []
    geo = [(g if isinstance(g, dict) and "lat" in g else None) for g in geo][:len(stops)]
    return geo + [None] * (len(stops) - len(geo))


def _km(a: dict, b: dict) -> float:
    R = 6371.0
    la1, lo1, la2, lo2 = map(_math.radians, (a["lat"], a["lng"], b["lat"], b["lng"]))
    h = _math.sin((la2 - la1) / 2) ** 2 + _math.cos(la1) * _math.cos(la2) * _math.sin((lo2 - lo1) / 2) ** 2
    return 2 * R * _math.asin(_math.sqrt(h)) * ROAD_FACTOR


def _apply_pickup(sub_id: str) -> Optional[dict]:
    """When a seat with an exact pickup is confirmed, insert that pickup into the route at the position with the
    smallest detour. If the detour is too big, move the rider to the nearest existing stop instead."""
    s = db_fetch_one("SELECT * FROM office_subscriptions WHERE id = ?", (sub_id,))
    if not s or s.get("pickup_lat") is None or s.get("pickup_lng") is None:
        return None
    r = db_fetch_one("SELECT * FROM office_routes WHERE id = ?", (s["route_id"],))
    if not r:
        return None
    try:
        stops = json.loads(r.get("stops_json") or "[]")
    except Exception:
        return None
    geo = _stops_geo(r, stops)
    p = {"lat": float(s["pickup_lat"]), "lng": float(s["pickup_lng"])}
    name = s.get("stop") or "Pickup"
    if name in stops:
        return None
    # Already within 400 m of an existing pickup stop → just use that stop
    near = [(i, _km(p, g)) for i, g in enumerate(geo[:-1]) if g]
    if near:
        i_near, d_near = min(near, key=lambda x: x[1])
        if d_near <= 0.4:
            db_execute("UPDATE office_subscriptions SET stop = ? WHERE id = ?", (stops[i_near], sub_id))
            return {"type": "SNAPPED", "stop": stops[i_near], "km": round(d_near, 2)}
    # Best insertion position among the pickups (never after the office = last stop)
    best = None
    for i in range(0, len(stops)):              # insert before stops[i]
        nxt = geo[i]
        prv = geo[i - 1] if i > 0 else None
        if nxt is None or (i > 0 and prv is None):
            continue
        add = (_km(prv, p) + _km(p, nxt) - _km(prv, nxt)) if prv else _km(p, nxt) * 0.35   # new first stop: partial cost
        if best is None or add < best[1]:
            best = (i, add)
    if best is None or best[1] > MAX_DETOUR_KM:
        if near:
            i_near, d_near = min(near, key=lambda x: x[1])
            db_execute("UPDATE office_subscriptions SET stop = ? WHERE id = ?", (stops[i_near], sub_id))
            return {"type": "FALLBACK", "stop": stops[i_near], "km": round(d_near, 2),
                    "detour_km": round(best[1], 2) if best else None}
        return None
    idx, add = best
    stops.insert(idx, name)
    geo.insert(idx, p)
    db_execute("UPDATE office_routes SET stops_json = ?, stops_geo_json = ? WHERE id = ?", (json.dumps(stops), json.dumps(geo), r["id"]))
    return {"type": "INSERTED", "stop": name, "index": idx, "detour_km": round(add, 2), "detour_min": max(1, round(add / 0.45))}
