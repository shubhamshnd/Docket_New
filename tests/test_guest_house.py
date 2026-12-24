"""End-to-end: hierarchy -> approvals -> desk allocation -> clashes -> cancel -> reports. Run: pytest -q"""
import io
from datetime import datetime, timedelta

import pytest

from app import create_app
from core import approvals, sync
from core.db import db
from tests.demo_seed import seed
from core.models import ApprovalNode, Employee, Notification
from modules.guest_house.models import ExpenseBorneBy, GuestRequest, Room, Vehicle, VisitPurpose


@pytest.fixture()
def app(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 't.db'}", "CSRF_ENABLED": False,
                      "TESTING": True, "SERVER_NAME": "localhost"})
    with app.app_context():
        db.create_all()
        seed()
        yield app


def as_user(client, emp_id):
    with client.session_transaction() as s:
        s.clear()
        s["emp_id"] = emp_id
    return client


def dt(days, hour=10):
    return (datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=days)).replace(hour=hour) \
        .strftime("%Y-%m-%dT%H:%M")


def submit(client, guests=5, start=3, end=5, **extra):
    data = {"visit_type": "Audit", "purpose": "IMS RC audit", "organisation": "Auditors Ltd", "expenses_by": "Company",
            "need_guest_house": "1", "need_hotel": "0", "need_vehicle": "1", "vehicle_note": "Pickup at station",
            "need_food": "1", "food_note": "Veg", "need_ticket": "0"}
    data.update(extra)
    rows = {k: [] for k in ("g_name", "g_gender", "g_mobile", "g_email", "g_org", "g_designation", "g_arrival", "g_departure")}
    for i in range(guests):
        for k, v in {"g_name": f"Guest {i + 1}", "g_gender": "Male", "g_mobile": "9876543210", "g_email": "",
                     "g_org": "", "g_designation": "Auditor", "g_arrival": dt(start), "g_departure": dt(end)}.items():
            rows[k].append(v)
    return client.post("/apps/guest_house/requests/new", data={**rows, **data})


def decide(client, req_id, action="approve", remarks=""):
    return client.post(f"/apps/guest_house/requests/{req_id}/decide", data={"action": action, "remarks": remarks})


def arrange_form(req, rooms, trips=(), action="finalize"):
    data = {"action": action, "food_arrangement": "Veg lunch at canteen", "ticket_arrangement": "", "desk_remarks": ""}
    for gst, room in zip(req.guests, rooms):
        p = f"g{gst.id}_"
        data.update({p + "arrival": gst.arrival.strftime("%Y-%m-%dT%H:%M"), p + "departure": gst.departure.strftime("%Y-%m-%dT%H:%M"),
                     p + "stay_type": "guest_house", p + "room_id": str(room.id), p + "remarks": ""})
    cols = ["t_type", "t_pickup", "t_drop", "t_start", "t_end", "t_source", "t_vehicle", "t_vendor", "t_hired_no",
            "t_hired_type", "t_driver", "t_driver_phone", "t_cost", "t_remarks"]
    for c in cols:
        data[c] = [t.get(c, "") for t in trips]
    return data


def latest():
    db.session.expire_all()
    return GuestRequest.query.order_by(GuestRequest.id.desc()).first()


def test_full_flow(app):
    c = app.test_client()
    room = {r.room_no: r for r in Room.query.all()}
    innova = Vehicle.query.filter_by(reg_no="MH08AB1234").one()

    # Engineer raises for 5 guests (more than the paper form's 4 rows)
    assert submit(as_user(c, "1007")).status_code == 302
    req = latest()
    assert len(req.guests) == 5 and req.status == "pending" and req.req_no.startswith("GR-")

    # Chain: reporting manager -> HOD -> Admin Head; Unit Head step skipped (no hotel asked)
    decide(as_user(c, "1005"), req.id)  # HOD can't jump the queue
    assert approvals.current_task("guest_house", req.id).label == "Manager - Marine"
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)
    req = latest()
    assert req.status == "approved"

    # Desk: 5 guests in 102(2) 102 103(2) 103 101(1). 3 people in a 2-occupancy room is refused.
    desk = as_user(c, "1004")
    bad = arrange_form(req, [room["102"]] * 3 + [room["103"], room["101"]])
    assert "occupancy" in desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=bad).get_data(as_text=True)
    trip = {"t_type": "Pickup", "t_pickup": "Station", "t_drop": "GH", "t_start": dt(3, 8), "t_end": dt(3, 11),
            "t_source": "company", "t_vehicle": str(innova.id)}
    good = arrange_form(req, [room["102"], room["102"], room["103"], room["103"], room["101"]], [trip])
    desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=good)
    req = latest()
    assert req.status == "arranged_pending"
    # Admin Head approves arrangement
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve"})
    req = latest()
    assert req.status == "arranged" and req.trips[0].driver_name == "Suresh"

    # Second request, overlapping dates: room 102 and the Innova are taken
    submit(as_user(c, "1009"), guests=1, start=4, end=6)
    req2 = latest()
    for approver in ("1008", "1003"):  # IT branch: IT HOD -> Admin Head
        decide(as_user(c, approver), req2.id)
    req2 = latest()
    assert req2.status == "approved"
    clash = desk.post(f"/apps/guest_house/requests/{req2.id}/arrange",
                      data=arrange_form(req2, [room["102"]], [{**trip, "t_start": dt(3, 10), "t_end": dt(3, 12)}]))
    text = clash.get_data(as_text=True)
    assert "is held by" in text and "is booked for" in text
    hired = {"t_type": "Pickup", "t_start": dt(4, 9), "t_end": dt(4, 12), "t_source": "hired", "t_vendor": "City Travels",
             "t_hired_no": "mh08zz0001", "t_cost": "1800"}
    desk.post(f"/apps/guest_house/requests/{req2.id}/arrange", data=arrange_form(req2, [room["104"]], [hired]))
    req2 = latest()
    assert req2.status == "arranged_pending"
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req2.id}/arrangement-decide", data={"action": "approve"})
    req2 = latest()
    assert req2.status == "arranged" and req2.trips[0].hired_vehicle_no == "MH08ZZ0001"

    # Applicant cancels request 1 -> room 102 frees up for request 2
    as_user(c, "1007").post(f"/apps/guest_house/requests/{req.id}/cancel", data={"reason": "Audit postponed"})
    assert db.session.get(GuestRequest, req.id).status == "cancelled"
    desk = as_user(c, "1004")
    desk.post(f"/apps/guest_house/requests/{req2.id}/arrange", data=arrange_form(req2, [room["102"]], [hired]))
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req2.id}/arrangement-decide", data={"action": "approve"})
    assert latest().guests[0].room.room_no == "102"

    # Check-in / check-out completes the request
    gid = latest().guests[0].id
    desk.post(f"/apps/guest_house/guests/{gid}/check-in")
    desk.post(f"/apps/guest_house/guests/{gid}/check-out")
    assert latest().status == "completed"

    # Pages render for the right people; others are refused
    for url in ("/", "/tasks", "/tasks?tab=mine", "/tasks?tab=updates", "/apps/guest_house/dashboard", "/apps/guest_house/desk", "/apps/guest_house/masters/rooms",
                f"/apps/guest_house/requests/{req.id}", f"/apps/guest_house/requests/{req.id}/print",
                "/apps/guest_house/approvals", "/apps/guest_house/requests/new"):
        assert desk.get(url).status_code == 200, url
    admin = as_user(c, "admin")
    for url in ("/admin/", "/admin/employees", "/admin/sync", "/admin/apps",
                "/admin/apps/guest_house", "/admin/apps/guest_house?tab=approvals&preview=1007",
                "/admin/apps/guest_house?tab=settings",
                "/apps/guest_house/reports", "/people/1007"):
        assert admin.get(url).status_code == 200, url
    csv_body = admin.get("/apps/guest_house/reports?format=csv&from=2000-01-01&to=2100-01-01").get_data(as_text=True)
    assert "Guest 1" in csv_body and "MH08ZZ0001" in csv_body
    pooja = as_user(c, "1009")
    assert pooja.get("/apps/guest_house/desk").status_code == 403
    assert pooja.get(f"/apps/guest_house/requests/{req.id}").status_code == 403  # not hers, not an approver


def test_chart_routing_notifications_return_and_reject(app):
    c = app.test_client()
    # HOD is in the chart: starts one level above his box. Hotel asked -> conditional top level applies.
    submit(as_user(c, "1005"), guests=1, need_hotel="1", need_guest_house="0")
    req = latest()
    assert [t.label for t in approvals.timeline("guest_house", req.id)] == \
        ["Admin Head approval", "Unit Head approval (hotel stays)"]
    decide(as_user(c, "1003"), req.id)
    decide(as_user(c, "1001"), req.id)
    assert latest().status == "approved"
    # Applicant was told at each step; the desk got an action item
    titles = [n.title for n in Notification.query.filter_by(employee_id="1005")]
    assert any("approved at Admin Head" in t for t in titles) and any(t.endswith("approved") for t in titles)
    assert Notification.query.filter_by(employee_id="1004", kind="action", read_at=None).count() == 1
    assert "dot-new" in as_user(c, "1005").get("/tasks?tab=mine").get_data(as_text=True)
    as_user(c, "1005").get(f"/apps/guest_house/requests/{req.id}")  # opening it clears the red dot
    assert Notification.query.filter_by(employee_id="1005", read_at=None).count() == 0

    # Send back needs remarks, then applicant edits & resubmits (round 2)
    submit(as_user(c, "1007"), guests=2)
    req = latest()
    decide(as_user(c, "1006"), req.id, "return")  # no remarks -> refused
    assert latest().status == "pending"
    decide(as_user(c, "1006"), req.id, "return", "Add guest designations")
    assert latest().status == "returned"
    form = as_user(c, "1007").get(f"/apps/guest_house/requests/{req.id}/edit")
    assert form.status_code == 200
    c.post(f"/apps/guest_house/requests/{req.id}/edit", data={
        "visit_type": "Audit", "purpose": "Audit v2", "expenses_by": "Company", "need_guest_house": "1",
        "g_name": ["A"], "g_gender": [""], "g_mobile": [""], "g_email": [""], "g_org": [""], "g_designation": ["Lead"],
        "g_arrival": [dt(3)], "g_departure": [dt(4)]})
    req = latest()
    assert req.status == "pending" and len(req.guests) == 1
    decide(as_user(c, "1006"), req.id, "reject", "Not needed")
    assert latest().status == "rejected"


def test_validation_and_blocking(app):
    c = as_user(app.test_client(), "1007")
    r = submit(c, guests=1, start=-2, end=1)  # arrival in the past
    assert "too soon or in the past" in r.get_data(as_text=True)
    r = submit(c, guests=1, start=3, end=2)
    assert "departure must be after arrival" in r.get_data(as_text=True)
    # Department missing from the org chart blocks submission with a clear message
    db.session.get(Employee, "1007").department = "New Dept"
    db.session.commit()
    r = submit(c, guests=1)
    assert "No approval route for department" in r.get_data(as_text=True)
    assert GuestRequest.query.count() == 0


def test_org_chart_editing(app):
    admin = as_user(app.test_client(), "admin")
    url = "/admin/apps/guest_house?tab=approvals"
    top = ApprovalNode.query.filter_by(parent_id=None).one()
    marine = ApprovalNode.query.filter_by(label="HOD - Marine Operations").one()
    admin.post(url, data={"action": "add", "parent_id": marine.id})
    new = ApprovalNode.query.filter_by(label="New level").one()
    admin.post(url, data={"action": "update", "node_id": new.id, "label": "Marine Supervisors", "parent_id": marine.id,
                          "condition": "", "entry_departments": ["Marine Operations"]})
    admin.post(url, data={"action": "add_member", "node_id": new.id, "employee_id": "1007"})
    db.session.expire_all()
    assert new.label == "Marine Supervisors" and [m.employee_id for m in new.members] == ["1007"]
    # Can't put a box under its own child
    admin.post(url, data={"action": "update", "node_id": marine.id, "label": marine.label, "parent_id": new.id, "condition": ""})
    db.session.expire_all()
    assert marine.parent_id != new.id
    # Deleting a level keeps the levels below it (they move up)
    admin.post(url, data={"action": "delete", "node_id": marine.id})
    db.session.expire_all()
    assert db.session.get(ApprovalNode, new.id).parent.label == "Admin Head approval"
    assert db.session.get(ApprovalNode, top.id) is not None


def test_sync_rules(app):
    csv_text = ("Employee  ID,EMPLOYEE_NAME,Designation,Department,Email ID,Employee Status,Reporting Manager\n"
                "2001,Asha N,Manager,IT,ASHA@X.COM,Active,\n"
                "2002,Ben K,Engineer,IT,,Active,Asha N (2001)\n"
                "1007,Vikas Changed,Engineer,Marine Operations,,Active,\n")
    header, rows = sync.read_file("emp.csv", io.BytesIO(csv_text.encode()))
    recs = sync.normalize(header, rows, "associates")
    assert recs[0]["department"] == "Information Technology" and recs[0]["email"] == "asha@x.com"
    db.session.get(Employee, "1007").source = "staff"
    stats = sync.upsert(recs)
    assert stats["inserted"] == 2 and stats["kept_staff"] == 1 and stats["managers_linked"] == 1
    assert db.session.get(Employee, "2002").reporting_manager_id == "2001"
    assert db.session.get(Employee, "1007").name == "Vikas More"  # staff record not overwritten
    stats = sync.upsert([{**recs[0], "email": None}])
    assert db.session.get(Employee, "2001").email == "asha@x.com"  # blank email never wipes a saved one


def test_visit_purpose_master(app):
    admin = as_user(app.test_client(), "admin")
    url = "/apps/guest_house/masters/visit-purposes"
    res = admin.get(url)
    assert res.status_code == 200
    assert "Visit purposes" in res.get_data(as_text=True)

    # Add new purpose
    admin.post(url, data={"name": "Client Presentation", "description": "Client visit"})
    p = VisitPurpose.query.filter_by(name="Client Presentation").first()
    assert p is not None
    assert p.is_active is True

    # Toggle active
    admin.post(url, data={"action": "toggle", "id": p.id})
    db.session.refresh(p)
    assert p.is_active is False

    # Delete purpose
    admin.post(url, data={"action": "delete", "id": p.id})
    assert VisitPurpose.query.filter_by(name="Client Presentation").first() is None

    # Test vehicle master delete
    veh_url = "/apps/guest_house/masters/vehicles"
    admin.post(veh_url, data={"reg_no": "MH08TEST99", "vehicle_type": "Sedan", "seats": "4", "ownership": "Company"})
    v = Vehicle.query.filter_by(reg_no="MH08TEST99").first()
    assert v is not None
    admin.post(veh_url, data={"action": "delete", "id": v.id})
    assert Vehicle.query.filter_by(reg_no="MH08TEST99").first() is None

    # Test expense-borne-by master
    exp_url = "/apps/guest_house/masters/expense-borne-by"
    res = admin.get(exp_url)
    assert res.status_code == 200
    assert "Expenses borne by" in res.get_data(as_text=True)

    admin.post(exp_url, data={"name": "Joint Venture"})
    eb = ExpenseBorneBy.query.filter_by(name="Joint Venture").first()
    assert eb is not None
    assert eb.is_active is True

    admin.post(exp_url, data={"action": "toggle", "id": eb.id})
    db.session.refresh(eb)
    assert eb.is_active is False

    admin.post(exp_url, data={"action": "delete", "id": eb.id})
    assert ExpenseBorneBy.query.filter_by(name="Joint Venture").first() is None

    # Test desk updating expenses_by on a request
    req = GuestRequest.query.first()
    if req:
        admin.post(f"/apps/guest_house/requests/{req.id}/update-expenses", data={"expenses_by": "Guest / Visitor", "cost_centre": ""})
        db.session.refresh(req)
        assert req.expenses_by == "Guest / Visitor"


def test_backdated_dates_validation(app):
    c = as_user(app.test_client(), "1007")
    # 1. Backdated arrival
    res = submit(c, guests=1, start=-2, end=3)
    assert "arrival is too soon or in the past" in res.get_data(as_text=True)

    # 2. Backdated departure
    res = submit(c, guests=1, start=-5, end=-2)
    assert "departure is in the past" in res.get_data(as_text=True)

    # 3. Departure before arrival
    res = submit(c, guests=1, start=5, end=2)
    assert "departure must be after arrival" in res.get_data(as_text=True)


def test_travel_ticket_mode_validation(app):
    c = as_user(app.test_client(), "1007")
    # 1. Travel ticket required but missing travel mode
    res = submit(c, guests=1, start=3, end=5, need_ticket="1", ticket_note="")
    assert "Select the travel mode (Air / Rail / Flight)" in res.get_data(as_text=True)

    # 2. Travel ticket required with travel_mode = Air
    res = submit(c, guests=1, start=3, end=5, need_ticket="1", travel_mode="Air", ticket_note="Mumbai to Delhi\n<!--TRAVEL_MODE:Air-->")
    assert res.status_code == 302
    req = latest()
    assert req.need_ticket is True
    assert req.travel_mode == "Air"
    assert "Mumbai to Delhi" in req.ticket_note


def test_submit_without_purpose_and_organisation(app):
    c = as_user(app.test_client(), "1007")
    res = submit(c, guests=1, start=3, end=5, purpose="", organisation="")
    assert res.status_code == 302
    req = latest()
    assert req.purpose == ""
    assert req.organisation == ""


def test_site_isolation(app):
    from core.models import Site
    from modules.guest_house.models import GuestHouse, Room
    with app.app_context():
        site_jgd = Site.query.filter_by(code="5110").one()
        site_dhr = Site.query.filter_by(code="5130").one()

        # Create a Dharamtar user
        dhr_user = db.session.get(Employee, "5130_001") or Employee(
            employee_id="5130_001", name="Dharamtar Requester", department="Marine Operations",
            reporting_manager_id="1006", site_id=site_dhr.id, status="Active", source="manual"
        )
        db.session.add(dhr_user)

        from core.models import AppGrant
        db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="employee", subject_value="5130_001"))
        db.session.add(AppGrant(app_code="guest_house", permission="masters", subject_type="employee", subject_value="5130_001"))

        # Create a Dharamtar Guest House and Room
        gh_dhr = GuestHouse.query.filter_by(name="Dharamtar Port GH").first()
        if not gh_dhr:
            gh_dhr = GuestHouse(name="Dharamtar Port GH", location="Dharamtar", site_id=site_dhr.id)
            db.session.add(gh_dhr)
            db.session.flush()
            db.session.add(Room(guest_house=gh_dhr, room_no="D-101", room_type="Single", capacity=1, site_id=site_dhr.id))
        dhr_id = site_dhr.id
        db.session.commit()

    c = as_user(app.test_client(), "5130_001")
    res = submit(c, guests=1, start=3, end=5)
    assert res.status_code == 302
    req = latest()
    assert req.applicant_id == "5130_001"
    assert req.site_id == dhr_id

    # Verify site filtering in masters and desk
    c_dhr = as_user(app.test_client(), "5130_001")
    res_dhr = c_dhr.get("/apps/guest_house/masters/guest-houses")
    html_dhr = res_dhr.get_data(as_text=True)
    assert "Dharamtar Port GH" in html_dhr
    assert "Jaigarh Guest House" not in html_dhr

    # Jaigad user only sees Jaigarh GH
    c_jgd = as_user(app.test_client(), "1004")
    res_jgd = c_jgd.get("/apps/guest_house/masters/guest-houses")
    html_jgd = res_jgd.get_data(as_text=True)
    assert "Jaigarh Guest House" in html_jgd
    assert "Dharamtar Port GH" not in html_jgd


def test_employee_sync_company_mapping(app):
    from core.models import Site, Employee
    from core import sync

    with app.app_context():
        site_jgd = Site.query.filter_by(code="5110").first()
        site_dhr = Site.query.filter_by(code="5130").first()
        jgd_id = site_jgd.id
        dhr_id = site_dhr.id

        header = ["EMPLOYEE ID", "NAME", "DESIGNATION", "DEPARTMENT", "STATUS", "COMPANY NAME"]
        rows = [
            ["TEST_JGD", "Jaigad Worker", "Engineer", "Marine", "Active", "JSW Jaigarh Port Ltd"],
            ["TEST_DHR", "Dharamtar Worker", "Supervisor", "Operations", "Active", "JSW Dharamtar Port Pvt. Limited"],
            ["TEST_MAP", "Mapped Worker", "Technician", "IT", "Active", None],
            ["TEST_DEF", "Default Worker", "Helper", "Logistics", "Active", None],
        ]
        records = sync.normalize(header, rows, "staff")
        company_map = {"TEST_MAP": "JSW Jaigarh Port Ltd"}

        stats = sync.upsert(records, company_map=company_map, default_site_id=dhr_id)
        db.session.commit()

        emp_jgd = db.session.get(Employee, "TEST_JGD")
        emp_dhr = db.session.get(Employee, "TEST_DHR")
        emp_map = db.session.get(Employee, "TEST_MAP")
        emp_def = db.session.get(Employee, "TEST_DEF")

        assert emp_jgd.site_id == jgd_id
        assert emp_jgd.company_name == "JSW Jaigarh Port Ltd"

        assert emp_dhr.site_id == dhr_id
        assert emp_dhr.company_name == "JSW Dharamtar Port Pvt. Limited"

        assert emp_map.site_id == jgd_id
        assert emp_map.company_name == "JSW Jaigarh Port Ltd"

        assert emp_def.site_id == dhr_id

    # Test /api/employees site isolation
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["emp_id"] = "admin"
        sess["active_site_id"] = jgd_id

    res_j = client.get("/api/employees?q=Worker")
    names_j = [p["name"] for p in res_j.json]
    assert "Jaigad Worker" in names_j
    assert "Mapped Worker" in names_j
    assert "Dharamtar Worker" not in names_j
    assert "Default Worker" not in names_j

    with client.session_transaction() as sess:
        sess["emp_id"] = "admin"
        sess["active_site_id"] = dhr_id

    res_d = client.get("/api/employees?q=Worker")
    names_d = [p["name"] for p in res_d.json]
    assert "Dharamtar Worker" in names_d
    assert "Default Worker" in names_d
    assert "Jaigad Worker" not in names_d
    assert "Mapped Worker" not in names_d


def test_arrangement_admin_head_approval_flow(app, monkeypatch):
    app.config["SMTP_SERVER"] = ""
    sent_emails = []

    def fake_send_mail(to, subject, body, cc=None, html_body=None):
        sent_emails.append({"to": to, "subject": subject, "body": body, "cc": cc, "html_body": html_body})
        return True

    monkeypatch.setattr("core.mail.send_mail", fake_send_mail)
    monkeypatch.setattr("core.notify.send_mail", fake_send_mail)
    monkeypatch.setattr("modules.guest_house.views.send_mail", fake_send_mail)

    c = app.test_client()
    # 1. Requester raises for 1 guest with a guest email
    submit(as_user(c, "1007"), guests=1, start=3, end=5, need_vehicle="0", need_food="0", g_email=["vip.guest@example.com"])
    req = latest()
    assert req.status == "pending"

    # Approvals: reporting manager -> HOD -> Admin Head
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)

    req = latest()
    assert req.status == "approved"

    # 2. Desk arranges room 101 and finalizes
    room_101 = Room.query.filter_by(room_no="101").first()
    desk = as_user(c, "1004")
    desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arrange_form(req, [room_101]))

    req = latest()
    # Arrangement must be in arranged_pending, waiting for Admin Head!
    assert req.status == "arranged_pending"

    # Admin Head notification exists
    ah_notif = Notification.query.filter_by(employee_id="1003", app_code="guest_house", ref_id=req.id, kind="action", read_at=None).order_by(Notification.id.desc()).first()
    assert ah_notif is not None
    assert "Arrangement Approval Needed" in ah_notif.title

    # 3. Test Admin Head Rejection / Return to desk
    ah = as_user(c, "1003")
    ah.post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "reject", "remarks": "Please allocate a bigger room"})
    req = latest()
    assert req.status == "approved"

    # 4. Desk updates arrangement and finalizes again
    room_102 = Room.query.filter_by(room_no="102").first()
    desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arrange_form(req, [room_102]))
    req = latest()
    assert req.status == "arranged_pending"

    # Clear sent emails list before final approval
    sent_emails.clear()

    # 5. Admin Head approves arrangement
    ah.post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve", "remarks": "Approved"})
    req = latest()
    assert req.status == "arranged"
    assert req.arrangement_approved_by_id == "1003"
    assert req.arrangement_approved_at is not None

    # 6. Verify arrangement confirmation email was sent to Requester, Admin Department, and Guest
    # Requester
    all_recipients = []
    for m in sent_emails:
        recips = m["to"] if isinstance(m["to"], list) else [m["to"]]
        for r in recips:
            all_recipients.append(r.email if hasattr(r, "email") else str(r))
        if m.get("cc"):
            for c_emp in m["cc"]:
                all_recipients.append(c_emp.email if hasattr(c_emp, "email") else str(c_emp))

    # Check requester received email
    req_emp = db.session.get(Employee, "1007")
    assert req_emp.email in all_recipients

    # Check guest received email (using guest email from request)
    assert "vip.guest@example.com" in all_recipients

    # Check admin department received email (desk users e.g. 1004)
    desk_emp = db.session.get(Employee, "1004")
    assert desk_emp.email in all_recipients


def test_arrangement_email_action_token(app, monkeypatch):
    app.config["SMTP_SERVER"] = ""
    from modules.guest_house.views import make_arrangement_action_token
    c = app.test_client()

    submit(as_user(c, "1007"), guests=1, start=3, end=5, need_vehicle="0", need_food="0", g_email=["guest2@example.com"])
    req = latest()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)

    room_101 = Room.query.filter_by(room_no="101").first()
    desk = as_user(c, "1004")
    desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arrange_form(req, [room_101]))
    req = latest()
    assert req.status == "arranged_pending"

    # Make token for Admin Head
    token = make_arrangement_action_token(req.id, "1003", "approve")

    # Unauthenticated client hits the email-action URL
    anon = app.test_client()
    get_res = anon.get(f"/apps/guest_house/arrangement-action/{token}")
    assert get_res.status_code == 200
    assert "Approve Arrangement" in get_res.get_data(as_text=True)

    # Post decision via email token
    post_res = anon.post(f"/apps/guest_house/arrangement-action/{token}", data={"_csrf": "t", "remarks": "Approved via email"})
    assert post_res.status_code == 200
    assert "Arrangement Approved" in post_res.get_data(as_text=True)

    req = latest()
    assert req.status == "arranged"
    assert req.arrangement_approved_by_id == "1003"


def test_two_way_ticket_open_return_workflow(app):
    import json
    c = app.test_client()
    user = as_user(c, "1007")

    # 1. Requester raises Two-way ticket without return details (return is open / decided later)
    ticket_data = {
        "trip_type": "two_way",
        "mode": "Flight",
        "from": "Mumbai - Chhatrapati Shivaji Maharaj International Airport (BOM)",
        "to": "Goa - Dabolim Airport (GOI)",
        "travel_date": "2026-12-01",
        "travel_pref": "Morning flight",
        "return_from": "",
        "return_to": "",
        "return_date": "",
        "return_pref": "",
        "remarks": "Conference visit"
    }
    ticket_note = f"Travel Mode: Flight\nJourney Type: Two way (Round trip)\nOnward Journey: Mumbai -> Goa on 2026-12-01 (Morning flight)\nReturn Journey: Open / To be decided later\n<!--TICKET_DATA:{json.dumps(ticket_data)}-->\n<!--TRAVEL_MODE:Flight-->"

    res = submit(user, guests=1, start=3, end=5, need_vehicle="0", need_ticket="1", travel_mode="Flight", ticket_note=ticket_note)
    assert res.status_code == 302
    req = latest()
    assert req.need_ticket is True
    assert req.is_two_way_ticket is True
    assert "Return: Open" in req.clean_ticket_note

    # Approvals: reporting manager -> HOD -> Admin Head
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)

    req = latest()
    assert req.status == "approved"

    # 2. Desk arranges rooms and onward ticket, leaving return ticket open
    room_101 = Room.query.filter_by(room_no="101").first()
    desk = as_user(c, "1004")
    arr_data = arrange_form(req, [room_101])
    arr_data.update({
        "onward_ticket_arrangement": "Flight 6E-204, PNR: ABC123, Dep 08:30",
        "return_ticket_arrangement": "",  # Open!
        "ticket_ret_from": "",
        "ticket_ret_to": "",
        "ticket_ret_date": "",
    })
    res_arrange = desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arr_data)
    assert res_arrange.status_code == 302
    req = latest()
    assert req.status == "arranged_pending"
    assert "Open (Pending return booking)" in req.ticket_arrangement
    assert req.ticket_arr_data.get("return_status") == "open"
    assert "Flight 6E-204" in req.clean_ticket_arrangement

    # 3. Admin Head approves arrangement
    ah = as_user(c, "1003")
    ah.post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve", "remarks": "Approved onward"})
    req = latest()
    assert req.status == "arranged"

    # 4. Later, Desk updates the return ticket details
    arr_data_update = arrange_form(req, [room_101])
    arr_data_update.update({
        "onward_ticket_arrangement": "Flight 6E-204, PNR: ABC123, Dep 08:30",
        "return_ticket_arrangement": "Flight 6E-509, PNR: XYZ789, Dep 19:15",
        "ticket_ret_from": "Goa - Dabolim Airport (GOI)",
        "ticket_ret_to": "Mumbai - Chhatrapati Shivaji Maharaj International Airport (BOM)",
        "ticket_ret_date": "2026-12-05",
    })
    res_update = desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arr_data_update)
    assert res_update.status_code == 302
    req = latest()
    assert req.ticket_arr_data.get("return_status") == "arranged"
    assert "Flight 6E-509" in req.clean_ticket_arrangement


def test_site_access_notify_and_arrangement_dispatch(app, monkeypatch):
    """Test site-specific access grants, direct email subject type, and arrangement notification routing:
       - Reception gets notified on all confirmed arrangements for that site.
       - Guest house owner gets notified only when their guest house is booked.
       - Hotel owner gets notified only when their hotel is booked.
    """
    c = app.test_client()
    from core.models import AppGrant, Site
    from modules.guest_house.models import GuestHouse, Hotel
    from core.access import holder_emails

    sent_emails = []

    def fake_send_mail(recipients, subject, plain_body="", html_body=None, sender=None, cc=None, attachments=None):
        sent_emails.append({
            "recipients": recipients,
            "subject": subject,
            "plain_body": plain_body,
            "html_body": html_body,
            "cc": cc,
            "attachments": attachments,
        })
        return True

    import modules.guest_house.views as gh_views
    import core.notify as core_notify
    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)

    site1 = Site.query.filter_by(code="SITE1").first() or Site.query.first()
    site2 = Site.query.filter(Site.id != site1.id).first()
    if not site2:
        site2 = Site(code="SITE2", name="Site Two")
        db.session.add(site2)
        db.session.commit()

    # Create two guest houses on different sites
    gh1 = GuestHouse.query.filter_by(site_id=site1.id).first()
    if not gh1:
        gh1 = GuestHouse(name="Site1 Guest House", site_id=site1.id, is_active=True)
        db.session.add(gh1)
    gh1.email = "gh1.caretaker@test.com"

    gh2 = GuestHouse(name="Site2 Guest House", site_id=site2.id, is_active=True, email="gh2.caretaker@test.com")
    db.session.add(gh2)

    # Create two hotels
    hotel1 = Hotel(name="Hotel Grand One", city="City1", email="grandone@hotel.com", is_active=True, site_id=site1.id)
    hotel2 = Hotel(name="Hotel Royal Two", city="City2", email="royaltwo@hotel.com", is_active=True, site_id=site2.id)
    db.session.add_all([hotel1, hotel2])
    db.session.commit()

    # Configure AppGrant: reception for site1 with direct email
    db.session.add(AppGrant(app_code="guest_house", permission="reception", subject_type="email",
                            subject_value="site1.reception@test.com", site_id=site1.id))
    # Configure AppGrant: additional caretaker for gh1
    db.session.add(AppGrant(app_code="guest_house", permission=f"notify_gh_{gh1.id}", subject_type="email",
                            subject_value="extra.gh1@test.com", site_id=site1.id))
    # Configure AppGrant: additional email for hotel1
    db.session.add(AppGrant(app_code="guest_house", permission=f"notify_hotel_{hotel1.id}", subject_type="email",
                            subject_value="extra.hotel1@test.com", site_id=site1.id))
    db.session.commit()

    # Verify holder_emails isolation by site
    site1_reception = holder_emails("guest_house", "reception", site_id=site1.id)
    assert "site1.reception@test.com" in site1_reception
    site2_reception = holder_emails("guest_house", "reception", site_id=site2.id)
    assert "site1.reception@test.com" not in site2_reception

    # Create request at site1 booking room in gh1 (no vehicle or food required)
    res = submit(as_user(c, "1007"), guests=1, need_guest_house="1", need_hotel="0", need_vehicle="0", need_food="0")
    assert res.status_code == 302
    req = latest()
    req.site_id = site1.id
    db.session.commit()

    # Fast forward approvals
    sent_emails.clear()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)
    req = latest()
    assert req.status == "approved"

    # Verify Admin Desk notification email includes site-specific Admin Desk link
    desk_mails = [m for m in sent_emails if "approved - arrangement needed" in m["subject"]]
    assert desk_mails
    expected_desk_path = f"/apps/guest_house/desk?site_id={site1.id}"
    assert expected_desk_path in desk_mails[0]["plain_body"]
    assert expected_desk_path in (desk_mails[0]["html_body"] or "")

    # Verify opening /apps/guest_house/desk?site_id=<id> switches to that site's Admin Desk
    admin_client = as_user(c, "admin")  # superadmin
    res_s2 = admin_client.get(f"/apps/guest_house/desk?site_id={site2.id}")
    assert res_s2.status_code == 200
    assert site2.name in res_s2.get_data(as_text=True)
    res_s1 = admin_client.get(f"/apps/guest_house/desk?site_id={site1.id}")
    assert res_s1.status_code == 200
    assert site1.name in res_s1.get_data(as_text=True)

    # Also verify a desk user granted desk permission on site2 opens site2's desk via ?site_id=<site2.id>
    db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="employee",
                            subject_value="1004", site_id=site2.id))
    db.session.commit()
    desk_client = as_user(c, "1004")
    res_d2 = desk_client.get(f"/apps/guest_house/desk?site_id={site2.id}")
    assert res_d2.status_code == 200
    assert site2.name in res_d2.get_data(as_text=True)
    res_d1 = desk_client.get(f"/apps/guest_house/desk?site_id={site1.id}")
    assert res_d1.status_code == 200
    assert site1.name in res_d1.get_data(as_text=True)

    # Arrange at gh1
    room = Room.query.filter_by(guest_house_id=gh1.id, is_active=True).first()
    if not room:
        room = Room(guest_house_id=gh1.id, room_no="G101", capacity=2, site_id=site1.id, is_active=True)
        db.session.add(room)
        db.session.commit()

    desk = as_user(c, "1004")
    res_arr = desk.post(f"/apps/guest_house/requests/{req.id}/arrange", data=arrange_form(req, [room]))
    assert res_arr.status_code == 302
    req = latest()
    assert req.status == "arranged_pending"

    sent_emails.clear()

    # Admin Head approves arrangement
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve"})
    req = latest()
    assert req.status == "arranged"

    # Verify notifications sent:
    all_notified_recipients = [
        (r.email if hasattr(r, "email") else str(r))
        for call in sent_emails
        for r in (list(call["recipients"] or []) + list(call.get("cc") or []))
    ]

    # 1. Reception for site1 was notified (in CC of confirmation email)
    assert "site1.reception@test.com" in all_notified_recipients

    # 2. GH1 emails (primary + extra grant) were notified
    assert "gh1.caretaker@test.com" in all_notified_recipients
    assert "extra.gh1@test.com" in all_notified_recipients

    # 3. GH2 and Hotels (not booked) were NOT notified
    assert "gh2.caretaker@test.com" not in all_notified_recipients
    assert "grandone@hotel.com" not in all_notified_recipients
    assert "royaltwo@hotel.com" not in all_notified_recipients


def test_admin_ticket_upload_and_email_attachments(app, monkeypatch):
    """Admin desk can upload travel ticket files for both one-way and two-way journeys,
       and uploaded tickets are attached to confirmation emails sent to the user and guests."""
    c = app.test_client()
    sent_emails = []

    def fake_send_mail(recipients, subject, plain_body="", html_body=None, sender=None, cc=None, attachments=None):
        sent_emails.append({
            "recipients": recipients,
            "subject": subject,
            "plain_body": plain_body,
            "html_body": html_body,
            "cc": cc,
            "attachments": attachments or [],
        })
        return True

    import modules.guest_house.views as gh_views
    import core.notify as core_notify
    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)

    room_101 = Room.query.filter_by(room_no="101").one()

    import json
    # --- Case 1: One-way travel ticket upload ---
    td1 = {"trip_type": "one_way", "mode": "Flight", "from": "Mumbai (BOM)", "to": "Goa (GOI)", "travel_date": "2026-12-10"}
    tn1 = f"Travel Mode: Flight\nJourney Type: One way\n<!--TICKET_DATA:{json.dumps(td1)}-->\n<!--TRAVEL_MODE:Flight-->"
    res1 = submit(as_user(c, "1007"), guests=1, need_guest_house="1", need_hotel="0",
                  need_vehicle="0", need_food="0", need_ticket="1", travel_mode="Flight", ticket_note=tn1,
                  g_email=["guest.oneway@example.com"],
                  g_age=["30"], g_aadhaar=[(io.BytesIO(b"%PDF-1.4 aadhaar"), "aadhaar.pdf")])
    assert res1.status_code == 302
    req1 = latest()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req1.id)
    req1 = latest()
    assert req1.status == "approved"

    desk = as_user(c, "1004")
    # Simulate a validation error on first submit (missing stay_type) while uploading ticket_file
    bad_arr1 = arrange_form(req1, [room_101])
    bad_arr1.pop(f"g{req1.guests[0].id}_stay_type", None)
    bad_arr1.pop(f"g{req1.guests[0].id}_room_id", None)
    bad_arr1["ticket_arrangement"] = "Air India AI-661 PNR: ONEWAY1"
    bad_arr1["ticket_file"] = (io.BytesIO(b"%PDF-1.4 oneway ticket"), "oneway_boarding.pdf")
    res_bad = desk.post(f"/apps/guest_house/requests/{req1.id}/arrange",
                        data=bad_arr1, content_type="multipart/form-data")
    assert res_bad.status_code == 200
    bad_html = res_bad.get_data(as_text=True)
    assert 'name="pending_onward_files"' in bad_html
    import re, html as html_mod
    m_pend = re.search(r'name="pending_onward_files"\s+value="([^"]+)"', bad_html)
    assert m_pend
    pending_json = html_mod.unescape(m_pend.group(1))

    # Resubmit after fixing validation error WITHOUT re-uploading the file
    arr1 = arrange_form(req1, [room_101])
    arr1["ticket_arrangement"] = "Air India AI-661 PNR: ONEWAY1"
    arr1["pending_onward_files"] = pending_json
    res_arr1 = desk.post(f"/apps/guest_house/requests/{req1.id}/arrange",
                         data=arr1, content_type="multipart/form-data")
    assert res_arr1.status_code == 302
    req1 = latest()
    assert req1.status == "arranged_pending"
    assert len(req1.onward_ticket_files) == 1
    assert req1.onward_ticket_files[0]["name"] == "oneway_boarding.pdf"

    # Admin Head approves -> check attachments & full team CC in confirmation mail
    from core.models import AppGrant
    db.session.add(AppGrant(app_code="guest_house", permission="hrhead", subject_type="employee",
                            subject_value="1002", site_id=req1.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="hrhead", subject_type="email",
                            subject_value="hr.head@example.com", site_id=req1.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="email",
                            subject_value="admindesk.site@example.com", site_id=req1.site_id))
    db.session.commit()

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req1.id}/arrangement-decide", data={"action": "approve"})
    req1 = latest()
    assert req1.status == "arranged"

    conf_mails = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert len(conf_mails) == 1
    m1 = conf_mails[0]
    assert "guest.oneway@example.com" in m1["recipients"]
    cc_emails = {(x.email if hasattr(x, "email") else str(x)).lower() for x in (m1["cc"] or [])}
    for emp_id in ("1007", "1006", "1005", "1003", "1004", "1002"):
        emp = db.session.get(Employee, emp_id)
        assert emp.email.lower() in cc_emails, f"Missing {emp_id} ({emp.email}) from CC: {cc_emails}"
    assert "hr.head@example.com" in cc_emails
    assert "admindesk.site@example.com" in cc_emails
    att_names = [a["filename"] for a in m1["attachments"]]
    assert "oneway_boarding.pdf" in att_names

    # --- Case 2: Two-way travel ticket upload (onward first, return later) ---
    td2 = {"trip_type": "two_way", "mode": "Flight", "from": "Mumbai (BOM)", "to": "Goa (GOI)",
           "travel_date": "2026-12-12", "return_from": "", "return_to": "", "return_date": ""}
    tn2 = f"Travel Mode: Flight\nJourney Type: Two way (Round trip)\n<!--TICKET_DATA:{json.dumps(td2)}-->\n<!--TRAVEL_MODE:Flight-->"
    res2 = submit(as_user(c, "1007"), guests=1, start=10, end=12, need_guest_house="1", need_hotel="0",
                  need_vehicle="0", need_food="0", need_ticket="1", travel_mode="Flight", ticket_note=tn2,
                  g_email=["guest.twoway@example.com"],
                  g_age=["32"], g_aadhaar=[(io.BytesIO(b"%PDF-1.4 aadhaar"), "aadhaar2.pdf")])
    assert res2.status_code == 302
    req2 = latest()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req2.id)
    req2 = latest()
    assert req2.status == "approved"

    arr2 = arrange_form(req2, [room_101])
    arr2.update({
        "onward_ticket_arrangement": "IndiGo 6E-204 PNR: ONW222",
        "return_ticket_arrangement": "",
        "onward_ticket_file": (io.BytesIO(b"%PDF-1.4 onward pdf"), "onward_ticket.pdf"),
    })
    res_arr2 = desk.post(f"/apps/guest_house/requests/{req2.id}/arrange",
                         data=arr2, content_type="multipart/form-data")
    assert res_arr2.status_code == 302
    req2 = latest()
    assert len(req2.onward_ticket_files) == 1
    assert len(req2.return_ticket_files) == 0

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req2.id}/arrangement-decide", data={"action": "approve"})
    req2 = latest()
    assert req2.status == "arranged"
    conf2_v1 = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert conf2_v1
    assert [a["filename"] for a in conf2_v1[0]["attachments"]] == ["onward_ticket.pdf"]

    # Later Admin uploads the return ticket too
    arr2_ret = arrange_form(req2, [room_101])
    arr2_ret.update({
        "onward_ticket_arrangement": "IndiGo 6E-204 PNR: ONW222",
        "return_ticket_arrangement": "IndiGo 6E-509 PNR: RET555",
        "ticket_ret_from": "Goa (GOI)",
        "ticket_ret_to": "Mumbai (BOM)",
        "ticket_ret_date": "2026-12-15",
        "return_ticket_file": (io.BytesIO(b"%PDF-1.4 return pdf"), "return_ticket.pdf"),
    })
    res_arr2_ret = desk.post(f"/apps/guest_house/requests/{req2.id}/arrange",
                             data=arr2_ret, content_type="multipart/form-data")
    assert res_arr2_ret.status_code == 302
    req2 = latest()
    assert len(req2.onward_ticket_files) == 1
    assert len(req2.return_ticket_files) == 1

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req2.id}/arrangement-decide", data={"action": "approve"})
    req2 = latest()
    assert req2.status == "arranged"
    conf2_v2 = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert conf2_v2
    att2_names = [a["filename"] for a in conf2_v2[0]["attachments"]]
    assert "onward_ticket.pdf" in att2_names and "return_ticket.pdf" in att2_names

    # Verify core.mail.send_mail attaches files properly onto EmailMessage when SMTP is invoked
    from core.mail import send_mail as real_send_mail
    captured_msgs = []

    class DummySMTP:
        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def send_message(self, msg, to_addrs=None): captured_msgs.append(msg)

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", DummySMTP)
    app.config["SMTP_SERVER"] = "smtp.example.com"
    ok = real_send_mail(["user@example.com"], "Tickets", "Attached", html_body="<p>Attached</p>",
                        attachments=conf2_v2[0]["attachments"])
    assert ok and len(captured_msgs) == 1
    attached_filenames = [part.get_filename() for part in captured_msgs[0].iter_attachments()]
    assert "onward_ticket.pdf" in attached_filenames and "return_ticket.pdf" in attached_filenames


def test_unit_head_excluded_from_arrangement_cc(app, monkeypatch):
    """Unit Head must NOT be in CC when the arrangement confirmation mail is sent, even for hotel bookings."""
    from core.models import AppGrant
    from modules.guest_house.models import Hotel
    import modules.guest_house.views as gh_views
    import core.notify as core_notify

    sent_emails = []

    def fake_send_mail(recipients, subject, body, html_body=None, cc=None, attachments=None, **kw):
        sent_emails.append({
            "recipients": recipients,
            "subject": subject,
            "cc": cc,
        })
        return True

    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)

    c = app.test_client()
    res = submit(as_user(c, "1007"), guests=1, need_guest_house="0", need_hotel="1",
                 need_vehicle="0", need_food="0", need_ticket="0",
                 g_email=["hotel.guest@example.com"])
    assert res.status_code == 302
    req = latest()

    # Approvers include 1006 -> 1005 -> 1003 (Admin Head) -> 1001 (Unit Head for hotel stays)
    for approver in ("1006", "1005", "1003", "1001"):
        decide(as_user(c, approver), req.id)
    req = latest()
    assert req.status == "approved"

    hotel = Hotel(name="Grand Test", city="City", email="hotel.booking@example.com",
                  is_active=True, site_id=req.site_id)
    db.session.add(hotel)
    db.session.add(AppGrant(app_code="guest_house", permission="hrhead", subject_type="employee",
                            subject_value="1002", site_id=req.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="hrhead", subject_type="email",
                            subject_value="hr.head@example.com", site_id=req.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="email",
                            subject_value="admindesk.site@example.com", site_id=req.site_id))
    db.session.commit()

    gst = req.guests[0]
    p = f"g{gst.id}_"
    arr = {
        "action": "finalize",
        "food_arrangement": "",
        "ticket_arrangement": "",
        "desk_remarks": "Hotel confirmed",
        p + "arrival": gst.arrival.strftime("%Y-%m-%dT%H:%M"),
        p + "departure": gst.departure.strftime("%Y-%m-%dT%H:%M"),
        p + "stay_type": "hotel",
        p + "hotel_id": str(hotel.id),
        p + "room_id": "",
        p + "remarks": "",
    }
    res_arr = as_user(c, "1004").post(f"/apps/guest_house/requests/{req.id}/arrange", data=arr)
    assert res_arr.status_code == 302
    assert latest().status == "arranged_pending"

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve"})
    assert latest().status == "arranged"

    conf_mails = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert len(conf_mails) == 1
    m = conf_mails[0]
    assert "hotel.guest@example.com" in m["recipients"]
    cc_emails = {(x.email if hasattr(x, "email") else str(x)).lower() for x in (m["cc"] or [])}

    unit_head = db.session.get(Employee, "1001")
    assert unit_head.email.lower() not in cc_emails, f"Unit Head ({unit_head.email}) must not be in CC: {cc_emails}"

    for emp_id in ("1007", "1006", "1005", "1003", "1004", "1002"):
        emp = db.session.get(Employee, emp_id)
        assert emp.email.lower() in cc_emails, f"Missing {emp_id} ({emp.email}) from CC: {cc_emails}"
    assert "hr.head@example.com" in cc_emails
    assert "admindesk.site@example.com" in cc_emails


def test_arrangement_mail_includes_stay_address_and_phone(app, monkeypatch):
    """Arrangement approval & confirmation emails (HTML + plain text) must include Guest House and Hotel addresses and phone numbers."""
    from modules.guest_house.models import GuestHouse, Hotel
    import modules.guest_house.views as gh_views
    import core.notify as core_notify

    sent_emails = []

    def fake_send_mail(recipients, subject, body, html_body=None, cc=None, attachments=None, **kw):
        sent_emails.append({
            "recipients": recipients,
            "subject": subject,
            "body": body or "",
            "html_body": html_body or "",
        })
        return True

    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)

    c = app.test_client()
    res = submit(as_user(c, "1007"), guests=2, need_guest_house="1", need_hotel="1",
                 other_note="1 guest in GH, 1 guest in Hotel",
                 need_vehicle="0", need_food="0", need_ticket="0",
                 g_email=["g1.stay@example.com", "g2.stay@example.com"])
    assert res.status_code == 302
    req = latest()

    for approver in ("1006", "1005", "1003", "1001"):
        decide(as_user(c, approver), req.id)
    req = latest()
    assert req.status == "approved"

    gh = GuestHouse.query.first()
    gh.address = "Plot 12, JSW Township"
    gh.contact_phone = "02357-245678"
    room = Room.query.filter_by(guest_house_id=gh.id).first()

    hotel = Hotel(name="Ocean Crest Hotel", city="Ratnagiri", address="MG Road, Near Harbour",
                  phone="02352-998877", email="res@oceancrest.example.com",
                  is_active=True, site_id=req.site_id)
    db.session.add(hotel)
    db.session.commit()

    g1, g2 = req.guests[0], req.guests[1]
    arr = {
        "action": "finalize",
        "food_arrangement": "",
        "ticket_arrangement": "",
        "desk_remarks": "Assigned stays",
        f"g{g1.id}_arrival": g1.arrival.strftime("%Y-%m-%dT%H:%M"),
        f"g{g1.id}_departure": g1.departure.strftime("%Y-%m-%dT%H:%M"),
        f"g{g1.id}_stay_type": "guest_house",
        f"g{g1.id}_room_id": str(room.id),
        f"g{g1.id}_hotel_id": "",
        f"g{g1.id}_remarks": "",
        f"g{g2.id}_arrival": g2.arrival.strftime("%Y-%m-%dT%H:%M"),
        f"g{g2.id}_departure": g2.departure.strftime("%Y-%m-%dT%H:%M"),
        f"g{g2.id}_stay_type": "hotel",
        f"g{g2.id}_room_id": "",
        f"g{g2.id}_hotel_id": str(hotel.id),
        f"g{g2.id}_remarks": "",
    }
    sent_emails.clear()
    res_arr = as_user(c, "1004").post(f"/apps/guest_house/requests/{req.id}/arrange", data=arr)
    assert res_arr.status_code == 302
    assert latest().status == "arranged_pending"

    approval_mails = [m for m in sent_emails if "Arrangement Approval Needed" in m["subject"]]
    assert approval_mails
    app_html = approval_mails[0]["html_body"]
    assert "Plot 12, JSW Township" in app_html
    assert "02357-245678" in app_html
    assert "MG Road, Near Harbour" in app_html
    assert "02352-998877" in app_html

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve"})
    assert latest().status == "arranged"

    conf_mails = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert len(conf_mails) == 1
    m = conf_mails[0]
    for expected in ("Plot 12, JSW Township", "02357-245678", "MG Road, Near Harbour, Ratnagiri", "02352-998877"):
        assert expected in m["html_body"], f"Missing {expected!r} in arrangement HTML mail"
        assert expected in m["body"], f"Missing {expected!r} in arrangement plain-text mail"


def test_app_branded_as_guest_requisition_form(app):
    """App display name, breadcrumbs, and page titles use 'Guest Requisition Form' rather than 'Guest House'."""
    c = app.test_client()
    home_html = as_user(c, "1003").get("/").get_data(as_text=True)
    assert "Guest Requisition Form" in home_html
    assert "Guest House" not in home_html

    dash_html = as_user(c, "1003").get("/apps/guest_house/", follow_redirects=True).get_data(as_text=True)
    assert "<title>Guest Requisition Form dashboard · One Nest</title>" in dash_html
    assert "/ Guest Requisition Form</div>" in dash_html

    appr_html = as_user(c, "1003").get("/apps/guest_house/approvals").get_data(as_text=True)
    assert "<title>Guest Requisition Form approvals · One Nest</title>" in appr_html

    rep_html = as_user(c, "1003").get("/apps/guest_house/reports").get_data(as_text=True)
    assert "<title>Guest Requisition Form reports · One Nest</title>" in rep_html

    apps_html = as_user(c, "admin").get("/admin/apps").get_data(as_text=True)
    assert "<h3>Guest Requisition Form</h3>" in apps_html

    cfg_html = as_user(c, "admin").get("/admin/apps/guest_house").get_data(as_text=True)
    assert "<title>Guest Requisition Form configuration · One Nest</title>" in cfg_html
    assert "<h1>Guest Requisition Form - configuration</h1>" in cfg_html


def test_datetime_picker_assets_served(app):
    """Custom datetime-local picker CSS & JS (commit + auto-close on minute click) are served cleanly."""
    c = app.test_client()
    form_html = as_user(c, "1007").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "app.css?v=20261224_1" in form_html
    assert "app.js?v=20261224_1" in form_html
    assert "jsw_infrastructure.png" in form_html
    assert form_html.index("jsw_infrastructure.png") < form_html.index("<span>One Nest</span>")

    login_html = app.test_client().get("/login").get_data(as_text=True)
    assert "jsw_infrastructure.png" in login_html

    logo_res = c.get("/static/img/jsw_infrastructure.png")
    assert logo_res.status_code == 200
    assert logo_res.data[:8] == b"\x89PNG\r\n\x1a\n"

    css_res = c.get("/static/css/app.css")
    assert css_res.status_code == 200
    assert ".dtp-pop" in css_res.get_data(as_text=True)

    js_res = c.get("/static/js/app.js")
    assert js_res.status_code == 200
    js_txt = js_res.get_data(as_text=True)
    assert "wireDateTime" in js_txt
    assert "data-dtp-min" in js_txt
    assert "closeDtp();" in js_txt


def test_approval_emails_include_no_mobile_note(app, monkeypatch):
    """All approve/reject emails (workflow steps & Admin Head arrangement approval) include the no-mobile note."""
    import core.approvals as core_approvals
    import modules.guest_house.views as gh_views

    sent_emails = []

    def fake_send_mail(recipients, subject, body, html_body=None, cc=None, attachments=None, **kw):
        sent_emails.append({
            "subject": subject,
            "body": body or "",
            "html_body": html_body or "",
        })
        return True

    monkeypatch.setattr(core_approvals, "send_mail", fake_send_mail)
    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)

    c = app.test_client()
    res = submit(as_user(c, "1007"), guests=1, need_guest_house="1", need_hotel="0",
                 need_vehicle="0", need_food="0", need_ticket="0")
    assert res.status_code == 302
    req = latest()

    workflow_mails = [m for m in sent_emails if "Approval needed:" in m["subject"]]
    assert workflow_mails
    for m in workflow_mails:
        assert "cannot be approved or rejected from a mobile device" in m["body"]
        assert "cannot be approved or rejected from a mobile device" in m["html_body"]

    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)
    assert latest().status == "approved"

    room_101 = Room.query.filter_by(room_no="101").one()
    sent_emails.clear()
    res_arr = as_user(c, "1004").post(
        f"/apps/guest_house/requests/{req.id}/arrange",
        data=arrange_form(req, [room_101]),
    )
    assert res_arr.status_code == 302

    arr_mails = [m for m in sent_emails if "Arrangement Approval Needed" in m["subject"]]
    assert arr_mails
    for m in arr_mails:
        assert "cannot be approved or rejected from a mobile device" in m["body"]
        assert "cannot be approved or rejected from a mobile device" in m["html_body"]


def test_arrangement_mail_never_sent_to_unit_head_in_any_case(app, monkeypatch):
    """Arrangement approval & confirmation emails must NEVER go to Unit Head (even if requester, hrhead, desk, or admin)."""
    from core.models import AppGrant
    import core.approvals as core_approvals
    import modules.guest_house.views as gh_views
    import core.notify as core_notify

    sent_emails = []

    def fake_send_mail(recipients, subject, body, html_body=None, cc=None, attachments=None, **kw):
        sent_emails.append({
            "recipients": recipients or [],
            "subject": subject,
            "cc": cc or [],
        })
        return True

    monkeypatch.setattr(core_approvals, "send_mail", fake_send_mail)
    monkeypatch.setattr(gh_views, "send_mail", fake_send_mail)
    monkeypatch.setattr(core_notify, "send_mail", fake_send_mail)

    c = app.test_client()
    unit_head = db.session.get(Employee, "1001")
    unit_head.designation = "VP & Unit Head - Jaigarh"
    db.session.add(AppGrant(app_code="guest_house", permission="hrhead", subject_type="employee",
                            subject_value="1001", site_id=unit_head.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="email",
                            subject_value=unit_head.email, site_id=unit_head.site_id))
    db.session.add(AppGrant(app_code="guest_house", permission="admin", subject_type="employee",
                            subject_value="1001", site_id=unit_head.site_id))
    db.session.commit()

    # Even when Unit Head submits a request without guest email
    res = submit(as_user(c, "1001"), guests=1, need_guest_house="1", need_hotel="0",
                 need_vehicle="0", need_food="0", need_ticket="0", g_email=[""])
    assert res.status_code == 302
    req = latest()
    assert req.status == "approved"  # top of org chart

    room_101 = Room.query.filter_by(room_no="101").one()
    sent_emails.clear()
    res_arr = as_user(c, "1004").post(
        f"/apps/guest_house/requests/{req.id}/arrange",
        data=arrange_form(req, [room_101]),
    )
    assert res_arr.status_code == 302

    def _all_emails(mail_list):
        out = set()
        for m in mail_list:
            for item in (m["recipients"] + m["cc"]):
                em = (getattr(item, "email", None) if hasattr(item, "email") else str(item)) or ""
                if em:
                    out.add(em.strip().lower())
        return out

    arr_appr_mails = [m for m in sent_emails if "Arrangement Approval Needed" in m["subject"]]
    assert arr_appr_mails
    assert unit_head.email.lower() not in _all_emails(arr_appr_mails)

    sent_emails.clear()
    as_user(c, "1003").post(f"/apps/guest_house/requests/{req.id}/arrangement-decide", data={"action": "approve"})
    assert latest().status == "arranged"

    conf_mails = [m for m in sent_emails if "arrangements confirmed" in m["subject"]]
    assert conf_mails
    all_conf_targets = _all_emails(conf_mails)
    assert unit_head.email.lower() not in all_conf_targets
    assert db.session.get(Employee, "1003").email.lower() in all_conf_targets
    assert db.session.get(Employee, "1004").email.lower() in all_conf_targets


def test_food_condition_and_multiselect_conditions(app):
    """Approval chart supports multiselect conditions including 'Only if: Food arrangement requested'."""
    c = app.test_client()
    cfg_url = "/admin/apps/guest_house?tab=approvals"
    html = as_user(c, "admin").get(cfg_url).get_data(as_text=True)
    assert 'name="condition" value="needs_food"' in html
    assert "Only if: Food arrangement requested" in html

    top_node = ApprovalNode.query.filter_by(app_code="guest_house", parent_id=None).first()
    res = as_user(c, "admin").post(cfg_url, data={
        "action": "update",
        "node_id": top_node.id,
        "label": top_node.label,
        "parent_id": "",
        "condition": ["needs_hotel", "needs_food"],
    })
    assert res.status_code == 302
    db.session.refresh(top_node)
    assert top_node.condition_list == ["needs_hotel", "needs_food"]

    updated_html = as_user(c, "admin").get(cfg_url).get_data(as_text=True)
    assert "Only if: Hotel requested" in updated_html
    assert "Only if: Food arrangement requested" in updated_html

    # Requester 1005 is HOD; only top_node sits above them.
    emp_1005 = db.session.get(Employee, "1005")
    assert len(approvals.plan("guest_house", emp_1005, {"needs_hotel": False, "needs_food": False})) == 1  # Admin Head only
    plan_food = approvals.plan("guest_house", emp_1005, {"needs_hotel": False, "needs_food": True})
    assert [r["label"] for r in plan_food] == ["Admin Head approval", top_node.label]

    # End-to-end submission with need_food=1 triggers the conditional node; need_food=0 skips it
    from core.models import ApprovalTask
    res_food = submit(as_user(c, "1005"), guests=1, need_guest_house="1", need_hotel="0",
                      need_vehicle="0", need_food="1", need_ticket="0")
    assert res_food.status_code == 302
    req_food = latest()
    tasks_food = ApprovalTask.query.filter_by(app_code="guest_house", ref_id=req_food.id).all()
    assert top_node.label in [t.label for t in tasks_food]

    res_nofood = submit(as_user(c, "1005"), guests=1, need_guest_house="1", need_hotel="0",
                        need_vehicle="0", need_food="0", need_ticket="0")
    assert res_nofood.status_code == 302
    req_nofood = latest()
    tasks_nofood = ApprovalTask.query.filter_by(app_code="guest_house", ref_id=req_nofood.id).all()
    assert top_node.label not in [t.label for t in tasks_nofood]


def test_requirement_visibility_checkboxes(app):
    """Admin Settings checkboxes show/hide Guest house, Hotel, Vehicle, Food, and Ticket in the form UI per site."""
    from core.models import Site
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()

    c = app.test_client()
    with c.session_transaction() as s:
        s["emp_id"] = "admin"
        s["active_site_id"] = site_dhr.id

    settings_url = "/admin/apps/guest_house?tab=settings"
    cfg_html = c.get(settings_url).get_data(as_text=True)
    for key in ("show_guest_house", "show_hotel", "show_vehicle", "show_food", "show_ticket"):
        assert f'type="checkbox" name="{key}"' in cfg_html

    # Uncheck Hotel and Food for Dharamtar only
    res_save = c.post(settings_url, data={
        "enabled": "1",
        "request_prefix": "GR",
        "max_guests": "25",
        "max_stay_days": "30",
        "min_notice_hours": "0",
        "allow_backdated": "0",
        "notify_desk_on_submit": "0",
        "show_guest_house": "1",
        "show_vehicle": "1",
        "show_ticket": "1",
    })
    assert res_save.status_code == 302

    # Dharamtar user does not see Hotel or Food in UI
    dhr_user = Employee(employee_id="DHR1", name="Dharamtar User", department="HR & Admin",
                        site_id=site_dhr.id, status="Active", source="manual")
    db.session.add(dhr_user)
    db.session.commit()

    form_dhr = as_user(c, "DHR1").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "Guest house required?" in form_dhr
    assert "Vehicle required?" in form_dhr
    assert "Travel ticket?" in form_dhr
    assert "Hotel stay required?" not in form_dhr
    assert "Food arrangement?" not in form_dhr

    # Jaigarh user still sees all 5 requirement rows
    form_jgd = as_user(c, "1007").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "Hotel stay required?" in form_jgd
    assert "Food arrangement?" in form_jgd

    # Server ignores hidden Hotel/Food flags even if posted
    res_post = submit(as_user(c, "1007"), guests=1, need_guest_house="1", need_hotel="1",
                      need_vehicle="0", need_food="1", need_ticket="0")
    # 1007 is on Jaigarh so need_hotel=1 works there (needs remark only if both)
    assert res_post.status_code == 200  # split remark required on Jaigarh

    # Add approval node on Dharamtar so DHR1 can submit
    db.session.add(ApprovalNode(app_code="guest_house", site_id=site_dhr.id, label="DHR Admin",
                                entry_all=True, members=[db.session.get(Employee, "1003")]))
    db.session.commit()
    res_dhr_post = submit(as_user(c, "DHR1"), guests=1, need_guest_house="1", need_hotel="1",
                          need_vehicle="0", need_food="1", need_ticket="0")
    assert res_dhr_post.status_code == 302
    req_dhr = latest()
    assert req_dhr.need_guest_house is True
    assert req_dhr.need_hotel is False
    assert req_dhr.need_food is False


def test_arrange_round_trip_and_no_stay_dropdown(app):
    """Arrange form includes 'Round trip' in Trip dropdown and hides stay dropdown only when GH and Hotel are both No."""
    c = app.test_client()

    # Case 1: Both Guest house = No and Hotel = No (Vehicle-only request)
    res = submit(as_user(c, "1007"), guests=1, need_guest_house="0", need_hotel="0",
                 need_vehicle="1", vehicle_note="Round trip pickup", need_food="0", need_ticket="0")
    assert res.status_code == 302
    req = latest()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req.id)
    req = latest()
    assert req.status == "approved"

    arr_html = as_user(c, "1004").get(f"/apps/guest_house/requests/{req.id}/arrange").get_data(as_text=True)
    assert "<option >Round trip</option>" in arr_html or ">Round trip</option>" in arr_html
    gst = req.guests[0]
    p = f"g{gst.id}_"
    assert f'<select name="{p}stay_type"' not in arr_html
    assert "Not required" in arr_html
    assert f'<select name="{p}room_id"' not in arr_html
    assert f'<select name="{p}hotel_id"' not in arr_html

    # Save arrangement with Round trip hired vehicle
    res_save = as_user(c, "1004").post(f"/apps/guest_house/requests/{req.id}/arrange", data={
        "action": "finalize",
        "food_arrangement": "",
        "ticket_arrangement": "",
        "desk_remarks": "Vehicle only",
        p + "arrival": gst.arrival.strftime("%Y-%m-%dT%H:%M"),
        p + "departure": gst.departure.strftime("%Y-%m-%dT%H:%M"),
        p + "stay_type": "none",
        p + "remarks": "",
        "t_type": ["Round trip"],
        "t_pickup": ["Plant"],
        "t_drop": ["Station"],
        "t_start": [gst.arrival.strftime("%Y-%m-%dT%H:%M")],
        "t_end": [gst.departure.strftime("%Y-%m-%dT%H:%M")],
        "t_source": ["hired"],
        "t_vehicle": [""],
        "t_vendor": ["ABC Travels"],
        "t_hired_no": ["MH08XY9999"],
        "t_hired_type": ["Innova"],
        "t_driver": ["Ramesh"],
        "t_driver_phone": ["9876543210"],
        "t_cost": ["1500"],
        "t_remarks": [""],
    })
    assert res_save.status_code == 302
    req = latest()
    assert req.status == "arranged_pending"
    assert req.guests[0].stay_type == "none"
    assert req.trips[0].trip_type == "Round trip"

    # Case 2: When Guest house OR Hotel is Yes, stay dropdown IS displayed
    res2 = submit(as_user(c, "1007"), guests=1, need_guest_house="1", need_hotel="0",
                  need_vehicle="0", need_food="0", need_ticket="0")
    assert res2.status_code == 302
    req2 = latest()
    for approver in ("1006", "1005", "1003"):
        decide(as_user(c, approver), req2.id)
    arr_html2 = as_user(c, "1004").get(f"/apps/guest_house/requests/{req2.id}/arrange").get_data(as_text=True)
    assert f'<select name="g{req2.guests[0].id}_stay_type"' in arr_html2


def test_hod_drag_drop_auto_links_employees_and_preserves_other_sites(app):
    from core.models import Site

    with app.app_context():
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        jgd_id, dhr_id = jgd.id, dhr.id
        jgd_snapshot = [(n.id, n.label, n.entry_departments) for n in ApprovalNode.query.filter_by(site_id=jgd_id).order_by(ApprovalNode.id)]

        uh = Employee(employee_id="DHR_UH", name="Sameer", department="Management", designation="Unit Head", site_id=dhr_id, source="staff", status="Active")
        ah = Employee(employee_id="DHR_AH", name="Parimita", department="HR & ADMIN", designation="Admin Head", site_id=dhr_id, source="staff", status="Active")
        hod = Employee(employee_id="4070032", name="SWAPNIL RANDIVE", department="OPERATIONS", designation="Assistant General Manager", site_id=dhr_id, source="staff", status="Active")
        op_staff = Employee(employee_id="DHR_OP1", name="Op Staff", department="OPERATIONS", designation="Officer", site_id=dhr_id, source="staff", status="Active")
        op_assoc = Employee(employee_id="CIPD0001", name="Op Assoc", department="Operations", designation="Helper", site_id=dhr_id, source="associates", status="Inactive")
        db.session.add_all([uh, ah, hod, op_staff, op_assoc])
        db.session.commit()

    admin = as_user(app.test_client(), "admin")
    assert admin.post(f"/switch-site/{dhr_id}").status_code == 302
    url = "/admin/apps/guest_house?tab=approvals"

    # Build Unit Head -> Admin Head -> HOD level (below Admin Head)
    admin.post(url, data={"action": "add", "label": "Unit Head approval"})
    uh_node = ApprovalNode.query.filter_by(site_id=dhr_id, label="Unit Head approval").one()
    uh_node_id = uh_node.id
    admin.post(url, data={"action": "add_member", "node_id": uh_node_id, "employee_id": "DHR_UH"})

    admin.post(url, data={"action": "add", "parent_id": uh_node_id, "label": "Admin Head approval"})
    ah_node = ApprovalNode.query.filter_by(site_id=dhr_id, label="Admin Head approval").one()
    ah_node_id = ah_node.id
    admin.post(url, data={"action": "add_member", "node_id": ah_node_id, "employee_id": "DHR_AH"})

    # Unit Head and Admin Head must NOT auto-attach departments
    db.session.expire_all()
    assert db.session.get(ApprovalNode, uh_node_id).entry_list == []
    assert db.session.get(ApprovalNode, ah_node_id).entry_list == []

    # Add HOD level below Admin Head and drop Swapnil Randive onto it
    admin.post(url, data={"action": "add", "parent_id": ah_node_id})
    hod_node_id = ApprovalNode.query.filter_by(site_id=dhr_id, parent_id=ah_node_id).one().id
    admin.post(url, data={"action": "add_member", "node_id": hod_node_id, "employee_id": "4070032"})

    db.session.expire_all()
    hod_node = db.session.get(ApprovalNode, hod_node_id)
    assert hod_node.label == "HOD - OPERATIONS"
    assert hod_node.entry_list == ["OPERATIONS"]

    # Initially only Staff employee is Active -> only Staff appears & routes under HOD
    resp = admin.get(f"/admin/apps/guest_house/approvals/{hod_node_id}/employees")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["counts"] == {"total": 1, "staff": 1, "associates": 0, "other": 0}
    assert [e["id"] for e in data["employees"]] == ["DHR_OP1"]

    # Activate Associate -> both Staff and Associates appear & auto-route under HOD (even mixed case)
    with app.app_context():
        db.session.get(Employee, "CIPD0001").status = "Active"
        db.session.commit()

    resp2 = admin.get(f"/admin/apps/guest_house/approvals/{hod_node_id}/employees")
    data2 = resp2.get_json()
    assert data2["counts"] == {"total": 2, "staff": 1, "associates": 1, "other": 0}
    assert {e["id"] for e in data2["employees"]} == {"DHR_OP1", "CIPD0001"}

    with app.app_context():
        assoc = db.session.get(Employee, "CIPD0001")
        steps = [r["label"] for r in approvals.plan("guest_house", assoc, {})]
        assert steps == ["HOD - OPERATIONS", "Admin Head approval", "Unit Head approval"]
        # Jaigarh org chart remains completely untouched
        jgd_after = [(n.id, n.label, n.entry_departments) for n in ApprovalNode.query.filter_by(site_id=jgd_id).order_by(ApprovalNode.id)]
        assert jgd_after == jgd_snapshot

    page = admin.get(url).get_data(as_text=True)
    assert "2 employees" in page
    assert "1 Staff" in page and "1 Assoc" in page


def test_multi_site_employee_visibility_and_site_switcher(app):
    from core import access
    from core.models import AppGrant, Site

    with app.app_context():
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        jnpa = Site(code="5120", name="JSW JNPA")
        db.session.add(jnpa)
        emp = Employee(
            employee_id="4050163", name="SAMEER GAYAKWAD", designation="Unit Head",
            department="Management", email="sameer@example.com", site_id=dhr.id, source="manual", status="Active",
        )
        db.session.add(emp)
        db.session.flush()
        db.session.add(AppGrant(app_code="guest_house", permission="desk", subject_type="employee", subject_value="4050163", site_id=jgd.id))
        db.session.commit()
        jgd_id, dhr_id, jnpa_id = jgd.id, dhr.id, jnpa.id

    admin = as_user(app.test_client(), "admin")
    # Assign SAMEER GAYAKWAD to both Jaigarh and Dharamtar via employee edit form
    res = admin.post(f"/admin/employees/4050163", data={
        "name": "SAMEER GAYAKWAD",
        "designation": "Unit Head",
        "department": "Management",
        "email": "sameer@example.com",
        "site_id": str(dhr_id),
        "has_site_ids": "1",
        "site_ids": [str(jgd_id), str(dhr_id)],
        "status": "Active",
    })
    assert res.status_code == 302

    # Visible in Admin -> Employees for BOTH Jaigarh and Dharamtar, and not JNPA
    jgd_emps = admin.get(f"/admin/employees?site={jgd_id}&q=SAMEER").get_data(as_text=True)
    dhr_emps = admin.get(f"/admin/employees?site={dhr_id}&q=SAMEER").get_data(as_text=True)
    jnpa_emps = admin.get(f"/admin/employees?site={jnpa_id}&q=SAMEER").get_data(as_text=True)
    assert "SAMEER GAYAKWAD" in jgd_emps and "JSW Jaigarh Port" in jgd_emps and "JSW Dharamtar" in jgd_emps
    assert "SAMEER GAYAKWAD" in dhr_emps
    assert "SAMEER GAYAKWAD" not in jnpa_emps

    # Visible in /api/employees, Org Chart palette, and Other Apps Employee Access across both sites
    for sid in (jgd_id, dhr_id):
        assert admin.post(f"/switch-site/{sid}").status_code == 302
        api_hits = admin.get("/api/employees?q=SAMEER").get_json()
        assert any(h["id"] == "4050163" for h in api_hits)
        chart_html = admin.get("/admin/apps/guest_house?tab=approvals").get_data(as_text=True)
        assert 'data-drag-emp="4050163"' in chart_html
        other_access_html = admin.get("/admin/apps/other_apps?tab=emp_access").get_data(as_text=True)
        assert "4050163" in other_access_html

    # holders() and holder_emails() find him on Jaigarh even though his primary site_id is Dharamtar
    with app.app_context():
        assert any(e.employee_id == "4050163" for e in access.holders("guest_house", "desk", site_id=jgd_id))
        assert "sameer@example.com" in access.holder_emails("guest_house", "desk", site_id=jgd_id)

    # Sameer (non-superadmin) sees the top-bar site switcher for his 2 sites and cannot switch to JNPA
    sameer_client = as_user(app.test_client(), "4050163")
    home_html = sameer_client.get("/").get_data(as_text=True)
    assert 'id="siteMenu"' in home_html
    assert "JSW Jaigarh Port" in home_html and "JSW Dharamtar" in home_html
    assert "JSW JNPA" not in home_html
    assert sameer_client.post(f"/switch-site/{jgd_id}").status_code == 302
    assert sameer_client.post(f"/switch-site/{jnpa_id}").status_code == 403

    # Add new employee page renders cleanly and supports multi-site selection
    add_page = admin.get("/admin/employees/new")
    assert add_page.status_code == 200
    assert "Active / Visible in Sites" in add_page.get_data(as_text=True)
    create_res = admin.post("/admin/employees/new", data={
        "employee_id": "NEW_MULTI",
        "name": "Multi Site Hire",
        "site_id": str(jgd_id),
        "has_site_ids": "1",
        "site_ids": [str(jgd_id), str(dhr_id)],
        "status": "Active",
    })
    assert create_res.status_code == 302
    with app.app_context():
        created = db.session.get(Employee, "NEW_MULTI")
        assert created is not None and created.all_site_ids == {jgd_id, dhr_id}

    # Employee sync (file upload) completes and preserves manually edited multi-site accounts
    csv_bytes = b"Employee ID,Employee Name,Department,Employee Status\n9001,Sync Hire,OPERATIONS,Active\n4050163,Overwritten Attempt,IT,Active\n"
    sync_res = admin.post("/admin/sync", data={
        "mode": "file",
        "target_site_id": str(dhr_id),
        "file": (io.BytesIO(csv_bytes), "emp.csv"),
    }, content_type="multipart/form-data")
    assert sync_res.status_code == 200
    sync_html = sync_res.get_data(as_text=True)
    assert "Sync completed!" in sync_html and "Sync Results" in sync_html
    with app.app_context():
        assert db.session.get(Employee, "9001").site_id == dhr_id
        assert db.session.get(Employee, "4050163").all_site_ids == {jgd_id, dhr_id}


def test_site_scoped_approvals_and_visit_purposes(app):
    from core.models import AppGrant, Site

    with app.app_context():
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        jgd_id, dhr_id = jgd.id, dhr.id

        # Shared Unit Head across both Jaigarh and Dharamtar
        uh = Employee(
            employee_id="4050163", name="SAMEER GAYAKWAD", designation="Unit Head",
            department="Management", email="sameer@example.com", site_id=jgd_id, source="manual", status="Active",
        )
        uh.sites = [jgd, dhr]
        dhr_req_emp = Employee(
            employee_id="5130_EMP", name="Dharamtar Requester", department="OPERATIONS",
            site_id=dhr_id, source="staff", status="Active",
        )
        db.session.add_all([uh, dhr_req_emp])
        db.session.flush()

        # Dharamtar org chart routing Dharamtar requests to SAMEER GAYAKWAD
        dhr_node = ApprovalNode(
            app_code="guest_house", site_id=dhr_id, parent_id=None, position=0,
            label="Dharamtar Approval", entry_departments="OPERATIONS", members=[uh],
        )
        # Jaigarh root also includes SAMEER GAYAKWAD so he is approver in BOTH sites
        jgd_top = ApprovalNode.query.filter_by(app_code="guest_house", site_id=jgd_id, parent_id=None).one()
        jgd_top.condition = ""
        jgd_top.members.append(uh)
        db.session.add(dhr_node)
        db.session.add(AppGrant(app_code="guest_house", permission="masters", subject_type="employee", subject_value="4050163", site_id=dhr_id))
        db.session.commit()

    # 1. Visit purposes are strictly scoped per site and allow same names on different sites
    admin = as_user(app.test_client(), "admin")
    assert admin.post(f"/switch-site/{dhr_id}").status_code == 302
    assert admin.post("/apps/guest_house/masters/visit-purposes", data={"name": "Official visit", "description": "Dharamtar only"}).status_code == 302
    assert admin.post("/apps/guest_house/masters/visit-purposes", data={"name": "Plant Inspection", "description": "Dharamtar custom"}).status_code == 302

    dhr_vp_html = admin.get("/apps/guest_house/masters/visit-purposes").get_data(as_text=True)
    assert "Plant Inspection" in dhr_vp_html
    assert "Audit" not in dhr_vp_html  # Jaigarh-only visit purpose hidden in Dharamtar

    dhr_form_html = as_user(app.test_client(), "5130_EMP").get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert "Plant Inspection" in dhr_form_html
    assert "<option>Audit</option>" not in dhr_form_html

    assert admin.post(f"/switch-site/{jgd_id}").status_code == 302
    jgd_vp_html = admin.get("/apps/guest_house/masters/visit-purposes").get_data(as_text=True)
    assert "Audit" in jgd_vp_html
    assert "Plant Inspection" not in jgd_vp_html

    # 2. Submit one request in Jaigarh (1005 -> Admin Head -> Unit Head) and one in Dharamtar
    submit(as_user(app.test_client(), "1005"), guests=1, need_hotel="0", need_guest_house="1", visit_type="Audit")
    req_jgd = latest()
    decide(as_user(app.test_client(), "1003"), req_jgd.id)

    submit(as_user(app.test_client(), "5130_EMP"), guests=1, need_hotel="0", need_guest_house="1", visit_type="Plant Inspection")
    req_dhr = latest()

    # Sameer sees ONLY Dharamtar pending approval on Dharamtar, and ONLY Jaigarh pending approval on Jaigarh
    sameer_dhr = as_user(app.test_client(), "4050163")
    assert sameer_dhr.post(f"/switch-site/{dhr_id}").status_code == 302
    dhr_apprs = sameer_dhr.get("/apps/guest_house/approvals").get_data(as_text=True).split("<main", 1)[1]
    assert req_dhr.req_no in dhr_apprs
    assert req_jgd.req_no not in dhr_apprs
    dhr_tasks = sameer_dhr.get("/tasks").get_data(as_text=True).split("<main", 1)[1]
    assert req_dhr.req_no in dhr_tasks
    assert req_jgd.req_no not in dhr_tasks

    sameer_jgd = as_user(app.test_client(), "4050163")
    assert sameer_jgd.post(f"/switch-site/{jgd_id}").status_code == 302
    jgd_apprs = sameer_jgd.get("/apps/guest_house/approvals").get_data(as_text=True).split("<main", 1)[1]
    assert req_jgd.req_no in jgd_apprs
    assert req_dhr.req_no not in jgd_apprs

    # Decided history on Dharamtar shows ONLY Dharamtar; Jaigarh history stays ONLY on Jaigarh (never deleted)
    decide(sameer_dhr, req_dhr.id)
    dhr_after = sameer_dhr.get("/apps/guest_house/approvals").get_data(as_text=True).split("<main", 1)[1]
    assert req_dhr.req_no in dhr_after and req_jgd.req_no not in dhr_after
    assert "Waiting for you (0)" in dhr_after

    # Pending queue on Jaigarh still keeps ONLY Jaigarh's pending approval (Dharamtar's is separated)
    jgd_after = sameer_jgd.get("/apps/guest_house/approvals").get_data(as_text=True).split("<main", 1)[1]
    assert req_jgd.req_no in jgd_after and req_dhr.req_no not in jgd_after
    assert "Waiting for you (1)" in jgd_after


def test_site_admin_split_isolation(app):
    """Per-site admins see and manage only their own site; master 'admin' handles all sites."""
    from core.models import Site
    from modules.guest_house.models import GuestHouse

    with app.app_context():
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        jgd_id, dhr_id = jgd.id, dhr.id

        # Add a Dharamtar employee, a Dharamtar Guest House, and a Dharamtar request
        db.session.add(Employee(
            employee_id="DHR001", name="Dharamtar Worker", designation="Engineer",
            department="OPERATIONS", email="dhr001@example.com", site_id=dhr_id,
            source="manual", status="Active",
        ))
        db.session.add(GuestHouse(name="Dharamtar Guest House", location="Dharamtar", site_id=dhr_id))
        db.session.commit()

    submit(as_user(app.test_client(), "1005"), guests=1, need_hotel="0", need_guest_house="1", visit_type="Audit")
    req_jgd = latest()
    submit(as_user(app.test_client(), "DHR001"), guests=1, need_hotel="0", need_guest_house="1", visit_type="Audit")
    req_dhr = latest()

    # 1. Dharamtar admin signs in with password admin123
    c_dhr = app.test_client()
    r = c_dhr.post("/login/password", data={"username": "admin_dharamtar", "password": "admin123"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/")

    # Locked to Dharamtar; cannot switch to Jaigarh
    assert c_dhr.post(f"/switch-site/{jgd_id}").status_code == 403
    assert c_dhr.get("/admin/sites").status_code == 403
    assert c_dhr.get("/admin/sync").status_code == 403

    # Employees list shows ONLY Dharamtar employees (never Jaigarh or superadmin 'admin')
    dhr_emp_html = c_dhr.get("/admin/employees").get_data(as_text=True).split("<main", 1)[1]
    assert "Dharamtar Worker" in dhr_emp_html
    assert "Amit Patil" not in dhr_emp_html
    assert '"/admin/employees/admin"' not in dhr_emp_html
    assert "super admin" not in dhr_emp_html
    assert "All sites" not in dhr_emp_html

    # Direct access to Jaigarh filter/employee/impersonation/request is forbidden
    assert c_dhr.get(f"/admin/employees?site={jgd_id}").status_code == 403
    assert c_dhr.get("/admin/employees/1005").status_code == 403
    assert c_dhr.get("/admin/employees/admin").status_code == 403
    assert c_dhr.post("/admin/employees/1005/impersonate").status_code == 403
    assert c_dhr.get("/people/1005").status_code == 403
    assert c_dhr.get(f"/apps/guest_house/requests/{req_jgd.id}").status_code == 403

    # Can edit/create Dharamtar employees, and cannot escalate superadmin/site_admin flags
    edit_res = c_dhr.post("/admin/employees/DHR001", data={
        "name": "Dharamtar Worker Updated",
        "status": "Active",
        "site_id": str(dhr_id),
        "has_site_ids": "1",
        "site_ids": [str(dhr_id), str(jgd_id)],
        "is_superadmin": "1",
        "is_site_admin": "1",
    }, follow_redirects=False)
    assert edit_res.status_code == 302
    with app.app_context():
        dhr_emp = db.session.get(Employee, "DHR001")
        assert dhr_emp.name == "Dharamtar Worker Updated"
        assert dhr_emp.is_superadmin is False
        assert dhr_emp.is_site_admin is False
        assert dhr_emp.belongs_to_site(jgd_id) is False

    # Guest house views show ONLY Dharamtar data
    desk_html = c_dhr.get("/apps/guest_house/desk?tab=all").get_data(as_text=True)
    assert req_dhr.req_no in desk_html
    assert req_jgd.req_no not in desk_html
    gh_master_html = c_dhr.get("/apps/guest_house/masters/guest-houses").get_data(as_text=True)
    assert "Dharamtar Guest House" in gh_master_html
    assert "Jaigarh Guest House" not in gh_master_html

    # Can access admin/apps config for Dharamtar without superadmin privileges
    assert c_dhr.get("/admin/apps").status_code == 200
    assert c_dhr.get("/admin/apps/guest_house?tab=approvals").status_code == 200

    # 2. Jaigarh admin signs in with password admin123 and sees ONLY Jaigarh
    c_jgd = app.test_client()
    assert c_jgd.post("/login/password", data={"username": "admin_jaigarh", "password": "admin123"}).status_code == 302
    assert c_jgd.post(f"/switch-site/{dhr_id}").status_code == 403
    assert c_jgd.get("/admin/employees/DHR001").status_code == 403
    assert c_jgd.get(f"/apps/guest_house/requests/{req_dhr.id}").status_code == 403
    jgd_emp_html = c_jgd.get("/admin/employees").get_data(as_text=True)
    assert "Amit Patil" in jgd_emp_html
    assert "Dharamtar Worker" not in jgd_emp_html

    # 3. Master Super Admin handles ALL sites and new site creation provisions its site admin
    c_master = app.test_client()
    assert c_master.post("/login/password", data={"username": "admin", "password": "admin123"}).status_code == 302
    assert c_master.get("/admin/sites").status_code == 200
    assert "admin_jaigarh" in c_master.get("/admin/sites").get_data(as_text=True)
    assert c_master.post("/admin/sites", data={"action": "create", "code": "5140", "name": "JSW Dolvi"}).status_code == 302
    with app.app_context():
        dolvi_admin = db.session.get(Employee, "admin_dolvi")
        assert dolvi_admin is not None
        assert dolvi_admin.is_site_admin is True
        assert dolvi_admin.is_superadmin is False
        assert dolvi_admin.check_password("admin123")
    assert c_master.post(f"/switch-site/{dhr_id}").status_code == 302
    assert c_master.get(f"/apps/guest_house/requests/{req_dhr.id}").status_code == 200
    assert c_master.post(f"/switch-site/{jgd_id}").status_code == 302
    assert c_master.get(f"/apps/guest_house/requests/{req_jgd.id}").status_code == 200


def test_long_stay_over_5_days_copy_controls(app):
    """Request form exposes automatic (>5 days stay) and manual Day 1 -> All Days copy for vehicle & food."""
    c = as_user(app.test_client(), "1005")
    html = c.get("/apps/guest_house/requests/new").get_data(as_text=True)
    for snippet in (
        "actualDates.length > 5",
        "isLongStay",
        "copyKindDay1ToAllDays",
        "handleDayEditPropagation",
        "data-auto-copy-v",
        "data-auto-copy-f",
        "data-copy-v-days",
        "data-copy-f-days",
        "data-v-pickup-time",
        "data-v-drop-time",
        "_renderOptionalTimeRow",
    ):
        assert snippet in html


def test_visit_purpose_other_enables_and_requires_remark(app):
    c = as_user(app.test_client(), "1005")
    form_html = c.get("/apps/guest_house/requests/new").get_data(as_text=True)
    assert 'id="visit_purpose_remark_field" style="display:none"' in form_html
    assert 'id="visit_purpose_remark"' in form_html
    assert "syncVisitOtherRemark" in form_html

    bad = submit(c, guests=1, visit_type="Other", purpose="")
    assert "Remark is required when Purpose Type is Other." in bad.get_data(as_text=True)

    ok = submit(c, guests=1, visit_type="Other", purpose="Special Statutory Inspection")
    assert ok.status_code == 302
    req = GuestRequest.query.order_by(GuestRequest.id.desc()).first()
    assert req.visit_type == "Other"
    assert req.purpose == "Special Statutory Inspection"

    view_html = c.get(f"/apps/guest_house/requests/{req.id}").get_data(as_text=True)
    assert "Special Statutory Inspection" in view_html


def test_arrange_prefills_vehicle_datetime_and_allocates_food_location_and_vehicle(app):
    import json
    from modules.guest_house.models import FoodLocation

    with app.app_context():
        if not FoodLocation.query.filter_by(name="Executive Dining Hall").first():
            db.session.add(FoodLocation(name="Executive Dining Hall", category="Canteen", site_id=1, is_active=True))
            db.session.commit()
        room_101 = Room.query.filter_by(room_no="101").first()
        veh = Vehicle.query.filter_by(is_active=True).first()
        assert room_101 is not None and veh is not None

    arr_dt = datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=4)
    day_key = arr_dt.strftime("%Y-%m-%d")
    stale_key = (arr_dt - timedelta(days=3)).strftime("%Y-%m-%d")
    vehicle_state = {
        f"0_{stale_key}": {
            "fd": True,
            "p": True,
            "pl": "Old Edited Date Location",
            "d": True,
            "dl": "Old Edited Date Location",
        },
        f"0_{day_key}": {
            "fd": False,
            "p": True,
            "pl": "Ratnagiri Railway Station",
            "pt": "08:30",
            "d": True,
            "dl": "Jaigarh Plant Gate",
            "dt": "18:45",
        },
    }
    v_note = f"Daily Vehicle Schedule:\nGuest 1 (Guest 1):\n  • Day 1: Pickup, Drop\n<!--VEHICLE_DATA:{json.dumps(vehicle_state)}-->"

    emp = as_user(app.test_client(), "1005")
    res = submit(emp, guests=1, start=4, end=6, need_vehicle="1", vehicle_note=v_note, need_food="1", food_note="Veg lunch")
    assert res.status_code == 302
    req = GuestRequest.query.order_by(GuestRequest.id.desc()).first()
    for approver_id in ("1004", "1003", "1002", "1001"):
        decide(as_user(app.test_client(), approver_id), req.id, "approve")
    assert req.status == "approved"

    desk = as_user(app.test_client(), "1004")
    arrange_html = desk.get(f"/apps/guest_house/requests/{req.id}/arrange").get_data(as_text=True)
    assert "Old Edited Date Location" not in arrange_html
    assert f"{stale_key}T08:00" not in arrange_html
    assert f"{day_key}T08:30" in arrange_html
    assert f"{day_key}T18:45" in arrange_html
    assert "Ratnagiri Railway Station" in arrange_html
    assert "Jaigarh Plant Gate" in arrange_html
    assert "Executive Dining Hall" in arrange_html

    # Desk allocates just the food location + company vehicle with prefilled start/end/route
    gst = req.guests[0]
    p = f"g{gst.id}_"
    post_res = desk.post(
        f"/apps/guest_house/requests/{req.id}/arrange",
        data={
            "action": "finalize",
            "food_location": "Arranged at Executive Dining Hall (Canteen)",
            "food_arrangement": "",
            "ticket_arrangement": "",
            "desk_remarks": "",
            p + "arrival": gst.arrival.strftime("%Y-%m-%dT%H:%M"),
            p + "departure": gst.departure.strftime("%Y-%m-%dT%H:%M"),
            p + "stay_type": "guest_house",
            p + "room_id": str(room_101.id),
            p + "remarks": "",
            "t_type": ["Pickup & drop"],
            "t_pickup": ["Ratnagiri Railway Station"],
            "t_drop": ["Jaigarh Plant Gate"],
            "t_start": [f"{day_key}T08:30"],
            "t_end": [f"{day_key}T18:45"],
            "t_source": ["company"],
            "t_vehicle": [str(veh.id)],
            "t_vendor": [""],
            "t_hired_no": [""],
            "t_hired_type": [""],
            "t_driver": [""],
            "t_driver_phone": [""],
            "t_cost": [""],
            "t_remarks": ["Guest: Guest 1"],
        },
    )
    assert post_res.status_code == 302
    assert req.food_arrangement == "Arranged at Executive Dining Hall (Canteen)"
    assert len(req.trips) == 1
    assert req.trips[0].start.strftime("%Y-%m-%dT%H:%M") == f"{day_key}T08:30"
    assert req.trips[0].end.strftime("%Y-%m-%dT%H:%M") == f"{day_key}T18:45"
    assert req.trips[0].vehicle_id == veh.id
























