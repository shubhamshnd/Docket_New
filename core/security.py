import hmac
import secrets
from functools import wraps

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from core.db import db
from core.models import Employee, ensure_employee_sites_ready

OPEN_ENDPOINTS = {
    "auth.login", "auth.send_otp", "auth.verify_otp", "auth.password_login",
    "main.email_approval_action", "main.api_approval_decide",
    "guest_house.arrangement_email_action",
    "static", "favicon",
    "site_sync.push_employees",  # checks its own per-site key
}


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def init_app(app):
    with app.app_context():
        ensure_employee_sites_ready()

    @app.before_request
    def _load_user_and_guard():
        g.user = db.session.get(Employee, session["emp_id"]) if "emp_id" in session else None
        if g.user is not None and not (g.user.is_active or g.user.is_superadmin):
            session.clear()
            g.user = None
            flash("Your account is inactive.", "error")

        if g.user is not None:
            from core.models import Site
            active_sid = session.get("active_site_id")
            if active_sid:
                g.site = db.session.get(Site, active_sid)
                if not g.site or not g.site.is_active:
                    g.site = g.user.site or Site.query.filter_by(is_active=True).first()
                elif not g.user.is_superadmin:
                    from core.access import user_switchable_sites
                    allowed = {s.id for s in user_switchable_sites(g.user)}
                    if allowed and g.site.id not in allowed:
                        g.site = g.user.site or Site.query.filter_by(is_active=True).first()
            else:
                g.site = g.user.site or Site.query.filter_by(is_active=True).first()
            g.site_id = g.site.id if g.site else None

            req_sid = request.args.get("site_id", type=int) if request.method == "GET" else None
            if req_sid and request.endpoint in ("guest_house.desk", "guest_house.arrange", "guest_house.request_view"):
                target_site = db.session.get(Site, req_sid)
                if target_site and target_site.is_active:
                    from core.access import can
                    if (g.user.is_superadmin or g.user.belongs_to_site(target_site.id)
                            or can(g.user, "guest_house", "desk", site_id=target_site.id)
                            or can(g.user, "guest_house", "admin", site_id=target_site.id)):
                        session["active_site_id"] = target_site.id
                        g.site = target_site
                        g.site_id = target_site.id
        else:
            g.site = None
            g.site_id = None

        if request.method == "POST" and current_app.config["CSRF_ENABLED"]:
            if not (request.endpoint == "main.api_approval_decide" or request.path.startswith("/api/")):
                sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
                if not hmac.compare_digest(sent, session.get("_csrf", "")):
                    # Stale page (e.g. back button after signing in): send them back with a fresh form.
                    flash("That form had expired - please try again.", "error")
                    return redirect(url_for("main.home") if g.user else url_for("auth.login"))

        if g.user is None and request.endpoint not in OPEN_ENDPOINTS:
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?") if request.method == "GET" else None))

    @app.context_processor
    def _template_globals():
        from core.access import can, user_switchable_sites, visible_apps
        from core.models import Notification, Site
        from core.notify import unread
        from core.registry import APPS
        user = g.get("user")
        return {"csrf_token": csrf_token, "can": can, "APPS": APPS, "visible_apps": visible_apps, "current_user": user,
                "current_site": g.get("site"),
                "current_site_id": g.get("site_id"),
                "available_sites": lambda: user_switchable_sites(user) if user else [],
                "unread_count": lambda: unread(user).count() if user else 0,
                "recent_notes": lambda: Notification.query.filter_by(employee_id=user.employee_id)
                .order_by(Notification.id.desc()).limit(8).all() if user else [],
                "app_admin_anywhere": lambda: bool(user) and any(can(user, c, "admin") for c in APPS)}

    @app.errorhandler(403)
    def _forbidden(err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Forbidden"}), 403
        return render_template("403.html", next_url=request.full_path.rstrip("?")), 403


def superadmin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user.is_superadmin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def permission_required(app_code, *perms):
    """Allow the view when the user holds any of perms in app_code (and the app is live for them)."""
    def deco(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            from core.access import can
            from core.registry import get_setting
            if not any(can(g.user, app_code, p) for p in perms):
                abort(403)
            if not get_setting(app_code, "enabled") and not can(g.user, app_code, "admin"):
                flash("This application is currently switched off.", "error")
                return redirect(url_for("main.home"))
            return view(*args, **kwargs)
        return wrapped
    return deco
