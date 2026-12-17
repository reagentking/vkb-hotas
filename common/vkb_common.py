"""Shared helpers for the vkb-hotas tools: config file, roles, source-device selection,
the mapping schema and small terminal pickers."""
import os
import re
import sys

CONFIG = "/etc/default/vkb-hotas"
VKB_VENDOR = 0x231D
UHID_PHYS = "vkb-hotas/uhid"  # phys of our own virtual devices, so discovery never offers them

# ---- Roles --------------------------------------------------------------------
# Each role turns one real stick into one emulated Thrustmaster device:
#   stick    -> T.16000M (required)          config: VKB_HOTAS_DEVICE
#   throttle -> TWCS Throttle (optional)     config: VKB_HOTAS_THROTTLE
# A role's mode says what games see of its stick:
#   "virtual" (default)  the emulated Thrustmaster device
#   "xbox"               VKB_HOTAS_XBOX: the shared virtual Xbox 360 controller (see XBOX_*)
#   "real"               VKB_HOTAS_EXPOSE ("exposed"): the real stick untouched, no virtual device
ROLES = ("stick", "throttle")
MODES = ("virtual", "xbox", "real")
ROLE_CONFIG = {"stick": "VKB_HOTAS_DEVICE", "throttle": "VKB_HOTAS_THROTTLE"}
EMULATED_IDS = {"stick": (0x044F, 0xB10A), "throttle": (0x044F, 0xB687)}
EMULATED_NAMES = {"stick": "Thrustmaster T.16000M", "throttle": "Thrustmaster TWCS Throttle"}
ROLE_AXES = {"stick": ("X", "Y", "RZ", "SLIDER"),
             "throttle": ("X", "Y", "Z", "RX", "RY", "RZ", "SLIDER")}
# Emulated axes that are levers on the real devices (T.16000M slider; TWCS throttle, toe brakes and
# antenna slider): they rest at one end, so their deadzone sits at both ends of the travel, making
# idle and full read exactly 0% and 100%. The others (sticks, twist, rocker) get a centre deadzone.
# The page's END_DZ mirrors this.
END_DEADZONE_AXES = {"stick": ("SLIDER",), "throttle": ("Z", "RX", "RY", "SLIDER")}
ROLE_BUTTON_COUNTS = {"stick": (16, 32), "throttle": (14, 32)}  # first = faithful to the real device
# Defaults suit VKB Gladiator NXT EVO Omni Throttle bases: X/Y = stick, RZ = twist,
# Z = Omni Throttle lever, RX/RY = the SCG grip's mini-stick. The throttle stick's twist is left
# unmapped (the TWCS rocker is rudder/yaw in games, e.g. Ace Combat 8, so it would yaw alongside the
# stick's twist), and its mini-stick's up/down is inverted to match the TWCS mini-stick (checked in
# Ace Combat 8's free look, 2026-12).
ROLE_DEFAULT_AXES = {
    "stick": {"X": "ABS_X", "Y": "ABS_Y", "RZ": "ABS_RZ", "SLIDER": "ABS_Z"},
    "throttle": {"Z": "ABS_Z", "X": "ABS_RX", "Y": "ABS_RY"},
}
ROLE_DEFAULT_INVERT = {"stick": (), "throttle": ("Y",)}
HAT_DIRS = ("up", "down", "left", "right")
# A stick's hats: hat 1 is evdev ABS_HAT0X/Y (sources "hat:<dir>"), hats 2-4 are ABS_HAT1-3
# (sources "hat2:<dir>" ... "hat4:<dir>"). VKB reports its extra hats as buttons; other sticks
# may use these axes.
HAT_SOURCE = re.compile(r"hat([234])?:(up|down|left|right)")
# When a stick lacks a default axis, the first of these it has stands in (a Logitech Extreme 3D
# reports its throttle as ABS_THROTTLE, not ABS_Z); a default axis it lacks entirely stays unmapped.
AXIS_ALTERNATIVES = {"ABS_Z": ("ABS_THROTTLE",), "ABS_RZ": ("ABS_RUDDER",)}

# The virtual Xbox 360 controller (uinput, laid out like the kernel's xpad driver), for games that
# support pads but not flight sticks. One pad, fed by every stick in "xbox" mode. Its mapping is
# the profile's "xbox" section; sources there are relative to the stick role.
XBOX_ID = (0x045E, 0x028E)
XBOX_NAME = "Microsoft X-Box 360 pad"
XBOX_BUTTONS = ("A", "B", "X", "Y", "LB", "RB", "BACK", "START", "GUIDE", "LS", "RS", "LT", "RT")  # LT/RT: digital = fully pressed
XBOX_AXES = ("LX", "LY", "RX", "RY", "LT", "RT")
XBOX_TRIGGERS = ("LT", "RT")
XBOX_HOME = "stick"  # whose stick unprefixed sources in the xbox section mean


def read_config(path=CONFIG):
    """Parse the systemd EnvironmentFile (KEY="value" lines) into a dict."""
    cfg = {}
    try:
        for line in open(path):
            m = re.match(r'\s*([A-Z_]+)\s*=\s*"?([^"#]*?)"?\s*$', line)
            if m and not line.lstrip().startswith("#"):
                cfg[m[1]] = m[2]
    except OSError:
        pass
    return cfg


def write_config(updates, path=CONFIG):
    """Set KEY="value" lines in the EnvironmentFile, keeping every other line. Atomic."""
    for k, v in updates.items():
        if not re.fullmatch(r"[A-Z_]+", k) or not re.fullmatch(r"[A-Za-z0-9:@._/ -]*", v):
            raise ValueError(f"refusing to write {k}={v!r}")
    try:
        lines = open(path).read().splitlines()
    except FileNotFoundError:
        lines = []
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"\s*([A-Z_]+)\s*=", line)
        if m and m[1] in updates and not line.lstrip().startswith("#"):
            lines[i] = f'{m[1]}="{updates[m[1]]}"'
            done.add(m[1])
    lines += [f'{k}="{v}"' for k, v in updates.items() if k not in done]
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def role_selectors(cfg=None):
    """{role: selector} from the environment (systemd passes the config) or the config file."""
    cfg = read_config() if cfg is None else cfg
    return {r: os.environ.get(ROLE_CONFIG[r], cfg.get(ROLE_CONFIG[r], "")).strip() for r in ROLES}


def exposed_roles(cfg=None):
    cfg = read_config() if cfg is None else cfg
    return {r for r in os.environ.get("VKB_HOTAS_EXPOSE", cfg.get("VKB_HOTAS_EXPOSE", "")).split() if r in ROLES}


def role_modes(cfg=None):
    """{role: "virtual" | "xbox" | "real"} from VKB_HOTAS_XBOX and VKB_HOTAS_EXPOSE (EXPOSE wins)."""
    cfg = read_config() if cfg is None else cfg
    xbox = {r for r in os.environ.get("VKB_HOTAS_XBOX", cfg.get("VKB_HOTAS_XBOX", "")).split() if r in ROLES}
    exposed = exposed_roles(cfg)
    return {r: "real" if r in exposed else "xbox" if r in xbox else "virtual" for r in ROLES}


def mode_config(modes):
    """The config lines that store {role: mode}."""
    return {"VKB_HOTAS_EXPOSE": " ".join(r for r in ROLES if modes[r] == "real"),
            "VKB_HOTAS_XBOX": " ".join(r for r in ROLES if modes[r] == "xbox")}


# ---- Source devices and selectors ----------------------------------------------
# A selector names a real stick:
#   "231d:3200"                         VID:PID (any port)
#   "231d:3200@usb-0000:18:00.3-2.1"    VID:PID on one USB port (needed only when two
#                                       connected sticks report the same VID:PID)
# "" means no stick (the throttle role's "none"). Anything else is refused.
SELECTOR = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}(@[A-Za-z0-9:._/-]{1,80})?\Z")  # \Z: no trailing newline


def parse_match(spec):
    """'231d:3200' or '231d:3200@port' -> (0x231d, 0x3200). The port is ignored here (see port_of)."""
    if not SELECTOR.match(spec or ""):
        raise ValueError(f"not a stick selector (VID:PID or VID:PID@port): {spec!r}")
    vid, pid = spec.split("@", 1)[0].split(":")
    return int(vid, 16), int(pid, 16)


def port_of(dev):
    """USB port part of an evdev device's phys ('usb-0000:18:00.3-2.1/input0' -> 'usb-0000:18:00.3-2.1')."""
    phys = (getattr(dev, "phys", "") or "").strip()
    return phys.rsplit("/input", 1)[0] if "/input" in phys else phys


def vidpid(dev):
    return f"{dev.info.vendor:04x}:{dev.info.product:04x}"


def is_stick(dev):
    """A joystick-like evdev device: absolute axes plus joystick/gamepad buttons, not a touchpad
    and not one of our own virtual devices."""
    from evdev import ecodes as E
    if (getattr(dev, "phys", "") or "") == UHID_PHYS:
        return False
    caps = dev.capabilities()
    keys = set(caps.get(E.EV_KEY, []))
    if E.EV_ABS not in caps or E.BTN_TOUCH in keys or E.BTN_TOOL_FINGER in keys:
        return False
    return any(0x120 <= k <= 0x13F or k >= 0x2C0 for k in keys)


def list_sticks():
    """Open every joystick-like evdev device we can read, sorted by VID:PID and port."""
    import evdev
    out = []
    for p in evdev.list_devices():
        try:
            d = evdev.InputDevice(p)
        except OSError:
            continue
        if is_stick(d):
            out.append(d)
        else:
            d.close()
    return sorted(out, key=lambda d: (vidpid(d), port_of(d), d.path))


def selector_for(dev, others):
    """Shortest selector that picks dev out of others: VID:PID, plus @port if needed."""
    same = [o for o in others if o is not dev and vidpid(o) == vidpid(dev)]
    return f"{vidpid(dev)}@{port_of(dev)}" if same and port_of(dev) else vidpid(dev)


def matches(spec, dev):
    vid, pid = parse_match(spec)
    port = spec.split("@", 1)[1] if "@" in spec else None
    return dev.info.vendor == vid and dev.info.product == pid and (port is None or port_of(dev) == port)


def find_devices(spec, sticks=None):
    """Sticks matching a selector. Closes the others when it opened them itself."""
    own = sticks is None
    sticks = list_sticks() if own else sticks
    found = [d for d in sticks if matches(spec, d)]
    if own:
        for d in sticks:
            if d not in found:
                d.close()
    return found


# ---- Mapping profiles ---------------------------------------------------------
# ~/.config/vkb-hotas/mapping.json, written by vkb-mapper.py, hot-reloaded by the daemon:
# {
#   "version": 2, "active": "Default",
#   "profiles": {"Default": {
#       "stick": {                                   # the emulated T.16000M
#           "button_count": 16 | 32,
#           "axes":    {"X": {"src": "ABS_X", "invert": false, "deadzone": 0}, ...},  # src null = neutral
#           "buttons": {"1": [1, 17], ...},          # emulated button -> sources
#           "hat":     {"up": ["hat:up"], "down": [...], "left": [...], "right": [...]},
#           "labels":  {"1": "Fire guns", "hat:up": "Camera"}},
#       "throttle": {...},                           # the emulated TWCS: axes X Y Z RX RY RZ SLIDER, 14 | 32 buttons
#       "xbox": {                                    # the virtual Xbox 360 pad (sources relative to the stick role)
#           "axes": {"LX": {"src", "invert", "deadzone", "half": null | "low" | "high"}, ... LY RX RY LT RT},
#           "buttons": {"A": [1], ... "LT": [], "RT": []},  "hat": {...D-pad},  "labels": {"A": "Jump"}},
#       "reference": "ac8-default"}}                 # optional: game defaults shown in HOTAS Mapper
# }
# A source is a physical button number (1-based, in Linux/VKBDevCfg order) or a physical
# hat direction "hat:up|down|left|right" (hat 1; "hat2:up" ... "hat4:up" for hats 2-4) on the
# role's own stick, or the same prefixed with the other role ("throttle:5", "stick:hat:left")
# for a control on the other stick. Axis sources work the same way ("ABS_Z", "throttle:ABS_Z").
# Version 1 had a single stick profile at the top level; it becomes the "stick" section.
MAPPING_MAX_BYTES = 1 << 20


def mapping_path(home=None):
    return os.path.join(home or os.path.expanduser("~"), ".config", "vkb-hotas", "mapping.json")


# HOTAS Tray's login autostart: a per-user entry the app writes and removes itself, so the user
# can turn it off from the tray, HOTAS Mapper, or the desktop's autostart settings. The file name
# is the one the old system-wide /etc/xdg/autostart entry had, so per-user "Hidden=true" overrides
# made for that still count as "off".
TRAY_AUTOSTART = """[Desktop Entry]
Type=Application
Name=HOTAS Tray
Comment=Tray icon to switch what games see of your sticks (virtual Thrustmaster, Xbox pad, or the real stick)
TryExec=vkb-mapper
Exec=vkb-mapper --tray --autostart
Icon=vkb-hotas
Terminal=false
NoDisplay=true
X-KDE-autostart-after=panel
X-GNOME-Autostart-enabled=true
"""


def _config_home():
    return os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")


def tray_autostart_path():
    return os.path.join(_config_home(), "autostart", "vkb-tray.desktop")


def _tray_autostart_marker():
    """Exists once the autostart was set up or chosen, so a deleted entry stays deleted (GNOME
    deletes the file to turn an autostart off)."""
    return os.path.join(_config_home(), "vkb-hotas", "tray-autostart-chosen")


def tray_autostart_enabled():
    """On if the entry exists and neither Hidden=true nor X-GNOME-Autostart-enabled=false."""
    try:
        text = open(tray_autostart_path(), encoding="utf-8", errors="replace").read()
    except OSError:
        return False
    section = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Desktop Entry]" and "=" in line:
            k, v = (s.strip() for s in line.split("=", 1))
            if (k == "Hidden" and v.lower() == "true") or (k == "X-GNOME-Autostart-enabled" and v.lower() == "false"):
                return False
    return True


def _write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def set_tray_autostart(on):
    """Turn the tray's login autostart on (write the entry) or off (remove it); remembered."""
    path = tray_autostart_path()
    if on:
        _write_text(path, TRAY_AUTOSTART)
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    _write_text(_tray_autostart_marker(), "")


def tray_autostart_default():
    """On by default: the first time, create the entry unless the user already has one (an old
    per-user override counts as their choice). After that the user's choice stands, including a
    deleted entry. Returns whether it's on."""
    if not os.path.exists(_tray_autostart_marker()):
        if os.path.lexists(tray_autostart_path()):
            _write_text(_tray_autostart_marker(), "")  # theirs, on or off: keep it as it is
        else:
            set_tray_autostart(True)
    return tray_autostart_enabled()


def fit_axis(src, available):
    """A default axis source, fitted to the axes a stick has (None = unknown stick: unchanged)."""
    if src is None or available is None or src in available:
        return src
    return next((a for a in AXIS_ALTERNATIVES.get(src, ()) if a in available), None)


def default_role_profile(role, button_count=None, available=None):
    """The default section for a role; `available` (the stick's axis names, if known) fits its
    axis sources to that stick."""
    count = button_count or ROLE_BUTTON_COUNTS[role][0]
    axes = {a: fit_axis(src, available) for a, src in ROLE_DEFAULT_AXES[role].items()}
    return {
        "button_count": count,
        "axes": {a: {"src": axes.get(a), "invert": a in ROLE_DEFAULT_INVERT[role] and axes.get(a) is not None,
                     "deadzone": 0} for a in ROLE_AXES[role]},
        "buttons": {str(i): [i] for i in range(1, count + 1)},
        "hat": {d: [f"hat:{d}"] for d in HAT_DIRS},
        "labels": {},
        "stages": [],
        **({"slider_with_throttle": "centre"} if role == "stick" else {}),
    }


# What the T.16000M Slider does while a throttle stick is selected and the Slider is fed by the
# stick's own lever: "centre" (neutral for games that read it as accelerate/brake, e.g. AC8),
# "idle" (minimum, or maximum with invert: for games that read a plain 0-100% throttle) or "live".
SLIDER_WITH_THROTTLE = ("centre", "idle", "live")


# flight-style: stick -> left stick, twist -> right stick X, lever split over the triggers
XBOX_DEFAULT_AXES = {"LX": ("ABS_X", None), "LY": ("ABS_Y", None), "RX": ("ABS_RZ", None), "RY": (None, None),
                     "LT": ("ABS_Z", "low"), "RT": ("ABS_Z", "high")}
XBOX_DEFAULT_BUTTONS = {"A": 1, "B": 2, "X": 3, "Y": 4, "LB": 5, "RB": 6, "BACK": 7, "START": 8, "LS": 9, "RS": 10}


def default_xbox_profile(available=None):
    """`available`: the XBOX_HOME stick's axis names, if known (see default_role_profile)."""
    return {
        "axes": {a: {"src": fit_axis(s, available), "invert": False, "deadzone": 0, "half": h}
                 for a, (s, h) in XBOX_DEFAULT_AXES.items()},
        "buttons": {b: [XBOX_DEFAULT_BUTTONS[b]] if b in XBOX_DEFAULT_BUTTONS else [] for b in XBOX_BUTTONS},
        "hat": {d: [f"hat:{d}"] for d in HAT_DIRS},
        "labels": {},
    }


def default_profile(axes=None):
    """The built-in profile, used until a mapping is saved in HOTAS Mapper. `axes` ({role: axis
    names of its connected stick}) fits the default axis sources to those sticks; the daemon and
    HOTAS Mapper both pass what's connected, so they agree."""
    axes = axes or {}
    return {"stick": default_role_profile("stick", available=axes.get("stick")),
            "throttle": default_role_profile("throttle", available=axes.get("throttle")),
            "xbox": default_xbox_profile(axes.get(XBOX_HOME))}


def split_source(role, s):
    """Normalized source -> (role of the physical stick, local source)."""
    if isinstance(s, str):
        head, _, rest = s.partition(":")
        if head in ROLES:
            return head, (int(rest) if rest.isdigit() else rest)
    return role, s


def _source(role, s, where):
    src_role, local = split_source(role, s)
    if isinstance(local, bool):
        raise ValueError(f"{where}: bad source {s!r}")
    if not ((isinstance(local, int) and 1 <= local <= 128)
            or (isinstance(local, str) and HAT_SOURCE.fullmatch(local))):
        raise ValueError(f"{where}: bad source {s!r} (button 1-128, or hat:up/down/left/right, hat2:up ... "
                         f"hat4:right, optionally prefixed with stick: or throttle:)")
    return local if src_role == role else f"{src_role}:{local}"


def _sources(role, v, where):
    if not isinstance(v, list):
        raise ValueError(f"{where}: expected a list of sources")
    out = []
    for s in v:
        s = _source(role, s, where)
        if s not in out:
            out.append(s)
    return out


def _axis_source(role, src, where):
    if src is None:
        return None
    if isinstance(src, str):
        head, _, rest = src.partition(":")
        local, src_role = (rest, head) if head in ROLES else (src, role)
        if re.fullmatch(r"ABS_[A-Z0-9_]+", local):
            return local if src_role == role else f"{src_role}:{local}"
    raise ValueError(f"{where}: bad value {src!r}")


def _object(v, where):
    """An optional JSON object (missing or null = empty)."""
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ValueError(f"{where} must be an object")
    return v


def normalize_role_profile(role, p):
    """Validate one role's section, fill defaults, return a clean copy (raises ValueError)."""
    if p is None:
        return default_role_profile(role)
    if not isinstance(p, dict):
        raise ValueError("must be an object")
    counts = ROLE_BUTTON_COUNTS[role]
    count = p.get("button_count", counts[0])
    if type(count) is not int or count not in counts:  # not 16.0 or True: they'd pass `in`
        raise ValueError(f"button_count must be {' or '.join(map(str, counts))}")
    out = default_role_profile(role, count)
    for a, cfg in _object(p.get("axes"), "axes").items():
        if a not in ROLE_AXES[role] or not isinstance(cfg, dict):
            raise ValueError(f"axes: unknown axis {a!r}")
        dz = cfg.get("deadzone", 0)
        if not isinstance(dz, (int, float)) or isinstance(dz, bool) or not 0 <= dz <= 50:
            raise ValueError(f"axes.{a}.deadzone must be 0-50 (%)")
        out["axes"][a] = {"src": _axis_source(role, cfg.get("src"), f"axes.{a}.src"),
                          "invert": bool(cfg.get("invert", False)), "deadzone": dz}
    if "buttons" in p:
        if not isinstance(p["buttons"], dict):
            raise ValueError("buttons must be an object")
        out["buttons"] = {}
        for k, v in p["buttons"].items():
            if not (k.isdigit() and 1 <= int(k) <= count):
                raise ValueError(f"buttons: {k!r} is not an emulated button 1-{count}")
            out["buttons"][str(int(k))] = _sources(role, v, f"buttons.{k}")
    if "hat" in p:
        if not isinstance(p["hat"], dict):
            raise ValueError("hat must be an object")
        out["hat"] = {d: _sources(role, p["hat"].get(d, []), f"hat.{d}") for d in HAT_DIRS}
    labels = p.get("labels") or {}
    if not isinstance(labels, dict):
        raise ValueError("labels must be an object")
    out["labels"] = {str(k)[:16]: str(v)[:48] for k, v in labels.items() if str(v).strip()}
    out["stages"] = _stages(p.get("stages") or [])
    if role == "stick":
        mode = p.get("slider_with_throttle", "centre")
        if mode not in SLIDER_WITH_THROTTLE:
            raise ValueError(f"slider_with_throttle must be one of {', '.join(SLIDER_WITH_THROTTLE)}")
        out["slider_with_throttle"] = mode
    return out


def normalize_xbox_profile(p):
    """Validate the xbox section (sources relative to XBOX_HOME), fill defaults, return a clean copy."""
    if p is None:
        return default_xbox_profile()
    if not isinstance(p, dict):
        raise ValueError("must be an object")
    out = default_xbox_profile()
    for a, cfg in _object(p.get("axes"), "axes").items():
        if a not in XBOX_AXES or not isinstance(cfg, dict):
            raise ValueError(f"axes: unknown axis {a!r}")
        dz = cfg.get("deadzone", 0)
        if not isinstance(dz, (int, float)) or isinstance(dz, bool) or not 0 <= dz <= 50:
            raise ValueError(f"axes.{a}.deadzone must be 0-50 (%)")
        half = cfg.get("half")
        if half not in (None, "low", "high"):
            raise ValueError(f"axes.{a}.half must be null, \"low\" or \"high\"")
        out["axes"][a] = {"src": _axis_source(XBOX_HOME, cfg.get("src"), f"axes.{a}.src"),
                          "invert": bool(cfg.get("invert", False)), "deadzone": dz, "half": half}
    if "buttons" in p:
        if not isinstance(p["buttons"], dict):
            raise ValueError("buttons must be an object")
        for k, v in p["buttons"].items():
            if k not in XBOX_BUTTONS:
                raise ValueError(f"buttons: {k!r} is not an Xbox button ({', '.join(XBOX_BUTTONS)})")
            out["buttons"][k] = _sources(XBOX_HOME, v, f"buttons.{k}")
    if "hat" in p:
        if not isinstance(p["hat"], dict):
            raise ValueError("hat must be an object")
        out["hat"] = {d: _sources(XBOX_HOME, p["hat"].get(d, []), f"hat.{d}") for d in HAT_DIRS}
    labels = p.get("labels") or {}
    if not isinstance(labels, dict):
        raise ValueError("labels must be an object")
    out["labels"] = {str(k)[:16]: str(v)[:48] for k, v in labels.items() if str(v).strip()}
    return out


MAX_STAGE_DELAY = 500  # ms


def _stages(v):
    """Two-stage triggers of the role's real stick: [{first, second, delay}]. While physical button
    `second` (full pull) is held, `first` (stage 1) counts as released; with a delay (ms), a stage 1
    press only counts once it has been held that long, so a quick full pull sends stage 2 alone."""
    if not isinstance(v, list) or len(v) > 8:
        raise ValueError("stages must be a list of at most 8 two-stage triggers")
    out, firsts = [], set()
    for i, s in enumerate(v):
        if not isinstance(s, dict):
            raise ValueError(f"stages[{i}] must be an object")
        a, b, d = s.get("first"), s.get("second"), s.get("delay", 0)
        for name, n in (("first", a), ("second", b)):
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 256:
                raise ValueError(f"stages[{i}].{name} must be a physical button 1-256")
        if a == b:
            raise ValueError(f"stages[{i}]: stage 1 and stage 2 must be different buttons")
        if a in firsts:
            raise ValueError(f"stages[{i}]: button {a} is already stage 1 of another trigger")
        if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= MAX_STAGE_DELAY:
            raise ValueError(f"stages[{i}].delay must be 0-{MAX_STAGE_DELAY} (ms)")
        firsts.add(a)
        out.append({"first": a, "second": b, "delay": d})
    return out


REFERENCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def normalize_profile(p):
    """Validate a whole profile ({stick, throttle[, reference]}); a version-1 profile becomes the
    stick section. "reference" names a game-defaults set (mapper/game-defaults.json), display only."""
    if not isinstance(p, dict):
        raise ValueError("profile must be an object")
    if not set(p) & set(ROLES):
        p = {"stick": p}  # version 1
    out = {}
    ref = p.get("reference")
    if ref is not None:
        if not (isinstance(ref, str) and REFERENCE_ID.match(ref)):
            raise ValueError(f"reference: bad id {ref!r}")
        out["reference"] = ref
    for role in ROLES:
        try:
            out[role] = normalize_role_profile(role, p.get(role))
        except ValueError as e:
            raise ValueError(f"{role}: {e}") from None
    try:
        out["xbox"] = normalize_xbox_profile(p.get("xbox"))
    except ValueError as e:
        raise ValueError(f"xbox: {e}") from None
    return out


def normalize_mapping(m):
    if not isinstance(m, dict) or not isinstance(m.get("profiles"), dict) or not m["profiles"]:
        raise ValueError("mapping needs a non-empty 'profiles' object")
    if len(m["profiles"]) > 64:
        raise ValueError("too many profiles")
    profiles = {}
    for name, p in m["profiles"].items():
        if not isinstance(name, str) or not 0 < len(name) <= 40:
            raise ValueError("profile names must be 1-40 characters")
        try:
            profiles[name] = normalize_profile(p)
        except ValueError as e:
            raise ValueError(f"profile {name!r}: {e}") from None
    active = m.get("active")
    if not isinstance(active, str) or active not in profiles:
        active = next(iter(profiles))
    return {"version": 2, "active": active, "profiles": profiles}


def load_mapping(path, owner_uid=None):
    """Read + validate a mapping file. As root, refuse symlinks and files not owned by owner_uid/root."""
    import json
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("mapping path is not a regular file")
        if owner_uid is not None and st.st_uid not in (0, owner_uid):
            raise ValueError("mapping file not owned by the configured user")
        if st.st_size > MAPPING_MAX_BYTES:
            raise ValueError("mapping file too large")
        data = os.read(fd, MAPPING_MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        m = json.loads(data)
    except json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON at line {e.lineno} column {e.colno}") from None
    return normalize_mapping(m)


# ---- Terminal pickers ------------------------------------------------------------
# Used by install.sh (pick a stick per role) and proton-setup.py (pick games). Full-screen
# curses when the terminal can position the cursor, else a numbered list: under TERM=dumb
# curses still starts, and typed numbers were read as keys.

def _full_screen():
    try:
        import curses
        curses.setupterm()
        return curses.tigetstr("cup") is not None
    except Exception:
        return False


def _curses_list(scr, title, rows, sel, multi, cur):
    import curses
    for setup in (lambda: curses.curs_set(0), curses.use_default_colors):
        try:
            setup()  # cosmetic; some terminals don't support it
        except curses.error:
            pass
    top = 0
    help_ = ("Up/Down move  Space toggle  a all/none  Enter apply  q cancel" if multi
             else "Up/Down move  Enter choose  q cancel")
    while True:
        h, w = scr.getmaxyx()
        scr.erase()
        avail = max(1, h - 4)
        top = min(max(top, cur - avail + 1), cur)
        scr.addnstr(0, 0, title, w - 1, curses.A_BOLD)
        for i, (key, label, note) in enumerate(rows[top:top + avail], top):
            mark = ("[x]" if key in sel else "[ ]") if multi else ("(*)" if key in sel else "( )")
            line = f" {mark} {label}"
            if note:
                line = line.ljust(max(len(line) + 2, w - len(note) - 3)) + note
            scr.addnstr(2 + i - top, 0, line, w - 1, curses.A_REVERSE if i == cur else 0)
        scr.addnstr(h - 1, 0, help_, w - 1, curses.A_DIM)
        scr.refresh()
        k = scr.getch()
        if k in (curses.KEY_UP, ord("k")):
            cur = max(0, cur - 1)
        elif k in (curses.KEY_DOWN, ord("j")):
            cur = min(len(rows) - 1, cur + 1)
        elif k == curses.KEY_PPAGE:
            cur = max(0, cur - avail)
        elif k == curses.KEY_NPAGE:
            cur = min(len(rows) - 1, cur + avail)
        elif k == ord(" ") and multi:
            sel ^= {rows[cur][0]}
        elif k == ord("a") and multi:
            sel = set() if len(sel) == len(rows) else {r[0] for r in rows}
        elif k in (10, 13, curses.KEY_ENTER):
            return sel if multi else rows[cur][0]
        elif k in (27, ord("q")):
            return None


def _ask(prompt):
    sys.stdout.write(prompt)
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return "q"
    return line.strip().lower()


def checklist(title, rows, checked):
    """rows: [(key, label, note)]. Returns the set of checked keys, or None if cancelled."""
    if _full_screen():
        import curses
        try:
            return curses.wrapper(_curses_list, title, rows, set(checked), True, 0)
        except curses.error:
            pass
    print(title)
    for n, (key, label, note) in enumerate(rows, 1):
        print(f"  {n:>3}. [{'x' if key in checked else ' '}] {label}  {note}")
    ans = _ask("Numbers to have checked (e.g. 1 4 7), 'all', 'none', Enter to keep as shown, q to cancel: ")
    if ans == "q":
        return None
    if not ans:
        return set(checked)
    if ans == "all":
        return {r[0] for r in rows}
    if ans == "none":
        return set()
    picked = set()
    for tok in ans.replace(",", " ").split():
        if not tok.isdigit() or not 1 <= int(tok) <= len(rows):
            sys.exit(f"not a number from the list: {tok}")
        picked.add(rows[int(tok) - 1][0])
    return picked


def pick_one(title, rows, current=None):
    """rows: [(key, label, note)]. Returns the chosen key, or None if cancelled."""
    keys = [r[0] for r in rows]
    start = keys.index(current) if current in keys else 0
    if _full_screen():
        import curses
        try:
            return curses.wrapper(_curses_list, title, rows, {keys[start]}, False, start)
        except curses.error:
            pass
    print(title)
    for n, (key, label, note) in enumerate(rows, 1):
        print(f"  {n:>3}. {'*' if n - 1 == start else ' '} {label}  {note}")
    ans = _ask(f"Number to choose (Enter = {start + 1}, q to cancel): ")
    if ans == "q":
        return None
    if not ans:
        return keys[start]
    if not ans.isdigit() or not 1 <= int(ans) <= len(rows):
        sys.exit(f"not a number from the list: {ans}")
    return keys[int(ans) - 1]
