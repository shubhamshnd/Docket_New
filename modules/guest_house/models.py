from datetime import datetime, timedelta

from core.db import db

STATUSES = {
    "pending": "Pending approval",
    "returned": "Sent back",
    "rejected": "Rejected",
    "approved": "Approved - awaiting arrangement",
    "arranged_pending": "Arranged - awaiting Admin Head approval",
    "arranged": "Arranged",
    "completed": "Completed",
    "cancelled": "Cancelled",
}
BOOKED = ("approved", "arranged_pending", "arranged")  # only these hold rooms and vehicles
VISIT_TYPES = ["Official visit", "Audit", "Customer", "Vendor / Contractor", "Interview", "Training",
               "New joinee", "Group company", "Government / Statutory", "Other"]
EXPENSES_BY = ["Company", "Department (cost centre)", "Guest / Visitor", "Group company"]
STAY_TYPES = {"guest_house": "Guest house", "hotel": "Hotel", "none": "Not required"}
TRIP_TYPES = ["Pickup", "Drop", "Local", "Pickup & drop", "Round trip", "Outstation"]


class GuestHouse(db.Model):
    __tablename__ = "gh_guest_houses"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(150), nullable=False)
    location = db.Column(db.String(150))
    address = db.Column(db.Text)
    contact_phone = db.Column(db.String(50))
    email = db.Column(db.String(150))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    rooms = db.relationship("Room", back_populates="guest_house", order_by="Room.room_no")
    site = db.relationship("core.models.Site")

    def __str__(self):
        return self.name


class Room(db.Model):
    __tablename__ = "gh_rooms"
    __table_args__ = (db.UniqueConstraint("guest_house_id", "room_no"),)
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    guest_house_id = db.Column(db.Integer, db.ForeignKey("gh_guest_houses.id"), nullable=False)
    room_no = db.Column(db.String(30), nullable=False)
    room_type = db.Column(db.String(30), default="Single")
    capacity = db.Column(db.Integer, default=1, nullable=False)
    amenities = db.Column(db.String(255))
    remarks = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)  # off = under maintenance
    guest_house = db.relationship("GuestHouse", back_populates="rooms")
    site = db.relationship("core.models.Site")

    def __str__(self):
        return f"{self.guest_house.name} - {self.room_no}"


class Hotel(db.Model):
    __tablename__ = "gh_hotels"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(150), nullable=False)
    city = db.Column(db.String(100))
    address = db.Column(db.Text)
    contact_person = db.Column(db.String(150))
    phone = db.Column(db.String(50))
    email = db.Column(db.String(150))
    tariff = db.Column(db.String(255))  # agreed corporate rate, free text
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    site = db.relationship("core.models.Site")

    def __str__(self):
        return f"{self.name}, {self.city}" if self.city else self.name


class Vehicle(db.Model):
    __tablename__ = "gh_vehicles"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    reg_no = db.Column(db.String(30), unique=True, nullable=False)
    model = db.Column(db.String(100))
    vehicle_type = db.Column(db.String(50))
    seats = db.Column(db.Integer, default=4)
    ownership = db.Column(db.String(30), default="Company")
    driver_name = db.Column(db.String(150))
    driver_phone = db.Column(db.String(50))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    site = db.relationship("core.models.Site")

    def __str__(self):
        return f"{self.reg_no} ({self.model or self.vehicle_type or 'vehicle'})"


class VisitPurpose(db.Model):
    __tablename__ = "gh_visit_purposes"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def __str__(self):
        return self.name


class ExpenseBorneBy(db.Model):
    __tablename__ = "gh_expense_borne_by"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def __str__(self):
        return self.name


class Location(db.Model):
    __tablename__ = "gh_locations"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    point_name = db.Column(db.String(150), nullable=False)
    city = db.Column(db.String(100))
    state = db.Column(db.String(100))
    location_type = db.Column(db.String(50), default="Domestic", nullable=False)  # Domestic / Outstation
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    site = db.relationship("core.models.Site")

    def __str__(self):
        parts = [self.point_name]
        if self.city:
            parts.append(self.city)
        return ", ".join(parts)

class FoodLocation(db.Model):
    __tablename__ = "gh_food_locations"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(150), nullable=False)
    category = db.Column(db.String(100), default="Plant Canteen", nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    site = db.relationship("core.models.Site")

    def __str__(self):
        parts = [self.name]
        if self.category:
            parts.append(f"({self.category})")
        return " ".join(parts)


class Airport(db.Model):
    __tablename__ = "gh_airports"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    code = db.Column(db.String(20))
    city = db.Column(db.String(100))
    state = db.Column(db.String(100))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def __str__(self):
        parts = []
        if self.code:
            parts.append(f"{self.name} ({self.code})")
        else:
            parts.append(self.name)
        if self.city:
            parts.append(self.city)
        return " - ".join(parts)


class RailwayStation(db.Model):
    __tablename__ = "gh_railway_stations"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    code = db.Column(db.String(20))
    city = db.Column(db.String(100))
    state = db.Column(db.String(100))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def __str__(self):
        parts = []
        if self.code:
            parts.append(f"{self.name} ({self.code})")
        else:
            parts.append(self.name)
        if self.city:
            parts.append(self.city)
        return " - ".join(parts)


class GuestRequest(db.Model):
    __tablename__ = "gh_requests"
    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    req_no = db.Column(db.String(30), unique=True)
    applicant_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"), nullable=False, index=True)
    department = db.Column(db.String(150))  # snapshot at submission

    visit_type = db.Column(db.String(50), nullable=False)
    purpose = db.Column(db.Text, nullable=True, default="")
    organisation = db.Column(db.String(200), nullable=True, default="")
    expenses_by = db.Column(db.String(50), nullable=False, default="Company")
    cost_centre = db.Column(db.String(100))

    # What the requester asks for (yes/no + a note). The desk fills the actual arrangement.
    need_guest_house = db.Column(db.Boolean, default=False, nullable=False)
    need_hotel = db.Column(db.Boolean, default=False, nullable=False)
    need_vehicle = db.Column(db.Boolean, default=False, nullable=False)
    need_food = db.Column(db.Boolean, default=False, nullable=False)
    need_ticket = db.Column(db.Boolean, default=False, nullable=False)
    vehicle_note = db.Column(db.Text)
    food_note = db.Column(db.Text)
    ticket_note = db.Column(db.Text)
    other_note = db.Column(db.Text)

    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    submitted_at = db.Column(db.DateTime)
    decided_at = db.Column(db.DateTime)

    # Administration use
    food_arrangement = db.Column(db.Text)
    ticket_arrangement = db.Column(db.Text)
    desk_remarks = db.Column(db.Text)
    arranged_by_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"))
    arranged_at = db.Column(db.DateTime)
    arrangement_version = db.Column(db.Integer, default=0, nullable=False)
    arrangement_approved_by_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"))
    arrangement_approved_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    cancel_reason = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    applicant = db.relationship("Employee", foreign_keys=[applicant_id])
    site = db.relationship("core.models.Site")
    arranged_by = db.relationship("Employee", foreign_keys=[arranged_by_id])
    arrangement_approved_by = db.relationship("Employee", foreign_keys=[arrangement_approved_by_id])
    guests = db.relationship("Guest", back_populates="request", cascade="all, delete-orphan", order_by="Guest.id")
    trips = db.relationship("Trip", back_populates="request", cascade="all, delete-orphan", order_by="Trip.start")

    # --- approval engine interface
    approval_endpoint = "guest_house.request_view"

    @property
    def approval_args(self):
        return {"req_id": self.id}

    @property
    def approval_title(self):
        n = len(self.guests)
        return f"{self.req_no} - {n} guest{'s' if n != 1 else ''} ({self.visit_type}) by {self.applicant.name}"

    def approval_context(self):
        return {
            "needs_guest_house": self.need_guest_house, "needs_hotel": self.need_hotel,
            "needs_vehicle": self.need_vehicle, "needs_food": self.need_food, "needs_ticket": self.need_ticket,
            "not_company_paid": self.expenses_by != "Company",
            "large_group": len(self.guests) > 4,
        }

    # --- helpers
    @property
    def travel_mode(self):
        if not self.ticket_note:
            return ""
        import re
        m = re.search(r"<!--TRAVEL_MODE:(.*?)-->", self.ticket_note)
        if m:
            return m.group(1).strip()
        m2 = re.match(r"^Mode:\s*([^|\n]+)", self.ticket_note)
        if m2:
            return m2.group(1).strip()
        return ""

    @property
    def clean_vehicle_note(self):
        if not self.vehicle_note:
            return ""
        import re
        return re.sub(r"<!--VEHICLE_DATA:.*?-->", "", self.vehicle_note, flags=re.S).strip()

    @property
    def clean_food_note(self):
        if not self.food_note:
            return ""
        import re
        return re.sub(r"<!--FOOD_DATA:.*?-->", "", self.food_note, flags=re.S).strip()

    @property
    def ticket_data(self):
        if not self.ticket_note:
            return {}
        import re, json
        m_json = re.search(r"<!--TICKET_DATA:(.*?)-->", self.ticket_note, flags=re.S)
        if m_json:
            try:
                return json.loads(m_json.group(1))
            except Exception:
                pass
        return {}

    @property
    def is_two_way_ticket(self):
        if not self.need_ticket:
            return False
        td = self.ticket_data
        if td.get("trip_type") == "two_way":
            return True
        if self.ticket_note and ("Two way" in self.ticket_note or "Return Journey" in self.ticket_note or "Return:" in self.ticket_note):
            return True
        return False

    @property
    def ticket_arr_data(self):
        if not self.ticket_arrangement:
            return {}
        import re, json
        m_json = re.search(r"<!--TICKET_ARR_DATA:(.*?)-->", self.ticket_arrangement, flags=re.S)
        if m_json:
            try:
                return json.loads(m_json.group(1))
            except Exception:
                pass
        # Fallback parsing from text lines
        res = {}
        raw = self.ticket_arrangement
        m_on = re.search(r"Onward(?:\s*\(.*?\))?:\s*(.*?)(?=\nReturn|$)", raw, flags=re.S)
        if m_on:
            res["onward"] = m_on.group(1).strip()
        m_ret = re.search(r"Return(?:\s*\(.*?\))?:\s*(.*?)$", raw, flags=re.S)
        if m_ret:
            ret_val = m_ret.group(1).strip()
            if not ret_val.startswith("Open"):
                res["return"] = ret_val
                res["return_status"] = "arranged"
            else:
                res["return_status"] = "open"
        return res

    @property
    def clean_ticket_arrangement(self):
        if not self.ticket_arrangement:
            return ""
        import re
        return re.sub(r"<!--TICKET_ARR_DATA:.*?-->", "", self.ticket_arrangement, flags=re.S).strip()

    @property
    def onward_ticket_files(self):
        return list(self.ticket_arr_data.get("onward_files") or [])

    @property
    def return_ticket_files(self):
        return list(self.ticket_arr_data.get("return_files") or [])

    @property
    def all_arranged_ticket_files(self):
        return self.onward_ticket_files + self.return_ticket_files

    @property
    def clean_ticket_note(self):
        if not self.ticket_note:
            return ""
        import re, json
        m_json = re.search(r"<!--TICKET_DATA:(.*?)-->", self.ticket_note, flags=re.S)
        if m_json:
            try:
                data = json.loads(m_json.group(1))
                trip_type = data.get("trip_type", "one_way")
                mode = data.get("mode", "")
                from_loc = data.get("from", "")
                to_loc = data.get("to", "")
                travel_date = data.get("travel_date", "")
                travel_pref = data.get("travel_pref", "")
                ret_from = data.get("return_from", "")
                ret_to = data.get("return_to", "")
                ret_date = data.get("return_date", "")
                ret_pref = data.get("return_pref", "")
                remarks = data.get("remarks", "")

                lines = []
                type_label = "One way (Single journey)" if trip_type == "one_way" else "Two way (Round trip)"
                lines.append(f"Trip Type: {type_label}")
                if mode:
                    lines.append(f"Travel Mode: {mode}")
                
                onward = f"Onward: {from_loc} → {to_loc}" if (from_loc or to_loc) else ""
                if travel_date:
                    onward += f" | Date: {travel_date}"
                if travel_pref:
                    onward += f" ({travel_pref})"
                if onward:
                    lines.append(onward)

                if trip_type == "two_way":
                    ret = f"Return: {ret_from} → {ret_to}" if (ret_from or ret_to) else ""
                    if ret_date:
                        ret += f" | Date: {ret_date}"
                    if ret_pref:
                        ret += f" ({ret_pref})"
                    if ret:
                        lines.append(ret)
                    else:
                        lines.append("Return: Open (To be decided / arranged later)")

                if remarks:
                    lines.append(f"Remarks: {remarks}")
                
                if lines:
                    return "\n".join(lines)
            except Exception:
                pass
        t = re.sub(r"<!--TRAVEL_MODE:.*?-->", "", self.ticket_note, flags=re.S)
        t = re.sub(r"<!--TICKET_DATA:.*?-->", "", t, flags=re.S)
        return t.strip()

    @property
    def status_label(self):
        return STATUSES.get(self.status, self.status)

    @property
    def first_arrival(self):
        return min((g.arrival for g in self.guests), default=None)

    @property
    def last_departure(self):
        return max((g.departure for g in self.guests), default=None)

    @property
    def anyone_checked_in(self):
        return any(g.checked_in_at for g in self.guests)

    @property
    def accommodation_summary(self):
        kinds = {STAY_TYPES[g.stay_type] for g in self.guests if g.stay_type in ("guest_house", "hotel")}
        return " / ".join(sorted(kinds)) or "-"


class Guest(db.Model):
    __tablename__ = "gh_guests"
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("gh_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    gender = db.Column(db.String(20))
    mobile = db.Column(db.String(30))
    email = db.Column(db.String(150))
    organisation = db.Column(db.String(200))
    designation = db.Column(db.String(150))
    arrival = db.Column(db.DateTime, nullable=False)
    departure = db.Column(db.DateTime, nullable=False)
    arrival_ticket = db.Column(db.String(255))
    departure_ticket = db.Column(db.String(255))
    age = db.Column(db.Integer)
    aadhaar_card = db.Column(db.String(255))

    # Filled by the desk
    stay_type = db.Column(db.String(20))  # guest_house / hotel / none
    room_id = db.Column(db.Integer, db.ForeignKey("gh_rooms.id"), index=True)
    hotel_id = db.Column(db.Integer, db.ForeignKey("gh_hotels.id"))
    hotel_booking_ref = db.Column(db.String(100))
    hotel_room_no = db.Column(db.String(30))
    hotel_cost = db.Column(db.Float)
    checked_in_at = db.Column(db.DateTime)
    checked_out_at = db.Column(db.DateTime)
    remarks = db.Column(db.String(255))

    request = db.relationship("GuestRequest", back_populates="guests")
    room = db.relationship("Room")
    hotel = db.relationship("Hotel")

    @property
    def nights(self):
        return max(1, (self.departure.date() - self.arrival.date()).days)

    def span(self, now=None):
        """When this guest actually holds the room. Overstay keeps it blocked until check-out."""
        now = now or datetime.now()
        start = self.checked_in_at or self.arrival
        if self.checked_out_at:
            return start, self.checked_out_at
        if self.checked_in_at:
            return start, max(self.departure, now)
        return start, self.departure

    @staticmethod
    def _format_place(address, area):
        addr = (address or "").strip()
        loc = (area or "").strip()
        if addr and loc and loc.lower() not in addr.lower():
            return f"{addr}, {loc}"
        return addr or loc

    @property
    def stay_label(self):
        if self.stay_type == "guest_house" and self.room:
            return f"{self.room}"
        if self.stay_type == "hotel" and self.hotel:
            return f"{self.hotel.name}" + (f" - room {self.hotel_room_no}" if self.hotel_room_no else "")
        return STAY_TYPES.get(self.stay_type, "Not assigned")

    @property
    def stay_address(self):
        if self.stay_type == "guest_house" and self.room and self.room.guest_house:
            gh = self.room.guest_house
            return self._format_place(gh.address, gh.location)
        if self.stay_type == "hotel" and self.hotel:
            return self._format_place(self.hotel.address, self.hotel.city)
        return ""

    @property
    def stay_phone(self):
        if self.stay_type == "guest_house" and self.room and self.room.guest_house:
            return (self.room.guest_house.contact_phone or "").strip()
        if self.stay_type == "hotel" and self.hotel:
            return (self.hotel.phone or "").strip()
        return ""


class Trip(db.Model):
    """One vehicle movement. Company vehicle from the master, or a hired one with its details."""
    __tablename__ = "gh_trips"
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("gh_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    trip_type = db.Column(db.String(30), nullable=False)
    pickup = db.Column(db.String(200))
    drop = db.Column(db.String(200))
    start = db.Column(db.DateTime, nullable=False)
    end = db.Column(db.DateTime, nullable=False)
    source = db.Column(db.String(20), nullable=False)  # company / hired
    vehicle_id = db.Column(db.Integer, db.ForeignKey("gh_vehicles.id"), index=True)
    vendor = db.Column(db.String(150))
    hired_vehicle_no = db.Column(db.String(30))
    hired_vehicle_type = db.Column(db.String(50))
    driver_name = db.Column(db.String(150))
    driver_phone = db.Column(db.String(50))
    cost = db.Column(db.Float)
    remarks = db.Column(db.String(255))

    request = db.relationship("GuestRequest", back_populates="trips")
    vehicle = db.relationship("Vehicle")

    @property
    def vehicle_label(self):
        if self.source == "company" and self.vehicle:
            return str(self.vehicle)
        return f"Hired: {self.hired_vehicle_no or '-'} {self.hired_vehicle_type or ''} ({self.vendor or 'vendor n/a'})".strip()



def _overlaps(a, b):
    return a[0] < b[1] and b[0] < a[1]


def room_conflicts(room_id, start, end, exclude_request_id=None):
    """Guests of *other* live requests holding room_id at any time in [start, end)."""
    q = Guest.query.join(GuestRequest).filter(
        Guest.room_id == room_id, Guest.stay_type == "guest_house", GuestRequest.status.in_(BOOKED))
    if exclude_request_id:
        q = q.filter(Guest.request_id != exclude_request_id)
    now = datetime.now()
    return [g for g in q if _overlaps(g.span(now), (start, end))]


def vehicle_conflicts(vehicle_id, start, end, exclude_request_id=None):
    q = Trip.query.join(GuestRequest).filter(
        Trip.vehicle_id == vehicle_id, Trip.source == "company", GuestRequest.status.in_(BOOKED),
        Trip.start < end, Trip.end > start)
    if exclude_request_id:
        q = q.filter(Trip.request_id != exclude_request_id)
    return q.all()


def room_board(day, site_id=None):
    """{room: [guests holding it on that day]} for every room, incl. inactive ones."""
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    now = datetime.now()
    busy = {}
    q = Guest.query.join(GuestRequest).filter(Guest.stay_type == "guest_house", Guest.room_id.isnot(None),
                                              GuestRequest.status.in_(BOOKED))
    if site_id:
        q = q.filter(GuestRequest.site_id == site_id)
    for g in q:
        if _overlaps(g.span(now), (start, end)):
            busy.setdefault(g.room_id, []).append(g)
    room_q = Room.query.join(GuestHouse)
    if site_id:
        room_q = room_q.filter(GuestHouse.site_id == site_id)
    rooms = room_q.order_by(GuestHouse.name, Room.room_no).all()
    return [(room, busy.get(room.id, [])) for room in rooms]
