def safe_created_at(val) -> float:
    if val is None:
        return 0.0
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0

import os
import time
import sqlite3
import json
import logging
import uuid
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
import bcrypt

logger = logging.getLogger("safar.database")

# Detect PostgreSQL (Supabase) or fallback to SQLite
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

IS_POSTGRES = bool(DATABASE_URL and DATABASE_URL.startswith("postgresql://"))

custom_db = os.getenv("DATABASE_PATH")
if custom_db:
    DB_PATH = Path(custom_db)
else:
    DB_PATH = Path(__file__).parent.parent / "safar_marketplace.db"

if IS_POSTGRES:
    logger.info("Using PostgreSQL (Supabase) production database engine.")
else:
    logger.info(f"Using local SQLite database engine at: {DB_PATH}")

def get_db_connection():
    """Returns an active database connection depending on the environment with retry."""
    global IS_POSTGRES
    if IS_POSTGRES:
        import psycopg2
        for attempt in range(3):
            try:
                return psycopg2.connect(DATABASE_URL)
            except Exception as e:
                if attempt == 2:
                    logger.warning(f"PostgreSQL connection failed: {e}. Falling back to local SQLite database.")
                    IS_POSTGRES = False
                    conn = sqlite3.connect(DB_PATH)
                    conn.row_factory = sqlite3.Row
                    return conn
                time.sleep(0.5)
    else:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn

def prepare_sql(sql: str) -> str:
    """Translates parameter placeholders between SQLite (?) and PostgreSQL (%s)."""
    if IS_POSTGRES:
        return sql.replace("?", "%s")
    return sql

def db_execute(sql: str, params=()):
    """Execute a write statement with automatic translation and connection cleanup."""
    conn = get_db_connection()
    cursor = conn.cursor()
    query = prepare_sql(sql)
    cursor.execute(query, params)
    conn.commit()
    conn.close()

def db_fetch_all(sql: str, params=()) -> List[dict]:
    """Fetch all rows as dictionary records."""
    conn = get_db_connection()
    if IS_POSTGRES:
        import psycopg2.extras
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    else:
        cursor = conn.cursor()
    query = prepare_sql(sql)
    cursor.execute(query, params)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def db_fetch_one(sql: str, params=()) -> Optional[dict]:
    """Fetch a single record as a dictionary."""
    conn = get_db_connection()
    if IS_POSTGRES:
        import psycopg2.extras
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    else:
        cursor = conn.cursor()
    query = prepare_sql(sql)
    cursor.execute(query, params)
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False

def init_db():
    """Initialize database schema for users, rides, captain trips, bids, and compliance audit logs."""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Table: users
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        phone TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        city TEXT DEFAULT 'Lahore',
        vehicle TEXT,
        plate_number TEXT,
        cnic TEXT,
        avatar TEXT,
        car_image TEXT,
        cnic_image TEXT,
        email_verified INTEGER DEFAULT 0,
        phone_verified INTEGER DEFAULT 0,
        rating REAL DEFAULT 5.0,
        created_at TEXT NOT NULL
    );
    """)

    # Table: email_otps
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS email_otps (
        email TEXT PRIMARY KEY,
        otp_code TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        verified INTEGER DEFAULT 0
    );
    """)
    
    # Table: rides (Passenger requests)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS rides (
        id TEXT PRIMARY KEY,
        pickup_name TEXT,
        pickup_lat REAL,
        pickup_lng REAL,
        destination_name TEXT,
        destination_lat REAL,
        destination_lng REAL,
        passenger_name TEXT,
        passenger_phone TEXT,
        passenger_offer INTEGER,
        vehicle_category TEXT,
        passenger_seats INTEGER,
        distance_km REAL,
        estimated_duration_mins INTEGER,
        status TEXT,
        notes TEXT,
        created_at TEXT,
        accepted_bid_json TEXT
    );
    """)

    # Table: captain_trips (Captain scheduled routes)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS captain_trips (
        id TEXT PRIMARY KEY,
        origin_name TEXT,
        origin_lat REAL,
        origin_lng REAL,
        destination_name TEXT,
        destination_lat REAL,
        destination_lng REAL,
        captain_name TEXT,
        captain_avatar TEXT,
        phone TEXT,
        vehicle TEXT,
        car_image TEXT,
        rating REAL,
        departure_time TEXT,
        available_seats INTEGER,
        seat_price INTEGER,
        notes TEXT,
        created_at TEXT
    );
    """)

    # Table: bids
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS bids (
        id TEXT PRIMARY KEY,
        ride_id TEXT,
        captain_name TEXT,
        captain_avatar TEXT,
        phone TEXT,
        vehicle TEXT,
        car_image TEXT,
        rating REAL,
        trips_count INTEGER,
        amount INTEGER,
        eta_mins INTEGER,
        distance_km REAL,
        timestamp TEXT
    );
    """)

    # Table: audit_logs (Government / Regulatory Audit Compliance Trail)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS audit_logs (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        user_id TEXT,
        ride_id TEXT,
        details TEXT,
        ip_address TEXT,
        timestamp TEXT NOT NULL
    );
    """)

    # Table: trip_bookings (Passenger seat reservations and counter-bids on Captain routes)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS trip_bookings (
        id TEXT PRIMARY KEY,
        trip_id TEXT NOT NULL,
        passenger_id TEXT,
        passenger_name TEXT,
        passenger_phone TEXT,
        passenger_avatar TEXT,
        seats INTEGER DEFAULT 1,
        amount INTEGER NOT NULL,
        status TEXT DEFAULT 'PENDING',
        timestamp TEXT
    );
    """)

    # Table: reviews (rating + comment after a trip; Captain ⇄ Passenger)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS reviews (
        id TEXT PRIMARY KEY,
        reviewer_id TEXT,
        reviewer_name TEXT,
        reviewer_avatar TEXT,
        reviewer_role TEXT,
        target_id TEXT NOT NULL,
        rating INTEGER NOT NULL,
        text TEXT,
        trip_ref TEXT,
        created_at REAL
    );
    """)

    # Table: chat_messages (in-app Captain ↔ Passenger chat, one thread per ride / passenger-on-route)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS chat_messages (
        id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        sender_role TEXT,
        sender_name TEXT,
        sender_key TEXT,
        text TEXT NOT NULL,
        created_at REAL
    );
    """)

    # Safe column migrations for Postgres & SQLite
    if IS_POSTGRES:
        for stmt in [
            'ALTER TABLE users ADD COLUMN IF NOT EXISTS car_image TEXT',
            'ALTER TABLE users ADD COLUMN IF NOT EXISTS cnic_image TEXT',
            'ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified INTEGER DEFAULT 0',
            'ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_verified INTEGER DEFAULT 0',
            'ALTER TABLE bids ADD COLUMN IF NOT EXISTS car_image TEXT',
            'ALTER TABLE bids ADD COLUMN IF NOT EXISTS created_at REAL',
            'ALTER TABLE trip_bookings ADD COLUMN IF NOT EXISTS created_at REAL',
            'ALTER TABLE captain_trips ADD COLUMN IF NOT EXISTS car_image TEXT',
            'ALTER TABLE users ADD COLUMN IF NOT EXISTS profile_json TEXT',
            'ALTER TABLE reviews ADD COLUMN IF NOT EXISTS tags TEXT',
        ]:
            try:
                cursor.execute(stmt)
            except Exception:
                pass
    else:
        cursor.execute("PRAGMA table_info(users)")
        user_cols = [c[1] for c in cursor.fetchall()]
        if "car_image" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN car_image TEXT")
        if "cnic_image" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN cnic_image TEXT")
        if "email_verified" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0")
        if "phone_verified" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN phone_verified INTEGER DEFAULT 0")
        if "profile_json" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN profile_json TEXT")

        cursor.execute("PRAGMA table_info(reviews)")
        review_cols = [c[1] for c in cursor.fetchall()]
        if "tags" not in review_cols:
            cursor.execute("ALTER TABLE reviews ADD COLUMN tags TEXT")

        cursor.execute("PRAGMA table_info(bids)")
        bid_cols = [c[1] for c in cursor.fetchall()]
        if "car_image" not in bid_cols:
            cursor.execute("ALTER TABLE bids ADD COLUMN car_image TEXT")
        if "created_at" not in bid_cols:
            cursor.execute("ALTER TABLE bids ADD COLUMN created_at REAL")

        cursor.execute("PRAGMA table_info(trip_bookings)")
        booking_cols = [c[1] for c in cursor.fetchall()]
        if "created_at" not in booking_cols:
            cursor.execute("ALTER TABLE trip_bookings ADD COLUMN created_at REAL")

        cursor.execute("PRAGMA table_info(captain_trips)")
        trip_cols = [c[1] for c in cursor.fetchall()]
        if "car_image" not in trip_cols:
            cursor.execute("ALTER TABLE captain_trips ADD COLUMN car_image TEXT")

    conn.commit()
    conn.close()

def log_audit_event(event_type: str, user_id: Optional[str] = None, ride_id: Optional[str] = None, details: Optional[str] = None, ip_address: Optional[str] = None):
    """Record an audit trail log for governmental/regulatory compliance."""
    log_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
    timestamp = datetime.utcnow().isoformat()
    try:
        db_execute("""
        INSERT INTO audit_logs (id, event_type, user_id, ride_id, details, ip_address, timestamp)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (log_id, event_type, user_id, ride_id, details or "", ip_address or "127.0.0.1", timestamp))
    except Exception as e:
        logger.error(f"Failed to record audit log: {e}")

def save_ride(ride: dict):
    db_execute("DELETE FROM rides WHERE id = ?", (ride["id"],))
    db_execute("""
    INSERT INTO rides (
        id, pickup_name, pickup_lat, pickup_lng, destination_name, destination_lat, destination_lng,
        passenger_name, passenger_phone, passenger_offer, vehicle_category, passenger_seats,
        distance_km, estimated_duration_mins, status, notes, created_at, accepted_bid_json
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        ride["id"],
        ride["pickup"]["name"], ride["pickup"]["lat"], ride["pickup"]["lng"],
        ride["destination"]["name"], ride["destination"]["lat"], ride["destination"]["lng"],
        ride["passenger_name"], ride["passenger_phone"], ride["passenger_offer"],
        ride["vehicle_category"], ride["passenger_seats"], ride["distance_km"],
        ride["estimated_duration_mins"], ride["status"], ride["notes"],
        ride["created_at"], json.dumps(ride.get("accepted_bid")) if ride.get("accepted_bid") else None
    ))

def save_captain_trip(trip: dict):
    db_execute("DELETE FROM captain_trips WHERE id = ?", (trip["id"],))
    db_execute("""
    INSERT INTO captain_trips (
        id, origin_name, origin_lat, origin_lng, destination_name, destination_lat, destination_lng,
        captain_name, captain_avatar, phone, vehicle, car_image, rating, departure_time, available_seats, seat_price, notes, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        trip["id"], trip["origin"]["name"], trip["origin"]["lat"], trip["origin"]["lng"],
        trip["destination"]["name"], trip["destination"]["lat"], trip["destination"]["lng"],
        trip["captain_name"], trip["captain_avatar"], trip["phone"], trip["vehicle"],
        trip.get("car_image"), trip["rating"], trip["departure_time"], trip["available_seats"], trip["seat_price"],
        trip["notes"], trip["created_at"]
    ))

def delete_captain_trip(trip_id: str):
    db_execute("DELETE FROM captain_trips WHERE id = ?", (trip_id,))

def delete_bid(bid_id: str):
    db_execute("DELETE FROM bids WHERE id = ?", (bid_id,))

def save_bid(bid: dict):
    db_execute("DELETE FROM bids WHERE id = ?", (bid["id"],))
    db_execute("""
    INSERT INTO bids (
        id, ride_id, captain_name, captain_avatar, phone, vehicle, car_image, rating, trips_count, amount, eta_mins, distance_km, timestamp, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        bid["id"], bid["ride_id"], bid["captain_name"], bid["captain_avatar"], bid["phone"],
        bid["vehicle"], bid.get("car_image"), bid["rating"], bid["trips_count"], bid["amount"], bid["eta_mins"],
        bid["distance_km"], bid["timestamp"], bid.get("created_at") or time.time()
    ))

def load_all_rides() -> List[dict]:
    rows = db_fetch_all("SELECT * FROM rides")
    all_bids = db_fetch_all("SELECT * FROM bids")
    bids_by_ride = {}
    for b in all_bids:
        b["created_at"] = safe_created_at(b.get("created_at"))
        bids_by_ride.setdefault(b["ride_id"], []).append(b)
    rides = []
    
    for r in rows:
        bids = bids_by_ride.get(r["id"], [])
        accepted_bid = json.loads(r["accepted_bid_json"]) if r.get("accepted_bid_json") else None
        
        pickup_obj = {"name": r["pickup_name"], "lat": r["pickup_lat"], "lng": r["pickup_lng"]}
        ride_dict = {
            "id": r["id"],
            "pickup": pickup_obj,
            "origin": pickup_obj,
            "destination": {"name": r["destination_name"], "lat": r["destination_lat"], "lng": r["destination_lng"]},
            "passenger_name": r["passenger_name"],
            "passenger_phone": r["passenger_phone"],
            "passenger_offer": r["passenger_offer"],
            "proposed_fare": r["passenger_offer"],
            "vehicle_category": r["vehicle_category"],
            "passenger_seats": r["passenger_seats"] or 1,
            "ride_type": "PRIVATE" if "PRIVATE" in (r.get("notes") or "").upper() else "SHARED",
            "departure_time": (r.get("notes") or "").split("•")[-1].strip() if "•" in (r.get("notes") or "") else "Today @ 5:00 PM",
            "distance_km": r["distance_km"],
            "estimated_duration_mins": r["estimated_duration_mins"],
            "status": r["status"],
            "notes": r.get("notes") or "",
            "created_at": r["created_at"],
            "bids": bids,
            "accepted_bid": accepted_bid
        }
        rides.append(ride_dict)

    return rides

def save_trip_booking(booking: dict):
    db_execute("DELETE FROM trip_bookings WHERE id = ?", (booking["id"],))
    db_execute("""
    INSERT INTO trip_bookings (
        id, trip_id, passenger_id, passenger_name, passenger_phone, passenger_avatar, seats, amount, status, timestamp, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        booking["id"], booking["trip_id"], booking.get("passenger_id"),
        booking["passenger_name"], booking["passenger_phone"], booking.get("passenger_avatar"),
        booking.get("seats", 1), booking["amount"], booking.get("status", "PENDING"),
        booking.get("timestamp"), booking.get("created_at") or time.time()
    ))

def update_trip_booking_status(booking_id: str, status: str):
    db_execute("UPDATE trip_bookings SET status = ? WHERE id = ?", (status, booking_id))

def update_captain_trip_seats(trip_id: str, seats: int):
    db_execute("UPDATE captain_trips SET available_seats = ? WHERE id = ?", (seats, trip_id))

def load_all_captain_trips() -> List[dict]:
    rows = db_fetch_all("SELECT * FROM captain_trips")
    all_bookings = db_fetch_all("SELECT * FROM trip_bookings")
    bookings_by_trip = {}
    for b in all_bookings:
        b["created_at"] = safe_created_at(b.get("created_at"))
        bookings_by_trip.setdefault(b["trip_id"], []).append(b)
    trips = []
    
    for t in rows:
        bookings = bookings_by_trip.get(t["id"], [])
        trip_dict = {
            "id": t["id"],
            "origin": {"name": t["origin_name"], "lat": t["origin_lat"], "lng": t["origin_lng"]},
            "destination": {"name": t["destination_name"], "lat": t["destination_lat"], "lng": t["destination_lng"]},
            "captain_name": t["captain_name"],
            "captain_avatar": t["captain_avatar"],
            "phone": t["phone"],
            "vehicle": t["vehicle"],
            "car_image": t.get("car_image"),
            "rating": t["rating"],
            "departure_time": t["departure_time"],
            "available_seats": t["available_seats"],
            "seat_price": t["seat_price"],
            "ride_type": "PRIVATE" if "PRIVATE" in (t.get("notes") or "").upper() else "SHARED",
            "notes": t.get("notes") or "",
            "created_at": t["created_at"],
            "bookings": bookings
        }
        live = [b for b in bookings if b.get("status") in ("ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED", "COMPLETED")]
        if live and all(b.get("status") == "COMPLETED" for b in live):
            trip_dict["status"] = "COMPLETED"  # finished route (all passengers dropped off)
        trips.append(trip_dict)

    return trips

def create_user_in_db(user_data: dict) -> dict:
    db_execute("""
    INSERT INTO users (
        id, role, name, email, phone, password_hash, city, vehicle, plate_number, cnic, avatar, car_image, cnic_image, email_verified, phone_verified, rating, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        user_data["id"],
        user_data["role"],
        user_data["name"],
        user_data["email"].lower().strip(),
        user_data["phone"].strip(),
        user_data["password_hash"],
        user_data.get("city", "Lahore"),
        user_data.get("vehicle"),
        user_data.get("plate_number"),
        user_data.get("cnic"),
        user_data.get("avatar") or "https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?auto=format&fit=crop&w=160&q=80",
        user_data.get("car_image"),
        user_data.get("cnic_image"),
        1 if user_data.get("email_verified") else 0,
        1 if user_data.get("phone_verified") else 0,
        user_data.get("rating", 5.0),
        user_data["created_at"]
    ))
    return user_data

def normalize_phone_digits(phone: str) -> str:
    clean = re.sub(r'\D', '', phone or '')
    if clean.startswith('0'):
        clean = '92' + clean[1:]
    return clean

def get_user_by_phone(phone: str) -> Optional[dict]:
    if not phone:
        return None
    raw = phone.strip()
    # 1. Exact match
    res = db_fetch_one("SELECT * FROM users WHERE phone = ?", (raw,))
    if res:
        return res
    # 2. Normalized digits match across all users
    digits = normalize_phone_digits(raw)
    if digits:
        for u in db_fetch_all("SELECT * FROM users"):
            if normalize_phone_digits(u.get("phone", "")) == digits:
                return u
    return None

def get_user_by_identifier(identifier: str) -> Optional[dict]:
    clean_id = identifier.lower().strip()
    phone_match = get_user_by_phone(identifier)
    if phone_match:
        return phone_match
    return db_fetch_one(
        "SELECT * FROM users WHERE LOWER(email) = ?",
        (clean_id,)
    )

def get_user_by_id(user_id: str) -> Optional[dict]:
    return db_fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))

def update_user_in_db(user_id: str, updates: dict) -> Optional[dict]:
    allowed = ["role", "name", "email", "city", "vehicle", "plate_number", "cnic", "avatar", "car_image", "cnic_image", "profile_json"]
    fields = []
    values = []
    for k, v in updates.items():
        if k in allowed:
            fields.append(f"{k} = ?")
            values.append(v)
    if not fields:
        return get_user_by_id(user_id)
    values.append(user_id)
    db_execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", tuple(values))
    return get_user_by_id(user_id)



def save_chat_message(msg: dict):
    db_execute("""
    INSERT INTO chat_messages (id, thread_id, sender_role, sender_name, sender_key, text, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (msg["id"], msg["thread_id"], msg.get("sender_role"), msg.get("sender_name"),
          msg.get("sender_key"), msg["text"], msg.get("created_at") or time.time()))


def load_chat_messages(thread_id: str, limit: int = 200) -> List[dict]:
    rows = db_fetch_all(
        "SELECT * FROM chat_messages WHERE thread_id = ? ORDER BY created_at ASC", (thread_id,)
    )
    return rows[-limit:]


# ---------------- REVIEWS ----------------
def save_review(review: dict):
    db_execute("""
    INSERT INTO reviews (id, reviewer_id, reviewer_name, reviewer_avatar, reviewer_role, target_id, rating, text, trip_ref, created_at, tags)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (review["id"], review.get("reviewer_id"), review.get("reviewer_name"), review.get("reviewer_avatar"),
          review.get("reviewer_role"), review["target_id"], int(review["rating"]), review.get("text") or "",
          review.get("trip_ref") or "", review.get("created_at") or time.time(), json.dumps(review.get("tags") or [])))


def review_exists(reviewer_id: str, target_id: str, trip_ref: str) -> bool:
    row = db_fetch_one("SELECT id FROM reviews WHERE reviewer_id = ? AND target_id = ? AND trip_ref = ?",
                       (reviewer_id, target_id, trip_ref))
    return bool(row)


def get_reviews_for(target_id: str, limit: int = 30) -> List[dict]:
    rows = db_fetch_all("SELECT * FROM reviews WHERE target_id = ? ORDER BY created_at DESC", (target_id,))
    return rows[:limit]


def get_review_summary(target_id: str) -> dict:
    rows = db_fetch_all("SELECT rating FROM reviews WHERE target_id = ?", (target_id,))
    if not rows:
        return {"avg": None, "count": 0}
    vals = [int(r["rating"]) for r in rows]
    return {"avg": round(sum(vals) / len(vals), 1), "count": len(vals)}


def get_review_tag_counts(target_id: str) -> dict:
    counts = {}
    for r in db_fetch_all("SELECT tags FROM reviews WHERE target_id = ?", (target_id,)):
        try:
            for t in json.loads(r.get("tags") or "[]"):
                counts[t] = counts.get(t, 0) + 1
        except Exception:
            pass
    return counts
