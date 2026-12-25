"""Vehicle Requisition data model and shared cross-module conflict checks."""
from datetime import datetime, time, timedelta

from sqlalchemy import inspect, text

from core.db import db
from core.fleet import Vehicle, ensure_location_ticket_ready

REQUEST_TYPES = ("Official", "Personal")
PERSONAL_FOR_OPTIONS = ("Self", "Someone Else")
TRIP_KINDS = ("Single Trip", "Round Trip", "Return")
PERSONAL_TARIFFS = {
    "Single Trip": 700,
    "Round Trip": 1400,
    "Return": 1400,
}

# Requests holding a person or vehicle booking
VR_ACTIVE_STATUSES = ("pending", "approved", "arranged_pending", "arranged")
VR_BOOKED_STATUSES = ("arranged_pending", "arranged", "completed")

STATUS_LABELS = {
    "draft": "Draft",
    "pending": "Pending approval",
    "approved": "Approved - awaiting vehicle",
    "arranged_pending": "Allocated - awaiting Admin Head approval",
    "arranged": "Confirmed",
    "completed": "Completed",
    "rejected": "Rejected",
    "returned": "Sent back",
    "cancelled": "Cancelled",
}

STATUS_BADGES = {
    "draft": "",
    "pending": "b-pending",
    "approved": "b-pending",
    "arranged_pending": "b-returned",
    "arranged": "b-arranged",
    "completed": "b-arranged",
    "rejected": "b-rejected",
    "returned": "b-returned",
    "cancelled": "b-cancelled",
}

DEFAULT_TRIP_HOURS = 4


class VehiclePurpose(db.Model):
    """Per-site Purpose of Travel master for Vehicle Requisition."""
    __tablename__ = "vr_purposes"
    __table_args__ = (db.UniqueConstraint("site_id", "name", name="uq_vr_purposes_site_name"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    site = db.relationship("core.models.Site")

    def __str__(self):
        return self.name


class VehicleRate(db.Model):
    """Per-site Single Trip & Round Trip tariff rates for Vehicle Requisition."""
    __tablename__ = "vr_rates"
    __table_args__ = (db.UniqueConstraint("site_id", "trip_type", name="uq_vr_rates_site_trip"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    trip_type = db.Column(db.String(40), nullable=False)
    amount = db.Column(db.Integer, nullable=False, default=0)
    remarks = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    site = db.relationship("core.models.Site")

    def __str__(self):
        return f"{self.trip_type}: Rs. {self.amount}/-"


class RoundTripDestination(db.Model):
    """Per-site Round Trip Destinations master for Vehicle Requisition."""
    __tablename__ = "vr_round_trip_destinations"
    __table_args__ = (db.UniqueConstraint("site_id", "name", name="uq_vr_rt_dest_site_name"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(150), nullable=False)
    ticket_required = db.Column(db.Boolean, default=False, nullable=False)
    remarks = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    site = db.relationship("core.models.Site")

    def __str__(self):
        return self.name


class PersonalLocation(db.Model):
    """Per-site Personal Pickup & Drop locations master for Vehicle Requisition."""
    __tablename__ = "vr_personal_locations"

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    point_name = db.Column(db.String(150), nullable=False)
    city = db.Column(db.String(100))
    state = db.Column(db.String(100))
    location_type = db.Column(db.String(50), default="Domestic", nullable=False)  # Domestic / Outstation
    ticket_required = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    site = db.relationship("core.models.Site")

    def __str__(self):
        parts = [self.point_name]
        if self.city:
            parts.append(self.city)
        return ", ".join(parts)


class VehicleUserRating(db.Model):
    """Per-site user reliability rating for Vehicle Requisition (drops automatically on user cancellation)."""
    __tablename__ = "vr_user_ratings"
    __table_args__ = (db.UniqueConstraint("site_id", "employee_id", name="uq_vr_user_rating_site_emp"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    employee_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True)
    rating_score = db.Column(db.Integer, nullable=False, default=5)
    rating_label = db.Column(db.String(20), nullable=False, default="Good")
    cancel_count = db.Column(db.Integer, nullable=False, default=0)
    last_cancelled_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    site = db.relationship("core.models.Site")
    employee = db.relationship("core.models.Employee")


class VehicleDriverRating(db.Model):
    """Per-site aggregated driver rating for both Company and Hired drivers."""
    __tablename__ = "vr_driver_ratings"
    __table_args__ = (db.UniqueConstraint("site_id", "driver_key", name="uq_vr_driver_rating_site_key"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    driver_key = db.Column(db.String(200), nullable=False)
    vehicle_source = db.Column(db.String(20), nullable=False, default="company")  # company / hired
    driver_name = db.Column(db.String(150), nullable=False)
    driver_phone = db.Column(db.String(50))
    vendor_name = db.Column(db.String(150))
    vehicle_no = db.Column(db.String(50))
    total_ratings = db.Column(db.Integer, nullable=False, default=0)
    rating_sum = db.Column(db.Integer, nullable=False, default=0)
    avg_rating = db.Column(db.Float, nullable=False, default=0.0)
    last_rated_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    site = db.relationship("core.models.Site")


class VehicleRequest(db.Model):
    """Employee Pick-Up & Drop Vehicle Requisition for JSW Jaigarh Port."""
    __tablename__ = "vr_requests"

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="SET NULL"), index=True)
    req_no = db.Column(db.String(30), unique=True, index=True)
    applicant_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"), nullable=False, index=True)

    # Request header & Section 1 (Requestor details snapshot)
    request_type = db.Column(db.String(20), nullable=False, default="Official")
    required_on = db.Column(db.Date, nullable=False)
    department = db.Column(db.String(150))
    requestor_name = db.Column(db.String(150))
    employee_code = db.Column(db.String(50))
    designation = db.Column(db.String(150))
    contact_no = db.Column(db.String(50))

    # Section 2 (Travel details)
    purpose = db.Column(db.Text, nullable=False)
    travel_date = db.Column(db.Date, nullable=False, index=True)
    reporting_time = db.Column(db.Time, nullable=False)
    pickup_location = db.Column(db.String(255), nullable=False)
    destination = db.Column(db.String(255), nullable=False)
    transit_details = db.Column(db.String(255))
    trip_kind = db.Column(db.String(20), nullable=False, default="Single Trip")
    return_required = db.Column(db.Boolean, default=False, nullable=False)
    return_at = db.Column(db.DateTime)
    return_pickup_location = db.Column(db.String(255))
    return_destination = db.Column(db.String(255))
    return_transit_details = db.Column(db.String(255))
    ticket_file = db.Column(db.String(255))
    ticket_missing_reason = db.Column(db.String(255))
    has_ticket = db.Column(db.Boolean)
    return_ticket_file = db.Column(db.String(255))
    return_has_ticket = db.Column(db.Boolean)
    passenger_count = db.Column(db.Integer, default=1, nullable=False)
    passenger_names = db.Column(db.Text)
    is_emergency = db.Column(db.Boolean, default=False, nullable=False)
    emergency_reason = db.Column(db.String(255))

    # Cost Responsibility & Personal Declaration
    cost_account = db.Column(db.String(40), nullable=False, default="Company Account")
    cost_center = db.Column(db.String(100))
    personal_for = db.Column(db.String(20))  # Self / Family
    family_member_name = db.Column(db.String(150))
    family_contact_no = db.Column(db.String(50))
    personal_trip_kind = db.Column(db.String(30))
    personal_charge = db.Column(db.Integer)
    declaration_accepted = db.Column(db.Boolean, default=False, nullable=False)
    declaration_signed_name = db.Column(db.String(150))
    declaration_signed_date = db.Column(db.Date)

    # Status & workflow timestamps
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    submitted_at = db.Column(db.DateTime)
    decided_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    cancel_reason = db.Column(db.Text)

    # Section 6 (Vehicle allocation - Administration use)
    vehicle_source = db.Column(db.String(20))  # company / hired
    vehicle_id = db.Column(db.Integer, db.ForeignKey("gh_vehicles.id", ondelete="SET NULL"), index=True)
    vehicle_no = db.Column(db.String(50))
    driver_name = db.Column(db.String(150))
    driver_phone = db.Column(db.String(50))
    vendor_name = db.Column(db.String(150))
    vendor_email = db.Column(db.String(150))
    duty_slip_no = db.Column(db.String(80))
    vehicle_reporting_time = db.Column(db.Time)
    allocation_start = db.Column(db.DateTime)
    allocation_end = db.Column(db.DateTime)
    desk_remarks = db.Column(db.Text)
    arranged_by_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"))
    arranged_at = db.Column(db.DateTime)
    arrangement_version = db.Column(db.Integer, default=0, nullable=False)
    arrangement_approved_by_id = db.Column(db.String(50), db.ForeignKey("employees.employee_id"))
    arrangement_approved_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    admin_rating = db.Column(db.Integer)
    driver_rating = db.Column(db.Integer)
    feedback_remarks = db.Column(db.String(500))
    rated_at = db.Column(db.DateTime)

    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    applicant = db.relationship("Employee", foreign_keys=[applicant_id])
    site = db.relationship("core.models.Site")
    vehicle = db.relationship(Vehicle, foreign_keys=[vehicle_id])
    arranged_by = db.relationship("Employee", foreign_keys=[arranged_by_id])
    arrangement_approved_by = db.relationship("Employee", foreign_keys=[arrangement_approved_by_id])

    # --- approval engine interface
    approval_endpoint = "vehicle_req.request_view"

    @property
    def approval_args(self):
        return {"req_id": self.id}

    @property
    def approval_title(self):
        return f"{self.req_no} ({self.request_type}) - {self.pickup_location} -> {self.destination} by {self.applicant.name}"

    @property
    def status_label(self):
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def status_badge(self):
        return STATUS_BADGES.get(self.status, "")

    @property
    def vehicle_label(self):
        if self.vehicle_source == "company" and self.vehicle:
            return str(self.vehicle)
        if self.vehicle_no:
            return f"Hired: {self.vehicle_no} ({self.vendor_name or 'vendor n/a'})"
        return "-"

    @property
    def travel_start_dt(self):
        return datetime.combine(self.travel_date, self.reporting_time or time(9, 0))

    @property
    def travel_end_dt(self):
        if self.return_required and self.return_at and self.return_at > self.travel_start_dt:
            return self.return_at
        return self.travel_start_dt + timedelta(hours=DEFAULT_TRIP_HOURS)

    def booking_span(self):
        """Return (start_dt, end_dt) used for occupancy & conflict checks."""
        start = self.allocation_start or self.travel_start_dt
        end = self.allocation_end or self.travel_end_dt
        if end <= start:
            end = start + timedelta(hours=DEFAULT_TRIP_HOURS)
        return (start, end)

    @property
    def email_summary_rows(self):
        ret_str = (
            f"Yes ({self.return_at:%d %b %Y %I:%M %p})"
            if self.return_required and self.return_at
            else ("Yes" if self.return_required else "No")
        )
        rows = [
            ("Request Type", f"{self.request_type} ({self.cost_account})"),
        ]
        if self.request_type == "Personal":
            pfor = "Someone Else" if self.personal_for in ("Someone Else", "Family") else (self.personal_for or "Self")
            rows.append(("Personal Travel For", pfor))
            if pfor == "Someone Else":
                rows.append(("Name & Contact No.", f"{self.family_member_name or '-'} ({self.family_contact_no or '-'})"))
        elif self.purpose:
            rows.append(("Purpose", self.purpose))
        rows.extend([
            ("Travel Date & Time", f"{self.travel_date:%d %b %Y} · {self.reporting_time:%I:%M %p}"),
            ("Pickup Location", self.pickup_location),
            ("Destination", self.destination),
        ])
        if self.transit_details:
            rows.append(("Train / Bus / Car / Flight", self.transit_details))
        rows.extend([
            ("Trip Type", self.trip_kind or ("Round Trip" if self.return_required else "Single Trip")),
            ("Return Details", ret_str),
        ])
        if self.return_required and (self.return_pickup_location or self.return_destination):
            rows.append(("Return Route", f"{self.return_pickup_location or '-'} -> {self.return_destination or '-'}"))
        if self.return_required and self.return_transit_details:
            rows.append(("Return Transit Details", self.return_transit_details))
        if self.ticket_file:
            rows.append(("Travel Ticket", "Attached"))
        elif self.has_ticket is False:
            rows.append(("Travel Ticket", "No"))
        elif self.ticket_missing_reason:
            rows.append(("Ticket Not Uploaded Reason", self.ticket_missing_reason))
        rows.append(("Passengers", f"{self.passenger_count}" + (f" ({self.passenger_names})" if self.passenger_names else "")))
        if self.is_emergency:
            rows.append(("Notice", "Emergency (<24h advance)" + (f" - {self.emergency_reason}" if self.emergency_reason else "")))
        return rows

    def approval_context(self):
        return {
            "needs_vehicle": True,
            "is_official": self.request_type == "Official",
            "is_personal": self.request_type == "Personal",
        }


def person_guest_house_vehicle_conflict(employee_id, start_dt, end_dt, exclude_gh_id=None):
    """Return active GuestRequest where employee_id already requested/booked a vehicle in overlapping dates."""
    from modules.guest_house.models import GuestRequest

    q = GuestRequest.query.filter(
        GuestRequest.applicant_id == employee_id,
        GuestRequest.need_vehicle.is_(True),
        GuestRequest.status.in_(VR_ACTIVE_STATUSES),
    )
    if exclude_gh_id:
        q = q.filter(GuestRequest.id != exclude_gh_id)

    req_start_d = start_dt.date()
    req_end_d = end_dt.date()
    for gr in q.all():
        arr, dep = gr.first_arrival, gr.last_departure
        if arr and dep:
            if arr.date() <= req_end_d and dep.date() >= req_start_d:
                return gr
        for t in gr.trips:
            if t.start < end_dt and start_dt < t.end:
                return gr
        if not arr and not gr.trips:
            return gr
    return None


def person_vehicle_req_conflict(employee_id, start_dt, end_dt, exclude_vr_id=None):
    """Return active VehicleRequest where employee_id already requested/booked a vehicle in overlapping dates."""
    q = VehicleRequest.query.filter(
        VehicleRequest.applicant_id == employee_id,
        VehicleRequest.status.in_(VR_ACTIVE_STATUSES),
    )
    if exclude_vr_id:
        q = q.filter(VehicleRequest.id != exclude_vr_id)

    for vr in q.all():
        s, e = vr.booking_span()
        if s < end_dt and start_dt < e:
            return vr
    return None


def vr_vehicle_conflicts(vehicle_id, start_dt, end_dt, exclude_vr_id=None):
    """Booked VehicleRequests using company vehicle_id during [start_dt, end_dt)."""
    if not vehicle_id:
        return []
    q = VehicleRequest.query.filter(
        VehicleRequest.vehicle_id == vehicle_id,
        VehicleRequest.vehicle_source == "company",
        VehicleRequest.status.in_(VR_BOOKED_STATUSES),
    )
    if exclude_vr_id:
        q = q.filter(VehicleRequest.id != exclude_vr_id)
    return [vr for vr in q.all() if vr.booking_span()[0] < end_dt and start_dt < vr.booking_span()[1]]


def ensure_vr_table_ready():
    """Ensure vr_requests and vr_purposes exist and carry latest columns on older databases."""
    try:
        ensure_location_ticket_ready()
        insp = inspect(db.engine)
        for tbl in (
            VehiclePurpose.__table__,
            VehicleRate.__table__,
            RoundTripDestination.__table__,
            PersonalLocation.__table__,
            VehicleUserRating.__table__,
            VehicleDriverRating.__table__,
            VehicleRequest.__table__,
        ):
            if not insp.has_table(tbl.name):
                tbl.create(db.engine, checkfirst=True)
        if insp.has_table(VehicleRequest.__tablename__):
            cols = {c["name"] for c in insp.get_columns(VehicleRequest.__tablename__)}
            missing = [
                (col_name, col_type)
                for col_name, col_type in (
                    ("personal_for", "VARCHAR(20)"),
                    ("family_member_name", "VARCHAR(150)"),
                    ("family_contact_no", "VARCHAR(50)"),
                    ("transit_details", "VARCHAR(255)"),
                    ("trip_kind", "VARCHAR(20) NOT NULL DEFAULT 'Single Trip'"),
                    ("return_pickup_location", "VARCHAR(255)"),
                    ("return_destination", "VARCHAR(255)"),
                    ("return_transit_details", "VARCHAR(255)"),
                    ("ticket_file", "VARCHAR(255)"),
                    ("ticket_missing_reason", "VARCHAR(255)"),
                    ("has_ticket", "BOOLEAN"),
                    ("return_ticket_file", "VARCHAR(255)"),
                    ("return_has_ticket", "BOOLEAN"),
                    ("admin_rating", "INTEGER"),
                    ("driver_rating", "INTEGER"),
                    ("feedback_remarks", "VARCHAR(500)"),
                    ("rated_at", "TIMESTAMP"),
                )
                if col_name not in cols
            ]
            if missing:
                with db.engine.begin() as conn:
                    for col_name, col_type in missing:
                        conn.execute(text(f"ALTER TABLE {VehicleRequest.__tablename__} ADD COLUMN {col_name} {col_type}"))
    except Exception:
        pass
