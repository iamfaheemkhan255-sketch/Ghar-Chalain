import math
import time
import random
import logging
from typing import Dict, List, Optional
from backend.models import Ride, Bid, Location, RideStatus, CreateRideRequest, CreateCaptainTripRequest
from backend.database import (
    init_db, save_ride, save_bid, delete_bid, save_captain_trip, delete_captain_trip,
    load_all_rides, load_all_captain_trips, save_trip_booking,
    update_trip_booking_status, update_captain_trip_seats
)

logger = logging.getLogger("safar.store")

PAKISTAN_CITIES: Dict[str, dict] = {
    "Lahore": {"lat": 31.5204, "lng": 74.3587, "province": "Punjab"},
    "Islamabad": {"lat": 33.6844, "lng": 73.0479, "province": "Federal"},
    "Rawalpindi": {"lat": 33.5651, "lng": 73.0169, "province": "Punjab"},
    "Karachi": {"lat": 24.8607, "lng": 67.0011, "province": "Sindh"},
    "Faisalabad": {"lat": 31.4504, "lng": 73.1350, "province": "Punjab"},
    "Multan": {"lat": 30.1575, "lng": 71.5249, "province": "Punjab"},
    "Peshawar": {"lat": 34.0151, "lng": 71.5249, "province": "KPK"},
    "Quetta": {"lat": 30.1798, "lng": 66.9750, "province": "Balochistan"},
    "Murree": {"lat": 33.9070, "lng": 73.3943, "province": "Punjab"},
    "Sialkot": {"lat": 32.4945, "lng": 74.5229, "province": "Punjab"},
    "Gujranwala": {"lat": 32.1877, "lng": 74.1945, "province": "Punjab"},
    "Hyderabad": {"lat": 25.3960, "lng": 68.3578, "province": "Sindh"},
}

def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(R * c, 1)

def safe_created_at(val) -> float:
    if val is None:
        return 0.0
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0

class MarketplaceStore:
    def __init__(self):
        init_db()
        self.rides: Dict[str, dict] = {}
        self.captain_trips: Dict[str, dict] = {}
        self.captain_locations: Dict[str, dict] = {}
        # Live passenger pickup locations (shared only while a seat/ride is confirmed, until pickup)
        self.passenger_locations: Dict[str, dict] = {}
        self.ride_counter: int = 1000
        self.trip_counter: int = 3000
        self.bid_counter: int = 5000
        self.booking_counter: int = 7000
        self.simulator_active: bool = False
        self.load_from_database()

    def load_from_database(self):
        saved_rides = load_all_rides()
        TERMINAL_STATUSES = {"CANCELLED", "COMPLETED", "EXPIRED"}
        if saved_rides:
            for r in saved_rides:
                # Skip terminal rides - they don't need to be in memory
                if r.get("status") in TERMINAL_STATUSES:
                    # Still track the counter so IDs don't collide
                    try:
                        num = int(r["id"].split("-")[1])
                        if num > self.ride_counter:
                            self.ride_counter = num
                    except Exception:
                        pass
                    continue
                self.rides[r["id"]] = r
                try:
                    num = int(r["id"].split("-")[1])
                    if num > self.ride_counter:
                        self.ride_counter = num
                except Exception:
                    pass

        saved_trips = load_all_captain_trips()
        if saved_trips:
            for t in saved_trips:
                t.setdefault("bookings", [])
                self.captain_trips[t["id"]] = t
                try:
                    tnum = int(t["id"].split("-")[1])
                    if tnum > self.trip_counter:
                        self.trip_counter = tnum
                except Exception:
                    pass
                for b in t.get("bookings", []):
                    try:
                        bnum = int(b["id"].split("-")[1])
                        if bnum > self.booking_counter:
                            self.booking_counter = bnum
                    except Exception:
                        pass

    def clean_expired_bids(self):
        now = time.time()
        for r in self.rides.values():
            if r.get("status") not in ["ACCEPTED", "COMPLETED", "CANCELLED"]:
                active_bids = []
                for b in r.get("bids", []):
                    c_at = safe_created_at(b.get("created_at"))
                    # If valid timestamp and active (< 60s)
                    if c_at > 0 and (now - c_at < 60):
                        active_bids.append(b)
                    elif c_at > now:
                        # Clock skew safety - keep for up to 60s
                        active_bids.append(b)
                    else:
                        # Expired: permanently delete from DB
                        try:
                            delete_bid(b.get("id"))
                        except Exception:
                            pass
                r["bids"] = active_bids
        for t in self.captain_trips.values():
            if "bookings" in t:
                active_bookings = []
                for b in t.get("bookings", []):
                    if b.get("status") != "PENDING":
                        active_bookings.append(b)
                    else:
                        c_at = safe_created_at(b.get("created_at"))
                        if c_at > 0 and (now - c_at < 60):
                            active_bookings.append(b)
                t["bookings"] = active_bookings

    def get_all_rides(self) -> List[dict]:
        self.clean_expired_bids()
        TERMINAL = {"CANCELLED", "COMPLETED", "EXPIRED"}
        return [r for r in self.rides.values() if r.get("status") not in TERMINAL]

    def get_all_captain_trips(self) -> List[dict]:
        self.clean_expired_bids()
        return list(self.captain_trips.values())

    def get_ride(self, ride_id: str) -> Optional[dict]:
        self.clean_expired_bids()
        return self.rides.get(ride_id)

    def create_ride(self, req: CreateRideRequest) -> dict:
        self.ride_counter += 1
        ride_id = f"RIDE-{self.ride_counter}"

        pickup_name = req.pickup_name or req.origin_city or "Lahore"
        dest_name = req.destination_name or req.dest_city or "Islamabad"
        offer = req.offer_amount if req.offer_amount is not None else (req.proposed_fare if req.proposed_fare is not None else 3000)

        p_coords = PAKISTAN_CITIES.get(pickup_name, {"lat": 31.5204, "lng": 74.3587})
        d_coords = PAKISTAN_CITIES.get(dest_name, {"lat": 33.6844, "lng": 73.0479})

        pickup_lat = req.pickup_lat if req.pickup_lat is not None else p_coords["lat"]
        pickup_lng = req.pickup_lng if req.pickup_lng is not None else p_coords["lng"]
        dest_lat = req.destination_lat if req.destination_lat is not None else d_coords["lat"]
        dest_lng = req.destination_lng if req.destination_lng is not None else d_coords["lng"]

        dist_km = haversine_distance(pickup_lat, pickup_lng, dest_lat, dest_lng)
        est_duration = max(15, int((dist_km / 65.0) * 60))

        pickup_obj = {"name": pickup_name, "lat": pickup_lat, "lng": pickup_lng}
        dest_obj = {"name": dest_name, "lat": dest_lat, "lng": dest_lng}

        ride_dict = {
            "id": ride_id,
            "pickup": pickup_obj,
            "origin": pickup_obj,
            "destination": dest_obj,
            "passenger_id": req.passenger_id,
            "passenger_name": req.passenger_name,
            "passenger_phone": req.passenger_phone,
            "passenger_offer": int(offer),
            "proposed_fare": int(offer),
            "vehicle_category": req.vehicle_category,
            "passenger_seats": req.passenger_seats,
            "ride_type": getattr(req, "ride_type", "SHARED") or "SHARED",
            "departure_time": getattr(req, "departure_time", "Today @ 5:00 PM") or "Today @ 5:00 PM",
            "distance_km": dist_km,
            "estimated_duration_mins": est_duration,
            "status": RideStatus.OPEN.value,
            "bids": [],
            "accepted_bid": None,
            "created_at": time.strftime("%H:%M:%S"),
            "notes": req.notes or f"{getattr(req, 'ride_type', 'SHARED')} • {req.passenger_seats} seat(s) • {getattr(req, 'departure_time', 'Today @ 5:00 PM')}"
        }
        self.rides[ride_id] = ride_dict
        save_ride(ride_dict)
        return ride_dict

    def create_captain_trip(self, req: CreateCaptainTripRequest) -> dict:
        self.trip_counter += 1
        trip_id = f"TRIP-{self.trip_counter}"

        origin_name = req.origin_name or req.origin_city or "Lahore"
        dest_name = req.destination_name or req.dest_city or "Islamabad"
        phone = req.phone or "+92 300 1234567"
        vehicle = req.vehicle or "Toyota Corolla"

        o_coords = PAKISTAN_CITIES.get(origin_name, {"lat": 31.4700, "lng": 74.2400})
        d_coords = PAKISTAN_CITIES.get(dest_name, {"lat": 33.6900, "lng": 73.0300})

        o_lat = req.origin_lat if req.origin_lat is not None else o_coords["lat"]
        o_lng = req.origin_lng if req.origin_lng is not None else o_coords["lng"]
        d_lat = req.destination_lat if req.destination_lat is not None else d_coords["lat"]
        d_lng = req.destination_lng if req.destination_lng is not None else d_coords["lng"]

        trip_dict = {
            "id": trip_id,
            "origin": {"name": origin_name, "lat": o_lat, "lng": o_lng},
            "destination": {"name": dest_name, "lat": d_lat, "lng": d_lng},
            "origin_city": origin_name,
            "dest_city": dest_name,
            "captain_name": req.captain_name,
            "captain_avatar": "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=150&q=80",
            "phone": phone,
            "vehicle": vehicle,
            "car_image": req.car_image,
            "rating": req.rating or 4.9,
            "departure_time": req.departure_time,
            "available_seats": req.available_seats,
            "seat_price": req.seat_price,
            "ride_type": "PRIVATE" if (req.ride_type or "").upper() == "PRIVATE" else "SHARED",
            "notes": req.notes or "",
            "created_at": time.strftime("%H:%M:%S"),
            "bookings": []
        }
        self.captain_trips[trip_id] = trip_dict
        save_captain_trip(trip_dict)
        return trip_dict

    def add_bid(self, ride_id: str, captain_name: str, captain_avatar: str, phone: str, vehicle: str, rating: float, trips_count: int, amount: int, eta_mins: int, distance_km: float, car_image: Optional[str] = None) -> Optional[dict]:
        if ride_id not in self.rides:
            return None
        
        self.bid_counter += 1
        bid_dict = {
            "id": f"BID-{self.bid_counter}",
            "ride_id": ride_id,
            "captain_name": captain_name,
            "captain_avatar": captain_avatar,
            "phone": phone,
            "vehicle": vehicle,
            "car_image": car_image,
            "rating": rating,
            "trips_count": trips_count,
            "amount": amount,
            "eta_mins": eta_mins,
            "distance_km": distance_km,
            "timestamp": time.strftime("%H:%M:%S"),
            "created_at": time.time()
        }
        
        self.rides[ride_id]["bids"].append(bid_dict)
        self.rides[ride_id]["status"] = RideStatus.BIDDING.value
        
        save_bid(bid_dict)
        save_ride(self.rides[ride_id])
        return bid_dict

    def decline_bid(self, ride_id: str, bid_id: str) -> Optional[dict]:
        if ride_id not in self.rides:
            return None
        ride = self.rides[ride_id]
        removed_bid = None
        new_bids = []
        for b in ride.get("bids", []):
            if b.get("id") == bid_id:
                removed_bid = b
            else:
                new_bids.append(b)
        ride["bids"] = new_bids
        if not new_bids and ride.get("status") == RideStatus.BIDDING.value:
            ride["status"] = RideStatus.OPEN.value
        save_ride(ride)
        try:
            db_execute("DELETE FROM bids WHERE id = ?", (bid_id,))
        except Exception:
            pass
        return removed_bid

    def accept_bid(self, ride_id: str, bid_id: str) -> Optional[dict]:
        if ride_id not in self.rides:
            return None
        
        ride = self.rides[ride_id]
        target_bid = next((b for b in ride["bids"] if b["id"] == bid_id), None)
        if not target_bid and ride["bids"]:
            target_bid = ride["bids"][0]
            
        if target_bid:
            ride["status"] = RideStatus.ACCEPTED.value
            ride["accepted_bid"] = target_bid
            if "origin" not in ride and "pickup" in ride:
                ride["origin"] = ride["pickup"]
            if "proposed_fare" not in ride and "passenger_offer" in ride:
                ride["proposed_fare"] = ride["passenger_offer"]
            save_ride(ride)
            return ride
        return None

    def update_status(self, ride_id: str, status: str) -> Optional[dict]:
        if ride_id in self.rides:
            self.rides[ride_id]["status"] = status
            save_ride(self.rides[ride_id])
            return self.rides[ride_id]
        return None

    def cancel_ride(self, ride_id: str) -> Optional[dict]:
        if ride_id in self.rides:
            self.rides[ride_id]["status"] = "CANCELLED"
            save_ride(self.rides[ride_id])
            return self.rides[ride_id]
        return None

    def cancel_captain_trip(self, trip_id: str) -> bool:
        if trip_id in self.captain_trips:
            del self.captain_trips[trip_id]
            delete_captain_trip(trip_id)
            return True
        return False

    def add_trip_booking(self, trip_id: str, passenger_id: Optional[str], passenger_name: str, passenger_phone: str, passenger_avatar: Optional[str], seats: int, amount: int) -> Optional[dict]:
        if trip_id not in self.captain_trips:
            return None
        trip = self.captain_trips[trip_id]
        if "bookings" not in trip:
            trip["bookings"] = []
        
        self.booking_counter += 1
        booking = {
            "id": f"BOOK-{self.booking_counter}",
            "trip_id": trip_id,
            "passenger_id": passenger_id,
            "passenger_name": passenger_name,
            "passenger_phone": passenger_phone,
            "passenger_avatar": passenger_avatar or "https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?auto=format&fit=crop&w=160&q=80",
            "seats": seats,
            "amount": amount,
            "status": "PENDING",
            "timestamp": time.strftime("%H:%M:%S"),
            "created_at": time.time()
        }
        trip["bookings"].append(booking)
        save_trip_booking(booking)
        return booking

    def accept_trip_booking(self, trip_id: str, booking_id: str) -> Optional[dict]:
        if trip_id not in self.captain_trips:
            return None
        trip = self.captain_trips[trip_id]
        booking = next((b for b in trip.get("bookings", []) if b["id"] == booking_id), None)
        if not booking:
            return None
        if booking.get("status") != "PENDING":
            return {"error": f"Booking is already {booking.get('status')}"}
        if booking.get("seats", 1) > trip.get("available_seats", 0):
            return {"error": f"Not enough seats left on this route ({trip.get('available_seats', 0)} available)"}
        booking["status"] = "ACCEPTED"
        update_trip_booking_status(booking_id, "ACCEPTED")
        # Decrement available seats
        trip["available_seats"] = max(0, trip["available_seats"] - booking.get("seats", 1))
        update_captain_trip_seats(trip_id, trip["available_seats"])
        save_captain_trip(trip)
        return {"booking": booking, "trip": trip}

    def decline_trip_booking(self, trip_id: str, booking_id: str) -> Optional[dict]:
        if trip_id not in self.captain_trips:
            return None
        trip = self.captain_trips[trip_id]
        booking = next((b for b in trip.get("bookings", []) if b["id"] == booking_id), None)
        if not booking:
            return None
        booking["status"] = "DECLINED"
        update_trip_booking_status(booking_id, "DECLINED")
        return {"booking": booking, "trip": trip}

    def update_trip_booking_stage(self, trip_id: str, booking_id: str, status: str) -> Optional[dict]:
        if trip_id not in self.captain_trips:
            return None
        trip = self.captain_trips[trip_id]
        booking = next((b for b in trip.get("bookings", []) if b["id"] == booking_id), None)
        if not booking:
            return None
        booking["status"] = status
        update_trip_booking_status(booking_id, status)
        # Route is finished once every confirmed passenger has been dropped off
        live = [b for b in trip.get("bookings", []) if b.get("status") in ("ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP", "TRIP_STARTED", "COMPLETED")]
        if live and all(b.get("status") == "COMPLETED" for b in live):
            trip["status"] = "COMPLETED"
        save_captain_trip(trip)
        return {"booking": booking, "trip": trip}

    # ---- Extra seats on an existing confirmed booking (one booking per passenger per route) ----
    def _get_trip_booking(self, trip_id: str, booking_id: str):
        trip = self.captain_trips.get(trip_id)
        if not trip:
            return None, None
        booking = next((b for b in trip.get("bookings", []) if b["id"] == booking_id), None)
        return trip, booking

    def request_extra_seats(self, trip_id: str, booking_id: str, seats: int, amount: int) -> Optional[dict]:
        trip, booking = self._get_trip_booking(trip_id, booking_id)
        if not booking:
            return None
        if booking.get("status") not in ("ACCEPTED", "EN_ROUTE", "ARRIVED_PICKUP"):
            return {"error": "Extra seats can only be added before the trip starts"}
        if str(trip.get("ride_type", "")).upper() == "PRIVATE":
            return {"error": "Private routes already include the full car"}
        seats = max(1, int(seats or 1))
        if seats > trip.get("available_seats", 0):
            return {"error": f"Only {trip.get('available_seats', 0)} seat(s) left on this route"}
        booking["extra_seats_pending"] = seats
        booking["extra_amount_pending"] = max(0, int(amount or 0)) or seats * int(trip.get("seat_price", 0))
        return {"booking": booking, "trip": trip}

    def resolve_extra_seats(self, trip_id: str, booking_id: str, accept: bool) -> Optional[dict]:
        trip, booking = self._get_trip_booking(trip_id, booking_id)
        if not booking:
            return None
        extra = int(booking.get("extra_seats_pending") or 0)
        if extra <= 0:
            return {"error": "No extra seat request on this booking"}
        if accept:
            if extra > trip.get("available_seats", 0):
                return {"error": f"Only {trip.get('available_seats', 0)} seat(s) left on this route"}
            booking["seats"] = int(booking.get("seats", 1)) + extra
            booking["amount"] = int(booking.get("amount", 0)) + int(booking.get("extra_amount_pending") or 0)
            trip["available_seats"] = max(0, trip["available_seats"] - extra)
            update_captain_trip_seats(trip_id, trip["available_seats"])
            save_trip_booking(booking)
            save_captain_trip(trip)
        booking.pop("extra_seats_pending", None)
        booking.pop("extra_amount_pending", None)
        return {"booking": booking, "trip": trip}

    def cancel_trip_booking_seats(self, trip_id: str, booking_id: str, seats: Optional[int], late: bool) -> Optional[dict]:
        """Passenger cancels some or all seats. Allowed until the Captain arrives at pickup."""
        trip, booking = self._get_trip_booking(trip_id, booking_id)
        if not booking:
            return None
        if booking.get("status") not in ("ACCEPTED", "EN_ROUTE"):
            return {"error": "Seats can't be cancelled after the Captain has arrived or the trip has started"}
        booked = int(booking.get("seats", 1))
        n = booked if not seats or seats >= booked else max(1, int(seats))
        is_late = bool(late) or booking.get("status") == "EN_ROUTE"
        if n >= booked:
            booking["status"] = "CANCELLED"
        else:
            # Partial cancel: keep the booking, reduce seats and fare proportionally
            per_seat = int(booking.get("amount", 0)) / booked if booked else 0
            booking["seats"] = booked - n
            booking["amount"] = int(round(int(booking.get("amount", 0)) - per_seat * n))
        booking.pop("extra_seats_pending", None)
        booking.pop("extra_amount_pending", None)
        trip["available_seats"] = int(trip.get("available_seats", 0)) + n
        trip.setdefault("cancellations", []).append({
            "booking_id": booking_id,
            "passenger_name": booking.get("passenger_name"),
            "seats": n,
            "late": is_late,
            "time": time.strftime("%H:%M")
        })
        update_captain_trip_seats(trip_id, trip["available_seats"])
        save_trip_booking(booking)
        save_captain_trip(trip)
        return {"booking": booking, "trip": trip, "cancelled_seats": n, "late": is_late}

    def update_captain_location(self, captain_id: str, captain_name: str, lat: float, lng: float, vehicle: str, ride_id: Optional[str] = None):
        loc = {
            "captain_id": captain_id,
            "captain_name": captain_name,
            "lat": lat,
            "lng": lng,
            "vehicle": vehicle,
            "ride_id": ride_id,
            "updated_at": time.time(),
            "last_updated": time.strftime("%H:%M:%S")
        }
        self.captain_locations[captain_id] = loc
        if ride_id:
            self.captain_locations[f"ride:{ride_id}"] = loc

store = MarketplaceStore()
