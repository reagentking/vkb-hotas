"""Hiding real sticks (Hider: runtime udev rule, chmod, restoring modes) and HiderWorker, which
keeps udevadm out of the event loop. Files stand in for /dev nodes; udevadm isn't run."""
import json
import os
import threading
import time
import unittest
from unittest import mock

import support

v = support.daemon_mod


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.dir = support.tmpdir(self)
        self.udev_calls = []
        saved = (v.Hider.RULES, v.Hider.STATE, v.Hider._udev)
        v.Hider.RULES = os.path.join(self.dir, "rules.d", "72-vkb-hotas-hide.rules")
        v.Hider.STATE = os.path.join(self.dir, "run", "hidden.json")
        v.Hider._udev = staticmethod(lambda paths: self.udev_calls.append(sorted(paths)))

        def restore():
            v.Hider.RULES, v.Hider.STATE, v.Hider._udev = saved
        self.addCleanup(restore)

    def node(self, name, mode=0o660):
        path = os.path.join(self.dir, name)
        with open(path, "w"):
            pass
        os.chmod(path, mode)
        return path

    def mode(self, path):
        return os.stat(path).st_mode & 0o777


class HiderTest(Sandbox):
    def test_hide_and_restore(self):
        ev, hr = self.node("event7", 0o660), self.node("hidraw3", 0o664)
        h = v.Hider()
        h.apply({ev: "/sys/a/event7", hr: "/sys/a/hidraw3"}, [("231d", "3200", None)])
        self.assertEqual(self.mode(ev), 0o600)
        self.assertEqual(self.mode(hr), 0o600)
        rules = open(v.Hider.RULES).read()
        self.assertIn('ATTRS{idVendor}=="231d", ATTRS{idProduct}=="3200", TAG-="uaccess", MODE="0600"', rules)
        self.assertIn('KERNEL=="event7", TAG-="uaccess"', rules)
        self.assertEqual(json.load(open(v.Hider.STATE))[ev]["mode"], 0o660)
        h.apply({}, [])
        self.assertEqual(self.mode(ev), 0o660)
        self.assertEqual(self.mode(hr), 0o664)
        self.assertFalse(os.path.exists(v.Hider.RULES))
        self.assertFalse(os.path.exists(v.Hider.STATE))

    def test_port_identity(self):
        self.assertEqual(v.Hider.identity("231d:3200@usb-0000:18:00.3-2.1"),
                         ("231d", "3200", "pci-0000:18:00.3-usb-0:2.1:*"))
        self.assertIsNone(v.Hider.identity("231d:3200@usb-sim-0"))  # a port udev names differently
        self.assertIsNone(v.Hider.identity("nonsense"))
        h = v.Hider()
        h.apply({}, [("231d", "3200", "pci-0000:18:00.3-usb-0:2.1:*")])
        rules = open(v.Hider.RULES).read()
        self.assertIn('IMPORT{builtin}="path_id"', rules)
        self.assertIn('ENV{ID_PATH}=="pci-0000:18:00.3-usb-0:2.1:*", TAG-="uaccess"', rules)

    def test_cleanup_after_a_crash(self):
        ev = self.node("event7", 0o660)
        v.Hider().apply({ev: "/sys/a/event7"}, [])  # then "crash": no apply({})
        self.assertEqual(self.mode(ev), 0o600)
        with mock.patch.object(v.subprocess, "run") as run:  # udevadm reload, trigger, settle
            v.Hider.cleanup()
        self.assertEqual(run.call_count, 3)
        self.assertEqual(self.mode(ev), 0o660)
        self.assertFalse(os.path.exists(v.Hider.RULES))

    def test_blocked_mode_is_not_restored(self):
        ev = self.node("event7", 0o600)  # left blocked by an older version
        h = v.Hider()
        h.apply({ev: "/sys/a/event7"}, [])
        h.apply({}, [])
        self.assertEqual(self.mode(ev), 0o660)


class Worker(Sandbox):
    def test_apply_does_not_wait_for_udev(self):
        gate = threading.Event()
        v.Hider._udev = staticmethod(lambda paths: gate.wait(5))  # a slow `udevadm settle`
        w = v.HiderWorker(v.Hider(), logger=lambda *a: None)
        ev = self.node("event7")
        t0 = time.monotonic()
        w.apply({ev: "/sys/a/event7"}, [("231d", "3200", None)])
        self.assertLess(time.monotonic() - t0, 0.1)  # the event loop carries on
        gate.set()
        self.assertTrue(w.wait_idle(5))
        self.assertEqual(self.mode(ev), 0o600)
        w.close()
        self.assertEqual(self.mode(ev), 0o660)  # close() un-hides before the process exits

    def test_bursts_collapse(self):
        gate = threading.Event()
        rounds = []
        v.Hider._udev = staticmethod(lambda paths: (rounds.append(1), gate.wait(5)))
        hider = v.Hider()
        w = v.HiderWorker(hider, logger=lambda *a: None)
        nodes = [self.node(f"event{i}") for i in range(5)]
        for i, n in enumerate(nodes):  # e.g. a hub reset: both sticks' nodes come back one by one
            w.apply({n: f"/sys/{i}"}, [])
        gate.set()
        self.assertTrue(w.wait_idle(5))
        self.assertLessEqual(len(rounds), 2)
        self.assertEqual(set(hider.hidden), {nodes[-1]})  # the newest state won
        w.close()

    def test_errors_do_not_kill_the_thread(self):
        logs = []
        hider = v.Hider()
        calls = {"n": 0}
        real = hider.apply

        def flaky(nodes, ids=()):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(28, "No space left on device")
            real(nodes, ids)
        hider.apply = flaky
        w = v.HiderWorker(hider, logger=lambda *a: logs.append(" ".join(map(str, a))))
        ev = self.node("event7")
        w.apply({ev: "/sys/a"}, [])
        self.assertTrue(w.wait_idle(5))
        w.apply({ev: "/sys/a"}, [])
        self.assertTrue(w.wait_idle(5))
        self.assertEqual(self.mode(ev), 0o600)
        self.assertTrue(any("No space left" in line for line in logs))
        w.close()

    def test_daemon_uses_it(self):
        w = v.HiderWorker(v.Hider(), logger=lambda *a: None)
        d, _ = support.make_daemon(hider=w)
        d.scan(force=True)
        self.assertTrue(w.wait_idle(5))
        self.assertIn("3201", open(v.Hider.RULES).read())
        d.shutdown()
        self.assertFalse(os.path.exists(v.Hider.RULES))


if __name__ == "__main__":
    unittest.main()
