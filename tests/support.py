"""Shared helpers for the tests: the hyphenated scripts loaded as modules, and fakes.

Everything runs without root, a stick or a display: the daemon's real Daemon class is driven with
dev/fake-daemon.py's simulated sticks (FakeStick, FakeSource, FakeUhid, FakePad)."""
import importlib.util
import json
import os
import sys
import tempfile

sys.dont_write_bytecode = True  # never leave __pycache__ in the source tree (run with python3 -B too)

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "common"))

import vkb_common  # noqa: E402,F401


def load(name, rel):
    """Import a script whose file name isn't a module name (vkb-hotas.py, fake-daemon.py)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fake = load("fake_daemon", "dev/fake-daemon.py")
daemon_mod = fake.v  # service/vkb-hotas.py, as loaded by the fake daemon
E = fake.E
ev = fake.ev


class Ctl:
    """Stands in for ControlServer: keeps every message instead of writing to sockets."""

    def __init__(self):
        self.clients = {0: None}
        self.quiet = set()
        self.sent = []

    def send(self, msg, fd=None, to=None):
        self.sent.append(msg)

    def watchers(self):
        return []

    def fds(self):
        return []

    def results(self):
        return [m for m in self.sent if m.get("t") == "result"]

    def close(self):
        pass


class Hider:
    """Records what the daemon asks to hide (the real one writes udev rules as root)."""

    def __init__(self):
        self.calls = []

    def apply(self, nodes, ids=()):
        self.calls.append((dict(nodes), tuple(sorted(ids))))

    @property
    def last(self):
        return self.calls[-1] if self.calls else ({}, ())


class Stick(fake.FakeStick):
    """A FakeStick that can be unplugged the way the kernel does it: its fd hangs up (POLLHUP),
    and a replugged stick is a new device with a new fd, as after a USB reset or a resume."""

    def unplug(self):
        self.plugged = False
        os.close(self._w)  # the reader now gets POLLHUP

    def replug(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd, self._w = os.pipe()
        os.set_blocking(self.fd, False)
        os.set_blocking(self._w, False)
        self.queue, self.down, self.values = [], set(), {}
        self.plugged = True
        self.grabbed = False

    def press(self, n, on=True):
        self.inject(ev(E.EV_KEY, sorted(self.keys)[n - 1], 1 if on else 0), ev(E.EV_SYN, E.SYN_REPORT, 0))


def sticks(models=("vkb", "vkb")):
    """Simulated right (231d:3200) and left (231d:3201) Omni Throttles, or other MODELS."""
    out = []
    for i, m in enumerate(models):
        out.append(Stick(i, 0x3200 + i, "RL"[i], model=m))
    return out


def make_daemon(sel=None, modes=None, devs=None, **kw):
    devs = devs if devs is not None else sticks()
    sel = sel if sel is not None else {"stick": "231d:3200", "throttle": "231d:3201"}
    kw.setdefault("make_uhid", fake.FakeUhid)
    kw.setdefault("make_pad", fake.FakePad)
    kw.setdefault("logger", lambda *a: None)
    d = daemon_mod.Daemon(sel, modes or {}, ctl=kw.pop("ctl", None) or Ctl(), source=fake.FakeSource(devs), **kw)
    return d, devs


def tmpdir(test):
    """A temporary directory removed after the test."""
    t = tempfile.TemporaryDirectory(prefix="vkb-test-")
    test.addCleanup(t.cleanup)
    return t.name


def write_mapping(path, profile, name="Test"):
    with open(path, "w") as f:
        json.dump({"version": 2, "active": name, "profiles": {name: profile}}, f)
