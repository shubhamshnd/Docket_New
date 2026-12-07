from flask import g

from core.models import AppGrant, Employee
from core.registry import APPS, get_setting


def permissions_of(emp, app_code, site_id=None):
    """Set of permissions emp holds in app_code (cached for the request)."""
    if emp is None:
        return set()
    sid = site_id if site_id is not None else getattr(g, "site_id", None)
    cache = g.setdefault("_perm_cache", {})
    key = (emp.employee_id, app_code, sid)
    if key not in cache:
        if emp.is_superadmin:
            perms = set(APPS[app_code].all_permissions)
        else:
            q = AppGrant.query.filter_by(app_code=app_code)
            if sid is not None:
                q = q.filter((AppGrant.site_id == sid) | (AppGrant.site_id.is_(None)))
            perms = {gr.permission for gr in q if gr.matches(emp, site_id=sid)}
            if "admin" in perms:
                perms = set(APPS[app_code].all_permissions)
        cache[key] = perms
    return cache[key]


def can(emp, app_code, perm, site_id=None):
    return perm in permissions_of(emp, app_code, site_id=site_id)


def visible_apps(emp):
    """Apps to show on the home grid: any permission (or app-specific visibility), and live."""
    sid = getattr(g, "site_id", None)
    out = []
    for app in APPS.values():
        perms = permissions_of(emp, app.code)
        if app.is_visible is not None:
            if app.is_visible(emp, sid) and (get_setting(app.code, "enabled") or "admin" in perms):
                out.append(app)
            continue
        if perms and (get_setting(app.code, "enabled") or "admin" in perms):
            out.append(app)
    return out


def holders(app_code, perm, site_id=None):
    """Active employees explicitly granted perm (department/employee/email grants; 'all' is ignored)."""
    people = {}
    sid = site_id if site_id is not None else getattr(g, "site_id", None)
    q = AppGrant.query.filter_by(app_code=app_code, permission=perm)
    if sid is not None:
        q = q.filter((AppGrant.site_id == sid) | (AppGrant.site_id.is_(None)))
    for gr in q:
        if gr.subject_type == "employee":
            eq = Employee.query.filter_by(employee_id=gr.subject_value)
            if sid is not None:
                eq = eq.filter((Employee.site_id == sid) | (Employee.site_id.is_(None)))
            found = eq.all()
        elif gr.subject_type == "department":
            eq = Employee.query.filter_by(department=gr.subject_value)
            if sid is not None:
                eq = eq.filter((Employee.site_id == sid) | (Employee.site_id.is_(None)))
            found = eq.all()
        elif gr.subject_type == "email":
            eq = Employee.query.filter(Employee.email.ilike(gr.subject_value))
            if sid is not None:
                eq = eq.filter((Employee.site_id == sid) | (Employee.site_id.is_(None)))
            found = eq.all()
        else:
            found = []
        people.update({e.employee_id: e for e in found if e.is_active})
    return list(people.values())


def holder_emails(app_code, perm, site_id=None):
    """List of all recipient email strings (from employee records and direct email grants) for a permission."""
    emails = set()
    sid = site_id if site_id is not None else getattr(g, "site_id", None)
    q = AppGrant.query.filter_by(app_code=app_code, permission=perm)
    if sid is not None:
        q = q.filter((AppGrant.site_id == sid) | (AppGrant.site_id.is_(None)))

    for gr in q:
        if gr.subject_type == "email":
            em = (gr.subject_value or "").strip().lower()
            if em and "@" in em:
                emails.add(em)
        elif gr.subject_type == "employee":
            emp = Employee.query.filter_by(employee_id=gr.subject_value).first()
            if emp and emp.is_active and emp.email:
                if sid is None or emp.site_id is None or emp.site_id == sid:
                    emails.add(emp.email.strip().lower())
        elif gr.subject_type == "department":
            eq = Employee.query.filter_by(department=gr.subject_value, is_active=True)
            if sid is not None:
                eq = eq.filter((Employee.site_id == sid) | (Employee.site_id.is_(None)))
            for emp in eq:
                if emp.email:
                    emails.add(emp.email.strip().lower())

    return sorted(list(emails))
