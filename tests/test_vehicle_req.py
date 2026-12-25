"""End-to-end tests for Vehicle Requisition: Jaigarh scope, shared org chart, shared masters,
cross-module person & vehicle conflict guards, Admin Head email confirmation, and Ticket download.
"""
from datetime import datetime, timedelta

import pytest

from app import create_app
from core.db import db
from tests.demo_seed import seed
from core.models import AppGrant, Employee, Site
from modules.guest_house.models import Location, Room, Vehicle
from modules.vehicle_req.models import VehicleRequest


@pytest.fixture()
def app(tmp_path):
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'vr_test.db'}",
        "CSRF_ENABLED": False,
        "TESTING": True,
        "SERVER_NAME": "localhost",
    })
    with app.app_context():
        db.create_all()
        seed()
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        db.session.add(Location(site_id=jgd.id, point_name="SS1 Gate", city="Jaigarh", location_type="Domestic"))
        db.session.add(Location(site_id=jgd.id, point_name="Ratnagiri Railway Station", city="Ratnagiri", location_type="Outstation"))
        db.session.add(Employee(
            employee_id="DHR100", name="Dharamtar Emp", designation="Officer", department="Marine Operations",
            email="dhr100@example.com", site_id=dhr.id, source="manual", status="Active",
        ))
        db.session.commit()
        yield app


def as_user(client, emp_id):
    with client.session_transaction() as s:
        s.clear()
        s["emp_id"] = emp_id
    return client


def _vr_payload(days_ahead=3, **extra):
    d = (datetime.now() + timedelta(days=days_ahead)).date()
    data = {
        "request_type": "Official",
        "required_on": d.strftime("%Y-%m-%d"),
        "contact_no": "9876543210",
        "purpose": "Port inspection duty",
        "travel_date": d.strftime("%Y-%m-%d"),
        "reporting_time": "09:00",
        "pickup_location": "SS1 Gate (Jaigarh)",
        "destination": "Ratnagiri Railway Station (Ratnagiri)",
        "return_required": "0",
        "passenger_count": "2",
        "passenger_names": "Vikas More, Sneha Joshi",
        "cost_center": "CC-5110",
    }
    data.update(extra)
    return data


def test_jaigarh_and_dharamtar_visibility_and_shared_masters(app):
    # Another port (e.g. JNPA 5120) does not see Vehicle Requisition and cannot open it
    with app.app_context():
        jnpa = Site(code="5120", name="JSW JNPA", is_active=True)
        db.session.add(jnpa)
        db.session.flush()
        db.session.add(Employee(
            employee_id="JNPA100", name="JNPA Emp", designation="Officer", department="Marine Operations",
            email="jnpa100@example.com", site_id=jnpa.id, source="manual", status="Active",
        ))
        db.session.commit()

    c_jnpa = as_user(app.test_client(), "JNPA100")
    assert "Vehicle Requisition" not in c_jnpa.get("/").get_data(as_text=True)
    assert c_jnpa.get("/apps/vehicle_req/new", follow_redirects=False).status_code == 302

    # Dharamtar (5130) user sees Vehicle Requisition and can open the form
    c_dhr = as_user(app.test_client(), "DHR100")
    assert "Vehicle Requisition" in c_dhr.get("/").get_data(as_text=True)
    dhr_html = c_dhr.get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "JSW Dharamtar" in dhr_html

    # Jaigarh (5110) user sees Vehicle Requisition and shared Location master options
    c_jgd = as_user(app.test_client(), "1007")
    assert "Vehicle Requisition" in c_jgd.get("/").get_data(as_text=True)
    form_html = c_jgd.get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "SS1 Gate (Jaigarh)" in form_html
    assert "Ratnagiri Railway Station (Ratnagiri)" in form_html


def test_official_and_personal_keep_guest_house_org_chart_and_emails_and_ticket(app, monkeypatch):
    sent_emails = []

    def fake_send_mail(recipients, subject, plain_body="", html_body=None, sender=None, cc=None, attachments=None):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        cc_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (cc or [])]
        sent_emails.append({"recipients": rec_emails, "cc": cc_emails, "subject": subject, "plain": plain_body or "", "html": html_body or ""})
        return True

    import core.approvals as core_approvals
    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views
    monkeypatch.setattr(core_approvals, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    # 1. Official Request follows same Guest Requisition Org Chart (1006 -> 1005 -> 1003)
    c = app.test_client()
    r = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(), follow_redirects=False)
    assert r.status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr is not None and vr.req_no.startswith("VR-")
    assert vr.status == "pending"
    req_ack_mails = [m for m in sent_emails if f"Vehicle Requisition {vr.req_no} submitted" in m["subject"]]
    assert req_ack_mails and vr.applicant.email.lower() in req_ack_mails[0]["recipients"]

    # Approver candidate (1006) can open the request view; unrelated employee (1009) gets 403
    assert as_user(c, "1006").get(f"/apps/vehicle_req/requests/{vr.id}").status_code == 200
    assert as_user(c, "1009").get(f"/apps/vehicle_req/requests/{vr.id}").status_code == 403

    for emp_id in ("1006", "1005", "1003"):
        res = as_user(c, emp_id).post(f"/apps/vehicle_req/requests/{vr.id}/decide", data={"action": "approve"})
        assert res.status_code == 302

    vr = db.session.get(VehicleRequest, vr.id)
    assert vr.status == "approved"
    desk_mails = [m for m in sent_emails if "waiting for allocation in Admin Desk" in m["subject"]]
    assert desk_mails
    assert "Waiting for allocation in Admin Desk" in desk_mails[0]["plain"]
    assert "Port inspection duty" in desk_mails[0]["plain"]
    assert f"/apps/vehicle_req/requests/{vr.id}/arrange" in desk_mails[0]["plain"]
    assert f"/apps/vehicle_req/requests/{vr.id}/arrange" in desk_mails[0]["html"]
    assert "Allocate Vehicle" in desk_mails[0]["html"]

    # 2. Desk allocates vehicle from shared Vehicle Master -> Admin Head confirms -> emails Employee, Admin, Security & Vendor
    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()
    sent_emails.clear()
    res_arr = as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company",
        "vehicle_id": str(v1.id),
        "vendor_name": "Company Fleet",
        "vendor_email": "vendor.fleet@example.com",
        "duty_slip_no": "DS-2026-001",
        "vehicle_reporting_time": "08:45",
        "cost_center": "CC-5110-OPS",
    })
    assert res_arr.status_code == 302
    vr = db.session.get(VehicleRequest, vr.id)
    assert vr.status == "arranged_pending"
    assert any("Vehicle Allocation Approval" in m["subject"] for m in sent_emails)

    sent_emails.clear()
    res_conf = as_user(c, "1003").post(f"/apps/vehicle_req/requests/{vr.id}/arrangement-decide", data={"action": "approve"})
    assert res_conf.status_code == 302
    vr = db.session.get(VehicleRequest, vr.id)
    assert vr.status == "arranged"

    conf_emails = [m for m in sent_emails if "Vehicle Confirmed" in m["subject"]]
    assert len(conf_emails) == 1
    assert "vikas@example.com" in conf_emails[0]["recipients"]       # Requestor in To
    all_conf_cc = set(conf_emails[0]["cc"])
    assert "neha@example.com" in all_conf_cc                         # Admin desk (1004) in CC
    assert "rohan@example.com" in all_conf_cc                        # Admin (1003) in CC
    assert "kavita@example.com" in all_conf_cc                       # Security team (1002) in CC
    assert "vendor.fleet@example.com" in all_conf_cc                 # Vehicle vendor in CC

    # 3. Download Ticket contains request details, duty slip, vehicle, and approval timeline
    t_resp = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr.id}/ticket?download=1")
    assert t_resp.status_code == 200
    assert "attachment;" in t_resp.headers["Content-Disposition"]
    t_html = t_resp.get_data(as_text=True)
    assert vr.req_no in t_html
    assert "MH08AB1234" in t_html
    assert "DS-2026-001" in t_html
    assert "Rohan Desai" in t_html  # Admin Head from shared Guest Requisition org chart

    # 4. Personal request skips org chart approval (goes directly to Admin Desk) & enforces declaration
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Single Trip", "amount": "700"}).status_code == 302
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Round Trip", "amount": "1400"}).status_code == 302
    bad_pers = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=6, request_type="Personal", trip_kind="Round Trip",
        return_time="18:00",
    ))
    assert bad_pers.status_code == 200
    assert "Personal Use Tariff Declaration" in bad_pers.get_data(as_text=True)

    sent_emails.clear()
    ok_pers = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=6, request_type="Personal", trip_kind="Round Trip",
        return_time="18:00", declaration_accepted="1",
    ), follow_redirects=False)
    assert ok_pers.status_code == 302
    vr_pers = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_pers.personal_charge == 1400
    assert vr_pers.cost_account == "Employee Account"
    assert vr_pers.destination == "Ratnagiri Railway Station (Ratnagiri)"
    assert vr_pers.status == "approved"  # goes directly to Admin Desk, skipping approval org chart
    assert any("waiting for allocation in Admin Desk" in m["subject"] for m in sent_emails)
    pers_ack_mails = [m for m in sent_emails if f"Vehicle Requisition {vr_pers.req_no} submitted" in m["subject"]]
    assert pers_ack_mails and vr_pers.applicant.email.lower() in pers_ack_mails[0]["recipients"]


def test_cross_module_person_and_vehicle_conflicts(app):
    """Person booking in Guest House blocks Vehicle Req; occupied vehicle blocks in both directions."""
    from tests.test_guest_house import arrange_form, decide, dt, latest, submit

    c = app.test_client()
    # 1. Person Conflict: 1007 submits Guest Requisition needing vehicle on days +4..+6
    submit(as_user(c, "1007"), guests=1, start=4, end=6, need_guest_house="1", need_hotel="0", need_vehicle="1")
    gr = latest()

    # Same employee 1007 tries to submit Vehicle Requisition on overlapping day +5 -> blocked!
    res_block = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(days_ahead=5))
    assert res_block.status_code == 200
    assert gr.req_no in res_block.get_data(as_text=True)

    # 2. Approve and allocate MH08AB1234 in Guest Requisition for days +4..+6
    for appr in ("1006", "1005", "1003"):
        decide(as_user(c, appr), gr.id)
    room_101 = Room.query.filter_by(room_no="101").one()
    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()
    v2 = Vehicle.query.filter_by(reg_no="MH08CD5678").one()
    arr_data = arrange_form(gr, [room_101], trips=[{
        "t_type": "Pickup", "t_pickup": "SS1", "t_drop": "GH",
        "t_start": dt(4, 8), "t_end": dt(6, 12), "t_source": "company", "t_vehicle": str(v1.id),
    }])
    assert as_user(c, "1004").post(f"/apps/guest_house/requests/{gr.id}/arrange", data=arr_data).status_code == 302

    # Different employee 1009 submits Vehicle Requisition on overlapping day +4
    assert as_user(c, "1009").post("/apps/vehicle_req/new", data=_vr_payload(days_ahead=4)).status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    for appr in ("1008", "1003"):
        as_user(c, appr).post(f"/apps/vehicle_req/requests/{vr.id}/decide", data={"action": "approve"})

    # Desk tries to allocate v1 (MH08AB1234, occupied in Guest Requisition) to VR -> blocked!
    res_v_clash = as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company",
        "vehicle_id": str(v1.id),
        "duty_slip_no": "DS-CLASH",
    })
    assert res_v_clash.status_code == 200
    assert gr.req_no in res_v_clash.get_data(as_text=True)

    # Allocate free vehicle v2 (MH08CD5678) to VR -> succeeds!
    d4 = (datetime.now() + timedelta(days=4)).date()
    assert as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company",
        "vehicle_id": str(v2.id),
        "duty_slip_no": "DS-OK",
        "allocation_start": f"{d4:%Y-%m-%d}T09:00",
        "allocation_end": f"{d4:%Y-%m-%d}T13:00",
    }).status_code == 302

    # Reverse check: Guest Requisition Desk tries to allocate v2 (occupied in VR) for same slot -> blocked!
    submit(as_user(c, "1005"), guests=1, start=4, end=5, need_guest_house="1", need_hotel="0", need_vehicle="1")
    gr2 = latest()
    decide(as_user(c, "1003"), gr2.id)
    room_102 = Room.query.filter_by(room_no="102").one()
    arr2 = arrange_form(gr2, [room_102], trips=[{
        "t_type": "Pickup", "t_pickup": "SS1", "t_drop": "GH",
        "t_start": f"{d4:%Y-%m-%d}T10:00", "t_end": f"{d4:%Y-%m-%d}T12:00",
        "t_source": "company", "t_vehicle": str(v2.id),
    }])
    res_gh_clash = as_user(c, "1004").post(f"/apps/guest_house/requests/{gr2.id}/arrange", data=arr2)
    assert res_gh_clash.status_code == 200
    assert vr.req_no in res_gh_clash.get_data(as_text=True)


def test_vehicle_req_pages_and_admin_config_render(app):
    """Dashboard, my-requests, approvals, desk, reports, and shared org chart admin config render cleanly."""
    c = app.test_client()
    as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload())
    for path in (
        "/apps/vehicle_req/dashboard",
        "/apps/vehicle_req/my-requests",
        "/apps/vehicle_req/approvals",
    ):
        assert as_user(c, "1007").get(path).status_code == 200
    user_dash_html = as_user(c, "1007").get("/apps/vehicle_req/dashboard").get_data(as_text=True)
    assert "Recent Requests" in user_dash_html
    assert "Shared Vehicle Availability" not in user_dash_html
    assert "Awaiting vehicle allocation" in user_dash_html
    desk_only_dash_html = as_user(c, "1004").get("/apps/vehicle_req/dashboard").get_data(as_text=True)
    assert "Shared Vehicle Availability" not in desk_only_dash_html

    # Create an approved request by 1007 -> admin sees all awaiting allocation, non-admin 1004 sees only their own (0)
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Single Trip", "amount": "700"}).status_code == 302
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=6, request_type="Personal", trip_kind="Single Trip", declaration_accepted="1",
    ), follow_redirects=False).status_code == 302
    import re
    def _awaiting_count(html_str):
        m = re.search(r"Awaiting vehicle allocation</div><div class=\"v\">(\d+)</div>", html_str)
        return int(m.group(1)) if m else -1
    assert _awaiting_count(as_user(c, "1004").get("/apps/vehicle_req/dashboard").get_data(as_text=True)) == 0
    assert _awaiting_count(as_user(c, "1007").get("/apps/vehicle_req/dashboard").get_data(as_text=True)) >= 1
    assert _awaiting_count(as_user(c, "1003").get("/apps/vehicle_req/dashboard").get_data(as_text=True)) >= 1

    for path in (
        "/apps/vehicle_req/dashboard",
        "/apps/vehicle_req/desk",
        "/apps/vehicle_req/masters",
        "/apps/vehicle_req/masters/vehicles",
        "/apps/vehicle_req/masters/locations",
        "/apps/vehicle_req/reports",
        "/apps/vehicle_req/reports?format=csv",
        "/admin/apps/vehicle_req?tab=approvals",
    ):
        assert as_user(c, "1003").get(path).status_code in (200, 302)
    dash_html = as_user(c, "1003").get("/apps/vehicle_req/dashboard").get_data(as_text=True)
    assert "Shared Vehicle Availability" in dash_html
    assert "Recent Requests" in dash_html
    cfg_html = as_user(c, "1003").get("/admin/apps/vehicle_req?tab=approvals").get_data(as_text=True)
    assert "Guest Requisition Form" in cfg_html

    # Adding a Pickup/Drop location, Vehicle, or Purpose type in vehicle_req/masters updates masters cleanly
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/locations", data={
        "point_name": "Jaigarh Jetty", "city": "Jaigarh", "state": "Maharashtra", "location_type": "Domestic",
    }).status_code == 302
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/vehicles", data={
        "reg_no": "MH08ZZ9999", "model": "Bolero", "vehicle_type": "SUV", "seats": "7", "ownership": "Company",
    }).status_code == 302
    # Purpose types master is removed from Vehicle Requisition; Purpose of Travel is a direct text input
    assert as_user(c, "1004").get("/apps/vehicle_req/masters/purposes").status_code == 404
    new_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Jaigarh Jetty" in new_html
    assert 'placeholder="Enter purpose of travel"' in new_html
    assert "MH08ZZ9999" in as_user(c, "1004").get("/apps/guest_house/masters/vehicles").get_data(as_text=True)


def test_org_chart_admin_head_receives_email_without_explicit_grant(app, monkeypatch):
    """Admin Head resolved from org chart node (no explicit adminhead AppGrant) gets allocation email and can approve."""
    from core.models import ApprovalNode

    sent_emails = []

    def fake_send_mail(recipients, subject, plain_body="", html_body=None, sender=None, cc=None, attachments=None):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        sent_emails.append({"recipients": rec_emails, "subject": subject})
        return True

    import core.approvals as core_approvals
    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views
    monkeypatch.setattr(core_approvals, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    with app.app_context():
        # Remove explicit adminhead grants on vehicle_req so only the org chart Admin Head node identifies 1003
        AppGrant.query.filter_by(app_code="vehicle_req", permission="adminhead").delete()
        AppGrant.query.filter_by(app_code="vehicle_req", permission="admin").delete()
        db.session.commit()
        assert any(n for n in ApprovalNode.query.filter_by(app_code="guest_house").all() if "admin head" in n.label.lower())

    c = app.test_client()
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(days_ahead=7)).status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    for emp_id in ("1006", "1005", "1003"):
        as_user(c, emp_id).post(f"/apps/vehicle_req/requests/{vr.id}/decide", data={"action": "approve"})

    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()
    sent_emails.clear()
    res = as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company",
        "vehicle_id": str(v1.id),
        "duty_slip_no": "DS-ORG-AH",
    })
    assert res.status_code == 302
    ah_mails = [m for m in sent_emails if "Vehicle Allocation Approval" in m["subject"]]
    assert ah_mails and "rohan@example.com" in ah_mails[0]["recipients"]
    assert as_user(c, "1003").post(
        f"/apps/vehicle_req/requests/{vr.id}/arrangement-decide", data={"action": "approve"}
    ).status_code == 302
    assert db.session.get(VehicleRequest, vr.id).status == "arranged"


def test_superadmin_site_module_checkboxes_and_per_site_purposes(app):
    """Super admin can enable/disable guest_house & vehicle_req per site via /admin/sites, and purposes stay separate per site."""
    c = app.test_client()
    with app.app_context():
        jnpa = Site(code="5120", name="JSW JNPA", is_active=True)
        dhr = Site.query.filter_by(code="5130").one()
        jgd = Site.query.filter_by(code="5110").one()
        db.session.add(jnpa)
        db.session.flush()
        db.session.add(Employee(
            employee_id="JNPA200", name="JNPA User", designation="Officer", department="Marine Operations",
            email="jnpa200@example.com", site_id=jnpa.id, source="manual", status="Active",
        ))
        db.session.commit()
        jnpa_id, dhr_id, jgd_id = jnpa.id, dhr.id, jgd.id

    # Initially JNPA sees Guest Requisition (default enabled) but NOT Vehicle Requisition
    jnpa_home = as_user(app.test_client(), "JNPA200").get("/").get_data(as_text=True)
    assert "Guest Requisition Form" in jnpa_home
    assert "Vehicle Requisition" not in jnpa_home

    # Super Admin enables BOTH Guest Requisition & Vehicle Requisition for JNPA via checkbox, and disables Vehicle Req for Dharamtar
    c_admin = as_user(app.test_client(), "admin")
    assert c_admin.post("/admin/sites", data={
        "action": "save_modules", "site_id": str(jnpa_id), "enabled_apps": ["guest_house", "vehicle_req"],
    }).status_code == 302
    assert c_admin.post("/admin/sites", data={
        "action": "save_modules", "site_id": str(dhr_id), "enabled_apps": ["guest_house"],
    }).status_code == 302

    # JNPA user now sees BOTH modules and can open Vehicle Requisition!
    jnpa_home_after = as_user(app.test_client(), "JNPA200").get("/").get_data(as_text=True)
    assert "Guest Requisition Form" in jnpa_home_after
    assert "Vehicle Requisition" in jnpa_home_after
    assert as_user(app.test_client(), "JNPA200").get("/apps/vehicle_req/new").status_code == 200

    # Dharamtar user now has Vehicle Requisition hidden & blocked
    dhr_home = as_user(app.test_client(), "DHR100").get("/").get_data(as_text=True)
    assert "Vehicle Requisition" not in dhr_home
    assert as_user(app.test_client(), "DHR100").get("/apps/vehicle_req/new", follow_redirects=False).status_code == 302

    # Guest Requisition Visit Purposes stay isolated per site, while Vehicle Requisition Purpose is free text
    assert c_admin.post(f"/switch-site/{jnpa_id}").status_code == 302
    assert c_admin.post("/apps/guest_house/masters/visit-purposes", data={"name": "JNPA Customs Audit", "description": "JNPA only"}).status_code == 302

    jnpa_gh = as_user(app.test_client(), "JNPA200").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "JNPA Customs Audit" in jnpa_gh

    jgd_gh = as_user(app.test_client(), "1007").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "JNPA Customs Audit" not in jgd_gh

    # Also disabling Guest Requisition for JNPA hides & blocks Guest Requisition for JNPA
    assert c_admin.post("/admin/sites", data={
        "action": "save_modules", "site_id": str(jnpa_id), "enabled_apps": ["vehicle_req"],
    }).status_code == 302
    jnpa_home_gh_off = as_user(app.test_client(), "JNPA200").get("/").get_data(as_text=True)
    assert "Guest Requisition Form" not in jnpa_home_gh_off
    assert as_user(app.test_client(), "JNPA200").get("/apps/guest_house/requests/new", follow_redirects=False).status_code == 302


def test_personal_self_and_family_without_purpose_or_tariff_dropdown(app):
    """Personal travel supports Self/Family, omits purpose requirement, and removes journey tariff dropdown."""
    c = app.test_client()
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Single Trip", "amount": "700"}).status_code == 302
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Round Trip", "amount": "1400"}).status_code == 302

    form_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Cost Responsibility (Official Duty)" not in form_html
    assert '<select id="personal_trip_kind"' not in form_html
    assert 'id="personal_tariff_display"' in form_html
    assert "Single Trip (Pickup or Drop only) - Rs. 700/-" in form_html
    assert 'name="trip_kind"' in form_html
    assert "Round Trip (Same Date)" in form_html
    assert '<label for="trip_return">Pickup &amp; Drop</label>' in form_html
    assert 'name="return_date"' in form_html
    assert 'name="return_time"' in form_html
    assert 'name="return_pickup_location"' in form_html
    assert 'name="return_destination"' in form_html
    assert 'syncReturnDropFromPickup' in form_html
    assert 'name="transit_details"' in form_html
    assert 'name="return_transit_details"' in form_html
    assert 'name="personal_for"' in form_html
    assert "Someone Else" in form_html
    assert "sessionStorage.getItem(VR_REQ_TYPE_KEY)" in form_html
    assert "Family Member Name" not in form_html
    assert 'name="family_member_name"' in form_html
    assert 'name="family_contact_no"' in form_html

    # Official still requires purpose
    bad_off = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=3, request_type="Official", purpose="",
    ))
    assert bad_off.status_code == 200
    assert "Purpose of Travel is required." in bad_off.get_data(as_text=True)

    # Personal -> Self + Single Trip succeeds WITHOUT purpose and charges Rs. 700
    self_payload = _vr_payload(
        days_ahead=3, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", declaration_accepted="1",
    )
    self_payload.pop("purpose", None)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=self_payload, follow_redirects=False).status_code == 302
    vr_self = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_self.request_type == "Personal"
    assert vr_self.personal_for == "Self"
    assert vr_self.trip_kind == "Single Trip"
    assert vr_self.return_required is False
    assert vr_self.personal_trip_kind == "Single Trip"
    assert vr_self.personal_charge == 700
    view_self = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_self.id}").get_data(as_text=True)
    assert "Purpose of Travel" not in view_self
    assert "Personal · Self" in view_self

    # Personal -> Round Trip (same date) using Round Trip Destinations master: pickup comes from location master, drop comes from RT master
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/round-trip-destinations", data={
        "name": "Chiplun",
    }).status_code == 302
    rt_payload = _vr_payload(
        days_ahead=4, request_type="Personal", personal_for="Self",
        trip_kind="Round Trip", return_time="18:30",
        pickup_location="SS1 Gate (Jaigarh)", destination="Ignored",
        transit_details="Ignored", return_transit_details="Ignored",
        declaration_accepted="1",
    )
    rt_payload.pop("purpose", None)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=rt_payload, follow_redirects=False).status_code == 302
    vr_rt = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_rt.trip_kind == "Round Trip"
    assert vr_rt.status == "approved"
    assert vr_rt.pickup_location == "SS1 Gate (Jaigarh)"
    assert vr_rt.destination == "Chiplun"
    assert vr_rt.return_pickup_location == "Chiplun"
    assert vr_rt.return_destination == "SS1 Gate (Jaigarh)"
    assert vr_rt.transit_details is None
    assert vr_rt.return_transit_details is None
    assert vr_rt.return_required is True
    assert vr_rt.return_at.date() == vr_rt.travel_date
    assert vr_rt.return_at.strftime("%H:%M") == "18:30"
    assert vr_rt.personal_charge == 1400

    # Personal cannot use Emergency override (<24h rejected)
    urgent_dt = datetime.now() + timedelta(hours=2)
    urgent_pers = _vr_payload(
        request_type="Personal", personal_for="Self", trip_kind="Single Trip",
        travel_date=urgent_dt.strftime("%Y-%m-%d"), reporting_time=urgent_dt.strftime("%H:%M"),
        is_emergency="1", emergency_reason="Urgent", declaration_accepted="1",
    )
    urgent_pers.pop("purpose", None)
    bad_urg = as_user(c, "1007").post("/apps/vehicle_req/new", data=urgent_pers)
    assert bad_urg.status_code == 200
    assert "emergency override is not available for Personal use" in bad_urg.get_data(as_text=True)

    # Personal -> Someone Else & Return (different date): requires name & contact no., return fields, and transit/remarks details
    same_date = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")
    diff_date = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
    fam_missing = _vr_payload(
        days_ahead=5, request_type="Personal", personal_for="Someone Else",
        trip_kind="Return", return_date=same_date, return_time="18:00",
        declaration_accepted="1",
    )
    fam_missing.pop("purpose", None)
    bad_fam = as_user(c, "1007").post("/apps/vehicle_req/new", data=fam_missing)
    assert bad_fam.status_code == 200
    bad_html = bad_fam.get_data(as_text=True)
    assert "Name is required." in bad_html
    assert "Contact number is required." in bad_html
    assert "Return Date must be a different future date" in bad_html
    assert "Return Pickup Location and Return Drop Location are required" in bad_html
    assert "Bus / Train / Car / Flight Details / Remarks (if any) is required for Pickup &amp; Drop." in bad_html
    assert "Return Bus / Train / Car / Flight Details / Remarks (if any) is required for Pickup &amp; Drop." in bad_html

    # Personal -> Someone Else & Return succeeds with name/contact, return pickup/drop & transit details (Rs. 1400)
    fam_ok = dict(
        fam_missing,
        family_member_name="Asha More",
        family_contact_no="9876543210",
        return_date=diff_date,
        return_pickup_location="Ratnagiri Railway Station",
        return_destination="JSW Jaigarh Port",
        transit_details="Train 10111 Konkan Kanya Exp",
        return_transit_details="Train 10112 Konkan Kanya Exp",
    )
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=fam_ok, follow_redirects=False).status_code == 302
    vr_fam = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_fam.status == "approved"
    assert vr_fam.personal_for == "Someone Else"
    assert vr_fam.trip_kind == "Return"
    assert vr_fam.return_at.strftime("%Y-%m-%d") == diff_date
    assert vr_fam.family_member_name == "Asha More"
    assert vr_fam.family_contact_no == "9876543210"
    assert vr_fam.personal_trip_kind == "Return"
    assert vr_fam.personal_charge == 1400
    assert vr_fam.transit_details == "Train 10111 Konkan Kanya Exp"
    assert vr_fam.return_transit_details == "Train 10112 Konkan Kanya Exp"
    assert vr_fam.return_pickup_location == "Ratnagiri Railway Station"
    assert vr_fam.return_destination == "JSW Jaigarh Port"

    view_fam = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_fam.id}").get_data(as_text=True)
    assert "Asha More" in view_fam
    assert "9876543210" in view_fam
    assert "Ratnagiri Railway Station" in view_fam
    assert "Train 10111 Konkan Kanya Exp" in view_fam
    assert "Train 10112 Konkan Kanya Exp" in view_fam
    assert "Purpose of Travel" not in view_fam
    fam_ticket = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_fam.id}/ticket").get_data(as_text=True)
    assert "Emergency requests are accommodated" not in fam_ticket
    ticket_fam = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_fam.id}/ticket").get_data(as_text=True)
    assert "Asha More" in ticket_fam
    assert "9876543210" in ticket_fam
    assert "Ratnagiri Railway Station" in ticket_fam
    assert "Purpose of Travel" not in ticket_fam


def test_location_ticket_required_compulsory_for_official_and_personal(app, tmp_path):
    """Pickup/Drop locations with ticket_required=True enforce compulsory ticket upload for Official & Personal."""
    import io
    from modules.guest_house.models import Location

    app.config["INSTANCE_PATH"] = str(tmp_path / "inst")
    c = app.test_client()

    # Master page exposes Ticket Required ONLY in vehicle_req, NOT in guest_house
    assert "Ticket Required" in as_user(c, "1004").get("/apps/vehicle_req/masters/locations").get_data(as_text=True)
    assert "Ticket Required" not in as_user(c, "1004").get("/apps/guest_house/masters/locations").get_data(as_text=True)

    # Admin adds an airport location with ticket_required = Yes ("1")
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/locations", data={
        "point_name": "Goa Mopa Airport",
        "city": "Goa",
        "state": "Goa",
        "location_type": "Outstation",
        "ticket_required": "1",
    }).status_code == 302
    mopa = Location.query.filter_by(point_name="Goa Mopa Airport").one()
    assert mopa.ticket_required is True

    # Form JSON exposes ticket_required: true for Goa Mopa Airport
    form_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Goa Mopa Airport (Goa)" in form_html
    assert '"ticket_required": true' in form_html or "ticket_required: true" in form_html

    # Official request to Goa Mopa Airport without choosing Yes/No is rejected
    bad_off_unset = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=4, request_type="Official", destination="Goa Mopa Airport (Goa)",
    ))
    assert bad_off_unset.status_code == 200
    assert "Please select Yes or No for Travel Ticket." in bad_off_unset.get_data(as_text=True)

    # Official request with has_ticket='1' (Yes) WITHOUT uploading ticket is rejected
    bad_off_yes_no_file = as_user(c, "1007").post("/apps/vehicle_req/new", data={
        **_vr_payload(days_ahead=4, request_type="Official", destination="Goa Mopa Airport (Goa)"),
        "has_ticket": "1",
    })
    assert bad_off_yes_no_file.status_code == 200
    assert "Please upload the travel ticket." in bad_off_yes_no_file.get_data(as_text=True)

    # Official request with has_ticket='1' WITH uploaded ticket succeeds & file is downloadable
    ok_off = as_user(c, "1007").post("/apps/vehicle_req/new", data={
        **_vr_payload(days_ahead=4, request_type="Official", destination="Goa Mopa Airport (Goa)"),
        "has_ticket": "1",
        "ticket_file": (io.BytesIO(b"%PDF-1.4 dummy ticket"), "flight_ticket.pdf"),
    }, content_type="multipart/form-data", follow_redirects=False)
    assert ok_off.status_code == 302
    vr_off = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_off.has_ticket is True
    assert vr_off.ticket_file and vr_off.ticket_file.endswith("flight_ticket.pdf")
    dl = as_user(c, "1007").get(f"/apps/vehicle_req/uploaded-tickets/{vr_off.ticket_file}")
    assert dl.status_code == 200
    assert b"%PDF-1.4 dummy ticket" in dl.data
    assert "flight_ticket.pdf" in as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_off.id}").get_data(as_text=True)

    # Personal has its own separate Pickup & Drop locations master; add Goa Mopa Airport to personal-locations too
    from modules.vehicle_req.models import PersonalLocation
    assert "Personal Pickup &amp; drop locations" in as_user(c, "1004").get("/apps/vehicle_req/masters/personal-locations").get_data(as_text=True)
    # Submitting Personal with Goa Mopa Airport before adding to personal-locations does NOT require ticket
    no_pers_loc_res = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=7, request_type="Personal", personal_for="Self",
        trip_kind="Return", return_date=(datetime.now() + timedelta(days=9)).strftime("%Y-%m-%d"),
        return_time="19:00", return_pickup_location="Goa Mopa Airport",
        return_destination="JSW Jaigarh Port",
        transit_details="Flight 6E-101", return_transit_details="Flight 6E-102",
        declaration_accepted="1",
    ), follow_redirects=False)
    assert no_pers_loc_res.status_code == 302

    # Admin adds Personal location with ticket_required = Yes ("1")
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/personal-locations", data={
        "point_name": "Ratnagiri Personal Drop",
        "city": "Ratnagiri",
        "location_type": "Outstation",
        "ticket_required": "1",
    }, follow_redirects=False).status_code == 302
    assert PersonalLocation.query.filter_by(point_name="Ratnagiri Personal Drop").one().ticket_required is True

    # Personal request (using Personal ticket-required location in Return Pickup) with has_ticket='1' without file is rejected
    bad_pers_data = _vr_payload(
        days_ahead=11, request_type="Personal", personal_for="Self",
        trip_kind="Return",
        return_date=(datetime.now() + timedelta(days=13)).strftime("%Y-%m-%d"),
        return_time="19:00",
        return_pickup_location="Ratnagiri Personal Drop",
        return_destination="JSW Jaigarh Port",
        transit_details="Flight 6E-101",
        return_transit_details="Flight 6E-102",
        declaration_accepted="1",
        has_ticket="1",
    )
    bad_pers_data.pop("purpose", None)
    bad_pers = as_user(c, "1007").post("/apps/vehicle_req/new", data=bad_pers_data)
    assert bad_pers.status_code == 200
    assert "Please upload the travel ticket." in bad_pers.get_data(as_text=True)

    # Personal request with has_ticket='1' WITH uploaded ticket succeeds
    ok_pers_data = dict(bad_pers_data, ticket_file=(io.BytesIO(b"PNGDATA"), "boarding.png"))
    ok_pers = as_user(c, "1007").post(
        "/apps/vehicle_req/new", data=ok_pers_data, content_type="multipart/form-data", follow_redirects=False,
    )
    assert ok_pers.status_code == 302
    vr_pers = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_pers.has_ticket is True
    assert vr_pers.ticket_file and vr_pers.ticket_file.endswith("boarding.png")

    # Selecting 'No' (has_ticket='0') succeeds without uploading a file or entering any reason
    no_ticket_data = dict(
        bad_pers_data,
        days_ahead=14,
        return_date=(datetime.now() + timedelta(days=16)).strftime("%Y-%m-%d"),
        has_ticket="0",
    )
    ok_no_ticket = as_user(c, "1007").post("/apps/vehicle_req/new", data=no_ticket_data, follow_redirects=False)
    assert ok_no_ticket.status_code == 302
    vr_no_ticket = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_no_ticket.has_ticket is False
    assert vr_no_ticket.ticket_file is None
    assert vr_no_ticket.ticket_missing_reason is None
    view_no = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_no_ticket.id}").get_data(as_text=True)
    assert "Travel Ticket" in view_no and ">No<" in view_no
    ticket_no = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_no_ticket.id}/ticket").get_data(as_text=True)
    assert "Travel Ticket" in ticket_no and ">No<" in ticket_no


def test_superadmin_site_wise_vehicle_request_types(app):
    """Admin can enable Official / Personal per site under Vehicle Req Settings tab, reflected in that site's UI."""
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()
    c = app.test_client()

    # Sites page stays clean (Request Types live under Vehicle Req Settings tab)
    sites_html = as_user(c, "admin").get("/admin/sites").get_data(as_text=True)
    assert 'name="vr_request_types"' not in sites_html

    # Settings tab shows Official & Personal checkboxes
    c_admin = as_user(c, "admin")
    assert c_admin.post(f"/switch-site/{site_jgd.id}").status_code == 302
    settings_html = c_admin.get("/admin/apps/vehicle_req?tab=settings").get_data(as_text=True)
    assert 'name="allow_official"' in settings_html
    assert 'name="allow_personal"' in settings_html

    # Cannot disable both Official and Personal
    res_none = c_admin.post("/admin/apps/vehicle_req?tab=settings", data={
        "enabled": "1",
        "request_prefix": "VR",
        "min_notice_hours": "24",
    }, follow_redirects=True)
    assert "Select at least one Request Type" in res_none.get_data(as_text=True)

    # Jaigarh (5110): enable Official only
    assert c_admin.post("/admin/apps/vehicle_req?tab=settings", data={
        "enabled": "1",
        "request_prefix": "VR",
        "min_notice_hours": "24",
        "allow_official": "1",
    }).status_code == 302

    # Dharamtar (5130): enable Personal only
    assert c_admin.post(f"/switch-site/{site_dhr.id}").status_code == 302
    assert c_admin.post("/admin/apps/vehicle_req?tab=settings", data={
        "enabled": "1",
        "request_prefix": "VR",
        "min_notice_hours": "24",
        "allow_personal": "1",
    }).status_code == 302

    # Jaigarh user (1007) sees ONLY Official radio and cannot submit Personal
    jgd_form = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert 'name="request_type" value="Official"' in jgd_form
    assert 'name="request_type" value="Personal"' not in jgd_form
    bad_jgd_pers = as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=3, request_type="Personal", declaration_accepted="1",
    ))
    assert bad_jgd_pers.status_code == 200
    assert "Personal requests are not enabled for this site." in bad_jgd_pers.get_data(as_text=True)

    # Dharamtar user (DHR100) sees ONLY Personal radio (auto-selected) and cannot submit Official
    dhr_form = as_user(c, "DHR100").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert 'name="request_type" value="Personal"' in dhr_form
    assert 'name="request_type" value="Official"' not in dhr_form
    assert 'id="official_notice_note" style="margin-bottom:12px;display:none"' in dhr_form
    bad_dhr_off = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=3, request_type="Official",
    ))
    assert bad_dhr_off.status_code == 200
    assert "Official requests are not enabled for this site." in bad_dhr_off.get_data(as_text=True)


def test_site_declaration_setting_rate_master_and_round_trip_dest_master(app):
    """Per-site declaration setting, Single/Round Trip Rate master, and Round Trip Destination master work without hardcoding."""
    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()

    # 1. Without any Round Trip Destination master on Dharamtar (5130), Round Trip uses blank normal dropdown
    dhr_html = as_user(c, "DHR100").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Round Trip (Same Date)" in dhr_html
    assert "Ratnagiri" not in dhr_html
    assert 'id="round_trip_dest_wrap"' not in dhr_html
    assert "const HAS_RT_DEST_MASTER = false;" in dhr_html

    bad_dhr = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=4, request_type="Official", trip_kind="Round Trip",
        return_time="18:00", pickup_location="Dharamtar Plant", destination="",
    ))
    assert bad_dhr.status_code == 200
    assert "Pickup Location and Destination are required." in bad_dhr.get_data(as_text=True)

    # 2. Admin adds Round Trip Destinations in Round Trip Destinations master on Dharamtar
    c_admin = app.test_client()
    assert c_admin.post("/login/password", data={"username": "admin", "password": "admin123"}).status_code == 302
    assert c_admin.post(f"/switch-site/{site_dhr.id}").status_code == 302
    assert c_admin.post("/apps/vehicle_req/masters/round-trip-destinations", data={
        "name": "Panvel", "ticket_required": "0",
    }).status_code == 302
    assert c_admin.post("/apps/vehicle_req/masters/round-trip-destinations", data={
        "name": "Mumbai Airport", "ticket_required": "1",
    }).status_code == 302

    # Master destinations reflect in Round Trip destination dropdown on Dharamtar (and NOT on Jaigarh)
    dhr_rt_html = as_user(c, "DHR100").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert 'id="round_trip_destination"' in dhr_rt_html
    assert '<option value="Panvel"' in dhr_rt_html
    assert '<option value="Mumbai Airport"' in dhr_rt_html
    jgd_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert '<option value="Panvel"' not in jgd_html

    # Submitting Round Trip with >1 master destinations without selecting one fails; selecting "Panvel" succeeds
    bad_rt_empty = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=4, request_type="Official", trip_kind="Round Trip",
        return_time="18:00", pickup_location="Dharamtar Plant", destination="",
    ))
    assert bad_rt_empty.status_code == 200
    assert "Please select a Round Trip Destination." in bad_rt_empty.get_data(as_text=True)

    ok_dhr = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=4, request_type="Official", trip_kind="Round Trip",
        return_time="18:00", pickup_location="Dharamtar Plant", round_trip_destination="Panvel",
    ), follow_redirects=False)
    assert ok_dhr.status_code == 302
    vr_dhr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_dhr.destination == "Panvel"
    assert vr_dhr.return_pickup_location == "Panvel"
    assert vr_dhr.return_destination == "Dharamtar Plant"

    # Round Trip never requires or asks for a travel ticket even if Round Trip destination has ticket_required=True
    rt_tkt_no = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=5, request_type="Official", trip_kind="Round Trip",
        return_time="19:00", pickup_location="Dharamtar Plant", round_trip_destination="Mumbai Airport",
    ), follow_redirects=False)
    assert rt_tkt_no.status_code == 302
    assert VehicleRequest.query.order_by(VehicleRequest.id.desc()).first().has_ticket is None

    # 3. Before Rate Master is configured, NO default Rs. 700 / Rs. 1400 amount appears in declaration
    jgd_unconf_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Tariff rates have not been configured in Rate Master yet" in jgd_unconf_html
    assert "Rate not configured" in jgd_unconf_html
    assert "Rs. 700" not in jgd_unconf_html
    assert "Rs. 1400" not in jgd_unconf_html

    # Separate Rate Master for Single Trip and Round Trip feeds the Declaration & charges on Jaigarh
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={
        "trip_type": "Single Trip", "amount": "850",
    }).status_code == 302
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={
        "trip_type": "Round Trip", "amount": "1650",
    }).status_code == 302

    jgd_rate_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Rs. 850/-" in jgd_rate_html
    assert "Rs. 1650/-" in jgd_rate_html
    assert "Rs. 700" not in jgd_rate_html
    assert "Rs. 1400" not in jgd_rate_html
    assert "to Ratnagiri" not in jgd_rate_html
    assert "Round Trip (Ratnagiri" not in jgd_rate_html

    pers_single = _vr_payload(
        days_ahead=6, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", declaration_accepted="1",
    )
    pers_single.pop("purpose", None)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=pers_single, follow_redirects=False).status_code == 302
    vr_s = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_s.personal_charge == 850
    tkt_html = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_s.id}/ticket").get_data(as_text=True)
    assert "Rs. 850/- Single Trip" in tkt_html
    assert "Rs. 1650/- Round Trip" in tkt_html
    assert "Jaigarh ↔ Ratnagiri" not in tkt_html

    # 4. Personal declaration appears automatically without a separate setting on every site
    settings_html = c_admin.get("/admin/apps/vehicle_req?tab=settings").get_data(as_text=True)
    assert 'name="show_declaration"' not in settings_html
    assert c_admin.post(f"/switch-site/{site_dhr.id}").status_code == 302
    assert 'id="personal_decl_card"' in as_user(c, "DHR100").get("/apps/vehicle_req/new").get_data(as_text=True)
    pers_dhr = _vr_payload(
        days_ahead=7, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", pickup_location="Dharamtar Plant", destination="Panvel",
    )
    pers_dhr.pop("purpose", None)
    bad_decl = as_user(c, "DHR100").post("/apps/vehicle_req/new", data=pers_dhr)
    assert bad_decl.status_code == 200
    assert "Please accept the Personal Use Tariff Declaration" in bad_decl.get_data(as_text=True)
    assert c_admin.post(f"/switch-site/{site_jgd.id}").status_code == 302
    assert 'id="personal_decl_card"' in as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)


def test_vehicle_req_org_chart_edit_and_add_level(app):
    """Admins can edit, add levels below, and add top levels directly inside Vehicle Requisition's org chart."""
    from core.models import ApprovalNode

    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()

    # 1. Shared chart on Jaigarh must be interactive (no pointer-events:none) and employee lookup works
    cfg_html = as_user(c, "1003").get("/admin/apps/vehicle_req?tab=approvals").get_data(as_text=True)
    assert "pointer-events:none" not in cfg_html
    gh_top = ApprovalNode.query.filter_by(app_code="guest_house", site_id=site_jgd.id, parent_id=None).first()
    assert gh_top is not None
    assert as_user(c, "1003").get(f"/admin/apps/vehicle_req/approvals/{gh_top.id}/employees").status_code == 200

    # 2. Editing an inherited level clones the shared chart to vehicle_req and updates ONLY vehicle_req
    orig_label = gh_top.label
    upd_resp = as_user(c, "1003").post("/admin/apps/vehicle_req?tab=approvals", data={
        "action": "update",
        "node_id": str(gh_top.id),
        "label": "Transport Head",
        "parent_id": "",
    }, follow_redirects=False)
    assert upd_resp.status_code == 302
    assert db.session.get(ApprovalNode, gh_top.id).label == orig_label
    vr_nodes = ApprovalNode.query.filter_by(app_code="vehicle_req", site_id=site_jgd.id).all()
    assert any(n.label == "Transport Head" for n in vr_nodes)

    # 3. Adding a new level directly on an inherited chart (+ Level below on Dharamtar) works cleanly
    dhr_gh = ApprovalNode(app_code="guest_house", site_id=site_dhr.id, label="Dharamtar Head", position=0)
    db.session.add(dhr_gh)
    db.session.commit()

    c_admin = app.test_client()
    assert c_admin.post("/login/password", data={"username": "admin", "password": "admin123"}).status_code == 302
    assert c_admin.post(f"/switch-site/{site_dhr.id}").status_code == 302
    add_below = c_admin.post("/admin/apps/vehicle_req?tab=approvals", data={
        "action": "add",
        "parent_id": str(dhr_gh.id),
        "label": "Fleet Supervisor",
    }, follow_redirects=False)
    assert add_below.status_code == 302
    dhr_vr_nodes = ApprovalNode.query.filter_by(app_code="vehicle_req", site_id=site_dhr.id).all()
    assert [n.label for n in sorted(dhr_vr_nodes, key=lambda x: x.id)] == ["Dharamtar Head", "Fleet Supervisor"]
    # Guest House Dharamtar chart stays untouched
    assert ApprovalNode.query.filter_by(app_code="guest_house", site_id=site_dhr.id).count() == 1

    # 4. Adding a top level also works and preserves existing levels
    add_top = c_admin.post("/admin/apps/vehicle_req?tab=approvals", data={
        "action": "add",
        "label": "Unit Transport Lead",
    }, follow_redirects=False)
    assert add_top.status_code == 302
    dhr_vr_labels = {n.label for n in ApprovalNode.query.filter_by(app_code="vehicle_req", site_id=site_dhr.id).all()}
    assert {"Dharamtar Head", "Fleet Supervisor", "Unit Transport Lead"} <= dhr_vr_labels


def test_personal_approval_setting_routing(app):
    """Per-site setting personal_require_approval toggles Personal requests between direct-to-desk and org-chart approval."""
    from core import approvals
    from core.models import ApprovalNode

    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()

    # Create a custom Vehicle Requisition approval level on Jaigarh gated by is_personal
    c_admin = app.test_client()
    assert c_admin.post("/login/password", data={"username": "admin", "password": "admin123"}).status_code == 302
    assert c_admin.post(f"/switch-site/{site_jgd.id}").status_code == 302

    # 1. Default: personal_require_approval is OFF -> form shows Direct to Administration Desk and bypasses approval
    form_default = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Direct to Administration Desk" in form_default

    pers_data = _vr_payload(
        days_ahead=4, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", declaration_accepted="1",
    )
    pers_data.pop("purpose", None)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=pers_data, follow_redirects=False).status_code == 302
    vr_direct = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_direct.status == "approved"
    assert approvals.current_task("vehicle_req", vr_direct.id) is None

    # 2. Enable personal_require_approval for Jaigarh (5110) and add an is_personal node
    assert c_admin.post("/admin/apps/vehicle_req?tab=settings", data={
        "enabled": "1",
        "request_prefix": "VR",
        "min_notice_hours": "24",
        "allow_official": "1",
        "allow_personal": "1",
        "personal_require_approval": "1",
    }).status_code == 302

    gh_top = ApprovalNode.query.filter_by(app_code="guest_house", site_id=site_jgd.id, parent_id=None).first()
    assert c_admin.post("/admin/apps/vehicle_req?tab=approvals", data={
        "action": "update", "node_id": str(gh_top.id), "label": "Admin Head",
        "condition": "is_personal", "entry_all": "1",
    }).status_code == 302

    form_appr = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert "Direct to Administration Desk" not in form_appr
    assert "route through the site approval org chart" in form_appr

    # Personal submission now enters pending org-chart approval
    pers_data2 = dict(pers_data, days_ahead=6)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=pers_data2, follow_redirects=False).status_code == 302
    vr_appr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr_appr.status == "pending"
    task = approvals.current_task("vehicle_req", vr_appr.id)
    assert task is not None

    # Approve through each active level -> transitions to approved (awaiting desk allocation)
    while True:
        cur_task = approvals.current_task("vehicle_req", vr_appr.id)
        if not cur_task:
            break
        approver_id = cur_task.candidate_ids[0]
        assert as_user(c, approver_id).post(
            f"/apps/vehicle_req/requests/{vr_appr.id}/decide",
            data={"action": "approve"},
        ).status_code == 302
    db.session.expire_all()
    assert db.session.get(VehicleRequest, vr_appr.id).status == "approved"

    # 3. Other sites (Dharamtar 5130) remain unaffected (Direct to Administration Desk)
    assert "Direct to Administration Desk" in as_user(c, "DHR100").get("/apps/vehicle_req/new").get_data(as_text=True)
    dhr_pers = _vr_payload(
        days_ahead=7, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", pickup_location="Dharamtar Plant", destination="Panvel",
        declaration_accepted="1",
    )
    dhr_pers.pop("purpose", None)
    assert as_user(c, "DHR100").post("/apps/vehicle_req/new", data=dhr_pers, follow_redirects=False).status_code == 302
    assert VehicleRequest.query.order_by(VehicleRequest.id.desc()).first().status == "approved"


def test_user_cancel_cutoff_reason_rating_and_configurable_emails(app, monkeypatch):
    """User cancellation enforces cutoff window, mandatory reason, auto-lowers rating, and emails configured recipients."""
    from modules.vehicle_req.models import VehicleUserRating
    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views

    sent = []

    def fake_send_mail(recipients, subject, plain_body, html_body=None, **_kwargs):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        sent.append({"recipients": rec_emails, "subject": subject, "plain": plain_body or "", "html": html_body or ""})
        return True

    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()

    # Configure cancellation settings on Jaigarh: 48h cutoff, notify Desk + custom Reception email, skip Approvers
    c_admin = app.test_client()
    assert c_admin.post("/login/password", data={"username": "admin", "password": "admin123"}).status_code == 302
    assert c_admin.post(f"/switch-site/{site_jgd.id}").status_code == 302
    assert c_admin.post("/admin/apps/vehicle_req?tab=settings", data={
        "enabled": "1",
        "request_prefix": "VR",
        "min_notice_hours": "24",
        "allow_official": "1",
        "allow_personal": "1",
        "cancel_cutoff_hours": "48",
        "cancel_notify_desk": "1",
        "cancel_extra_emails": "reception@example.com, transportdesk@example.com",
    }).status_code == 302

    # 1. Request ~30 hours ahead (< 48h cutoff): requestor 1007 CANNOT cancel
    near_dt = datetime.now() + timedelta(hours=30)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        travel_date=near_dt.strftime("%Y-%m-%d"), reporting_time=near_dt.strftime("%H:%M"),
    ), follow_redirects=False).status_code == 302
    vr_near = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()

    near_view = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_near.id}").get_data(as_text=True)
    assert "Cancellation Not Available" in near_view
    assert "within 48 hours" in near_view

    blocked_res = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr_near.id}/cancel", data={
        "reason": "Too late",
    }, follow_redirects=True)
    assert "within 48 hours" in blocked_res.get_data(as_text=True)
    assert db.session.get(VehicleRequest, vr_near.id).status != "cancelled"

    # 2. Request 5 days ahead (> 48h cutoff): blank reason rejected
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(days_ahead=5), follow_redirects=False).status_code == 302
    vr_far = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()

    no_reason = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr_far.id}/cancel", data={
        "reason": "",
    }, follow_redirects=True)
    assert "Cancellation reason is required." in no_reason.get_data(as_text=True)
    assert db.session.get(VehicleRequest, vr_far.id).status != "cancelled"

    # 3. Cancelling with reason outside cutoff succeeds, lowers user rating to Low, and emails configured targets
    sent.clear()
    ok_cancel = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr_far.id}/cancel", data={
        "reason": "Client meeting rescheduled",
    }, follow_redirects=False)
    assert ok_cancel.status_code == 302
    db.session.expire_all()
    vr_far_db = db.session.get(VehicleRequest, vr_far.id)
    assert vr_far_db.status == "cancelled"
    assert vr_far_db.cancel_reason == "Client meeting rescheduled"

    rating = VehicleUserRating.query.filter_by(site_id=site_jgd.id, employee_id="1007").one()
    assert rating.rating_label == "Low"
    assert rating.rating_score == 3
    assert rating.cancel_count == 1

    # UI shows stars only (no Low/High text or (3/5 · 1 cancelled) text) on request view, my-requests, and reports
    rv_html = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr_far.id}").get_data(as_text=True)
    mr_html = as_user(c, "1007").get("/apps/vehicle_req/my-requests").get_data(as_text=True)
    rp_html = as_user(c, "1004").get("/apps/vehicle_req/reports").get_data(as_text=True)
    for page_html in (rv_html, mr_html, rp_html):
        assert "★★★" in page_html and "☆☆" in page_html
        assert "(3/5" not in page_html
        assert "1 cancelled" not in page_html
        assert "Low (" not in page_html

    # Configured cancellation email went to Admin Desk (1004 -> emp1004@example.com) + reception + transportdesk, NOT approvers
    cancel_mails = [m for m in sent if "Cancelled" in m["subject"]]
    assert cancel_mails
    recips = set(cancel_mails[0]["recipients"])
    assert {"reception@example.com", "transportdesk@example.com"} <= recips
    desk_emp = db.session.get(Employee, "1004")
    assert desk_emp.email.lower() in recips
    # Approver 1006 should NOT receive cancellation email since cancel_notify_approvers was unchecked
    appr_emp = db.session.get(Employee, "1006")
    assert appr_emp.email.lower() not in recips
    assert "Client meeting rescheduled" in cancel_mails[0]["plain"]
    assert "★★★☆☆" in cancel_mails[0]["plain"]
    assert "(3/5" not in cancel_mails[0]["plain"]
    assert "Low" not in cancel_mails[0]["plain"]


def test_trip_completion_email_rating_and_driver_ratings(app, monkeypatch):
    """Completing a trip emails rating link to requestor; submitting rates Admin arrangement & Company/Hired drivers."""
    import re as _re
    from modules.vehicle_req.models import VehicleDriverRating
    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views

    sent = []

    def fake_send_mail(recipients, subject, plain_body, html_body=None, **_kwargs):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        sent.append({"recipients": rec_emails, "subject": subject, "plain": plain_body or "", "html": html_body or ""})
        return True

    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()
    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()

    # Helper to submit Personal request (goes directly to Admin Desk) + allocate + approve + complete
    def _book_and_complete(days_ahead, source, driver_name, driver_phone, vendor_name=""):
        p = _vr_payload(
            days_ahead=days_ahead, request_type="Personal", personal_for="Self",
            trip_kind="Single Trip", declaration_accepted="1",
        )
        p.pop("purpose", None)
        assert as_user(c, "1007").post("/apps/vehicle_req/new", data=p, follow_redirects=False).status_code == 302
        vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
        arr_data = {
            "vehicle_source": source,
            "driver_name": driver_name,
            "driver_phone": driver_phone,
            "duty_slip_no": f"DS-{days_ahead}",
        }
        if source == "company":
            arr_data["vehicle_id"] = str(v1.id)
        else:
            arr_data["vehicle_no"] = "MH08HI9999"
            arr_data["vendor_name"] = vendor_name
        assert as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data=arr_data).status_code == 302
        assert as_user(c, "1003").post(
            f"/apps/vehicle_req/requests/{vr.id}/arrangement-decide", data={"action": "approve"},
        ).status_code == 302
        sent.clear()
        assert as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/complete").status_code == 302
        return db.session.get(VehicleRequest, vr.id)

    # 1. Company vehicle trip completed -> rating email sent to 1007 -> user submits via email token
    vr1 = _book_and_complete(4, "company", "Ramesh Driver", "9800000001")
    assert vr1.status == "completed"
    rate_mails = [m for m in sent if "Rate Trip Arrangement & Driver" in m["subject"]]
    assert rate_mails
    assert db.session.get(Employee, "1007").email.lower() in rate_mails[0]["recipients"]
    assert "arrangement done by Admin Desk" in rate_mails[0]["html"]
    assert "Ramesh Driver" in rate_mails[0]["plain"]
    m_url = _re.search(r"(/apps/vehicle_req/feedback/[^\s\"<]+)", rate_mails[0]["plain"])
    assert m_url is not None
    fb_path = m_url.group(1)

    fb_get = app.test_client().get(fb_path)
    assert fb_get.status_code == 200
    assert "Admin Desk Vehicle Arrangement Rating" in fb_get.get_data(as_text=True)

    fb_post = app.test_client().post(fb_path, data={
        "admin_rating": "5", "driver_rating": "4", "feedback_remarks": "Prompt pickup",
    })
    assert fb_post.status_code == 200
    assert "Thank You for Your Feedback!" in fb_post.get_data(as_text=True)
    db.session.expire_all()
    vr1 = db.session.get(VehicleRequest, vr1.id)
    assert vr1.admin_rating == 5 and vr1.driver_rating == 4

    # Re-opening token link shows already rated without double counting
    assert "Trip Already Rated" in app.test_client().get(fb_path).get_data(as_text=True)

    # 2. Hired vehicle trip completed -> user submits rating directly in request_view
    vr2 = _book_and_complete(6, "hired", "Suresh Travels", "9822001122", vendor_name="Konkan Cabs")
    assert "Rate Admin Desk Arrangement &amp; Driver" in as_user(c, "1007").get(
        f"/apps/vehicle_req/requests/{vr2.id}"
    ).get_data(as_text=True)
    assert as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr2.id}/rate", data={
        "admin_rating": "4", "driver_rating": "5", "feedback_remarks": "Clean hired cab",
    }, follow_redirects=False).status_code == 302
    db.session.expire_all()
    vr2 = db.session.get(VehicleRequest, vr2.id)
    assert vr2.admin_rating == 4 and vr2.driver_rating == 5

    # 3. Second trip with same Company driver aggregates average rating (4 + 5) / 2 = 4.5
    vr3 = _book_and_complete(8, "company", "Ramesh Driver", "9800000001")
    assert as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr3.id}/rate", data={
        "admin_rating": "5", "driver_rating": "5",
    }, follow_redirects=False).status_code == 302

    comp_drv = VehicleDriverRating.query.filter_by(site_id=site_jgd.id, vehicle_source="company", driver_name="Ramesh Driver").one()
    hired_drv = VehicleDriverRating.query.filter_by(site_id=site_jgd.id, vehicle_source="hired", driver_name="Suresh Travels").one()
    assert comp_drv.total_ratings == 2 and comp_drv.avg_rating == 4.5
    assert hired_drv.total_ratings == 1 and hired_drv.avg_rating == 5.0

    # UI visibility: Desk -> Driver Ratings tab, arrange dropdown, and CSV reports
    desk_drivers_html = as_user(c, "1004").get("/apps/vehicle_req/desk?tab=drivers").get_data(as_text=True)
    assert "Ramesh Driver" in desk_drivers_html and "4.50 / 5" in desk_drivers_html
    assert "Suresh Travels" in desk_drivers_html and "5.00 / 5" in desk_drivers_html and "Hired" in desk_drivers_html
    csv_text = as_user(c, "1004").get("/apps/vehicle_req/reports?format=csv").get_data(as_text=True)
    assert "Admin Rating,Driver Rating" in csv_text
    assert "5/5,4/5" in csv_text


def test_requestor_can_complete_and_rate_after_trip_starts(app, monkeypatch):
    """Employee can mark a confirmed trip completed & rate driver/arrangement once travel time arrives."""
    import re as _re
    from modules.vehicle_req.models import VehicleDriverRating
    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views

    sent = []

    def fake_send_mail(recipients, subject, plain_body, html_body=None, **_kwargs):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        sent.append({"recipients": rec_emails, "subject": subject, "plain": plain_body or "", "html": html_body or ""})
        return True

    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    c = app.test_client()
    site_jgd = Site.query.filter_by(code="5110").one()
    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()

    # 1. Future confirmed trip (days_ahead=5): employee CANNOT complete/rate before travel time
    p = _vr_payload(
        days_ahead=5, request_type="Personal", personal_for="Self",
        trip_kind="Single Trip", declaration_accepted="1",
    )
    p.pop("purpose", None)
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=p, follow_redirects=False).status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company", "vehicle_id": str(v1.id),
        "driver_name": "Mahesh Driver", "driver_phone": "9811112222", "duty_slip_no": "DS-OPT1",
    }).status_code == 302
    sent.clear()
    assert as_user(c, "1003").post(
        f"/apps/vehicle_req/requests/{vr.id}/arrangement-decide", data={"action": "approve"},
    ).status_code == 302

    # Confirmation email includes the Trip Completed / Rating link
    conf_mails = [m for m in sent if "Vehicle Confirmed" in m["subject"]]
    assert conf_mails
    assert "Trip Completed" in conf_mails[0]["html"]
    fb_match = _re.search(r"(/apps/vehicle_req/feedback/[^\s\"<]+)", conf_mails[0]["plain"])
    assert fb_match is not None
    fb_path = fb_match.group(1)

    # Before travel starts, both direct POST /rate and feedback link block completion
    future_rate = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{vr.id}/rate", data={
        "admin_rating": "5", "driver_rating": "5",
    }, follow_redirects=True)
    assert "once the scheduled travel time has arrived" in future_rate.get_data(as_text=True)
    assert db.session.get(VehicleRequest, vr.id).status == "arranged"
    assert "has not started yet" in app.test_client().get(fb_path).get_data(as_text=True)

    # 2. Once travel time has passed, My Requests + Request View show Complete & Rate, and feedback/rate completes the trip
    vr_db = db.session.get(VehicleRequest, vr.id)
    past_dt = datetime.now() - timedelta(hours=2)
    vr_db.travel_date = past_dt.date()
    vr_db.reporting_time = past_dt.time()
    vr_db.vehicle_reporting_time = past_dt.time()
    db.session.commit()

    from core.models import Notification
    my_req_html = as_user(c, "1007").get("/apps/vehicle_req/my-requests").get_data(as_text=True)
    assert "Complete &amp; Rate" in my_req_html
    assert "Please Rate Your Ride" in my_req_html
    assert "this will help us improve" in my_req_html
    assert "Rate Now" in my_req_html
    assert Notification.query.filter_by(employee_id="1007", app_code="vehicle_req", ref_id=vr.id).filter(
        Notification.title.ilike("%rate%")
    ).count() == 1
    assert "Confirm Trip Completed &amp; Submit Rating" in as_user(c, "1007").get(
        f"/apps/vehicle_req/requests/{vr.id}"
    ).get_data(as_text=True)

    # Submitting via email feedback link marks trip completed & records driver rating
    fb_done = app.test_client().post(fb_path, data={
        "admin_rating": "5", "driver_rating": "4", "feedback_remarks": "Smooth drive",
    })
    assert fb_done.status_code == 200
    assert "Thank You for Your Feedback!" in fb_done.get_data(as_text=True)
    db.session.expire_all()
    vr_after = db.session.get(VehicleRequest, vr.id)
    assert vr_after.status == "completed"
    assert vr_after.completed_at is not None
    assert vr_after.admin_rating == 5 and vr_after.driver_rating == 4
    drv = VehicleDriverRating.query.filter_by(site_id=site_jgd.id, vehicle_source="company", driver_name="Mahesh Driver").one()
    assert drv.avg_rating == 4.0 and drv.total_ratings == 1


def test_session_data_preserved_on_error_and_save_draft_workflow(app):
    """Validation errors preserve form data & save it in session; Save as Draft creates, edits, submits, and deletes drafts."""
    c = app.test_client()

    # 1. Submitting with an error (Personal without declaration accepted, or Return without return time)
    bad = _vr_payload(
        days_ahead=4,
        contact_no="9988776655",
        purpose="Port visit inspection",
        pickup_location="SS1 Gate (Jaigarh)",
        destination="Ratnagiri Railway Station (Ratnagiri)",
        trip_kind="Round Trip",
        return_time="08:00",  # error: before 09:00 departure
        passenger_count="3",
        passenger_names="A, B, C",
        transit_details="Train 10111",
    )
    err_res = as_user(c, "1007").post("/apps/vehicle_req/new", data=bad, follow_redirects=False)
    assert err_res.status_code == 200
    err_html = err_res.get_data(as_text=True)
    assert "after departure reporting time" in err_html
    assert 'value="9988776655"' in err_html
    assert 'value="Port visit inspection"' in err_html
    assert 'value="3"' in err_html
    assert 'value="A, B, C"' in err_html
    assert 'value="08:00"' in err_html

    # Reloading /new preserves the unsaved values from Flask session
    reload_html = c.get("/apps/vehicle_req/new").get_data(as_text=True)
    assert 'value="9988776655"' in reload_html
    assert 'value="Port visit inspection"' in reload_html
    assert 'value="A, B, C"' in reload_html

    # ?clear=1 clears the session draft
    cleared_html = c.get("/apps/vehicle_req/new?clear=1", follow_redirects=True).get_data(as_text=True)
    assert 'value="9988776655"' not in cleared_html
    assert 'value="Port visit inspection"' not in cleared_html

    # 2. Save as Draft with incomplete fields (no travel_date, no reporting_time, no destination)
    draft_post = as_user(c, "1007").post("/apps/vehicle_req/new", data={
        "submit_action": "draft",
        "request_type": "Official",
        "trip_kind": "Single Trip",
        "contact_no": "9123456789",
        "purpose": "Incomplete draft trip",
        "pickup_location": "SS1 Gate (Jaigarh)",
        "passenger_count": "2",
    }, follow_redirects=False)
    assert draft_post.status_code == 302
    draft = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert draft.status == "draft"
    assert draft.purpose == "Incomplete draft trip"

    # Visible in My Requests, NOT in Reports
    my_html = as_user(c, "1007").get("/apps/vehicle_req/my-requests").get_data(as_text=True)
    assert draft.req_no in my_html and "Edit &amp; Submit" in my_html
    rep_html = as_user(c, "1004").get("/apps/vehicle_req/reports").get_data(as_text=True)
    assert draft.req_no not in rep_html

    # Opening Draft for edit keeps blank date/time empty instead of showing 1900 placeholder
    edit_html = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{draft.id}/edit").get_data(as_text=True)
    assert 'value="Incomplete draft trip"' in edit_html
    assert 'value="9123456789"' in edit_html
    assert 'value="1900-01-01"' not in edit_html

    # Submit the completed draft
    d_ok = (datetime.now() + timedelta(days=5)).date().strftime("%Y-%m-%d")
    sub_res = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{draft.id}/edit", data=_vr_payload(
        days_ahead=5, purpose="Finalized draft trip", contact_no="9123456789",
    ), follow_redirects=False)
    assert sub_res.status_code == 302
    db.session.expire_all()
    submitted = db.session.get(VehicleRequest, draft.id)
    assert submitted.status in ("pending", "approved")
    assert submitted.purpose == "Finalized draft trip"

    # 3. Create another draft and delete it
    as_user(c, "1007").post("/apps/vehicle_req/new", data={
        "submit_action": "draft",
        "request_type": "Official",
        "trip_kind": "Single Trip",
        "purpose": "Disposable draft",
    })
    d2 = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert d2.status == "draft"
    del_res = as_user(c, "1007").post(f"/apps/vehicle_req/requests/{d2.id}/delete-draft", follow_redirects=False)
    assert del_res.status_code == 302
    assert db.session.get(VehicleRequest, d2.id) is None


def test_official_pickup_and_drop_return_journey_ticket_upload(app, tmp_path):
    """Official Pickup & Drop (Return) supports separate ticket selection and upload for the Return journey."""
    import io
    from modules.guest_house.models import Location

    app.config["INSTANCE_PATH"] = str(tmp_path / "inst_ret")
    c = app.test_client()

    # Ensure a ticket-required location exists
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/locations", data={
        "point_name": "Mumbai Airport T2",
        "city": "Mumbai",
        "state": "Maharashtra",
        "location_type": "Outstation",
        "ticket_required": "1",
    }).status_code == 302
    assert Location.query.filter_by(point_name="Mumbai Airport T2").one().ticket_required is True

    form_html = as_user(c, "1007").get("/apps/vehicle_req/new").get_data(as_text=True)
    assert 'id="return_ticket_upload_wrap"' in form_html
    assert 'id="return_has_ticket_yes"' in form_html
    assert 'name="return_ticket_file"' in form_html

    ret_date = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
    base_data = _vr_payload(
        days_ahead=5, request_type="Official", trip_kind="Return",
        pickup_location="JSW Jaigarh Port", destination="Ratnagiri",
        transit_details="Company pickup onward",
        return_date=ret_date, return_time="20:30",
        return_pickup_location="Mumbai Airport T2 (Mumbai)",
        return_destination="JSW Jaigarh Port",
        return_transit_details="Flight AI-654",
    )

    # Missing return Yes/No selection fails validation
    bad_unset = as_user(c, "1007").post("/apps/vehicle_req/new", data=base_data)
    assert bad_unset.status_code == 200
    assert "Please select Yes or No for Return Travel Ticket." in bad_unset.get_data(as_text=True)

    # Selecting return_has_ticket='1' without return_ticket_file fails validation
    bad_no_file = as_user(c, "1007").post("/apps/vehicle_req/new", data={**base_data, "return_has_ticket": "1"})
    assert bad_no_file.status_code == 200
    assert "Please upload the return travel ticket." in bad_no_file.get_data(as_text=True)

    # Selecting return_has_ticket='1' WITH uploaded return_ticket_file succeeds and is downloadable/visible
    ok_res = as_user(c, "1007").post(
        "/apps/vehicle_req/new",
        data={
            **base_data,
            "return_has_ticket": "1",
            "return_ticket_file": (io.BytesIO(b"%PDF-1.4 ret ticket"), "return_flight.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert ok_res.status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    assert vr.has_ticket is None
    assert vr.ticket_file is None
    assert vr.return_has_ticket is True
    assert vr.return_ticket_file and vr.return_ticket_file.endswith("return_flight.pdf")

    dl = as_user(c, "1007").get(f"/apps/vehicle_req/uploaded-tickets/{vr.return_ticket_file}")
    assert dl.status_code == 200
    assert dl.data == b"%PDF-1.4 ret ticket"

    view_html = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr.id}").get_data(as_text=True)
    assert "Return Travel Ticket" in view_html
    assert "return_flight.pdf" in view_html

    tkt_html = as_user(c, "1007").get(f"/apps/vehicle_req/requests/{vr.id}/ticket").get_data(as_text=True)
    assert "Return Travel Ticket" in tkt_html
    assert "return_flight.pdf" in tkt_html


def test_grant_non_employee_email_for_desk_and_notify(app, monkeypatch):
    """Admins can add non-employee email IDs under desk role and they receive desk allocation emails."""
    sent = []

    def fake_send_mail(recipients, subject, plain_body="", html_body=None, **_kwargs):
        rec_emails = [(x.email if hasattr(x, "email") else str(x)).lower() for x in (recipients or [])]
        sent.append({"recipients": rec_emails, "subject": subject})
        return True

    import core.notify as core_notify
    import modules.vehicle_req.views as vr_views
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)
    monkeypatch.setattr(vr_views, "send_mail", fake_send_mail)

    c = app.test_client()
    # Grant via Email address option
    res1 = as_user(c, "1003").post("/admin/apps/vehicle_req?tab=access", data={
        "permission": "desk",
        "subject_type": "email",
        "email": "transport.desk@external.com",
    }, follow_redirects=False)
    assert res1.status_code == 302

    # Grant by typing a non-employee email even when Employee option is selected
    res2 = as_user(c, "1003").post("/admin/apps/vehicle_req?tab=access", data={
        "permission": "desk",
        "subject_type": "employee",
        "employee_id": "fleet.vendor@external.com",
    }, follow_redirects=False)
    assert res2.status_code == 302

    access_html = as_user(c, "1003").get("/admin/apps/vehicle_req?tab=access").get_data(as_text=True)
    assert "transport.desk@external.com" in access_html
    assert "fleet.vendor@external.com" in access_html

    # Submitting a Personal request directly to desk emails those non-employee addresses
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Single Trip", "amount": "700"}).status_code == 302
    sent.clear()
    as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=5, request_type="Personal", trip_kind="Single Trip", declaration_accepted="1",
    ), follow_redirects=False)
    desk_mails = [m for m in sent if "waiting for allocation in Admin Desk" in m["subject"]]
    assert desk_mails
    all_to = {em for m in desk_mails for em in m["recipients"]}
    assert "transport.desk@external.com" in all_to
    assert "fleet.vendor@external.com" in all_to


def test_arrangement_email_link_already_decided_renders_cleanly(app):
    """Clicking an arrangement approval email link after it was already approved returns 200 without UndefinedError."""
    from modules.vehicle_req.views import _make_arr_token

    c = app.test_client()
    assert as_user(c, "1004").post("/apps/vehicle_req/masters/rates", data={"trip_type": "Single Trip", "amount": "700"}).status_code == 302
    assert as_user(c, "1007").post("/apps/vehicle_req/new", data=_vr_payload(
        days_ahead=5, request_type="Personal", trip_kind="Single Trip", declaration_accepted="1",
    ), follow_redirects=False).status_code == 302
    vr = VehicleRequest.query.order_by(VehicleRequest.id.desc()).first()
    v1 = Vehicle.query.filter_by(reg_no="MH08AB1234").one()
    assert as_user(c, "1004").post(f"/apps/vehicle_req/requests/{vr.id}/arrange", data={
        "vehicle_source": "company", "vehicle_id": str(v1.id), "duty_slip_no": "DS-ALREADY-1",
    }).status_code == 302
    vr = db.session.get(VehicleRequest, vr.id)
    assert vr.status == "arranged_pending"

    token = _make_arr_token(vr.id, "1003", "approve")
    assert as_user(c, "1003").post(f"/apps/vehicle_req/arrangement-email/{token}").status_code == 200
    vr = db.session.get(VehicleRequest, vr.id)
    assert vr.status == "arranged"

    # Re-opening the same email link now must render 200 "already been approved" instead of 500
    revisit = app.test_client().get(f"/apps/vehicle_req/arrangement-email/{token}")
    assert revisit.status_code == 200
    html = revisit.get_data(as_text=True)
    assert vr.req_no in html
    assert "already been" in html and "approved" in html


def test_unblock_everyone_in_app_access(app):
    """Unblock everyone button removes all deny_use blocks for the current site in one action."""
    from core.models import AppGrant

    c = app.test_client()
    site_id = db.session.get(Employee, "1007").site_id
    with app.app_context():
        for emp_id in ("1007", "1008", "1009"):
            db.session.add(AppGrant(
                app_code="vehicle_req", permission="deny_use",
                subject_type="employee", subject_value=emp_id, site_id=site_id,
            ))
        db.session.commit()

    page_html = as_user(c, "1003").get("/admin/apps/vehicle_req?tab=access").get_data(as_text=True)
    assert "Unblock everyone" in page_html
    assert 'name="unblock_all"' in page_html

    res = as_user(c, "1003").post(
        "/admin/apps/vehicle_req?tab=access",
        data={"unblock_all": "1"},
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert AppGrant.query.filter_by(app_code="vehicle_req", permission="deny_use", site_id=site_id).count() == 0
    after_html = as_user(c, "1003").get("/admin/apps/vehicle_req?tab=access").get_data(as_text=True)
    assert "Unblock everyone" not in after_html








