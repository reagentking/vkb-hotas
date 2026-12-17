"""HOTAS Mapper's HTTP server (mapper/vkb-mapper.py): its guards, the mapping and layout APIs, and
its validators. Runs on 127.0.0.1 with a private mapping file; no daemon, window or browser."""
import copy
import json
import os
import random
import threading
import unittest
import urllib.error
import urllib.request

import support

_dir = support.tempfile.mkdtemp(prefix="vkb-test-mapper-")
os.environ["VKB_HOTAS_CTL"] = os.path.join(_dir, "no-daemon.sock")  # read when the module loads
os.environ["XDG_RUNTIME_DIR"] = _dir
m = support.load("vkb_mapper", "mapper/vkb-mapper.py")


def tearDownModule():
    import shutil
    shutil.rmtree(_dir, ignore_errors=True)


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        m.State.path = os.path.join(_dir, "cfg", "mapping.json")
        cls.srv, cls.url, cls.cleanup = m.start_server(0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.cleanup()

    def call(self, method, path, body=None, token=True, host=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token:
            req.add_header("X-Token", m.State.token)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_guards(self):
        self.assertEqual(self.call("GET", "/api/mapping", token=False)[0], 403)
        self.assertEqual(self.call("GET", "/api/mapping", host="evil.example:80")[0], 403)  # DNS rebinding
        self.assertEqual(self.call("GET", "/api/mapping")[0], 200)

    def test_mapping_round_trip(self):
        code, got = self.call("GET", "/api/mapping")
        mapping = got["mapping"]  # the built-in default before the first save
        mapping["profiles"]["Default"]["stick"]["buttons"]["1"] = [7, "throttle:2"]
        code, saved = self.call("PUT", "/api/mapping", mapping)
        self.assertEqual(code, 200)
        self.assertEqual(saved["mapping"]["profiles"]["Default"]["stick"]["buttons"]["1"], [7, "throttle:2"])
        self.assertTrue(self.call("GET", "/api/mapping")[1]["exists"])
        before = open(m.State.path).read()
        for bad in ({"profiles": {}}, {"profiles": {"A": {"stick": {"axes": []}}}}, b"{oops", [1]):
            code, err = self.call("PUT", "/api/mapping", bad)
            self.assertEqual(code, 400, bad)
            self.assertTrue(err["error"])
        self.assertEqual(open(m.State.path).read(), before)  # nothing written

    def test_layout(self):
        code, got = self.call("GET", "/api/layout")
        self.assertEqual(code, 200)
        self.assertEqual(got["api"], m.API_VERSION)
        lay = got["layout"]
        self.assertEqual(self.call("PUT", "/api/layout", lay)[0], 200)
        self.assertEqual(self.call("PUT", "/api/layout", {"version": 1})[0], 400)


class PageInSync(unittest.TestCase):
    def test_end_deadzone_axes(self):
        """The page draws the deadzone where the daemon applies it."""
        import re
        page = open(m.PAGE).read()
        js = re.search(r"const END_DZ = (\{.*?\});", page)[1]
        self.assertEqual(json.loads(re.sub(r"(\w+):", r'"\1":', js)),
                         {r: list(a) for r, a in support.vkb_common.END_DEADZONE_AXES.items()})


class Validators(unittest.TestCase):
    def fuzz(self, fn, base, n=3000):
        """Any JSON gives a clean value or a ValueError/TypeError (both become a 400)."""
        values = [None, 0, 1, -1, 1.5, True, "", "x", [], [1], [[1]], {}, {"a": 1}, 10 ** 30]

        def paths(o, p=()):
            yield p
            items = o.items() if isinstance(o, dict) else enumerate(o) if isinstance(o, list) else ()
            for k, val in items:
                yield from paths(val, p + (k,))
        all_paths = [p for p in paths(base) if p]
        rng = random.Random(7)
        for _ in range(n):
            x = copy.deepcopy(base)
            for _ in range(rng.randint(1, 3)):
                path = rng.choice(all_paths)
                o = x
                try:
                    for k in path[:-1]:
                        o = o[k]
                    o[path[-1]] = copy.deepcopy(rng.choice(values))
                except (KeyError, IndexError, TypeError):
                    pass
            try:
                fn(x)
            except (ValueError, TypeError):
                pass

    def test_layout_fuzz(self):
        lay = m.default_layout()
        dev = lay["devices"]["stick"]
        dev["names"] = {"1": "Trigger"}
        dev["hats"] = [{"id": "h1", "buttons": {"up": 5, "down": 6, "left": 7, "right": 8, "push": 9}}]
        self.fuzz(m.normalize_layout, lay)

    def test_reference_fuzz(self):
        ref = {"version": 1, "id": "u-test", "name": "Test", "source": "me", "verified": True,
               "stick": {"buttons": {"1": "Fire"}, "hat": {"up": "Look"}, "axes": {"X": "Roll"}},
               "throttle": {"axes": {"Z": "Throttle"}}}
        self.fuzz(lambda g: m.normalize_reference(g, strict=True), ref)
        self.fuzz(m.normalize_reference, ref)


if __name__ == "__main__":
    unittest.main()
