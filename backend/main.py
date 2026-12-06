import asyncio
import os
import time
import json
import logging
import uuid
import shutil
from pathlib import Path
from typing import Optional, List, Dict
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, BackgroundTasks, UploadFile, File, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles

from backend.models import (
    CreateRideRequest, CreateCaptainTripRequest, SignupRequest, LoginRequest, LoginCheckRequest,
    CreateBidRequest, AcceptBidRequest, UpdateRideStatusRequest, SendOtpRequest, VerifyOtpRequest,
    AdminLoginRequest, SwitchRoleRequest, CreateTripBookingRequest, ExtraSeatsRequest, CancelSeatsRequest,
    ProfileUpdateRequest, CreateReviewRequest
)
from backend.database import (
    hash_password, verify_password, create_user_in_db, update_user_in_db,
    get_user_by_identifier, get_user_by_id, get_user_by_phone, log_audit_event,
    db_fetch_all, db_execute, save_chat_message, load_chat_messages,
    save_review, review_exists, get_reviews_for, get_review_summary, get_review_tag_counts
)
from backend.store import store, safe_created_at, PAKISTAN_CITIES
from backend.manager import manager
from backend.simulator import trigger_simulated_bids_for_ride, simulate_ride_progress
from backend.otp import send_email_otp, verify_otp_code, is_email_verified, generate_otp
from backend.storage import upload_file_to_storage

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("safar.main")

app = FastAPI(
    title="Ghar Chalain - Real-Time Intercity Ride-Sharing & Fare Marketplace",
    description="Production Python FastAPI + WebSockets Marketplace Platform",
    version="2.3.0"
)

cors_origins_env = os.getenv("CORS_ORIGINS", "*")
origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins if origins else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Uploads directory
UPLOADS_DIR = Path(__file__).parent.parent / "static" / "uploads"
CARS_DIR = UPLOADS_DIR / "cars"
DOCS_DIR = UPLOADS_DIR / "documents"
CARS_DIR.mkdir(parents=True, exist_ok=True)
DOCS_DIR.mkdir(parents=True, exist_ok=True)

# --- HEALTH CHECK FOR CLOUD DEPLOYMENT ---

@app.get("/health")
def health_check():
    return {"status": "healthy", "service": "Ghar Chalain Mobility Engine"}

@app.get("/api/config/firebase")
def get_firebase_config():
    """Return public Firebase web client credentials configured in .env."""
    return {
        "apiKey": os.getenv("FIREBASE_API_KEY", ""),
        "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN", ""),
        "projectId": os.getenv("FIREBASE_PROJECT_ID", ""),
        "storageBucket": os.getenv("FIREBASE_STORAGE_BUCKET", ""),
        "messagingSenderId": os.getenv("FIREBASE_MESSAGING_SENDER_ID", ""),
        "appId": os.getenv("FIREBASE_APP_ID", "")
    }

# --- FILE UPLOAD ENDPOINTS ---

# Office Routes (monthly fixed commute) API
from backend.office import router as office_router
app.include_router(office_router)

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

@app.post("/api/upload/car-image")
async def upload_car_image(file: UploadFile = File(...)):
    """Upload a vehicle image for Captain registration and bidding."""
    ext = Path(file.filename or "car.jpg").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Invalid image format. Allowed: JPG, PNG, WEBP")
    
    file_bytes = await file.read()
    if len(file_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (Max 10MB)")

    url, filename = upload_file_to_storage(file_bytes, file.filename or "car.jpg", folder="cars")
    return {"status": "success", "url": url, "filename": filename}

@app.post("/api/upload/document")
async def upload_document(file: UploadFile = File(...)):
    """Upload CNIC or driving license document."""
    ext = Path(file.filename or "doc.jpg").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS and ext != ".pdf":
        raise HTTPException(status_code=400, detail="Invalid document format. Allowed: JPG, PNG, WEBP, PDF")
    
    file_bytes = await file.read()
    if len(file_bytes) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (Max 15MB)")

    url, filename = upload_file_to_storage(file_bytes, file.filename or "doc.jpg", folder="documents")
    return {"status": "success", "url": url, "filename": filename}

# --- USER PROFILES & REVIEWS ---

def _digits(s) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())

def _profile_extra(user: dict) -> dict:
    try:
        return json.loads(user.get("profile_json") or "{}") or {}
    except Exception:
        return {}

def _user_trip_stats(user: dict) -> dict:
    """Completed trips as passenger and as Captain, plus passenger cancellation rate (from live store)."""
    uid = str(user.get("id") or "")
    phone = _digits(user.get("phone"))
    name = (user.get("name") or "").strip().lower()
    as_passenger = as_captain = booked = cancelled = 0
    for t in store.captain_trips.values():
        is_my_route = (phone and _digits(t.get("phone")) == phone) or (name and (t.get("captain_name") or "").strip().lower() == name)
        for b in t.get("bookings", []):
            mine = (uid and str(b.get("passenger_id") or "") == uid) or (phone and _digits(b.get("passenger_phone")) == phone)
            if mine:
                if b.get("status") in ("ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED", "COMPLETED", "CANCELLED"):
                    booked += 1
                if b.get("status") == "CANCELLED":
                    cancelled += 1
                if b.get("status") == "COMPLETED":
                    as_passenger += 1
            if is_my_route and b.get("status") == "COMPLETED":
                as_captain += 1
    for r in store.rides.values():
        if r.get("status") != "COMPLETED":
            continue
        if (uid and str(r.get("passenger_id") or "") == uid) or (phone and _digits(r.get("passenger_phone")) == phone):
            as_passenger += 1
        ab = r.get("accepted_bid") or {}
        if (phone and _digits(ab.get("phone")) == phone) or (name and (ab.get("captain_name") or "").strip().lower() == name):
            as_captain += 1
    rate = round(100 * cancelled / booked) if booked else 0
    return {"trips_as_passenger": as_passenger, "trips_as_captain": as_captain, "cancellation_rate": rate}

def _public_profile(user: dict) -> dict:
    """Safe public view: no password, email, CNIC or documents. Phone shown masked."""
    extra = _profile_extra(user)
    summary = get_review_summary(user["id"])
    phone = str(user.get("phone") or "")
    masked = (phone[:4] + "•••••" + phone[-3:]) if len(phone) > 7 else ""
    return {
        "id": user["id"],
        "name": user.get("name"),
        "role": user.get("role"),
        "city": user.get("city"),
        "avatar": user.get("avatar"),
        "phone_masked": masked,
        "phone_key": _digits(phone),   # used to match Captain routes for favourites
        "phone_verified": bool(user.get("phone_verified")),
        "email_verified": bool(user.get("email_verified")),
        "member_since": user.get("created_at"),
        "vehicle": user.get("vehicle"),
        "plate_number": user.get("plate_number"),
        "car_image": user.get("car_image"),
        "rating": summary["avg"] if summary["avg"] is not None else user.get("rating", 5.0),
        "reviews_count": summary["count"],
        "stats": _user_trip_stats(user),
        "cover": extra.get("cover"),
        "bio": extra.get("bio", ""),
        "languages": extra.get("languages", []),
        "vehicle_photos": extra.get("vehicle_photos", []),
        "prefs": extra.get("prefs", {}),
        "routes": extra.get("routes", []),
        "reviews": get_reviews_for(user["id"]),
        "tag_counts": get_review_tag_counts(user["id"]),
        "badges": _profile_badges(user, summary)
    }

def _profile_badges(user: dict, summary: dict) -> list:
    """Badges earned automatically from ratings, review tags and trips."""
    badges = []
    tags = get_review_tag_counts(user["id"])
    stats = _user_trip_stats(user)
    trips = stats["trips_as_passenger"] + stats["trips_as_captain"]
    if summary.get("avg") is not None and summary["avg"] >= 4.8 and summary.get("count", 0) >= 3:
        badges.append({"key": "top_rated", "label": "Top Rated", "icon": "fa-medal"})
    for n in (100, 50, 10):
        if trips >= n:
            badges.append({"key": f"trips_{n}", "label": f"{n}+ Trips", "icon": "fa-car-side"})
            break
    for tag, label, icon in (("Punctual", "Always on time", "fa-clock"), ("Polite", "Friendly", "fa-face-smile"),
                             ("Clean car", "Spotless car", "fa-spray-can-sparkles"), ("Safe driver", "Safe driver", "fa-shield-halved"),
                             ("Respectful", "Respectful", "fa-handshake")):
        if tags.get(tag, 0) >= 5:
            badges.append({"key": tag.lower().replace(" ", "_"), "label": label, "icon": icon})
    try:
        created = datetime.fromisoformat(str(user.get("created_at"))[:19])
        if (datetime.now() - created).days <= 30:
            badges.append({"key": "new", "label": "New member", "icon": "fa-seedling"})
    except Exception:
        pass
    return badges


@app.get("/api/history/{user_id}")
def get_trip_history(user_id: str):
    """Past trips as passenger and as Captain (completed or cancelled), newest first."""
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    uid = str(user["id"])
    phone = _digits(user.get("phone"))
    name = (user.get("name") or "").strip().lower()
    items = []
    for t in store.captain_trips.values():
        bookings = t.get("bookings", [])
        # As passenger: my seats on Captain routes
        for b in bookings:
            mine = (uid and str(b.get("passenger_id") or "") == uid) or (phone and _digits(b.get("passenger_phone")) == phone)
            if mine and b.get("status") in ("COMPLETED", "CANCELLED"):
                items.append({
                    "role": "PASSENGER", "kind": "route", "ref": b["id"], "trip_id": t["id"],
                    "origin": (t.get("origin") or {}).get("name"), "destination": (t.get("destination") or {}).get("name"),
                    "when": t.get("departure_time"), "sort": safe_created_at(b.get("created_at")),
                    "fare": b.get("amount"), "seats": b.get("seats", 1), "status": b.get("status"),
                    "other_name": t.get("captain_name"), "other_phone": t.get("phone"), "other_avatar": t.get("captain_avatar")
                })
        # As Captain: my routes with at least one completed passenger
        is_my_route = (phone and _digits(t.get("phone")) == phone) or (name and (t.get("captain_name") or "").strip().lower() == name)
        done = [b for b in bookings if b.get("status") == "COMPLETED"]
        if is_my_route and (done or t.get("status") == "COMPLETED"):
            items.append({
                "role": "CAPTAIN", "kind": "route", "ref": t["id"], "trip_id": t["id"],
                "origin": (t.get("origin") or {}).get("name"), "destination": (t.get("destination") or {}).get("name"),
                "when": t.get("departure_time"), "sort": max([safe_created_at(b.get("created_at")) for b in done] or [0]),
                "fare": sum(int(b.get("amount") or 0) for b in done), "seats": sum(int(b.get("seats") or 1) for b in done),
                "passengers": len(done), "status": "COMPLETED", "seat_price": t.get("seat_price"),
                "ride_type": t.get("ride_type", "SHARED")
            })
    for r in store.rides.values():
        if r.get("status") not in ("COMPLETED", "CANCELLED"):
            continue
        ab = r.get("accepted_bid") or {}
        origin = (r.get("pickup") or r.get("origin") or {}).get("name")
        dest = (r.get("destination") or {}).get("name")
        base = {"kind": "ride", "ref": r.get("id"), "origin": origin, "destination": dest,
                "when": r.get("departure_time"), "sort": safe_created_at(r.get("created_at")), "status": r.get("status"),
                "fare": ab.get("amount") or r.get("proposed_fare") or r.get("passenger_offer"), "seats": r.get("passenger_seats", 1)}
        if (uid and str(r.get("passenger_id") or "") == uid) or (phone and _digits(r.get("passenger_phone")) == phone):
            items.append(dict(base, role="PASSENGER", other_name=ab.get("captain_name"), other_phone=ab.get("phone"), other_avatar=ab.get("captain_avatar")))
        elif r.get("status") == "COMPLETED" and ((phone and _digits(ab.get("phone")) == phone) or (name and (ab.get("captain_name") or "").strip().lower() == name)):
            items.append(dict(base, role="CAPTAIN", other_name=r.get("passenger_name"), other_phone=r.get("passenger_phone")))
    items.sort(key=lambda x: x.get("sort") or 0, reverse=True)
    return {"status": "success", "history": items[:100]}


@app.get("/api/favorites/{user_id}")
def get_favorites(user_id: str):
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"status": "success", "favorites": _profile_extra(user).get("favorites", [])}


@app.post("/api/favorites/toggle")
def toggle_favorite(payload: dict):
    """Follow / unfollow a Captain (stored as phone digits on the passenger's profile)."""
    user = get_user_by_id(str(payload.get("user_id") or ""))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    cap = _digits(payload.get("captain_phone"))
    if not cap:
        raise HTTPException(status_code=400, detail="Captain phone required")
    if cap == _digits(user.get("phone")):
        raise HTTPException(status_code=400, detail="You can't favourite yourself")
    extra = _profile_extra(user)
    favs = [f for f in extra.get("favorites", []) if f]
    if cap in favs:
        favs.remove(cap)
        on = False
    else:
        favs = (favs + [cap])[-50:]
        on = True
    extra["favorites"] = favs
    update_user_in_db(user["id"], {"profile_json": json.dumps(extra)})
    return {"status": "success", "favorites": favs, "favorited": on}

@app.post("/api/upload/profile-image")
async def upload_profile_image(file: UploadFile = File(...)):
    """Upload a profile photo, cover photo or vehicle gallery photo."""
    ext = Path(file.filename or "photo.jpg").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Invalid image format. Allowed: JPG, PNG, WEBP")
    file_bytes = await file.read()
    if len(file_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (Max 10MB)")
    url, filename = upload_file_to_storage(file_bytes, file.filename or "photo.jpg", folder="profiles")
    return {"status": "success", "url": url, "filename": filename}

@app.get("/api/profile/by-phone/{phone}")
def get_profile_by_phone(phone: str):
    user = get_user_by_phone(phone)
    if not user:
        # Try matching on digits only (phones stored with different formatting)
        d = _digits(phone)
        rows = db_fetch_all("SELECT * FROM users")
        user = next((u for u in rows if d and _digits(u.get("phone")) == d), None)
    if not user:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {"status": "success", "profile": _public_profile(user)}

@app.get("/api/profile/{user_id}")
def get_profile(user_id: str):
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {"status": "success", "profile": _public_profile(user)}

@app.post("/api/profile/update")
def update_profile(req: ProfileUpdateRequest):
    user = get_user_by_id(req.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    updates = {}
    if req.name and req.name.strip():
        updates["name"] = req.name.strip()[:60]
    if req.city and req.city.strip():
        updates["city"] = req.city.strip()[:40]
    if req.avatar is not None:
        updates["avatar"] = req.avatar.strip()[:500]
    if req.vehicle and req.vehicle.strip():
        updates["vehicle"] = req.vehicle.strip()[:80]
    if req.plate_number and req.plate_number.strip():
        updates["plate_number"] = req.plate_number.strip()[:20]
    if req.profile is not None:
        p = req.profile or {}
        extra = _profile_extra(user)
        if "cover" in p:
            extra["cover"] = str(p.get("cover") or "")[:500]
        if "bio" in p:
            extra["bio"] = str(p.get("bio") or "")[:300]
        if "languages" in p:
            extra["languages"] = [str(x)[:20] for x in (p.get("languages") or [])][:6]
        if "vehicle_photos" in p:
            extra["vehicle_photos"] = [str(x)[:500] for x in (p.get("vehicle_photos") or [])][:5]
        if "prefs" in p:
            allowed = ("no_smoking", "ac", "music", "luggage", "ladies_only", "pets")
            extra["prefs"] = {k: bool(v) for k, v in (p.get("prefs") or {}).items() if k in allowed}
        if "routes" in p:
            extra["routes"] = [str(x)[:60] for x in (p.get("routes") or [])][:5]
        updates["profile_json"] = json.dumps(extra)
    updated = update_user_in_db(req.user_id, updates)
    safe = {k: v for k, v in (updated or {}).items() if k != "password_hash"}
    return {"status": "success", "user": safe, "profile": _public_profile(updated)}

@app.post("/api/reviews")
def create_review(req: CreateReviewRequest):
    reviewer = get_user_by_id(req.reviewer_id)
    if not reviewer:
        raise HTTPException(status_code=404, detail="Reviewer not found")
    target = get_user_by_id(req.target_id) if req.target_id else None
    if not target and req.target_phone:
        target = get_user_by_phone(req.target_phone)
        if not target:
            d = _digits(req.target_phone)
            target = next((u for u in db_fetch_all("SELECT * FROM users") if d and _digits(u.get("phone")) == d), None)
    if not target:
        raise HTTPException(status_code=404, detail="User to review not found")
    if target["id"] == reviewer["id"]:
        raise HTTPException(status_code=400, detail="You can't review yourself")
    rating = max(1, min(5, int(req.rating or 0)))
    trip_ref = (req.trip_ref or "")[:80]
    if trip_ref and review_exists(reviewer["id"], target["id"], trip_ref):
        raise HTTPException(status_code=400, detail="You already reviewed this trip")
    review = {
        "id": f"REV-{uuid.uuid4().hex[:12]}",
        "reviewer_id": reviewer["id"],
        "reviewer_name": reviewer.get("name"),
        "reviewer_avatar": reviewer.get("avatar"),
        "reviewer_role": reviewer.get("role"),
        "target_id": target["id"],
        "rating": rating,
        "text": (req.text or "").strip()[:300],
        "trip_ref": trip_ref,
        "tags": [str(t)[:24] for t in (req.tags or [])][:6],
        "created_at": time.time()
    }
    save_review(review)
    return {"status": "success", "review": review, "summary": get_review_summary(target["id"])}

# --- OTP VERIFICATION API ENDPOINTS ---

@app.post("/api/auth/send-otp")
def api_send_otp(req: SendOtpRequest):
    """Generate and send 6-digit email OTP for user verification."""
    clean_email = req.email.lower().strip()
    if not clean_email or "@" not in clean_email or "." not in clean_email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    
    # Check if user already exists
    existing = get_user_by_identifier(clean_email)
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    otp_code = generate_otp(6)
    result = send_email_otp(clean_email, otp_code)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("message", "Failed to dispatch verification code"))
    
    return {
        "status": "success",
        "message": result.get("message"),
        "mode": result.get("mode"),
        "otp_preview": result.get("otp_preview")
    }

@app.post("/api/auth/verify-otp")
def api_verify_otp(req: VerifyOtpRequest):
    """Validate 6-digit verification code."""
    valid, message = verify_otp_code(req.email, req.code)
    if not valid:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "success", "message": message}

# --- AUTHENTICATION API ENDPOINTS ---

@app.post("/api/auth/signup")
def auth_signup(req: SignupRequest):
    """Register a new Passenger or Captain with mandatory Phone verification (Email is optional)."""
    clean_phone = req.phone.strip()
    clean_email = (req.email or "").lower().strip()

    if not clean_phone or len(clean_phone) < 7:
        raise HTTPException(status_code=400, detail="A valid phone number is mandatory to register.")

    # Check for existing accounts
    if get_user_by_identifier(clean_phone):
        raise HTTPException(status_code=400, detail="An account with this phone number already exists.")
    if clean_email and get_user_by_identifier(clean_email):
        raise HTTPException(status_code=400, detail="An account with this email address already exists.")

    role_val = req.role.value if hasattr(req.role, "value") else str(req.role)
    prefix = "CAP-" if role_val == "CAPTAIN" else "USR-"
    user_id = prefix + str(uuid.uuid4())[:8].upper()
    
    avatar = (
        "https://images.unsplash.com/photo-1570295999919-56ceb5ecca61?auto=format&fit=crop&w=160&q=80"
        if role_val == "CAPTAIN"
        else "https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?auto=format&fit=crop&w=160&q=80"
    )
    
    # Phone is verified via OTP; Email is optional (defaults to unverified until confirmed)
    email_is_verified = bool(clean_email and req.otp_code and verify_otp_code(clean_email, req.otp_code)[0])

    user_data = {
        "id": user_id,
        "role": role_val,
        "name": req.name,
        "email": clean_email or f"{user_id.lower()}@gharchalain.com",
        "phone": clean_phone,
        "password_hash": hash_password(req.password),
        "city": req.city,
        "vehicle": req.vehicle,
        "plate_number": req.plate_number,
        "cnic": req.cnic,
        "car_image": req.car_image,
        "cnic_image": req.cnic_image,
        "email_verified": email_is_verified,
        "phone_verified": True,
        "avatar": avatar,
        "rating": 5.0,
        "created_at": datetime.utcnow().isoformat()
    }
    create_user_in_db(user_data)
    log_audit_event("USER_SIGNUP", user_id, None, f"Role: {role_val}, Phone: {clean_phone}, Email: {clean_email or 'None'}")
    profile = {k: v for k, v in user_data.items() if k != "password_hash"}
    return {"status": "success", "user": profile}

@app.post("/api/auth/login-check")
def auth_login_check(req: LoginCheckRequest):
    """Step 1 of Login: Validates phone and password before dispatching SMS OTP."""
    clean_phone = req.phone.strip()
    user = get_user_by_phone(clean_phone)
    if not user:
        raise HTTPException(status_code=404, detail="No account registered with this phone number.")
    
    if not verify_password(req.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect password. Please try again.")
    
    return {
        "status": "success",
        "message": "Credentials verified. Proceeding to SMS OTP verification.",
        "phone": user["phone"],
        "user_name": user["name"]
    }

@app.post("/api/auth/login")
def auth_login(req: LoginRequest):
    """Step 2 of Login: Authenticates user by phone, password, and OTP."""
    lookup_id = (req.phone or req.identifier or "").strip()
    if not lookup_id:
        raise HTTPException(status_code=400, detail="Phone number is required to sign in.")
    
    user = get_user_by_phone(lookup_id) or get_user_by_identifier(lookup_id)
    if not user:
        raise HTTPException(status_code=401, detail="Account not found.")
    
    if not verify_password(req.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect password.")
    
    log_audit_event("USER_LOGIN", user["id"], None, f"Login via phone: {user['phone']}")
    profile = {k: v for k, v in user.items() if k != "password_hash"}
    return {"status": "success", "user": profile}

@app.get("/api/auth/me")
def auth_me(user_id: str):
    """Retrieve logged in user profile."""
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    profile = {k: v for k, v in user.items() if k != "password_hash"}
    return {"status": "success", "user": profile}

@app.post("/api/auth/switch-role")
def auth_switch_role(req: SwitchRoleRequest):
    """Switch user role between PASSENGER and CAPTAIN, saving or reviewing any missing details."""
    user = get_user_by_id(req.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    
    target = req.target_role.upper().strip()
    if target not in ["PASSENGER", "CAPTAIN"]:
        raise HTTPException(status_code=400, detail="Invalid target role. Must be PASSENGER or CAPTAIN.")
    
    updates = {"role": target}
    if req.name and req.name.strip():
        updates["name"] = req.name.strip()
    if req.city and req.city.strip():
        updates["city"] = req.city.strip()
    if req.email is not None and req.email.strip():
        updates["email"] = req.email.strip()
    
    if target == "CAPTAIN":
        v = req.vehicle or user.get("vehicle")
        p = req.plate_number or user.get("plate_number")
        if not v or not str(v).strip():
            raise HTTPException(status_code=400, detail="Vehicle model is required for Captain mode.")
        if not p or not str(p).strip():
            raise HTTPException(status_code=400, detail="Plate number is required for Captain mode.")
        updates["vehicle"] = str(v).strip()
        updates["plate_number"] = str(p).strip()
        if req.cnic and req.cnic.strip():
            updates["cnic"] = req.cnic.strip()
        # Ensure captain avatar
        if not user.get("avatar") or "photo-1535713875002" in user.get("avatar", ""):
            updates["avatar"] = "https://images.unsplash.com/photo-1570295999919-56ceb5ecca61?auto=format&fit=crop&w=160&q=80"
    
    updated_user = update_user_in_db(req.user_id, updates)
    log_audit_event("ROLE_SWITCH", req.user_id, None, f"Switched to {target}")
    profile = {k: v for k, v in updated_user.items() if k != "password_hash"}
    return {"status": "success", "user": profile}


# --- REST API ENDPOINTS ---

@app.get("/api/cities")
def get_cities():
    """Returns list of Pakistani cities with geographical coordinates."""
    return PAKISTAN_CITIES

@app.get("/api/rides")
def get_active_rides():
    """Returns all active passenger ride requests."""
    return store.get_all_rides()

@app.get("/api/captain-trips")
def get_captain_trips():
    """Returns all scheduled Captain trips available for booking."""
    return store.get_all_captain_trips()

@app.post("/api/captain-trips")
async def create_captain_trip(req: CreateCaptainTripRequest):
    c_phone = "".join(filter(str.isdigit, req.phone or ""))
    c_name = (req.captain_name or "").strip().lower()
    for t in store.captain_trips.values():
        if t.get("status") not in ["CANCELLED", "COMPLETED"]:
            t_phone = "".join(filter(str.isdigit, t.get("phone") or ""))
            t_name = (t.get("captain_name") or "").strip().lower()
            if (c_phone and t_phone and c_phone == t_phone) or (c_name and t_name and c_name == t_name):
                raise HTTPException(status_code=400, detail=f"You already have an active published route ({t['id']}). Cancel it before publishing a new one.")

    trip = store.create_captain_trip(req)
    await manager.broadcast({
        "type": "NEW_CAPTAIN_TRIP",
        "trip": trip
    })
    await manager.broadcast({
        "type": "CAPTAIN_TRIP_CREATED",
        "trip": trip
    })
    return trip

@app.post("/api/rides")
async def create_ride(req: CreateRideRequest, background_tasks: BackgroundTasks):
    clean_p = "".join(filter(str.isdigit, req.passenger_phone or ""))
    p_id = str(req.passenger_id) if req.passenger_id else None
    for r in store.rides.values():
        if r.get("status") not in ["CANCELLED", "COMPLETED", "EXPIRED"]:
            r_phone = "".join(filter(str.isdigit, r.get("passenger_phone") or ""))
            r_id = str(r.get("passenger_id") or "")
            if (clean_p and r_phone and clean_p == r_phone) or (p_id and r_id and p_id == r_id):
                raise HTTPException(status_code=400, detail=f"You already have an active ride request ({r['id']}). Cancel it before posting a new one.")

    ride = store.create_ride(req)
    log_audit_event("RIDE_CREATED", None, ride["id"], f"From {ride['pickup']['name']} to {ride['destination']['name']} for PKR {ride['passenger_offer']}")
    await manager.broadcast({
        "type": "NEW_RIDE_REQUEST",
        "ride": ride
    })
    await manager.broadcast({
        "type": "RIDE_CREATED",
        "ride": ride
    })

    if store.simulator_active:
        background_tasks.add_task(trigger_simulated_bids_for_ride, ride["id"])
    return ride

@app.post("/api/rides/{ride_id}/cancel")
@app.delete("/api/rides/{ride_id}")
async def cancel_ride(ride_id: str):
    ride = store.cancel_ride(ride_id)
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")
    log_audit_event("RIDE_CANCELLED", None, ride_id, f"Ride request {ride_id} cancelled")
    await manager.broadcast({
        "type": "RIDE_CANCELLED",
        "ride_id": ride_id,
        "ride": ride
    })
    return {"status": "success", "message": f"Ride {ride_id} cancelled successfully", "ride": ride}

@app.post("/api/captain-trips/{trip_id}/cancel")
@app.delete("/api/captain-trips/{trip_id}")
async def cancel_captain_trip(trip_id: str):
    success = store.cancel_captain_trip(trip_id)
    if not success:
        raise HTTPException(status_code=404, detail="Captain route not found")
    log_audit_event("CAPTAIN_TRIP_CANCELLED", None, trip_id, f"Captain route {trip_id} cancelled")
    await manager.broadcast({
        "type": "CAPTAIN_TRIP_CANCELLED",
        "trip_id": trip_id
    })
    return {"status": "success", "message": f"Captain route {trip_id} cancelled successfully"}

@app.post("/api/captain-trips/{trip_id}/book")
async def book_captain_trip_seat(trip_id: str, req: CreateTripBookingRequest):
    trip = store.captain_trips.get(trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Captain route not found")
    
    # Enforce single active pending bid per passenger within 60s
    now_ts = time.time()
    clean_p = "".join(filter(str.isdigit, req.passenger_phone or ""))
    p_name = (req.passenger_name or "").strip().lower()
    for b in trip.get("bookings", []):
        if b.get("status") == "PENDING":
            b_phone = "".join(filter(str.isdigit, b.get("passenger_phone") or ""))
            b_name = (b.get("passenger_name") or "").strip().lower()
            b_created = safe_created_at(b.get("created_at"))
            if (clean_p and b_phone and clean_p == b_phone) or (p_name and b_name and p_name == b_name):
                if b_created > 0 and (now_ts - b_created < 60):
                    rem = int(60 - (now_ts - b_created))
                    raise HTTPException(status_code=400, detail=f"Your seat counter-bid is already active ({rem}s left). Wait for it to expire before bidding again.")

    # One confirmed booking per passenger per route — extra seats go through the extra-seats request
    for b in trip.get("bookings", []):
        if b.get("status") in ("ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED"):
            b_phone = "".join(filter(str.isdigit, b.get("passenger_phone") or ""))
            same_id = req.passenger_id and b.get("passenger_id") and str(req.passenger_id) == str(b.get("passenger_id"))
            same_phone = clean_p and b_phone and clean_p == b_phone
            if same_id or same_phone:
                raise HTTPException(status_code=400, detail="You already have a confirmed booking on this route. Use 'Request +1 seat' to add seats.")

    # Instant booking: passenger accepted the Captain's own asking price → confirm without Captain approval
    if req.instant:
        is_private = str(trip.get("ride_type", "")).upper() == "PRIVATE"
        seats = 4 if is_private else max(1, int(req.seats or 1))
        expected = int(trip.get("seat_price", 0)) if is_private else int(trip.get("seat_price", 0)) * seats
        if seats > int(trip.get("available_seats", 0)):
            raise HTTPException(status_code=400, detail=f"Only {trip.get('available_seats', 0)} seat(s) left on this route")
        if int(req.amount or 0) < expected:
            raise HTTPException(status_code=400, detail=f"The Captain's price is PKR {expected} for {seats} seat(s)")
        booking = store.add_trip_booking(
            trip_id=trip_id,
            passenger_id=req.passenger_id,
            passenger_name=req.passenger_name,
            passenger_phone=req.passenger_phone,
            passenger_avatar=req.passenger_avatar,
            seats=seats,
            amount=expected
        )
        if not booking:
            raise HTTPException(status_code=400, detail="Failed to create seat booking")
        res = store.accept_trip_booking(trip_id, booking["id"])
        if not res or res.get("error"):
            raise HTTPException(status_code=400, detail=(res or {}).get("error", "Could not confirm booking"))
        log_audit_event("TRIP_BOOKING_INSTANT", req.passenger_id, trip_id, f"{req.passenger_name} booked {seats} seat(s) @ PKR {expected} (asking price)")
        await manager.broadcast({
            "type": "TRIP_BOOKING_ACCEPTED",
            "trip_id": trip_id,
            "trip": res["trip"],
            "booking": res["booking"],
            "instant": True
        })
        return {"status": "success", "booking": res["booking"], "trip": res["trip"], "instant": True}

    booking = store.add_trip_booking(
        trip_id=trip_id,
        passenger_id=req.passenger_id,
        passenger_name=req.passenger_name,
        passenger_phone=req.passenger_phone,
        passenger_avatar=req.passenger_avatar,
        seats=req.seats,
        amount=req.amount
    )
    if not booking:
        raise HTTPException(status_code=400, detail="Failed to create seat booking")
    
    log_audit_event("TRIP_BOOKING_CREATED", req.passenger_id, trip_id, f"Seat bid from {req.passenger_name} ({req.seats} seats @ PKR {req.amount})")
    
    await manager.broadcast({
        "type": "NEW_TRIP_BOOKING",
        "trip_id": trip_id,
        "trip": store.captain_trips.get(trip_id),
        "booking": booking
    })
    return {"status": "success", "booking": booking, "trip": store.captain_trips.get(trip_id)}

@app.get("/api/chat/{thread_id:path}")
async def get_chat_history(thread_id: str):
    try:
        return {"thread_id": thread_id, "messages": load_chat_messages(thread_id)}
    except Exception:
        return {"thread_id": thread_id, "messages": []}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/cancel")
async def cancel_trip_booking_seats_http(trip_id: str, booking_id: str, req: CancelSeatsRequest):
    res = store.cancel_trip_booking_seats(trip_id, booking_id, req.seats, req.late)
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    log_audit_event("TRIP_BOOKING_CANCELLED", res["booking"].get("passenger_id"), trip_id,
                    f"{res['cancelled_seats']} seat(s) cancelled on {booking_id}{' (late)' if res['late'] else ''}")
    await manager.broadcast({"type": "TRIP_BOOKING_UPDATED", "event": "SEATS_CANCELLED",
                             "trip_id": trip_id, "booking_id": booking_id, "trip": res["trip"], "booking": res["booking"],
                             "cancelled_seats": res["cancelled_seats"], "late": res["late"]})
    return {"status": "success", "booking": res["booking"], "trip": res["trip"],
            "cancelled_seats": res["cancelled_seats"], "late": res["late"]}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/extra-seats")
async def request_extra_seats_http(trip_id: str, booking_id: str, req: ExtraSeatsRequest):
    res = store.request_extra_seats(trip_id, booking_id, req.seats, req.amount)
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    await manager.broadcast({"type": "TRIP_BOOKING_UPDATED", "event": "EXTRA_SEATS_REQUESTED",
                             "trip_id": trip_id, "booking_id": booking_id, "trip": res["trip"], "booking": res["booking"]})
    return {"status": "success", "booking": res["booking"], "trip": res["trip"]}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/extra-seats/{decision}")
async def resolve_extra_seats_http(trip_id: str, booking_id: str, decision: str):
    if decision not in ("accept", "decline"):
        raise HTTPException(status_code=400, detail="Decision must be accept or decline")
    res = store.resolve_extra_seats(trip_id, booking_id, decision == "accept")
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    await manager.broadcast({"type": "TRIP_BOOKING_UPDATED",
                             "event": "EXTRA_SEATS_ACCEPTED" if decision == "accept" else "EXTRA_SEATS_DECLINED",
                             "trip_id": trip_id, "booking_id": booking_id, "trip": res["trip"], "booking": res["booking"]})
    return {"status": "success", "booking": res["booking"], "trip": res["trip"]}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/accept")
async def accept_trip_booking(trip_id: str, booking_id: str):
    res = store.accept_trip_booking(trip_id, booking_id)
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])

    log_audit_event("TRIP_BOOKING_ACCEPTED", None, trip_id, f"Booking {booking_id} accepted")
    
    await manager.broadcast({
        "type": "TRIP_BOOKING_ACCEPTED",
        "trip_id": trip_id,
        "trip": res["trip"],
        "booking": res["booking"]
    })
    return {"status": "success", "booking": res["booking"], "trip": res["trip"]}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/decline")
async def decline_trip_booking(trip_id: str, booking_id: str):
    res = store.decline_trip_booking(trip_id, booking_id)
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    
    await manager.broadcast({
        "type": "TRIP_BOOKING_DECLINED",
        "trip_id": trip_id,
        "trip": res["trip"],
        "booking": res["booking"]
    })
    return {"status": "success", "booking": res["booking"], "trip": res["trip"]}

@app.post("/api/captain-trips/{trip_id}/bookings/{booking_id}/status")
async def update_trip_booking_stage_http(trip_id: str, booking_id: str, req: UpdateRideStatusRequest):
    allowed = {"ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED", "COMPLETED"}
    if req.status not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid booking status: {req.status}")
    res = store.update_trip_booking_stage(trip_id, booking_id, req.status)
    if not res:
        raise HTTPException(status_code=404, detail="Booking or route not found")
    await manager.broadcast({
        "type": "TRIP_BOOKING_STATUS_UPDATED",
        "trip_id": trip_id,
        "booking_id": booking_id,
        "status": req.status,
        "trip": res["trip"],
        "booking": res["booking"]
    })
    return {"status": "success", "booking": res["booking"], "trip": res["trip"]}


@app.post("/api/rides/{ride_id}/bid")
async def submit_bid(ride_id: str, req: CreateBidRequest):
    ride = store.get_ride(ride_id)
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")

    phone = req.captain_phone or req.phone or "+92 300 9988776"
    clean_phone = "".join(filter(str.isdigit, phone))
    c_name = (req.captain_name or "").strip().lower()

    # Enforce single active counter-bid per captain within 60s
    now_ts = time.time()
    for b in ride.get("bids", []):
        b_phone = "".join(filter(str.isdigit, b.get("phone") or ""))
        b_name = (b.get("captain_name") or "").strip().lower()
        b_created = safe_created_at(b.get("created_at"))
        if (clean_phone and b_phone and clean_phone == b_phone) or (c_name and b_name and c_name == b_name):
            if b_created > 0 and (now_ts - b_created < 60):
                rem = int(60 - (now_ts - b_created))
                raise HTTPException(status_code=400, detail=f"Your counter-bid is already active ({rem}s left). Wait for it to expire before bidding again.")

    avatar = req.captain_avatar or "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=150&q=80"
    bid = store.add_bid(
        ride_id=ride_id,
        captain_name=req.captain_name or "Captain",
        captain_avatar=avatar,
        phone=phone,
        vehicle=req.vehicle or "Toyota Corolla",
        rating=float(req.rating or 4.9),
        trips_count=int(req.trips_count or 1250),
        amount=int(req.amount),
        eta_mins=int(req.eta_mins or 5),
        distance_km=float(req.distance_km or 2.4),
        car_image=req.car_image
    )
    if not bid:
        raise HTTPException(status_code=404, detail="Ride not found")

    ride = store.get_ride(ride_id)
    msg = {
        "type": "NEW_BID",
        "ride_id": ride_id,
        "bid": bid,
        "all_bids": ride["bids"],
        "ride": ride
    }
    await manager.broadcast(msg)
    await manager.broadcast({**msg, "type": "BID_RECEIVED"})
    return bid

@app.post("/api/rides/{ride_id}/bids/{bid_id}/decline")
async def decline_ride_bid(ride_id: str, bid_id: str):
    declined_bid = store.decline_bid(ride_id, bid_id)
    if not declined_bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    
    ride = store.get_ride(ride_id)
    msg = {
        "type": "BID_DECLINED",
        "ride_id": ride_id,
        "bid_id": bid_id,
        "bid": declined_bid,
        "ride": ride
    }
    await manager.broadcast(msg)
    return {"status": "success", "message": "Bid declined", "bid": declined_bid}


@app.post("/api/rides/{ride_id}/accept")
@app.post("/api/rides/{ride_id}/accept-bid")
async def accept_bid(ride_id: str, background_tasks: BackgroundTasks, req: Optional[AcceptBidRequest] = None, bid_id: Optional[str] = None):
    target_bid_id = (req.bid_id if req else None) or bid_id
    if not target_bid_id:
        raise HTTPException(status_code=400, detail="bid_id is required")

    ride = store.accept_bid(ride_id, target_bid_id)
    if not ride:
        raise HTTPException(status_code=404, detail="Ride or Bid not found")

    log_audit_event("BID_ACCEPTED", None, ride_id, f"Accepted Bid ID: {target_bid_id}")

    await manager.broadcast({
        "type": "BID_ACCEPTED",
        "ride_id": ride_id,
        "bid_id": target_bid_id,
        "ride": ride
    })

    if store.simulator_active:
        background_tasks.add_task(simulate_ride_progress, ride_id)
    return ride

@app.post("/api/rides/{ride_id}/status")
async def update_ride_status_http(ride_id: str, req: UpdateRideStatusRequest):
    allowed = {"ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED", "COMPLETED", "CANCELLED"}
    if req.status not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid ride status: {req.status}")
    ride = store.update_status(ride_id, req.status)
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")
    log_audit_event("RIDE_STATUS_UPDATED", None, ride_id, f"Status updated to {req.status}")
    await manager.broadcast({
        "type": "RIDE_STATUS_UPDATED",
        "ride_id": ride_id,
        "status": req.status,
        "ride": ride
    })
    return ride

@app.post("/api/simulator/toggle")
async def toggle_simulator(active: bool):
    store.simulator_active = active
    await manager.broadcast({
        "type": "SIMULATOR_TOGGLED",
        "active": active
    })
    return {"simulator_active": store.simulator_active}

# --- WEBSOCKET REAL-TIME ENDPOINT ---

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    
    # Send initial state immediately upon connection
    await manager.send_personal_message({
        "type": "INITIAL_STATE",
        "rides": store.get_all_rides(),
        "captain_trips": store.get_all_captain_trips(),
        "cities": PAKISTAN_CITIES,
        "simulator_active": store.simulator_active,
        "captain_locations": store.captain_locations,
        "passenger_locations": store.passenger_locations
    }, websocket)

    try:
        while True:
            data_raw = await websocket.receive_text()
            data = json.loads(data_raw)
            msg_type = data.get("type")

            # 1. PASSENGER CREATES RIDE REQUEST
            if msg_type == "CREATE_RIDE":
                req_data = CreateRideRequest(
                    pickup_name=data["pickup_name"],
                    pickup_lat=float(data["pickup_lat"]),
                    pickup_lng=float(data["pickup_lng"]),
                    destination_name=data["destination_name"],
                    destination_lat=float(data["destination_lat"]),
                    destination_lng=float(data["destination_lng"]),
                    passenger_name=data.get("passenger_name", "Passenger"),
                    passenger_phone=data.get("passenger_phone", "+92 300 1234567"),
                    offer_amount=int(data["offer_amount"]),
                    vehicle_category=data.get("vehicle_category", "COMFORT"),
                    passenger_seats=int(data.get("passenger_seats", 1)),
                    notes=data.get("notes", "")
                )
                ride = store.create_ride(req_data)

                await manager.broadcast({
                    "type": "RIDE_CREATED",
                    "ride": ride
                })

                if store.simulator_active:
                    asyncio.create_task(trigger_simulated_bids_for_ride(ride["id"]))

            # 2. CAPTAIN CREATES SCHEDULED TRIP POST
            elif msg_type == "CREATE_CAPTAIN_TRIP":
                req_trip = CreateCaptainTripRequest(
                    origin_name=data["origin_name"],
                    origin_lat=float(data["origin_lat"]),
                    origin_lng=float(data["origin_lng"]),
                    destination_name=data["destination_name"],
                    destination_lat=float(data["destination_lat"]),
                    destination_lng=float(data["destination_lng"]),
                    captain_name=data.get("captain_name", "Captain"),
                    phone=data.get("phone", ""),
                    vehicle=data.get("vehicle", "Vehicle"),
                    car_image=data.get("car_image"),
                    departure_time=data.get("departure_time", "Scheduled"),
                    available_seats=int(data.get("available_seats", 4)),
                    seat_price=int(data["seat_price"]),
                    notes=data.get("notes", "")
                )
                trip = store.create_captain_trip(req_trip)

                await manager.broadcast({
                    "type": "CAPTAIN_TRIP_CREATED",
                    "trip": trip
                })

            # 3. CAPTAIN SUBMIT BID ON PASSENGER REQUEST
            elif msg_type == "SUBMIT_BID":
                ride_id = data["ride_id"]
                bid = store.add_bid(
                    ride_id=ride_id,
                    captain_name=data.get("captain_name", "Captain"),
                    captain_avatar=data.get("captain_avatar", "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=150&q=80"),
                    phone=data.get("phone", ""),
                    vehicle=data.get("vehicle", "Vehicle"),
                    rating=float(data.get("rating", 5.0)),
                    trips_count=int(data.get("trips_count", 0)),
                    amount=int(data["amount"]),
                    eta_mins=int(data.get("eta_mins", 5)),
                    distance_km=float(data.get("distance_km", 3.2)),
                    car_image=data.get("car_image")
                )
                
                if bid:
                    ride = store.get_ride(ride_id)
                    await manager.broadcast({
                        "type": "BID_RECEIVED",
                        "ride_id": ride_id,
                        "bid": bid,
                        "all_bids": ride["bids"],
                        "ride": ride
                    })

            # 4. PASSENGER ACCEPTS BID
            elif msg_type == "ACCEPT_BID":
                ride_id = data["ride_id"]
                bid_id = data["bid_id"]
                ride = store.accept_bid(ride_id, bid_id)
                if ride:
                    await manager.broadcast({
                        "type": "BID_ACCEPTED",
                        "ride_id": ride_id,
                        "bid_id": bid_id,
                        "ride": ride
                    })
                    if store.simulator_active:
                        asyncio.create_task(simulate_ride_progress(ride_id))

            # 5. UPDATE RIDE STATUS
            elif msg_type == "UPDATE_STATUS":
                ride_id = data["ride_id"]
                status = data["status"]
                ride = store.update_status(ride_id, status)
                if ride:
                    await manager.broadcast({
                        "type": "RIDE_STATUS_UPDATED",
                        "ride_id": ride_id,
                        "status": status,
                        "ride": ride
                    })

            # 6. CAPTAIN LIVE GPS LOCATION TRANSMISSION
            elif msg_type == "UPDATE_CAPTAIN_LOCATION":
                c_id = data["captain_id"]
                c_name = data.get("captain_name", "Captain")
                lat = float(data["lat"])
                lng = float(data["lng"])
                vehicle = data.get("vehicle", "Toyota Corolla")
                r_id = data.get("ride_id")
                
                store.update_captain_location(c_id, c_name, lat, lng, vehicle, r_id)
                await manager.broadcast({
                    "type": "CAPTAIN_LOCATION_UPDATED",
                    "captain_id": c_id,
                    "captain_name": c_name,
                    "ride_id": r_id,
                    "lat": lat,
                    "lng": lng,
                    "vehicle": vehicle,
                    "updated_at": time.time()
                })

            # 6b. PASSENGER LIVE PICKUP LOCATION (shared until pickup; cleared with active=false)
            elif msg_type == "UPDATE_PASSENGER_LOCATION":
                key = str(data.get("passenger_key") or "").strip()
                if key:
                    if data.get("active") is False:
                        store.passenger_locations.pop(key, None)
                        await manager.broadcast({"type": "PASSENGER_LOCATION_CLEARED", "passenger_key": key})
                    else:
                        loc = {
                            "passenger_key": key,
                            "passenger_name": data.get("passenger_name", "Passenger"),
                            "lat": float(data["lat"]),
                            "lng": float(data["lng"]),
                            "booking_ids": data.get("booking_ids") or [],
                            "ride_id": data.get("ride_id"),
                            "trip_id": data.get("trip_id"),
                            "office_route_id": data.get("office_route_id"),   # office ride-day sharing
                            "sub_id": data.get("sub_id"),
                            "updated_at": time.time(),
                            "last_updated": time.strftime("%H:%M:%S")
                        }
                        store.passenger_locations[key] = loc
                        await manager.broadcast(dict(loc, type="PASSENGER_LOCATION_UPDATED"))

            # 6c. IN-APP CHAT (Captain ↔ Passenger) — saved to DB, relayed live
            elif msg_type == "SEND_CHAT":
                thread_id = str(data.get("thread_id") or "").strip()[:200]
                text = str(data.get("text") or "").strip()[:500]
                if thread_id and text:
                    msg = {
                        "id": f"MSG-{uuid.uuid4().hex[:12]}",
                        "thread_id": thread_id,
                        "sender_role": data.get("sender_role", "PASSENGER"),
                        "sender_name": data.get("sender_name", ""),
                        "sender_key": data.get("sender_key", ""),
                        "text": text,
                        "created_at": time.time()
                    }
                    try:
                        save_chat_message(msg)
                    except Exception as e:
                        logger.warning(f"Chat save failed: {e}")
                    # client_id lets the sender swap its instant "sending…" bubble for the saved one
                    await manager.broadcast(dict(msg, type="CHAT_MESSAGE", client_id=data.get("client_id")))

            # 6d. CHAT LIVE SIGNALS — typing…, seen ✓✓, online presence (relayed only, not stored)
            elif msg_type in ("CHAT_TYPING", "CHAT_SEEN", "CHAT_PRESENCE"):
                thread_id = str(data.get("thread_id") or "").strip()[:200]
                if thread_id:
                    await manager.broadcast({
                        "type": msg_type,
                        "thread_id": thread_id,
                        "sender_role": data.get("sender_role", ""),
                        "sender_name": data.get("sender_name", ""),
                        "ts": time.time()
                    })

            # 7. TOGGLE SIMULATOR
            elif msg_type == "TOGGLE_SIMULATOR":
                store.simulator_active = bool(data["active"])
                await manager.broadcast({
                    "type": "SIMULATOR_TOGGLED",
                    "active": store.simulator_active
                })

    except WebSocketDisconnect:
        manager.disconnect(websocket)

# --- SERVE FRONTEND HTML UI ---

static_dir = Path(__file__).parent.parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# --- SECURE ADMIN DASHBOARD API ---

ADMIN_SECRET_KEY = os.getenv("ADMIN_SECRET_KEY", "Zafrankhattak@87255").strip()

def check_admin_auth(authorization: Optional[str] = Header(None)):
    """Validates the Admin Bearer token."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Admin authorization header required")
    token = authorization.replace("Bearer ", "").strip()
    if token != ADMIN_SECRET_KEY:
        raise HTTPException(status_code=403, detail="Invalid admin security passkey")
    return True

@app.post("/api/admin/login")
def admin_login(req: AdminLoginRequest):
    """Authenticate admin with security passkey."""
    if req.secret_key.strip() != ADMIN_SECRET_KEY:
        raise HTTPException(status_code=401, detail="Incorrect Admin Security Key")
    log_audit_event("ADMIN_LOGIN_SUCCESS", "ADMIN", None, "Admin signed into dashboard", "system")
    return {
        "status": "success",
        "token": ADMIN_SECRET_KEY,
        "message": "Admin authorization granted"
    }

@app.get("/api/admin/stats")
def admin_get_stats(authorization: Optional[str] = Header(None)):
    """Retrieve real-time KPI metrics."""
    check_admin_auth(authorization)
    
    users = db_fetch_all("SELECT role FROM users")
    rides = db_fetch_all("SELECT status FROM rides")
    
    total_users = len(users)
    passengers = sum(1 for u in users if u.get("role") == "PASSENGER")
    captains = sum(1 for u in users if u.get("role") == "CAPTAIN")
    
    total_rides = len(rides)
    active_rides = sum(1 for r in rides if r.get("status") in ("OPEN", "BIDDING", "ACCEPTED", "EN_ROUTE", "SEARCHING"))
    completed_rides = sum(1 for r in rides if r.get("status") == "COMPLETED")
    
    return {
        "live_online_users": len(manager.active_connections),
        "total_users": total_users,
        "total_passengers": passengers,
        "total_captains": captains,
        "total_rides": total_rides,
        "active_rides": active_rides,
        "completed_rides": completed_rides,
        "simulator_active": store.simulator_active
    }

@app.get("/api/admin/users")
def admin_get_users(authorization: Optional[str] = Header(None)):
    """Retrieve full user directory with verification status and documents."""
    check_admin_auth(authorization)
    rows = db_fetch_all("SELECT id, role, name, email, phone, city, vehicle, plate_number, cnic, avatar, car_image, cnic_image, email_verified, phone_verified, rating, created_at FROM users ORDER BY created_at DESC")
    return rows

@app.get("/api/admin/rides")
def admin_get_rides(authorization: Optional[str] = Header(None)):
    """Retrieve all rides with bids and real-time status."""
    check_admin_auth(authorization)
    return store.get_all_rides()

@app.get("/api/admin/audit-logs")
def admin_get_audit_logs(authorization: Optional[str] = Header(None)):
    """Retrieve compliance and activity audit logs."""
    check_admin_auth(authorization)
    logs = db_fetch_all("SELECT * FROM audit_logs ORDER BY timestamp DESC LIMIT 300")
    return logs

@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/", response_class=HTMLResponse)
@app.get("/Admin", response_class=HTMLResponse)
@app.get("/Admin/", response_class=HTMLResponse)
def serve_admin_portal():
    admin_file = static_dir / "admin.html"
    if admin_file.exists():
        return FileResponse(
            str(admin_file),
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return HTMLResponse("<h1>Ghar Chalain Operations Portal</h1><p>admin.html missing.</p>")

@app.get("/", response_class=HTMLResponse)
def index():
    html_file = static_dir / "index.html"
    if html_file.exists():
        return FileResponse(
            str(html_file),
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return HTMLResponse("<h1>Ghar Chalain Real-Time Carpool Engine</h1><p>Frontend file missing.</p>")
