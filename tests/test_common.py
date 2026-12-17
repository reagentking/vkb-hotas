"""The shared model: config file, selectors, mapping schema (common/vkb_common.py)."""
import copy
import json
import os
import random
import unittest

import support  # noqa: F401  (sets sys.path)
import vkb_common as c


class Config(unittest.TestCase):
    def test_round_trip_keeps_other_lines(self):
        path = os.path.join(support.tmpdir(self), "vkb-hotas")
        with open(path, "w") as f:
            f.write('# a comment\nVKB_HOTAS_DEVICE="231d:3200"\n#VKB_HOTAS_ARGS="--verbose"\nOTHER=1\n')
        c.write_config({"VKB_HOTAS_DEVICE": "231d:3201", "VKB_HOTAS_THROTTLE": ""}, path)
        with open(path) as f:
            text = f.read()
        self.assertIn("# a comment\n", text)
        self.assertIn('#VKB_HOTAS_ARGS="--verbose"\n', text)  # a commented-out example stays commented out
        self.assertEqual(c.read_config(path)["VKB_HOTAS_DEVICE"], "231d:3201")
        self.assertEqual(c.read_config(path)["VKB_HOTAS_THROTTLE"], "")
        self.assertNotIn("VKB_HOTAS_ARGS", c.read_config(path))

    def test_refuses_odd_characters(self):
        path = os.path.join(support.tmpdir(self), "vkb-hotas")
        for v in ('x"; rm -rf /', "a\nb", "$(id)", "a#b"):
            with self.assertRaises(ValueError):
                c.write_config({"VKB_HOTAS_DEVICE": v}, path)
        self.assertFalse(os.path.exists(path))

    def test_modes(self):
        self.assertEqual(c.role_modes({"VKB_HOTAS_EXPOSE": "throttle", "VKB_HOTAS_XBOX": "stick throttle"}),
                         {"stick": "xbox", "throttle": "real"})  # EXPOSE wins
        for modes in ({"stick": "virtual", "throttle": "virtual"}, {"stick": "xbox", "throttle": "real"},
                      {"stick": "real", "throttle": "xbox"}):
            self.assertEqual(c.role_modes(c.mode_config(modes)), modes)


class Selectors(unittest.TestCase):
    def test_syntax(self):
        for good in ("231d:3200", "044f:b10a", "231d:3200@usb-0000:18:00.3-2.1"):
            self.assertTrue(c.SELECTOR.match(good), good)
        for bad in ("", "231d", "231D:3200", "231d:3200@", "231d:3200@a b", "/dev/input/event3", "231d:3200\n"):
            self.assertFalse(c.SELECTOR.match(bad), bad)

    def test_port_only_when_needed(self):
        a = support.Stick(0, 0x3200, "R")
        b = support.Stick(1, 0x3200, "L")  # same VID:PID
        other = support.Stick(2, 0x3201, "L")
        self.assertEqual(c.selector_for(other, [a, other]), "231d:3201")
        self.assertEqual(c.selector_for(a, [a, b]), "231d:3200@usb-sim-0")
        self.assertTrue(c.matches("231d:3200@usb-sim-1", b))
        self.assertFalse(c.matches("231d:3200@usb-sim-1", a))


class Profiles(unittest.TestCase):
    def test_default_is_valid_and_stable(self):
        p = c.default_profile()
        self.assertEqual(c.normalize_profile(p), p)
        self.assertEqual(c.normalize_profile(json.loads(json.dumps(p))), p)

    def test_fitting_to_a_stick_without_z(self):
        p = c.default_profile({"stick": {"ABS_X", "ABS_Y", "ABS_RUDDER", "ABS_THROTTLE"}})
        self.assertEqual(p["stick"]["axes"]["RZ"]["src"], "ABS_RUDDER")
        self.assertEqual(p["stick"]["axes"]["SLIDER"]["src"], "ABS_THROTTLE")
        p = c.default_profile({"stick": {"ABS_X", "ABS_Y"}})
        self.assertIsNone(p["stick"]["axes"]["SLIDER"]["src"])

    def test_version_1_becomes_the_stick_section(self):
        p = c.normalize_profile({"button_count": 32, "buttons": {"1": [5]}})
        self.assertEqual(p["stick"]["button_count"], 32)
        self.assertEqual(p["stick"]["buttons"]["1"], [5])
        self.assertEqual(p["throttle"], c.default_role_profile("throttle"))

    def test_sources(self):
        p = c.normalize_profile({"stick": {"buttons": {"1": [3, "stick:3", "throttle:5", "hat2:up", "throttle:hat:left"]}},
                                 "throttle": {"axes": {"Z": {"src": "throttle:ABS_Y"}}}})
        self.assertEqual(p["stick"]["buttons"]["1"], [3, "throttle:5", "hat2:up", "throttle:hat:left"])
        self.assertEqual(p["throttle"]["axes"]["Z"]["src"], "ABS_Y")  # own-role prefix stripped
        self.assertEqual(c.split_source("stick", "throttle:5"), ("throttle", 5))
        self.assertEqual(c.split_source("throttle", "stick:hat:up"), ("stick", "hat:up"))

    def test_rejects(self):
        bad = [
            {"stick": {"button_count": 20}},
            {"stick": {"button_count": 16.0}},
            {"stick": {"button_count": True}},
            {"stick": {"buttons": {"17": [1]}}},
            {"stick": {"buttons": {"1": [0]}}},
            {"stick": {"buttons": {"1": [True]}}},
            {"stick": {"buttons": {"1": ["hat5:up"]}}},
            {"stick": {"axes": {"Z": {"src": "ABS_Z"}}}},  # the T.16000M has no Z
            {"stick": {"axes": {"X": {"deadzone": 51}}}},
            {"stick": {"axes": []}},
            {"stick": {"stages": [{"first": 1, "second": 1}]}},
            {"stick": {"slider_with_throttle": "max"}},
            {"stick": {}, "xbox": {"axes": {"LT": {"half": "middle"}}}},
            {"stick": {}, "reference": "../etc"},
        ]
        for p in bad:
            with self.assertRaises(ValueError, msg=p):
                c.normalize_profile(p)

    def test_mapping(self):
        m = c.normalize_mapping({"active": "nope", "profiles": {"A": {}, "B": {}}})
        self.assertEqual(m["active"], "A")
        self.assertEqual(c.normalize_mapping({"active": ["B"], "profiles": {"A": {}, "B": {}}})["active"], "A")
        for bad in (None, [], {"profiles": {}}, {"profiles": {"": {}}}, {"profiles": {f"p{i}": {} for i in range(65)}}):
            with self.assertRaises(ValueError):
                c.normalize_mapping(bad)

    def test_fuzz_only_value_errors(self):
        """Any JSON at all gives a clean profile or a ValueError: the daemon treats anything else as a
        crash, and a hand-edited mapping.json once had "axes": [] (AttributeError)."""
        base = c.default_profile()
        base["stick"]["stages"] = [{"first": 1, "second": 2, "delay": 0}]
        base["stick"]["labels"] = {"1": "Fire"}
        values = [None, 0, 1, -1, 16.0, True, "", "x", "ABS_X", "hat:up", "throttle:3", [], [1], [[1]], [{}],
                  {}, {"a": 1}, {"1": [1]}, 10 ** 30, 1.5]

        def paths(o, p=()):
            yield p
            items = o.items() if isinstance(o, dict) else enumerate(o) if isinstance(o, list) else ()
            for k, v in items:
                yield from paths(v, p + (k,))
        all_paths = [p for p in paths(base) if p]
        rng = random.Random(4)
        for _ in range(4000):
            p = copy.deepcopy(base)
            for _ in range(rng.randint(1, 3)):
                path = rng.choice(all_paths)
                o = p
                try:
                    for k in path[:-1]:
                        o = o[k]
                    o[path[-1]] = copy.deepcopy(rng.choice(values))
                except (KeyError, IndexError, TypeError):
                    pass
            for m in ({"profiles": {"P": p}}, {"profiles": {"P": p}, "active": rng.choice(values)}):
                try:
                    c.normalize_mapping(m)
                except ValueError:
                    pass

    def test_load_mapping_file(self):
        d = support.tmpdir(self)
        path = os.path.join(d, "mapping.json")
        support.write_mapping(path, {"stick": {"buttons": {"1": [2]}}})
        self.assertEqual(c.load_mapping(path)["profiles"]["Test"]["stick"]["buttons"]["1"], [2])
        os.symlink(path, os.path.join(d, "link.json"))
        with self.assertRaises(OSError):  # never follows a symlink (the daemon reads it as root)
            c.load_mapping(os.path.join(d, "link.json"))
        if os.getuid() != 0:  # root-owned files are always accepted
            with self.assertRaises(ValueError):
                c.load_mapping(path, owner_uid=os.getuid() + 12345)
        with open(path, "w") as f:
            f.write("{nope")
        with self.assertRaises(ValueError):
            c.load_mapping(path)


if __name__ == "__main__":
    unittest.main()
