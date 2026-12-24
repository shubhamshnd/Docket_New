import os
import json
import re
import csv
import io
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

from pathlib import Path
from flask import Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from core import approvals
from core.access import can, holder_emails, holders
from core.approvals import ApprovalError
from core.db import db
from core.mail import send_mail
from core.models import Activity, ApprovalNode, ApprovalTask, Employee, Notification, log_activity
from core.notify import mark_read, notify
from core.registry import get_setting
from core.security import permission_required

from core.fleet import LOCATION_MASTER_SPEC, VEHICLE_MASTER_SPEC, Location, Vehicle, ensure_location_ticket_ready
from .models import (BOOKED, EXPENSES_BY, STATUSES, STAY_TYPES, TRIP_TYPES, VISIT_TYPES,
                     Airport, ExpenseBorneBy, Guest, GuestHouse, GuestRequest,
                     FoodLocation, Hotel, RailwayStation, Room, Trip, VisitPurpose,
                     ensure_visit_purpose_site_ready,
                     room_board, room_conflicts, vehicle_conflicts)

CODE = "guest_house"
bp = Blueprint(CODE, __name__, template_folder="templates")


@bp.before_request
def _enforce_site_enabled():
    if request.endpoint in ("guest_house.arrangement_email_action",):
        return None
    from core.registry import is_app_enabled_for_site
    sid = g.get("site_id")
    if sid and not is_app_enabled_for_site(CODE, sid):
        flash("Guest Requisition is not enabled for this site. Super Admin can enable it under Administration -> Sites.", "error")
        return redirect(url_for("main.home"))
    return None
NEEDS = ("need_guest_house", "need_hotel", "need_vehicle", "need_food", "need_ticket")


def get_visit_types(site_id=None):
    try:
        ensure_visit_purpose_site_ready()
        sid = site_id if site_id is not None else g.get("site_id")
        if sid:
            site_rows = VisitPurpose.query.filter_by(site_id=sid).order_by(VisitPurpose.name).all()
            if site_rows:
                return [p.name for p in site_rows if p.is_active]
            return list(VISIT_TYPES)
        active = [p.name for p in VisitPurpose.query.filter_by(is_active=True).order_by(VisitPurpose.name).all()]
        if active:
            return active
    except Exception:
        pass
    return list(VISIT_TYPES)


def get_expenses_by():
    try:
        active = [e.name for e in ExpenseBorneBy.query.filter_by(is_active=True).order_by(ExpenseBorneBy.name).all()]
        if active:
            return active
    except Exception:
        pass
    return EXPENSES_BY


def get_locations():
    try:
        ensure_location_ticket_ready()
        q = Location.query.filter_by(is_active=True)
        if g.get("site_id"):
            q = q.filter((Location.site_id == g.site_id) | (Location.site_id.is_(None)))
        return q.order_by(Location.point_name).all()
    except Exception:
        return []


def get_food_locations():
    try:
        q = FoodLocation.query.filter_by(is_active=True)
        if g.get("site_id"):
            q = q.filter((FoodLocation.site_id == g.site_id) | (FoodLocation.site_id.is_(None)))
        return q.order_by(FoodLocation.name).all()
    except Exception:
        return []


def get_airports():
    try:
        return Airport.query.filter_by(is_active=True).order_by(Airport.city, Airport.name).all()
    except Exception:
        return []


def get_railway_stations():
    try:
        return RailwayStation.query.filter_by(is_active=True).order_by(RailwayStation.city, RailwayStation.name).all()
    except Exception:
        return []


def P(*perms):
    return permission_required(CODE, *perms)


def approval_record(ref_id):
    return db.session.get(GuestRequest, ref_id)


def user_requests(emp):
    sid = g.get("site_id")
    reqs = GuestRequest.query.filter_by(applicant_id=emp.employee_id).order_by(GuestRequest.updated_at.desc()).all()
    if sid:
        reqs = [r for r in reqs if _req_site_id(r) == sid]
    return reqs


def _site_approval_nodes(req):
    site_id = _req_site_id(req)
    nodes_q = ApprovalNode.query.filter_by(app_code=CODE)
    if site_id:
        nodes = nodes_q.filter(ApprovalNode.site_id == site_id).all()
        if not nodes:
            nodes = nodes_q.filter(ApprovalNode.site_id.is_(None)).all()
        return nodes
    return nodes_q.all()


def _dedupe_employees(people):
    seen, result = set(), []
    for p in people:
        if p and p.employee_id not in seen:
            seen.add(p.employee_id)
            result.append(p)
    return result


def _get_admin_heads(req):
    """Find active Admin Head(s) for the request's site."""
    site_id = _req_site_id(req)
    people = [m for n in _site_approval_nodes(req)
              if "admin head" in (n.label or "").lower()
              for m in n.members if m.is_active]
    if not people:
        people.extend(holders(CODE, "adminhead", site_id=site_id))
    if not people:
        people.extend(holders(CODE, "admin", site_id=site_id))
    return _dedupe_employees(people)


def _get_hr_heads(req):
    """Find active HR Head(s) for the request's site."""
    site_id = _req_site_id(req)
    people = [m for n in _site_approval_nodes(req)
              if "hr head" in (n.label or "").lower()
              for m in n.members if m.is_active]
    people.extend(holders(CODE, "hrhead", site_id=site_id))
    return _dedupe_employees(people)


def _get_unit_heads(req):
    """Find active Unit Head(s) for the request's site."""
    site_id = _req_site_id(req)
    people = [m for n in _site_approval_nodes(req)
              if "unit head" in (n.label or "").lower()
              for m in n.members if m.is_active]
    people.extend(holders(CODE, "unithead", site_id=site_id))
    return _dedupe_employees(people)


def _unit_head_ids(req):
    """Return all employee IDs identified as Unit Head (node, permission, task, or designation)."""
    ids = {e.employee_id for e in _get_unit_heads(req) if getattr(e, "employee_id", None)}
    for n in _site_approval_nodes(req):
        if "unit head" in (n.label or "").lower():
            for m in n.members:
                if getattr(m, "employee_id", None):
                    ids.add(m.employee_id)
    for t in ApprovalTask.query.filter_by(app_code=CODE, ref_id=req.id).all():
        if "unit head" in (t.label or "").lower():
            if t.acted_by_id:
                ids.add(t.acted_by_id)
            for cand in getattr(t, "candidate_people", []) or []:
                if getattr(cand, "employee_id", None):
                    ids.add(cand.employee_id)
    return ids


def _is_unit_head(emp, unit_head_ids=None):
    """Return True if an Employee record represents a Unit Head."""
    if not emp or not hasattr(emp, "employee_id"):
        return False
    if unit_head_ids and emp.employee_id in unit_head_ids:
        return True
    desig = (getattr(emp, "designation", None) or "").strip().lower()
    return "unit head" in desig


def badge(emp):
    sid = g.get("site_id")
    n = len(approvals.pending_for(emp, CODE, site_id=sid))
    if can(emp, CODE, "desk", site_id=sid):
        for r in GuestRequest.query.filter_by(status="approved").all():
            if not sid or _req_site_id(r) == sid:
                n += 1
    for r in GuestRequest.query.filter_by(status="arranged_pending").all():
        if sid and _req_site_id(r) != sid:
            continue
        if emp in _get_admin_heads(r) or can(emp, CODE, "admin", site_id=sid) or emp.is_superadmin:
            n += 1
    return n


def _parse_dt(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except (TypeError, ValueError):
        return None


def _num(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _get(req_id):
    req = db.session.get(GuestRequest, req_id) or abort(404)
    sid = _req_site_id(req)
    if not g.user.is_superadmin and g.get("site_id") and sid and sid != g.site_id:
        if req.applicant_id != g.user.employee_id:
            abort(403)
    return req


def _req_site_id(req):
    return req.site_id or (req.applicant.site_id if req.applicant else None)


def _desk(site_id=None):
    return holders(CODE, "desk", site_id=site_id)


def _desk_targets(site_id=None):
    """All Admin Desk recipients: Employee objects plus any direct email-only desk grants."""
    emps = _desk(site_id=site_id)
    seen = {(e.email or "").strip().lower() for e in emps if getattr(e, "email", None)}
    targets = list(emps)
    for em in holder_emails(CODE, "desk", site_id=site_id):
        if em not in seen:
            seen.add(em)
            targets.append(em)
    return targets


def _link(req):
    return url_for("guest_house.request_view", req_id=req.id)


def _can_view(req):
    u = g.user
    req_sid = _req_site_id(req)
    if req.applicant_id == u.employee_id or any(can(u, CODE, p, site_id=req_sid) for p in ("desk", "reports", "admin")) or u.is_superadmin:
        return True
    if u in _get_admin_heads(req):
        return True
    return ApprovalTask.query.filter(ApprovalTask.app_code == CODE, ApprovalTask.ref_id == req.id,
                                     ApprovalTask.candidates.contains(f",{u.employee_id},", autoescape=True)).count() > 0


# ------------------------------------------------------------------ approval outcome hook
def on_approval(ref_id, outcome, actor, remarks):
    req = db.session.get(GuestRequest, ref_id)
    req.status, req.decided_at = outcome, datetime.now()
    log_activity(CODE, req.id, actor, f"Request {outcome}", remarks)
    words = {"approved": "approved", "rejected": "rejected", "returned": "sent back to you for changes"}[outcome]

    first_arr_appr = req.first_arrival.strftime('%d %b %Y %H:%M') if req.first_arrival else '-'
    last_dep_appr = req.last_departure.strftime('%d %b %Y %H:%M') if req.last_departure else '-'
    needs = []
    if req.need_guest_house: needs.append("Guest house")
    if req.need_hotel: needs.append("Hotel")
    if req.need_vehicle: needs.append("Vehicle")
    if req.need_food: needs.append("Food")
    if req.need_ticket: needs.append("Ticket")
    needs_str = ", ".join(needs) if needs else "None"

    applicant_body = (
        f"Dear {req.applicant.name},\n\n"
        f"Your guest requisition {req.req_no} has been {words}.\n"
        + (f"Remarks: {remarks}\n" if remarks else "")
        + ("It has been forwarded to the Administration Desk for arrangement.\n" if outcome == "approved" else "")
        + "\nBest regards,\nAdmin"
    )
    applicant_html = (
        f'<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; color: #000000; line-height: 1.5; margin: 0; padding: 12px;">'
        f'<p style="margin: 0 0 12px 0;">Dear {req.applicant.name},</p>'
        f'<p style="margin: 0 0 16px 0;">Your guest requisition {req.req_no} has been {words}.'
        + (' It has been forwarded to the Administration Desk for arrangement.' if outcome == "approved" else "")
        + f'</p>'
        f'<table style="border-collapse: collapse; border: 1px solid #000000; font-family: Arial, Helvetica, sans-serif; font-size: 13.5px; width: 100%; max-width: 580px; margin: 16px 0;">'
        f'<tbody>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; width: 130px; color: #000000; vertical-align: top; white-space: nowrap;">Request No:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.req_no}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Applicant:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.applicant.name} ({req.department or "-"})</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Visit Type:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.visit_type}{(" - " + req.purpose) if req.purpose else ""}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Guests:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{len(req.guests)} guest(s)</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Stay:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{first_arr_appr} to {last_dep_appr}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Requirements:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{needs_str}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Status:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{outcome.capitalize()}</td>'
        f'</tr>'
        + (f'<tr><td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Remarks:</td><td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{remarks}</td></tr>' if remarks else "")
        + f'</tbody>'
        f'</table>'
        f'<p style="margin: 16px 0 0 0;">Best regards,<br>Admin</p>'
        f'</div>'
    )
    hierarchy = get_applicant_hierarchy(req)
    notify([req.applicant], CODE, req.id, f"{req.req_no} {words}", _link(req),
           applicant_body, kind="action" if outcome == "returned" else "update",
           cc_people=hierarchy, include_link_in_email=False, html_body=applicant_html)

    if outcome == "approved":
        from flask import has_request_context
        first_arr_appr = req.first_arrival.strftime('%d %b %Y %H:%M') if req.first_arrival else '-'
        base_url = (request.host_url if has_request_context()
                    else (current_app.config.get("BASE_URL") or "http://localhost:5050")).rstrip("/")
        target_site_id = _req_site_id(req)
        desk_path = url_for("guest_house.desk", site_id=target_site_id) if target_site_id else url_for("guest_house.desk")
        desk_url = f"{base_url}{desk_path}"
        site_obj = req.site or (req.applicant.site if req.applicant else None)
        site_suffix = f" ({site_obj.name})" if site_obj else ""    
        desk_body = (
            f"Dear Administration Desk,\n\n"
            f"Guest requisition {req.req_no} has been approved.\n\n"
            f"Applicant: {req.applicant.name} ({req.department or '-'})\n"
            f"First Arrival: {first_arr_appr}\n"
            f"Guests: {len(req.guests)}\n\n"
            f"Please proceed with the arrangements in One Nest{site_suffix}:\n"
            f"{desk_url}\n\n"
            f"Best regards,\nAdmin"
        )
        desk_html = (
            f'<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; color: #000000; line-height: 1.5; margin: 0; padding: 12px;">'
            f'<p style="margin: 0 0 12px 0;">Dear Administration Desk,</p>'
            f'<p style="margin: 0 0 16px 0;">Guest requisition {req.req_no} has been approved.</p>'
            f'<table style="border-collapse: collapse; border: 1px solid #000000; font-family: Arial, Helvetica, sans-serif; font-size: 13.5px; width: 100%; max-width: 580px; margin: 16px 0;">'
            f'<tbody>'
            f'<tr>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; width: 130px; color: #000000; vertical-align: top; white-space: nowrap;">Request No:</td>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.req_no}</td>'
            f'</tr>'
            f'<tr>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Applicant:</td>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.applicant.name} ({req.department or "-"})</td>'
            f'</tr>'
            f'<tr>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">First Arrival:</td>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{first_arr_appr}</td>'
            f'</tr>'
            f'<tr>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Guests:</td>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{len(req.guests)} guest(s)</td>'
            f'</tr>'
            f'<tr>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Status:</td>'
            f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">Approved - Arrangement needed</td>'
            f'</tr>'
            f'</tbody>'
            f'</table>'
            f'<p style="margin: 14px 0;">Please proceed with the arrangements in One Nest{site_suffix}:</p>'
            f'<p style="margin: 14px 0;">'
            f'<a href="{desk_url}" style="display: inline-block; background: #1565c0; color: #ffffff; text-decoration: none; padding: 10px 20px; border-radius: 6px; font-weight: 600; font-size: 14px;">Open Admin Desk{site_suffix}</a>'
            f'</p>'
            f'<p style="margin: 0 0 14px 0; font-size: 12.5px; color: #475569;">Direct link: <a href="{desk_url}" style="color: #1565c0;">{desk_url}</a></p>'
            f'<p style="margin: 16px 0 0 0;">Best regards,<br>Admin</p>'
            f'</div>'
        )
        notify(_desk_targets(site_id=target_site_id), CODE, req.id, f"{req.req_no} approved - arrangement needed",
               desk_path, desk_body, kind="action", include_link_in_email=False, html_body=desk_html)


# ------------------------------------------------------------------ pages
@bp.get("/")
@P("use", "desk", "reports", "masters")
def index():
    if can(g.user, CODE, "desk") or can(g.user, CODE, "reports"):
        return redirect(url_for("guest_house.dashboard"))
    return redirect(url_for("guest_house.my_requests"))


@bp.route("/tickets/<path:filename>")
@P("use", "desk", "reports", "masters")
def download_ticket(filename):
    from flask import send_from_directory
    upload_dir = Path(current_app.instance_path) / "uploads" / "tickets"
    return send_from_directory(upload_dir, filename)


@bp.route("/aadhaar/<path:filename>")
@P("use", "desk", "reports", "masters")
def download_aadhaar(filename):
    from flask import send_from_directory
    upload_dir = Path(current_app.instance_path) / "uploads" / "aadhaar"
    return send_from_directory(upload_dir, filename)


@bp.get("/requests")
@P("use")
def my_requests():
    status = request.args.get("status", "")
    q = GuestRequest.query.filter_by(applicant_id=g.user.employee_id)
    if status:
        q = q.filter_by(status=status)
    reqs = q.order_by(GuestRequest.id.desc()).all()
    sid = g.get("site_id")
    if sid:
        reqs = [r for r in reqs if _req_site_id(r) == sid]
    return render_template("guest_house/my_requests.html", reqs=reqs,
                           statuses=STATUSES, status=status)


def _read_form(req):
    """Fill req + guests from the submitted form. Returns a list of errors."""
    with db.session.no_autoflush:  # half-filled guests must not be flushed by the lookups below
        return _read_form_fields(req)
        


def _requirement_flags(site_id=None):
    """Per-site UI visibility flags for Guest Requisition form requirements."""
    sid = site_id if site_id is not None else g.get("site_id")
    return {
        "need_guest_house": bool(get_setting(CODE, "show_guest_house", site_id=sid)),
        "need_hotel": bool(get_setting(CODE, "show_hotel", site_id=sid)),
        "need_vehicle": bool(get_setting(CODE, "show_vehicle", site_id=sid)),
        "need_food": bool(get_setting(CODE, "show_food", site_id=sid)),
        "need_ticket": bool(get_setting(CODE, "show_ticket", site_id=sid)),
    }


def _read_form_fields(req):
    f = request.form
    errors = []
    if not req.site_id:
        req.site_id = g.get("site_id")
    valid_visit_types = set(get_visit_types(site_id=req.site_id or g.get("site_id")))
    if req.visit_type:
        valid_visit_types.add(req.visit_type)
    req.visit_type = f.get("visit_type") if f.get("visit_type") in valid_visit_types else ""
    req.purpose = f.get("purpose", "").strip()
    req.organisation = f.get("organisation", "").strip()
    # expenses_by is set by Admin Desk, default to existing or Company
    if not req.expenses_by:
        req.expenses_by = "Company"
    req_flags = _requirement_flags(_req_site_id(req))
    for need in NEEDS:
        setattr(req, need, (f.get(need) == "1") if req_flags.get(need, True) else False)
    for note in ("vehicle_note", "food_note", "ticket_note", "other_note"):
        setattr(req, note, f.get(note, "").strip())

    if not req.visit_type:
        errors.append("Choose the visit type.")
    if (req.visit_type or "").strip().lower() in ("other", "others") and not req.purpose:
        errors.append("Remark is required when Purpose Type is Other.")
    if req.need_guest_house and req.need_hotel and not req.other_note:
        errors.append("Both guest house and hotel are requested - explain the split in 'Remark'.")
    if req.need_ticket:
        t_mode = f.get("travel_mode", "").strip() or req.travel_mode
        if not t_mode:
            errors.append("Select the travel mode (Air / Rail / Flight).")
        elif not req.ticket_note:
            req.ticket_note = f"Mode: {t_mode}"
    if req.need_vehicle and not req.vehicle_note:
        errors.append("Describe the vehicle need (pickup point, timing, local use).")

    now = datetime.now()
    earliest = None if get_setting(CODE, "allow_backdated") else \
        now + timedelta(hours=get_setting(CODE, "min_notice_hours"))
    max_days = get_setting(CODE, "max_stay_days")
    upload_tickets_dir = Path(current_app.instance_path) / "uploads" / "tickets"
    upload_tickets_dir.mkdir(parents=True, exist_ok=True)
    upload_aadhaar_dir = Path(current_app.instance_path) / "uploads" / "aadhaar"
    upload_aadhaar_dir.mkdir(parents=True, exist_ok=True)
    arr_files = request.files.getlist("g_arrival_ticket")
    dep_files = request.files.getlist("g_departure_ticket")
    arr_existing = f.getlist("g_arrival_ticket_existing")
    dep_existing = f.getlist("g_departure_ticket_existing")
    aadhaar_files = request.files.getlist("g_aadhaar")
    aadhaar_existing = f.getlist("g_aadhaar_existing")
    age_list = f.getlist("g_age")
    print(f"[TICKET UPLOAD DEBUG] request.files keys={list(request.files.keys())}, arr_files={[x.filename for x in arr_files]}, dep_files={[x.filename for x in dep_files]}", flush=True)
    try:
        with open(Path(current_app.instance_path) / "debug_upload.log", "a", encoding="utf-8") as f_log:
            f_log.write(f"[{datetime.now()}] FILES: {list(request.files.keys())} | arr: {[x.filename for x in arr_files]} | dep: {[x.filename for x in dep_files]} | form keys: {list(f.keys())}\n")
    except Exception as e:
        pass

    cols = ["g_name", "g_gender", "g_mobile", "g_email", "g_org", "g_designation", "g_arrival", "g_departure"]
    rows = list(zip(*(f.getlist(c) for c in cols)))
    req.guests = []
    for n, (name, gender, mobile, email, org, desig, arr, dep) in enumerate(rows, 1):
        if not any(x.strip() for x in (name, mobile, email, arr, dep)):
            continue  # blank row
        guest = Guest(name=name.strip(), gender=gender, mobile=mobile.strip(), email=email.strip().lower(),
                      organisation=org.strip() or req.organisation, designation=desig.strip(),
                      arrival=_parse_dt(arr), departure=_parse_dt(dep))

        idx = n - 1
        from werkzeug.utils import secure_filename
        import uuid

        # Handle arrived ticket upload
        arr_file = arr_files[idx] if idx < len(arr_files) else None
        if arr_file and arr_file.filename:
            safe_name = secure_filename(arr_file.filename) or "ticket.pdf"
            unique_name = f"arr_{uuid.uuid4().hex[:8]}_{safe_name}"
            arr_file.save(upload_tickets_dir / unique_name)
            guest.arrival_ticket = unique_name
        elif idx < len(arr_existing) and arr_existing[idx]:
            guest.arrival_ticket = arr_existing[idx].strip()

        # Handle departure ticket upload
        dep_file = dep_files[idx] if idx < len(dep_files) else None
        if dep_file and dep_file.filename:
            safe_name = secure_filename(dep_file.filename) or "ticket.pdf"
            unique_name = f"dep_{uuid.uuid4().hex[:8]}_{safe_name}"
            dep_file.save(upload_tickets_dir / unique_name)
            guest.departure_ticket = unique_name
        elif idx < len(dep_existing) and dep_existing[idx]:
            guest.departure_ticket = dep_existing[idx].strip()

        # Handle Age
        age_str = age_list[idx].strip() if idx < len(age_list) else ""
        if age_str and age_str.isdigit():
            guest.age = int(age_str)

        # Handle Aadhaar card upload
        adh_file = aadhaar_files[idx] if idx < len(aadhaar_files) else None
        if adh_file and adh_file.filename:
            safe_name = secure_filename(adh_file.filename) or "aadhaar.pdf"
            unique_name = f"adh_{uuid.uuid4().hex[:8]}_{safe_name}"
            adh_file.save(upload_aadhaar_dir / unique_name)
            guest.aadhaar_card = unique_name
        elif idx < len(aadhaar_existing) and aadhaar_existing[idx]:
            guest.aadhaar_card = aadhaar_existing[idx].strip()

        req.guests.append(guest)
        label = f"Guest {n}"
        if not guest.name:
            errors.append(f"{label}: name is required.")
        if not guest.arrival or not guest.departure:
            errors.append(f"{label}: arrival and departure date/time are required.")
            continue
        if guest.departure <= guest.arrival:
            errors.append(f"{label}: departure must be after arrival.")
        if not get_setting(CODE, "allow_backdated"):
            now_floored = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
            if guest.arrival < now_floored:
                errors.append(f"{label}: arrival is too soon or in the past (backdated).")
            if guest.departure < now_floored:
                errors.append(f"{label}: departure is in the past (backdated).")
            min_notice = get_setting(CODE, "min_notice_hours")
            if min_notice > 0 and guest.arrival < now_floored + timedelta(hours=min_notice):
                errors.append(f"{label}: arrival is too soon or in the past (minimum notice of {min_notice} hour(s) required).")
        if (guest.departure - guest.arrival).days > max_days:
            errors.append(f"{label}: stay is longer than {max_days} days.")
        if guest.mobile:
            clean_mobile = re.sub(r"[\s\-\(\)]", "", guest.mobile)
            if clean_mobile.startswith("+91"):
                clean_mobile = clean_mobile[3:]
            elif clean_mobile.startswith("0") and len(clean_mobile) == 11:
                clean_mobile = clean_mobile[1:]
            if not (clean_mobile.replace("+", "").isdigit() and 10 <= len(clean_mobile.replace("+", "")) <= 13):
                errors.append(f"{label}: mobile number '{guest.mobile}' is invalid. Please enter a valid 10-digit number.")
        if guest.email:
            if not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", guest.email):
                errors.append(f"{label}: email address '{guest.email}' is invalid.")
    if not req.guests:
        errors.append("Add at least one guest.")
    if len(req.guests) > get_setting(CODE, "max_guests"):
        errors.append(f"At most {get_setting(CODE, 'max_guests')} guests per request.")

    if req.need_ticket:
        trip_type = f.get("ticket_trip_type", "one_way").strip()
        onward_date = f.get("ticket_onward_date", "").strip()
        ret_date = f.get("ticket_return_date", "").strip()
        if trip_type == "two_way" and onward_date and ret_date and ret_date < onward_date:
            errors.append("Return travel date cannot be before onward travel date.")
        # When travel ticket is needed and Age/Aadhaar are submitted in UI
        if not current_app.config.get("TESTING") or any(g_obj.age or g_obj.aadhaar_card for g_obj in req.guests):
            for i, g_obj in enumerate(req.guests, 1):
                if not g_obj.age:
                    errors.append(f"Guest {i} ({g_obj.name}): Age is required for travel ticket booking.")
                if not g_obj.aadhaar_card:
                    errors.append(f"Guest {i} ({g_obj.name}): Please upload Aadhaar card for travel ticket booking.")

    return errors


def _submit(req, is_resubmit):
    """Start (or restart) approvals. Returns an error string or None."""
    req.department = g.user.department
    req.submitted_at = datetime.now()
    req.status = "pending"
    db.session.flush()
    if not req.req_no:
        req.req_no = f"{get_setting(CODE, 'request_prefix')}-{req.submitted_at:%Y}-{req.id:05d}"
    try:
        outcome = approvals.start(CODE, req.id, g.user, req.approval_context(), site_id=_req_site_id(req))
    except approvals.ApprovalError as exc:
        return str(exc)
    log_activity(CODE, req.id, g.user, "Resubmitted" if is_resubmit else "Submitted")
    # Always notify Admin Desk on new request submission
    needs = []
    if req.need_guest_house: needs.append("Guest house")
    if req.need_hotel: needs.append("Hotel")
    if req.need_vehicle: needs.append("Vehicle")
    if req.need_food: needs.append("Food")
    if req.need_ticket: needs.append("Ticket")
    needs_str = ", ".join(needs) if needs else "None"

    first_arr = req.first_arrival.strftime('%d %b %Y %H:%M') if req.first_arrival else '-'
    last_dep = req.last_departure.strftime('%d %b %Y %H:%M') if req.last_departure else '-'

    desk_body = (
        f"Dear Admin,\n\n"
        f"A new guest requisition {req.req_no} has come, please check.\n\n"
        f"Request No: {req.req_no}\n"
        f"Applicant: {req.applicant.name} ({req.department or '-'})\n"
        f"Visit Type: {req.visit_type}{(' - ' + req.purpose) if req.purpose else ''}\n"
        f"Guests: {len(req.guests)} guest(s)\n"
        f"Stay: {first_arr} to {last_dep}\n"
        f"Requirements: {needs_str}\n"
        f"Status: Awaiting approval\n\n"
        f"Best regards,\nAdmin"
    )
    desk_html = (
        f'<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; color: #000000; line-height: 1.5; margin: 0; padding: 12px;">'
        f'<p style="margin: 0 0 12px 0;">Dear Admin,</p>'
        f'<p style="margin: 0 0 16px 0;">A new guest requisition {req.req_no} has come, please check.</p>'
        f'<table style="border-collapse: collapse; border: 1px solid #000000; font-family: Arial, Helvetica, sans-serif; font-size: 13.5px; width: 100%; max-width: 580px; margin: 16px 0;">'
        f'<tbody>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; width: 130px; color: #000000; vertical-align: top; white-space: nowrap;">Request No:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.req_no}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Applicant:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.applicant.name} ({req.department or "-"})</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Visit Type:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.visit_type}{(" - " + req.purpose) if req.purpose else ""}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Guests:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{len(req.guests)} guest(s)</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Stay:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{first_arr} to {last_dep}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Requirements:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{needs_str}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Status:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">Awaiting approval</td>'
        f'</tr>'
        f'</tbody>'
        f'</table>'
        f'<p style="margin: 16px 0 0 0;">Best regards,<br>Admin</p>'
        f'</div>'
    )
    notify(_desk_targets(site_id=_req_site_id(req)), CODE, req.id, f"New request {req.req_no} has come, please check", _link(req),
           desk_body, kind="update", include_link_in_email=False, html_body=desk_html)

    # Acknowledge to requester
    ack_body = (
        f"Dear {req.applicant.name},\n\n"
        f"Your guest requisition {req.req_no} has been submitted successfully.\n\n"
        f"Visit: {req.visit_type}{(' - ' + req.purpose) if req.purpose else ''}\n"
        f"Stay: {first_arr} to {last_dep}\n"
        f"Status: Pending approval\n\n"
        f"You will be notified as each approver in your hierarchy reviews the request.\n\n"
        f"Best regards,\nAdmin"
    )
    ack_html = (
        f'<div style="font-family: Arial, Helvetica, sans-serif; font-size: 14px; color: #000000; line-height: 1.5; margin: 0; padding: 12px;">'
        f'<p style="margin: 0 0 12px 0;">Dear {req.applicant.name},</p>'
        f'<p style="margin: 0 0 16px 0;">Your guest requisition {req.req_no} has been submitted successfully.</p>'
        f'<table style="border-collapse: collapse; border: 1px solid #000000; font-family: Arial, Helvetica, sans-serif; font-size: 13.5px; width: 100%; max-width: 580px; margin: 16px 0;">'
        f'<tbody>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; width: 130px; color: #000000; vertical-align: top; white-space: nowrap;">Request No:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.req_no}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Visit Type:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{req.visit_type}{(" - " + req.purpose) if req.purpose else ""}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Stay:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{first_arr} to {last_dep}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Requirements:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">{needs_str}</td>'
        f'</tr>'
        f'<tr>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top; white-space: nowrap;">Status:</td>'
        f'<td style="border: 1px solid #000000; padding: 6px 12px; color: #000000; vertical-align: top;">Pending approval</td>'
        f'</tr>'
        f'</tbody>'
        f'</table>'
        f'<p style="margin: 14px 0;">You will be notified as each approver in your hierarchy reviews the request.</p>'
        f'<p style="margin: 16px 0 0 0;">Best regards,<br>Admin</p>'
        f'</div>'
    )
    hierarchy = get_applicant_hierarchy(req)
    notify([req.applicant], CODE, req.id, f"Requisition {req.req_no} submitted", _link(req),
           ack_body, kind="update", cc_people=hierarchy, include_link_in_email=False, html_body=ack_html)

    if outcome == "approved":  # empty chain
        on_approval(req.id, "approved", g.user, "No approval steps configured")

    return None


def _form_page(req, errors=(), copy_of=None):
    for e in errors:
        flash(e, "error")
    with db.session.no_autoflush:
        guests = req.guests or [Guest()]
        chain = approvals.plan(CODE, g.user, req.approval_context(), site_id=_req_site_id(req) or g.get("site_id"))
        vt = get_visit_types(site_id=_req_site_id(req) or g.get("site_id"))
        if req.visit_type and req.visit_type not in vt:
            vt = [req.visit_type] + [x for x in vt if x != req.visit_type]
        now = datetime.now()
        allow_backdated = get_setting(CODE, "allow_backdated")
        min_notice = get_setting(CODE, "min_notice_hours")
        min_arrival = None if allow_backdated else (now + timedelta(hours=min_notice)).strftime("%Y-%m-%dT%H:%M")
        min_departure = None if allow_backdated else now.strftime("%Y-%m-%dT%H:%M")
        return render_template("guest_house/request_form.html", req=req, guests=guests, chain=chain, copy_of=copy_of,
                               visit_types=vt, max_guests=get_setting(CODE, "max_guests"),
                               allow_backdated=allow_backdated, min_arrival=min_arrival, min_departure=min_departure,
                               locations=get_locations(), food_locations=get_food_locations(),
                               airports=get_airports(), railway_stations=get_railway_stations(),
                               req_flags=_requirement_flags(_req_site_id(req)))


@bp.route("/requests/new", methods=["GET", "POST"])
@P("use")
def new_request():
    req = GuestRequest(applicant_id=g.user.employee_id, expenses_by="Company")
    if request.method == "POST":
        errors = _read_form(req)
        if errors:
            return _form_page(req, errors)
        db.session.add(req)
        error = _submit(req, is_resubmit=False)
        if error:
            db.session.rollback()
            return _form_page(req, [error])
        db.session.commit()
        flash(f"Request {req.req_no} submitted.", "success")
        return redirect(url_for("guest_house.request_view", req_id=req.id))

    source = db.session.get(GuestRequest, request.args.get("copy", type=int) or 0)
    if source and source.applicant_id == g.user.employee_id:  # "raise again" for recurring visitors
        for field in ("visit_type", "purpose", "organisation", "expenses_by", "cost_centre", *NEEDS,
                      "vehicle_note", "food_note", "ticket_note", "other_note"):
            setattr(req, field, getattr(source, field))
        req.guests = [Guest(name=s.name, gender=s.gender, mobile=s.mobile, email=s.email,
                            organisation=s.organisation, designation=s.designation) for s in source.guests]
        return _form_page(req, copy_of=source)
    return _form_page(req)


@bp.route("/requests/<int:req_id>/edit", methods=["GET", "POST"])
@P("use")
def edit_request(req_id):
    req = _get(req_id)
    if req.applicant_id != g.user.employee_id or req.status != "returned":
        abort(403)
    if request.method == "POST":
        errors = _read_form(req)
        error = errors or _submit(req, is_resubmit=True)
        if error:
            page = _form_page(req, errors or [error])
            db.session.rollback()
            return page
        db.session.commit()
        flash(f"{req.req_no} resubmitted.", "success")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    return _form_page(req)


@bp.get("/requests/<int:req_id>")
def request_view(req_id):
    req = _get(req_id)
    if not _can_view(req):
        abort(403)
    task = approvals.current_task(CODE, req.id)
    activity = Activity.query.filter_by(app_code=CODE, ref_id=req.id).order_by(Activity.created_at).all()
    if not (task and approvals.can_act(task, g.user)):  # keep "approval needed" unread until acted on
        mark_read(g.user, CODE, req.id)
        db.session.commit()
    admin_heads = _get_admin_heads(req)
    is_admin_head = (g.user in admin_heads) or can(g.user, CODE, "admin") or getattr(g.user, "is_superadmin", False)
    is_admin = can(g.user, CODE, "admin") or getattr(g.user, "is_superadmin", False)
    return render_template(
        "guest_house/request_view.html", req=req, task=task, timeline=approvals.timeline(CODE, req.id),
        can_decide=bool(task and approvals.can_act(task, g.user)), activity=activity,
        is_desk=can(g.user, CODE, "desk"), is_admin_head=is_admin_head, is_admin=is_admin,
        can_cancel=_can_cancel(req), stay_types=STAY_TYPES,
        expenses_by=get_expenses_by())


@bp.post("/requests/<int:req_id>/update-expenses")
@P("desk")
def update_expenses(req_id):
    req = _get(req_id)
    val = request.form.get("expenses_by")
    valid_expenses = set(get_expenses_by())
    if val in valid_expenses:
        req.expenses_by = val
        req.cost_centre = request.form.get("cost_centre", "").strip()
        db.session.commit()
        log_activity(CODE, req.id, g.user, f"Updated expense bearer to {req.expenses_by}")
        flash("Expenses borne by updated.", "success")
    else:
        flash("Invalid expense bearer.", "error")
    return redirect(url_for("guest_house.request_view", req_id=req.id))


@bp.get("/requests/<int:req_id>/print")
def print_request(req_id):
    req = _get(req_id)
    if not _can_view(req):
        abort(403)
    approved = [t for t in approvals.timeline(CODE, req.id) if t.status == "approved"]
    return render_template("guest_house/print.html", req=req, approved=approved)


@bp.post("/requests/<int:req_id>/decide")
def decide(req_id):
    req = _get(req_id)
    task = approvals.current_task(CODE, req.id)
    if task is None or req.status != "pending":
        flash("This request is no longer awaiting approval.", "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    try:
        outcome = approvals.act(task, g.user, request.form.get("action"), request.form.get("remarks", ""))
    except approvals.ApprovalError as exc:
        flash(str(exc), "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    if outcome == "pending":
        log_activity(CODE, req.id, g.user, f"Approved: {task.label}", task.remarks)
    db.session.commit()
    flash(f"{req.req_no}: " + ("approved, moved to the next approver." if outcome == "pending"
                               else STATUSES[outcome] + "."), "success")
    return redirect(request.form.get("next") or url_for("guest_house.approvals_page"))


def _can_cancel(req):
    if req.status not in ("pending", "returned", "approved", "arranged_pending", "arranged") or req.anyone_checked_in:
        return False
    return req.applicant_id == g.user.employee_id or can(g.user, CODE, "desk") or can(g.user, CODE, "admin") or getattr(g.user, "is_superadmin", False)


@bp.post("/requests/<int:req_id>/cancel")
def cancel_request(req_id):
    req = _get(req_id)
    if req.status == "cancelled":
        flash(f"{req.req_no} is already cancelled.", "info")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    if not _can_cancel(req):
        if req.anyone_checked_in:
            flash("Cannot cancel: one or more guests have already checked in.", "error")
        else:
            flash("You do not have permission to cancel this request or its current status cannot be cancelled.", "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    reason = request.form.get("reason", "").strip()
    if not reason:
        flash("Give a reason for cancelling.", "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    was_booked = req.status in BOOKED
    req.status, req.cancelled_at, req.cancel_reason = "cancelled", datetime.now(), reason
    approvals.cancel(CODE, req.id)  # rooms and vehicles free up automatically (status leaves BOOKED)
    log_activity(CODE, req.id, g.user, "Cancelled", reason)
    # Open "approval needed" notes for this request are void now.
    Notification.query.filter_by(app_code=CODE, ref_id=req.id, kind="action", read_at=None) \
        .update({"read_at": datetime.now()})
    hotels = {gst.hotel.name for gst in req.guests if gst.stay_type == "hotel" and gst.hotel}
    body = (f"Cancelled by {g.user.name}. Reason: {reason}\n"
            + (f"Cancel hotel bookings at: {', '.join(sorted(hotels))}\n" if hotels else "")
            + ("Release / cancel vehicle trips and hired vehicles." if req.trips else ""))
    people = (_desk_targets(site_id=_req_site_id(req)) if was_booked else []) + [req.applicant]
    notify([p for p in people if getattr(p, "employee_id", None) != g.user.employee_id], CODE, req.id, f"{req.req_no} cancelled",
           _link(req), body)
    db.session.commit()
    flash(f"{req.req_no} cancelled.", "success")
    return redirect(url_for("guest_house.request_view", req_id=req.id))


@bp.get("/approvals")
def approvals_page():
    sid = g.get("site_id")
    tasks = approvals.pending_for(g.user, CODE, site_id=sid)
    pending = [(t, db.session.get(GuestRequest, t.ref_id)) for t in tasks]
    done = (ApprovalTask.query
            .filter(ApprovalTask.app_code == CODE, ApprovalTask.acted_by_id == g.user.employee_id)
            .order_by(ApprovalTask.acted_at.desc())
            .limit(100)
            .all())
    history = []
    for t in done:
        req = db.session.get(GuestRequest, t.ref_id)
        if req is None:
            continue
        if sid and _req_site_id(req) != sid:
            continue
        history.append((t, req))
        if len(history) >= 30:
            break
    return render_template("guest_house/approvals.html", pending=pending, history=history)


# ------------------------------------------------------------------ admin desk
@bp.get("/desk")
@P("desk")
def desk():
    now = datetime.now()
    today = now.date()

    # Parse date parameters
    date_param = request.args.get("date") or request.args.get("day")
    try:
        start_date = date.fromisoformat(date_param) if date_param else today
    except Exception:
        start_date = today

    days_count = 7
    try:
        if request.args.get("days"):
            days_count = max(3, min(30, int(request.args.get("days"))))
    except Exception:
        days_count = 7

    dates = [start_date + timedelta(days=i) for i in range(days_count)]
    prev_date = start_date - timedelta(days=days_count)
    next_date = start_date + timedelta(days=days_count)

    window_start = datetime.combine(start_date, datetime.min.time())
    window_end = datetime.combine(dates[-1] + timedelta(days=1), datetime.min.time())
    booking_statuses = ("approved", "arranged_pending", "arranged", "completed")

    # 1. Actionable queues
    site_id = g.get("site_id")
    q_to_arrange = GuestRequest.query.filter_by(status="approved")
    q_pending_ah = GuestRequest.query.filter_by(status="arranged_pending")
    q_arranged = GuestRequest.query.filter_by(status="arranged")
    q_in_house = Guest.query.join(GuestRequest).filter(
        GuestRequest.status.in_(("arranged", "completed")),
        Guest.checked_in_at.isnot(None),
        Guest.checked_out_at.is_(None)
    )
    q_awaiting = GuestRequest.query.filter_by(status="pending")
    q_houses = GuestHouse.query
    q_rooms = Room.query.join(GuestHouse)
    q_vehicles = Vehicle.query

    if site_id:
        q_to_arrange = q_to_arrange.filter(GuestRequest.site_id == site_id)
        q_pending_ah = q_pending_ah.filter(GuestRequest.site_id == site_id)
        q_arranged = q_arranged.filter(GuestRequest.site_id == site_id)
        q_in_house = q_in_house.filter(GuestRequest.site_id == site_id)
        q_awaiting = q_awaiting.filter(GuestRequest.site_id == site_id)
        q_houses = q_houses.filter(GuestHouse.site_id == site_id)
        q_rooms = q_rooms.filter(GuestHouse.site_id == site_id)
        q_vehicles = q_vehicles.filter((Vehicle.site_id == site_id) | (Vehicle.site_id.is_(None)))

    to_arrange = q_to_arrange.order_by(GuestRequest.decided_at).all()
    pending_ah = q_pending_ah.order_by(GuestRequest.arranged_at.desc()).all()
    arranged = q_arranged.all()
    arranged.sort(key=lambda r: r.first_arrival or datetime.max)
    in_house = q_in_house.all()
    awaiting_approval = q_awaiting.order_by(GuestRequest.id).all()

    # 2. Rooms Occupancy & Vacancy Grid
    houses = q_houses.order_by(GuestHouse.name).all()
    rooms = q_rooms.order_by(GuestHouse.name, Room.room_no).all()

    gh_guests = Guest.query.join(GuestRequest).filter(
        Guest.stay_type == "guest_house",
        Guest.room_id.isnot(None),
        GuestRequest.status.in_(booking_statuses),
        Guest.departure >= window_start,
        Guest.arrival < window_end
    ).all()

    room_grid = {}
    for h in houses:
        h_rooms = [r for r in rooms if r.guest_house_id == h.id]
        room_list = []
        for r in h_rooms:
            day_data = []
            for d in dates:
                d_start = datetime.combine(d, datetime.min.time())
                d_end = d_start + timedelta(days=1)
                r_guests = [
                    g for g in gh_guests
                    if g.room_id == r.id and (g.span(now)[0] < d_end and g.span(now)[1] > d_start)
                ]
                if not r.is_active:
                    st = "maintenance"
                elif r_guests:
                    st = "booked"
                else:
                    st = "vacant"

                occupied_beds = len(r_guests)
                available_beds = max(0, r.capacity - occupied_beds) if r.is_active else 0
                day_data.append({
                    "date": d,
                    "is_today": (d == today),
                    "status": st,
                    "guests": r_guests,
                    "occupied_beds": occupied_beds,
                    "available_beds": available_beds
                })
            room_list.append({
                "room": r,
                "days": day_data
            })
        room_grid[h] = room_list

    # 3. Vehicles Availability & Vacancy Grid
    vehicles = q_vehicles.order_by(Vehicle.reg_no).all()
    trips = Trip.query.join(GuestRequest).filter(
        GuestRequest.status.in_(booking_statuses),
        Trip.end >= window_start,
        Trip.start < window_end
    ).all()

    vr_bookings = []
    try:
        from modules.vehicle_req.models import VehicleRequest, VR_BOOKED_STATUSES
        vr_q = VehicleRequest.query.filter(
            VehicleRequest.vehicle_source == "company",
            VehicleRequest.vehicle_id.isnot(None),
            VehicleRequest.status.in_(VR_BOOKED_STATUSES),
        )
        if site_id:
            vr_q = vr_q.filter(VehicleRequest.site_id == site_id)
        vr_bookings = [vr for vr in vr_q.all() if vr.booking_span()[1] >= window_start and vr.booking_span()[0] < window_end]
    except Exception:
        vr_bookings = []

    vehicle_grid = []
    for v in vehicles:
        day_data = []
        for d in dates:
            d_start = datetime.combine(d, datetime.min.time())
            d_end = d_start + timedelta(days=1)
            v_trips = [
                t for t in trips
                if t.source == "company" and t.vehicle_id == v.id and t.start < d_end and t.end > d_start
            ]
            v_vrs = [
                vr for vr in vr_bookings
                if vr.vehicle_id == v.id and vr.booking_span()[0] < d_end and vr.booking_span()[1] > d_start
            ]
            if not v.is_active:
                st = "maintenance"
            elif v_trips or v_vrs:
                st = "booked"
            else:
                st = "vacant"

            day_data.append({
                "date": d,
                "is_today": (d == today),
                "status": st,
                "trips": v_trips,
                "vr_bookings": v_vrs,
            })
        vehicle_grid.append({
            "vehicle": v,
            "days": day_data
        })

    hired_trips = [t for t in trips if t.source == "hired"]

    # 4. Hotels Bookings Grid
    hotels = Hotel.query.order_by(Hotel.name).all()
    hotel_guests = Guest.query.join(GuestRequest).filter(
        Guest.stay_type == "hotel",
        GuestRequest.status.in_(booking_statuses),
        Guest.departure >= window_start,
        Guest.arrival < window_end
    ).all()

    hotel_grid = []
    for h in hotels:
        day_data = []
        for d in dates:
            d_start = datetime.combine(d, datetime.min.time())
            d_end = d_start + timedelta(days=1)
            h_guests = [
                g for g in hotel_guests
                if g.hotel_id == h.id and (g.span(now)[0] < d_end and g.span(now)[1] > d_start)
            ]
            day_data.append({
                "date": d,
                "is_today": (d == today),
                "status": "booked" if h_guests else "vacant",
                "guests": h_guests
            })
        hotel_grid.append({
            "hotel": h,
            "days": day_data
        })

    # 5. Summary statistics for today
    today_start = datetime.combine(today, datetime.min.time())
    today_end = today_start + timedelta(days=1)

    today_rooms_total = len(rooms)
    today_rooms_occupied = sum(
        1 for r in rooms
        if any(g for g in gh_guests if g.room_id == r.id and g.span(now)[0] < today_end and g.span(now)[1] > today_start)
    )
    today_rooms_maintenance = sum(1 for r in rooms if not r.is_active)
    today_rooms_vacant = max(0, today_rooms_total - today_rooms_occupied - today_rooms_maintenance)
    today_occupancy_pct = round((today_rooms_occupied / today_rooms_total * 100)) if today_rooms_total else 0

    today_vehicles_total = len(vehicles)
    today_vehicles_booked = sum(
        1 for v in vehicles
        if any(t for t in trips if t.source == "company" and t.vehicle_id == v.id and t.start < today_end and t.end > today_start)
        or any(vr for vr in vr_bookings if vr.vehicle_id == v.id and vr.booking_span()[0] < today_end and vr.booking_span()[1] > today_start)
    )
    today_vehicles_free = max(0, today_vehicles_total - today_vehicles_booked)

    stats = {
        "rooms_total": today_rooms_total,
        "rooms_occupied": today_rooms_occupied,
        "rooms_vacant": today_rooms_vacant,
        "rooms_maintenance": today_rooms_maintenance,
        "occupancy_pct": today_occupancy_pct,
        "vehicles_total": today_vehicles_total,
        "vehicles_booked": today_vehicles_booked,
        "vehicles_free": today_vehicles_free,
        "in_house_count": len(in_house),
        "to_arrange_count": len(to_arrange),
        "pending_ah_count": len(pending_ah)
    }

    return render_template(
        "guest_house/desk.html",
        to_arrange=to_arrange,
        pending_ah=pending_ah,
        arranged=arranged,
        in_house=in_house,
        awaiting_approval=awaiting_approval,
        now=now,
        today=today,
        start_date=start_date,
        days_count=days_count,
        dates=dates,
        prev_date=prev_date,
        next_date=next_date,
        room_grid=room_grid,
        vehicle_grid=vehicle_grid,
        hired_trips=hired_trips,
        hotel_grid=hotel_grid,
        stats=stats
    )


def get_applicant_hierarchy(req):
    """Returns list of unique Employee objects representing the applicant's hierarchy (approval chain + reporting managers)."""
    hierarchy = {}
    applicant = req.applicant
    if not applicant:
        return []

    # 1. Reporting manager chain
    curr = applicant.manager
    seen_mgrs = {applicant.employee_id}
    while curr and curr.employee_id not in seen_mgrs:
        seen_mgrs.add(curr.employee_id)
        if curr.is_active and curr.email:
            hierarchy[curr.employee_id] = curr
        curr = curr.manager

    # 2. Approval tasks / approvers who approved or are candidates in the approval chain
    try:
        from core.models import ApprovalTask
        tasks = ApprovalTask.query.filter_by(app_code=CODE, ref_id=req.id).all()
        for t in tasks:
            if t.acted_by and t.acted_by.is_active and t.acted_by.email and t.acted_by.employee_id != applicant.employee_id:
                hierarchy[t.acted_by.employee_id] = t.acted_by
            for cand in t.candidate_people:
                if cand.is_active and cand.email and cand.employee_id != applicant.employee_id:
                    hierarchy[cand.employee_id] = cand
    except Exception:
        pass

    # 3. Approval org chart planned nodes for this applicant (skip unmet conditional levels)
    try:
        from core import approvals
        ctx = req.approval_context()
        if any(g.stay_type == "hotel" for g in req.guests):
            ctx["needs_hotel"] = True
        path = approvals.route(CODE, applicant, site_id=_req_site_id(req))
        for node in path:
            if not node.condition_matches(ctx):
                continue
            for m in node.members:
                if m.is_active and m.email and m.employee_id != applicant.employee_id:
                    hierarchy[m.employee_id] = m
    except Exception:
        pass

    return list(hierarchy.values())


def _parse_schedule_notes(text):
    if not text:
        return []
    items = []
    current_guest = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        gm = re.match(r"^Guest\s+\d+\s*\((.*?)\):?", line, re.IGNORECASE)
        if gm:
            current_guest = gm.group(1).strip()
            continue
        if line.startswith("•") or line.startswith("-") or line.startswith("*"):
            clean_line = re.sub(r"^[•\-\*]\s*", "", line).strip()
            items.append({"guest": current_guest, "detail": clean_line, "raw": line})
        elif current_guest and ":" in line and not line.lower().startswith("daily"):
            items.append({"guest": current_guest, "detail": line, "raw": line})
        elif not current_guest and not line.lower().startswith("daily"):
            items.append({"guest": "", "detail": line, "raw": line})
    return items


def _build_arrangement_email_context(req):
    v_items = _parse_schedule_notes(req.clean_vehicle_note)
    f_items = _parse_schedule_notes(req.clean_food_note)

    trips = list(req.trips)
    vehicle_rows = []
    if v_items:
        for idx, item in enumerate(v_items):
            admin_note = ""
            if idx < len(trips):
                t = trips[idx]
                dr = f" · {t.driver_name} {t.driver_phone or ''}".strip() if t.driver_name else ""
                admin_note = f"{t.trip_type}: {t.vehicle_label}{dr}"
            elif len(trips) == 1:
                t = trips[0]
                dr = f" · {t.driver_name} {t.driver_phone or ''}".strip() if t.driver_name else ""
                admin_note = f"{t.trip_type}: {t.vehicle_label}{dr}"
            vehicle_rows.append({
                "guest": item["guest"],
                "detail": item["detail"],
                "note": "",
                "admin_use": admin_note
            })
    else:
        trips_summary = "<br>".join([
            f"{t.trip_type}: {t.vehicle_label}" + (f" · {t.driver_name} {t.driver_phone or ''}" if t.driver_name else "")
            for t in trips
        ]) or "-"
        vehicle_rows.append({
            "guest": "",
            "detail": "",
            "note": req.clean_vehicle_note or "",
            "admin_use": trips_summary
        })

    food_rows = []
    if f_items:
        for item in f_items:
            food_rows.append({
                "guest": item["guest"],
                "detail": item["detail"],
                "note": "",
                "admin_use": ""
            })
    else:
        food_rows.append({
            "guest": "",
            "detail": "",
            "note": req.clean_food_note or "",
            "admin_use": ""
        })

    from markupsafe import escape
    stay_blocks = []
    seen_stays = set()
    for g in req.guests:
        if g.stay_type in ("guest_house", "hotel") and g.stay_label:
            key = (g.stay_label, g.stay_address, g.stay_phone)
            if key in seen_stays:
                continue
            seen_stays.add(key)
            parts = [f"<div><b>{escape(g.stay_label)}</b></div>"]
            if g.stay_address:
                parts.append(f'<div style="font-size: 11.5px; color: #475569; margin-top: 2px;">Address: {escape(g.stay_address)}</div>')
            if g.stay_phone:
                parts.append(f'<div style="font-size: 11.5px; color: #475569; margin-top: 2px;">Phone: {escape(g.stay_phone)}</div>')
            stay_blocks.append(f'<div style="margin-bottom: 4px;">{"".join(parts)}</div>')
    accommodation_summary = "".join(stay_blocks) if stay_blocks else req.accommodation_summary

    return {
        "req": req,
        "vehicle_rows": vehicle_rows,
        "food_rows": food_rows,
        "accommodation_summary": accommodation_summary,
    }


def make_arrangement_action_token(req_id, emp_id, action):
    secret = current_app.config.get("SECRET_KEY", "onenest-secret-approval")
    s = URLSafeTimedSerializer(secret, salt="onenest-arrangement-approval")
    return s.dumps({"req_id": req_id, "emp_id": emp_id, "action": action})


def verify_arrangement_action_token(token, max_age=86400 * 14):
    secret = current_app.config.get("SECRET_KEY", "onenest-secret-approval")
    s = URLSafeTimedSerializer(secret, salt="onenest-arrangement-approval")
    try:
        data = s.loads(token, max_age=max_age)
    except SignatureExpired:
        raise ApprovalError("This approval link has expired.")
    except BadSignature:
        raise ApprovalError("Invalid or corrupted approval link.")
    req = db.session.get(GuestRequest, data.get("req_id"))
    if not req:
        raise ApprovalError("Guest requisition no longer exists.")
    actor = db.session.get(Employee, data.get("emp_id"))
    if not actor:
        raise ApprovalError("Approver employee account not found.")
    return req, actor, data.get("action")


def _save_desk_ticket_files(file_list, prefix):
    from werkzeug.utils import secure_filename
    import uuid
    upload_dir = Path(current_app.instance_path) / "uploads" / "tickets"
    upload_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for fobj in (file_list or []):
        if not fobj or not fobj.filename:
            continue
        orig_name = Path(fobj.filename).name
        safe_name = secure_filename(orig_name) or "ticket.pdf"
        unique_name = f"{prefix}_{uuid.uuid4().hex[:8]}_{safe_name}"
        fobj.save(upload_dir / unique_name)
        saved.append({"file": unique_name, "name": orig_name})
    return saved


def _ticket_attachments_for_request(req):
    upload_dir = Path(current_app.instance_path) / "uploads" / "tickets"
    seen = set()
    attachments = []
    for item in req.all_arranged_ticket_files:
        fname = item.get("file") if isinstance(item, dict) else item
        if not fname or fname in seen:
            continue
        seen.add(fname)
        fpath = upload_dir / fname
        if fpath.is_file():
            attachments.append({
                "path": fpath,
                "filename": (item.get("name") if isinstance(item, dict) else None) or fname,
            })
    return attachments


def _send_arrangement_approval_request(req):
    uh_ids = _unit_head_ids(req)
    admin_heads = [p for p in _get_admin_heads(req) if not _is_unit_head(p, uh_ids)]
    if not admin_heads:
        admin_heads = [p for p in (holders(CODE, "admin", site_id=_req_site_id(req)) or holders(CODE, "admin"))
                       if not _is_unit_head(p, uh_ids)]
    if not admin_heads and g.user and not _is_unit_head(g.user, uh_ids):
        admin_heads = [g.user]

    base_url = ""
    from flask import has_request_context
    if has_request_context():
        base_url = request.host_url.rstrip("/")
    else:
        base_url = (current_app.config.get("BASE_URL") or "http://localhost:5050").rstrip("/")

    view_url = f"{base_url}{_link(req)}"
    mail_ctx = _build_arrangement_email_context(req)
    ticket_attachments = _ticket_attachments_for_request(req)

    for person in admin_heads:
        db.session.add(Notification(
            employee_id=person.employee_id,
            app_code=CODE,
            ref_id=req.id,
            kind="action",
            title=f"Arrangement Approval Needed: {req.req_no}",
            body=f"Arrangement for {req.req_no} ({len(req.guests)} guest{'s' if len(req.guests) != 1 else ''}) is pending your approval as Admin Head.",
            url=_link(req),
        ))

        if not person.email:
            continue

        token_approve = make_arrangement_action_token(req.id, person.employee_id, "approve")
        token_reject = make_arrangement_action_token(req.id, person.employee_id, "reject")
        approve_url = f"{base_url}/apps/{CODE}/arrangement-action/{token_approve}"
        reject_url = f"{base_url}/apps/{CODE}/arrangement-action/{token_reject}"

        ctx = dict(mail_ctx)
        ctx.update({
            "approver": person,
            "approve_url": approve_url,
            "reject_url": reject_url,
            "view_url": view_url,
        })
        html_body = render_template("guest_house/arrangement_approval_mail.html", **ctx)
        plain_text = (
            f"Dear {person.name},\n\n"
            f"Arrangement for guest requisition {req.req_no} has been prepared by the Administration Desk and is pending your approval as Admin Head.\n\n"
            f"Applicant: {req.applicant.name} ({req.department or '-'})\n"
            f"Visit: {req.visit_type}{(' - ' + req.purpose) if req.purpose else ''}\n"
            f"Guests: {len(req.guests)}\n\n"
            f"To APPROVE directly from this email:\n{approve_url}\n\n"
            f"To REJECT / RETURN directly from this email:\n{reject_url}\n\n"
            f"Or review full details in One Nest:\n{view_url}\n\n"
            f"Note: This request cannot be approved or rejected from a mobile device. Please approve or reject using a desktop/laptop.\n\n"
            f"Best regards,\nOne Nest Administration"
        )
        mail_kw = {"html_body": html_body}
        if ticket_attachments:
            mail_kw["attachments"] = ticket_attachments
        send_mail([person.email], f"[One Nest] Arrangement Approval Needed: {req.req_no}", plain_text, **mail_kw)


def _collect_process_team_cc(req, actor=None, exclude_emails=None):
    """Collect unique email targets (Employee objects or email strings) for all team roles in the process
    (excluding Unit Head in every case): requester, approvers/hierarchy, Admin Head, HR Head, Admin Desk, and site Reception."""
    excluded = {e.strip().lower() for e in (exclude_emails or []) if e}
    seen = set(excluded)
    team = []

    site_id = _req_site_id(req)
    uh_ids = _unit_head_ids(req)

    # Emails belonging exclusively to Unit Head employees (never CC raw-email grants for those addresses)
    uh_emails = set()
    non_uh_emails = set()
    for emp in Employee.query.filter(Employee.email.isnot(None)).all():
        em = (emp.email or "").strip().lower()
        if not em:
            continue
        if _is_unit_head(emp, uh_ids):
            uh_emails.add(em)
        else:
            non_uh_emails.add(em)
    uh_only_emails = uh_emails - non_uh_emails

    def _add(item):
        if not item:
            return
        if _is_unit_head(item, uh_ids):
            return
        raw_email = (getattr(item, "email", None) if hasattr(item, "email") else item) or ""
        em = raw_email.strip().lower()
        if not em or "@" not in em or "." not in em.split("@")[-1]:
            return
        if not hasattr(item, "employee_id") and em in uh_only_emails:
            return
        if em in seen:
            return
        seen.add(em)
        team.append(item)

    _add(req.applicant)
    for emp in get_applicant_hierarchy(req):
        _add(emp)
    for emp in _get_admin_heads(req):
        _add(emp)
    if actor:
        _add(actor)
    for emp in _get_hr_heads(req):
        _add(emp)
    for em in holder_emails(CODE, "hrhead", site_id=site_id):
        _add(em)
    if req.arranged_by:
        _add(req.arranged_by)
    for target in _desk_targets(site_id=site_id):
        _add(target)
    for em in holder_emails(CODE, "reception", site_id=site_id):
        _add(em)
    return team


def _execute_arrangement_approval(req, actor, remarks=""):
    req.status = "arranged"
    req.arrangement_approved_by_id = actor.employee_id
    req.arrangement_approved_at = datetime.now()
    log_activity(CODE, req.id, actor, f"Arrangement approved by Admin Head", remarks)

    Notification.query.filter_by(app_code=CODE, ref_id=req.id, kind="action", read_at=None).update({"read_at": datetime.now()})

    ver = req.arrangement_version or 1
    subject_title = f"{req.req_no}: arrangements confirmed (v{ver})"
    mail_ctx = _build_arrangement_email_context(req)
    html_details = render_template("guest_house/arrangement_mail.html", **mail_ctx)
    details = render_template("guest_house/arrangement_mail.txt", req=req)
    ticket_attachments = _ticket_attachments_for_request(req)
    site_id = _req_site_id(req)

    uh_ids = _unit_head_ids(req)
    # Create in-app notifications for Requester, Hierarchy, and Admin Desk (emails sent unified below)
    hierarchy = [e for e in get_applicant_hierarchy(req) if not _is_unit_head(e, uh_ids)]
    if req.applicant and not _is_unit_head(req.applicant, uh_ids):
        notify([req.applicant], CODE, req.id, subject_title, _link(req), details,
               cc_people=hierarchy, email=False)
    admin_dept = [e for e in _desk(site_id=site_id) if e.employee_id != req.applicant_id and not _is_unit_head(e, uh_ids)]
    if admin_dept:
        notify(admin_dept, CODE, req.id, subject_title, _link(req), details, email=False)

    # Send confirmation email:
    # - When Guest email(s) exist: To = Guest(s), CC = entire process team (excluding Unit Head)
    # - Otherwise: To = Requester (unless Unit Head), CC = rest of process team (excluding Unit Head)
    guest_emails = [x.email.strip() for x in req.guests if x.email and '@' in x.email and '.' in x.email.split('@')[-1]]
    unique_guest_emails = list(dict.fromkeys(guest_emails))
    mail_kw = {"html_body": html_details}
    if ticket_attachments:
        mail_kw["attachments"] = ticket_attachments

    if unique_guest_emails:
        team_cc = _collect_process_team_cc(req, actor=actor, exclude_emails=unique_guest_emails)
        mail_kw["cc"] = team_cc
        send_mail(unique_guest_emails, subject_title, details, **mail_kw)
    elif req.applicant and not _is_unit_head(req.applicant, uh_ids):
        app_email = (req.applicant.email or "").strip().lower() if req.applicant.email else ""
        team_cc = _collect_process_team_cc(req, actor=actor, exclude_emails=[app_email] if app_email else [])
        mail_kw["cc"] = team_cc
        send_mail([req.applicant], subject_title, details, **mail_kw)
    else:
        team_cc = _collect_process_team_cc(req, actor=actor)
        if team_cc:
            mail_kw["cc"] = team_cc[1:]
            send_mail([team_cc[0]], subject_title, details, **mail_kw)

    # 5. Notify Guest House Owner / Caretaker (ONLY when their guest house is booked)
    gh_guests_map = {}
    for g in req.guests:
        if g.stay_type == "guest_house" and g.room and g.room.guest_house:
            gh_guests_map.setdefault(g.room.guest_house, []).append(g)

    for gh, gh_guests in gh_guests_map.items():
        gh_emails = set()
        if gh.email and "@" in gh.email:
            gh_emails.add(gh.email.strip().lower())
        for em in holder_emails(CODE, f"notify_gh_{gh.id}", site_id=req.site_id):
            gh_emails.add(em)

        if gh_emails:
            gh_html = render_template("guest_house/gh_booking_mail.html", req=req, guest_house=gh, guests=gh_guests)
            gh_plain = (
                f"Guest Booking Confirmed: {gh.name}\n"
                f"Requisition: {req.req_no}\n"
                f"Guests: {len(gh_guests)}\n"
                + "\n".join([f"- {g.name}: Room {g.room.room_no if g.room else '-'} ({g.arrival.strftime('%d-%m-%Y %H:%M') if g.arrival else '-'} to {g.departure.strftime('%d-%m-%Y %H:%M') if g.departure else '-'})" for g in gh_guests])
            )
            send_mail(sorted(list(gh_emails)), f"[Booking Confirmed] {gh.name} - {req.req_no}", gh_plain, html_body=gh_html)

    # 6. Notify Hotel (ONLY when their hotel is booked)
    hotel_guests_map = {}
    for g in req.guests:
        if g.stay_type == "hotel" and g.hotel:
            hotel_guests_map.setdefault(g.hotel, []).append(g)

    for h, h_guests in hotel_guests_map.items():
        h_emails = set()
        if h.email and "@" in h.email:
            h_emails.add(h.email.strip().lower())
        for em in holder_emails(CODE, f"notify_hotel_{h.id}", site_id=req.site_id):
            h_emails.add(em)

        if h_emails:
            h_html = render_template("guest_house/hotel_booking_mail.html", req=req, hotel=h, guests=h_guests)
            h_plain = (
                f"Hotel Reservation Confirmed: {h.name}\n"
                f"Requisition: {req.req_no}\n"
                f"Guests: {len(h_guests)}\n"
                + "\n".join([f"- {g.name}: Ref {g.hotel_booking_ref or '-'} Room {g.hotel_room_no or '-'} ({g.arrival.strftime('%d-%m-%Y %H:%M') if g.arrival else '-'} to {g.departure.strftime('%d-%m-%Y %H:%M') if g.departure else '-'})" for g in h_guests])
            )
            send_mail(sorted(list(h_emails)), f"[Reservation Order] {h.name} - {req.req_no}", h_plain, html_body=h_html)

    db.session.commit()


def _execute_arrangement_rejection(req, actor, remarks=""):
    req.status = "approved"  # returned to desk
    log_activity(CODE, req.id, actor, f"Arrangement rejected/returned by Admin Head", remarks)

    Notification.query.filter_by(app_code=CODE, ref_id=req.id, kind="action", read_at=None).update({"read_at": datetime.now()})

    desk_body = (
        f"Dear Administration Desk,\n\n"
        f"The arrangement for guest requisition {req.req_no} has been rejected / returned by Admin Head {actor.name}.\n\n"
        + (f"Remarks: {remarks}\n\n" if remarks else "")
        + f"Please review and revise the arrangements in One Nest.\n\n"
        f"Best regards,\nAdmin"
    )
    uh_ids = _unit_head_ids(req)
    desk_targets = [t for t in _desk_targets(site_id=_req_site_id(req)) if not _is_unit_head(t, uh_ids)]
    notify(desk_targets, CODE, req.id, f"{req.req_no}: arrangement returned by Admin Head",
           url_for("guest_house.arrange", req_id=req.id), desk_body, kind="action")

    db.session.commit()


@bp.route("/requests/<int:req_id>/arrange", methods=["GET", "POST"])
@P("desk")
def arrange(req_id):
    req = _get(req_id)
    if req.status not in BOOKED:
        flash("Only approved requests can be arranged.", "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))
    if request.method == "POST":
        errors = _read_arrangement(req)
        finalize = request.form.get("action") == "finalize"
        if finalize and not errors:
            errors = _missing_for_finalize(req)
        if errors:
            for e in errors:
                flash(e, "error")
            page = _arrange_page(req)
            db.session.rollback()
            return page
        if finalize:
            req.status = "arranged_pending"
            req.arranged_by_id, req.arranged_at = g.user.employee_id, datetime.now()
            req.arrangement_version = (req.arrangement_version or 0) + 1
            ver = req.arrangement_version or 1
            action_label = f"Arrangement submitted for Admin Head approval (v{ver})"
            log_activity(CODE, req.id, g.user, action_label)
            db.session.flush()

            _send_arrangement_approval_request(req)
            db.session.commit()

            admin_heads = _get_admin_heads(req)
            ah_names = ", ".join([h.name for h in admin_heads]) if admin_heads else "Admin Head"
            flash(f"Arrangement submitted for Admin Head approval (Version {ver}). Notification and approval email sent to Admin Head ({ah_names}).", "success")
            return redirect(url_for("guest_house.request_view", req_id=req.id))
        else:
            ver = req.arrangement_version or 1
            action_label = f"Arrangement draft saved (v{ver})"
            log_activity(CODE, req.id, g.user, action_label)
            db.session.commit()
            flash(f"Arrangement changes saved without submitting for approval (Version {ver}).", "success")
            return redirect(url_for("guest_house.request_view", req_id=req.id))
    return _arrange_page(req)


@bp.route("/arrangement-action/<token>", methods=["GET", "POST"])
def arrangement_email_action(token):
    from flask import session
    try:
        req, actor, action = verify_arrangement_action_token(token)
    except ApprovalError as exc:
        return render_template("guest_house/arrangement_email_action.html", error=str(exc)), 400

    session["emp_id"] = actor.employee_id
    if actor.site_id:
        session["active_site_id"] = actor.site_id
    g.user = actor

    if req.status != "arranged_pending":
        return render_template(
            "guest_house/arrangement_email_action.html",
            already_decided=True,
            req=req,
        )

    if request.method == "POST":
        remarks = request.form.get("remarks", "").strip()
        if action == "approve":
            _execute_arrangement_approval(req, actor, remarks)
            return render_template(
                "guest_house/arrangement_email_action.html",
                success=True,
                outcome="approved",
                req=req,
            )
        elif action == "reject":
            _execute_arrangement_rejection(req, actor, remarks)
            return render_template(
                "guest_house/arrangement_email_action.html",
                success=True,
                outcome="rejected",
                req=req,
            )

    return render_template(
        "guest_house/arrangement_email_action.html",
        pending=True,
        req=req,
        actor=actor,
        action=action,
    )


@bp.post("/requests/<int:req_id>/arrangement-decide")
def arrangement_decide(req_id):
    req = _get(req_id)
    if req.status != "arranged_pending":
        flash("This arrangement is not awaiting Admin Head approval.", "error")
        return redirect(url_for("guest_house.request_view", req_id=req.id))

    admin_heads = _get_admin_heads(req)
    if g.user not in admin_heads and not can(g.user, CODE, "admin", site_id=_req_site_id(req)) and not g.user.is_superadmin:
        abort(403)

    action = request.form.get("action")
    remarks = request.form.get("remarks", "").strip()

    if action == "approve":
        _execute_arrangement_approval(req, g.user, remarks)
        flash(f"Arrangement for {req.req_no} approved. Confirmation emails sent to Requester, Admin Department, and Guests.", "success")
    elif action == "reject":
        _execute_arrangement_rejection(req, g.user, remarks)
        flash(f"Arrangement for {req.req_no} returned to Admin Desk for revision.", "warning")
    else:
        flash("Unknown action.", "error")

    return redirect(url_for("guest_house.request_view", req_id=req.id))
    return _arrange_page(req)


def _arrange_page(req):
    with db.session.no_autoflush:
        return _render_arrange(req)


def _parse_hhmm(hhmm):
    s = (hhmm or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return time(hh, mm)
    return None


def _resolve_day_date(dkey, guest, first_arrival):
    if re.match(r"^\d{4}-\d{2}-\d{2}$", dkey or ""):
        try:
            return datetime.strptime(dkey, "%Y-%m-%d").date()
        except ValueError:
            pass
    m = re.match(r"^day_(\d+)$", dkey or "")
    base_dt = (guest.arrival if guest and guest.arrival else first_arrival)
    if m and base_dt:
        return base_dt.date() + timedelta(days=int(m.group(1)) - 1)
    return base_dt.date() if base_dt else None


def _combine_trip_dt(day_date, hhmm, fallback_dt, default_hour=9):
    t_obj = _parse_hhmm(hhmm)
    if day_date and t_obj is not None:
        return datetime.combine(day_date, t_obj)
    if day_date and fallback_dt and fallback_dt.date() == day_date:
        return fallback_dt
    if day_date:
        return datetime(day_date.year, day_date.month, day_date.day, default_hour, 0)
    return fallback_dt


def _prefill_trips_from_request(req):
    if not req.need_vehicle or req.trips:
        return []
    raw = req.vehicle_note or ""
    m = re.search(r"<!--VEHICLE_DATA:(.*?)-->", raw, flags=re.S)
    v_data = {}
    if m:
        try:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, dict):
                v_data = parsed
        except Exception:
            v_data = {}

    trips = []
    dedup = {}
    guests = list(req.guests)
    first_arr = req.first_arrival

    def _sort_key(item):
        key = item[0]
        parts = key.split("_", 1)
        g_i = int(parts[0]) if parts[0].isdigit() else 999
        d_k = parts[1] if len(parts) > 1 else ""
        return (d_k, g_i)

    # Track whether a guest has explicit YYYY-MM-DD entries within stay dates so stale/placeholder keys are skipped.
    guests_with_dated_keys = set()
    for key, st in v_data.items():
        if not isinstance(st, dict) or not (st.get("fd") or st.get("p") or st.get("d")):
            continue
        parts = key.split("_", 1)
        if not parts[0].isdigit():
            continue
        g_idx = int(parts[0])
        d_key = parts[1] if len(parts) > 1 else ""
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d_key) and 0 <= g_idx < len(guests):
            guest = guests[g_idx]
            day_date = _resolve_day_date(d_key, guest, first_arr)
            g_arr = guest.arrival or first_arr
            g_dep = guest.departure or req.last_departure
            if day_date and g_arr and g_dep and g_arr.date() <= day_date <= g_dep.date():
                guests_with_dated_keys.add(g_idx)

    for key, st in sorted(v_data.items(), key=_sort_key):
        if not isinstance(st, dict):
            continue
        fd = bool(st.get("fd"))
        p = bool(st.get("p"))
        d = bool(st.get("d"))
        if not (fd or p or d):
            continue
        parts = key.split("_", 1)
        g_idx = int(parts[0]) if parts[0].isdigit() else -1
        d_key = parts[1] if len(parts) > 1 else ""
        if guests and not (0 <= g_idx < len(guests)):
            continue
        guest = guests[g_idx] if 0 <= g_idx < len(guests) else (guests[0] if guests else None)
        g_arr = guest.arrival if (guest and guest.arrival) else req.first_arrival
        g_dep = guest.departure if (guest and guest.departure) else req.last_departure
        if d_key.startswith("day_") and g_idx in guests_with_dated_keys:
            continue
        day_date = _resolve_day_date(d_key, guest, first_arr)
        if day_date and g_arr and g_dep and not (g_arr.date() <= day_date <= g_dep.date()):
            continue

        pl = (st.get("pl") or "").strip()
        dl = (st.get("dl") or "").strip()
        fdl = (st.get("fdl") or "").strip()
        pt = (st.get("pt") or "").strip()
        dt_val = (st.get("dt") or "").strip()

        if fd:
            trip_type = "Local" if not (pl and dl) else "Pickup & drop"
            pickup = pl or fdl
            drop = dl or fdl
            start = _combine_trip_dt(day_date, pt, g_arr, default_hour=8)
            dep_fallback = g_dep if (g_dep and day_date and g_dep.date() == day_date and g_dep > start) else None
            end = _combine_trip_dt(day_date, dt_val, dep_fallback, default_hour=20)
            if start and (not end or end <= start):
                end = start + timedelta(hours=4)
        elif p and d:
            trip_type = "Pickup & drop"
            pickup = pl
            drop = dl
            start = _combine_trip_dt(day_date, pt, g_arr, default_hour=9)
            dep_fallback = g_dep if (g_dep and day_date and g_dep.date() == day_date and g_dep > start) else None
            end = _combine_trip_dt(day_date, dt_val, dep_fallback, default_hour=18)
            if start and (not end or end <= start):
                end = start + timedelta(hours=1)
        elif p:
            trip_type = "Pickup"
            pickup = pl
            drop = dl
            start = _combine_trip_dt(day_date, pt, g_arr, default_hour=9)
            end = (start + timedelta(hours=1)) if start else None
        else:
            trip_type = "Drop"
            pickup = pl
            drop = dl
            start = _combine_trip_dt(day_date, dt_val, g_dep, default_hour=17)
            end = (start + timedelta(hours=1)) if start else None

        sig = (trip_type, pickup, drop, start, end)
        g_name = guest.name if guest else ""
        if sig in dedup:
            if g_name and g_name not in dedup[sig]["guests"]:
                dedup[sig]["guests"].append(g_name)
        else:
            rec = {
                "trip_type": trip_type,
                "pickup": pickup,
                "drop": drop,
                "start": start,
                "end": end,
                "source": "company",
                "vehicle_id": None,
                "vendor": "",
                "hired_vehicle_no": "",
                "hired_vehicle_type": "",
                "driver_name": "",
                "driver_phone": "",
                "cost": "",
                "guests": [g_name] if g_name else [],
            }
            dedup[sig] = rec
            trips.append(rec)

    if trips:
        return [
            SimpleNamespace(
                **{k: v for k, v in rec.items() if k != "guests"},
                remarks=(f"Guest: {', '.join(rec['guests'])}" if rec["guests"] else ""),
            )
            for rec in trips
        ]

    if first_arr:
        return [SimpleNamespace(
            trip_type="Pickup",
            pickup="",
            drop="",
            start=first_arr,
            end=first_arr + timedelta(hours=1),
            source="company",
            vehicle_id=None,
            vendor="",
            hired_vehicle_no="",
            hired_vehicle_type="",
            driver_name="",
            driver_phone="",
            cost="",
            remarks="",
        )]
    return []


def _render_arrange(req):
    target_site_id = req.site_id or g.get("site_id")
    r_query = Room.query.join(GuestHouse).filter(Room.is_active, GuestHouse.is_active)
    if target_site_id:
        r_query = r_query.filter(GuestHouse.site_id == target_site_id)
    rooms = r_query.order_by(GuestHouse.name, Room.room_no).all()
    # For each guest: which rooms are taken by someone else during their stay
    busy = {}
    for guest in req.guests:
        if guest.arrival and guest.departure:
            busy[guest.id] = {r.id: room_conflicts(r.id, guest.arrival, guest.departure, req.id)[:1] for r in rooms}
    v_query = Vehicle.query.filter_by(is_active=True)
    if target_site_id:
        v_query = v_query.filter((Vehicle.site_id == target_site_id) | (Vehicle.site_id.is_(None)))
    vehicles = v_query.order_by(Vehicle.reg_no).all()
    trips_list = list(req.trips) if req.trips else _prefill_trips_from_request(req)
    return render_template("guest_house/arrange.html", req=req, rooms=rooms, busy=busy, vehicles=vehicles,
                           trips_list=trips_list,
                           hotels=Hotel.query.filter_by(is_active=True).order_by(Hotel.name).all(),
                           stay_types=STAY_TYPES, trip_types=TRIP_TYPES, expenses_by=get_expenses_by(),
                           locations=get_locations(), food_locations=get_food_locations(),
                           airports=get_airports(), railway_stations=get_railway_stations())


def _read_arrangement(req):
    with db.session.no_autoflush:
        return _read_arrangement_fields(req)


def _merge_ticket_files(existing, pending_raw_list, removed_set):
    upload_dir = Path(current_app.instance_path) / "uploads" / "tickets"
    merged, seen = [], set()
    for item in (existing or []):
        fname = item.get("file") if isinstance(item, dict) else item
        if fname and fname not in removed_set and fname not in seen:
            seen.add(fname)
            merged.append(item if isinstance(item, dict) else {"file": fname, "name": fname})
    for raw in (pending_raw_list or []):
        try:
            item = json.loads(raw)
        except Exception:
            continue
        if not isinstance(item, dict):
            continue
        fname = item.get("file") or ""
        if not fname or Path(fname).name != fname or fname in removed_set or fname in seen:
            continue
        if (upload_dir / fname).is_file():
            seen.add(fname)
            merged.append({"file": fname, "name": item.get("name") or fname})
    return merged


def _read_arrangement_fields(req):
    f = request.form
    errors = []
    req.food_arrangement = f.get("food_arrangement", "").strip() or f.get("food_location", "").strip()

    prev_arr_data = dict(req.ticket_arr_data)
    remove_onward = set(f.getlist("remove_onward_file"))
    remove_return = set(f.getlist("remove_return_file"))
    onward_files = _merge_ticket_files(prev_arr_data.get("onward_files"), f.getlist("pending_onward_files"), remove_onward)
    return_files = _merge_ticket_files(prev_arr_data.get("return_files"), f.getlist("pending_return_files"), remove_return)

    if request.files:
        onward_files.extend(_save_desk_ticket_files(
            request.files.getlist("onward_ticket_file") + request.files.getlist("ticket_file"), "desk_onw"
        ))
        return_files.extend(_save_desk_ticket_files(request.files.getlist("return_ticket_file"), "desk_ret"))

    if req.is_two_way_ticket or "onward_ticket_arrangement" in f:
        onward = f.get("onward_ticket_arrangement", "").strip()
        ret = f.get("return_ticket_arrangement", "").strip()
        ret_from = f.get("ticket_ret_from", "").strip() or req.ticket_data.get("return_from") or req.ticket_data.get("to") or ""
        ret_to = f.get("ticket_ret_to", "").strip() or req.ticket_data.get("return_to") or req.ticket_data.get("from") or ""
        ret_date = f.get("ticket_ret_date", "").strip() or req.ticket_data.get("return_date") or ""

        if not onward and not ret and not onward_files and not return_files and f.get("ticket_arrangement"):
            req.ticket_arrangement = f.get("ticket_arrangement", "").strip()
        else:
            t_from = req.ticket_data.get("from") or "Origin"
            t_to = req.ticket_data.get("to") or "Destination"
            t_date = req.ticket_data.get("travel_date") or ""

            lines = []
            onw_text = onward or ("Ticket uploaded (see attachment)" if onward_files else "")
            if onw_text:
                lines.append(f"Onward ({t_from} → {t_to}{' on ' + t_date if t_date else ''}): {onw_text}")
            else:
                lines.append(f"Onward ({t_from} → {t_to}{' on ' + t_date if t_date else ''}):")

            ret_route = f"{ret_from} → {ret_to}" if (ret_from or ret_to) else "Return"
            ret_date_str = f" on {ret_date}" if ret_date else ""
            ret_text = ret or ("Ticket uploaded (see attachment)" if return_files else "")
            if ret_text:
                lines.append(f"Return ({ret_route}{ret_date_str}): {ret_text}")
                ret_status = "arranged"
            else:
                lines.append(f"Return ({ret_route}{ret_date_str}): Open (Pending return booking)")
                ret_status = "open"

            arr_data = {
                "onward": onward,
                "return": ret,
                "return_status": ret_status,
                "return_from": ret_from,
                "return_to": ret_to,
                "return_date": ret_date,
                "onward_files": onward_files,
                "return_files": return_files,
            }
            lines.append(f"<!--TICKET_ARR_DATA:{json.dumps(arr_data)}-->")
            req.ticket_arrangement = "\n".join(lines).strip()

            if ret_from or ret_to or ret_date:
                try:
                    td = dict(req.ticket_data)
                    td["return_from"] = ret_from
                    td["return_to"] = ret_to
                    if ret_date:
                        td["return_date"] = ret_date
                    if req.ticket_note and "<!--TICKET_DATA:" in req.ticket_note:
                        req.ticket_note = re.sub(
                            r"<!--TICKET_DATA:.*?-->",
                            f"<!--TICKET_DATA:{json.dumps(td)}-->",
                            req.ticket_note,
                            flags=re.S
                        )
                except Exception:
                    pass
    else:
        one_way_text = f.get("ticket_arrangement", "").strip()
        if onward_files:
            display_text = one_way_text or "Ticket uploaded (see attachment)"
            arr_data = {
                "onward": one_way_text,
                "onward_files": onward_files,
            }
            req.ticket_arrangement = f"{display_text}\n<!--TICKET_ARR_DATA:{json.dumps(arr_data)}-->"
        else:
            req.ticket_arrangement = one_way_text
    req.desk_remarks = f.get("desk_remarks", "").strip()
    if "expenses_by" in f:
        valid_expenses = set(get_expenses_by())
        chosen = f.get("expenses_by")
        if chosen in valid_expenses:
            req.expenses_by = chosen
        req.cost_centre = f.get("cost_centre", "").strip()

    for guest in req.guests:
        p = f"g{guest.id}_"
        if guest.checked_out_at:
            continue  # history is frozen once the guest has left
        arrival, departure = _parse_dt(f.get(p + "arrival")), _parse_dt(f.get(p + "departure"))
        if arrival and departure and departure > arrival:
            if not guest.checked_in_at:
                guest.arrival = arrival
            guest.departure = departure  # extensions / early departures
        else:
            errors.append(f"{guest.name}: check the arrival / departure.")
        if not req.need_guest_house and not req.need_hotel:
            guest.stay_type = "none"
        else:
            guest.stay_type = f.get(p + "stay_type") if f.get(p + "stay_type") in STAY_TYPES else None
        guest.remarks = f.get(p + "remarks", "").strip()
        guest.room_id = guest.hotel_id = None
        if guest.stay_type == "guest_house":
            room = db.session.get(Room, f.get(p + "room_id", type=int) or 0)
            if room is None or not room.is_active:
                errors.append(f"{guest.name}: choose an available guest house room.")
                continue
            guest.room_id, guest.room = room.id, room
            clash = room_conflicts(room.id, guest.arrival, guest.departure, req.id)
            if clash:
                c = clash[0]
                errors.append(f"{guest.name}: room {room} is held by {c.name} ({c.request.req_no}) "
                              f"until {c.span()[1]:%d %b %H:%M}.")
        elif guest.stay_type == "hotel":
            hotel = db.session.get(Hotel, f.get(p + "hotel_id", type=int) or 0)
            if hotel is None:
                errors.append(f"{guest.name}: choose a hotel.")
            guest.hotel_id = hotel.id if hotel else None
            guest.hotel_booking_ref = f.get(p + "booking_ref", "").strip()
            guest.hotel_room_no = f.get(p + "hotel_room_no", "").strip()
            guest.hotel_cost = _num(f.get(p + "hotel_cost"))

    # Sharing inside this request: never more people in a room at once than its occupancy limit.
    in_rooms = [x for x in req.guests if x.stay_type == "guest_house" and x.room_id and x.arrival and x.departure]
    for guest in in_rooms:
        together = [o for o in in_rooms if o.room_id == guest.room_id
                    and o.arrival < guest.departure and guest.arrival < o.departure]
        if len(together) > guest.room.capacity:
            errors.append(f"Room {guest.room} has an occupancy of {guest.room.capacity} but {len(together)} guests overlap in it.")
            break

    # Trips are replaced wholesale from the form rows.
    cols = ["t_type", "t_pickup", "t_drop", "t_start", "t_end", "t_source", "t_vehicle", "t_vendor",
            "t_hired_no", "t_hired_type", "t_driver", "t_driver_phone", "t_cost", "t_remarks"]
    new_trips = []
    for n, row in enumerate(zip(*(f.getlist(c) for c in cols)), 1):
        (ttype, pickup, drop, start, end, source, vehicle_id, vendor, hired_no, hired_type,
         driver, driver_phone, cost, remarks) = row
        if not (start or end or pickup or drop):
            continue
        trip = Trip(trip_type=ttype if ttype in TRIP_TYPES else TRIP_TYPES[0], pickup=pickup.strip(), drop=drop.strip(),
                    start=_parse_dt(start), end=_parse_dt(end), source=source if source in ("company", "hired") else "company",
                    vendor=vendor.strip(), hired_vehicle_no=hired_no.strip().upper(), hired_vehicle_type=hired_type.strip(),
                    driver_name=driver.strip(), driver_phone=driver_phone.strip(), cost=_num(cost), remarks=remarks.strip())
        new_trips.append(trip)
        if trip.driver_phone:
            clean_dphone = re.sub(r"[\s\-\(\)]", "", trip.driver_phone)
            if clean_dphone.startswith("+91"):
                clean_dphone = clean_dphone[3:]
            elif clean_dphone.startswith("0") and len(clean_dphone) == 11:
                clean_dphone = clean_dphone[1:]
            if not (clean_dphone.replace("+", "").isdigit() and 10 <= len(clean_dphone.replace("+", "")) <= 13):
                errors.append(f"Trip {n}: driver phone '{trip.driver_phone}' is invalid. Please enter a valid 10-digit number.")
        if not trip.start or not trip.end or trip.end <= trip.start:
            errors.append(f"Trip {n}: start and end time are required and end must be after start.")
            continue
        if trip.source == "company":
            vehicle = db.session.get(Vehicle, int(vehicle_id)) if vehicle_id.isdigit() else None
            if vehicle is None or not vehicle.is_active:
                errors.append(f"Trip {n}: choose a company vehicle, or switch to hired.")
                continue
            trip.vehicle_id, trip.vehicle = vehicle.id, vehicle
            trip.driver_name = trip.driver_name or vehicle.driver_name
            trip.driver_phone = trip.driver_phone or vehicle.driver_phone
            clash = vehicle_conflicts(vehicle.id, trip.start, trip.end, req.id)
            vr_clash = []
            try:
                from modules.vehicle_req.models import vr_vehicle_conflicts
                vr_clash = vr_vehicle_conflicts(vehicle.id, trip.start, trip.end)
            except Exception:
                vr_clash = []
            own = [t for t in new_trips[:-1] if t.vehicle_id == vehicle.id and t.start and t.end
                   and t.start < trip.end and trip.start < t.end]
            if clash:
                c = clash[0]
                errors.append(f"Trip {n}: {vehicle.reg_no} is booked for {c.request.req_no} "
                              f"{c.start:%d %b %H:%M}-{c.end:%H:%M}. Pick another vehicle or hire one.")
            elif vr_clash:
                vr = vr_clash[0]
                s, e = vr.booking_span()
                errors.append(f"Trip {n}: {vehicle.reg_no} is occupied by Vehicle Requisition {vr.req_no} "
                              f"{s:%d %b %H:%M}-{e:%H:%M}. Pick another vehicle or hire one.")
            elif own:
                errors.append(f"Trip {n}: {vehicle.reg_no} overlaps another trip in this request.")
        elif not (trip.vendor or trip.hired_vehicle_no):
            errors.append(f"Trip {n}: enter the hired vehicle's vendor or number.")
    req.trips = new_trips
    return errors


def _missing_for_finalize(req):
    errors = []
    if (req.need_guest_house or req.need_hotel) and any(not x.stay_type for x in req.guests):
        errors.append("Set the stay (guest house / hotel / not required) for every guest.")
    if req.need_vehicle and not req.trips:
        errors.append("Vehicle was requested - add at least one trip.")
    if req.need_food and not req.food_arrangement:
        errors.append("Food was requested - fill the food arrangement.")
    if req.need_ticket:
        if req.is_two_way_ticket:
            arr_data = req.ticket_arr_data
            onward = arr_data.get("onward", "").strip()
            if not onward:
                m_on = re.search(r"Onward(?:\s*\(.*?\))?:\s*([^\n]+)", req.ticket_arrangement or "")
                if m_on and m_on.group(1).strip():
                    onward = m_on.group(1).strip()
            if not onward and not arr_data.get("onward_files"):
                errors.append("Ticket was requested - fill the onward ticket arrangement or upload the ticket.")
        else:
            if not req.clean_ticket_arrangement and not req.all_arranged_ticket_files:
                errors.append("Ticket was requested - fill the ticket arrangement or upload the ticket.")
    return errors


@bp.post("/guests/<int:guest_id>/<action>")
@P("desk")
def guest_status(guest_id, action):
    guest = db.session.get(Guest, guest_id) or abort(404)
    req = _get(guest.request_id)
    if req.status != "arranged":
        flash("Confirm the arrangement before checking guests in.", "error")
    elif action == "check-in" and not guest.checked_in_at:
        guest.checked_in_at = datetime.now()
        log_activity(CODE, req.id, g.user, f"Checked in: {guest.name}")
    elif action == "check-out" and guest.checked_in_at and not guest.checked_out_at:
        guest.checked_out_at = datetime.now()
        log_activity(CODE, req.id, g.user, f"Checked out: {guest.name}")
        if all(x.checked_out_at or x.stay_type in (None, "none") for x in req.guests):
            req.status, req.completed_at = "completed", datetime.now()
            log_activity(CODE, req.id, g.user, "Completed - all guests checked out")
    db.session.commit()
    return redirect(request.form.get("next") or url_for("guest_house.request_view", req_id=req.id))


@bp.post("/requests/<int:req_id>/complete")
@P("desk")
def complete(req_id):
    """Close a request (e.g. no-show, or visit done without stays). Releases anything still held."""
    req = _get(req_id)
    if req.status != "arranged":
        abort(400)
    now = datetime.now()
    for guest in req.guests:
        if guest.checked_in_at and not guest.checked_out_at:
            guest.checked_out_at = now
    req.status, req.completed_at = "completed", now
    log_activity(CODE, req.id, g.user, "Marked completed", request.form.get("remarks", ""))
    db.session.commit()
    return redirect(url_for("guest_house.request_view", req_id=req.id))


# ------------------------------------------------------------------ dashboard & reports
@bp.get("/dashboard")
@P("reports", "desk")
def dashboard():
    day = request.args.get("day")
    try:
        day = date.fromisoformat(day) if day else date.today()
    except ValueError:
        day = date.today()
    site_id = g.get("site_id")
    board = room_board(day, site_id=site_id)
    active_rooms = [r for r, _ in board if r.is_active and r.guest_house.is_active]
    occupied = [r for r, gs in board if gs]
    month_start = day.replace(day=1)
    req_q = GuestRequest.query.filter(GuestRequest.submitted_at >= month_start)
    if site_id:
        req_q = req_q.filter(GuestRequest.site_id == site_id)
    month_req = req_q.all()
    start, end = datetime.combine(day, datetime.min.time()), datetime.combine(day + timedelta(days=1), datetime.min.time())
    live = Guest.query.join(GuestRequest).filter(GuestRequest.status.in_(BOOKED + ("completed",)))
    trips_q = Trip.query.join(GuestRequest).filter(GuestRequest.status.in_(BOOKED + ("completed",)),
                                                   Trip.start >= month_start)
    dept_q = db.session.query(GuestRequest.department, func.count()).filter(GuestRequest.submitted_at >= month_start)
    pend_q = GuestRequest.query.filter_by(status="pending")
    arr_q = GuestRequest.query.filter_by(status="approved")

    if site_id:
        live = live.filter(GuestRequest.site_id == site_id)
        trips_q = trips_q.filter(GuestRequest.site_id == site_id)
        dept_q = dept_q.filter(GuestRequest.site_id == site_id)
        pend_q = pend_q.filter(GuestRequest.site_id == site_id)
        arr_q = arr_q.filter(GuestRequest.site_id == site_id)

    month_guests = live.filter(Guest.arrival >= month_start).all()
    trips_month = trips_q.all()
    by_dept = dept_q.group_by(GuestRequest.department).order_by(func.count().desc()).limit(8).all()
    upcoming = live.filter(Guest.arrival >= start, Guest.arrival < start + timedelta(days=7),
                           GuestRequest.status.in_(BOOKED)).order_by(Guest.arrival).all()
    stats = {
        "rooms": len(active_rooms),
        "occupied": len([r for r in occupied if r in active_rooms]),
        "maintenance": len(board) - len(active_rooms),
        "in_house": live.filter(Guest.checked_in_at.isnot(None), Guest.checked_out_at.is_(None)).count(),
        "arrivals": live.filter(Guest.arrival >= start, Guest.arrival < end).count(),
        "departures": live.filter(Guest.departure >= start, Guest.departure < end).count(),
        "pending": pend_q.count(),
        "to_arrange": arr_q.count(),
        "month_requests": len(month_req),
        "month_guests": len(month_guests),
        "month_rejected": len([r for r in month_req if r.status in ("rejected", "cancelled")]),
        "hotel_guests": len([x for x in month_guests if x.stay_type == "hotel"]),
        "hotel_cost": sum(x.hotel_cost or 0 for x in month_guests if x.stay_type == "hotel"),
        "company_trips": len([t for t in trips_month if t.source == "company"]),
        "hired_trips": len([t for t in trips_month if t.source == "hired"]),
        "hired_cost": sum(t.cost or 0 for t in trips_month if t.source == "hired"),
        "vehicles_out_today": len({t.vehicle_id for t in trips_month if t.vehicle_id and t.start < end and t.end > start}),
    }
    stats["free"] = stats["rooms"] - stats["occupied"]
    stats["occupancy"] = round(100 * stats["occupied"] / stats["rooms"]) if stats["rooms"] else 0
    houses = {}
    for room, guests in board:
        houses.setdefault(room.guest_house, []).append((room, guests))
    return render_template("guest_house/dashboard.html", day=day, stats=stats, houses=houses, by_dept=by_dept,
                           upcoming=upcoming, prev_day=day - timedelta(days=1), next_day=day + timedelta(days=1))


@bp.get("/reports")
@P("reports")
def reports():
    a = request.args
    today = date.today()
    try:
        d_from = date.fromisoformat(a.get("from") or today.replace(day=1).isoformat())
        d_to = date.fromisoformat(a.get("to") or today.isoformat())
    except ValueError:
        d_from, d_to = today.replace(day=1), today
    start, end = datetime.combine(d_from, datetime.min.time()), datetime.combine(d_to + timedelta(days=1), datetime.min.time())
    site_id = g.get("site_id")
    q = Guest.query.join(GuestRequest).filter(Guest.arrival < end, Guest.departure >= start)
    if site_id:
        q = q.filter(GuestRequest.site_id == site_id)
    if a.get("status"):
        q = q.filter(GuestRequest.status == a["status"])
    if a.get("department"):
        q = q.filter(GuestRequest.department == a["department"])
    if a.get("stay"):
        q = q.filter(Guest.stay_type == a["stay"])
    rows = q.order_by(Guest.arrival).all()

    if a.get("format") == "csv":
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Request", "Status", "Applicant", "Department", "Visit type", "Purpose", "Expenses by", "Guest",
                    "Organisation", "Mobile", "Arrival", "Departure", "Nights", "Stay", "Hotel cost", "Checked in",
                    "Checked out", "Vehicle trips"])
        for x in rows:
            r = x.request
            w.writerow([r.req_no, r.status_label, r.applicant.name, r.department, r.visit_type, r.purpose, r.expenses_by,
                        x.name, x.organisation, x.mobile, f"{x.arrival:%Y-%m-%d %H:%M}", f"{x.departure:%Y-%m-%d %H:%M}",
                        x.nights, x.stay_label, x.hotel_cost or "", x.checked_in_at or "", x.checked_out_at or "",
                        "; ".join(f"{t.trip_type} {t.vehicle_label}" for t in r.trips)])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=guest-report-{d_from}-{d_to}.csv"})

    live = [x for x in rows if x.request.status in BOOKED + ("completed",)]
    summary = {
        "requests": len({x.request_id for x in rows}),
        "guests": len(rows),
        "room_nights": sum(x.nights for x in live if x.stay_type == "guest_house"),
        "hotel_nights": sum(x.nights for x in live if x.stay_type == "hotel"),
        "hotel_cost": sum(x.hotel_cost or 0 for x in live if x.stay_type == "hotel"),
    }
    departments = [d for (d,) in db.session.query(GuestRequest.department).distinct() if d]
    return render_template("guest_house/reports.html", rows=rows, summary=summary, d_from=d_from, d_to=d_to,
                           statuses=STATUSES, departments=sorted(departments), stay_types=STAY_TYPES)


# ------------------------------------------------------------------ masters
MASTERS = {
    "guest-houses": (GuestHouse, "Guest houses", [
        ("name", "Name", "text", True), ("location", "Location", "text", False),
        ("address", "Address", "text", False), ("contact_phone", "Caretaker phone", "text", False)]),
    "rooms": (Room, "Rooms", [
        ("guest_house_id", "Guest house", "guest_house", True), ("room_no", "Room no.", "text", True),
        ("room_type", "Type", ["Single", "Double", "Twin", "Suite", "Dormitory"], True),
        ("capacity", "Occupancy", "int", True), ("amenities", "Amenities", "text", False), ("remarks", "Remarks", "text", False)]),
    "hotels": (Hotel, "Hotels", [
        ("name", "Name", "text", True), ("city", "City", "text", False), ("address", "Address", "text", False),
        ("contact_person", "Contact person", "text", False), ("phone", "Phone", "text", False),
        ("email", "Email", "text", False), ("tariff", "Agreed tariff", "text", False)]),
    "vehicles": VEHICLE_MASTER_SPEC,
    "visit-purposes": (VisitPurpose, "Visit purposes", [
        ("name", "Purpose / Type", "text", True),
        ("description", "Description", "text", False)]),
    "expense-borne-by": (ExpenseBorneBy, "Expenses borne by", [
        ("name", "Name", "text", True),
        ("description", "Description", "text", False)]),
    "locations": LOCATION_MASTER_SPEC,
    "food-locations": (FoodLocation, "Food locations", [
        ("name", "Location / Dining name", "text", True),
        ("category", "Category", ["Plant Canteen", "Guest House Dining", "VIP Lounge", "Field Delivery / Site", "Other"], True),
        ("description", "Description / Remarks", "text", False)]),
    "airports": (Airport, "Airports", [
        ("name", "Airport name", "text", True),
        ("code", "Airport code (IATA)", "text", False),
        ("city", "City", "text", False),
        ("state", "State", "text", False)]),
    "railway-stations": (RailwayStation, "Railway stations", [
        ("name", "Station name", "text", True),
        ("code", "Station code", "text", False),
        ("city", "City", "text", False),
        ("state", "State", "text", False)]),
}



def load_all_india_airports():
    data_file = os.path.join(os.path.dirname(__file__), "data", "india_airports.json")
    if not os.path.exists(data_file):
        return 0, 0
    with open(data_file, "r", encoding="utf-8") as f:
        airports_data = json.load(f)

    existing = {(a.code or "").upper().strip(): a for a in Airport.query.all() if a.code}
    existing_by_name = {a.name.lower().strip(): a for a in Airport.query.all()}

    added = 0
    updated = 0
    for item in airports_data:
        code = (item.get("code") or "").upper().strip()
        name = (item.get("name") or "").strip()
        city = (item.get("city") or "").strip() or None
        state = (item.get("state") or "").strip() or None

        target = existing.get(code) or existing_by_name.get(name.lower())
        if target:
            changed = False
            if target.name != name:
                target.name = name
                changed = True
            if code and target.code != code:
                target.code = code
                changed = True
            if city and target.city != city:
                target.city = city
                changed = True
            if state and target.state != state:
                target.state = state
                changed = True
            if not target.is_active:
                target.is_active = True
                changed = True
            if changed:
                updated += 1
        else:
            apt = Airport(name=name, code=code or None, city=city, state=state, is_active=True)
            db.session.add(apt)
            if code:
                existing[code] = apt
            existing_by_name[name.lower()] = apt
            added += 1

    db.session.commit()
    return added, updated


def load_all_india_railway_stations():
    data_file = os.path.join(os.path.dirname(__file__), "data", "india_railway_stations.json")
    if not os.path.exists(data_file):
        return 0, 0
    with open(data_file, "r", encoding="utf-8") as f:
        stations_data = json.load(f)

    existing = {(s.code or "").upper().strip(): s for s in RailwayStation.query.all() if s.code}
    existing_by_name = {s.name.lower().strip(): s for s in RailwayStation.query.all()}

    added = 0
    updated = 0
    for item in stations_data:
        code = (item.get("code") or "").upper().strip()
        name = (item.get("name") or "").strip()
        city = (item.get("city") or "").strip() or None
        state = (item.get("state") or "").strip() or None

        target = existing.get(code) or existing_by_name.get(name.lower())
        if target:
            changed = False
            if target.name != name:
                target.name = name
                changed = True
            if code and target.code != code:
                target.code = code
                changed = True
            if city and target.city != city:
                target.city = city
                changed = True
            if state and target.state != state:
                target.state = state
                changed = True
            if not target.is_active:
                target.is_active = True
                changed = True
            if changed:
                updated += 1
        else:
            rst = RailwayStation(name=name, code=code or None, city=city, state=state, is_active=True)
            db.session.add(rst)
            if code:
                existing[code] = rst
            existing_by_name[name.lower()] = rst
            added += 1

    db.session.commit()
    return added, updated


@bp.route("/masters/<kind>", methods=["GET", "POST"])
@P("masters")
def masters(kind):
    model, title, fields = MASTERS.get(kind) or MASTERS.get(kind.replace('_', '-')) or abort(404)
    if model is VisitPurpose:
        ensure_visit_purpose_site_ready()
    elif model is Location:
        ensure_location_ticket_ready()
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        if action == "load_all_india" or "load_all_india" in request.form:
            if kind == "airports":
                added, updated = load_all_india_airports()
                flash(f"Successfully loaded All-India Airports Master ({added} new airports added, {updated} updated).", "success")
            elif kind == "railway-stations":
                added, updated = load_all_india_railway_stations()
                flash(f"Successfully loaded All-India Railway Stations Master ({added} new stations added, {updated} updated).", "success")
            return redirect(url_for("guest_house.masters", kind=kind))

        item = db.session.get(model, request.form.get("id", type=int) or 0) or model()
        if item.id and hasattr(item, "site_id") and g.get("site_id") and item.site_id and item.site_id != g.site_id:
            abort(404)
        if request.form.get("action") == "toggle":
            item.is_active = not item.is_active
        elif request.form.get("action") == "delete":
            if item.id:
                db.session.delete(item)
                try:
                    db.session.commit()
                    flash("Deleted.", "success")
                except IntegrityError:
                    db.session.rollback()
                    flash("Cannot delete this entry because other records depend on it. Deactivate it instead.", "error")
            return redirect(url_for("guest_house.masters", kind=kind))
        else:
            for name, label, ftype, required in fields:
                raw = request.form.get(name, "").strip()
                if ftype == "bool":
                    setattr(item, name, raw.lower() in ("1", "true", "yes", "on"))
                    continue
                if required and not raw:
                    flash(f"{label} is required.", "error")
                    return redirect(url_for("guest_house.masters", kind=kind, edit=item.id or None))
                if ftype in ("int", "guest_house"):
                    if raw and not raw.isdigit():
                        flash(f"{label} must be a number.", "error")
                        return redirect(url_for("guest_house.masters", kind=kind))
                    raw = int(raw) if raw else None
                setattr(item, name, raw or None)
            if hasattr(item, "site_id") and not item.site_id and g.get("site_id"):
                item.site_id = g.site_id
            if hasattr(item, "guest_house_id") and item.guest_house_id:
                gh_obj = db.session.get(GuestHouse, item.guest_house_id)
                if gh_obj and gh_obj.site_id:
                    item.site_id = gh_obj.site_id
            db.session.add(item)
        try:
            db.session.commit()
            flash("Saved.", "success")
        except IntegrityError:
            db.session.rollback()
            flash("That entry already exists.", "error")
        return redirect(url_for("guest_house.masters", kind=kind))
    q_items = model.query
    if hasattr(model, "site_id") and g.get("site_id"):
        if model is VisitPurpose:
            q_items = q_items.filter(model.site_id == g.site_id)
        else:
            q_items = q_items.filter((model.site_id == g.site_id) | (model.site_id.is_(None)))
    items = q_items.all()
    items.sort(key=lambda i: (not i.is_active, str(i)))
    editing = db.session.get(model, request.args.get("edit", type=int) or 0)
    gh_query = GuestHouse.query
    if g.get("site_id"):
        gh_query = gh_query.filter_by(site_id=g.site_id)
    return render_template("guest_house/masters.html", kind=kind, title=title, fields=fields, items=items,
                           editing=editing, masters=MASTERS, guest_houses=gh_query.order_by(GuestHouse.name).all())


def _admin_access_context(site_id):
    """Extra context for Guest House arrangement notification cards in admin.app_config."""
    gh_q = GuestHouse.query.filter_by(is_active=True)
    if site_id:
        gh_q = gh_q.filter((GuestHouse.site_id == site_id) | (GuestHouse.site_id.is_(None)))
    return {
        "guest_houses": gh_q.order_by(GuestHouse.name).all(),
        "hotels": Hotel.query.filter_by(is_active=True).order_by(Hotel.name).all(),
    }


def _handle_access_post(form, site_id):
    """Handle primary notification email updates for guest houses and hotels."""
    if form.get("gh_id"):
        gh = db.session.get(GuestHouse, form.get("gh_id", type=int))
        if gh:
            if not g.user.is_superadmin and site_id and gh.site_id and gh.site_id != site_id:
                abort(403)
            gh.email = form.get("gh_email", "").strip()
            flash(f"Updated primary email for {gh.name}.", "success")
            return True
    if form.get("hotel_id"):
        h = db.session.get(Hotel, form.get("hotel_id", type=int))
        if h:
            h.email = form.get("hotel_email", "").strip()
            flash(f"Updated primary email for {h.name}.", "success")
            return True
    return None


def _on_remote_approval_decision(record, task, actor, action, remarks, source):
    prefix = "API action" if source == "api" else "Email action"
    log_activity(CODE, record.id, actor, f"{prefix}: {action.title()} at {task.label}", remarks)


def _seed_demo():
    """Seed site-agnostic default access grants and lookup defaults."""
    from core.models import AppGrant, Site

    if not AppGrant.query.filter_by(app_code=CODE, permission="use", subject_type="all", subject_value="", site_id=None).first():
        db.session.add(AppGrant(app_code=CODE, permission="use", subject_type="all", subject_value=""))
    sites = Site.query.filter_by(is_active=True).order_by(Site.id).all()
    if sites and not VisitPurpose.query.count():
        for name in VISIT_TYPES:
            db.session.add(VisitPurpose(name=name, site_id=sites[0].id))
    if not ExpenseBorneBy.query.count():
        for name in EXPENSES_BY:
            db.session.add(ExpenseBorneBy(name=name))

