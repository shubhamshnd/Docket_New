"""Unit, integration, security, and regression tests for Vehicle Gatepass."""
import io
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import event

from app import create_app
from core.db import db
from tests.demo_seed import seed
from core.models import AppGrant, Employee, Site
from core.registry import set_setting
from modules.vehicle_gatepass.models import GatepassRequest, GatepassType
from modules.vehicle_gatepass.views import (
    _clean_hex_color,
    _csv_safe,
    _format_req_no,
    _format_req_sequence,
    _has_valid_magic,
    _is_contractor_gatepass_type,
    _norm_vehicle_no,
    _parse_date,
    _pass_remaining_days_info,
    _subtract_months,
)


@pytest.fixture()
def app(tmp_path):
    inst = tmp_path / "instance"
    inst.mkdir(parents=True, exist_ok=True)
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'vgp_test.db'}",
        "CSRF_ENABLED": False,
        "TESTING": True,
        "SERVER_NAME": "localhost",
    })
    app.instance_path = str(inst)
    with app.app_context():
        db.create_all()
        seed()
        jgd = Site.query.filter_by(code="5110").one()
        dhr = Site.query.filter_by(code="5130").one()
        db.session.add_all([
            Employee(employee_id="VGP_U1", name="VGP User 1", department="Operations",
                     email="u1@example.com", site_id=jgd.id, source="manual", status="Active"),
            Employee(employee_id="VGP_U2", name="VGP User 2", department="Operations",
                     email="u2@example.com", site_id=jgd.id, source="manual", status="Active"),
            Employee(employee_id="VGP_APPR", name="VGP Approver", department="Security",
                     email="appr@example.com", site_id=jgd.id, source="manual", status="Active"),
            Employee(employee_id="VGP_DHR", name="VGP Dharamtar", department="Operations",
                     email="dhr@example.com", site_id=dhr.id, source="manual", status="Active"),
        ])
        db.session.flush()
        for sid in (jgd.id, dhr.id):
            if not AppGrant.query.filter_by(site_id=sid, app_code="vehicle_gatepass", permission="use", subject_type="all", subject_value="").first():
                db.session.add(AppGrant(site_id=sid, app_code="vehicle_gatepass", permission="use", subject_type="all", subject_value=""))
        db.session.add_all([
            AppGrant(site_id=jgd.id, app_code="vehicle_gatepass", permission="approver", subject_type="employee", subject_value="VGP_APPR"),
            AppGrant(site_id=jgd.id, app_code="vehicle_gatepass", permission="print", subject_type="employee", subject_value="VGP_APPR"),
        ])
        if not GatepassType.query.filter_by(site_id=jgd.id, name="SELF - GATEPASS").first():
            db.session.add(GatepassType(site_id=jgd.id, name="SELF - GATEPASS", code="SELF", is_active=True))
        db.session.commit()
        yield app


def as_user(client, emp_id, site_id=None):
    with client.session_transaction() as s:
        s.clear()
        s["emp_id"] = emp_id
        if site_id is not None:
            s["active_site_id"] = site_id
    return client


def _pdf():
    return (io.BytesIO(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"), "doc.pdf")


def test_vgp_unit_helpers():
    assert _norm_vehicle_no(" mh-01 bf 001 ") == "MH01BF001"
    assert _norm_vehicle_no("") == ""
    assert _norm_vehicle_no(None) == ""

    assert _clean_hex_color("#ff00aa", "#000000") == "#ff00aa"
    assert _clean_hex_color("red;background:url(x)", "#ffff00") == "#ffff00"
    assert _clean_hex_color(None, "#123456") == "#123456"

    assert _csv_safe("=CMD()").startswith("'")
    assert _csv_safe("+1+1").startswith("'")
    assert _csv_safe("@SUM").startswith("'")
    assert _csv_safe(None) == ""

    assert _has_valid_magic(".pdf", b"%PDF-1.7")
    assert _has_valid_magic(".png", b"\x89PNG\r\n\x1a\n")
    assert _has_valid_magic(".jpg", b"\xff\xd8\xff\xe0")
    assert not _has_valid_magic(".pdf", b"MZ\x90\x00")

    assert _parse_date("2026-12-21") == date(2026, 12, 21)
    assert _parse_date("21-12-2026") == date(2026, 12, 21)
    assert _parse_date("bad") is None

    assert _format_req_no("{site}-{year}-{seq}", "JSW_VGP", "5130", 2026, _format_req_sequence(1)) == "JSW_VGP-5130-2026-01"
    assert _format_req_no("{site}-{year}-{seq}", "", "5130", 2026, _format_req_sequence(1)) == "5130-2026-01"

    assert _subtract_months(datetime(2026, 3, 31, 10, 0), 1) == datetime(2026, 2, 28, 10, 0)
    assert _subtract_months(datetime(2026, 12, 21, 10, 0), 12) == datetime(2025, 12, 21, 10, 0)

    assert _is_contractor_gatepass_type("CONTRACTOR - HIRED", "CONT")
    assert not _is_contractor_gatepass_type("SELF - GATEPASS", "SELF")

    today = date(2026, 12, 21)
    assert _pass_remaining_days_info(date(2026, 12, 20), today)["state"] == "expired"
    assert _pass_remaining_days_info(date(2026, 12, 21), today)["days"] == 0
    assert _pass_remaining_days_info(date(2027, 1, 20), today)["state"] == "ok"
    assert _pass_remaining_days_info(None, today) is None


def test_vgp_security_idor_and_self_approval_blocked(app):
    c = app.test_client()
    jgd = Site.query.filter_by(code="5110").one()
    dhr = Site.query.filter_by(code="5130").one()
    gt = GatepassType.query.filter_by(site_id=jgd.id, name="SELF - GATEPASS").one()
    future_exp = (date.today() + timedelta(days=90)).strftime("%Y-%m-%d")

    # Unauthenticated redirect
    assert c.get("/apps/vehicle_gatepass/request").status_code == 302

    # VGP_U1 creates a request
    res = as_user(c, "VGP_U1", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01AB1234",
            "contact_name": "VGP User 1",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(),
            "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res.status_code == 200
    req1 = GatepassRequest.query.filter_by(applicant_id="VGP_U1", site_id=jgd.id).one()
    doc1 = req1.documents[0]

    # IDOR & privilege escalation checks
    assert as_user(c, "VGP_U2", jgd.id).get(f"/apps/vehicle_gatepass/request/{req1.id}").status_code == 403
    assert as_user(c, "VGP_U2", jgd.id).get(f"/apps/vehicle_gatepass/files/{doc1.id}").status_code == 403
    assert as_user(c, "VGP_U2", jgd.id).post(f"/apps/vehicle_gatepass/request/{req1.id}/cancel").status_code == 403
    assert as_user(c, "VGP_U2", jgd.id).post(f"/apps/vehicle_gatepass/request/{req1.id}/approve", data={"valid_till": future_exp}).status_code == 403
    assert as_user(c, "VGP_DHR", dhr.id).get(f"/apps/vehicle_gatepass/request/{req1.id}").status_code == 404
    assert as_user(c, "VGP_U1", jgd.id).get("/apps/vehicle_gatepass/dashboard").status_code == 403
    assert as_user(c, "VGP_U1", jgd.id).get("/apps/vehicle_gatepass/masters").status_code == 403

    # Regression: Approver CANNOT self-approve their own request
    as_user(c, "VGP_APPR", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01AP0001",
            "contact_name": "VGP Approver",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(),
            "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
    )
    self_req = GatepassRequest.query.filter_by(applicant_id="VGP_APPR", site_id=jgd.id).one()
    res_self = as_user(c, "VGP_APPR", jgd.id).post(
        f"/apps/vehicle_gatepass/request/{self_req.id}/approve",
        data={"valid_till": future_exp},
    )
    assert res_self.status_code == 403
    assert db.session.get(GatepassRequest, self_req.id).status == "pending"


def test_vgp_validations_workflow_and_print(app):
    c = app.test_client()
    jgd = Site.query.filter_by(code="5110").one()
    gt = GatepassType.query.filter_by(site_id=jgd.id, name="SELF - GATEPASS").one()
    future_exp = (date.today() + timedelta(days=90)).strftime("%Y-%m-%d")
    past_exp = (date.today() - timedelta(days=5)).strftime("%Y-%m-%d")

    set_setting("vehicle_gatepass", "block_duplicate_vehicle", True, site_id=jgd.id)
    set_setting("vehicle_gatepass", "block_expired_doc_upload", True, site_id=jgd.id)
    set_setting("vehicle_gatepass", "cap_validity_to_doc_expiry", True, site_id=jgd.id)
    db.session.commit()

    # Spoofed EXE-as-PDF rejected
    res_spoof = as_user(c, "VGP_U1", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01SP0001",
            "contact_name": "VGP User 1",
            "contact_phone": "9876543210",
            "doc_file_rc": (io.BytesIO(b"MZ\x90\x00\x03\x00"), "evil.pdf"),
            "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "do not match .PDF format" in res_spoof.get_data(as_text=True)

    # Expired document rejected
    res_past = as_user(c, "VGP_U1", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01EX0001",
            "contact_name": "VGP User 1",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(),
            "doc_expiry_rc": past_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "cannot be in the past" in res_past.get_data(as_text=True)

    # Valid submission
    as_user(c, "VGP_U1", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01OK0001",
            "contact_name": "VGP User 1",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(),
            "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
    )
    req = GatepassRequest.query.filter_by(vehicle_no="MH01OK0001", site_id=jgd.id).one()

    # Duplicate active vehicle blocked
    res_dup = as_user(c, "VGP_U2", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "mh-01-ok-0001",
            "contact_name": "VGP User 2",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(),
            "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(),
            "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(),
            "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "already has an active" in res_dup.get_data(as_text=True)

    # Valid Till beyond earliest doc expiry blocked, then valid approval succeeds
    too_far = (date.today() + timedelta(days=180)).strftime("%Y-%m-%d")
    res_cap = as_user(c, "VGP_APPR", jgd.id).post(
        f"/apps/vehicle_gatepass/request/{req.id}/approve",
        data={"valid_till": too_far},
        follow_redirects=True,
    )
    assert "cannot exceed earliest uploaded document expiry" in res_cap.get_data(as_text=True)

    res_ok = as_user(c, "VGP_APPR", jgd.id).post(
        f"/apps/vehicle_gatepass/request/{req.id}/approve",
        data={"valid_till": future_exp},
        follow_redirects=True,
    )
    assert res_ok.status_code == 200
    assert db.session.get(GatepassRequest, req.id).status == "approved"

    # Sticker print & CSV export
    res_st = as_user(c, "VGP_APPR", jgd.id).get(f"/apps/vehicle_gatepass/request/{req.id}/sticker")
    assert res_st.status_code == 200
    assert "MH01OK0001" in res_st.get_data(as_text=True)

    res_csv = as_user(c, "VGP_APPR", jgd.id).get("/apps/vehicle_gatepass/reports?export=csv")
    assert res_csv.status_code == 200
    assert b"MH01OK0001" in res_csv.data


def test_vgp_approvals_no_n_plus_one(app):
    jgd = Site.query.filter_by(code="5110").one()
    gt = GatepassType.query.filter_by(site_id=jgd.id, name="SELF - GATEPASS").one()
    for i in range(50):
        db.session.add(GatepassRequest(
            site_id=jgd.id,
            req_no=f"VGP-5110-2026-{i+10:03d}",
            applicant_id="VGP_U1",
            gatepass_type_id=gt.id,
            gatepass_type_name=gt.name,
            vehicle_no=f"MH01PERF{i:02d}",
            contact_name="Perf User",
            contact_phone="9876543210",
            status="pending" if i < 25 else "approved",
            valid_till=(date.today() + timedelta(days=30)) if i >= 25 else None,
        ))
    db.session.commit()

    c = app.test_client()
    as_user(c, "VGP_APPR", jgd.id)
    queries = []

    def _listen(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(db.engine, "before_cursor_execute", _listen)
    try:
        res = c.get("/apps/vehicle_gatepass/approvals")
    finally:
        event.remove(db.engine, "before_cursor_execute", _listen)

    assert res.status_code == 200
    assert len(queries) <= 55, f"Expected <=55 queries for 50 rows (no N+1), got {len(queries)}"


def test_vgp_12_month_quota_flow(app):
    c = app.test_client()
    jgd = Site.query.filter_by(code="5110").one()
    gt = GatepassType.query.filter_by(site_id=jgd.id, name="SELF - GATEPASS").one()
    future_exp = (date.today() + timedelta(days=90)).strftime("%Y-%m-%d")

    set_setting("vehicle_gatepass", "max_passes_per_person", 2, site_id=jgd.id)
    set_setting("vehicle_gatepass", "pass_limit_period_months", 12, site_id=jgd.id)
    db.session.commit()

    # Old request from 13 months ago must NOT count toward the 12-month quota
    old_dt = datetime.now() - timedelta(days=400)
    db.session.add(GatepassRequest(
        site_id=jgd.id, req_no="VGP-5110-2025-001", applicant_id="VGP_U1",
        gatepass_type_id=gt.id, gatepass_type_name=gt.name,
        vehicle_no="MH01OLD001", contact_name="VGP User 1", contact_phone="9876543210",
        status="approved", valid_till=date.today() - timedelta(days=30), created_at=old_dt,
    ))
    db.session.commit()

    # 1st & 2nd requests within 12 months succeed
    for idx in (1, 2):
        res = as_user(c, "VGP_U1", jgd.id).post(
            "/apps/vehicle_gatepass/request",
            data={
                "gatepass_type_id": str(gt.id),
                "vehicle_no": f"MH01YR000{idx}",
                "contact_name": "VGP User 1",
                "contact_phone": "9876543210",
                "doc_file_rc": _pdf(), "doc_expiry_rc": future_exp,
                "doc_file_dl": _pdf(), "doc_expiry_dl": future_exp,
                "doc_file_insurance": _pdf(), "doc_expiry_insurance": future_exp,
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert res.status_code == 200

    # 3rd request within 12 months is blocked
    res_block = as_user(c, "VGP_U1", jgd.id).post(
        "/apps/vehicle_gatepass/request",
        data={
            "gatepass_type_id": str(gt.id),
            "vehicle_no": "MH01YR0003",
            "contact_name": "VGP User 1",
            "contact_phone": "9876543210",
            "doc_file_rc": _pdf(), "doc_expiry_rc": future_exp,
            "doc_file_dl": _pdf(), "doc_expiry_dl": future_exp,
            "doc_file_insurance": _pdf(), "doc_expiry_insurance": future_exp,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "Maximum personal gatepass limit reached (2/2 in the last 12 months)" in res_block.get_data(as_text=True)


def test_vgp_employee_access_tab_and_enforcement(app):
    c = app.test_client()
    jgd = Site.query.filter_by(code="5110").one()
    dhr = Site.query.filter_by(code="5130").one()

    # 1. Employee Access tab renders for Vehicle Gatepass
    tab_html = as_user(c, "admin", jgd.id).get("/admin/apps/vehicle_gatepass?tab=emp_access").get_data(as_text=True)
    assert "Employee Access for Vehicle Gatepass" in tab_html
    assert "Restrict to Selected Employees / Depts" in tab_html

    # 2. Switch to Restricted mode and allow ONLY VGP_U1 on site 5110
    res_restrict = as_user(c, "admin", jgd.id).post(
        "/admin/apps/vehicle_gatepass?tab=emp_access",
        data={"action": "restrict_to_selected"},
    )
    assert res_restrict.status_code == 302

    res_save = as_user(c, "admin", jgd.id).post(
        "/admin/apps/vehicle_gatepass?tab=emp_access",
        data={"action": "save_emp_access", "emp_ids": ["VGP_U1"]},
    )
    assert res_save.status_code == 302

    # VGP_U1 has access; VGP_U2 is blocked (hidden on home + 403 on request page)
    assert "Vehicle Gatepass" in as_user(c, "VGP_U1", jgd.id).get("/").get_data(as_text=True)
    assert as_user(c, "VGP_U1", jgd.id).get("/apps/vehicle_gatepass/request").status_code == 200
    assert "Vehicle Gatepass" not in as_user(c, "VGP_U2", jgd.id).get("/").get_data(as_text=True)
    assert as_user(c, "VGP_U2", jgd.id).get("/apps/vehicle_gatepass/request").status_code == 403

    # Site 5130 (Dharamtar) remains unaffected
    assert as_user(c, "VGP_DHR", dhr.id).get("/apps/vehicle_gatepass/request").status_code == 200
