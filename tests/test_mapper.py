"""Real sticks' state -> emulated device reports (Mapper, PhysState, the HID packers)."""
import time
import unittest

import support
from support import E, ev
import vkb_common as c

v = support.daemon_mod


def phys(stick):
    return v.PhysState(stick)


def mapper(role, profile):
    m = v.Mapper(role)
    m.apply(c.normalize_profile(profile)[role])
    return m


class Packing(unittest.TestCase):
    def test_report_sizes(self):
        a = {"X": 1, "Y": 2, "RZ": 3, "SLIDER": 4}
        self.assertEqual(len(v.make_spec("stick", 16)["pack"](0, 8, a)), 9)
        self.assertEqual(len(v.make_spec("stick", 32)["pack"](0, 8, a)), 11)
        t = {x: 0 for x in v.TWCS_AXES}
        self.assertEqual(len(v.make_spec("throttle", 14)["pack"](0, 8, t)), 17)
        self.assertEqual(len(v.make_spec("throttle", 32)["pack"](0, 8, t)), 19)

    def test_descriptor_button_count(self):
        for role, n in (("stick", 16), ("stick", 32), ("throttle", 14), ("throttle", 32)):
            rd = v.make_spec(role, n)["rdesc"]
            self.assertIn(bytes([0x29, n]), rd)  # Usage Maximum (n)
            self.assertIn(bytes([0x95, n]), rd)  # Report Count (n)
            self.assertEqual(rd[-1], 0xC0)


class Buttons(unittest.TestCase):
    def setUp(self):
        self.r, self.l = support.sticks()
        self.pr, self.pl = phys(self.r), phys(self.l)
        self.all = {"stick": self.pr, "throttle": self.pl}

    def press(self, ps, stick, n, on=1):
        ps.feed(ev(E.EV_KEY, sorted(stick.keys)[n - 1], on))

    def test_one_to_one_default(self):
        m = mapper("stick", {})
        self.press(self.pr, self.r, 3)
        mask, hat, axes = m.output(time.monotonic(), self.all)
        self.assertEqual(mask, 1 << 2)
        self.assertEqual(hat, 8)  # centred
        self.assertEqual(set(axes), {"X", "Y", "RZ", "SLIDER"})

    def test_cross_mapping_and_hat(self):
        m = mapper("stick", {"stick": {"buttons": {"1": ["throttle:5"]}, "hat": {"up": ["throttle:hat:up"]}},
                             "throttle": {}})
        self.press(self.pl, self.l, 5)
        self.pl.feed(ev(E.EV_ABS, E.ABS_HAT0Y, -1))
        mask, hat, _ = m.output(time.monotonic(), self.all)
        self.assertEqual(mask & 1, 1)
        self.assertEqual(hat, 0)  # up
        mask, _, _ = m.output(time.monotonic(), {"stick": self.pr, "throttle": None})  # throttle stick unplugged
        self.assertEqual(mask & 1, 0)

    def test_buttons_above_the_count_are_ignored(self):
        m = mapper("stick", {"stick": {"button_count": 16}})
        self.press(self.pr, self.r, 20)
        self.assertEqual(m.output(time.monotonic(), self.all)[0], 0)

    def test_two_stage_trigger(self):
        self.pr.stages = {1: (2, 0.0)}
        m = mapper("stick", {})
        self.press(self.pr, self.r, 1)
        self.assertEqual(m.output(time.monotonic(), self.all)[0] & 0b11, 0b01)
        self.press(self.pr, self.r, 2)  # full pull: stage 1 counts as released
        self.assertEqual(m.output(time.monotonic(), self.all)[0] & 0b11, 0b10)

    def test_two_stage_delay(self):
        self.pr.stages = {1: (2, 0.05)}
        m = mapper("stick", {})
        self.press(self.pr, self.r, 1)
        now = time.monotonic()
        self.assertEqual(m.output(now, self.all)[0] & 1, 0)
        self.assertGreater(self.pr.pending(now), 0)
        self.assertEqual(m.output(now + 0.06, self.all)[0] & 1, 1)

    def test_pulse(self):
        m = mapper("stick", {})
        now = time.monotonic()
        m.pulse(7, now)
        m.pulse(99, now)  # out of range: ignored
        self.assertEqual(m.output(now, self.all)[0], 1 << 6)
        self.assertEqual(m.output(now + 1, self.all)[0], 0)

    def test_resync_after_overflow(self):
        self.press(self.pr, self.r, 4)
        self.r.down = set()  # the release was among the lost events
        self.pr.resync(self.r)
        self.assertEqual(self.pr.pressed, set())


class Axes(unittest.TestCase):
    def setUp(self):
        self.r, self.l = support.sticks()
        self.pr, self.pl = phys(self.r), phys(self.l)
        self.all = {"stick": self.pr, "throttle": self.pl}

    def axis(self, m, name):
        return m.output(time.monotonic(), self.all)[2][name]

    def test_range_and_invert(self):
        m = mapper("stick", {})
        self.pr.feed(ev(E.EV_ABS, E.ABS_X, 0))
        self.assertEqual(self.axis(m, "X"), 0)
        self.pr.feed(ev(E.EV_ABS, E.ABS_X, 4095))
        self.assertEqual(self.axis(m, "X"), 16383)
        m = mapper("stick", {"stick": {"axes": {"X": {"src": "ABS_X", "invert": True}}}})
        self.assertEqual(self.axis(m, "X"), 0)

    def test_unmapped_is_centred(self):
        m = mapper("stick", {"stick": {"axes": {"RZ": {"src": None}}}})
        self.assertEqual(self.axis(m, "RZ"), 255 // 2)

    def test_deadzone(self):
        m = mapper("stick", {"stick": {"axes": {"X": {"src": "ABS_X", "deadzone": 10}}}})
        self.pr.feed(ev(E.EV_ABS, E.ABS_X, 2048 + 150))  # ~7% off centre: inside
        self.assertEqual(self.axis(m, "X"), 16383 // 2 + 1)
        self.pr.feed(ev(E.EV_ABS, E.ABS_X, 4095))
        self.assertEqual(self.axis(m, "X"), 16383)

    def test_lever_deadzone_is_at_the_ends(self):
        """A throttle rests at one end: its deadzone makes idle and full exact, the middle stays live."""
        m = mapper("throttle", {"stick": {}, "throttle": {"axes": {"Z": {"src": "ABS_Z", "deadzone": 10}}}})
        z = dict(self.l.axes)[E.ABS_Z]
        for frac, want in ((0.0, 0), (0.08, 0), (0.5, 16383 // 2 + 1), (0.92, 16383), (1.0, 16383)):
            self.pl.feed(ev(E.EV_ABS, E.ABS_Z, round(z.max * frac)))
            self.assertAlmostEqual(m.output(time.monotonic(), self.all)[2]["Z"], want, delta=10, msg=frac)
        self.pl.feed(ev(E.EV_ABS, E.ABS_Z, round(z.max * 0.3)))  # live just past the band: no jump
        self.assertAlmostEqual(m.output(time.monotonic(), self.all)[2]["Z"], round((0.3 - 0.1) / 0.8 * 16383), delta=10)
        m = mapper("throttle", {"stick": {}, "throttle": {"axes": {"Z": {"src": "ABS_Z", "deadzone": 50}}}})
        self.assertIn(m.output(time.monotonic(), self.all)[2]["Z"], (0, 16383))  # the maximum: a switch, no crash

    def test_end_deadzone_axes(self):
        self.assertEqual(c.END_DEADZONE_AXES["stick"], ("SLIDER",))
        for role, axes in c.END_DEADZONE_AXES.items():
            self.assertLessEqual(set(axes), set(c.ROLE_AXES[role]))
        self.assertNotIn("RZ", c.END_DEADZONE_AXES["throttle"])  # the rocker is centred

    def test_slider_with_a_throttle_stick(self):
        m = mapper("stick", {})
        self.pr.feed(ev(E.EV_ABS, E.ABS_Z, 0))
        m.held = {"SLIDER": "centre"}
        self.assertEqual(self.axis(m, "SLIDER"), 127)
        m.held = {"SLIDER": "idle"}
        self.assertEqual(self.axis(m, "SLIDER"), 0)
        m.held = {}
        self.assertEqual(self.axis(m, "SLIDER"), 0)

    def test_throttle_role_defaults(self):
        m = mapper("throttle", {"stick": {}})
        self.pl.feed(ev(E.EV_ABS, E.ABS_Z, 0))
        self.pl.feed(ev(E.EV_ABS, E.ABS_RY, 0))
        out = m.output(time.monotonic(), self.all)[2]
        self.assertEqual(out["Z"], 0)            # lever -> Z
        self.assertEqual(out["Y"], 16383)        # mini-stick Y, inverted
        self.assertEqual(out["RZ"], 16383 // 2)  # twist unmapped


class OtherSticks(unittest.TestCase):
    """Non-VKB layouts (dev/fake-daemon.py MODELS): defaults fit, nothing raises."""

    def test_models(self):
        for model in support.fake.MODELS:
            with self.subTest(model=model):
                s = support.Stick(0, 0x3200, "R", model=model)
                ps = phys(s)
                prof = c.default_profile({"stick": ps.axis_names()})
                m = v.Mapper("stick")
                m.apply(prof["stick"])
                for code, ai in s.axes:
                    ps.feed(ev(E.EV_ABS, code, ai.max))
                mask, hat, axes = m.output(time.monotonic(), {"stick": ps, "throttle": None})
                self.assertEqual(axes["X"], 16383)
                if model != "vkb":
                    self.assertEqual(axes["SLIDER"], 255)  # ABS_THROTTLE stands in for ABS_Z

    def test_extra_hats(self):
        s = support.Stick(0, 0x3200, "R", model="multihat")
        ps = phys(s)
        self.assertEqual(sorted(ps.hats), [1, 2, 3, 4])
        m = mapper("stick", {"stick": {"buttons": {"1": ["hat3:left"]}}})
        ps.feed(ev(E.EV_ABS, E.ABS_HAT2X, -1))
        self.assertEqual(m.output(time.monotonic(), {"stick": ps, "throttle": None})[0] & 1, 1)
        self.assertIn("hx", ps.raw_msg())


if __name__ == "__main__":
    unittest.main()
