"""Tests for the Configuration-driven, site-scoped Other Applications launch deck module."""
import pytest

from app import create_app
from core.db import db
from core.demo import seed
from core.models import Employee, Site
from modules.other_apps.models import ExternalApp


@pytest.fixture()
def app(tmp_path):
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'other_apps.db'}",
        "CSRF_ENABLED": False,
        "TESTING": True,
        "SERVER_NAME": "localhost",
    })
    with app.app_context():
        db.create_all()
        seed()
        yield app


def as_user(client, emp_id, site_id=None):
    with client.session_transaction() as s:
        s.clear()
        s["emp_id"] = emp_id
        if site_id is not None:
            s["active_site_id"] = site_id
    return client


def _add_app_via_config(client, site_id, code, name, url="", color="#e8709f", sort_order="1"):
    return as_user(client, "admin", site_id).post("/admin/apps/other_apps?tab=apps", data={
        "action": "create",
        "code": code,
        "name": name,
        "url": url,
        "color": color,
        "sort_order": sort_order,
    })


def test_site_scoped_configuration_and_isolation(app):
    """Apps configured via Admin Configuration are strictly scoped to the selected site."""
    site_jgd = Site.query.filter_by(code="5110").one()
    site_dhr = Site.query.filter_by(code="5130").one()

    c = app.test_client()

    # Initially no site has configured apps -> Port Bird is absent on Home for both sites
    assert "Port Bird" not in as_user(c, "admin", site_jgd.id).get("/").get_data(as_text=True)
    assert "Port Bird" not in as_user(c, "admin", site_dhr.id).get("/").get_data(as_text=True)

    # Admin adds apps for JSW Dharamtar directly via Configuration (?tab=apps)
    assert as_user(c, "admin", site_dhr.id).get("/admin/apps").status_code == 200
    for tab_q in ("", "?tab=apps", "?tab=emp_access", "?tab=settings"):
        res_tab = as_user(c, "admin", site_dhr.id).get(f"/admin/apps/other_apps{tab_q}")
        assert res_tab.status_code == 200
        assert "Module Permissions" not in res_tab.get_data(as_text=True)

    assert _add_app_via_config(c, site_dhr.id, "PB", "Port Bird", "https://dpplportbird.jsw.in/login", "#e8709f", "1").status_code == 302
    assert _add_app_via_config(c, site_dhr.id, "DL", "DIGITAL LOGBOOK", "http://172.21.25.29:8003  /", "#d9636c", "2").status_code == 302
    assert _add_app_via_config(c, site_dhr.id, "SM", "Scrap Management", "172.21.25.30:5001/login", "#5b8def", "3").status_code == 302

    # Hidden on Jaigarh Port, rendered directly on JSW Dharamtar Home screen using Home .tile UI (no dark launch-deck UI)
    jgd_home = as_user(c, "admin", site_jgd.id).get("/").get_data(as_text=True)
    assert "Port Bird" not in jgd_home

    dhr_home = as_user(c, "admin", site_dhr.id).get("/").get_data(as_text=True)
    assert "Port Bird" in dhr_home
    assert "DIGITAL LOGBOOK" in dhr_home
    assert "Scrap Management" in dhr_home
    assert "class=\"tile\"" in dhr_home
    assert "class=\"tile-box\"" in dhr_home
    assert "launch-deck" not in dhr_home

    pb = ExternalApp.query.filter_by(site_id=site_dhr.id, name="Port Bird").one()
    dl = ExternalApp.query.filter_by(site_id=site_dhr.id, name="DIGITAL LOGBOOK").one()
    sm = ExternalApp.query.filter_by(site_id=site_dhr.id, name="Scrap Management").one()
    assert pb.launch_url == "https://dpplportbird.jsw.in/login"
    assert dl.launch_url == "http://172.21.25.29:8003/"
    assert sm.launch_url == "http://172.21.25.30:5001/login"

    deck_html = as_user(c, "admin", site_dhr.id).get("/apps/other_apps/").get_data(as_text=True)
    assert "Port Bird" in deck_html
    assert "DIGITAL LOGBOOK" in deck_html
    assert "Scrap Management" in deck_html
    assert "class=\"tile-box\"" in deck_html
    assert "launch-deck" not in deck_html


def test_per_user_access_ticking_via_config_and_employee_edit(app):
    """Ticking Port Bird for an employee displays Other Applications on Home with only Port Bird inside."""
    site_dhr = Site.query.filter_by(code="5130").one()

    pranay = Employee(
        employee_id="4070156",
        name="PRANAY SATAM",
        department="INFORMATION TECHNOLOGY",
        email="pms.dppl@jsw.in",
        site_id=site_dhr.id,
        status="Active",
        source="manual",
    )
    db.session.add(pranay)
    db.session.commit()

    c = app.test_client()
    _add_app_via_config(c, site_dhr.id, "PB", "Port Bird", "https://dpplportbird.jsw.in/login", "#e8709f", "1")
    _add_app_via_config(c, site_dhr.id, "GP", "Gate Pass", "http://172.21.25.29:8002/admin/login/?next=/admin/", "#d9636c", "2")
    _add_app_via_config(c, site_dhr.id, "CM", "Canteen Management", "http://172.21.25.30", "#d9636c", "3")

    port_bird = ExternalApp.query.filter_by(site_id=site_dhr.id, name="Port Bird").one()
    gate_pass = ExternalApp.query.filter_by(site_id=site_dhr.id, name="Gate Pass").one()

    # Before any tick: Pranay sees Guest Requisition Form, none of the external apps
    pranay_home_before = as_user(c, "4070156").get("/").get_data(as_text=True)
    assert "Guest Requisition Form" in pranay_home_before
    assert "Port Bird" not in pranay_home_before
    assert as_user(c, "4070156").get("/apps/other_apps/").status_code == 403

    # Admin ticks ONLY Port Bird via Configuration (?tab=emp_access)
    res_save = as_user(c, "admin", site_dhr.id).post("/admin/apps/other_apps?tab=emp_access", data={
        "action": "save_emp",
        "employee_id": "4070156",
        "app_ids": [str(port_bird.id)],
    })
    assert res_save.status_code == 302

    # Pranay now sees ONLY Port Bird directly on Home (with official PortBird PNG logo) and in /apps/other_apps/
    pranay_home_after = as_user(c, "4070156").get("/").get_data(as_text=True)
    assert "Port Bird" in pranay_home_after
    assert "https://dpplportbird.jsw.in/login" in pranay_home_after
    assert "portbird.png" in pranay_home_after
    assert "Gate Pass" not in pranay_home_after
    assert "Canteen Management" not in pranay_home_after
    assert c.get("/static/img/portbird.png").status_code == 200

    deck_html = as_user(c, "4070156").get("/apps/other_apps/").get_data(as_text=True)
    assert "Port Bird" in deck_html
    assert "Gate Pass" not in deck_html

    # Admin adds Gate Pass via Employee Edit page -> Pranay sees Port Bird & Gate Pass on Home
    res_emp = as_user(c, "admin", site_dhr.id).post("/admin/employees/4070156", data={
        "name": "PRANAY SATAM",
        "department": "INFORMATION TECHNOLOGY",
        "email": "pms.dppl@jsw.in",
        "site_id": str(site_dhr.id),
        "status": "Active",
        "has_other_apps_section": "1",
        "other_app_ids": [str(port_bird.id), str(gate_pass.id)],
    })
    assert res_emp.status_code == 302
    home_html_2 = as_user(c, "4070156").get("/").get_data(as_text=True)
    assert "Port Bird" in home_html_2
    assert "Gate Pass" in home_html_2
    assert "Canteen Management" not in home_html_2

    # Unticking all apps removes them from Home again
    as_user(c, "admin", site_dhr.id).post("/admin/employees/4070156", data={
        "name": "PRANAY SATAM",
        "department": "INFORMATION TECHNOLOGY",
        "email": "pms.dppl@jsw.in",
        "site_id": str(site_dhr.id),
        "status": "Active",
        "has_other_apps_section": "1",
    })
    home_cleared = as_user(c, "4070156").get("/").get_data(as_text=True)
    assert "Port Bird" not in home_cleared
    assert "Gate Pass" not in home_cleared


def test_config_update_url_sanitization_and_department_grant(app):
    """Admin can update URLs, reject unsafe schemes, and grant access by department."""
    site_dhr = Site.query.filter_by(code="5130").one()
    emp = Employee(
        employee_id="4070999", name="Safety User", department="SAFETY",
        site_id=site_dhr.id, status="Active", source="manual",
    )
    db.session.add(emp)
    db.session.commit()

    c = app.test_client()
    _add_app_via_config(c, site_dhr.id, "DA", "DPPL Aarogyam", "", "#d9636c", "1")
    _add_app_via_config(c, site_dhr.id, "PB", "Port Bird", "https://dpplportbird.jsw.in/login", "#e8709f", "2")
    aarogyam = ExternalApp.query.filter_by(site_id=site_dhr.id, name="DPPL Aarogyam").one()

    res_upd = as_user(c, "admin", site_dhr.id).post("/admin/apps/other_apps?tab=apps", data={
        "action": "update",
        "app_id": str(aarogyam.id),
        "code": "DA",
        "name": "DPPL Aarogyam",
        "url": "172.21.25.30/aarogyam",
        "color": "#22c55e",
        "sort_order": "1",
        "is_active": "1",
    })
    assert res_upd.status_code == 302
    db.session.refresh(aarogyam)
    assert aarogyam.launch_url == "http://172.21.25.30/aarogyam"

    _add_app_via_config(c, site_dhr.id, "XX", "Unsafe App", "javascript:alert(1)")
    unsafe = ExternalApp.query.filter_by(site_id=site_dhr.id, name="Unsafe App").one()
    assert unsafe.launch_url == ""

    as_user(c, "admin", site_dhr.id).post("/apps/other_apps/access", data={
        "action": "add_group_grant",
        "subject_type": "department",
        "department": "SAFETY",
        "app_ids": [str(aarogyam.id)],
    })
    emp_deck = as_user(c, "4070999").get("/apps/other_apps/").get_data(as_text=True)
    assert "DPPL Aarogyam" in emp_deck
    assert "http://172.21.25.30/aarogyam" in emp_deck
    assert "Port Bird" not in emp_deck


def test_admin_upload_and_clear_app_icon(app):
    """Admin can upload an icon when creating or updating an app, and it renders on Home and Other Applications."""
    import io
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    site_jgd = Site.query.filter_by(code="5110").one()
    c = app.test_client()

    # 1. Create app on Jaigarh with uploaded PNG icon
    res_add = as_user(c, "admin", site_jgd.id).post(
        "/admin/apps/other_apps?tab=apps",
        data={
            "action": "create",
            "code": "WP",
            "name": "Weighbridge Portal",
            "url": "http://10.10.10.50/wb",
            "color": "#0ea5e9",
            "sort_order": "1",
            "icon_file": (io.BytesIO(png_bytes), "wb_logo.png"),
        },
        content_type="multipart/form-data",
    )
    assert res_add.status_code == 302
    wb = ExternalApp.query.filter_by(site_id=site_jgd.id, name="Weighbridge Portal").one()
    assert wb.icon_file.endswith("_wb_logo.png")

    # Reflected on Home screen and /apps/other_apps/ for admin & permitted employee
    home_html = as_user(c, "admin", site_jgd.id).get("/").get_data(as_text=True)
    expected_src = f"/apps/other_apps/icon/{wb.icon_file}"
    assert expected_src in home_html
    assert "http://10.10.10.50/wb" in home_html

    deck_html = as_user(c, "admin", site_jgd.id).get("/apps/other_apps/").get_data(as_text=True)
    assert expected_src in deck_html

    # Icon URL is accessible to regular employees too
    as_user(c, "admin", site_jgd.id).post("/admin/apps/other_apps?tab=emp_access", data={
        "action": "save_emp",
        "employee_id": "1007",
        "app_ids": [str(wb.id)],
    })
    emp_home = as_user(c, "1007", site_jgd.id).get("/").get_data(as_text=True)
    assert expected_src in emp_home
    icon_res = as_user(c, "1007", site_jgd.id).get(expected_src)
    assert icon_res.status_code == 200
    assert icon_res.data == png_bytes

    # 2. Reject invalid file extension cleanly
    res_bad = as_user(c, "admin", site_jgd.id).post(
        "/admin/apps/other_apps?tab=apps",
        data={
            "action": "update",
            "app_id": str(wb.id),
            "code": "WP",
            "name": "Weighbridge Portal",
            "url": "http://10.10.10.50/wb",
            "color": "#0ea5e9",
            "sort_order": "1",
            "is_active": "1",
            "icon_file": (io.BytesIO(b"bad"), "malware.exe"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "Unsupported icon format" in res_bad.get_data(as_text=True)
    db.session.refresh(wb)
    assert wb.icon_file.endswith("_wb_logo.png")

    # 3. Replace icon then clear uploaded icon
    as_user(c, "admin", site_jgd.id).post(
        "/admin/apps/other_apps?tab=apps",
        data={
            "action": "update",
            "app_id": str(wb.id),
            "code": "WP",
            "name": "Weighbridge Portal",
            "url": "http://10.10.10.50/wb",
            "color": "#0ea5e9",
            "sort_order": "1",
            "is_active": "1",
            "icon_file": (io.BytesIO(png_bytes), "wb_v2.png"),
        },
        content_type="multipart/form-data",
    )
    db.session.refresh(wb)
    assert wb.icon_file.endswith("_wb_v2.png")

    as_user(c, "admin", site_jgd.id).post(
        "/admin/apps/other_apps?tab=apps",
        data={
            "action": "update",
            "app_id": str(wb.id),
            "code": "WP",
            "name": "Weighbridge Portal",
            "url": "http://10.10.10.50/wb",
            "color": "#0ea5e9",
            "sort_order": "1",
            "is_active": "1",
            "clear_icon": "1",
        },
    )
    db.session.refresh(wb)
    assert wb.icon_file == ""

