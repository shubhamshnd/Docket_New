"""Platform administration: people & hierarchy (super admin), app configuration (super admin or app admin)."""
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import or_
from sqlalchemy.orm import selectinload

from core import approvals, sync
from core.access import (
    _use_grants_for_site,
    can,
    set_employee_use_access,
    site_enabled_modules,
    sync_module_employee_access,
    use_access_state,
)
from core.db import db
from core.models import (
    AppGrant,
    ApprovalNode,
    Employee,
    Site,
    departments as all_departments,
    emp_in_site,
    ensure_site_admin_account,
    site_admin_id_for,
)
from core.registry import APPS, get_setting, is_app_enabled_for_site, set_setting
from core.security import site_admin_required, superadmin_required

bp = Blueprint("admin", __name__, url_prefix="/admin")
SUBJECT_TYPES = {"all": "Everyone", "department": "Department", "employee": "Employee", "email": "Email address"}
PAGE_SIZE = 50


def _emp_or_none(emp_id):
    emp_id = (emp_id or "").strip()
    return db.session.get(Employee, emp_id) if emp_id else None


def _admin_allowed_sites():
    if g.user.is_superadmin:
        return Site.query.filter_by(is_active=True).order_by(Site.name).all()
    return [s for s in g.user.all_sites if s.is_active]


@bp.get("/")
def index():
    if not (g.user.is_superadmin or g.user.is_site_admin or any(can(g.user, a, "admin") for a in APPS)):
        abort(403)
    base = Employee.query.filter_by(status="Active")
    if g.get("site_id"):
        base = base.filter(emp_in_site(g.site_id))
    if not g.user.is_superadmin:
        base = base.filter(Employee.is_superadmin.is_(False))
    stats = {
        "employees": base.count(),
        "departments": len(all_departments(site_id=g.get("site_id"))),
        "no_manager": base.filter(Employee.reporting_manager_id.is_(None)).count(),
        "no_email": base.filter(Employee.email.is_(None)).count(),
    }
    return render_template("admin/index.html", stats=stats)


# ---------------------------------------------------------------- employees
@bp.get("/employees")
@site_admin_required
def employees():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "Active")
    source = request.args.get("source", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    query = Employee.query

    site_param = request.args.get("site")
    allowed_sites = _admin_allowed_sites()
    allowed_ids = {s.id for s in allowed_sites}

    if g.user.is_superadmin:
        if site_param == "all":
            selected_site = "all"
        elif site_param == "unassigned":
            selected_site = "unassigned"
            query = query.filter(Employee.site_id.is_(None), ~Employee.sites.any())
        elif site_param and site_param.isdigit():
            selected_site = int(site_param)
            query = query.filter(emp_in_site(selected_site))
        elif g.get("site_id"):
            selected_site = g.site_id
            query = query.filter(emp_in_site(g.site_id))
        else:
            selected_site = "all"
        sites = allowed_sites
        unassigned_count = Employee.query.filter(Employee.site_id.is_(None), ~Employee.sites.any()).count()
    else:
        if site_param and site_param.isdigit():
            if int(site_param) not in allowed_ids:
                abort(403)
            selected_site = int(site_param)
        elif g.get("site_id") and g.site_id in allowed_ids:
            selected_site = g.site_id
        elif allowed_sites:
            selected_site = allowed_sites[0].id
        else:
            abort(403)
        query = query.filter(emp_in_site(selected_site), Employee.is_superadmin.is_(False))
        sites = allowed_sites
        unassigned_count = 0

    if status:
        query = query.filter(Employee.status == status)
    if source:
        query = query.filter(Employee.source == source)
    if request.args.get("dept"):
        query = query.filter(Employee.department == request.args["dept"])
    if request.args.get("no_manager"):
        query = query.filter(Employee.reporting_manager_id.is_(None))
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Employee.name.ilike(like), Employee.employee_id.ilike(like),
                                 Employee.designation.ilike(like), Employee.email.ilike(like)))
    total = query.count()
    people = (
        query.options(selectinload(Employee.site), selectinload(Employee.sites), selectinload(Employee.manager))
        .order_by(Employee.name)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )
    dept_site = selected_site if isinstance(selected_site, int) else None
    return render_template("admin/employees.html", people=people, total=total, page=page, page_size=PAGE_SIZE,
                           departments=all_departments(site_id=dept_site), source=source, sites=sites, selected_site=selected_site,
                           unassigned_count=unassigned_count)


@bp.post("/employees/bulk-assign-site")
@superadmin_required
def bulk_assign_site():
    site_id = request.form.get("target_site_id", type=int)
    emp_ids = request.form.getlist("emp_ids")
    if site_id:
        if request.form.get("assign_unassigned"):
            count = Employee.query.filter(Employee.site_id.is_(None), ~Employee.sites.any()).update({"site_id": site_id}, synchronize_session=False)
            db.session.commit()
            flash(f"Assigned {count} unassigned employees to selected site.", "success")
        elif emp_ids:
            count = Employee.query.filter(Employee.employee_id.in_(emp_ids)).update({"site_id": site_id}, synchronize_session=False)
            db.session.commit()
            flash(f"Assigned {count} employees to selected site.", "success")
    return redirect(request.referrer or url_for("admin.employees"))


@bp.route("/employees/new", methods=["GET", "POST"])
@bp.route("/employees/<emp_id>", methods=["GET", "POST"])
@site_admin_required
def employee_edit(emp_id=None):
    emp = db.session.get(Employee, emp_id) if emp_id else None
    if emp_id and emp is None:
        abort(404)
    allowed_sites = _admin_allowed_sites()
    allowed_ids = {s.id for s in allowed_sites}
    if not g.user.is_superadmin and emp is not None:
        if emp.is_superadmin or not any(emp.belongs_to_site(sid) for sid in allowed_ids):
            abort(403)
    if request.method == "POST":
        f = request.form
        if emp is None:
            new_id = f.get("employee_id", "").strip()
            if not new_id or db.session.get(Employee, new_id):
                flash("Employee ID is missing or already exists.", "error")
                return redirect(request.url)
            emp = Employee(employee_id=new_id, source="manual")
            db.session.add(emp)
        else:
            emp.source = "manual"  # manual edits are preserved across future syncs
        for field in ("name", "designation", "department", "phone", "gender", "category", "status", "company_name"):
            setattr(emp, field, f.get(field, "").strip() or None)
        emp.name = emp.name or emp.employee_id
        emp.status = emp.status or "Active"
        emp.email = f.get("email", "").strip().lower() or None
        site_id_val = f.get("site_id", type=int) or None
        picked_site_ids = {int(x) for x in f.getlist("site_ids") if str(x).isdigit()}
        if not g.user.is_superadmin:
            picked_site_ids &= allowed_ids
            if site_id_val not in allowed_ids:
                site_id_val = None
            if not picked_site_ids and not site_id_val:
                default_sid = g.get("site_id") if g.get("site_id") in allowed_ids else (allowed_sites[0].id if allowed_sites else None)
                if default_sid:
                    site_id_val = default_sid
                    picked_site_ids.add(default_sid)
        if f.get("has_site_ids") == "1":
            if site_id_val:
                picked_site_ids.add(site_id_val)
            elif picked_site_ids:
                first_site = Site.query.filter(Site.id.in_(picked_site_ids)).order_by(Site.id).first()
                site_id_val = first_site.id if first_site else None
            if g.user.is_superadmin:
                emp.site_id = site_id_val
                emp.sites = Site.query.filter(Site.id.in_(picked_site_ids)).all() if picked_site_ids else []
            else:
                if emp.site_id is None or emp.site_id in allowed_ids:
                    emp.site_id = site_id_val
                other_sites = [s for s in emp.sites if s.id not in allowed_ids]
                new_own_sites = Site.query.filter(Site.id.in_(picked_site_ids)).all() if picked_site_ids else []
                emp.sites = other_sites + new_own_sites
        else:
            if g.user.is_superadmin:
                emp.site_id = site_id_val
            elif emp.site_id is None or emp.site_id in allowed_ids:
                emp.site_id = site_id_val
            if site_id_val:
                site_obj = db.session.get(Site, site_id_val)
                if site_obj and site_obj not in emp.sites:
                    emp.sites.append(site_obj)
        manager = _emp_or_none(f.get("manager_id"))
        if f.get("manager_id") and manager is None:
            flash("Reporting manager not found.", "error")
            return redirect(request.url)
        if manager and not g.user.is_superadmin and (manager.is_superadmin or not any(manager.belongs_to_site(sid) for sid in allowed_ids)):
            flash("Reporting manager must belong to your site.", "error")
            return redirect(request.url)
        if manager and _creates_cycle(emp, manager):
            flash("That manager reports (directly or indirectly) to this employee.", "error")
            return redirect(request.url)
        if (manager.employee_id if manager else None) != emp.reporting_manager_id:
            emp.manager_locked = True  # hand-edited: keep it across syncs
        emp.reporting_manager_id = manager.employee_id if manager else None
        if f.get("unlock_manager"):
            emp.manager_locked = False
        if g.user.is_superadmin and emp.employee_id != g.user.employee_id:
            emp.is_superadmin = bool(f.get("is_superadmin"))
            emp.is_site_admin = bool(f.get("is_site_admin"))
        if f.get("password"):
            emp.set_password(f["password"])

        curr_sid = g.get("site_id")
        target_ext_site_id = (curr_sid if curr_sid and emp.belongs_to_site(curr_sid) else None) or emp.site_id or curr_sid
        if f.get("has_site_modules_section") == "1":
            posted_mod_sid = f.get("module_access_site_id", type=int) or None
            target_mod_sid = (
                posted_mod_sid if (posted_mod_sid and emp.belongs_to_site(posted_mod_sid))
                else target_ext_site_id
            )
            if target_mod_sid:
                picked_modules = set(f.getlist("site_module_codes"))
                for mod_app in site_enabled_modules(target_mod_sid):
                    set_employee_use_access(emp, mod_app.code, target_mod_sid, mod_app.code in picked_modules)

        for appdef in APPS.values():
            if appdef.on_employee_edit_save and target_ext_site_id and is_app_enabled_for_site(appdef.code, target_ext_site_id):
                appdef.on_employee_edit_save(emp, f, target_ext_site_id)

        db.session.commit()
        flash("Saved.", "success")
        return redirect(url_for("admin.employee_edit", emp_id=emp.employee_id))
    curr_sid = g.get("site_id")
    ext_site_id = (curr_sid if emp and curr_sid and emp.belongs_to_site(curr_sid) else None) or (emp.site_id if emp else None) or curr_sid
    site_modules_list = site_enabled_modules(ext_site_id) if ext_site_id else []
    site_module_states = {
        mod_app.code: use_access_state(emp, mod_app.code, ext_site_id)
        for mod_app in site_modules_list
    }
    ext_ctx = {}
    emp_edit_panels = []
    for appdef in APPS.values():
        if appdef.employee_edit_template and ext_site_id and is_app_enabled_for_site(appdef.code, ext_site_id):
            ctx = appdef.employee_edit_context(emp, ext_site_id) if appdef.employee_edit_context else {}
            ext_ctx.update(ctx)
            emp_edit_panels.append((appdef, appdef.employee_edit_template, ctx))
    dept_scope_site = None if g.user.is_superadmin else (curr_sid or (allowed_sites[0].id if allowed_sites else None))
    return render_template(
        "admin/employee_edit.html", emp=emp,
        departments=all_departments(site_id=dept_scope_site), sites=allowed_sites,
        site_modules_list=site_modules_list, site_module_states=site_module_states,
        mod_site=db.session.get(Site, ext_site_id) if ext_site_id else None,
        emp_edit_panels=emp_edit_panels,
        ext_site=db.session.get(Site, ext_site_id) if ext_site_id else None,
        **ext_ctx,
    )


def _creates_cycle(emp, manager):
    seen, cur = set(), manager
    while cur is not None and cur.employee_id not in seen:
        if cur.employee_id == emp.employee_id:
            return True
        seen.add(cur.employee_id)
        cur = cur.manager
    return False


@bp.post("/employees/<emp_id>/impersonate")
@site_admin_required
def impersonate(emp_id):
    """Sign in as someone to test their view. The banner offers a way back."""
    emp = db.session.get(Employee, emp_id) or abort(404)
    allowed_ids = {s.id for s in _admin_allowed_sites()}
    if not g.user.is_superadmin:
        if emp.is_superadmin or not any(emp.belongs_to_site(sid) for sid in allowed_ids):
            abort(403)
    admin_id = g.user.employee_id
    current_site_id = g.get("site_id")
    current_app.logger.warning("%s is impersonating %s", admin_id, emp_id)
    session.clear()
    session.update(emp_id=emp.employee_id, impersonator=admin_id)
    if current_site_id and emp.belongs_to_site(current_site_id):
        session["active_site_id"] = current_site_id
    return redirect(url_for("main.home"))


def _get_odbc():
    odbc = (current_app.config.get("SOURCE_ODBC") or "").strip("\"' ")
    if not odbc or ("SERVER=" not in odbc.upper() and "DSN=" not in odbc.upper()):
        from dotenv import dotenv_values
        from pathlib import Path
        root = Path(current_app.root_path)
        env = {}
        for candidate in (root / ".env", root.parent / ".env"):
            if candidate.is_file():
                env = dotenv_values(candidate)
                break
        odbc = (env.get("SOURCE_ODBC") or "").strip("\"' ")
        if not odbc or ("SERVER=" not in odbc.upper() and "DSN=" not in odbc.upper()):
            if env.get("SOURCE_DB_SERVER"):
                server = env.get("SOURCE_DB_SERVER")
                port = env.get("SOURCE_DB_PORT", "1433")
                driver = env.get("SOURCE_DB_DRIVER", "SQL Server")
                db_name = env.get("SOURCE_DB_NAME", "")
                user = env.get("SOURCE_DB_USER", "")
                pwd = env.get("SOURCE_DB_PASSWORD", "")
                server_str = f"{server},{port}" if port else server
                parts = [f"DRIVER={{{driver}}}", f"SERVER={server_str}", f"DATABASE={db_name}"]
                if str(env.get("SOURCE_DB_TRUSTED_CONNECTION", "")).lower() in ("1", "true", "yes"):
                    parts.append("Trusted_Connection=yes")
                else:
                    if user:
                        parts.append(f"UID={user}")
                    if pwd:
                        parts.append(f"PWD={pwd}")
                odbc = ";".join(parts)
        if odbc and ("SERVER=" in odbc.upper() or "DSN=" in odbc.upper()):
            current_app.config["SOURCE_ODBC"] = odbc
    return odbc or ""


# ---------------------------------------------------------------- sync
VIEW_LABELS = {
    "view_EmployeeMaster_Report_Staff": "Employees (Staff)",
    "view_EmployeeMaster_Report_Associates": "Associates (Contractors)",
}


@bp.route("/sync", methods=["GET", "POST"])
@superadmin_required
def sync_page():
    result = None
    odbc = _get_odbc()
    saved_cfg = sync.get_sync_config()
    if request.method == "POST":
        deactivate = bool(request.form.get("deactivate_missing"))
        deactivate_unselected = bool(request.form.get("deactivate_unselected"))
        target_site_id = request.form.get("target_site_id", type=int) or g.get("site_id")
        try:
            if request.form.get("mode") == "file":
                upload = request.files.get("file")
                if not upload or not upload.filename:
                    raise ValueError("Choose a file to upload.")
                header, rows = sync.read_file(upload.filename, upload.stream)
                records = sync.normalize(header, rows, "upload")
                result = sync.upsert(records, default_site_id=target_site_id, deactivate_missing=deactivate)
            else:
                if not odbc:
                    raise ValueError("SOURCE_ODBC is not configured in .env.")
                views = request.form.getlist("views")
                if not views:
                    raise ValueError("Please select at least one view to sync (e.g. Employees).")
                active_only = bool(request.form.get("active_only"))

                # Persist sync choices so they remain the same until explicitly changed
                sync.save_sync_config(
                    views=views,
                    active_only=active_only,
                    deactivate_missing=deactivate,
                    deactivate_unselected=True,
                )
                saved_cfg = sync.get_sync_config()

                # Fetch company mapping from Mantra view_Transaction_Report
                company_map = sync.fetch_company_mapping(odbc)

                records = []
                for view in views:
                    header, rows = sync.fetch_view(odbc, view, active_only)
                    records += sync.normalize(header, rows, current_app.config["SOURCE_VIEWS"].get(view, view))
                # staff first so it wins inside one run as well
                records.sort(key=lambda r: sync.SOURCE_PRIORITY.get(r["source"], 9), reverse=True)
                result = sync.upsert(
                    records,
                    company_map=company_map,
                    default_site_id=target_site_id,
                    deactivate_missing=deactivate,
                    deactivate_unselected=True,
                )
            db.session.commit()
            total_kept = result.get("kept_manual", 0) + result.get("kept_staff", 0)
            msg = (
                f"Sync completed! Processed {result['received']} rows: "
                f"{result['inserted']} added, {result['updated']} updated, "
                f"{total_kept} preserved"
            )
            if result.get("deactivated"):
                msg += f", {result['deactivated']} marked inactive"
            msg += "."
            flash(msg, "success")
        except Exception as exc:  # report any source/file problem to the admin
            db.session.rollback()
            current_app.logger.exception("Employee sync failed")
            flash(f"Sync failed: {exc}", "error")
    return render_template(
        "admin/sync.html",
        result=result,
        views=current_app.config["SOURCE_VIEWS"],
        view_labels=VIEW_LABELS,
        saved_views=saved_cfg.get("views", ["view_EmployeeMaster_Report_Staff"]),
        saved_active_only=saved_cfg.get("active_only", True),
        saved_deactivate_missing=saved_cfg.get("deactivate_missing", False),
        saved_deactivate_unselected=saved_cfg.get("deactivate_unselected", False),
        columns=sync.COLUMNS,
        odbc_ready=bool(odbc),
        sites=Site.query.filter_by(is_active=True).order_by(Site.name).all(),
        active_site_id=g.get("site_id"),
    )


# ---------------------------------------------------------------- app configuration
def _app_admin(code):
    app = APPS.get(code) or abort(404)
    if not can(g.user, code, "admin"):
        abort(403)
    return app


@bp.get("/apps")
def apps():
    curr_site_id = g.get("site_id")
    mine = [
        a for a in APPS.values()
        if can(g.user, a.code, "admin") and (not curr_site_id or is_app_enabled_for_site(a.code, curr_site_id))
    ]
    if not mine:
        if g.user.is_superadmin or g.user.is_site_admin:
            return render_template("admin/apps.html", apps=[])
        abort(403)
    return render_template("admin/apps.html", apps=mine)


@bp.route("/apps/<code>", methods=["GET", "POST"])
def app_config(code):
    app = _app_admin(code)
    curr_site_id = g.get("site_id")
    if curr_site_id and not is_app_enabled_for_site(code, curr_site_id):
        flash(f"{app.name} is disabled for this site.", "error")
        return redirect(url_for("admin.apps"))
    if app.on_admin_config:
        app.on_admin_config()
    tab = request.args.get("tab", app.default_admin_tab)
    if not app.show_emp_access_tab and tab == "emp_access" and "emp_access" not in app.extra_admin_tabs:
        tab = app.default_admin_tab

    if request.method == "POST":
        if tab in app.extra_admin_tabs:
            post_fn = app.extra_admin_tabs[tab].get("post")
            redirect_params = (post_fn(curr_site_id) or {}) if post_fn else {}
            return redirect(url_for("admin.app_config", code=code, tab=tab, **redirect_params))
        if tab == "approvals" and app.on_approvals_post:
            app.on_approvals_post(curr_site_id)
            return redirect(url_for("admin.app_config", code=code, tab=tab))
        if tab == "settings" and app.on_settings_save:
            res = app.on_settings_save(app, curr_site_id)
            if res is False:
                return redirect(url_for("admin.app_config", code=code, tab=tab))
            if res is True:
                db.session.commit()
                flash("Configuration saved.", "success")
                return redirect(url_for("admin.app_config", code=code, tab=tab))
        if tab == "access" and app.on_access_post:
            res = app.on_access_post(request.form, curr_site_id)
            if res is False:
                return redirect(url_for("admin.app_config", code=code, tab=tab))
            if res is True:
                db.session.commit()
                return redirect(url_for("admin.app_config", code=code, tab=tab))
        handler = {
            "access": _save_grant,
            "emp_access": _save_emp_access,
            "approvals": _save_chart,
            "settings": _save_settings,
        }.get(tab)
        if handler and handler(app) is not False:
            db.session.commit()
            if tab != "emp_access":
                flash("Configuration saved.", "success")
        return redirect(url_for("admin.app_config", code=code, tab=tab))

    ext_ctx = {}
    if tab in app.extra_admin_tabs:
        ctx_fn = app.extra_admin_tabs[tab].get("context")
        if ctx_fn:
            ext_ctx.update(ctx_fn(curr_site_id) or {})
    elif tab == "access" and app.custom_access_context:
        ext_ctx.update(app.custom_access_context(curr_site_id) or {})
    elif tab == "approvals" and app.custom_approvals_context:
        ext_ctx.update(app.custom_approvals_context(curr_site_id) or {})

    grants_q = AppGrant.query.filter_by(app_code=code)
    if curr_site_id:
        grants_q = grants_q.filter((AppGrant.site_id == curr_site_id) | (AppGrant.site_id.is_(None)))
    grants = {}
    for gr in grants_q.all():
        grants.setdefault(gr.permission, []).append(gr)
    names = {e.employee_id: e.name for e in Employee.query.filter(Employee.employee_id.in_(
        [gr.subject_value for gs in grants.values() for gr in gs if gr.subject_type == "employee"])).all()}

    nodes = _app_chart_nodes(code, curr_site_id)
    inherited_chart_app = None
    if not nodes and getattr(app, "chart_fallback_app", None):
        inherited_chart_app = APPS.get(app.chart_fallback_app)
        if inherited_chart_app:
            nodes = _app_chart_nodes(inherited_chart_app.code, curr_site_id)
    preview_emp = _emp_or_none(request.args.get("preview"))
    if preview_emp and not g.user.is_superadmin and curr_site_id and not preview_emp.belongs_to_site(curr_site_id):
        preview_emp = None
    preview = approvals.plan(code, preview_emp, {k: True for k in app.conditions}, site_id=curr_site_id) if preview_emp else None
    people_q = Employee.query.filter_by(status="Active")
    if curr_site_id:
        people_q = people_q.filter(emp_in_site(curr_site_id))
    people = people_q.order_by(Employee.name).all()
    covered_summary = approvals.summarize_covered_employees(approvals.covered_employees_map(nodes, people))
    hod_node_ids = {n.id for n in nodes if approvals.is_hod_level(n)}

    emp_use_states, has_everyone_use, site_module_enabled = {}, False, True
    if app.show_emp_access_tab:
        use_rows = _use_grants_for_site(code, curr_site_id)
        has_everyone_use = any(gr.permission == "use" and gr.subject_type == "all" for gr in use_rows)
        site_module_enabled = is_app_enabled_for_site(code, curr_site_id) if curr_site_id else True
        emp_use_states = {
            e.employee_id: use_access_state(e, code, curr_site_id, grants=use_rows)
            for e in people
        }

    return render_template(
        "admin/app_config.html", app=app, tab=tab, grants=grants, names=names, subject_types=SUBJECT_TYPES,
        departments=all_departments(site_id=g.get("site_id")),
        settings={k: get_setting(code, k, site_id=curr_site_id) for k in app.all_settings},
        roots=[n for n in nodes if n.parent_id is None], nodes=nodes, preview_emp=preview_emp, preview=preview,
        people=people, covered_summary=covered_summary, hod_node_ids=hod_node_ids,
        inherited_chart_app=inherited_chart_app,
        sites=_admin_allowed_sites(),
        site=db.session.get(Site, curr_site_id) if curr_site_id else None,
        emp_use_states=emp_use_states, has_everyone_use=has_everyone_use,
        site_module_enabled=site_module_enabled,
        **ext_ctx,
    )


@bp.get("/apps/<code>/approvals/<int:node_id>/employees")
def approval_node_employees(code, node_id):
    app = _app_admin(code)
    curr_site_id = g.get("site_id")
    if curr_site_id and not is_app_enabled_for_site(code, curr_site_id):
        abort(403)
    own_nodes = _app_chart_nodes(code, curr_site_id)
    node = db.session.get(ApprovalNode, node_id or 0)
    fallback_code = getattr(app, "chart_fallback_app", None)
    if not own_nodes and fallback_code:
        if node is None or node.app_code != fallback_code:
            abort(404)
        chart_app_code = fallback_code
    else:
        if node is None or node.app_code != code:
            abort(404)
        chart_app_code = code
    if curr_site_id and node.site_id and node.site_id != curr_site_id:
        abort(404)
    target_site_id = node.site_id or curr_site_id
    nodes = _app_chart_nodes(chart_app_code, target_site_id)
    people_q = Employee.query.filter_by(status="Active")
    if target_site_id:
        people_q = people_q.filter(emp_in_site(target_site_id))
    people = people_q.order_by(Employee.name).all()
    covered = approvals.covered_employees_map(nodes, people)
    emps = covered.get(node.id, [])
    counts = approvals.summarize_covered_employees({node.id: emps}).get(
        node.id, {"total": 0, "staff": 0, "associates": 0, "other": 0}
    )
    return jsonify({
        "node_id": node.id,
        "label": node.label,
        "departments": node.entry_list,
        "counts": counts,
        "employees": [
            {
                "id": e.employee_id,
                "name": e.name,
                "designation": e.designation or "",
                "department": e.department or "",
                "source": e.source or "manual",
            }
            for e in emps
        ],
    })


def _save_grant(app):
    f = request.form
    curr_site_id = g.get("site_id")

    if f.get("remove"):
        grant = db.session.get(AppGrant, f.get("remove", type=int))
        if grant and grant.app_code == app.code:
            if not g.user.is_superadmin and curr_site_id and grant.site_id != curr_site_id:
                abort(403)
            if grant.permission == "admin" and not g.user.is_superadmin:
                flash("Only a super admin can change application admins.", "error")
                return False
            db.session.delete(grant)
        return None
    if f.get("unblock_all") == "1":
        dq = AppGrant.query.filter_by(app_code=app.code, permission="deny_use")
        if curr_site_id:
            if g.user.is_superadmin:
                dq = dq.filter((AppGrant.site_id == curr_site_id) | (AppGrant.site_id.is_(None)))
            else:
                dq = dq.filter(AppGrant.site_id == curr_site_id)
        for gr in dq.all():
            db.session.delete(gr)
        return None
    perm, kind = f.get("permission"), f.get("subject_type")
    valid_perm = (perm in app.all_permissions) or (perm and perm.startswith("notify_"))
    if not valid_perm or kind not in SUBJECT_TYPES:
        abort(400)
    if perm == "admin" and not g.user.is_superadmin:
        flash("Only a super admin can change application admins.", "error")
        return False
    value = ""
    if kind == "all":
        value = ""
    elif kind == "department":
        value = f.get("department", "")
    elif kind == "employee":
        value = f.get("employee_id", "").strip()
        # Older cached employee pickers submitted the visible "ID · Name" label.
        # Store grants against the canonical employee ID regardless of picker version.
        if "·" in value:
            value = value.split("·", 1)[0].strip()
        if value and "@" in value and "." in value and not db.session.get(Employee, value):
            kind = "email"
            value = value.lower()

    if kind == "email":
        if not value:
            value = f.get("email", "").strip().lower()
        bad = (not value or "@" not in value or "." not in value)
        if not bad and app.strict_email_grants:
            import re
            bad = not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$", value)
        if bad:
            flash("Enter a valid email address.", "error")
            return False

    target_emp = db.session.get(Employee, value) if kind == "employee" else None
    if kind == "employee" and not target_emp:
        flash("Employee not found.", "error")
        return False
    if kind == "employee" and not g.user.is_superadmin and curr_site_id and not target_emp.belongs_to_site(curr_site_id):
        flash("Employee does not belong to this site.", "error")
        return False
    if kind != "all" and not value:
        flash("Choose who gets this permission.", "error")
        return False

    if perm == "use" and kind == "employee":
        deny_q = AppGrant.query.filter_by(
            app_code=app.code, permission="deny_use", subject_type="employee", subject_value=value
        )
        if curr_site_id:
            deny_q = deny_q.filter_by(site_id=curr_site_id)
        for dgr in deny_q.all():
            db.session.delete(dgr)

    q = AppGrant.query.filter_by(app_code=app.code, permission=perm, subject_type=kind, subject_value=value)
    if curr_site_id:
        q = q.filter_by(site_id=curr_site_id)
    else:
        q = q.filter(AppGrant.site_id.is_(None))
    if not q.first():
        db.session.add(AppGrant(app_code=app.code, permission=perm, subject_type=kind, subject_value=value, site_id=curr_site_id))


def _save_emp_access(app):
    """Manage per-employee 'use' access and site-wide Everyone/Restricted mode for a module."""
    curr_site_id = g.get("site_id")
    action = request.form.get("action")
    if action == "restrict_to_selected":
        for gr in AppGrant.query.filter_by(
            app_code=app.code, permission="use", subject_type="all", subject_value="", site_id=curr_site_id
        ).all():
            db.session.delete(gr)
        global_all = AppGrant.query.filter(
            AppGrant.app_code == app.code, AppGrant.permission == "use",
            AppGrant.subject_type == "all", AppGrant.subject_value == "",
            AppGrant.site_id.is_(None),
        ).first()
        if global_all:
            if curr_site_id:
                for st in Site.query.filter(Site.is_active.is_(True), Site.id != curr_site_id).all():
                    if is_app_enabled_for_site(app.code, st.id):
                        exists = AppGrant.query.filter_by(
                            app_code=app.code, permission="use", subject_type="all",
                            subject_value="", site_id=st.id,
                        ).first()
                        if not exists:
                            db.session.add(AppGrant(
                                app_code=app.code, permission="use", subject_type="all",
                                subject_value="", site_id=st.id,
                            ))
            db.session.delete(global_all)
        db.session.flush()
        for dgr in AppGrant.query.filter_by(app_code=app.code, permission="deny_use", site_id=curr_site_id).all():
            d_emp = db.session.get(Employee, dgr.subject_value)
            if d_emp is None or not use_access_state(d_emp, app.code, curr_site_id)["group"]:
                db.session.delete(dgr)
        flash("Restricted access to selected employees and departments for this site.", "success")
        return True

    if action == "allow_everyone":
        exists = AppGrant.query.filter_by(
            app_code=app.code, permission="use", subject_type="all", subject_value=""
        ).filter((AppGrant.site_id == curr_site_id) | (AppGrant.site_id.is_(None))).first()
        if not exists:
            db.session.add(AppGrant(
                app_code=app.code, permission="use", subject_type="all", subject_value="", site_id=curr_site_id
            ))
        for dgr in AppGrant.query.filter_by(app_code=app.code, permission="deny_use", site_id=curr_site_id).all():
            db.session.delete(dgr)
        flash("Opened access to everyone at this site.", "success")
        return True

    if action == "save_emp_access":
        people_q = Employee.query.filter_by(status="Active")
        if curr_site_id:
            people_q = people_q.filter(emp_in_site(curr_site_id))
        site_employees = people_q.all()
        picked_ids = set(request.form.getlist("emp_ids"))
        sync_module_employee_access(app.code, curr_site_id, site_employees, picked_ids)
        flash(f"Saved employee-wise access for {app.name}.", "success")
        return True

    return False


def _app_chart_nodes(app_code, curr_site_id):
    q = ApprovalNode.query.filter_by(app_code=app_code)
    if curr_site_id:
        q = q.filter_by(site_id=curr_site_id)
    return q.order_by(ApprovalNode.position, ApprovalNode.id).all()


def _materialize_fallback_chart(app, curr_site_id):
    """Clone fallback app's org chart for this app & site so edits customize it without altering the shared chart."""
    fallback_code = getattr(app, "chart_fallback_app", None)
    if not fallback_code or _app_chart_nodes(app.code, curr_site_id):
        return {}
    src_nodes = _app_chart_nodes(fallback_code, curr_site_id)
    if not src_nodes:
        return {}
    children_by_parent = {}
    for n in src_nodes:
        children_by_parent.setdefault(n.parent_id, []).append(n)
    src_ids = {n.id for n in src_nodes}
    queue = [n for n in src_nodes if n.parent_id not in src_ids]
    id_map = {}
    with db.session.no_autoflush:
        while queue:
            src = queue.pop(0)
            if src.id in id_map:
                continue
            parent_clone = id_map.get(src.parent_id)
            clone = ApprovalNode(
                app_code=app.code,
                site_id=src.site_id if src.site_id is not None else curr_site_id,
                parent_id=parent_clone.id if parent_clone else None,
                label=src.label,
                position=src.position,
                condition=src.condition,
                entry_departments=src.entry_departments,
                entry_all=src.entry_all,
            )
            db.session.add(clone)
            clone.members = list(src.members)
            db.session.flush()
            id_map[src.id] = clone
            queue.extend(children_by_parent.get(src.id, []))
    return id_map


def _node(app, node_id):
    node = db.session.get(ApprovalNode, node_id or 0)
    if node is None or node.app_code != app.code:
        abort(404)
    return node


def _save_chart(app):
    """Org chart edits. In-flight requests keep their snapshotted approvers; new submissions use the new chart."""
    f = request.form
    action = f.get("action")
    curr_site_id = g.get("site_id")
    fallback_code = getattr(app, "chart_fallback_app", None)
    cloned_map = {}
    if fallback_code and not _app_chart_nodes(app.code, curr_site_id):
        cloned_map = _materialize_fallback_chart(app, curr_site_id)

    def _resolve_id(raw_id):
        if raw_id and raw_id in cloned_map:
            return cloned_map[raw_id].id
        return raw_id

    def _get_chart_node(raw_id):
        resolved = _resolve_id(raw_id)
        node = db.session.get(ApprovalNode, resolved or 0)
        if node is None:
            abort(404)
        if node.app_code != app.code:
            if fallback_code and node.app_code == fallback_code:
                flash("The org chart was updated; please retry on the refreshed chart.", "error")
                return False
            abort(404)
        return node

    if action == "add":
        raw_parent_id = f.get("parent_id", type=int)
        if raw_parent_id:
            parent = _get_chart_node(raw_parent_id)
            if parent is False:
                return False
        else:
            parent = None
        target_site_id = parent.site_id if parent else curr_site_id
        if parent:
            siblings = parent.children
        else:
            q = ApprovalNode.query.filter_by(app_code=app.code, parent_id=None)
            if target_site_id:
                q = q.filter_by(site_id=target_site_id)
            siblings = q.all()
        db.session.add(ApprovalNode(app_code=app.code, site_id=target_site_id, parent=parent,
                                    label=f.get("label", "").strip() or "New level",
                                    position=len(siblings)))
        return None
    node = _get_chart_node(f.get("node_id", type=int))
    if node is False:
        return False
    if curr_site_id and node.site_id and node.site_id != curr_site_id:
        abort(403)
    if action == "update":
        node.label = f.get("label", "").strip() or node.label
        conds = list(dict.fromkeys(c for c in f.getlist("condition") if c in app.conditions))
        node.condition = ",".join(conds)
        node.entry_departments = "\n".join(d for d in f.getlist("entry_departments") if d)
        node.entry_all = f.get("entry_all") == "1"
        raw_new_parent_id = f.get("parent_id", type=int)
        if raw_new_parent_id:
            new_parent = _get_chart_node(raw_new_parent_id)
            if new_parent is False:
                return False
        else:
            new_parent = None
        if new_parent and curr_site_id and new_parent.site_id and new_parent.site_id != curr_site_id:
            abort(403)
        probe = new_parent
        while probe is not None:  # can't move a box under itself
            if probe.id == node.id:
                flash("A level can't report to one of its own sub-levels.", "error")
                return False
            probe = probe.parent
        node.parent = new_parent
    elif action == "delete":
        for child in list(node.children):  # keep sub-levels: they move up one level
            child.parent = node.parent
        db.session.flush()
        db.session.delete(node)
    elif action == "add_member":
        emp = _emp_or_none(f.get("employee_id"))
        if emp is None:
            flash("Employee not found.", "error")
            return False
        if not g.user.is_superadmin and curr_site_id and not emp.belongs_to_site(curr_site_id):
            flash("Employee does not belong to this site.", "error")
            return False
        if emp not in node.members:
            node.members.append(emp)
        if approvals.is_hod_level(node):
            dept = (emp.department or "").strip()
            if dept:
                existing_norm = {approvals.norm_dept(d) for d in node.entry_list}
                if approvals.norm_dept(dept) not in existing_norm:
                    current = list(node.entry_list)
                    current.append(dept)
                    node.entry_departments = "\n".join(current)
                if (node.label or "").strip().lower() in ("new level", "hod level", ""):
                    node.label = f"HOD - {dept}"
    elif action == "remove_member":
        node.members = [m for m in node.members if m.employee_id != f.get("employee_id")]
    else:
        abort(400)
    return None


def _save_settings(app):
    curr_site_id = g.get("site_id")
    for key, spec in app.all_settings.items():
        raw = request.form.get(key)
        if spec["type"] in ("bool", "checkbox"):
            value = raw == "1"
        elif spec["type"] == "int":
            if raw is None:
                cur_val = get_setting(app.code, key, site_id=curr_site_id)
                value = int(spec["default"] if cur_val is None else cur_val)
            else:
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    flash(f"{spec['label']}: enter a whole number.", "error")
                    return False
        elif spec["type"] == "choice":
            value = raw if raw in spec["choices"] else spec["default"]
        else:
            value = (raw or "").strip()
        set_setting(app.code, key, value, site_id=curr_site_id)


def _apply_site_modules(site_id, enabled_codes):
    """Persist per-site enabled state and ensure default 'use -> all' grant when enabled."""
    for appdef in APPS.values():
        if not appdef.site_configurable:
            continue
        code = appdef.code
        is_on = code in enabled_codes
        set_setting(code, "enabled", is_on, site_id=site_id)
        if is_on and appdef.default_use_all_on_site_enable and not AppGrant.query.filter_by(app_code=code, permission="use", site_id=site_id).first():
            if not AppGrant.query.filter_by(app_code=code, permission="use", subject_type="all", subject_value="").filter(
                (AppGrant.site_id == site_id) | (AppGrant.site_id.is_(None))
            ).first():
                db.session.add(AppGrant(
                    site_id=site_id, app_code=code, permission="use", subject_type="all", subject_value=""
                ))


# ---------------------------------------------------------------- sites
@bp.route("/sites", methods=["GET", "POST"])
@superadmin_required
def sites_page():
    from core.models import Site
    configurable = [a for a in APPS.values() if a.site_configurable]
    default_enabled = [a.code for a in configurable if a.site_default_enabled]
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            code = request.form.get("code", "").strip()
            name = request.form.get("name", "").strip()
            if not code or not name:
                flash("Site code and name are required.", "error")
            elif Site.query.filter_by(code=code).first():
                flash(f"Site code '{code}' already exists.", "error")
            else:
                site = Site(code=code, name=name, is_active=True)
                db.session.add(site)
                db.session.flush()
                ensure_site_admin_account(site)
                enabled_codes = set(request.form.getlist("enabled_apps") or default_enabled)
                _apply_site_modules(site.id, enabled_codes)
                db.session.commit()
                flash(
                    f"Site '{name}' ({code}) added with site admin '{site_admin_id_for(site)}' (password: admin123). "
                    "Now download its sync client.",
                    "success",
                )
                return redirect(url_for("site_sync.client", site_id=site.id))
        elif action == "save_modules":
            site_id = request.form.get("site_id", type=int)
            site = db.session.get(Site, site_id)
            if site:
                enabled_codes = set(request.form.getlist("enabled_apps"))
                _apply_site_modules(site.id, enabled_codes)
                db.session.commit()
                flash(f"Updated enabled applications for {site.name}.", "success")
        elif action == "toggle":
            site_id = request.form.get("site_id", type=int)
            site = db.session.get(Site, site_id)
            if site:
                site.is_active = not site.is_active
                db.session.commit()
                flash(f"Site '{site.name}' status updated.", "success")
        elif action == "edit":
            site_id = request.form.get("site_id", type=int)
            site = db.session.get(Site, site_id)
            if site:
                name = request.form.get("name", "").strip()
                if name:
                    site.name = name
                    db.session.commit()
                    flash(f"Site '{site.code}' updated.", "success")
        return redirect(url_for("admin.sites_page"))

    sites = Site.query.order_by(Site.code).all()
    site_admins = {s.id: site_admin_id_for(s) for s in sites}
    site_modules = {s.id: {a.code: is_app_enabled_for_site(a.code, s.id) for a in configurable} for s in sites}
    return render_template("admin/sites.html", sites=sites, site_admins=site_admins,
                           configurable_apps=configurable, site_modules=site_modules)
    

