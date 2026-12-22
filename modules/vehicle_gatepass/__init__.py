from core.registry import AppDef, is_app_enabled_for_site

from .views import (
    CODE,
    _config_approvals_context,
    _handle_config_approvals_post,
    _handle_config_settings_post,
    _seed_demo,
    approval_record,
    badge,
    bp,
    on_approval,
    user_requests,
)

VEHICLE_GATEPASS_ICON_SVG = (
    '<svg viewBox="0 0 120 120" aria-hidden="true">'
    '<rect x="18" y="44" width="58" height="34" rx="6" fill="#4f46e5"/>'
    '<path d="M76 54h18l10 12v12H76V54z" fill="#6366f1"/>'
    '<rect x="80" y="58" width="14" height="9" rx="2" fill="#e0e7ff"/>'
    '<circle cx="36" cy="82" r="10" fill="#1e293b"/><circle cx="36" cy="82" r="4" fill="#cbd5e1"/>'
    '<circle cx="88" cy="82" r="10" fill="#1e293b"/><circle cx="88" cy="82" r="4" fill="#cbd5e1"/>'
    '<rect x="16" y="26" width="88" height="8" rx="4" fill="#f59e0b"/>'
    '<rect x="26" y="26" width="14" height="8" fill="#fff"/><rect x="54" y="26" width="14" height="8" fill="#fff"/>'
    '<circle cx="90" cy="86" r="15" fill="#facc15" stroke="#1e293b" stroke-width="2.5"/>'
    '<path d="M84 86l4 4 8-8" stroke="#1e293b" stroke-width="3" fill="none" stroke-linecap="round" stroke-linejoin="round"/>'
    '</svg>'
)

APP = AppDef(
    code=CODE,
    name="Vehicle Gatepass",
    icon="vehicle_gatepass",
    icon_svg=VEHICLE_GATEPASS_ICON_SVG,
    description="Site-wise Vehicle Gatepass requests, document verification, approvals & circular sticker print.",
    blueprint=bp,
    home_endpoint="vehicle_gatepass.index",
    is_visible=lambda emp, sid: is_app_enabled_for_site(CODE, sid),
    default_enabled_site_codes=("5110", "5130"),
    show_emp_access_tab=True,
    approvals_tab_label="Approvals",
    strict_email_grants=True,
    center_settings_form=True,
    badge_includes_updates=False,
    custom_approvals_template="vehicle_gatepass/_config_approvals.html",
    custom_approvals_context=_config_approvals_context,
    on_approvals_post=_handle_config_approvals_post,
    on_settings_save=_handle_config_settings_post,
    seed_demo=_seed_demo,
    permissions={
        "approver": "Gatepass Approver - review uploaded files, approve (set Valid Till) or reject requests",
        "security": "Gate Security - view approved passes & inspect documents",
        "print": "Print Gatepass Stickers - print circular stickers for approved gatepasses",
    },
    settings={
        "request_prefix": {
            "label": "Request number prefix",
            "type": "text",
            "default": "VGP",
            "max_len": 10,
            "pattern": r"^[A-Za-z0-9_-]*$",
            "uppercase": True,
            "help": "Short code prefix (up to 10 letters, numbers, '-' or '_') shown at the start of Gatepass No (leave blank for none).",
        },
        "req_no_format": {
            "label": "Gatepass No series format",
            "type": "text",
            "default": "{site}-{year}-{seq}",
            "max_len": 40,
            "help": "Customize site-wise series using {site}, {year}, {seq}. Default: {site}-{year}-{seq} (e.g. VGP-5130-2026-01 with prefix).",
        },
        "req_no_start_seq": {
            "label": "Starting sequence number",
            "type": "int",
            "default": 1,
            "min": 1,
            "max": 999999,
            "help": "Starting counter for this site (default: 1 -> 01). Next generated number will be at least this value.",
        },
        "max_passes_per_person": {
            "label": "Default pass allowed per person (Personal / Self)",
            "type": "int",
            "default": 2,
            "min": 0,
            "max": 100,
            "help": "Maximum personal gatepass requests allowed per employee at this site within the configured period (0 = unlimited).",
        },
        "max_passes_contractor": {
            "label": "Contractor pass allowed (Contractor / Hired)",
            "type": "int",
            "default": 2,
            "min": 0,
            "max": 100,
            "help": "Maximum contractor/hired vehicle gatepass requests allowed per requester at this site within the configured period (0 = unlimited).",
        },
        "pass_limit_period_months": {
            "label": "Pass limit period (months)",
            "type": "int",
            "default": 12,
            "min": 0,
            "max": 120,
            "help": "Time window in months for the pass limit above (1 = per month, 12 = per year [default], 0 = currently active passes only).",
        },
        "max_validity_days": {
            "label": "Maximum allowed pass validity (days)",
            "type": "int",
            "default": 730,
            "min": 0,
            "max": 3650,
            "help": "Upper limit in days from today when approving Valid Till (0 = no upper limit).",
        },
        "max_upload_mb": {
            "label": "Max upload size per document (MB)",
            "type": "int",
            "default": 10,
            "min": 1,
            "max": 100,
            "help": "Maximum file size per uploaded document in MB (1-100 MB).",
        },
        "allowed_file_types": {
            "label": "Allowed document upload formats",
            "type": "choice",
            "choices": ["PDF, PNG & JPG", "PDF Only"],
            "default": "PDF, PNG & JPG",
            "help": "Restrict uploads to PDF only, or allow PDF, PNG, and JPG images.",
        },
        "block_duplicate_vehicle": {
            "label": "Block duplicate active vehicle gatepass",
            "type": "bool",
            "default": False,
            "help": "When Yes, prevent creating a new request if the vehicle already has an active pending or non-expired approved pass.",
        },
        "block_expired_doc_upload": {
            "label": "Reject already-expired documents on submit",
            "type": "bool",
            "default": False,
            "help": "When Yes, documents with an expiry date earlier than today cannot be submitted.",
        },
        "cap_validity_to_doc_expiry": {
            "label": "Cap pass Valid Till at earliest document expiry",
            "type": "bool",
            "default": False,
            "help": "When Yes, approvers cannot set Valid Till beyond the earliest uploaded document expiry date.",
        },
    },
    approval_record=approval_record,
    on_approval=on_approval,
    badge=badge,
    user_requests=user_requests,
)
