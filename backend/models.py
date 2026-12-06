from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field

class RideStatus(str, Enum):
    OPEN = "OPEN"
    BIDDING = "BIDDING"
    ACCEPTED = "ACCEPTED"
    EN_ROUTE = "EN_ROUTE"
    ARRIVED_PICKUP = "ARRIVED_PICKUP"
    TRIP_STARTED = "TRIP_STARTED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"

class VehicleCategory(str, Enum):
    BIKE = "BIKE"
    AUTO = "AUTO"
    ECONOMY = "ECONOMY"
    COMFORT = "COMFORT"
    EXECUTIVE = "EXECUTIVE"
    INTERCITY_AC = "INTERCITY_AC"

class UserRole(str, Enum):
    PASSENGER = "PASSENGER"
    CAPTAIN = "CAPTAIN"

class SignupRequest(BaseModel):
    role: UserRole
    name: str
    phone: str
    email: Optional[str] = ""
    password: str
    city: str = "Lahore"
    vehicle: Optional[str] = None
    plate_number: Optional[str] = None
    cnic: Optional[str] = None
    car_image: Optional[str] = None
    cnic_image: Optional[str] = None
    otp_code: Optional[str] = None
    phone_verified: Optional[bool] = False
    firebase_token: Optional[str] = None

class SendOtpRequest(BaseModel):
    email: str

class VerifyOtpRequest(BaseModel):
    email: str
    code: str

class AdminLoginRequest(BaseModel):
    secret_key: str

class LoginCheckRequest(BaseModel):
    phone: str
    password: str

class SwitchRoleRequest(BaseModel):
    user_id: str
    target_role: str
    name: Optional[str] = None
    city: Optional[str] = None
    email: Optional[str] = None
    vehicle: Optional[str] = None
    plate_number: Optional[str] = None
    cnic: Optional[str] = None

class CreateTripBookingRequest(BaseModel):
    passenger_id: Optional[str] = None
    passenger_name: str = "Passenger"
    passenger_phone: str = "+92 300 1234567"
    passenger_avatar: Optional[str] = None
    seats: int = 1
    amount: int
    instant: bool = False   # True = passenger accepted the Captain's asking price → auto-confirm



class LoginRequest(BaseModel):
    phone: Optional[str] = None
    identifier: Optional[str] = None  # backward compatibility / demo logins
    password: str
    otp_code: Optional[str] = None
    firebase_token: Optional[str] = None

class UserProfile(BaseModel):
    id: str
    role: str
    name: str
    phone: str
    email: str
    city: str
    vehicle: Optional[str] = None
    plate_number: Optional[str] = None
    cnic: Optional[str] = None
    avatar: str
    car_image: Optional[str] = None
    cnic_image: Optional[str] = None
    email_verified: bool = False
    phone_verified: bool = False
    rating: float = 5.0
    created_at: str

class Bid(BaseModel):
    id: str
    ride_id: str
    captain_name: str
    captain_avatar: str
    phone: str
    vehicle: str
    car_image: Optional[str] = None
    rating: float
    trips_count: int
    amount: int
    eta_mins: int
    distance_km: float
    timestamp: str

class Location(BaseModel):
    name: str
    lat: float
    lng: float

class CreateRideRequest(BaseModel):
    pickup_name: Optional[str] = None
    pickup_lat: Optional[float] = None
    pickup_lng: Optional[float] = None
    destination_name: Optional[str] = None
    destination_lat: Optional[float] = None
    destination_lng: Optional[float] = None
    origin_city: Optional[str] = None
    dest_city: Optional[str] = None
    passenger_id: Optional[str] = None
    passenger_name: str = "Passenger"
    passenger_phone: str = "+92 300 1234567"
    offer_amount: Optional[int] = None
    proposed_fare: Optional[int] = None
    vehicle_category: str = "COMFORT"
    passenger_seats: int = 1
    ride_type: Optional[str] = "SHARED"
    departure_time: Optional[str] = None
    notes: Optional[str] = None

class CreateCaptainTripRequest(BaseModel):
    origin_name: Optional[str] = None
    origin_lat: Optional[float] = None
    origin_lng: Optional[float] = None
    destination_name: Optional[str] = None
    destination_lat: Optional[float] = None
    destination_lng: Optional[float] = None
    origin_city: Optional[str] = None
    dest_city: Optional[str] = None
    captain_name: str = "Captain"
    phone: Optional[str] = None
    vehicle: Optional[str] = "Toyota Corolla"
    car_image: Optional[str] = None
    rating: Optional[float] = 4.9
    departure_time: str = "Today @ 5:00 PM"
    available_seats: int = 4
    ride_type: Optional[str] = "SHARED"
    seat_price: int = 1000
    notes: Optional[str] = None

class CreateBidRequest(BaseModel):
    captain_id: Optional[str] = "CAP-101"
    captain_name: str = "Captain"
    captain_avatar: Optional[str] = None
    captain_phone: Optional[str] = None
    phone: Optional[str] = None
    vehicle: Optional[str] = "Toyota Corolla (SE-412)"
    car_image: Optional[str] = None
    rating: Optional[float] = 4.9
    trips_count: Optional[int] = 1250
    amount: int
    eta_mins: Optional[int] = 5
    distance_km: Optional[float] = 3.2

class AcceptBidRequest(BaseModel):
    bid_id: str

class UpdateRideStatusRequest(BaseModel):
    status: str

class CaptainTrip(BaseModel):
    id: str
    origin: Location
    destination: Location
    captain_name: str
    captain_avatar: str
    phone: str
    vehicle: str
    car_image: Optional[str] = None
    rating: float
    departure_time: str
    available_seats: int
    seat_price: int
    notes: Optional[str] = None
    created_at: str

class Ride(BaseModel):
    id: str
    pickup: Location
    destination: Location
    passenger_name: str
    passenger_phone: str
    passenger_offer: int
    vehicle_category: str
    passenger_seats: int
    distance_km: float
    estimated_duration_mins: int
    status: RideStatus = RideStatus.OPEN
    bids: List[Bid] = []
    accepted_bid: Optional[Bid] = None
    created_at: str
    notes: Optional[str] = None

class ExtraSeatsRequest(BaseModel):
    seats: int = 1
    amount: int = 0

class CancelSeatsRequest(BaseModel):
    seats: Optional[int] = None   # None / 0 = cancel the whole booking
    late: bool = False

class ProfileUpdateRequest(BaseModel):
    user_id: str
    name: Optional[str] = None
    city: Optional[str] = None
    avatar: Optional[str] = None
    vehicle: Optional[str] = None
    plate_number: Optional[str] = None
    profile: Optional[dict] = None   # cover, bio, languages, vehicle_photos, prefs, routes

class CreateReviewRequest(BaseModel):
    reviewer_id: str
    target_id: Optional[str] = None
    target_phone: Optional[str] = None
    rating: int
    text: Optional[str] = ""
    trip_ref: Optional[str] = ""
    tags: Optional[List[str]] = None
