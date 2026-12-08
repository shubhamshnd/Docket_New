"""Site-scoped external applications launch deck and per-user/per-department access grants."""
from datetime import datetime
import re
from sqlalchemy import inspect, text

from core.db import db


def normalize_app_url(raw):
    """Normalize an external app URL (defaulting bare hosts/IPs to http://, rejecting unsafe schemes)."""
    val = re.sub(r"\s+", "", (raw or ""))
    if not val:
        return ""
    lower = val.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        return ""
    if "://" not in val:
        val = f"http://{val}"
    return val


class ExternalApp(db.Model):
    __tablename__ = "other_apps_items"
    __table_args__ = (db.UniqueConstraint("site_id", "name"),)

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("sites.id", ondelete="CASCADE"), nullable=False, index=True)
    code = db.Column(db.String(10), default="AP", nullable=False)
    name = db.Column(db.String(150), nullable=False)
    url = db.Column(db.String(500), default="", nullable=False)
    color = db.Column(db.String(20), default="#38bdf8", nullable=False)
    icon_file = db.Column(db.String(255), default="", nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)

    site = db.relationship("core.models.Site")
    grants = db.relationship("ExternalAppGrant", back_populates="external_app", cascade="all, delete-orphan")

    @property
    def launch_url(self):
        return normalize_app_url(self.url)

    @property
    def display_url(self):
        u = self.launch_url
        if u.startswith("https://"):
            return u[8:]
        if u.startswith("http://"):
            return u[7:]
        return u


class ExternalAppGrant(db.Model):
    """Who can see and launch an ExternalApp. subject_type: all / department / employee / email."""
    __tablename__ = "other_apps_grants"
    __table_args__ = (db.UniqueConstraint("external_app_id", "subject_type", "subject_value"),)

    id = db.Column(db.Integer, primary_key=True)
    external_app_id = db.Column(db.Integer, db.ForeignKey("other_apps_items.id", ondelete="CASCADE"),
                                nullable=False, index=True)
    subject_type = db.Column(db.String(20), nullable=False)
    subject_value = db.Column(db.String(150), default="", nullable=False)

    external_app = db.relationship("ExternalApp", back_populates="grants")

    def matches(self, emp):
        if emp is None:
            return False
        return {
            "all": True,
            "department": (emp.department or "") == self.subject_value,
            "employee": emp.employee_id == self.subject_value,
            "email": (emp.email.lower() == self.subject_value.lower() if getattr(emp, "email", None) else False),
        }.get(self.subject_type, False)


def ensure_other_apps_ready():
    """Ensure other_apps tables and columns exist when running against an existing database."""
    try:
        insp = inspect(db.engine)
        if not insp.has_table("sites"):
            return
        if not insp.has_table(ExternalApp.__tablename__) or not insp.has_table(ExternalAppGrant.__tablename__):
            db.create_all(tables=[ExternalApp.__table__, ExternalAppGrant.__table__])
            return
        cols = {c["name"] for c in insp.get_columns(ExternalApp.__tablename__)}
        if "icon_file" not in cols:
            db.session.execute(text(f"ALTER TABLE {ExternalApp.__tablename__} ADD COLUMN icon_file VARCHAR(255) NOT NULL DEFAULT ''"))
            db.session.commit()
    except Exception:
        db.session.rollback()


def apps_for_user(emp, site_id, include_all_for_admin=False):
    """Return active ExternalApps for site_id visible to emp (or all active if admin when requested)."""
    ensure_other_apps_ready()
    if not site_id or emp is None:
        return []
    items = (ExternalApp.query
             .filter_by(site_id=site_id, is_active=True)
             .order_by(ExternalApp.sort_order, ExternalApp.name)
             .all())
    if not items:
        return []
    if include_all_for_admin:
        from core.access import can
        if emp.is_superadmin or can(emp, "other_apps", "admin", site_id=site_id) or can(emp, "other_apps", "masters", site_id=site_id):
            return items
    item_ids = [it.id for it in items]
    grants = ExternalAppGrant.query.filter(ExternalAppGrant.external_app_id.in_(item_ids)).all()
    allowed_ids = {gr.external_app_id for gr in grants if gr.matches(emp)}
    return [it for it in items if it.id in allowed_ids]


def is_module_visible(emp, site_id):
    """Show the Other Applications tile only for sites with external apps and users with access (or admins)."""
    ensure_other_apps_ready()
    if not site_id or emp is None:
        return False
    has_site_apps = ExternalApp.query.filter_by(site_id=site_id, is_active=True).count() > 0
    if not has_site_apps:
        return False
    from core.access import can
    if emp.is_superadmin or can(emp, "other_apps", "admin", site_id=site_id) or can(emp, "other_apps", "masters", site_id=site_id):
        return True
    return len(apps_for_user(emp, site_id, include_all_for_admin=False)) > 0
