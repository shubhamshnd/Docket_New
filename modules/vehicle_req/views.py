"""Vehicle Requisition: employee Pick-Up / Drop requests, shared Jaigarh org chart approval,
shared Vehicle & Location masters, bidirectional Guest Requisition conflict guards, and Ticket download.
"""
import csv
import io
import re
import uuid
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from types import SimpleNamespace

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    has_request_context,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.utils import secure_filename
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from core import approvals
from core.access import can, holder_emails, holders
from core.db import db
from core.mail import send_mail
from core.fleet import LOCATION_MASTER_SPEC, VEHICLE_MASTER_SPEC, Location, Vehicle, ensure_location_ticket_ready
from core.models import Activity, ApprovalTask, Employee, Notification, log_activity
from core.notify import mark_read, notify
from core.registry import get_setting, is_app_enabled_for_site
from core.security import permission_required
from modules.guest_house.models import (
    GuestRequest,
    Trip,
    vehicle_conflicts,
)

ALLOWED_TICKET_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp"}


def _vr_ticket_upload_dir():
    d = Path(current_app.instance_path) / "uploads" / "vr_tickets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _location_labels(loc):
    labels = {(loc.point_name or "").strip().lower()}
    if loc.city:
        labels.add(f"{loc.point_name} ({loc.city})".strip().lower())
    return labels


def _locations_require_ticket(locations, *chosen_names, rt_destinations=()):
    ticket_names = set()
    for loc in locations:
        if getattr(loc, "ticket_required", False):
            ticket_names.update(_location_labels(loc))
    for rd in rt_destinations:
        if getattr(rd, "ticket_required", False) and (rd.name or "").strip():
            ticket_names.add(rd.name.strip().lower())
    return any((name or "").strip().lower() in ticket_names for name in chosen_names if name)

from .models import (
    DEFAULT_TRIP_HOURS,
    PERSONAL_FOR_OPTIONS,
    PERSONAL_TARIFFS,
    REQUEST_TYPES,
    STATUS_BADGES,
    STATUS_LABELS,
    TRIP_KINDS,
    VR_ACTIVE_STATUSES,
    VR_BOOKED_STATUSES,
    PersonalLocation,
    RoundTripDestination,
    VehicleDriverRating,
    VehiclePurpose,
    VehicleRate,
    VehicleRequest,
    VehicleUserRating,
    ensure_vr_table_ready,
    person_guest_house_vehicle_conflict,
    vr_vehicle_conflicts,
)

CODE = "vehicle_req"
bp = Blueprint(CODE, __name__, template_folder="templates")


def P(*perms):
    return permission_required(CODE, *perms)


@bp.before_request
def _enforce_allowed_sites():
    ensure_vr_table_ready()
    if request.endpoint in ("vehicle_req.arrangement_email_action", "vehicle_req.trip_feedback"):
        return None
    if not g.get("site") or not is_app_enabled_for_site(CODE, g.site_id):
        flash("Vehicle Requisition is not enabled for this site. Super Admin can enable it under Administration -> Sites.", "error")
        return redirect(url_for("main.home"))
    return None


# ---------------------------------------------------------------- helpers
def _parse_date(val):
    try:
        return datetime.strptime((val or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_time(val):
    try:
        return datetime.strptime((val or "").strip(), "%H:%M").time()
    except ValueError:
        return None


def _parse_dt(val):
    try:
        return datetime.strptime((val or "").strip(), "%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _next_req_no(site_id):
    prefix = (get_setting(CODE, "request_prefix", site_id=site_id) or "VR").strip() or "VR"
    year = datetime.now().year
    like = f"{prefix}-{year}-%"
    existing = VehicleRequest.query.filter(VehicleRequest.req_no.like(like)).all()
    max_seq = 0
    for r in existing:
        try:
            max_seq = max(max_seq, int((r.req_no or "").rsplit("-", 1)[-1]))
        except (TypeError, ValueError):
            pass
    return f"{prefix}-{year}-{max_seq + 1:05d}"


def _active_locations(site_id):
    q = Location.query.filter_by(is_active=True)
    if site_id:
        q = q.filter((Location.site_id == site_id) | (Location.site_id.is_(None)))
    return q.order_by(Location.point_name).all()


def _active_personal_locations(site_id):
    q = PersonalLocation.query.filter_by(is_active=True)
    if site_id:
        q = q.filter((PersonalLocation.site_id == site_id) | (PersonalLocation.site_id.is_(None)))
    return q.order_by(PersonalLocation.point_name).all()


def _active_vehicles(site_id):
    q = Vehicle.query.filter_by(is_active=True)
    if site_id:
        q = q.filter((Vehicle.site_id == site_id) | (Vehicle.site_id.is_(None)))
    return q.order_by(Vehicle.reg_no).all()


def _active_purposes(site_id):
    q = VehiclePurpose.query.filter_by(is_active=True)
    if site_id:
        q = q.filter(VehiclePurpose.site_id == site_id)
    return q.order_by(VehiclePurpose.name).all()


def _active_rt_destinations(site_id):
    q = RoundTripDestination.query.filter_by(is_active=True)
    if site_id:
        q = q.filter(RoundTripDestination.site_id == site_id)
    return q.order_by(RoundTripDestination.name).all()


def _site_tariff_rates(site_id):
    rates = {
        "Single Trip": None,
        "Round Trip": None,
    }
    q = VehicleRate.query.filter_by(is_active=True)
    if site_id:
        q = q.filter(VehicleRate.site_id == site_id)
    for r in q.all():
        if r.trip_type in rates and r.amount is not None:
            rates[r.trip_type] = int(r.amount)
    rates["Return"] = rates["Round Trip"]
    return rates


def _desk_recipients(site_id):
    seen = {}
    seen_emails = set()
    for perm in ("desk", "admin"):
        for p in holders(CODE, perm, site_id=site_id):
            seen[p.employee_id] = p
            if getattr(p, "email", None):
                seen_emails.add(p.email.strip().lower())
    targets = list(seen.values())
    for perm in ("desk", "admin"):
        for em in holder_emails(CODE, perm, site_id=site_id):
            if em not in seen_emails:
                seen_emails.add(em)
                targets.append(em)
    return targets


def _admin_head_recipients(site_id):
    """Find active Admin Head(s) for site_id from org chart nodes, adminhead grants, or admin fallback."""
    seen = {}
    unit_head_ids = set()
    nodes = approvals._nodes_for_site(CODE, site_id=site_id)
    for n in nodes:
        if "unit head" in (n.label or "").lower():
            for m in n.members:
                unit_head_ids.add(m.employee_id)

    for n in nodes:
        if "admin head" in (n.label or "").lower():
            for m in n.members:
                if m.is_active and m.employee_id not in unit_head_ids:
                    seen[m.employee_id] = m

    for perm in ("adminhead",):
        for app_c in (CODE, "guest_house"):
            for p in holders(app_c, perm, site_id=site_id):
                if p.employee_id not in unit_head_ids:
                    seen.setdefault(p.employee_id, p)

    if not seen:
        for app_c in (CODE, "guest_house"):
            for p in holders(app_c, "admin", site_id=site_id):
                if p.employee_id not in unit_head_ids:
                    seen.setdefault(p.employee_id, p)

    if not seen:
        for n in nodes:
            if "admin head" in (n.label or "").lower():
                for m in n.members:
                    if m.is_active:
                        seen[m.employee_id] = m

    return list(seen.values())


def _is_user_admin_head(emp, site_id):
    if emp is None:
        return False
    if emp.is_superadmin or can(emp, CODE, "adminhead", site_id=site_id) or can(emp, CODE, "admin", site_id=site_id):
        return True
    return any(h.employee_id == emp.employee_id for h in _admin_head_recipients(site_id))


def _security_recipients(site_id):
    people = holders(CODE, "security", site_id=site_id)
    extra_emails = holder_emails(CODE, "security", site_id=site_id)
    return people + [em for em in extra_emails if em]


def _get(req_id):
    req = db.session.get(VehicleRequest, req_id) or abort(404)
    if g.get("site_id") and req.site_id and req.site_id != g.site_id:
        abort(403)
    return req


def _can_view(req):
    if g.user.is_superadmin or req.applicant_id == g.user.employee_id:
        return True
    if any(can(g.user, CODE, p) for p in ("desk", "adminhead", "security", "reports", "admin")) or _is_user_admin_head(g.user, req.site_id):
        return True
    return ApprovalTask.query.filter(
        ApprovalTask.app_code == CODE,
        ApprovalTask.ref_id == req.id,
        ApprovalTask.candidates.contains(f",{g.user.employee_id},", autoescape=True),
    ).first() is not None


# ---------------------------------------------------------------- registry hooks
def approval_record(ref_id):
    return db.session.get(VehicleRequest, ref_id)


def badge(emp):
    ensure_vr_table_ready()
    sid = getattr(g, "site_id", None)
    if not is_app_enabled_for_site(CODE, sid):
        return 0
    n = len(approvals.pending_for(emp, CODE, site_id=sid))
    if can(emp, CODE, "desk", site_id=sid) or emp.is_superadmin:
        q = VehicleRequest.query.filter_by(status="approved")
        if sid:
            q = q.filter(VehicleRequest.site_id == sid)
        n += q.count()
    if _is_user_admin_head(emp, sid):
        q = VehicleRequest.query.filter_by(status="arranged_pending")
        if sid:
            q = q.filter(VehicleRequest.site_id == sid)
        n += q.count()
    return n


def user_requests(emp):
    ensure_vr_table_ready()
    return (
        VehicleRequest.query
        .filter(VehicleRequest.applicant_id == emp.employee_id, VehicleRequest.status != "draft")
        .order_by(VehicleRequest.id.desc())
        .limit(10)
        .all()
    )


def _build_request_summary_email(req, greeting, intro_plain, intro_html, status_text, closing_plain, closing_html):
    """Build consistent plain-text and HTML table email payloads for vehicle requisitions."""
    ret_str = (
        f"Yes ({req.return_at:%d %b %Y %I:%M %p})"
        if req.return_required and req.return_at
        else ("Yes" if req.return_required else "No")
    )
    rows = [
        ("Requisition No.", req.req_no),
        ("Request Type", f"{req.request_type} ({req.cost_account})"),
        ("Requestor", f"{req.requestor_name} ({req.employee_code} · {req.department or '-'})"),
        ("Contact No.", req.contact_no or "-"),
        ("Purpose", req.purpose or "-"),
        ("Travel Date & Time", f"{req.travel_date:%d %b %Y} · {req.reporting_time:%I:%M %p}"),
        ("Pickup Location", req.pickup_location),
        ("Destination", req.destination),
        ("Return Required", ret_str),
        ("Passengers", f"{req.passenger_count}" + (f" ({req.passenger_names})" if req.passenger_names else "")),
        ("Status", status_text),
    ]
    plain = (
        f"{greeting}\n\n"
        f"{intro_plain}\n\n"
        + "\n".join(f"{k}: {v}" for k, v in rows)
        + (f"\n\n{closing_plain}\n" if closing_plain else "\n")
    )
    rows_html = "".join(
        f'<tr><td style="border:1px solid #cbd5e1;padding:7px 12px;background:#f8fafc;font-weight:600;width:32%">{escape(str(k))}</td>'
        f'<td style="border:1px solid #cbd5e1;padding:7px 12px">{escape(str(v))}</td></tr>'
        for k, v in rows
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0f172a;max-width:600px">'
        f'<p style="margin:0 0 10px">{escape(greeting)}</p>'
        f'<p style="margin:0 0 14px">{intro_html}</p>'
        f'<table style="border-collapse:collapse;width:100%;font-size:13px;margin:12px 0">{rows_html}</table>'
        + (
            (
                closing_html
                if closing_html.lstrip().startswith("<p")
                else f'<p style="margin:14px 0 0;color:#475569;font-size:12.5px">{closing_html}</p>'
            )
            if closing_html else ""
        )
        + "</div>"
    )
    return plain, html_body


def _notify_requestor_submitted(req, editing=False):
    """Send confirmation email and in-app update to the requestor when a vehicle requisition is raised."""
    if not req.applicant:
        return
    action_word = "resubmitted" if editing else "submitted"
    if req.status == "approved":
        status_text = "Sent to Admin Desk (waiting for vehicle allocation)"
        next_step = "Your request has been forwarded to the Administration Desk for vehicle allocation."
    else:
        status_text = "Pending approval"
        next_step = "You will be notified once it is approved and the vehicle is allocated by Administration Desk."
    plain, html_body = _build_request_summary_email(
        req,
        greeting=f"Dear {req.applicant.name},",
        intro_plain=f"Your vehicle requisition {req.req_no} has been {action_word} successfully.",
        intro_html=f"Your vehicle requisition <b>{escape(req.req_no)}</b> has been {action_word} successfully.",
        status_text=status_text,
        closing_plain=next_step,
        closing_html=escape(next_step),
    )
    notify(
        [req.applicant], CODE, req.id,
        title=f"Vehicle Requisition {req.req_no} {action_word}",
        url=url_for("vehicle_req.request_view", req_id=req.id),
        body=plain,
        kind="update",
        include_link_in_email=False,
        html_body=html_body,
    )


def _notify_desk_allocation_needed(req, title=None):
    """Notify Admin Desk in-app and via email with full request details and allocation link."""
    desk_targets = _desk_recipients(req.site_id)
    if not desk_targets:
        return
    base_url = (
        request.host_url
        if has_request_context()
        else (current_app.config.get("BASE_URL") or "http://localhost:5050")
    ).rstrip("/")
    arrange_path = (
        url_for("vehicle_req.arrange", req_id=req.id, site_id=req.site_id)
        if req.site_id
        else url_for("vehicle_req.arrange", req_id=req.id)
    )
    arrange_url = f"{base_url}{arrange_path}"
    site_obj = req.site or (req.applicant.site if req.applicant else None)
    site_suffix = f" ({site_obj.name})" if site_obj else ""
    plain, desk_html = _build_request_summary_email(
        req,
        greeting="Dear Administration Desk,",
        intro_plain=f"Vehicle Requisition {req.req_no} ({req.request_type}) is waiting for allocation in Admin Desk.",
        intro_html=f"Vehicle Requisition <b>{escape(req.req_no)}</b> is <b>waiting for allocation in Admin Desk</b>.",
        status_text="Waiting for allocation in Admin Desk",
        closing_plain=(
            f"Please proceed with the vehicle allocation in One Nest{site_suffix}:\n"
            f"{arrange_url}"
        ),
        closing_html=(
            f'<p style="margin:14px 0">Please proceed with the vehicle allocation in One Nest{escape(site_suffix)}:</p>'
            f'<p style="margin:14px 0">'
            f'<a href="{escape(arrange_url)}" style="display:inline-block;background:#1565c0;color:#ffffff;text-decoration:none;padding:10px 20px;border-radius:6px;font-weight:600;font-size:14px">Allocate Vehicle{escape(site_suffix)}</a>'
            f"</p>"
            f'<p style="margin:0 0 14px 0;font-size:12.5px;color:#475569">Direct link: <a href="{escape(arrange_url)}" style="color:#1565c0">{escape(arrange_url)}</a></p>'
            f'<p style="margin:16px 0 0 0">Best regards,<br>Admin</p>'
        ),
    )
    notify(
        desk_targets, CODE, req.id,
        title=title or f"{req.req_no} waiting for allocation in Admin Desk",
        url=arrange_path,
        body=plain,
        kind="action",
        include_link_in_email=False,
        html_body=desk_html,
    )


def on_approval(ref_id, outcome, actor, remarks):
    req = db.session.get(VehicleRequest, ref_id)
    if req is None:
        return
    if outcome == "approved":
        req.status, req.decided_at = "approved", datetime.now()
        log_activity(CODE, req.id, actor, "Approved — forwarded to Administration Desk", remarks)
        notify(
            [req.applicant], CODE, req.id,
            title=f"{req.req_no} approved",
            url=url_for("vehicle_req.request_view", req_id=req.id),
            body="Your vehicle requisition has been approved and sent to the Administration Desk (waiting for vehicle allocation).",
            include_link_in_email=False,
        )
        _notify_desk_allocation_needed(req, title=f"{req.req_no} approved - waiting for allocation in Admin Desk")
    elif outcome == "rejected":
        req.status, req.decided_at = "rejected", datetime.now()
        log_activity(CODE, req.id, actor, "Rejected", remarks)
        notify(
            [req.applicant], CODE, req.id,
            title=f"{req.req_no} rejected",
            url=url_for("vehicle_req.request_view", req_id=req.id),
            body=remarks,
            include_link_in_email=False,
        )
    elif outcome == "returned":
        req.status = "returned"
        log_activity(CODE, req.id, actor, "Sent back for changes", remarks)
        notify(
            [req.applicant], CODE, req.id,
            title=f"{req.req_no} sent back",
            url=url_for("vehicle_req.edit_request", req_id=req.id),
            body=remarks,
            kind="action",
            include_link_in_email=False,
        )


# ---------------------------------------------------------------- emails
def _make_arr_token(req_id, emp_id, action):
    s = URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "vr-arr-secret"), salt="vr-arrangement-approval")
    return s.dumps({"req_id": req_id, "emp_id": emp_id, "action": action})


def _verify_arr_token(token, max_age=86400 * 14):
    s = URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "vr-arr-secret"), salt="vr-arrangement-approval")
    try:
        data = s.loads(token, max_age=max_age)
    except SignatureExpired:
        raise ValueError("This arrangement approval link has expired.")
    except BadSignature:
        raise ValueError("Invalid or corrupted approval link.")
    req = db.session.get(VehicleRequest, data.get("req_id")) or abort(404)
    actor = db.session.get(Employee, data.get("emp_id"))
    if not actor:
        raise ValueError("Admin Head account not found.")
    return req, actor, data.get("action")


def _send_admin_head_email(req):
    heads = _admin_head_recipients(req.site_id)
    if not heads:
        return
    base_url = request.host_url.rstrip("/")
    view_url = f"{base_url}{url_for('vehicle_req.request_view', req_id=req.id)}"
    notify(
        heads, CODE, req.id,
        title=f"Vehicle Allocation Approval Needed: {req.req_no}",
        url=url_for('vehicle_req.request_view', req_id=req.id),
        body=f"{req.vehicle_label} allocated for {req.applicant.name} on {req.travel_date:%d %b %Y}.",
        kind="action",
        email=False,
    )
    for person in heads:
        if not person.email:
            continue
        t_app = _make_arr_token(req.id, person.employee_id, "approve")
        t_ret = _make_arr_token(req.id, person.employee_id, "return")
        approve_url = f"{base_url}{url_for('vehicle_req.arrangement_email_action', token=t_app)}"
        return_url = f"{base_url}{url_for('vehicle_req.arrangement_email_action', token=t_ret)}"
        html_body = render_template(
            "vehicle_req/arrangement_approval_mail.html",
            req=req, person=person, approve_url=approve_url, return_url=return_url, view_url=view_url,
        )
        plain = (
            f"Dear {person.name},\n\n"
            f"Admin Desk has allocated a vehicle for {req.req_no} ({req.request_type}) and awaits your approval:\n"
            f"Requestor: {req.requestor_name} ({req.employee_code})\n"
            f"Travel: {req.travel_date:%d %b %Y} at {req.reporting_time:%I:%M %p} · {req.pickup_location} -> {req.destination}\n"
            f"Vehicle: {req.vehicle_no} | Driver: {req.driver_name or '-'} ({req.driver_phone or '-'})\n"
            f"Duty Slip No.: {req.duty_slip_no or '-'}\n\n"
            f"Approve & Confirm: {approve_url}\nReturn to Desk: {return_url}\nView: {view_url}\n"
        )
        send_mail([person], f"[One Nest] Vehicle Allocation Approval: {req.req_no}", plain, html_body=html_body)


def _send_confirmation_emails(req):
    base_url = request.host_url.rstrip("/") if request else ""
    ticket_url = f"{base_url}{url_for('vehicle_req.download_ticket', req_id=req.id)}"
    view_url = f"{base_url}{url_for('vehicle_req.request_view', req_id=req.id)}"
    feedback_url = (
        f"{base_url}{url_for('vehicle_req.trip_feedback', token=_make_feedback_token(req.id, req.applicant.employee_id))}"
        if req.applicant else ""
    )
    html_body = render_template(
        "vehicle_req/confirmation_mail.html",
        req=req, ticket_url=ticket_url, view_url=view_url, feedback_url=feedback_url,
    )
    plain = (
        f"Vehicle Requisition Confirmed: {req.req_no}\n\n"
        f"Request Type: {req.request_type} ({req.cost_account})\n"
        f"Requestor: {req.requestor_name} ({req.employee_code} · {req.department or '-'})\n"
        f"Travel: {req.travel_date:%d %b %Y} at {req.reporting_time:%I:%M %p}\n"
        f"Route: {req.pickup_location} -> {req.destination}\n"
        f"Vehicle No.: {req.vehicle_no}\n"
        f"Driver: {req.driver_name or '-'} ({req.driver_phone or '-'})\n"
        f"Vendor: {req.vendor_name or '-'} | Duty Slip No.: {req.duty_slip_no or '-'}\n"
        + (f"Vehicle Reporting Time: {req.vehicle_reporting_time:%I:%M %p}\n" if req.vehicle_reporting_time else "")
        + f"\nTicket / Duty Slip: {ticket_url}\n"
        + (f"After Trip — Confirm Completed & Rate Driver/Arrangement: {feedback_url}\n" if feedback_url else "")
    )
    subject = f"[One Nest] Vehicle Confirmed: {req.req_no} ({req.vehicle_no})"

    # 1. Requestor in To, with Admin Desk, Security & Vendor in CC
    to_targets = [req.applicant] if (req.applicant and req.applicant.email) else []
    seen_emails = {req.applicant.email.strip().lower()} if to_targets else set()

    cc_candidates = []
    cc_candidates.extend(_desk_recipients(req.site_id))
    cc_candidates.extend(_security_recipients(req.site_id))
    if req.vendor_email:
        cc_candidates.append(req.vendor_email.strip().lower())

    cc_targets = []
    for item in cc_candidates:
        em = (item.email if hasattr(item, "email") else str(item or "")).strip().lower()
        if em and em not in seen_emails:
            seen_emails.add(em)
            cc_targets.append(item)

    if to_targets:
        send_mail(to_targets, subject, plain, cc=cc_targets or None, html_body=html_body)
    elif cc_targets:
        send_mail(cc_targets, subject, plain, html_body=html_body)


def _make_feedback_token(req_id, emp_id):
    s = URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "vr-fb-secret"), salt="vr-trip-feedback")
    return s.dumps({"req_id": req_id, "emp_id": emp_id})


def _verify_feedback_token(token, max_age=86400 * 30):
    s = URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "vr-fb-secret"), salt="vr-trip-feedback")
    try:
        data = s.loads(token, max_age=max_age)
    except SignatureExpired:
        raise ValueError("This trip feedback link has expired.")
    except BadSignature:
        raise ValueError("Invalid or corrupted trip feedback link.")
    req = db.session.get(VehicleRequest, data.get("req_id")) or abort(404)
    actor = db.session.get(Employee, data.get("emp_id"))
    if not actor:
        raise ValueError("User account not found.")
    return req, actor


def _driver_display_name(req):
    return (
        (req.driver_name or "").strip()
        or (f"{req.vendor_name} ({req.vehicle_no or '-'})" if req.vendor_name else (req.vehicle_no or "Assigned Driver"))
    )


def _driver_rating_key(req):
    src = (req.vehicle_source or "company").strip().lower()
    name = (req.driver_name or "").strip()
    phone = re.sub(r"\D", "", req.driver_phone or "")[-10:]
    fallback = (req.vehicle_no or req.vendor_name or "driver").strip().lower()
    return f"{src}:{name.lower() or fallback}:{phone}"


def _vehicle_driver_rating_map(site_id):
    q = VehicleDriverRating.query
    if site_id:
        q = q.filter(VehicleDriverRating.site_id == site_id)
    out = {}
    for d in q.all():
        clean_p = re.sub(r"\D", "", d.driver_phone or "")[-10:]
        out[(d.vehicle_source, (d.driver_name or "").strip().lower(), clean_p)] = d
        out[(d.vehicle_source, (d.driver_name or "").strip().lower(), "")] = d
    return out


def _can_requestor_complete(req):
    if req.status != "arranged":
        return False
    start_t = req.vehicle_reporting_time or req.reporting_time
    return datetime.now() >= datetime.combine(req.travel_date, start_t)


def _record_trip_rating(req, actor, admin_rating, driver_rating, remarks):
    if req.rated_at is not None:
        return False
    completed_by_user = req.status == "arranged"
    if completed_by_user:
        req.status = "completed"
        req.completed_at = datetime.now()
    req.admin_rating = admin_rating
    req.driver_rating = driver_rating
    req.feedback_remarks = (remarks or "").strip() or None
    req.rated_at = datetime.now()

    key = _driver_rating_key(req)
    q = VehicleDriverRating.query.filter_by(driver_key=key)
    if req.site_id:
        q = q.filter(VehicleDriverRating.site_id == req.site_id)
    else:
        q = q.filter(VehicleDriverRating.site_id.is_(None))
    drv = q.first()
    if drv is None:
        drv = VehicleDriverRating(
            site_id=req.site_id,
            driver_key=key,
            vehicle_source=(req.vehicle_source or "company").strip().lower(),
            driver_name=_driver_display_name(req),
            total_ratings=0,
            rating_sum=0,
            avg_rating=0.0,
        )
        db.session.add(drv)
    drv.driver_name = _driver_display_name(req)
    drv.driver_phone = req.driver_phone or drv.driver_phone
    drv.vendor_name = req.vendor_name or drv.vendor_name
    drv.vehicle_no = req.vehicle_no or drv.vehicle_no
    drv.total_ratings = (drv.total_ratings or 0) + 1
    drv.rating_sum = (drv.rating_sum or 0) + driver_rating
    drv.avg_rating = round(drv.rating_sum / drv.total_ratings, 2)
    drv.last_rated_at = req.rated_at
    act_title = (
        f"Trip completed & rated by requestor (Admin: {admin_rating}/5, Driver: {driver_rating}/5)"
        if completed_by_user
        else f"Trip rated (Admin: {admin_rating}/5, Driver: {driver_rating}/5)"
    )
    log_activity(CODE, req.id, actor, act_title, req.feedback_remarks or "")
    if completed_by_user:
        desk_targets = _desk_recipients(req.site_id)
        if desk_targets:
            notify(
                desk_targets, CODE, req.id,
                title=f"{req.req_no} trip completed & rated by {req.requestor_name}",
                url=url_for("vehicle_req.request_view", req_id=req.id),
                body=f"Admin arrangement: {admin_rating}/5 · Driver ({drv.driver_name}): {driver_rating}/5",
                email=False,
            )
    return True


def _send_completion_rating_email(req):
    if not req.applicant:
        return
    base_url = request.host_url.rstrip("/") if request else ""
    token = _make_feedback_token(req.id, req.applicant.employee_id)
    feedback_url = f"{base_url}{url_for('vehicle_req.trip_feedback', token=token)}"
    driver_label = _driver_display_name(req)
    source_label = "Company Driver" if req.vehicle_source == "company" else "Hired Driver"
    notify(
        [req.applicant], CODE, req.id,
        title=f"Please rate your ride: {req.req_no}",
        url=url_for("vehicle_req.request_view", req_id=req.id) + "#trip_rating_card",
        body=f"Your trip {req.req_no} ({req.pickup_location} -> {req.destination}) is completed. Please rate the Admin arrangement and driver {driver_label} — this will help us improve our service.",
        kind="action",
        email=False,
    )
    if not req.applicant.email:
        return
    rows = [
        ("Requisition No.", req.req_no),
        ("Route", f"{req.pickup_location} -> {req.destination}"),
        ("Travel Date & Time", f"{req.travel_date:%d %b %Y} · {req.reporting_time:%I:%M %p}"),
        ("Vehicle Arranged", f"{req.vehicle_no or '-'} ({req.vendor_name or 'Company Fleet'})"),
        ("Driver", f"{driver_label} ({source_label})" + (f" · {req.driver_phone}" if req.driver_phone else "")),
        ("Duty Slip No.", req.duty_slip_no or "-"),
    ]
    plain = (
        f"Dear {req.applicant.name},\n\n"
        f"Your Vehicle Requisition {req.req_no} has been marked Completed.\n"
        "Please rate the vehicle arrangement done by Admin Desk and the driver — this will help us improve our service:\n\n"
        + "\n".join(f"{k}: {v}" for k, v in rows)
        + f"\n\nSubmit Your Rating: {feedback_url}\n"
    )
    rows_html = "".join(
        f'<tr><td style="border:1px solid #cbd5e1;padding:7px 12px;background:#f8fafc;font-weight:600;width:32%">{k}</td>'
        f'<td style="border:1px solid #cbd5e1;padding:7px 12px">{v}</td></tr>'
        for k, v in rows
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0f172a;max-width:600px">'
        f'<p style="margin:0 0 10px">Dear {req.applicant.name},</p>'
        f'<p style="margin:0 0 12px">Your Vehicle Requisition <b>{req.req_no}</b> has been marked <b>Completed</b>.</p>'
        '<p style="margin:0 0 12px">Please share your <b>1 to 5 rating</b> for the <b>vehicle arrangement done by Admin Desk</b> and for the <b>driver</b> — <b>this will help us improve our service</b>:</p>'
        f'<table style="border-collapse:collapse;width:100%;font-size:13px;margin:10px 0">{rows_html}</table>'
        f'<p style="margin:18px 0"><a href="{feedback_url}" style="background:#0284c7;color:#fff;padding:11px 22px;text-decoration:none;border-radius:6px;font-weight:700">Rate Arrangement &amp; Driver</a></p>'
        '</div>'
    )
    send_mail([req.applicant], f"[One Nest] Rate Trip Arrangement & Driver: {req.req_no}", plain, html_body=html_body)


def _get_user_rating(employee_id, site_id):
    from types import SimpleNamespace
    q = VehicleUserRating.query.filter_by(employee_id=employee_id)
    if site_id:
        q = q.filter(VehicleUserRating.site_id == site_id)
    else:
        q = q.filter(VehicleUserRating.site_id.is_(None))
    row = q.first()
    if row is not None:
        return row
    return SimpleNamespace(rating_score=5, rating_label="Good", cancel_count=0, last_cancelled_at=None)


def _ratings_map(employee_ids, site_id):
    ids = {e for e in employee_ids if e}
    if not ids:
        return {}
    q = VehicleUserRating.query.filter(VehicleUserRating.employee_id.in_(ids))
    if site_id:
        q = q.filter(VehicleUserRating.site_id == site_id)
    else:
        q = q.filter(VehicleUserRating.site_id.is_(None))
    return {r.employee_id: r for r in q.all()}


def _mark_user_cancellation_rating(employee_id, site_id):
    q = VehicleUserRating.query.filter_by(employee_id=employee_id)
    if site_id:
        q = q.filter(VehicleUserRating.site_id == site_id)
    else:
        q = q.filter(VehicleUserRating.site_id.is_(None))
    row = q.first()
    if row is None:
        row = VehicleUserRating(
            site_id=site_id,
            employee_id=employee_id,
            rating_score=5,
            rating_label="Good",
            cancel_count=0,
        )
        db.session.add(row)
    row.cancel_count = (row.cancel_count or 0) + 1
    row.rating_score = max(1, (row.rating_score if row.rating_score is not None else 5) - 2)
    row.rating_label = "Low"
    row.last_cancelled_at = datetime.now()
    db.session.flush()
    return row


def _cancel_cutoff_info(req, user):
    raw_cutoff = get_setting(CODE, "cancel_cutoff_hours", site_id=req.site_id)
    cutoff_hours = max(0, int(4 if raw_cutoff is None else raw_cutoff))
    if can(user, CODE, "desk") or can(user, CODE, "admin") or user.is_superadmin:
        return False, None, cutoff_hours
    travel_dt = datetime.combine(req.travel_date, req.reporting_time)
    rem_sec = (travel_dt - datetime.now()).total_seconds()
    if cutoff_hours > 0 and rem_sec < cutoff_hours * 3600:
        return True, f"Requests cannot be cancelled within {cutoff_hours} hours of scheduled travel time.", cutoff_hours
    if rem_sec <= 0:
        return True, "Requests cannot be cancelled after scheduled travel time.", cutoff_hours
    return False, None, cutoff_hours


def _star_text(score):
    sc = max(1, min(5, int(score if score is not None else 5)))
    return f"{'★' * sc}{'☆' * (5 - sc)}"


def _send_cancellation_emails(req, cancelled_by, rating_obj):
    targets = []
    if get_setting(CODE, "cancel_notify_desk", site_id=req.site_id):
        desk_people = _desk_recipients(req.site_id)
        targets.extend(desk_people)
        if desk_people:
            notify(
                desk_people, CODE, req.id,
                title=f"{req.req_no} cancelled",
                url=url_for("vehicle_req.request_view", req_id=req.id),
                body=f"Cancelled by {cancelled_by.name}. Reason: {req.cancel_reason}",
                email=False,
            )
    if get_setting(CODE, "cancel_notify_approvers", site_id=req.site_id):
        for t in ApprovalTask.query.filter_by(app_code=CODE, ref_id=req.id).all():
            targets.extend(t.candidate_people)
            if t.acted_by:
                targets.append(t.acted_by)
        targets.extend(_admin_head_recipients(req.site_id))
    if get_setting(CODE, "cancel_notify_security", site_id=req.site_id):
        targets.extend(_security_recipients(req.site_id))
    if get_setting(CODE, "cancel_notify_vendor", site_id=req.site_id) and req.vendor_email:
        targets.append(req.vendor_email.strip().lower())

    extra_raw = get_setting(CODE, "cancel_extra_emails", site_id=req.site_id) or ""
    for part in re.split(r"[,;]+", extra_raw):
        em = part.strip().lower()
        if em and "@" in em:
            targets.append(em)

    seen_emails = set()
    unique_targets = []
    for item in targets:
        em = (item.email if hasattr(item, "email") else str(item or "")).strip().lower()
        if em and em not in seen_emails:
            seen_emails.add(em)
            unique_targets.append(item)

    if not unique_targets:
        return

    rating_str = _star_text(rating_obj.rating_score)
    subject = f"[One Nest] Vehicle Requisition Cancelled: {req.req_no}"
    rows = [
        ("Requisition No.", req.req_no),
        ("Request Type", f"{req.request_type} ({req.cost_account})"),
        ("Requestor", f"{req.requestor_name} ({req.employee_code})"),
        ("User Rating", rating_str),
        ("Cancelled By", f"{cancelled_by.name} ({cancelled_by.employee_id})"),
        ("Cancellation Reason", req.cancel_reason or "-"),
        ("Travel Date & Time", f"{req.travel_date:%d %b %Y} · {req.reporting_time:%I:%M %p}"),
        ("Route", f"{req.pickup_location} -> {req.destination}"),
    ]
    if req.vehicle_no:
        rows.append(("Allocated Vehicle", f"{req.vehicle_no} (Duty Slip: {req.duty_slip_no or '-'})"))
    plain = "\n".join(f"{k}: {v}" for k, v in rows)
    rows_html = "".join(
        f'<tr><td style="border:1px solid #cbd5e1;padding:7px 12px;background:#f8fafc;font-weight:600;width:32%">{k}</td>'
        f'<td style="border:1px solid #cbd5e1;padding:7px 12px">{v}</td></tr>'
        for k, v in rows
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0f172a;max-width:600px">'
        f'<p style="margin:0 0 12px">Vehicle Requisition <b>{req.req_no}</b> has been <b style="color:#b91c1c">Cancelled</b>.</p>'
        f'<table style="border-collapse:collapse;width:100%;font-size:13px;margin:10px 0">{rows_html}</table>'
        '</div>'
    )
    send_mail(unique_targets, subject, plain, html_body=html_body)


# ---------------------------------------------------------------- vehicle board helper
def _combined_vehicle_grid(start_date, days_count, site_id):
    dates = [start_date + timedelta(days=i) for i in range(days_count)]
    window_start = datetime.combine(start_date, datetime.min.time())
    window_end = window_start + timedelta(days=days_count)
    vehicles = _active_vehicles(site_id)

    gh_trips = Trip.query.join(GuestRequest).filter(
        Trip.source == "company",
        Trip.vehicle_id.isnot(None),
        GuestRequest.status.in_(("approved", "arranged_pending", "arranged", "completed")),
        Trip.end > window_start,
        Trip.start < window_end,
    ).all()

    vr_bookings = VehicleRequest.query.filter(
        VehicleRequest.vehicle_source == "company",
        VehicleRequest.vehicle_id.isnot(None),
        VehicleRequest.status.in_(VR_BOOKED_STATUSES),
    ).all()

    today = date.today()
    grid = []
    for v in vehicles:
        day_cells = []
        for d in dates:
            d_start = datetime.combine(d, datetime.min.time())
            d_end = d_start + timedelta(days=1)
            v_trips = [t for t in gh_trips if t.vehicle_id == v.id and t.start < d_end and t.end > d_start]
            v_vrs = [vr for vr in vr_bookings if vr.vehicle_id == v.id and vr.booking_span()[0] < d_end and vr.booking_span()[1] > d_start]
            day_cells.append({
                "date": d,
                "is_today": d == today,
                "status": "booked" if (v_trips or v_vrs) else "vacant",
                "gh_trips": v_trips,
                "vr_bookings": v_vrs,
            })
        grid.append({"vehicle": v, "days": day_cells})
    return dates, grid


# ---------------------------------------------------------------- views
@bp.get("/")
@P("use")
def index():
    return redirect(url_for("vehicle_req.dashboard"))


def _pending_rating_context(reqs, user):
    can_complete_ids = {r.id for r in reqs if _can_requestor_complete(r)}
    unrated_completed_ids = {r.id for r in reqs if r.status == "completed" and r.rated_at is None}
    pending_rating_reqs = [r for r in reqs if r.id in can_complete_ids or r.id in unrated_completed_ids]
    added = False
    for r in pending_rating_reqs:
        existing = (
            Notification.query
            .filter_by(employee_id=user.employee_id, app_code=CODE, ref_id=r.id, kind="action")
            .filter(Notification.title.ilike("%rate%"))
            .first()
        )
        if existing is None:
            driver_label = _driver_display_name(r)
            notify(
                [user], CODE, r.id,
                title=f"Please rate your ride: {r.req_no}",
                url=url_for("vehicle_req.request_view", req_id=r.id) + "#trip_rating_card",
                body=f"Please rate the vehicle arrangement and driver ({driver_label}) for {r.req_no} — this will help us improve our service.",
                kind="action",
                email=False,
            )
            added = True
    if added:
        db.session.commit()
    return can_complete_ids, unrated_completed_ids, pending_rating_reqs


@bp.get("/dashboard")
@P("use")
def dashboard():
    sid = g.get("site_id")
    q = VehicleRequest.query
    if sid:
        q = q.filter(VehicleRequest.site_id == sid)
    my_q = q.filter_by(applicant_id=g.user.employee_id)
    is_admin_view = bool(g.user.is_superadmin or can(g.user, CODE, "admin"))
    stats = {
        "my_total": my_q.count(),
        "my_active": my_q.filter(VehicleRequest.status.in_(VR_ACTIVE_STATUSES)).count(),
        "pending_my_approval": len(approvals.pending_for(g.user, CODE, site_id=sid)),
        "to_arrange": (q if is_admin_view else my_q).filter_by(status="approved").count(),
    }
    show_vehicle_availability = is_admin_view
    if show_vehicle_availability:
        dates, vehicle_grid = _combined_vehicle_grid(date.today(), 7, sid)
    else:
        dates, vehicle_grid = [], []
    all_mine_for_rate = my_q.filter(VehicleRequest.status.in_(("arranged", "completed")), VehicleRequest.rated_at.is_(None)).order_by(VehicleRequest.id.desc()).all()
    _, _, pending_rating_reqs = _pending_rating_context(all_mine_for_rate, g.user)
    recent_mine = my_q.filter(VehicleRequest.status != "draft").order_by(VehicleRequest.id.desc()).limit(6).all()
    return render_template(
        "vehicle_req/dashboard.html",
        stats=stats, dates=dates, vehicle_grid=vehicle_grid, recent_mine=recent_mine,
        pending_rating_reqs=pending_rating_reqs,
        show_vehicle_availability=show_vehicle_availability,
    )


@bp.route("/new", methods=["GET", "POST"])
@bp.route("/requests/<int:req_id>/edit", methods=["GET", "POST"])
@P("use")
def new_request(req_id=None):
    return _form(req_id)


def edit_request(req_id):
    return _form(req_id)


bp.add_url_rule("/requests/<int:req_id>/edit", "edit_request", edit_request, methods=["GET", "POST"])


def _allowed_request_types(site_id):
    types = []
    if get_setting(CODE, "allow_official", site_id=site_id):
        types.append("Official")
    if get_setting(CODE, "allow_personal", site_id=site_id):
        types.append("Personal")
    return types


def _process_vr_ticket_upload(uploaded_file, existing_file, has_raw, required_flag, errors, label="travel ticket"):
    has_new = bool(uploaded_file and uploaded_file.filename)
    saved_filename = None
    if has_new:
        orig_name = Path(uploaded_file.filename).name
        ext = Path(orig_name).suffix.lower()
        if ext not in ALLOWED_TICKET_EXTS:
            if required_flag and has_raw == "1":
                errors.append(f"Unsupported {label} file format '{ext or 'unknown'}'. Upload PDF, PNG, JPG, or WEBP.")
        else:
            safe_name = secure_filename(orig_name) or "ticket.pdf"
            unique_name = f"vr_{uuid.uuid4().hex[:10]}_{safe_name}"
            uploaded_file.save(_vr_ticket_upload_dir() / unique_name)
            saved_filename = unique_name
            existing_file = unique_name
    return saved_filename, existing_file, has_new


def _validate_vr_ticket_leg(required_flag, has_raw, existing_file, saved_filename, has_new, errors,
                            label="Travel Ticket", upload_msg="Please upload the travel ticket."):
    if not required_flag:
        return
    if has_raw not in ("1", "0"):
        errors.append(f"Please select Yes or No for {label}.")
    elif has_raw == "1" and not existing_file and not saved_filename and not has_new:
        errors.append(upload_msg)


def _resolve_vr_ticket_values(required_flag, has_raw, saved_filename, existing_file, is_draft=False):
    if is_draft:
        if saved_filename or existing_file:
            has_val = (has_raw != "0")
            file_val = Path(saved_filename or existing_file).name if has_val else None
            return has_val, file_val
        if has_raw == "0":
            return False, None
        return None, None
    if not required_flag:
        return None, None
    if has_raw == "0":
        return False, None
    if saved_filename or existing_file:
        return True, Path(saved_filename or existing_file).name
    return False, None


_VR_DRAFT_FIELDS = (
    "request_type", "trip_kind", "personal_for", "family_member_name", "family_contact_no",
    "required_on", "contact_no", "purpose", "travel_date", "reporting_time",
    "pickup_location", "destination", "round_trip_destination", "transit_details",
    "has_ticket", "ticket_file_existing",
    "return_has_ticket", "return_ticket_file_existing",
    "return_date", "return_time",
    "return_pickup_location", "return_destination", "return_transit_details",
    "passenger_count", "passenger_names", "is_emergency", "emergency_reason",
    "cost_center", "declaration_signed_name", "declaration_signed_date", "declaration_accepted",
)


def _session_draft_key(site_id):
    emp_id = g.user.employee_id if g.get("user") else "anon"
    return f"vr_new_draft:{site_id or 'global'}:{emp_id}"


def _clear_session_draft(site_id):
    session.pop(_session_draft_key(site_id), None)
    session["vr_clear_client_draft"] = True


def _form_vals_from_record(rec):
    if not rec:
        return {}
    has_ticket_val = ""
    if rec.ticket_file:
        has_ticket_val = "1"
    elif rec.has_ticket is False:
        has_ticket_val = "0"
    ret_has_ticket_val = ""
    if rec.return_ticket_file:
        ret_has_ticket_val = "1"
    elif rec.return_has_ticket is False:
        ret_has_ticket_val = "0"
    ret_diff = (rec.trip_kind == "Return")
    return {
        "request_type": rec.request_type or "Official",
        "trip_kind": rec.trip_kind or ("Round Trip" if rec.return_required else "Single Trip"),
        "personal_for": ("Someone Else" if rec.personal_for in ("Someone Else", "Family") else (rec.personal_for or "Self")),
        "family_member_name": rec.family_member_name or "",
        "family_contact_no": rec.family_contact_no or "",
        "required_on": rec.required_on.strftime("%Y-%m-%d") if rec.required_on else date.today().strftime("%Y-%m-%d"),
        "contact_no": rec.contact_no or "",
        "purpose": rec.purpose or "",
        "travel_date": rec.travel_date.strftime("%Y-%m-%d") if (rec.travel_date and rec.travel_date.year > 1900) else "",
        "reporting_time": rec.reporting_time.strftime("%H:%M") if (rec.reporting_time and rec.reporting_time.second != 1) else "",
        "pickup_location": rec.pickup_location or "",
        "destination": rec.destination or "",
        "round_trip_destination": rec.destination if rec.trip_kind == "Round Trip" else "",
        "transit_details": rec.transit_details or "",
        "has_ticket": has_ticket_val,
        "ticket_file_existing": rec.ticket_file or "",
        "return_has_ticket": ret_has_ticket_val,
        "return_ticket_file_existing": rec.return_ticket_file or "",
        "return_date": rec.return_at.strftime("%Y-%m-%d") if (ret_diff and rec.return_at) else "",
        "return_time": rec.return_at.strftime("%H:%M") if rec.return_at else "",
        "return_pickup_location": rec.return_pickup_location or "",
        "return_destination": rec.return_destination or "",
        "return_transit_details": rec.return_transit_details or "",
        "passenger_count": str(rec.passenger_count or 1),
        "passenger_names": rec.passenger_names or "",
        "is_emergency": "1" if rec.is_emergency else "",
        "emergency_reason": rec.emergency_reason or "",
        "cost_center": rec.cost_center or "",
        "declaration_signed_name": rec.declaration_signed_name or "",
        "declaration_signed_date": rec.declaration_signed_date.strftime("%Y-%m-%d") if rec.declaration_signed_date else date.today().strftime("%Y-%m-%d"),
        "declaration_accepted": "1" if rec.declaration_accepted else "",
    }


def _form_vals_from_post(f, existing_ticket="", has_ticket_override=None,
                         existing_ret_ticket="", ret_has_ticket_override=None):
    vals = {k: (f.get(k) or "") for k in _VR_DRAFT_FIELDS}
    vals["is_emergency"] = "1" if f.get("is_emergency") == "1" else ""
    vals["declaration_accepted"] = "1" if f.get("declaration_accepted") == "1" else ""
    if existing_ticket:
        vals["ticket_file_existing"] = existing_ticket
    if has_ticket_override is not None:
        vals["has_ticket"] = has_ticket_override
    if existing_ret_ticket:
        vals["return_ticket_file_existing"] = existing_ret_ticket
    if ret_has_ticket_override is not None:
        vals["return_has_ticket"] = ret_has_ticket_override
    return vals


def _form(req_id):
    sid = g.get("site_id")
    allowed_types = _allowed_request_types(sid)
    if not allowed_types:
        flash("No Vehicle Request types (Official or Personal) are enabled for this site.", "error")
        return redirect(url_for("vehicle_req.my_requests"))
    editing = _get(req_id) if req_id else None
    if editing and editing.applicant_id != g.user.employee_id and not can(g.user, CODE, "admin"):
        abort(403)
    if editing and editing.status not in ("draft", "pending", "returned"):
        flash("Requests already approved or arranged can no longer be edited.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=editing.id))

    if not editing and request.method == "GET" and request.args.get("clear") == "1":
        _clear_session_draft(sid)
        return redirect(url_for("vehicle_req.new_request"))

    copy_of = None
    if not editing and request.args.get("copy", type=int):
        src = db.session.get(VehicleRequest, request.args.get("copy", type=int))
        if src and (src.applicant_id == g.user.employee_id or can(g.user, CODE, "desk")):
            copy_of = src

    locations = _active_locations(sid)
    personal_locations = _active_personal_locations(sid)
    rt_destinations = _active_rt_destinations(sid)
    site_rates = _site_tariff_rates(sid)
    personal_require_approval = bool(get_setting(CODE, "personal_require_approval", site_id=sid))
    allow_backdated = bool(get_setting(CODE, "allow_backdated", site_id=sid))
    min_notice_hours = int(get_setting(CODE, "min_notice_hours", site_id=sid) or 24)
    official_chain = approvals.plan(
        CODE, g.user,
        {"needs_vehicle": True, "is_official": True, "is_personal": False},
        site_id=sid,
    )
    personal_chain = (
        approvals.plan(
            CODE, g.user,
            {"needs_vehicle": True, "is_official": False, "is_personal": True},
            site_id=sid,
        )
        if personal_require_approval
        else []
    )
    active_gh_reqs = GuestRequest.query.filter(
        GuestRequest.applicant_id == g.user.employee_id,
        GuestRequest.need_vehicle.is_(True),
        GuestRequest.status.in_(VR_ACTIVE_STATUSES),
    ).order_by(GuestRequest.id.desc()).all()

    default_type = allowed_types[0]
    form_data = editing or copy_of
    saved_draft = {} if (editing or copy_of) else dict(session.get(_session_draft_key(sid)) or {})
    form_vals = _form_vals_from_record(form_data) if form_data else saved_draft
    has_server_draft = bool(saved_draft) and not editing and not copy_of
    clear_client_draft = bool(session.pop("vr_clear_client_draft", False))

    def render_form(vals=None, sync_client=False):
        return render_template(
            "vehicle_req/request_form.html",
            req=form_data, editing=editing, copy_of=copy_of, locations=locations,
            personal_locations=personal_locations,
            chain=official_chain, personal_chain=personal_chain,
            personal_require_approval=personal_require_approval,
            active_gh_reqs=active_gh_reqs, today=date.today(),
            min_notice_hours=min_notice_hours, allow_backdated=allow_backdated,
            allowed_types=allowed_types, rt_destinations=rt_destinations,
            site_rates=site_rates, form_vals=vals if vals is not None else form_vals,
            has_server_draft=has_server_draft,
            clear_client_draft=clear_client_draft and not sync_client,
            sync_client_draft=sync_client,
        )

    if request.method == "POST":
        f = request.form
        req_type = (f.get("request_type") or "").strip() or default_type
        type_error = None
        if req_type not in REQUEST_TYPES or req_type not in allowed_types:
            type_error = f"{req_type} requests are not enabled for this site."
            req_type = default_type
        required_on = _parse_date(f.get("required_on")) or date.today()
        contact_no = (f.get("contact_no") or "").strip()
        purpose = (f.get("purpose") or "").strip()
        travel_date = _parse_date(f.get("travel_date"))
        reporting_time = _parse_time(f.get("reporting_time"))
        pickup_location = (f.get("pickup_location") or "").strip()
        destination = (f.get("destination") or "").strip()
        transit_details = (f.get("transit_details") or "").strip()
        trip_kind = (f.get("trip_kind") or "").strip()
        return_date_val = _parse_date(f.get("return_date"))
        return_time_val = _parse_time(f.get("return_time"))
        legacy_return_at = _parse_dt(f.get("return_at"))
        if trip_kind not in TRIP_KINDS:
            if f.get("return_required") == "1":
                if return_date_val and travel_date and return_date_val != travel_date:
                    trip_kind = "Return"
                elif legacy_return_at and travel_date and legacy_return_at.date() != travel_date:
                    trip_kind = "Return"
                else:
                    trip_kind = "Round Trip"
            else:
                trip_kind = "Single Trip"

        rt_dest_error = None
        return_required = trip_kind in ("Round Trip", "Return")
        if trip_kind == "Round Trip":
            if rt_destinations:
                rt_map = {(rd.name or "").strip().lower(): rd.name for rd in rt_destinations}
                chosen_rt = (f.get("round_trip_destination") or "").strip()
                if not chosen_rt:
                    if len(rt_destinations) == 1:
                        chosen_rt = rt_destinations[0].name
                    else:
                        rt_dest_error = "Please select a Round Trip Destination."
                elif chosen_rt.lower() in rt_map:
                    chosen_rt = rt_map[chosen_rt.lower()]
                else:
                    rt_dest_error = "Selected Round Trip Destination is not active in Round Trip Destinations master."
                destination = chosen_rt
                return_pickup_location = chosen_rt
            else:
                return_pickup_location = destination
            transit_details = ""
            return_destination = pickup_location
            return_transit_details = ""
            return_at = (
                datetime.combine(travel_date, return_time_val)
                if (travel_date and return_time_val)
                else (datetime.combine(travel_date, legacy_return_at.time()) if (travel_date and legacy_return_at) else None)
            )
        elif trip_kind == "Return":
            return_pickup_location = (f.get("return_pickup_location") or "").strip()
            return_destination = (f.get("return_destination") or "").strip()
            return_transit_details = (f.get("return_transit_details") or "").strip()
            return_at = (
                datetime.combine(return_date_val, return_time_val)
                if (return_date_val and return_time_val)
                else legacy_return_at
            )
        else:
            return_at = None
            return_pickup_location = ""
            return_destination = ""
            return_transit_details = ""

        passenger_count = f.get("passenger_count", type=int) or 1
        passenger_names = (f.get("passenger_names") or "").strip()
        is_emergency = False if req_type == "Personal" else (f.get("is_emergency") == "1")
        emergency_reason = "" if req_type == "Personal" else (f.get("emergency_reason") or "").strip()
        cost_center = (f.get("cost_center") or "").strip()
        personal_for = (f.get("personal_for") or "Self").strip()
        family_member_name = (f.get("family_member_name") or "").strip()
        family_contact_no = (f.get("family_contact_no") or "").strip()
        declaration_accepted = f.get("declaration_accepted") == "1"
        declaration_signed_name = (f.get("declaration_signed_name") or "").strip() or g.user.name
        declaration_signed_date = _parse_date(f.get("declaration_signed_date")) or date.today()

        errors = []
        if type_error:
            errors.append(type_error)
        if rt_dest_error:
            errors.append(rt_dest_error)
        if req_type != "Personal" and not purpose:
            errors.append("Purpose of Travel is required.")
        if not travel_date or not reporting_time:
            errors.append("Date of Travel and Reporting Time are required.")
        if not pickup_location or not destination:
            errors.append("Pickup Location and Destination are required.")
        if passenger_count < 1:
            errors.append("Number of Passengers must be at least 1.")
        if trip_kind == "Round Trip":
            if not return_at:
                errors.append("Return Time is required for Round Trip.")
            elif travel_date and reporting_time and return_at <= datetime.combine(travel_date, reporting_time):
                errors.append("Return Time must be after departure reporting time.")
        elif trip_kind == "Return":
            if not return_at:
                errors.append("Return Date and Return Time are required for Return.")
            elif travel_date and return_at.date() <= travel_date:
                errors.append("Return Date must be a different future date after Date of Travel (use Round Trip for same-day return).")
            if not return_pickup_location or not return_destination:
                errors.append("Return Pickup Location and Return Drop Location are required for Return.")
            if not transit_details:
                errors.append("Bus / Train / Car / Flight Details / Remarks (if any) is required for Pickup & Drop.")
            if not return_transit_details:
                errors.append("Return Bus / Train / Car / Flight Details / Remarks (if any) is required for Pickup & Drop.")

        active_locs_for_ticket = personal_locations if req_type == "Personal" else locations
        if trip_kind == "Round Trip":
            onward_ticket_needed = False
            return_ticket_needed = False
        elif trip_kind == "Return":
            onward_ticket_needed = _locations_require_ticket(active_locs_for_ticket, pickup_location, destination)
            return_ticket_needed = _locations_require_ticket(
                active_locs_for_ticket, return_pickup_location, return_destination,
            )
        else:
            onward_ticket_needed = _locations_require_ticket(active_locs_for_ticket, pickup_location, destination)
            return_ticket_needed = False

        has_ticket_raw = (f.get("has_ticket") or "").strip()
        existing_ticket = (f.get("ticket_file_existing") or (editing.ticket_file if editing else "") or "").strip()
        saved_ticket_filename, existing_ticket, has_new_ticket = _process_vr_ticket_upload(
            request.files.get("ticket_file"), existing_ticket, has_ticket_raw, onward_ticket_needed, errors,
            label="travel ticket",
        )

        ret_has_ticket_raw = (f.get("return_has_ticket") or "").strip()
        existing_ret_ticket = (
            f.get("return_ticket_file_existing") or (editing.return_ticket_file if editing else "") or ""
        ).strip()
        saved_ret_ticket_filename, existing_ret_ticket, has_new_ret_ticket = _process_vr_ticket_upload(
            request.files.get("return_ticket_file"), existing_ret_ticket, ret_has_ticket_raw,
            return_ticket_needed, errors, label="return travel ticket",
        )

        # Compatibility fallback: if only the Return leg requires a ticket and the caller sent
        # onward ticket fields without separate return_* fields, map them cleanly to Return too.
        used_legacy_onward_for_return = (
            return_ticket_needed and not onward_ticket_needed
            and not ret_has_ticket_raw and not has_new_ret_ticket and not existing_ret_ticket
            and has_ticket_raw in ("1", "0")
        )
        if used_legacy_onward_for_return:
            ret_has_ticket_raw = has_ticket_raw
            saved_ret_ticket_filename = saved_ticket_filename
            existing_ret_ticket = existing_ticket
            has_new_ret_ticket = has_new_ticket

        is_draft_action = (f.get("submit_action") == "draft") and (not editing or editing.status == "draft")
        posted_vals = _form_vals_from_post(
            f,
            existing_ticket=existing_ticket,
            has_ticket_override=("1" if saved_ticket_filename else None),
            existing_ret_ticket=existing_ret_ticket,
            ret_has_ticket_override=("1" if saved_ret_ticket_filename else None),
        )

        if is_draft_action:
            rec = editing or VehicleRequest(applicant_id=g.user.employee_id, site_id=sid)
            if not rec.req_no:
                rec.req_no = _next_req_no(sid)
            rec.request_type = req_type
            rec.required_on = required_on
            rec.department = g.user.department
            rec.requestor_name = g.user.name
            rec.employee_code = g.user.employee_id
            rec.designation = g.user.designation
            rec.contact_no = contact_no or g.user.phone
            rec.purpose = "Personal" if req_type == "Personal" else (purpose or "")
            rec.travel_date = travel_date or date(1900, 1, 1)
            rec.reporting_time = reporting_time or time(0, 0, 1)
            rec.pickup_location = pickup_location or ""
            rec.destination = destination or ""
            rec.transit_details = transit_details or None
            rec.trip_kind = trip_kind
            rec.return_required = return_required
            rec.return_at = return_at
            rec.return_pickup_location = return_pickup_location if return_required else None
            rec.return_destination = return_destination if return_required else None
            rec.return_transit_details = (return_transit_details or None) if return_required else None
            rec.has_ticket, rec.ticket_file = _resolve_vr_ticket_values(
                onward_ticket_needed, has_ticket_raw, saved_ticket_filename, existing_ticket, is_draft=True,
            )
            rec.ticket_missing_reason = None
            if trip_kind == "Return":
                rec.return_has_ticket, rec.return_ticket_file = _resolve_vr_ticket_values(
                    return_ticket_needed, ret_has_ticket_raw, saved_ret_ticket_filename, existing_ret_ticket, is_draft=True,
                )
            else:
                rec.return_has_ticket = None
                rec.return_ticket_file = None
            rec.passenger_count = max(1, passenger_count)
            rec.passenger_names = passenger_names
            rec.is_emergency = is_emergency
            rec.emergency_reason = emergency_reason if is_emergency else None
            if req_type == "Personal":
                p_for = "Someone Else" if personal_for in ("Someone Else", "Family") else "Self"
                rec.cost_account = "Employee Account"
                rec.cost_center = None
                rec.personal_for = p_for
                rec.family_member_name = family_member_name if p_for == "Someone Else" else None
                rec.family_contact_no = family_contact_no if p_for == "Someone Else" else None
                rec.personal_trip_kind = trip_kind
                rec.personal_charge = site_rates.get(trip_kind)
                rec.declaration_accepted = declaration_accepted
                rec.declaration_signed_name = declaration_signed_name
                rec.declaration_signed_date = declaration_signed_date
            else:
                rec.cost_account = "Company Account"
                rec.cost_center = cost_center or None
                rec.personal_for = None
                rec.family_member_name = None
                rec.family_contact_no = None
                rec.personal_trip_kind = None
                rec.personal_charge = None
                rec.declaration_accepted = False
                rec.declaration_signed_name = None
                rec.declaration_signed_date = None
            rec.status = "draft"
            rec.submitted_at = None
            db.session.add(rec)
            db.session.flush()
            log_activity(CODE, rec.id, g.user, "Saved as draft", f"{rec.request_type} draft saved")
            _clear_session_draft(sid)
            db.session.commit()
            flash(f"Draft {rec.req_no} saved.", "success")
            return redirect(url_for("vehicle_req.my_requests"))

        _validate_vr_ticket_leg(
            onward_ticket_needed, has_ticket_raw, existing_ticket, saved_ticket_filename, has_new_ticket, errors,
            label="Travel Ticket", upload_msg="Please upload the travel ticket.",
        )
        _validate_vr_ticket_leg(
            return_ticket_needed, ret_has_ticket_raw, existing_ret_ticket, saved_ret_ticket_filename, has_new_ret_ticket,
            errors, label="Return Travel Ticket",
            upload_msg=("Please upload the travel ticket." if used_legacy_onward_for_return else "Please upload the return travel ticket."),
        )

        if travel_date and reporting_time:
            travel_dt = datetime.combine(travel_date, reporting_time)
            now = datetime.now()
            if not allow_backdated and travel_dt < now - timedelta(minutes=5):
                errors.append("Date & Time of Travel cannot be in the past.")
            elif min_notice_hours > 0 and (travel_dt - now).total_seconds() < min_notice_hours * 3600:
                if req_type == "Personal":
                    errors.append(
                        f"Personal vehicle requests must be submitted at least {min_notice_hours} hours in advance "
                        "(emergency override is not available for Personal use)."
                    )
                elif not is_emergency:
                    errors.append(
                        f"Vehicle requests should be submitted at least {min_notice_hours} hours in advance. "
                        "Tick 'Emergency Request' and provide a reason for urgent travel."
                    )
                elif not emergency_reason:
                    errors.append("Please enter an Emergency Reason for requests within 24 hours.")

        if req_type == "Personal":
            if personal_for == "Family":
                personal_for = "Someone Else"
            if personal_for not in PERSONAL_FOR_OPTIONS:
                personal_for = "Self"
            if personal_for == "Someone Else":
                if not family_member_name:
                    errors.append("Name is required.")
                if not family_contact_no:
                    errors.append("Contact number is required.")
            purpose = "Personal"
            personal_trip_kind = trip_kind
            if not declaration_accepted:
                s_rate = site_rates.get("Single Trip")
                r_rate = site_rates.get("Round Trip")
                if s_rate is not None and r_rate is not None:
                    errors.append(f"Please accept the Personal Use Tariff Declaration (Rs. {s_rate} / Rs. {r_rate}).")
                else:
                    errors.append("Please accept the Personal Use Tariff Declaration.")
        else:
            personal_for = None
            family_member_name = None
            family_contact_no = None
            personal_trip_kind = None

        # Cross-module rule: Employee with a Guest Requisition booking a vehicle cannot book in Vehicle Requisition
        if travel_date and reporting_time and not errors:
            start_dt = datetime.combine(travel_date, reporting_time)
            end_dt = return_at if (return_required and return_at and return_at > start_dt) else (start_dt + timedelta(hours=DEFAULT_TRIP_HOURS))
            gh_clash = person_guest_house_vehicle_conflict(g.user.employee_id, start_dt, end_dt)
            if gh_clash:
                errors.append(
                    f"You already have a vehicle requested/booked in Guest Requisition {gh_clash.req_no} covering these dates, "
                    "so you cannot submit a Vehicle Requisition for the same period."
                )

        if errors:
            if not editing:
                session[_session_draft_key(sid)] = posted_vals
            for msg in errors:
                flash(msg, "error")
            return render_form(vals=posted_vals, sync_client=not editing)

        rec = editing or VehicleRequest(applicant_id=g.user.employee_id, site_id=sid)
        if not rec.req_no:
            rec.req_no = _next_req_no(sid)
        rec.request_type = req_type
        rec.required_on = required_on
        rec.department = g.user.department
        rec.requestor_name = g.user.name
        rec.employee_code = g.user.employee_id
        rec.designation = g.user.designation
        rec.contact_no = contact_no or g.user.phone
        rec.purpose = purpose
        rec.travel_date = travel_date
        rec.reporting_time = reporting_time
        rec.pickup_location = pickup_location
        rec.destination = destination
        rec.transit_details = transit_details or None
        rec.trip_kind = trip_kind
        rec.return_required = return_required
        rec.return_at = return_at
        rec.return_pickup_location = return_pickup_location if return_required else None
        rec.return_destination = return_destination if return_required else None
        rec.return_transit_details = (return_transit_details or None) if return_required else None
        rec.has_ticket, rec.ticket_file = _resolve_vr_ticket_values(
            onward_ticket_needed or used_legacy_onward_for_return,
            has_ticket_raw, saved_ticket_filename, existing_ticket, is_draft=False,
        )
        rec.ticket_missing_reason = None
        if trip_kind == "Return":
            rec.return_has_ticket, rec.return_ticket_file = _resolve_vr_ticket_values(
                return_ticket_needed, ret_has_ticket_raw, saved_ret_ticket_filename, existing_ret_ticket, is_draft=False,
            )
        else:
            rec.return_has_ticket = None
            rec.return_ticket_file = None
        rec.passenger_count = passenger_count
        rec.passenger_names = passenger_names
        rec.is_emergency = is_emergency
        rec.emergency_reason = emergency_reason if is_emergency else None
        if req_type == "Personal":
            rec.cost_account = "Employee Account"
            rec.cost_center = None
            rec.personal_for = personal_for
            rec.family_member_name = family_member_name if personal_for == "Someone Else" else None
            rec.family_contact_no = family_contact_no if personal_for == "Someone Else" else None
            rec.personal_trip_kind = personal_trip_kind
            rec.personal_charge = site_rates[personal_trip_kind]
            rec.declaration_accepted = declaration_accepted
            rec.declaration_signed_name = declaration_signed_name
            rec.declaration_signed_date = declaration_signed_date
        else:
            rec.cost_account = "Company Account"
            rec.cost_center = cost_center or None
            rec.personal_for = None
            rec.family_member_name = None
            rec.family_contact_no = None
            rec.personal_trip_kind = None
            rec.personal_charge = None
            rec.declaration_accepted = False
            rec.declaration_signed_name = None
            rec.declaration_signed_date = None

        rec.status = "pending"
        rec.submitted_at = datetime.now()
        db.session.add(rec)
        db.session.flush()

        if req_type == "Personal" and not personal_require_approval:
            if editing:
                approvals.cancel(CODE, rec.id)
            rec.status, rec.decided_at = "approved", datetime.now()
            log_activity(CODE, rec.id, g.user, "Resubmitted" if editing else "Submitted",
                         f"{rec.request_type} · {rec.pickup_location} -> {rec.destination} (sent directly to Admin Desk)")
            _notify_desk_allocation_needed(rec, title=f"{rec.req_no} approved - waiting for allocation in Admin Desk")
        else:
            try:
                outcome = approvals.start(CODE, rec.id, g.user, rec.approval_context(), site_id=rec.site_id)
            except approvals.ApprovalError as exc:
                db.session.rollback()
                if not editing:
                    session[_session_draft_key(sid)] = posted_vals
                flash(str(exc), "error")
                return render_form(vals=posted_vals, sync_client=not editing)

            log_activity(CODE, rec.id, g.user, "Resubmitted" if editing else "Submitted",
                         f"{rec.request_type} · {rec.pickup_location} -> {rec.destination}")
            if outcome == "approved":
                rec.status, rec.decided_at = "approved", datetime.now()
                _notify_desk_allocation_needed(rec, title=f"{rec.req_no} approved - waiting for allocation in Admin Desk")
            elif get_setting(CODE, "notify_desk_on_submit", site_id=rec.site_id):
                desk_targets = _desk_recipients(rec.site_id)
                if desk_targets:
                    notify(
                        desk_targets, CODE, rec.id,
                        title=f"Early heads-up: {rec.req_no} submitted",
                        url=url_for("vehicle_req.request_view", req_id=rec.id),
                        body=f"{rec.applicant.name} ({rec.request_type}) requested a vehicle for {rec.travel_date:%d %b %Y} ({rec.pickup_location} -> {rec.destination}).",
                        include_link_in_email=False,
                    )
        _notify_requestor_submitted(rec, editing=editing)
        _clear_session_draft(sid)
        db.session.commit()
        flash(f"Vehicle Requisition {rec.req_no} submitted.", "success")
        return redirect(url_for("vehicle_req.request_view", req_id=rec.id))

    return render_form()


@bp.get("/my-requests")
@P("use")
def my_requests():
    sid = g.get("site_id")
    q = VehicleRequest.query.filter_by(applicant_id=g.user.employee_id)
    if sid:
        q = q.filter(VehicleRequest.site_id == sid)
    reqs = q.order_by(VehicleRequest.id.desc()).all()
    my_rating = _get_user_rating(g.user.employee_id, sid)
    can_complete_ids, unrated_completed_ids, pending_rating_reqs = _pending_rating_context(reqs, g.user)
    return render_template(
        "vehicle_req/my_requests.html",
        reqs=reqs,
        my_rating=my_rating,
        can_complete_ids=can_complete_ids,
        unrated_completed_ids=unrated_completed_ids,
        pending_rating_reqs=pending_rating_reqs,
        clear_client_draft=bool(session.pop("vr_clear_client_draft", False)),
    )


@bp.get("/approvals")
def approvals_page():
    sid = g.get("site_id")
    tasks = approvals.pending_for(g.user, CODE, site_id=sid)
    pending = [(db.session.get(VehicleRequest, t.ref_id), t) for t in tasks]
    pending = [(r, t) for r, t in pending if r is not None]
    done = (
        ApprovalTask.query
        .filter(ApprovalTask.app_code == CODE, ApprovalTask.acted_by_id == g.user.employee_id)
        .order_by(ApprovalTask.acted_at.desc())
        .limit(100)
        .all()
    )
    past = []
    for t in done:
        req = db.session.get(VehicleRequest, t.ref_id)
        if req is None or (sid and req.site_id != sid):
            continue
        past.append((req, t))
        if len(past) >= 30:
            break
    ah_pending = []
    if _is_user_admin_head(g.user, sid):
        q = VehicleRequest.query.filter_by(status="arranged_pending")
        if sid:
            q = q.filter(VehicleRequest.site_id == sid)
        ah_pending = q.order_by(VehicleRequest.arranged_at.desc()).all()
    return render_template("vehicle_req/approvals.html", pending=pending, past=past, ah_pending=ah_pending)


@bp.get("/requests/<int:req_id>")
def request_view(req_id):
    req = _get(req_id)
    if not _can_view(req):
        abort(403)
    task = approvals.current_task(CODE, req.id)
    if not (task and approvals.can_act(task, g.user)):
        mark_read(g.user, CODE, req.id)
        db.session.commit()
    activity = Activity.query.filter_by(app_code=CODE, ref_id=req.id).order_by(Activity.created_at).all()
    is_admin_head = _is_user_admin_head(g.user, req.site_id)
    can_cancel_role = (
        req.applicant_id == g.user.employee_id
        or can(g.user, CODE, "desk")
        or can(g.user, CODE, "admin")
        or g.user.is_superadmin
    ) and req.status not in ("draft", "cancelled", "rejected", "completed")
    cancel_blocked, cancel_block_reason, cancel_cutoff_hours = (
        _cancel_cutoff_info(req, g.user) if can_cancel_role else (False, None, 0)
    )
    req_rating = _get_user_rating(req.applicant_id, req.site_id)
    can_requestor_complete = (req.applicant_id == g.user.employee_id and _can_requestor_complete(req))
    return render_template(
        "vehicle_req/request_view.html",
        req=req, task=task, timeline=approvals.timeline(CODE, req.id),
        can_decide=bool(task and approvals.can_act(task, g.user)),
        is_desk=can(g.user, CODE, "desk"), is_admin_head=is_admin_head,
        can_cancel=can_cancel_role,
        cancel_blocked=cancel_blocked,
        cancel_block_reason=cancel_block_reason,
        cancel_cutoff_hours=cancel_cutoff_hours,
        req_rating=req_rating,
        can_requestor_complete=can_requestor_complete,
        activity=activity,
        clear_client_draft=bool(session.pop("vr_clear_client_draft", False)),
    )


@bp.post("/requests/<int:req_id>/delete-draft")
@P("use")
def delete_draft(req_id):
    req = _get(req_id)
    if req.applicant_id != g.user.employee_id and not can(g.user, CODE, "admin"):
        abort(403)
    if req.status != "draft":
        flash("Only draft requisitions can be deleted.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    req_no = req.req_no
    db.session.delete(req)
    db.session.commit()
    flash(f"Draft {req_no} deleted.", "success")
    return redirect(url_for("vehicle_req.my_requests"))


@bp.post("/requests/<int:req_id>/decide")
def decide(req_id):
    req = _get(req_id)
    task = approvals.current_task(CODE, req.id) or abort(400)
    action = request.form.get("action")
    remarks = request.form.get("remarks", "").strip()
    try:
        approvals.act(task, g.user, action, remarks=remarks)
        db.session.commit()
        flash("Decision recorded.", "success")
    except approvals.ApprovalError as exc:
        flash(str(exc), "error")
    return redirect(url_for("vehicle_req.request_view", req_id=req.id))


@bp.post("/requests/<int:req_id>/cancel")
def cancel(req_id):
    req = _get(req_id)
    if not (
        req.applicant_id == g.user.employee_id
        or can(g.user, CODE, "desk")
        or can(g.user, CODE, "admin")
        or g.user.is_superadmin
    ):
        abort(403)
    if req.status in ("cancelled", "rejected", "completed"):
        flash("This request cannot be cancelled now.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    blocked, block_msg, _ = _cancel_cutoff_info(req, g.user)
    if blocked:
        flash(block_msg, "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("Cancellation reason is required.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    req.status = "cancelled"
    req.cancelled_at = datetime.now()
    req.cancel_reason = reason
    approvals.cancel(CODE, req.id)
    if g.user.employee_id == req.applicant_id:
        rating_obj = _mark_user_cancellation_rating(req.applicant_id, req.site_id)
    else:
        rating_obj = _get_user_rating(req.applicant_id, req.site_id)
    log_activity(CODE, req.id, g.user, "Cancelled", f"{reason} (Rating: {_star_text(rating_obj.rating_score)})")
    _send_cancellation_emails(req, g.user, rating_obj)
    db.session.commit()
    flash(f"{req.req_no} cancelled.", "success")
    return redirect(url_for("vehicle_req.request_view", req_id=req.id))


@bp.get("/uploaded-tickets/<path:filename>")
@P("use", "desk", "reports", "admin")
def download_uploaded_ticket(filename):
    safe = Path(filename).name
    return send_from_directory(_vr_ticket_upload_dir(), safe)


@bp.get("/requests/<int:req_id>/ticket")
def download_ticket(req_id):
    req = _get(req_id)
    if not _can_view(req):
        abort(403)
    is_download = request.args.get("download") == "1"
    timeline = approvals.timeline(CODE, req.id)
    html = render_template(
        "vehicle_req/ticket.html", req=req, timeline=timeline, is_download=is_download,
        site_rates=_site_tariff_rates(req.site_id),
    )
    if is_download:
        resp = make_response(html)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Content-Disposition"] = f'attachment; filename="{req.req_no}_Ticket.html"'
        return resp
    return html


# ---------------------------------------------------------------- admin desk & arrangement
@bp.get("/desk")
@P("desk", "adminhead", "admin")
def desk():
    sid = g.get("site_id")
    tab = request.args.get("tab", "to_arrange")
    q = VehicleRequest.query
    if sid:
        q = q.filter(VehicleRequest.site_id == sid)
    to_arrange = q.filter_by(status="approved").order_by(VehicleRequest.travel_date, VehicleRequest.reporting_time).all()
    pending_ah = q.filter_by(status="arranged_pending").order_by(VehicleRequest.arranged_at.desc()).all()
    arranged = q.filter_by(status="arranged").order_by(VehicleRequest.travel_date, VehicleRequest.reporting_time).all()
    in_approval = q.filter(VehicleRequest.status.in_(("pending", "returned"))).order_by(VehicleRequest.id.desc()).all()
    completed = q.filter_by(status="completed").order_by(VehicleRequest.completed_at.desc()).limit(50).all()

    start_date = _parse_date(request.args.get("start")) or date.today()
    days_count = request.args.get("days", 7, type=int) or 7
    days_count = min(max(days_count, 3), 14)
    dates, vehicle_grid = _combined_vehicle_grid(start_date, days_count, sid)
    all_desk_reqs = to_arrange + pending_ah + arranged + in_approval + completed
    ratings_map = _ratings_map([r.applicant_id for r in all_desk_reqs], sid)
    drv_q = VehicleDriverRating.query
    if sid:
        drv_q = drv_q.filter(VehicleDriverRating.site_id == sid)
    driver_ratings = drv_q.order_by(VehicleDriverRating.avg_rating.desc(), VehicleDriverRating.total_ratings.desc()).all()

    return render_template(
        "vehicle_req/desk.html",
        tab=tab, to_arrange=to_arrange, pending_ah=pending_ah, arranged=arranged,
        in_approval=in_approval, completed=completed, ratings_map=ratings_map,
        driver_ratings=driver_ratings,
        dates=dates, start_date=start_date, days_count=days_count, vehicle_grid=vehicle_grid,
    )


@bp.route("/requests/<int:req_id>/arrange", methods=["GET", "POST"])
@P("desk")
def arrange(req_id):
    req = _get(req_id)
    if req.status not in ("approved", "arranged_pending", "arranged"):
        flash("Vehicle can only be allocated after approval.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))

    vehicles = _active_vehicles(req.site_id)
    span_start, span_end = req.booking_span()

    # Pre-check vehicle occupancy across BOTH Guest Requisition and Vehicle Requisition for quick visual status
    occupied_map = {}
    for v in vehicles:
        gh_hits = vehicle_conflicts(v.id, span_start, span_end)
        vr_hits = vr_vehicle_conflicts(v.id, span_start, span_end, exclude_vr_id=req.id)
        if gh_hits:
            c = gh_hits[0]
            occupied_map[v.id] = f"Occupied by Guest Req {c.request.req_no} ({c.start:%d %b %H:%M}-{c.end:%H:%M})"
        elif vr_hits:
            vr = vr_hits[0]
            s, e = vr.booking_span()
            occupied_map[v.id] = f"Occupied by Vehicle Req {vr.req_no} ({s:%d %b %H:%M}-{e:%H:%M})"

    if request.method == "POST":
        f = request.form
        v_source = f.get("vehicle_source", "company")
        if v_source not in ("company", "hired"):
            v_source = "company"
        vehicle_id = f.get("vehicle_id", type=int) if v_source == "company" else None
        vehicle_no = (f.get("vehicle_no") or "").strip().upper()
        driver_name = (f.get("driver_name") or "").strip()
        driver_phone = (f.get("driver_phone") or "").strip()
        vendor_name = (f.get("vendor_name") or "").strip()
        vendor_email = (f.get("vendor_email") or "").strip().lower()
        duty_slip_no = (f.get("duty_slip_no") or "").strip()
        v_rep_time = _parse_time(f.get("vehicle_reporting_time")) or req.reporting_time
        alloc_start = _parse_dt(f.get("allocation_start")) or datetime.combine(req.travel_date, v_rep_time)
        alloc_end = _parse_dt(f.get("allocation_end")) or (
            req.return_at if (req.return_required and req.return_at and req.return_at > alloc_start)
            else (alloc_start + timedelta(hours=DEFAULT_TRIP_HOURS))
        )
        desk_remarks = (f.get("desk_remarks") or "").strip()

        if req.request_type == "Official":
            req.cost_account = "Company Account"
            req.cost_center = (f.get("cost_center") or req.cost_center or "").strip() or None
        else:
            req.cost_account = "Employee Account"

        errors = []
        if alloc_end <= alloc_start:
            errors.append("Allocation end date/time must be after start time.")
        if driver_phone:
            clean_p = re.sub(r"[\s\-\(\)]", "", driver_phone)
            if clean_p.startswith("+91"):
                clean_p = clean_p[3:]
            elif clean_p.startswith("0") and len(clean_p) == 11:
                clean_p = clean_p[1:]
            if not (clean_p.isdigit() and 10 <= len(clean_p) <= 13):
                errors.append("Enter a valid 10-digit driver contact number.")

        chosen_vehicle = None
        if v_source == "company":
            chosen_vehicle = db.session.get(Vehicle, vehicle_id) if vehicle_id else None
            if chosen_vehicle is None or not chosen_vehicle.is_active:
                errors.append("Choose an active company vehicle from the Vehicle Master, or switch to Hired.")
            else:
                vehicle_no = chosen_vehicle.reg_no
                driver_name = driver_name or (chosen_vehicle.driver_name or "")
                driver_phone = driver_phone or (chosen_vehicle.driver_phone or "")
                gh_hits = vehicle_conflicts(chosen_vehicle.id, alloc_start, alloc_end)
                vr_hits = vr_vehicle_conflicts(chosen_vehicle.id, alloc_start, alloc_end, exclude_vr_id=req.id)
                if gh_hits:
                    c = gh_hits[0]
                    errors.append(
                        f"{chosen_vehicle.reg_no} is occupied by Guest Requisition {c.request.req_no} "
                        f"({c.start:%d %b %H:%M}-{c.end:%H:%M}). Pick another vehicle or hire one."
                    )
                elif vr_hits:
                    vr = vr_hits[0]
                    s, e = vr.booking_span()
                    errors.append(
                        f"{chosen_vehicle.reg_no} is already occupied by Vehicle Requisition {vr.req_no} "
                        f"({s:%d %b %H:%M}-{e:%H:%M})."
                    )
        else:
            if not vehicle_no and not vendor_name:
                errors.append("Enter the hired vehicle number or vendor name.")

        if errors:
            for msg in errors:
                flash(msg, "error")
            return render_template(
                "vehicle_req/arrange.html", req=req, vehicles=vehicles, occupied_map=occupied_map,
                req_rating=_get_user_rating(req.applicant_id, req.site_id),
                driver_rating_map=_vehicle_driver_rating_map(req.site_id),
            )

        req.vehicle_source = v_source
        req.vehicle_id = chosen_vehicle.id if chosen_vehicle else None
        req.vehicle_no = vehicle_no
        req.driver_name = driver_name or None
        req.driver_phone = driver_phone or None
        req.vendor_name = vendor_name or ("Company Fleet" if v_source == "company" else None)
        req.vendor_email = vendor_email or None
        req.duty_slip_no = duty_slip_no or None
        req.vehicle_reporting_time = v_rep_time
        req.allocation_start = alloc_start
        req.allocation_end = alloc_end
        req.desk_remarks = desk_remarks or None
        req.arranged_by_id = g.user.employee_id
        req.arranged_at = datetime.now()
        req.arrangement_version += 1
        req.status = "arranged_pending"

        log_activity(CODE, req.id, g.user, f"Vehicle allocated (v{req.arrangement_version}): {req.vehicle_no}",
                     req.desk_remarks or "")
        heads = _admin_head_recipients(req.site_id)
        _send_admin_head_email(req)
        db.session.commit()
        ah_emailed = [h.name for h in heads if getattr(h, "email", None)]
        if ah_emailed:
            flash(f"Vehicle allocation saved and emailed to Admin Head ({', '.join(ah_emailed)}) for final approval.", "success")
        elif heads:
            flash(f"Vehicle allocation saved for Admin Head approval ({', '.join(h.name for h in heads)}), but no email address is set on the Admin Head profile.", "warning")
        else:
            flash("Vehicle allocation saved, but no Admin Head is configured on this site's Org Chart or permissions.", "warning")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))

    req_rating = _get_user_rating(req.applicant_id, req.site_id)
    return render_template(
        "vehicle_req/arrange.html",
        req=req, vehicles=vehicles, occupied_map=occupied_map, req_rating=req_rating,
        driver_rating_map=_vehicle_driver_rating_map(req.site_id),
    )


@bp.post("/requests/<int:req_id>/arrangement-decide")
def arrangement_decide(req_id):
    req = _get(req_id)
    if not _is_user_admin_head(g.user, req.site_id):
        abort(403)
    if req.status != "arranged_pending":
        flash("This vehicle allocation is not awaiting Admin Head approval.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    action = request.form.get("action")
    remarks = (request.form.get("remarks") or "").strip()
    if action == "approve":
        req.status = "arranged"
        req.arrangement_approved_by_id = g.user.employee_id
        req.arrangement_approved_at = datetime.now()
        log_activity(CODE, req.id, g.user, "Vehicle allocation confirmed by Admin Head", remarks)
        _send_confirmation_emails(req)
        notify(
            [req.applicant], CODE, req.id,
            title=f"{req.req_no} vehicle confirmed",
            url=url_for("vehicle_req.request_view", req_id=req.id),
            body=f"Vehicle {req.vehicle_no} confirmed. Ticket/Duty Slip is ready for download.",
            email=False,
        )
        db.session.commit()
        flash(f"{req.req_no} confirmed and emailed to Employee, Admin, Security & Vendor.", "success")
    elif action == "return":
        req.status = "approved"
        log_activity(CODE, req.id, g.user, "Vehicle allocation returned to Admin Desk", remarks)
        notify(
            _desk_recipients(req.site_id), CODE, req.id,
            title=f"{req.req_no} returned by Admin Head - waiting for allocation in Admin Desk",
            url=url_for("vehicle_req.arrange", req_id=req.id),
            body=remarks or f"{req.req_no} ({req.pickup_location} -> {req.destination}) is waiting for allocation in Admin Desk.",
            kind="action",
            include_link_in_email=False,
        )
        db.session.commit()
        flash("Allocation returned to Admin Desk.", "success")
    return redirect(url_for("vehicle_req.request_view", req_id=req.id))


@bp.route("/arrangement-email/<token>", methods=["GET", "POST"])
def arrangement_email_action(token):
    try:
        req, actor, action = _verify_arr_token(token)
    except ValueError as exc:
        return render_template("approvals/email_action.html", error=str(exc)), 400

    session["emp_id"] = actor.employee_id
    if req.site_id:
        session["active_site_id"] = req.site_id
    g.user = actor
    view_url = f"{request.host_url.rstrip('/')}{url_for('vehicle_req.request_view', req_id=req.id)}"

    if req.status != "arranged_pending":
        decided_status = (
            "approved" if req.status in ("arranged", "completed")
            else ("returned" if req.status == "approved" else (req.status or "decided"))
        )
        task_stub = SimpleNamespace(
            status=decided_status,
            acted_by=req.arrangement_approved_by,
            acted_at=req.arrangement_approved_at,
            remarks="",
        )
        return render_template(
            "approvals/email_action.html",
            already_decided=True,
            task=task_stub,
            req_no=req.req_no,
            view_url=view_url,
        )

    if request.method == "POST":
        remarks = (request.form.get("remarks") or "").strip()
        if action == "approve":
            req.status = "arranged"
            req.arrangement_approved_by_id = actor.employee_id
            req.arrangement_approved_at = datetime.now()
            log_activity(CODE, req.id, actor, "Vehicle allocation confirmed by Admin Head (email)", remarks)
            _send_confirmation_emails(req)
            db.session.commit()
            return render_template("approvals/email_action.html", success=True, outcome="approved",
                                   req_no=req.req_no, next_step="Confirmation sent to Employee, Admin, Security & Vendor.",
                                   view_url=view_url)
        else:
            req.status = "approved"
            log_activity(CODE, req.id, actor, "Vehicle allocation returned by Admin Head (email)", remarks)
            db.session.commit()
            return render_template("approvals/email_action.html", success=True, outcome="returned",
                                   req_no=req.req_no, next_step="Returned to Admin Desk for re-allocation.",
                                   view_url=view_url)

    task_stub = type("T", (), {"label": "Admin Head Vehicle Allocation Approval"})()
    summary = req.email_summary_rows + [
        ("Allocated Vehicle", f"{req.vehicle_no} ({req.vendor_name or '-'})"),
        ("Driver", f"{req.driver_name or '-'} ({req.driver_phone or '-'})"),
        ("Duty Slip No.", req.duty_slip_no or "-"),
    ]
    return render_template(
        "approvals/email_action.html",
        pending=True, task=task_stub, actor=actor,
        action=("approve" if action == "approve" else "reject"),
        req_no=req.req_no,
        applicant_name=req.requestor_name, applicant_dept=req.department or "-",
        applicant_desig=req.designation or "-",
        summary_rows=summary, view_url=view_url,
    )


@bp.post("/requests/<int:req_id>/complete")
@P("desk")
def complete(req_id):
    req = _get(req_id)
    if req.status != "arranged":
        flash("Only confirmed bookings can be marked completed.", "error")
    else:
        req.status = "completed"
        req.completed_at = datetime.now()
        log_activity(CODE, req.id, g.user, "Trip marked completed")
        _send_completion_rating_email(req)
        db.session.commit()
        flash(f"{req.req_no} marked completed and rating request emailed to {req.requestor_name}.", "success")
    return redirect(url_for("vehicle_req.request_view", req_id=req.id))


@bp.post("/requests/<int:req_id>/rate")
def rate_trip(req_id):
    req = _get(req_id)
    if req.applicant_id != g.user.employee_id:
        abort(403)
    if req.status != "completed" and not _can_requestor_complete(req):
        if req.status == "arranged":
            flash("You can confirm completion and rate once the scheduled travel time has arrived.", "error")
        else:
            flash("Ratings can only be submitted after the trip has started/completed.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    if req.rated_at is not None:
        flash("You have already submitted a rating for this trip.", "info")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    admin_r = request.form.get("admin_rating", type=int)
    driver_r = request.form.get("driver_rating", type=int)
    if not (admin_r and 1 <= admin_r <= 5 and driver_r and 1 <= driver_r <= 5):
        flash("Please select ratings (1 to 5) for both Admin arrangement and Driver.", "error")
        return redirect(url_for("vehicle_req.request_view", req_id=req.id))
    was_arranged = req.status == "arranged"
    _record_trip_rating(req, g.user, admin_r, driver_r, request.form.get("feedback_remarks"))
    db.session.commit()
    flash(
        "Trip marked completed and ratings saved. Admin Desk has been notified!"
        if was_arranged
        else "Thank you! Your ratings for Admin arrangement and Driver have been saved.",
        "success",
    )
    return redirect(url_for("vehicle_req.request_view", req_id=req.id))


@bp.route("/feedback/<token>", methods=["GET", "POST"])
def trip_feedback(token):
    try:
        req, actor = _verify_feedback_token(token)
    except ValueError as exc:
        return render_template("vehicle_req/feedback.html", error=str(exc)), 400

    session["emp_id"] = actor.employee_id
    if req.site_id:
        session["active_site_id"] = req.site_id
    g.user = actor

    if req.rated_at is not None:
        return render_template("vehicle_req/feedback.html", req=req, already_rated=True, driver_label=_driver_display_name(req))
    if req.status != "completed" and not _can_requestor_complete(req):
        msg = (
            "Your trip has not started yet. Please use this link after your drive is finished."
            if req.status == "arranged"
            else "This booking cannot be rated right now."
        )
        return render_template("vehicle_req/feedback.html", req=req, error=msg)

    if request.method == "POST":
        admin_r = request.form.get("admin_rating", type=int)
        driver_r = request.form.get("driver_rating", type=int)
        if not (admin_r and 1 <= admin_r <= 5 and driver_r and 1 <= driver_r <= 5):
            flash("Please choose a rating from 1 to 5 for both Admin arrangement and Driver.", "error")
            return render_template("vehicle_req/feedback.html", req=req, driver_label=_driver_display_name(req))
        _record_trip_rating(req, actor, admin_r, driver_r, request.form.get("feedback_remarks"))
        db.session.commit()
        return render_template("vehicle_req/feedback.html", req=req, success=True, driver_label=_driver_display_name(req))

    return render_template("vehicle_req/feedback.html", req=req, driver_label=_driver_display_name(req))


@bp.get("/masters")
@P("masters", "desk")
def masters_index():
    return redirect(url_for("vehicle_req.masters", kind="vehicles"))


@bp.route("/masters/<kind>", methods=["GET", "POST"])
@P("masters", "desk")
def masters(kind):
    loc_model, loc_title, loc_fields = LOCATION_MASTER_SPEC
    vr_masters = {
        "vehicles": VEHICLE_MASTER_SPEC,
        "locations": (loc_model, loc_title, list(loc_fields) + [
            ("ticket_required", "Ticket Required", "bool", False),
        ]),
        "personal-locations": (PersonalLocation, "Personal Pickup & drop locations", [
            ("point_name", "Point / Station / Airport", "text", True),
            ("city", "City", "text", False),
            ("state", "State", "text", False),
            ("location_type", "Type", ["Domestic", "Outstation"], True),
            ("ticket_required", "Ticket Required", "bool", False),
        ]),
        "round-trip-destinations": (RoundTripDestination, "Round Trip Destinations", [
            ("name", "Destination", "text", True),
            ("ticket_required", "Ticket Required", "bool", False),
            ("remarks", "Remarks", "text", False),
        ]),
        "rates": (VehicleRate, "Rate master", [
            ("trip_type", "Trip Type", ["Single Trip", "Round Trip"], True),
            ("amount", "Amount (Rs.)", "int", True),
            ("remarks", "Remarks", "text", False),
        ]),
    }
    model, title, fields = vr_masters.get(kind) or vr_masters.get(kind.replace("_", "-")) or abort(404)
    if model is Location:
        ensure_location_ticket_ready()
    sid = g.get("site_id")

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        item = db.session.get(model, request.form.get("id", type=int) or 0) or model()
        if item.id and hasattr(item, "site_id") and sid and item.site_id and item.site_id != sid:
            abort(404)
        if action == "toggle":
            item.is_active = not item.is_active
        elif action == "delete":
            if item.id:
                db.session.delete(item)
                try:
                    db.session.commit()
                    flash("Deleted.", "success")
                except IntegrityError:
                    db.session.rollback()
                    flash("Cannot delete this entry because existing bookings depend on it. Deactivate it instead.", "error")
            return redirect(url_for("vehicle_req.masters", kind=kind))
        else:
            for name, label, ftype, required in fields:
                raw = request.form.get(name, "").strip()
                if ftype == "bool":
                    setattr(item, name, raw.lower() in ("1", "true", "yes", "on"))
                    continue
                if required and not raw:
                    flash(f"{label} is required.", "error")
                    return redirect(url_for("vehicle_req.masters", kind=kind, edit=item.id or None))
                if ftype == "int":
                    if raw and not raw.isdigit():
                        flash(f"{label} must be a number.", "error")
                        return redirect(url_for("vehicle_req.masters", kind=kind))
                    raw = int(raw) if raw != "" else None
                    setattr(item, name, raw)
                else:
                    setattr(item, name, raw or None)
            if hasattr(item, "site_id") and not item.site_id and sid:
                item.site_id = sid
            db.session.add(item)
        try:
            db.session.commit()
            flash("Saved.", "success")
        except IntegrityError:
            db.session.rollback()
            flash("That entry already exists.", "error")
        return redirect(url_for("vehicle_req.masters", kind=kind))

    q_items = model.query
    if hasattr(model, "site_id") and sid:
        if model in (VehiclePurpose, VehicleRate, RoundTripDestination):
            q_items = q_items.filter(model.site_id == sid)
        else:
            q_items = q_items.filter((model.site_id == sid) | (model.site_id.is_(None)))
    order_col = getattr(model, fields[0][0])
    items = q_items.order_by(order_col).all()
    editing = db.session.get(model, request.args.get("edit", type=int)) if request.args.get("edit", type=int) else None
    if editing and hasattr(editing, "site_id") and sid and editing.site_id and editing.site_id != sid:
        editing = None
    return render_template(
        "vehicle_req/masters.html",
        kind=kind, title=title, fields=fields, items=items, editing=editing, masters=vr_masters,
    )


@bp.get("/reports")
@P("reports", "desk", "admin")
def reports():
    sid = g.get("site_id")
    from_d = _parse_date(request.args.get("from")) or (date.today() - timedelta(days=30))
    to_d = _parse_date(request.args.get("to")) or (date.today() + timedelta(days=30))
    req_type = (request.args.get("request_type") or "").strip()
    q = VehicleRequest.query.filter(
        VehicleRequest.status != "draft",
        VehicleRequest.travel_date >= from_d,
        VehicleRequest.travel_date <= to_d,
    )
    if sid:
        q = q.filter(VehicleRequest.site_id == sid)
    if req_type in REQUEST_TYPES:
        q = q.filter(VehicleRequest.request_type == req_type)
    rows = q.order_by(VehicleRequest.travel_date.desc(), VehicleRequest.id.desc()).all()
    ratings_map = _ratings_map([r.applicant_id for r in rows], sid)

    if request.args.get("format") == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Req No", "Type", "Requestor", "Emp ID", "User Rating", "Department", "Travel Date", "Reporting Time",
                    "Pickup", "Destination", "Return", "Passengers", "Status", "Vehicle Source", "Vehicle No", "Driver", "Duty Slip",
                    "Admin Rating", "Driver Rating", "Charge/Account"])
        for r in rows:
            rt = ratings_map.get(r.applicant_id)
            rt_str = _star_text(rt.rating_score if rt else 5)
            w.writerow([
                r.req_no, r.request_type, r.requestor_name, r.employee_code, rt_str, r.department,
                f"{r.travel_date:%Y-%m-%d}", f"{r.reporting_time:%H:%M}", r.pickup_location, r.destination,
                f"{r.return_at:%Y-%m-%d %H:%M}" if r.return_required and r.return_at else ("Yes" if r.return_required else "No"),
                r.passenger_count, r.status_label, r.vehicle_source or "", r.vehicle_no or "", r.driver_name or "", r.duty_slip_no or "",
                f"{r.admin_rating}/5" if r.admin_rating else "",
                f"{r.driver_rating}/5" if r.driver_rating else "",
                f"{r.cost_account} (Rs.{r.personal_charge})" if r.personal_charge else r.cost_account,
            ])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="vehicle_requisitions_{from_d}_{to_d}.csv"'})

    return render_template("vehicle_req/reports.html", rows=rows, from_d=from_d, to_d=to_d, req_type=req_type, ratings_map=ratings_map)


def _on_remote_approval_decision(record, task, actor, action, remarks, source):
    if source == "email":
        log_activity(CODE, record.id, actor, f"Email action: {action.title()} at {task.label}", remarks)


def _on_settings_save(app_def, site_id):
    if request.form.get("allow_official") != "1" and request.form.get("allow_personal") != "1":
        flash("Select at least one Request Type (Official or Personal).", "error")
        return False
    return None


def _seed_demo():
    """Ensure default 'use -> all' grant exists for every active site."""
    from core.models import AppGrant, Site

    for site in Site.query.filter_by(is_active=True).order_by(Site.id).all():
        if not AppGrant.query.filter_by(site_id=site.id, app_code=CODE, permission="use").first():
            db.session.add(AppGrant(site_id=site.id, app_code=CODE, permission="use", subject_type="all", subject_value=""))
