"""Review saved defaults without guessing whether a matching value was intentional."""

import hashlib
import json
from pathlib import Path

from . import config
from .settings_view import display

# Add the outgoing value here whenever a built-in policy default changes.
# Keep retired names so an old init file can be cleaned up without a migration.
EARLIER_DEFAULTS = {
    "chief_idle_seconds": (43200,),
    "research_agent": ("claude",),
    "research_model": ("claude-opus-5-5", "gpt-6.1-terra"),
    "research_effort": ("high",),
    "shaper_interval_hours": (3,),
    "shape_request_check_minutes": (10,),
}
LAUNCHD_KEYS = {"policy.harvest_interval_seconds", "policy.shaper_custodial_interval_hours",
                "policy.shaper_interval_hours"}


def candidates(cfg: config.Config) -> dict[str, tuple[str, str]]:
    defaults = cfg.policy_defaults()
    matches = {}
    for name in sorted(cfg.saved_policy.keys() & (defaults.keys() | EARLIER_DEFAULTS.keys())):
        saved = cfg.saved_policy[name]
        known = EARLIER_DEFAULTS.get(name, ())
        if name in defaults:
            known += (defaults[name],)
        # Only display allowlisted constants. In particular never format a command.
        if not any(type(saved) is type(value) and saved == value for value in known):
            continue
        if name == "notify_command":
            pair = ("disabled", "disabled")
        elif name == "shaper_interval_hours":
            pair = (display(saved), f"{defaults['shaper_custodial_interval_hours']} (shaper_custodial_interval_hours)")
        elif name == "shape_request_check_minutes":
            pair = (display(saved), "retired")
        else:
            pair = (display(saved), display(defaults[name]))
        matches["policy." + name] = pair
    return matches


def revision(home: Path, rows: dict) -> str:
    return hashlib.sha256(json.dumps([home.name, rows], sort_keys=True).encode()).hexdigest()


def notice(home: Path, cfg: config.Config) -> None:
    """One best-effort notice, even across concurrent upgrades and busy retries."""
    if not candidates(cfg):
        return
    try:
        (home / ".policy-defaults-notified").touch(exist_ok=False)
    except OSError:
        return
    print(f"{home.name}: Some saved settings match sm defaults. Review with sm -i {home.name} config cleanup.")
