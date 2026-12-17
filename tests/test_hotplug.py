"""Sticks coming and going while games run: unplug/replug, a USB hub reset, suspend/resume, and
sticks that aren't VKBs. The virtual devices must stay put throughout, because a running game keeps
the hidraw node it opened and never sees a new one.

What a resume looks like to the daemon depends on the USB controller: either the sticks stay
(USB persist; at most a burst of events or a SYN_DROPPED) or they're re-enumerated like a replug,
often both at once. Both are simulated here; the real hardware check is in tests/README.md."""
import unittest

import support
from support import E, ev


def steps(d, n=3):
    for _ in range(n):
        d.step(max_timeout=0)


class Replug(unittest.TestCase):
    def setUp(self):
        self.hider = support.Hider()
        self.d, (self.r, self.l) = support.make_daemon(hider=self.hider)
        self.d.scan(force=True)
        self.uhids = {k: role.uhid for k, role in self.d.roles.items()}

    def assertDevicesKept(self):
        for k, role in self.d.roles.items():
            self.assertIs(role.uhid, self.uhids[k], f"{k}'s virtual device was replaced")

    def test_unplug_one(self):
        self.r.unplug()
        steps(self.d)
        self.assertIsNone(self.d.roles["stick"].dev)
        self.assertDevicesKept()
        # still hidden by identity, so the stick is hidden the moment it reappears
        self.assertIn(("231d", "3200", None), self.hider.last[1])
        self.r.replug()
        self.d.scan()  # the /dev listing changed
        self.assertIs(self.d.roles["stick"].dev, self.r)
        self.assertTrue(self.r.grabbed)
        self.assertDevicesKept()

    def test_neutral_while_unplugged(self):
        self.r.press(1)
        steps(self.d)
        self.assertEqual(self.d.roles["stick"].uhid.last[0] & 1, 1)
        self.r.unplug()
        steps(self.d)
        self.assertEqual(self.d.roles["stick"].uhid.last[0] & 1, 0)  # no button stuck down in game

    def test_both_at_once(self):
        """A USB hub reset or a resume that re-enumerates everything."""
        self.r.unplug()
        self.l.unplug()
        steps(self.d)
        self.assertEqual(self.d.attached(), [])
        self.r.replug()
        self.l.replug()
        self.d.scan()
        steps(self.d)
        self.assertIs(self.d.roles["stick"].dev, self.r)
        self.assertIs(self.d.roles["throttle"].dev, self.l)
        self.assertDevicesKept()

    def test_back_in_the_other_order(self):
        self.r.unplug()
        self.l.unplug()
        steps(self.d)
        self.l.replug()
        self.d.scan()
        self.assertIsNone(self.d.roles["stick"].dev)  # the left stick never takes the right one's role
        self.assertIs(self.d.roles["throttle"].dev, self.l)
        self.r.replug()
        self.d.scan()
        self.assertIs(self.d.roles["stick"].dev, self.r)

    def test_resume_without_replug(self):
        """USB persist: same devices, but the buffer overflowed while the system woke up."""
        self.r.press(4)
        steps(self.d)
        self.r.overflow(ev(E.EV_KEY, sorted(self.r.keys)[3], 0))  # the release was lost
        steps(self.d)
        self.assertEqual(self.d.roles["stick"].uhid.last[0] & (1 << 3), 0)
        self.assertDevicesKept()

    def test_modes_survive_replug(self):
        self.d.set_mode("throttle", "real")
        self.l.unplug()
        steps(self.d)
        self.l.replug()
        self.d.scan()
        self.assertFalse(self.l.grabbed)  # still the real stick for games
        self.assertIsNone(self.d.roles["throttle"].uhid)

    def test_twins_by_port(self):
        """Two sticks with the same VID:PID tell apart by port, also after a replug."""
        a, b = support.Stick(0, 0x3200, "R"), support.Stick(1, 0x3200, "L")
        d, _ = support.make_daemon({"stick": "231d:3200@usb-sim-1", "throttle": "231d:3200@usb-sim-0"}, devs=[a, b])
        d.scan(force=True)
        self.assertIs(d.roles["stick"].dev, b)
        b.unplug()
        steps(d)
        b.replug()
        d.scan()
        self.assertIs(d.roles["stick"].dev, b)
        self.assertIs(d.roles["throttle"].dev, a)


class NonVkb(unittest.TestCase):
    """The simulated non-VKB layouts through the whole daemon (no real hardware tested yet)."""

    def test_models(self):
        for model in ("extreme3d", "multihat"):
            with self.subTest(model=model):
                s = support.Stick(0, 0x3200, "R", model=model)
                sel = "046d:c215" if model == "extreme3d" else "1209:0001"
                d, _ = support.make_daemon({"stick": sel, "throttle": ""}, devs=[s])
                d.scan(force=True)
                self.assertIs(d.roles["stick"].dev, s)
                # the built-in default fitted itself: the throttle is on ABS_THROTTLE
                self.assertEqual(d.roles["stick"].mapper.profile["axes"]["SLIDER"]["src"], "ABS_THROTTLE")
                s.inject(ev(E.EV_ABS, E.ABS_THROTTLE, dict(s.axes)[E.ABS_THROTTLE].max), ev(E.EV_SYN, E.SYN_REPORT, 0))
                steps(d)
                self.assertEqual(d.roles["stick"].uhid.last[-1], 255)  # Slider byte at full
                s.unplug()
                steps(d)
                s.replug()
                d.scan()
                self.assertIs(d.roles["stick"].dev, s)


if __name__ == "__main__":
    unittest.main()
