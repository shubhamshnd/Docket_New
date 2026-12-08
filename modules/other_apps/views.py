from pathlib import Path
import uuid

from flask import Blueprint, abort, current_app, flash, g, make_response, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

from core.access import can
from core.db import db
from core.models import AppGrant, Employee, Site, departments as all_departments, emp_in_site
from core.security import permission_required

from .models import (
    ExternalApp,
    ExternalAppGrant,
    apps_for_user,
    ensure_other_apps_ready,
    normalize_app_url,
)

CODE = "other_apps"
bp = Blueprint(CODE, __name__, template_folder="templates")
ALLOWED_ICON_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg"}


def _icon_upload_dir():
    upload_dir = Path(current_app.instance_path) / "uploads" / "other_apps_icons"
    upload_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir


def _save_app_icon(file_obj):
    """Save an uploaded icon image and return (filename, error_msg)."""
    if not file_obj or not file_obj.filename:
        return "", None
    orig_name = Path(file_obj.filename).name
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_ICON_EXTS:
        return "", f"Unsupported icon format '{ext or 'unknown'}'. Upload PNG, JPG, SVG, WEBP, GIF, or ICO."
    safe_name = secure_filename(orig_name) or f"icon{ext}"
    unique_name = f"app_{uuid.uuid4().hex[:10]}_{safe_name}"
    file_obj.save(_icon_upload_dir() / unique_name)
    return unique_name, None


def _delete_icon_file(filename):
    if not filename:
        return
    if ExternalApp.query.filter_by(icon_file=filename).count() > 0:
        return
    try:
        target = _icon_upload_dir() / Path(filename).name
        if target.is_file():
            target.unlink()
    except OSError:
        pass


def _can_manage(emp, site_id):
    return bool(emp and (emp.is_superadmin or can(emp, CODE, "admin", site_id=site_id) or can(emp, CODE, "masters", site_id=site_id)))


@bp.get("/icon/<path:filename>")
def app_icon(filename):
    safe = Path(filename).name
    resp = make_response(send_from_directory(_icon_upload_dir(), safe))
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
    return resp


@bp.get("/")
def index():
    ensure_other_apps_ready()
    site_id = g.get("site_id")
    is_admin = _can_manage(g.user, site_id)
    apps = apps_for_user(g.user, site_id, include_all_for_admin=is_admin)
    if not apps and not is_admin:
        abort(403)
    site_name = g.site.name if g.get("site") else ""
    return render_template(
        "other_apps/index.html",
        apps=apps,
        is_admin=is_admin,
        site_name=site_name,
    )


def _sync_employee_app_grants(emp_id, site_id, selected_app_ids):
    """Replace an employee's direct ExternalAppGrant ticks on site_id with selected_app_ids."""
    site_app_ids = {
        a.id for a in ExternalApp.query.filter_by(site_id=site_id).all()
    }
    selected = {aid for aid in selected_app_ids if aid in site_app_ids}
    if site_app_ids:
        existing = ExternalAppGrant.query.filter(
            ExternalAppGrant.external_app_id.in_(site_app_ids),
            ExternalAppGrant.subject_type == "employee",
            ExternalAppGrant.subject_value == emp_id,
        ).all()
        existing_map = {gr.external_app_id: gr for gr in existing}
        for aid, gr in existing_map.items():
            if aid not in selected:
                db.session.delete(gr)
        for aid in selected:
            if aid not in existing_map:
                db.session.add(ExternalAppGrant(
                    external_app_id=aid,
                    subject_type="employee",
                    subject_value=emp_id,
                ))
    use_grant = AppGrant.query.filter_by(
        app_code=CODE, permission="use", subject_type="employee", subject_value=emp_id, site_id=site_id
    ).first()
    if selected and not use_grant:
        db.session.add(AppGrant(
            app_code=CODE, permission="use", subject_type="employee", subject_value=emp_id, site_id=site_id
        ))
    elif not selected and use_grant:
        db.session.delete(use_grant)


def _handle_access_post(site_id):
    """Process Employee Access and Group Grant form actions for site_id."""
    action = request.form.get("action")
    emp_id = (request.values.get("employee_id") or "").strip()
    selected_emp = db.session.get(Employee, emp_id) if emp_id else None

    if action == "save_emp" and site_id:
        if not selected_emp:
            flash("Select a valid employee first.", "error")
            return False, None
        picked_ids = {int(x) for x in request.form.getlist("app_ids") if str(x).isdigit()}
        _sync_employee_app_grants(selected_emp.employee_id, site_id, picked_ids)
        db.session.commit()
        flash(f"Updated access ({len(picked_ids)} app(s)) for {selected_emp.name} ({selected_emp.employee_id}).", "success")
        return True, selected_emp.employee_id

    if action == "add_group_grant" and site_id:
        site_apps = ExternalApp.query.filter_by(site_id=site_id, is_active=True).all()
        app_ids = {int(x) for x in request.form.getlist("app_ids") if str(x).isdigit()}
        subj_type = request.form.get("subject_type")
        subj_val = request.form.get("department", "").strip() if subj_type == "department" else ""
        if subj_type not in ("all", "department") or (subj_type == "department" and not subj_val):
            flash("Choose Everyone or a valid Department.", "error")
            return False, emp_id or None
        site_app_ids = {a.id for a in site_apps}
        added = 0
        for aid in (app_ids & site_app_ids):
            exists = ExternalAppGrant.query.filter_by(
                external_app_id=aid, subject_type=subj_type, subject_value=subj_val
            ).first()
            if not exists:
                db.session.add(ExternalAppGrant(external_app_id=aid, subject_type=subj_type, subject_value=subj_val))
                added += 1
        db.session.commit()
        flash(f"Added {added} group grant(s).", "success")
        return True, emp_id or None

    if action == "remove_grant":
        gr = db.session.get(ExternalAppGrant, request.form.get("grant_id", type=int) or 0)
        if gr:
            db.session.delete(gr)
            db.session.commit()
            flash("Access removed.", "success")
        return True, emp_id or None

    return False, emp_id or None


def _access_context(site_id, emp_id=""):
    """Build template context for managing per-employee and group ExternalApp access on site_id."""
    site_apps = (ExternalApp.query
                 .filter_by(site_id=site_id, is_active=True)
                 .order_by(ExternalApp.sort_order, ExternalApp.name)
                 .all()) if site_id else []
    selected_emp = db.session.get(Employee, emp_id) if emp_id else None

    site_app_ids = [a.id for a in site_apps]
    all_grants = (ExternalAppGrant.query
                  .filter(ExternalAppGrant.external_app_id.in_(site_app_ids))
                  .all()) if site_app_ids else []

    emp_direct_ids = set()
    emp_inherited_ids = set()
    if selected_emp:
        for gr in all_grants:
            if gr.subject_type == "employee" and gr.subject_value == selected_emp.employee_id:
                emp_direct_ids.add(gr.external_app_id)
            elif gr.matches(selected_emp):
                emp_inherited_ids.add(gr.external_app_id)

    emp_ids_granted = {gr.subject_value for gr in all_grants if gr.subject_type == "employee"}
    emp_names = {
        e.employee_id: e.name
        for e in Employee.query.filter(Employee.employee_id.in_(emp_ids_granted)).all()
    } if emp_ids_granted else {}

    grants_by_app = {}
    for gr in all_grants:
        grants_by_app.setdefault(gr.external_app_id, []).append(gr)

    site_employees = (Employee.query
                      .filter(emp_in_site(site_id), Employee.status == "Active")
                      .order_by(Employee.name)
                      .all()) if site_id else []

    return {
        "site_apps": site_apps,
        "selected_emp": selected_emp,
        "emp_direct_ids": emp_direct_ids,
        "emp_inherited_ids": emp_inherited_ids,
        "grants_by_app": grants_by_app,
        "emp_names": emp_names,
        "departments": all_departments(site_id=site_id),
        "site_employees": site_employees,
    }


def _handle_manage_post(site_id):
    """Process ExternalApp create/update/delete actions for site_id."""
    action = request.form.get("action")
    if action == "create" and site_id:
        name = (request.form.get("name") or "").strip()
        code = (request.form.get("code") or "").strip()[:10] or "".join(p[0] for p in name.split()[:2]).upper() or "AP"
        url = normalize_app_url(request.form.get("url"))
        color = (request.form.get("color") or "#38bdf8").strip()[:20]
        sort_order = request.form.get("sort_order", type=int) or (
            (ExternalApp.query.filter_by(site_id=site_id).count() or 0) + 1
        )
        if not name:
            flash("Application name is required.", "error")
            return False
        if ExternalApp.query.filter_by(site_id=site_id, name=name).first():
            flash(f"'{name}' already exists for this site.", "error")
            return False
        icon_file, icon_err = _save_app_icon(request.files.get("icon_file"))
        if icon_err:
            flash(icon_err, "error")
            return False
        db.session.add(ExternalApp(
            site_id=site_id, code=code, name=name, url=url, color=color,
            icon_file=icon_file, sort_order=sort_order, is_active=True,
        ))
        db.session.commit()
        flash(f"Added '{name}'.", "success")
        return True

    item = db.session.get(ExternalApp, request.form.get("app_id", type=int) or 0)
    if not item or (site_id and item.site_id != site_id):
        abort(404)

    if action == "update":
        new_name = (request.form.get("name") or "").strip()
        if not new_name:
            flash("Application name cannot be empty.", "error")
            return False
        dup = ExternalApp.query.filter(
            ExternalApp.site_id == item.site_id,
            ExternalApp.name == new_name,
            ExternalApp.id != item.id,
        ).first()
        if dup:
            flash(f"Another app named '{new_name}' already exists.", "error")
            return False
        new_icon, icon_err = _save_app_icon(request.files.get("icon_file"))
        if icon_err:
            flash(icon_err, "error")
            return False
        old_icon = item.icon_file
        if new_icon:
            item.icon_file = new_icon
        elif request.form.get("clear_icon") == "1":
            item.icon_file = ""
        item.name = new_name
        item.code = (request.form.get("code") or item.code).strip()[:10] or item.code
        item.url = normalize_app_url(request.form.get("url"))
        item.color = (request.form.get("color") or item.color).strip()[:20]
        if request.form.get("sort_order") not in (None, ""):
            item.sort_order = request.form.get("sort_order", type=int) or 0
        item.is_active = request.form.get("is_active") == "1"
        db.session.commit()
        if old_icon and old_icon != item.icon_file:
            _delete_icon_file(old_icon)
        flash(f"Updated '{item.name}'.", "success")
        return True

    if action == "delete":
        name = item.name
        old_icon = item.icon_file
        db.session.delete(item)
        db.session.commit()
        if old_icon:
            _delete_icon_file(old_icon)
        flash(f"Deleted '{name}'.", "success")
        return True

    return False


@bp.route("/access", methods=["GET", "POST"])
@permission_required(CODE, "masters")
def access():
    ensure_other_apps_ready()
    site_id = g.get("site_id")
    site = db.session.get(Site, site_id) if site_id else None
    if request.method == "POST":
        _, target_emp_id = _handle_access_post(site_id)
        return redirect(url_for("other_apps.access", employee_id=target_emp_id or None))

    emp_id = (request.values.get("employee_id") or "").strip()
    ctx = _access_context(site_id, emp_id)
    return render_template("other_apps/access.html", site=site, **ctx)


@bp.route("/manage", methods=["GET", "POST"])
@permission_required(CODE, "masters")
def manage():
    ensure_other_apps_ready()
    site_id = g.get("site_id")
    site = db.session.get(Site, site_id) if site_id else None
    if request.method == "POST":
        _handle_manage_post(site_id)
        return redirect(url_for("other_apps.manage"))

    items = (ExternalApp.query
             .filter_by(site_id=site_id)
             .order_by(ExternalApp.sort_order, ExternalApp.name)
             .all()) if site_id else []
    return render_template("other_apps/manage.html", site=site, items=items)
