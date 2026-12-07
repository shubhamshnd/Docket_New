from core.registry import AppDef

from .models import is_module_visible
from .views import CODE, bp

APP = AppDef(
    code=CODE,
    name="Other Applications",
    icon="other_apps",
    description="Site-based external application launch deck with per-user access control.",
    blueprint=bp,
    home_endpoint="other_apps.index",
    is_visible=is_module_visible,
)
