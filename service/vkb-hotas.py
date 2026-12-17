#!/usr/bin/env python3
"""
vkb-hotas: re-present real flight sticks to Proton/Wine games as Thrustmaster
devices, using /dev/uhid.

Two roles, each turning one real stick into one emulated device:
  stick    -> Thrustmaster T.16000M (044f:b10a)       VKB_HOTAS_DEVICE   (required)
  throttle -> Thrustmaster TWCS Throttle (044f:b687)  VKB_HOTAS_THROTTLE (optional)
Together they look like Thrustmaster's T.16000M FCS HOTAS set, which games with
HOTAS presets recognise. A role's buttons and axes can come from either stick.

Some games (e.g. Ace Combat 8, Star Wars Squadrons) only enable their
flight-stick code path for HOTAS models they recognise. Under Proton such a
stick is enumerated by DirectInput but the game never opens it. A uhid device
gives Wine a real hidraw node with a Thrustmaster HID descriptor, so the game
sees a device it knows.

While a role is active, its real stick is:
  * EVIOCGRAB'd, so the desktop/Steam stop receiving its evdev events;
  * hidden from user sessions: a runtime udev rule (/run/udev/rules.d) drops
    the uaccess tag of its event/js/hidraw nodes and they are chmod 0600
    (which zeroes the ACL mask), so newly started games only see the virtual one.
A role can be "exposed" instead (VKB_HOTAS_EXPOSE, `vkb-mapper --expose`): its
real stick is released to games untouched and its virtual device removed. Or it
can feed a virtual Xbox 360 controller (VKB_HOTAS_XBOX, `vkb-mapper --xbox`, a
uinput device) in place of its Thrustmaster device, for games that support pads
but not flight sticks; all sticks in that mode share one pad.
Sticks are re-attached automatically when unplugged and plugged back in.

Runs as root (uhid is root-only), as the systemd service vkb-hotas (enabled at boot).
Configuration: /etc/default/vkb-hotas.
"""
import argparse
import errno
import glob
import json
import os
import pwd
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

import evdev
from evdev import ecodes as E

# vkb_common lives in ../common in the repo and next to this file once installed
_here = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [_here, os.path.join(os.path.dirname(_here), "common")]
from vkb_common import (CONFIG, EMULATED_IDS, EMULATED_NAMES, END_DEADZONE_AXES, HAT_DIRS, MODES, ROLE_AXES,  # noqa: E402
                        ROLE_CONFIG, ROLES, SELECTOR, UHID_PHYS, XBOX_AXES,
                        XBOX_BUTTONS, XBOX_HOME, XBOX_ID, XBOX_NAME, XBOX_TRIGGERS, default_profile,
                        default_role_profile, default_xbox_profile, list_sticks, load_mapping,
                        mapping_path, matches, mode_config, port_of, role_modes, role_selectors,
                        selector_for, split_source, vidpid, write_config)

# ---- uhid ABI (linux/uhid.h) -------------------------------------------------
UHID_DESTROY = 1
UHID_START = 2
UHID_STOP = 3
UHID_OPEN = 4
UHID_CLOSE = 5
UHID_OUTPUT = 6
UHID_GET_REPORT = 9
UHID_GET_REPORT_REPLY = 10
UHID_CREATE2 = 11
UHID_INPUT2 = 12
UHID_SET_REPORT = 13
UHID_SET_REPORT_REPLY = 14
UHID_EVENT_SIZE = 4380  # sizeof(struct uhid_event) per linux/uhid.h
BUS_USB = 0x03

HAT_ITEMS = [
    0x05, 0x01,        #   Usage Page (Generic Desktop)
    0x09, 0x39,        #   Usage (Hat switch)
    0x15, 0x00,        #   Logical Minimum (0)
    0x25, 0x07,        #   Logical Maximum (7)
    0x35, 0x00,        #   Physical Minimum (0)
    0x46, 0x3B, 0x01,  #   Physical Maximum (315)
    0x65, 0x14,        #   Unit (Eng Rot: Degrees)
    0x75, 0x04,        #   Report Size (4)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x42,        #   Input (Data,Var,Abs,Null)
    0x65, 0x00,        #   Unit (None)
    0x75, 0x04,        #   Report Size (4)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x01,        #   Input (Const) padding
]


def button_items(n):
    items = [
        0x05, 0x09,        #   Usage Page (Button)
        0x19, 0x01,        #   Usage Minimum (1)
        0x29, n,           #   Usage Maximum (n)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x75, 0x01,        #   Report Size (1)
        0x95, n,           #   Report Count (n)
        0x81, 0x02,        #   Input (Data,Var,Abs)
    ]
    if n % 8:
        items += [0x75, 0x01, 0x95, 8 - n % 8, 0x81, 0x01]  # pad to a whole byte
    return items


# ---- Emulated device: Thrustmaster T.16000M -----------------------------------
# Report (9 or 11 bytes): buttons[16|32] | hat:4 pad:4 | X u16 | Y u16 | Rz u8 | Slider u8
def t16000m_rdesc(n):
    return bytes([
        0x05, 0x01,        # Usage Page (Generic Desktop)
        0x09, 0x04,        # Usage (Joystick)
        0xA1, 0x01,        # Collection (Application)
        *button_items(n),
        *HAT_ITEMS,
        0x09, 0x30,        #   Usage (X)
        0x09, 0x31,        #   Usage (Y)
        0x15, 0x00,        #   Logical Minimum (0)
        0x26, 0xFF, 0x3F,  #   Logical Maximum (16383)
        0x75, 0x10,        #   Report Size (16)
        0x95, 0x02,        #   Report Count (2)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0x09, 0x35,        #   Usage (Rz)
        0x09, 0x36,        #   Usage (Slider)
        0x15, 0x00,        #   Logical Minimum (0)
        0x26, 0xFF, 0x00,  #   Logical Maximum (255)
        0x75, 0x08,        #   Report Size (8)
        0x95, 0x02,        #   Report Count (2)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0xC0,              # End Collection
    ])


def t16000m_pack(n, mask, hat, a):
    fmt = "<HBHHBB" if n == 16 else "<IBHHBB"
    return struct.pack(fmt, mask, hat & 0x0F, a["X"], a["Y"], a["RZ"], a["SLIDER"])


# ---- Emulated device: Thrustmaster TWCS Throttle ------------------------------
# Controls of the real TWCS: throttle (Z), mini-stick (X/Y), rocker (Rz), antenna
# (Slider), toe brakes of the optional TFRP pedals (Rx/Ry), 14 buttons, an 8-way hat.
# Report (17 or 19 bytes): buttons[14|32] (+pad) | hat:4 pad:4 | X Y Z Rx Ry Rz Slider, u16 each
TWCS_AXES = ("X", "Y", "Z", "RX", "RY", "RZ", "SLIDER")


def twcs_rdesc(n):
    return bytes([
        0x05, 0x01,        # Usage Page (Generic Desktop)
        0x09, 0x04,        # Usage (Joystick)
        0xA1, 0x01,        # Collection (Application)
        *button_items(n),
        *HAT_ITEMS,
        0x09, 0x30,        #   Usage (X)       mini-stick X
        0x09, 0x31,        #   Usage (Y)       mini-stick Y
        0x09, 0x32,        #   Usage (Z)       throttle
        0x09, 0x33,        #   Usage (Rx)      right toe brake
        0x09, 0x34,        #   Usage (Ry)      left toe brake
        0x09, 0x35,        #   Usage (Rz)      rocker / rudder
        0x09, 0x36,        #   Usage (Slider)  antenna
        0x15, 0x00,        #   Logical Minimum (0)
        0x26, 0xFF, 0x3F,  #   Logical Maximum (16383)
        0x75, 0x10,        #   Report Size (16)
        0x95, 0x07,        #   Report Count (7)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0xC0,              # End Collection
    ])


def twcs_pack(n, mask, hat, a):
    return (mask.to_bytes((n + 7) // 8, "little") + bytes([hat & 0x0F])
            + struct.pack("<7H", *(a[x] for x in TWCS_AXES)))


def make_spec(role, n):
    """Everything needed to create and feed the emulated device of a role with n buttons."""
    vid, pid = EMULATED_IDS[role]
    if role == "stick":
        return dict(role=role, name=EMULATED_NAMES[role], vid=vid, pid=pid, version=0x0100, buttons=n,
                    axes={"X": 16383, "Y": 16383, "RZ": 255, "SLIDER": 255}, rdesc=t16000m_rdesc(n),
                    pack=lambda mask, hat, a: t16000m_pack(n, mask, hat, a))
    return dict(role=role, name=EMULATED_NAMES[role], vid=vid, pid=pid, version=0x0100, buttons=n,
                axes={x: 16383 for x in TWCS_AXES}, rdesc=twcs_rdesc(n),
                pack=lambda mask, hat, a: twcs_pack(n, mask, hat, a))


# hat (x,y) -> HID hat value, 8 = null (outside logical range)
HAT = {(0, -1): 0, (1, -1): 1, (1, 0): 2, (1, 1): 3,
       (0, 1): 4, (-1, 1): 5, (-1, 0): 6, (-1, -1): 7, (0, 0): 8}
HAT_XY = {v: k for k, v in HAT.items()}
# evdev hat axes -> (hat number, 0 = x / 1 = y); hat 1 is ABS_HAT0, hats 2-4 are ABS_HAT1-3
HAT_AXES = {getattr(E, f"ABS_HAT{i}{xy}"): (i + 1, j) for i in range(4) for j, xy in enumerate("XY")}

# ---- Emulated device: Xbox 360 controller (uinput, the kernel xpad driver's layout) --------
XBOX_KEYS = {"A": E.BTN_SOUTH, "B": E.BTN_EAST, "X": E.BTN_NORTH, "Y": E.BTN_WEST, "LB": E.BTN_TL,
             "RB": E.BTN_TR, "BACK": E.BTN_SELECT, "START": E.BTN_START, "GUIDE": E.BTN_MODE,
             "LS": E.BTN_THUMBL, "RS": E.BTN_THUMBR}
XBOX_ABS = {"LX": E.ABS_X, "LY": E.ABS_Y, "RX": E.ABS_RX, "RY": E.ABS_RY, "LT": E.ABS_Z, "RT": E.ABS_RZ}
XBOX_TOP = {a: 255 if a in XBOX_TRIGGERS else 65535 for a in XBOX_AXES}  # mapper values are 0..top


def log(*a):
    print("vkb-hotas:", *a, flush=True)


class Uhid:
    def __init__(self, spec, verbose=False):
        self.verbose = verbose
        self.spec = spec
        self.fd = os.open("/dev/uhid", os.O_RDWR | os.O_CLOEXEC)
        rd = spec["rdesc"]
        payload = struct.pack(
            "<128s64s64sHHIIII4096s",
            spec["name"].encode(), UHID_PHYS.encode(), b"vkb-hotas-virtual",
            len(rd), BUS_USB, spec["vid"], spec["pid"], spec["version"], 0, rd)
        self._write(struct.pack("<I", UHID_CREATE2) + payload)

    def _write(self, buf):
        buf = buf.ljust(UHID_EVENT_SIZE, b"\0")
        os.write(self.fd, buf)

    def send(self, report):
        self._write(struct.pack("<IH", UHID_INPUT2, len(report)) + report)

    def handle(self, current_report):
        ev = os.read(self.fd, UHID_EVENT_SIZE)
        (etype,) = struct.unpack_from("<I", ev)
        if etype == UHID_GET_REPORT:
            rid, rnum, rtype = struct.unpack_from("<IBB", ev, 4)
            data = current_report if rtype == 2 else b""  # 2 = UHID_INPUT_REPORT
            err = 0 if data else errno.EIO
            self._write(struct.pack("<IIHH", UHID_GET_REPORT_REPLY, rid, err, len(data)) + data)
        elif etype == UHID_SET_REPORT:
            (rid,) = struct.unpack_from("<I", ev, 4)
            self._write(struct.pack("<IIH", UHID_SET_REPORT_REPLY, rid, 0))
        elif etype in (UHID_START, UHID_STOP) or (self.verbose and etype in (UHID_OPEN, UHID_CLOSE)):
            log(f"{self.spec['name']}:", {UHID_OPEN: "opened", UHID_CLOSE: "closed",
                                          UHID_START: "uhid started", UHID_STOP: "uhid stopped"}[etype])
        return etype

    def destroy(self):
        try:
            self._write(struct.pack("<I", UHID_DESTROY))
        finally:
            os.close(self.fd)


class XboxPad:
    """The virtual Xbox 360 controller. SDL, Steam and Proton recognise 045e:028e with xpad's
    layout as an Xbox controller, and Proton gives it to games through XInput. A pad isn't a
    HID device, so this is uinput rather than uhid; the uinput fd has nothing to read."""
    fd = None

    def __init__(self):
        stick = evdev.AbsInfo(0, -32768, 32767, 16, 128, 0)
        trig = evdev.AbsInfo(0, 0, 255, 0, 0, 0)
        hat = evdev.AbsInfo(0, -1, 1, 0, 0, 0)
        self.ui = evdev.UInput(
            {E.EV_KEY: list(XBOX_KEYS.values()),
             E.EV_ABS: [(c, trig if a in XBOX_TRIGGERS else stick) for a, c in XBOX_ABS.items()]
             + [(E.ABS_HAT0X, hat), (E.ABS_HAT0Y, hat)]},
            name=XBOX_NAME, vendor=XBOX_ID[0], product=XBOX_ID[1], version=0x0110, bustype=BUS_USB,
            phys=UHID_PHYS)  # our phys: discovery never offers it as a stick
        self.sent = {}

    def send(self, out):
        """out: XboxMapper.output(). Writes only what changed, then one SYN_REPORT."""
        mask, hat, axes = out
        vals = {(E.EV_KEY, c): (mask >> XBOX_BUTTONS.index(b)) & 1 for b, c in XBOX_KEYS.items()}
        for a, v in axes.items():
            vals[(E.EV_ABS, XBOX_ABS[a])] = v if a in XBOX_TRIGGERS else v - 32768
        hx, hy = HAT_XY[hat]
        vals[(E.EV_ABS, E.ABS_HAT0X)], vals[(E.EV_ABS, E.ABS_HAT0Y)] = hx, hy
        changed = [(k, v) for k, v in vals.items() if self.sent.get(k) != v]
        for (t, c), v in changed:
            self.ui.write(t, c, v)
        if changed:
            self.ui.syn()
        self.sent.update(changed)

    def destroy(self):
        self.ui.close()


class PhysState:
    """Live state of one real stick."""

    def __init__(self, dev):
        abs_caps = dict(dev.capabilities(absinfo=True).get(E.EV_ABS, []))
        self.absinfo = {c: ai for c, ai in abs_caps.items() if c not in HAT_AXES}
        self.hat_codes = {c for c in abs_caps if c in HAT_AXES}
        # hat number -> [x, y]; hat 1 always (neutral if the stick has none), hats 2-4 if present
        self.hats = {1: [0, 0], **{HAT_AXES[c][0]: [0, 0] for c in self.hat_codes}}
        # Physical button numbers follow Linux joystick order, which matches the
        # HID button numbers VKBDevCfg shows (for the first 80 or so buttons).
        self.btn_num = {code: i + 1 for i, code in enumerate(sorted(dev.capabilities().get(E.EV_KEY, [])))}
        self.raw = {c: ai.value for c, ai in self.absinfo.items()}
        self.pressed = set()
        self.down_at = {}   # button -> time.monotonic() of its press
        self.stages = {}    # stage-1 button -> (stage-2 button, delay in s); see vkb_common._stages
        self.name = dev.name.strip()
        self.id = vidpid(dev)

    def feed(self, ev):
        """Update physical state; returns True if anything changed."""
        if ev.type == E.EV_ABS:
            if ev.code in self.raw:
                self.raw[ev.code] = ev.value
            elif ev.code in self.hat_codes:
                n, j = HAT_AXES[ev.code]
                self.hats[n][j] = ev.value
            else:
                return False
            return True
        if ev.type == E.EV_KEY and ev.code in self.btn_num:
            n = self.btn_num[ev.code]
            if ev.value:
                if n not in self.pressed:
                    self.down_at[n] = time.monotonic()
                self.pressed.add(n)
            else:
                self.pressed.discard(n)
            return True
        return False

    def resync(self, dev):
        """Re-read the whole state from the kernel, after the event buffer overflowed (SYN_DROPPED):
        the dropped events may include button releases, which would otherwise stay held."""
        self.pressed = {self.btn_num[c] for c in dev.active_keys() if c in self.btn_num}
        now = time.monotonic()
        for n in self.pressed - self.down_at.keys():
            self.down_at[n] = now
        for c in self.raw:
            self.raw[c] = dev.absinfo(c).value
        for n in self.hats:
            self.hats[n] = [0, 0]
        for c in self.hat_codes:
            n, j = HAT_AXES[c]
            self.hats[n][j] = dev.absinfo(c).value

    def active(self, src, now):
        if isinstance(src, int):
            if src not in self.pressed:
                return False
            st = self.stages.get(src)
            if st:  # stage 1 of a two-stage trigger
                second, delay = st
                if second in self.pressed or (delay and now - self.down_at.get(src, 0) < delay):
                    return False
            return True
        num, _, d = src.partition(":")  # "hat:up" (hat 1) or "hat2:up" ... "hat4:up"
        x, y = self.hats.get(int(num[3:] or 1), (0, 0))
        return ((d == "up" and y < 0) or (d == "down" and y > 0)
                or (d == "left" and x < 0) or (d == "right" and x > 0))

    def pending(self, now):
        """Seconds until a held stage 1 outlasts its delay (None if nothing is waiting)."""
        waits = [self.down_at.get(a, 0) + d - now for a, (b, d) in self.stages.items()
                 if d and a in self.pressed and b not in self.pressed]
        waits = [w for w in waits if w > 0]
        return min(waits) if waits else None

    def fraction(self, name):
        code = E.ecodes.get(name)
        ai = self.absinfo.get(code)
        if ai is None:
            return None
        return (self.raw[code] - ai.min) / max(1, ai.max - ai.min)

    def axis_names(self):
        return {abs_name(c) for c in self.absinfo}

    def info(self):
        return {"name": self.name, "id": self.id, "buttons": len(self.btn_num), "hats": sorted(self.hats),
                "axes": [{"name": abs_name(c), "min": ai.min, "max": ai.max} for c, ai in self.absinfo.items()]}

    def raw_msg(self):
        """b: pressed buttons; h: hat 1's [x, y]; hx: hats 2-4 {"2": [x, y]} (only those present)."""
        return {"b": sorted(self.pressed), "h": self.hats[1], "a": {abs_name(c): v for c, v in self.raw.items()},
                **({"hx": {str(n): xy for n, xy in self.hats.items() if n > 1}} if len(self.hats) > 1 else {})}


def abs_name(code):
    """evdev's name for an axis code (one name, even where evdev lists aliases)."""
    n = E.ABS.get(code, f"ABS_{code:#x}")
    return n[0] if isinstance(n, list) else n


class Mapper:
    """Real sticks' state -> one emulated device's report, driven by that role's profile section.
    Sources can be on any role's stick (cross-mapping); an absent stick contributes nothing."""

    def __init__(self, role):
        self.role = role
        self.pulses = {}
        self.held = {}  # axis -> "centre" | "idle" while fed from this role's own stick (Daemon._update_idle)
        self.apply(default_role_profile(role))

    def apply(self, profile):
        self.profile = profile
        self.spec = make_spec(self.role, profile["button_count"])
        self.axes = {dst: (*split_source(self.role, cfg["src"]), cfg["invert"], cfg["deadzone"] / 100)
                     if cfg["src"] else (None, None, False, 0) for dst, cfg in profile["axes"].items()}
        self.buttons = {int(k): [split_source(self.role, s) for s in v]
                        for k, v in profile["buttons"].items() if int(k) <= self.spec["buttons"]}
        self.hatmap = {d: [split_source(self.role, s) for s in v] for d, v in profile["hat"].items()}

    @staticmethod
    def _active(phys, src, now):
        role, local = src
        p = phys.get(role)
        return p is not None and p.active(local, now)

    def _axis(self, phys, dst):
        role, name, invert, dz = self.axes.get(dst, (None, None, False, 0))
        top = self.spec["axes"][dst]
        hold = self.held.get(dst) if role == self.role else None
        if hold == "centre":
            return top // 2  # neutral, like an axis with no source
        if hold == "idle":
            return top if invert else 0  # idle end; Invert says which end that is
        p = phys.get(role) if role else None
        f = p.fraction(name) if p else None
        if f is None:
            return top // 2
        if invert:
            f = 1.0 - f
        if dz and dst in END_DEADZONE_AXES[self.role]:  # a lever: dead at both ends, not in the middle
            f = 0.0 if f <= dz else 1.0 if f >= 1 - dz else (f - dz) / (1 - 2 * dz)
        elif dz:
            c = f * 2 - 1
            m = abs(c)
            c = 0.0 if m < dz else (m - dz) / (1 - dz) * (1 if c > 0 else -1)
            f = (c + 1) / 2
        return max(0, min(top, round(f * top)))

    def output(self, now, phys):
        """phys: {role: PhysState or None}. Returns (button mask, HID hat, {axis: value})."""
        for n in [n for n, t in self.pulses.items() if t <= now]:
            del self.pulses[n]
        mask = 0
        for n in self.pulses:  # test presses from the mapper GUI, even on unassigned slots
            mask |= 1 << (n - 1)
        for n, srcs in self.buttons.items():
            if any(self._active(phys, s, now) for s in srcs):
                mask |= 1 << (n - 1)
        on = {d: any(self._active(phys, s, now) for s in self.hatmap.get(d, [])) for d in HAT_DIRS}
        hat = HAT[(on["right"] - on["left"], on["down"] - on["up"])]
        return mask, hat, {a: self._axis(phys, a) for a in ROLE_AXES[self.role]}

    def report(self, now, phys):
        mask, hat, a = self.output(now, phys)
        return self.spec["pack"](mask, hat, a)

    def pulse(self, n, now, length=0.35):
        if 1 <= n <= self.spec["buttons"]:
            self.pulses[n] = now + length


class XboxMapper:
    """Real sticks' state -> the Xbox pad, driven by the profile's xbox section. Sources are
    relative to XBOX_HOME; phys holds only the sticks in "xbox" mode (others are None).
    Axis values are 0..XBOX_TOP (sticks centred at 32768); XboxPad makes the sticks signed."""

    def __init__(self):
        self.pulses = {}
        self.lever = None  # (from, to) axis-source pairs: triggers on the right stick's throttle use the throttle stick's
        self.apply(default_xbox_profile())

    def apply(self, profile):
        self.profile = profile
        self.axes = {dst: (*split_source(XBOX_HOME, cfg["src"]), cfg["invert"], cfg["deadzone"] / 100, cfg["half"])
                     for dst, cfg in profile["axes"].items() if cfg["src"]}
        self.buttons = {b: [split_source(XBOX_HOME, s) for s in v] for b, v in profile["buttons"].items()}
        self.hatmap = {d: [split_source(XBOX_HOME, s) for s in v] for d, v in profile["hat"].items()}

    def _axis(self, phys, dst):
        top, trig = XBOX_TOP[dst], dst in XBOX_TRIGGERS
        role, name, invert, dz, half = self.axes.get(dst, (None, None, False, 0, None))
        if trig and self.lever and (role, name) == self.lever[0]:
            role, name = self.lever[1]  # a throttle stick feeds the pad: its throttle drives the triggers
        p = phys.get(role) if role else None
        f = p.fraction(name) if p else None
        if f is None:
            return 0 if trig else (top + 1) // 2
        if invert:
            f = 1.0 - f
        if half:  # one half of the travel drives the whole output, e.g. a throttle lever over LT + RT
            f = max(0.0, min(1.0, (0.5 - f) * 2 if half == "low" else (f - 0.5) * 2))
        if dz and trig:  # a trigger rests at 0: the deadzone is at the start of its travel
            f = 0.0 if f < dz else (f - dz) / (1 - dz)
        elif dz:
            c = f * 2 - 1
            m = abs(c)
            c = 0.0 if m < dz else (m - dz) / (1 - dz) * (1 if c > 0 else -1)
            f = (c + 1) / 2
        return max(0, min(top, round(f * top)))

    def output(self, now, phys):
        """Returns (mask over XBOX_BUTTONS, HID hat, {axis: 0..top})."""
        for b in [b for b, t in self.pulses.items() if t <= now]:
            del self.pulses[b]
        mask = 0
        for i, b in enumerate(XBOX_BUTTONS):
            if b in self.pulses or any(Mapper._active(phys, s, now) for s in self.buttons.get(b, [])):
                mask |= 1 << i
        on = {d: any(Mapper._active(phys, s, now) for s in self.hatmap.get(d, [])) for d in HAT_DIRS}
        hat = HAT[(on["right"] - on["left"], on["down"] - on["up"])]
        axes = {}
        for a in XBOX_AXES:
            v = self._axis(phys, a)
            if a in XBOX_TRIGGERS and mask >> XBOX_BUTTONS.index(a) & 1:
                v = XBOX_TOP[a]  # a button assigned to LT/RT pulls it fully
            axes[a] = v
        return mask, hat, axes

    def pulse(self, b, now, length=0.35):
        if b in XBOX_BUTTONS:
            self.pulses[b] = now + length


class ControlServer:
    """Unix socket for vkb-mapper.py: streams live state (JSON lines) and takes
    small commands. Owned by the configured user, mode 0600."""
    PATH = "/run/vkb-hotas/ctl.sock"
    MAX_OUT = 256 * 1024

    def __init__(self, uid):
        os.makedirs(os.path.dirname(self.PATH), exist_ok=True)
        try:
            os.unlink(self.PATH)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC)
        old = os.umask(0o177)
        try:
            self.sock.bind(self.PATH)
        finally:
            os.umask(old)
        if uid is not None:
            os.chown(self.PATH, uid, -1)
        self.sock.listen(4)
        self.clients = {}  # fd -> [socket, inbuf, outbuf]
        self.quiet = set()  # clients that only want hello/result/mapping lines, no live state (the tray)

    def watchers(self):
        """Clients that want the live state stream."""
        return [f for f in self.clients if f not in self.quiet]

    def fds(self):
        return [self.sock.fileno(), *self.clients]

    def accept(self):
        try:
            conn, _ = self.sock.accept()
        except BlockingIOError:
            return None
        conn.setblocking(False)
        self.clients[conn.fileno()] = [conn, b"", b""]
        return conn.fileno()

    def drop(self, fd):
        self.quiet.discard(fd)
        c = self.clients.pop(fd, None)
        if c:
            c[0].close()

    def send(self, msg, fd=None, to=None):
        line = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
        for f in ([fd] if fd is not None else list(self.clients if to is None else to)):
            c = self.clients.get(f)
            if not c:
                continue
            c[2] += line
            if len(c[2]) > self.MAX_OUT:
                self.drop(f)  # client stopped reading
                continue
            self._flush(f)

    def _flush(self, fd):
        c = self.clients[fd]
        try:
            n = c[0].send(c[2])
            c[2] = c[2][n:]
        except BlockingIOError:
            pass
        except OSError:
            self.drop(fd)

    def read(self, fd):
        """Commands (dicts) received from a client."""
        c = self.clients.get(fd)
        if not c:
            return []
        try:
            data = c[0].recv(4096)
        except BlockingIOError:
            return []
        except OSError:
            data = b""
        if not data:
            self.drop(fd)
            return []
        c[1] += data
        if len(c[1]) > 16384:
            self.drop(fd)
            return []
        *lines, c[1] = c[1].split(b"\n")
        cmds = []
        for line in lines:
            try:
                m = json.loads(line)
                if isinstance(m, dict):
                    cmds.append(m)
            except ValueError:
                pass
        return cmds

    def close(self):
        for fd in list(self.clients):
            self.drop(fd)
        self.sock.close()
        try:
            os.unlink(self.PATH)
        except OSError:
            pass


class MappingWatcher:
    """Polls the user's mapping.json and returns the active profile when it changes."""

    def __init__(self, path, uid):
        self.path, self.uid, self.sig = path, uid, False
        self.error = None
        self.name = None

    def poll(self):
        """None = unchanged; ('file', name, profile) | ('default', None, None) | ('error', msg, None)."""
        try:
            st = os.lstat(self.path)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            sig = None
        if sig == self.sig:
            return None
        self.sig = sig
        if sig is None:
            self.error, self.name = None, None
            return ("default", None, None)
        try:
            m = load_mapping(self.path, self.uid)
        except (OSError, ValueError) as e:
            self.error = str(e)
            return ("error", self.error, None)
        self.error, self.name = None, m["active"]
        return ("file", m["active"], m["profiles"][m["active"]])


# ---- Real devices and hiding ----------------------------------------------------

class DeviceSource:
    """Real evdev sticks. dev/fake-daemon.py swaps in simulated ones."""

    def scan(self):
        return list_sticks()

    @staticmethod
    def signature():
        """Changes whenever an input or hidraw node comes or goes. Opening every input device takes
        long enough (tens of ms, as root) for a busy stick's kernel event buffer to overflow, so the
        daemon rescans only when this changes."""
        try:
            return tuple(sorted(os.listdir("/dev/input"))) + tuple(sorted(glob.glob("/dev/hidraw*")))
        except OSError:
            return None

    def release(self, dev):
        try:
            dev.close()
        except OSError:
            pass

    @staticmethod
    def nodes(dev):
        """{/dev node: sysfs path} of the event/js/hidraw nodes of the same HID device."""
        sys_ev = os.path.realpath(f"/sys/class/input/{os.path.basename(dev.path)}")
        # .../0003:231D:3200.XXXX/input/inputN/eventM -> the HID device dir is 3 up
        hid_dir = os.path.dirname(os.path.dirname(os.path.dirname(sys_ev)))
        out = {}
        for pat in ("input/input*/event*", "input/input*/js*", "hidraw/hidraw*"):
            for s in glob.glob(os.path.join(hid_dir, pat)):
                n = ("/dev/input/" if pat.startswith("input") else "/dev/") + os.path.basename(s)
                if os.path.exists(n):
                    out[n] = s
        return out


class Hider:
    """Hides real sticks from user sessions with a runtime udev rule (dropping uaccess, mode 0600)
    for exactly their nodes, plus chmod 0600 now (which zeroes the already-applied ACL's mask).
    Living in /run/udev/rules.d, it follows live device switches without reinstalling, and
    sorts between 70-uaccess and 73-seat-late like the installed rule.

    Un-hiding needs more than dropping the rule: a udev "change" re-adds the uaccess ACL entry but
    only resets the mode where some rule sets one (hidraw usually, event/js nodes not), so those
    would stay 0600 with the ACL mask zeroed, i.e. still blocked. So each node's mode is recorded
    before hiding (STATE, also read by --cleanup after a crash) and set back afterwards."""
    RULES = "/run/udev/rules.d/72-vkb-hotas-hide.rules"
    STATE = "/run/vkb-hotas/hidden.json"
    FALLBACK_MODE = 0o660               # input and hidraw nodes' usual mode

    def __init__(self):
        self.hidden = {}  # /dev node -> sysfs path
        self.modes = {}   # /dev node -> mode to restore
        self.ids = ()     # (vid, pid, ID_PATH glob or None) of every stick to keep hidden, attached or not

    @classmethod
    def _usable(cls, mode):
        """A recorded mode without group/other access is a node left blocked (e.g. by a version
        without this fix), not a mode worth restoring."""
        return mode if mode & 0o077 else cls.FALLBACK_MODE

    @staticmethod
    def identity(selector):
        """(vid, pid, ID_PATH glob or None) for a "VID:PID[@port]" selector; None for a port udev
        names differently (that stick keeps only its node-name lines, with their reconnect gap).
        The port is the evdev phys ("usb-0000:18:00.3-2.1"); udev's ID_PATH for the same stick is
        "pci-0000:18:00.3-usb-0:2.1:1.0"."""
        if not selector or not SELECTOR.match(selector):
            return None
        vp, _, port = selector.partition("@")
        vid, pid = vp.split(":")
        if not port:
            return (vid, pid, None)
        m = re.fullmatch(r"usb-([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9])-([0-9.]+)", port)
        return (vid, pid, f"pci-{m[1]}-usb-0:{m[2]}:*") if m else None

    def apply(self, nodes, ids=()):
        """nodes: {/dev node: sysfs path} of the attached sticks to hide now. ids: identity() of every
        configured stick to hide, so udev hides it the moment it (re)appears, e.g. after a USB hub
        reset mid-game; node names alone left a second or two in which a running game (Wine) could
        open the new nodes and keep them."""
        ids = tuple(sorted(set(ids)))
        if nodes == self.hidden and ids == self.ids:
            return
        for n in nodes.keys() - self.hidden.keys():  # record before the rule and chmod touch it
            try:
                self.modes[n] = self._usable(os.stat(n).st_mode & 0o7777)
            except OSError:
                pass
        changed = {**self.hidden, **nodes} if nodes != self.hidden else {}
        if nodes or ids:
            os.makedirs(os.path.dirname(self.RULES), exist_ok=True)
            lines = ["# vkb-hotas: real sticks currently replaced by virtual ones (written by the daemon)"]
            for vid, pid, path in ids:  # by identity: also covers nodes that don't exist yet
                match = f'KERNEL=="event*|js*|hidraw*", ATTRS{{idVendor}}=="{vid}", ATTRS{{idProduct}}=="{pid}"'
                if path:
                    lines.append(f'{match}, ENV{{ID_PATH}}!="?*", IMPORT{{builtin}}="path_id"')
                    match += f', ENV{{ID_PATH}}=="{path}"'
                lines.append(f'{match}, TAG-="uaccess", MODE="0600"')
            for n in sorted(nodes):
                k = os.path.basename(n)
                sub = "hidraw" if k.startswith("hidraw") else "input"
                lines.append(f'SUBSYSTEM=="{sub}", KERNEL=="{k}", TAG-="uaccess", MODE="0600"')
            tmp = self.RULES + ".tmp"
            with open(tmp, "w") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, self.RULES)
        else:
            self._remove_rules()
        if changed or ids != self.ids:
            self._udev(changed.values())
        for n in nodes:
            try:
                os.chmod(n, 0o600)  # with POSIX ACLs this zeroes the mask -> uaccess entry inert
            except OSError as e:
                log("could not hide", n, e)
        for n in sorted(nodes.keys() - self.hidden.keys()):
            log("hidden real node", n)
        restored = self._restore(self.hidden.keys() - nodes.keys())
        if restored:
            log("restored permissions of", ", ".join(restored))
        self.hidden, self.ids = dict(nodes), ids
        self._save()

    @staticmethod
    def _udev(syspaths):
        subprocess.run(["udevadm", "control", "--reload"], check=False)
        for sp in syspaths:
            subprocess.run(["udevadm", "trigger", "--action=change", sp], check=False)
        subprocess.run(["udevadm", "settle", "-t", "5"], check=False)

    def _restore(self, gone):
        """chmod un-hidden nodes back (after udev re-added the uaccess ACL entry; restoring the
        group bits re-enables the ACL mask). Returns "node (mode)" for each node restored."""
        out = []
        for n in sorted(gone):
            mode = self.modes.pop(n, self.FALLBACK_MODE)
            try:
                os.chmod(n, mode)
                out.append(f"{n} ({mode:04o})")
            except FileNotFoundError:
                pass  # unplugged meanwhile
            except OSError as e:
                log("could not restore", n, e)
        return out

    def _save(self):
        try:
            if self.hidden:
                os.makedirs(os.path.dirname(self.STATE), exist_ok=True)
                tmp = self.STATE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump({n: {"sys": sp, "mode": self.modes.get(n, self.FALLBACK_MODE)}
                               for n, sp in self.hidden.items()}, f)
                os.replace(tmp, self.STATE)
            elif os.path.exists(self.STATE):
                os.unlink(self.STATE)
        except OSError as e:
            log("could not save the hidden-node record:", e)

    def _remove_rules(self):
        try:
            os.unlink(self.RULES)
        except FileNotFoundError:
            pass

    @classmethod
    def cleanup(cls):
        """After a crash: drop the runtime rule, re-apply udev permissions and restore the recorded
        modes. Does nothing after a clean stop (no rule, no record)."""
        try:
            state = json.load(open(cls.STATE))
        except (OSError, ValueError):
            state = {}
        if not state and not os.path.exists(cls.RULES):
            return
        h = cls()
        h._remove_rules()
        subprocess.run(["udevadm", "control", "--reload"], check=False)
        subprocess.run(["udevadm", "trigger", "--action=change",
                        "--subsystem-match=input", "--subsystem-match=hidraw"], check=False)
        subprocess.run(["udevadm", "settle", "-t", "5"], check=False)
        h.modes = {n: v.get("mode", cls.FALLBACK_MODE) for n, v in state.items() if isinstance(v, dict)}
        restored = h._restore(list(h.modes))
        try:
            os.unlink(cls.STATE)
        except FileNotFoundError:
            pass
        log("cleaned up the hiding rule" + (": restored " + ", ".join(restored) if restored else ""))


class HiderWorker:
    """Runs a Hider in a thread of its own. Hider.apply() calls udevadm (reload, trigger and a
    settle of up to 5 s); in the event loop that froze every virtual device meanwhile, also the
    other stick's, and left the kernel's GET_REPORT requests unanswered. apply() here only records
    the wanted state; the thread applies the newest one, in order, so a burst of changes (a USB hub
    reset re-creating both sticks) collapses into one or two udev rounds."""

    def __init__(self, hider, logger=log):
        self.hider, self.log = hider, logger
        self._want = None   # newest (nodes, ids) not applied yet
        self._cv = threading.Condition()
        self._busy = False
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="hider", daemon=True)
        self._thread.start()

    def apply(self, nodes, ids=()):
        with self._cv:
            self._want = (dict(nodes), tuple(ids))
            self._cv.notify()

    def _run(self):
        while True:
            with self._cv:
                while self._want is None and not self._stop:
                    self._cv.wait()
                if self._want is None:
                    return
                want, self._want, self._busy = self._want, None, True
            try:
                self.hider.apply(*want)
            except Exception:  # never lose the thread: the next change tries again
                self.log("could not update the hiding of the real sticks:\n" + traceback.format_exc().rstrip())
            with self._cv:
                self._busy = False
                self._cv.notify_all()

    def wait_idle(self, timeout=None):
        """Wait until every requested change is applied (tests, shutdown). True if it is."""
        with self._cv:
            return self._cv.wait_for(lambda: self._want is None and not self._busy, timeout)

    def close(self):
        """Stop the thread, then un-hide everything here and now: the process is about to exit."""
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        self._thread.join(15)
        self.hider.apply({})


class Role:
    def __init__(self, name, selector, mode):
        self.name = name
        self.selector = selector or None  # VID:PID[@port]; None = not used (throttle only, normally)
        self.mode = mode      # "virtual" (Thrustmaster device), "xbox" (feeds the pad) or "real"
        self.dev = None       # open evdev device while attached
        self.phys = None      # PhysState while attached
        self.nodes = {}
        self.mapper = Mapper(name)
        self.stages = {}      # the profile's two-stage triggers for this role's stick
        self.uhid = None      # virtual device while active
        self.last = None      # last report sent
        self.warned = None
        self.uhid_error = None  # why the virtual device couldn't be created (logged once; retried)
        self.dropping = False  # inside a SYN_DROPPED gap: skip events until the next SYN_REPORT
        self.drops = 0         # SYN_DROPPED seen since the last log line

    @property
    def exposed(self):
        return self.mode == "real"


class Daemon:
    """The event loop: attaches real sticks to roles, feeds the virtual devices, serves the
    control socket and follows the mapping file. Shared with dev/fake-daemon.py, which passes
    simulated devices, a fake uhid and a no-op hider."""
    SCAN_EVERY = 1.0
    FUSE = (50, 10.0)   # more unexpected errors than this within that many seconds: exit after all

    def __init__(self, selectors, modes, *, ctl, watcher=None, source=None, make_uhid=None, make_pad=None,
                 hider=None, persist=None, grab=True, logger=log):
        self.log = logger
        for r in ROLES:
            if selectors.get(r) and not SELECTOR.match(selectors[r]):
                self.log(f"{r}: ignoring {ROLE_CONFIG[r]}={selectors[r]!r}: not VID:PID or VID:PID@port "
                         "(pick the stick in HOTAS Mapper or run sudo ./install.sh --pick)")
                selectors = {**selectors, r: None}
        self.roles = {r: Role(r, selectors.get(r), modes.get(r, "virtual")) for r in ROLES}
        self.pad_mapper = XboxMapper()
        self.pad = None                 # the XboxPad while any stick is in "xbox" mode
        self.pad_last = None
        self.make_pad = make_pad or XboxPad
        self.ctl, self.watcher = ctl, watcher
        self.source = source or DeviceSource()
        self.make_uhid = make_uhid or Uhid
        self.hider = hider
        self.persist = persist          # callable(dict) writing the config file, or None
        self.fallback = default_profile()  # until a mapping file exists; fitted to the sticks (_refit_fallback)
        self.grab = grab
        self.profile_name = "built-in default"
        self.devices = []               # connected sticks offered for selection
        self.stop = False
        self.dirty = True
        self.tick = None                # optional callable(now), for the fake daemon
        self.extra_fds = {}             # fd -> callable(), for the fake daemon
        self._scan_sig = None           # source.signature() at the last scan
        self._errors = []               # times of recent unexpected errors (_trouble)
        self._seen_errors = set()       # where a traceback was logged already
        self._attach_failed = {}        # device path -> error logged for it
        self._last_sent = self._next_check = self._next_drop_log = 0.0  # step()'s timers
        self._next_scan = time.monotonic() + self.SCAN_EVERY
        self._apply(self.fallback)

    def _trouble(self, where):
        """An unexpected exception in one part of the loop: log it and carry on. Ending the loop
        would take the virtual devices away from running games (they keep the old hidraw node open
        and need restarting). A full traceback the first time per place, one line after that. A
        flood of them means something is badly wrong: then re-raise, and systemd restarts us."""
        exc = sys.exc_info()[1]
        now = time.monotonic()
        self._errors = [t for t in self._errors if now - t < self.FUSE[1]] + [now]
        if where in self._seen_errors:
            self.log(f"error in {where} again: {type(exc).__name__}: {exc}")
        else:
            self._seen_errors.add(where)
            self.log(f"error in {where} (carrying on):\n" + traceback.format_exc().rstrip())
        if len(self._errors) > self.FUSE[0]:
            self.log(f"more than {self.FUSE[0]} errors in {self.FUSE[1]:.0f} s; exiting")
            raise exc

    # -- devices --
    def phys(self):
        return {r: role.phys for r, role in self.roles.items()}

    def pad_phys(self):
        """Only sticks in "xbox" mode feed the pad, so no stick drives two devices games can see."""
        return {r: role.phys if role.mode == "xbox" else None for r, role in self.roles.items()}

    def attached(self):
        return [role for role in self.roles.values() if role.dev is not None]

    def scan(self, force=False):
        sig = self.source.signature()
        if not force and sig is not None and sig == self._scan_sig:
            return
        self._scan_sig = sig
        try:
            devs = self.source.scan()
        except OSError as e:  # e.g. a device vanished while it was being listed
            self.log(f"could not list the joysticks: {e}")
            self._scan_sig = None  # try again at the next scan
            return
        busy = {role.dev.path for role in self.attached()}
        listing = [{"selector": selector_for(d, devs), "name": d.name.strip(), "id": vidpid(d),
                    "port": port_of(d), "path": d.path,
                    "role": next((r.name for r in self.attached() if r.dev.path == d.path), None)}
                   for d in devs]
        keep = set()
        for role in self.roles.values():
            if role.dev is not None or role.selector is None:
                continue
            cands = [d for d in devs if d.path not in busy and matches(role.selector, d)]
            if len(cands) > 1 and role.warned != role.selector:
                self.log(f"{role.name}: {len(cands)} sticks match {role.selector!r}; using the first "
                         f"(add @port to tell them apart)")
                role.warned = role.selector
            if cands:
                try:
                    self.attach(role, cands[0])
                except OSError as e:  # unplugged again while attaching, or unreadable
                    if self._attach_failed.get(cands[0].path) != str(e):
                        self.log(f"{role.name}: could not attach {cands[0].path}: {e}")
                    self._attach_failed[cands[0].path] = str(e)
                    role.dev = role.phys = None
                    self._scan_sig = None  # try again at the next scan
                    continue
                self._attach_failed.pop(cands[0].path, None)
                busy.add(cands[0].path)
                keep.add(id(cands[0]))
                for item in listing:
                    if item["path"] == cands[0].path:
                        item["role"] = role.name
        for d in devs:
            if id(d) not in keep:
                self.source.release(d)
        if listing != self.devices:
            self.devices = listing
            self.send_hello()

    def attach(self, role, dev):
        role.dev, role.phys, role.last = dev, PhysState(dev), None
        role.phys.stages = role.stages
        role.dropping, role.drops = False, 0
        role.nodes = self.source.nodes(dev)
        self.log(f"{role.name}: {role.phys.name} {role.phys.id} at {dev.path}"
                 + (" (exposed to games)" if role.exposed else
                    f" -> {XBOX_NAME} {XBOX_ID[0]:04x}:{XBOX_ID[1]:04x}" if role.mode == "xbox" else
                    f" -> {role.mapper.spec['name']} {role.mapper.spec['vid']:04x}:{role.mapper.spec['pid']:04x}"))
        if not role.exposed:
            self._grab(role, True)
            self._ensure_uhid(role)
        self._update_pad()
        self._refit_fallback()
        self._update_hiding()
        self.send_hello()

    def _refit_fallback(self):
        """The built-in default's axes follow the connected sticks (e.g. a throttle on ABS_THROTTLE),
        the same way HOTAS Mapper's first mapping does (both from vkb_common.default_profile)."""
        fb = default_profile({r: role.phys.axis_names() for r, role in self.roles.items() if role.phys})
        if fb != self.fallback:
            self.fallback = fb
            if self.profile_name == "built-in default":
                self._apply(fb)

    def detach(self, role, why):
        if role.dev is None:
            return
        self.log(f"{role.name}: {role.phys.name} {why}")
        self._grab(role, False)
        self.source.release(role.dev)
        role.dev = role.phys = None
        role.nodes = {}
        role.last = None
        # Rescan at the next tick even if /dev looks the same: a quick replug (a USB hub reset) can
        # bring the stick back under the same node names before the scan ever saw them missing.
        self._scan_sig = None
        self._refit_fallback()
        self._update_hiding()
        self.send_hello()

    def _grab(self, role, on):
        if not self.grab or role.dev is None:
            return
        try:
            role.dev.grab() if on else role.dev.ungrab()
        except OSError as e:
            if on:
                self.log(f"{role.name}: could not grab {role.dev.path}: {e}")

    def _ensure_uhid(self, role):
        """Create the role's virtual device if it should have one. On failure (e.g. /dev/uhid gone
        after a kernel update) log once and leave it to the loop's retry (_retry_uhid)."""
        if role.uhid is None and role.mode == "virtual" and role.selector is not None:
            try:
                role.uhid = self.make_uhid(role.mapper.spec)
            except OSError as e:
                if role.uhid_error != str(e):
                    self.log(f"{role.name}: could not create the {role.mapper.spec['name']}: {e} (retrying)")
                role.uhid_error = str(e)
                return
            role.last = None
            if role.uhid_error:
                role.uhid_error = None
                self.log(f"{role.name}: created the {role.mapper.spec['name']} after all")
                self.send_hello()

    def _uhid_failed(self, role, e):
        """The virtual device's fd broke: drop it; _retry_uhid creates a new one at the next scan."""
        self.log(f"{role.name}: the {role.mapper.spec['name']} failed ({e}); re-creating it")
        self._drop_uhid(role)
        role.uhid_error = str(e)
        self.send_hello()

    def _retry_uhid(self):
        for role in self.attached():
            if role.uhid_error is not None:
                self._ensure_uhid(role)

    def _drop_uhid(self, role):
        role.uhid_error = None
        if role.uhid is not None:
            uhid, role.uhid = role.uhid, None
            try:
                uhid.destroy()
            except OSError as e:
                self.log(f"{role.name}: error removing the {uhid.spec['name']}: {e}")

    def _update_idle(self):
        """While a throttle stick is selected (the TWCS role has a selector, connected or not), the
        right stick's own throttle lever no longer drives the T.16000M Slider, so games don't get two
        throttles: per profile (`slider_with_throttle`) it rests at the centre (neutral for games
        that read it as accelerate/brake, e.g. AC8, which adds it to the TWCS throttle), at its idle
        end, or stays live. The mapping is untouched; clearing the throttle brings the lever back. A
        Slider sourced from anything but the stick's own lever is left alone."""
        st, th = self.roles["stick"], self.roles["throttle"]
        mode = st.mapper.profile.get("slider_with_throttle", "centre")
        st.mapper.held = {"SLIDER": mode} if th.selector is not None and mode != "live" else {}
        # The pad's triggers follow suit while the throttle stick feeds the pad: LT/RT sourced from
        # the right stick's throttle (the T.16000M Slider's own-stick source) read the throttle
        # stick's throttle (the TWCS Z source) instead. Mapping untouched; halves/invert kept.
        lever = None
        if th.selector is not None and th.mode == "xbox":
            frm = split_source("stick", st.mapper.profile["axes"]["SLIDER"]["src"] or "")
            to = split_source("throttle", th.mapper.profile["axes"]["Z"]["src"] or "")
            if frm[0] == "stick" and frm[1] and to[1]:
                lever = (frm, to)
        self.pad_mapper.lever = lever

    def _update_pad(self):
        """The pad appears when a stick in "xbox" mode attaches and, like the Thrustmaster devices,
        stays while it's unplugged; it goes when no configured stick is in "xbox" mode."""
        xbox = [r for r in self.roles.values() if r.mode == "xbox" and r.selector is not None]
        if self.pad is None and any(r.dev is not None for r in xbox):
            try:
                try:
                    self.pad = self.make_pad()
                except OSError:  # uinput is often a module that isn't loaded yet (install.sh loads it at boot)
                    subprocess.run(["modprobe", "uinput"], check=False)
                    self.pad = self.make_pad()
            except OSError as e:
                self.log(f"could not create the virtual Xbox controller: {e}")
                return
            self.pad_last = None
            self.log(f"{XBOX_NAME}: created")
        elif self.pad is not None and not xbox:
            self._drop_pad()

    def _drop_pad(self):
        if self.pad is not None:
            self.pad.destroy()
            self.pad = None
            self.log(f"{XBOX_NAME}: removed")

    def _update_hiding(self):
        if self.hider is None:
            return
        nodes = {}
        for role in self.attached():
            if not role.exposed:
                nodes.update(role.nodes)
        ids = [Hider.identity(r.selector) for r in self.roles.values() if r.selector is not None and not r.exposed]
        self.hider.apply(nodes, [i for i in ids if i])

    # -- mapping --
    def _apply(self, profile):
        self.pad_mapper.apply(profile["xbox"])
        for r, role in self.roles.items():
            old = role.mapper.spec["buttons"]
            role.mapper.apply(profile[r])
            role.stages = {s["first"]: (s["second"], s["delay"] / 1000) for s in profile[r].get("stages", [])}
            if role.phys is not None:
                role.phys.stages = role.stages
            if role.uhid is not None and role.mapper.spec["buttons"] != old:
                self._drop_uhid(role)  # descriptor changes: recreate the virtual device
                self._ensure_uhid(role)
        self._update_idle()  # its sources come from the profile

    def poll_mapping(self):
        change = self.watcher.poll() if self.watcher else None
        if not change:
            return
        kind, name, prof = change
        if kind == "error":
            self.log(f"mapping not applied: {name}")
            self.ctl.send({"t": "mapping", "ok": False, "error": name, "profile": self.profile_name})
            return
        self.profile_name = name if kind == "file" else "built-in default"
        self._apply(prof if kind == "file" else self.fallback)
        self.log(f"applied profile: {self.profile_name}")
        self.ctl.send({"t": "mapping", "ok": True, "error": None, "profile": self.profile_name})
        self.send_hello()

    # -- commands --
    def select(self, role_name, selector):
        """Point a role at another stick (or none, for the throttle). Picking the stick the other
        role uses swaps them. Persisted to the config file."""
        if role_name not in self.roles:
            raise ValueError(f"unknown role {role_name!r}")
        if selector is not None and not (isinstance(selector, str) and SELECTOR.match(selector)):
            raise ValueError("device must be a selector like 231d:3200 or 231d:3200@usb-...")
        if selector is None and role_name == "stick":
            raise ValueError("the stick role needs a device")
        role = self.roles[role_name]
        other = next(o for o in self.roles.values() if o is not role)
        if selector is not None and not any(d["selector"] == selector for d in self.devices):
            raise ValueError(f"{selector} is not connected")
        new = {role.name: selector, other.name: other.selector}
        if selector is not None and other.dev is not None and matches(selector, other.dev):
            new[other.name] = role.selector  # swap
            if new[other.name] is None and other.name == "stick":
                raise ValueError("that stick is the stick role's; give the stick role another device first")
        for r in self.roles.values():
            if new[r.name] != r.selector:
                self.detach(r, "released (device selection changed)")
                r.selector, r.warned = new[r.name], None
                if r.selector is None:
                    self._drop_uhid(r)
        self._persist({ROLE_CONFIG[r]: self.roles[r].selector or "" for r in ROLES})
        self.scan(force=True)
        self._update_pad()
        self._update_idle()
        self.send_hello()

    def set_mode(self, role_name, mode):
        """What games see of a role's stick: "virtual" (Thrustmaster device), "xbox" (the shared
        Xbox pad) or "real" (the stick untouched: not grabbed or hidden, no virtual device)."""
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        targets = list(self.roles.values()) if role_name == "all" else [self.roles.get(role_name)]
        if None in targets:
            raise ValueError(f"unknown role {role_name!r}")
        for role in targets:
            if role.mode == mode:
                continue
            old, role.mode = role.mode, mode
            if mode == "real":
                self._grab(role, False)
            elif old == "real":
                self._grab(role, True)
            if mode != "virtual":
                self._drop_uhid(role)
            elif role.dev is not None:
                self._ensure_uhid(role)
            self.log(f"{role.name}: " + {"real": "real stick exposed to games",
                                         "xbox": "feeds the virtual Xbox controller",
                                         "virtual": "emulates the " + EMULATED_NAMES[role.name]}[mode])
        self._update_pad()
        self._update_idle()
        self._update_hiding()
        self._persist(mode_config({r: self.roles[r].mode for r in ROLES}))
        self.send_hello()

    def _persist(self, updates):
        if self.persist:
            try:
                self.persist(updates)
            except (OSError, ValueError) as e:
                self.log(f"could not save {', '.join(updates)} to the config file: {e}")

    def command(self, cmd, fd):
        """One command from a control-socket client. Whatever a client sends, the reply is an error
        at worst: a malformed command (e.g. a list as the role) used to end the daemon."""
        c = cmd.get("cmd")
        try:
            if not isinstance(cmd.get("role", ""), str):
                raise ValueError("role must be a string")
            self._command(cmd, c, fd)
        except Exception as e:
            if not isinstance(e, ValueError):
                self._trouble(f"command {c!r}")
            self.ctl.send({"t": "result", "cmd": c, "ok": False, "error": str(e) or type(e).__name__}, fd)

    def _command(self, cmd, c, fd):
        if c == "hello":
            self.ctl.send(self.hello(), fd)
            return
        if c == "quiet":  # stop streaming live state to this client (the tray needs only hello)
            self.ctl.quiet.add(fd)
            return
        if c == "pulse" and cmd.get("role") == "xbox":
            self.pad_mapper.pulse(cmd.get("button"), time.monotonic())
            return
        if c == "pulse" and isinstance(cmd.get("button"), int):
            role = self.roles.get(cmd.get("role", "stick"))
            if role:
                role.mapper.pulse(cmd["button"], time.monotonic())
            return
        if c == "select":
            self.select(cmd.get("role"), cmd.get("device"))
        elif c == "mode":
            self.set_mode(cmd.get("role"), cmd.get("mode"))
        else:
            return
        self.ctl.send({"t": "result", "cmd": c, "ok": True, "error": None}, fd)

    # -- messages --
    def hello(self):
        roles = {}
        for r, role in self.roles.items():
            spec = role.mapper.spec
            roles[r] = {"selector": role.selector, "exposed": role.exposed, "mode": role.mode,
                        "device": role.phys.info() if role.phys else None,
                        "emulated": {"name": spec["name"], "id": f"{spec['vid']:04x}:{spec['pid']:04x}",
                                     "buttons": spec["buttons"], "axes": dict(spec["axes"]),
                                     "held": dict(role.mapper.held), "active": role.uhid is not None}}
        lever = self.pad_mapper.lever
        xbox = {"name": XBOX_NAME, "id": f"{XBOX_ID[0]:04x}:{XBOX_ID[1]:04x}", "active": self.pad is not None,
                "lever": {"from": f"{lever[0][0]}:{lever[0][1]}", "to": f"{lever[1][0]}:{lever[1][1]}"} if lever else None,
                "buttons": list(XBOX_BUTTONS), "axes": dict(XBOX_TOP)}
        return {"t": "hello", "roles": roles, "xbox": xbox, "devices": self.devices, "profile": self.profile_name,
                "mapping": self.watcher.path if self.watcher else None,
                "error": self.watcher.error if self.watcher else None}

    def send_hello(self):
        if self.ctl.clients:
            self.ctl.send(self.hello())
        self.dirty = True

    def state_msg(self, now):
        phys, roles = self.phys(), {}
        for r, role in self.roles.items():
            mask, hat, a = role.mapper.output(now, phys)
            roles[r] = {"raw": role.phys.raw_msg() if role.phys else None, "out": {"b": mask, "h": hat, "a": a}}
        mask, hat, a = self.pad_mapper.output(now, self.pad_phys())
        return {"t": "state", "roles": roles, "xbox": {"out": {"b": mask, "h": hat, "a": a}}}

    # -- loop --
    def feed(self, role, events):
        """Apply a batch of evdev events to a role's stick; True if its state changed. After a
        SYN_DROPPED the kernel has thrown events away (maybe a button release), so skip up to the
        next SYN_REPORT and re-read the full state, as the evdev documentation prescribes."""
        changed = False
        for ev in events:
            if ev.type == E.EV_SYN:
                if ev.code == E.SYN_DROPPED:
                    role.dropping = True
                    role.drops += 1
                elif ev.code == E.SYN_REPORT and role.dropping:
                    role.dropping = False
                    try:
                        role.phys.resync(role.dev)
                    except OSError as e:
                        self.log(f"{role.name}: could not re-read the stick state: {e}")
                    changed = True
            elif not role.dropping and role.phys.feed(ev):
                changed = True
        return changed

    def log_drops(self):
        for role in self.roles.values():
            if role.drops:
                self.log(f"{role.name}: kernel event buffer overflowed {role.drops} time(s); "
                         f"re-read the stick state")
                role.drops = 0

    def _ready(self, fd, mask, owner, now):
        """One file descriptor poll() returned."""
        kind, role = owner.get(fd, (None, None))
        if kind == "uhid":
            if role.uhid is None or role.uhid.fd != fd:
                return  # replaced earlier in this batch
            try:
                role.uhid.handle(role.last or role.mapper.report(now, self.phys()))
            except OSError as e:
                self._uhid_failed(role, e)
        elif kind == "dev":
            if role.dev is None or role.dev.fd != fd:
                return  # detached earlier in this batch
            if mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                self.detach(role, "disconnected")
                return
            try:
                events = list(role.dev.read())
            except BlockingIOError:
                return
            except OSError as e:
                self.detach(role, "disconnected" if e.errno == errno.ENODEV else f"stopped reading: {e}")
                self._scan_sig = None  # an error that isn't an unplug: try to attach it again at the next scan
                return
            if self.feed(role, events):
                self.dirty = True
        elif fd in self.extra_fds:
            self.extra_fds[fd]()
        elif fd == self.ctl.sock.fileno():
            new = self.ctl.accept()
            if new is not None:
                self.ctl.send(self.hello(), new)
                self.dirty = True
        else:
            for cmd in self.ctl.read(fd):
                self.command(cmd, fd)

    def run(self):
        try:
            while not self.stop:
                self.step()
        finally:
            self.shutdown()

    def step(self, max_timeout=200):
        """One round of the loop: periodic work, then wait for input (at most max_timeout ms), then
        send what changed. Tests call it directly."""
        now = time.monotonic()
        if now >= self._next_check:
            self._next_check = now + 0.5
            try:
                self.poll_mapping()
            except Exception:
                self._trouble("applying the mapping")
        if now >= self._next_scan:
            self._next_scan = now + self.SCAN_EVERY
            try:
                self.scan()
                self._retry_uhid()
            except Exception:
                self._trouble("scanning for sticks")
            if now >= self._next_drop_log:
                self._next_drop_log = now + 60
                self.log_drops()
        if self.tick:
            self.tick(now)

        timeout = max_timeout
        if self.dirty and self.ctl.watchers():
            timeout = max(0, int(33 - (now - self._last_sent) * 1000))
        if self.pad_mapper.pulses or any(role.mapper.pulses for role in self.roles.values()):
            timeout = min(timeout, 30)
        for role in self.attached():
            w = role.phys.pending(now)
            if w is not None:  # a two-stage trigger's stage 1 becomes active then
                timeout = min(timeout, int(w * 1000) + 1)
        poller, owner = select.poll(), {}
        for role in self.roles.values():
            if role.dev is not None:
                poller.register(role.dev.fd, select.POLLIN)
                owner[role.dev.fd] = ("dev", role)
            if role.uhid is not None:
                poller.register(role.uhid.fd, select.POLLIN)
                owner[role.uhid.fd] = ("uhid", role)
        for fd in [*self.ctl.fds(), *self.extra_fds]:
            poller.register(fd, select.POLLIN)

        for fd, mask in poller.poll(timeout):
            try:
                self._ready(fd, mask, owner, now)
            except Exception:
                self._trouble({"dev": "reading a stick", "uhid": "a virtual device's request"}.get(
                    owner.get(fd, ("",))[0], "the control socket"))

        now = time.monotonic()
        phys = self.phys()
        for role in self.roles.values():
            if role.uhid is None:
                continue
            try:
                r = role.mapper.report(now, phys)
                if r != role.last:
                    try:
                        role.uhid.send(r)
                    except OSError as e:
                        self._uhid_failed(role, e)
                        continue
                    role.last = r
                    self.dirty = True
            except Exception:
                self._trouble(f"sending the {role.name}'s report")
        if self.pad is not None:
            try:
                out = self.pad_mapper.output(now, self.pad_phys())
                if out != self.pad_last:
                    self.pad.send(out)
                    self.pad_last = out
                    self.dirty = True
            except Exception:
                self._trouble("sending the Xbox controller's state")
        watchers = self.ctl.watchers()
        if self.dirty and watchers and now - self._last_sent >= 0.033:
            try:
                self.ctl.send(self.state_msg(now), to=watchers)
            except Exception:
                self._trouble("sending the live state")
            self._last_sent, self.dirty = now, False
        elif not watchers:
            self.dirty = False

    def shutdown(self):
        self.ctl.close()
        for role in self.roles.values():
            self._drop_uhid(role)
            self._grab(role, False)
        try:
            self._drop_pad()
        except OSError as e:
            self.log(f"error removing the {XBOX_NAME}: {e}")
        if self.hider:
            close = getattr(self.hider, "close", None)  # a HiderWorker un-hides synchronously
            close() if close else self.hider.apply({})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sel = role_selectors()
    ap.add_argument("--device", default=sel["stick"],
                    help="real stick for the T.16000M, as VID:PID[@port] (default: $VKB_HOTAS_DEVICE)")
    ap.add_argument("--throttle", default=sel["throttle"],
                    help="real stick for the TWCS Throttle, as VID:PID[@port] (default: $VKB_HOTAS_THROTTLE; empty = none)")
    ap.add_argument("--user", default=os.environ.get("VKB_HOTAS_USER", ""),
                    help="desktop user who owns the control socket and ~/.config/vkb-hotas/mapping.json "
                         "(default: $VKB_HOTAS_USER)")
    ap.add_argument("--mapping", help="mapping file (default: ~USER/.config/vkb-hotas/mapping.json)")
    ap.add_argument("--no-hide", action="store_true", help="don't hide the real sticks from games")
    ap.add_argument("--no-grab", action="store_true", help="don't EVIOCGRAB the real sticks")
    ap.add_argument("--verbose", action="store_true", help="log every open/close of the virtual devices")
    ap.add_argument("--wait", type=float, help=argparse.SUPPRESS)  # ignored: units before 2026-12 passed it
    ap.add_argument("--cleanup", action="store_true",
                    help="remove a hiding rule left behind by a crash, then exit (systemd ExecStopPost)")
    args = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("vkb-hotas: must run as root (/dev/uhid is root-only)")
    if args.cleanup:
        Hider.cleanup()
        return 0

    uid, home = None, None
    if args.user:
        try:
            pw = pwd.getpwnam(args.user)
            uid, home = pw.pw_uid, pw.pw_dir
        except KeyError:
            log(f"user {args.user!r} not found; control socket will be root-only")
    path = args.mapping or (mapping_path(home) if home else None)

    Hider.cleanup()  # a previous instance may have crashed
    ctl = ControlServer(uid)
    daemon = Daemon({"stick": args.device, "throttle": args.throttle}, role_modes(), ctl=ctl,
                    watcher=MappingWatcher(path, uid) if path else None,
                    hider=None if args.no_hide else HiderWorker(Hider()), grab=not args.no_grab,
                    make_uhid=lambda spec: Uhid(spec, args.verbose),
                    persist=lambda updates: write_config(updates, CONFIG))
    shown = {"virtual": lambda r: EMULATED_NAMES[r], "xbox": lambda r: f"{XBOX_NAME} ({r})",
             "real": lambda r: f"real {r} stick"}
    log(f"emulating {', '.join(shown[daemon.roles[r].mode](r) for r in ROLES if daemon.roles[r].selector is not None)}; "
        f"mapping file: {path or 'none'}")
    if daemon.roles["stick"].selector is None:
        log("no stick configured (VKB_HOTAS_DEVICE); run sudo ./install.sh, or set it in HOTAS Mapper")
    daemon.scan()
    if not daemon.attached():  # started at boot: stay, and pick the sticks up when they're plugged in
        wanted = ", ".join(f"{r}={s.selector}" for r, s in daemon.roles.items() if s.selector is not None)
        if wanted:
            log(f"no configured stick connected yet ({wanted}); waiting for it")

    def on_sig(*_):
        daemon.stop = True
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)
    daemon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
