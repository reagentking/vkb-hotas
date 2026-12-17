"""The daemon's event loop (service/vkb-hotas.py Daemon) with simulated sticks: attaching, modes,
device selection, commands, the mapping file, and staying up through errors."""
import json
import os
import time
import unittest

import support
from support import E, ev

v = support.daemon_mod


def steps(d, n=3):
    for _ in range(n):
        d.step(max_timeout=0)


class Basics(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.hider = support.Hider()
        self.saved = {}
        self.d, (self.r, self.l) = support.make_daemon(hider=self.hider, persist=self.saved.update,
                                                       logger=lambda *a: self.logs.append(" ".join(map(str, a))))
        self.d.scan(force=True)

    def test_attach(self):
        st, th = self.d.roles["stick"], self.d.roles["throttle"]
        self.assertIs(st.dev, self.r)
        self.assertIs(th.dev, self.l)
        self.assertTrue(self.r.grabbed and self.l.grabbed)
        self.assertEqual(st.uhid.spec["pid"], 0xB10A)
        self.assertEqual(th.uhid.spec["pid"], 0xB687)
        self.assertEqual(self.hider.last[1], (("231d", "3200", None), ("231d", "3201", None)))
        hello = self.d.hello()
        self.assertEqual(hello["roles"]["stick"]["device"]["buttons"], 79)
        self.assertEqual([x["role"] for x in hello["devices"]], ["stick", "throttle"])
        json.dumps(hello)  # what goes over the socket

    def test_reports_follow_the_stick(self):
        steps(self.d)
        first = self.d.roles["stick"].uhid.last
        self.r.press(1)
        steps(self.d)
        self.assertNotEqual(self.d.roles["stick"].uhid.last, first)
        self.assertEqual(self.d.roles["stick"].uhid.last[0] & 1, 1)

    def test_slider_held_while_a_throttle_is_selected(self):
        self.assertEqual(self.d.roles["stick"].mapper.held, {"SLIDER": "centre"})
        self.d.select("throttle", None)
        self.assertEqual(self.d.roles["stick"].mapper.held, {})
        self.assertIsNone(self.d.roles["throttle"].uhid)
        self.assertEqual(self.saved["VKB_HOTAS_THROTTLE"], "")

    def test_modes(self):
        st = self.d.roles["stick"]
        self.d.set_mode("stick", "real")
        self.assertFalse(self.r.grabbed)
        self.assertIsNone(st.uhid)
        self.assertEqual(self.hider.last[1], (("231d", "3201", None),))  # no longer hidden
        self.assertEqual(self.saved["VKB_HOTAS_EXPOSE"], "stick")
        self.d.set_mode("stick", "xbox")
        self.assertTrue(self.r.grabbed)
        self.assertIsNotNone(self.d.pad)
        self.d.set_mode("all", "virtual")
        self.assertIsNotNone(st.uhid)
        self.assertIsNone(self.d.pad)

    def test_swap(self):
        self.d.select("stick", "231d:3201")
        steps(self.d)
        self.assertIs(self.d.roles["stick"].dev, self.l)
        self.assertIs(self.d.roles["throttle"].dev, self.r)
        self.assertEqual(self.saved["VKB_HOTAS_DEVICE"], "231d:3201")
        self.assertEqual(self.saved["VKB_HOTAS_THROTTLE"], "231d:3200")

    def test_bad_commands_get_an_error_not_a_crash(self):
        ctl = self.d.ctl
        bad = [{"cmd": "mode", "role": ["x"], "mode": "real"}, {"cmd": "pulse", "role": ["x"], "button": 1},
               {"cmd": "pulse", "role": {}, "button": 1}, {"cmd": "select", "role": "stick", "device": {}},
               {"cmd": "select", "role": "stick", "device": None}, {"cmd": "mode", "role": "nope", "mode": "real"},
               {"cmd": "mode", "role": "stick", "mode": ["real"]}, {"cmd": "select", "role": "stick", "device": "dead:beef"},
               {"cmd": ["hello"]}, {"cmd": "pulse", "role": "xbox", "button": ["A"]}]
        for cmd in bad:
            ctl.sent.clear()
            self.d.command(cmd, 0)
            for r in ctl.results():
                self.assertFalse(r["ok"], cmd)
        self.assertEqual(self.d.roles["stick"].mode, "virtual")

    def test_unexpected_errors_are_logged_and_survived(self):
        def boom(*a):
            raise RuntimeError("bug")
        self.d.set_mode = boom
        self.d.command({"cmd": "mode", "role": "stick", "mode": "real"}, 0)
        self.assertEqual(self.d.ctl.results()[-1]["error"], "bug")
        self.assertTrue(any("Traceback" in line for line in self.logs))

    def test_fuse(self):
        self.d.FUSE = (3, 10.0)
        for _ in range(3):
            try:
                raise OSError(5, "EIO")
            except OSError:
                self.d._trouble("x")
        with self.assertRaises(OSError):
            try:
                raise OSError(5, "EIO")
            except OSError:
                self.d._trouble("x")


class VirtualDeviceFailures(unittest.TestCase):
    def test_uhid_unavailable_then_back(self):
        ok = {"v": False}

        def make(spec):
            if not ok["v"]:
                raise OSError(2, "No such file or directory: '/dev/uhid'")
            return support.fake.FakeUhid(spec)
        logs = []
        d, (r, _) = support.make_daemon(make_uhid=make, logger=lambda *a: logs.append(" ".join(map(str, a))))
        d.scan(force=True)
        self.assertIs(d.roles["stick"].dev, r)  # attached anyway
        self.assertIsNone(d.roles["stick"].uhid)
        d._retry_uhid()
        self.assertEqual(sum("could not create" in x for x in logs), 2)  # once per role, not per retry
        ok["v"] = True
        d._retry_uhid()
        self.assertIsNotNone(d.roles["stick"].uhid)
        self.assertIsNotNone(d.roles["throttle"].uhid)

    def test_send_failure_recreates_the_device(self):
        d, (r, _) = support.make_daemon()
        d.scan(force=True)
        old = d.roles["stick"].uhid

        def broken(report):
            raise OSError(5, "Input/output error")
        old.send = broken
        r.press(2)
        steps(d, 1)
        self.assertIsNone(d.roles["stick"].uhid)
        d._retry_uhid()
        self.assertIsNotNone(d.roles["stick"].uhid)
        self.assertIsNot(d.roles["stick"].uhid, old)

    def test_attach_failure_is_retried(self):
        d, (r, _) = support.make_daemon()
        real_caps = r.capabilities
        r.capabilities = lambda absinfo=False: (_ for _ in ()).throw(OSError(19, "No such device"))
        d.scan(force=True)
        self.assertIsNone(d.roles["stick"].dev)
        self.assertIsNotNone(d.roles["throttle"].dev)
        r.capabilities = real_caps
        d.scan()  # no /dev change, but the failure asked for another look
        self.assertIs(d.roles["stick"].dev, r)

    def test_read_error_detaches_and_reattaches(self):
        d, (r, _) = support.make_daemon()
        d.scan(force=True)

        def eio():
            raise OSError(5, "Input/output error")
        r.read = eio
        r.inject(ev(E.EV_SYN, E.SYN_REPORT, 0))
        steps(d, 1)
        self.assertIsNone(d.roles["stick"].dev)
        self.assertIsNotNone(d.roles["stick"].uhid)  # games keep their device
        del r.read
        d.scan()
        self.assertIs(d.roles["stick"].dev, r)


class MappingFile(unittest.TestCase):
    def setUp(self):
        self.dir = support.tmpdir(self)
        self.path = os.path.join(self.dir, "mapping.json")
        self.d, _ = support.make_daemon(watcher=v.MappingWatcher(self.path, os.getuid()))
        self.d.scan(force=True)

    def poll(self):
        self.d.watcher.sig = False  # mtime granularity: force a re-read
        self.d.poll_mapping()

    def test_apply_and_resize(self):
        old = self.d.roles["stick"].uhid
        support.write_mapping(self.path, {"stick": {"button_count": 32}})
        self.poll()
        self.assertEqual(self.d.profile_name, "Test")
        self.assertEqual(self.d.roles["stick"].uhid.spec["buttons"], 32)
        self.assertIsNot(self.d.roles["stick"].uhid, old)  # new descriptor: new device

    def test_broken_file_keeps_the_last_good_profile(self):
        support.write_mapping(self.path, {"stick": {"buttons": {"1": [9]}}})
        self.poll()
        for text in ('{"profiles": {"A": {"stick": {"axes": []}}}}', "{oops", "[]"):
            with open(self.path, "w") as f:
                f.write(text)
            self.poll()
            self.assertEqual(self.d.profile_name, "Test")
            self.assertEqual(self.d.roles["stick"].mapper.profile["buttons"]["1"], [9])
            self.assertFalse(self.d.ctl.sent[-1]["ok"])

    def test_removed_file_falls_back_to_the_default(self):
        support.write_mapping(self.path, {"stick": {}})
        self.poll()
        os.unlink(self.path)
        self.poll()
        self.assertEqual(self.d.profile_name, "built-in default")


class ControlSocket(unittest.TestCase):
    """The real ControlServer and run() loop, with a client on a unix socket."""

    def test_round_trip(self):
        import socket
        import threading
        path = os.path.join(support.tmpdir(self), "ctl.sock")
        v.ControlServer.PATH = path
        try:
            ctl = v.ControlServer(os.getuid())
        finally:
            v.ControlServer.PATH = "/run/vkb-hotas/ctl.sock"
        ctl.PATH = path
        d, _ = support.make_daemon(ctl=ctl)
        d.scan(force=True)
        t = threading.Thread(target=d.run)
        t.start()
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(5)
                s.connect(path)
                f = s.makefile("rb")
                self.assertEqual(json.loads(f.readline())["t"], "hello")
                s.sendall(b'{"cmd":"mode","role":["x"]}\nnot json\n{"cmd":"mode","role":"stick","mode":"real"}\n')
                results = []
                deadline = time.monotonic() + 5
                while len(results) < 2 and time.monotonic() < deadline:
                    m = json.loads(f.readline())
                    if m["t"] == "result":
                        results.append(m)
                self.assertEqual([r["ok"] for r in results], [False, True])
            self.assertTrue(t.is_alive())
        finally:
            d.stop = True
            t.join(5)
        self.assertFalse(os.path.exists(path))  # shutdown removed the socket


if __name__ == "__main__":
    unittest.main()
