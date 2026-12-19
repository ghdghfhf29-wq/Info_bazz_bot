import json
import tempfile
import unittest
import urllib.request
import urllib.error
import threading
import io
import zipfile
from pathlib import Path
from tenderbot.demo import DemoServer


class DemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = DemoServer(("127.0.0.1", 0), cls.tmp.name)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:" + str(cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.read()

    def post(self, path, data, token):
        req = urllib.request.Request(self.base + "/api/" + path, json.dumps(data).encode(),
             {"Content-Type": "application/json", "X-Demo-Token": token}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_full_flow(self):
        state = json.loads(self.get("/api/state"))
        self.assertEqual(len(state["tenders"]), 6)
        for action in ("work", "review", "price", "approve", "prepare", "ready"):
            self.post("action", {"id": 1, "action": action}, state["token"])
        with zipfile.ZipFile(io.BytesIO(self.get("/api/package/1"))) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("inventory.json", z.namelist())
            self.assertTrue(any(n.endswith(".xlsx") for n in z.namelist()))
        self.post("update", {"id": 1}, state["token"])
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/api/package/1")
        self.post("reset", {}, state["token"])

    def test_token_required(self):
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.post("reset", {}, "invalid")
        self.assertEqual(err.exception.code, 403)

    def test_static(self):
        self.assertIn("Центр закупок", self.get("/app.js").decode())
        self.assertIn(b"style.css", self.get("/"))


if __name__ == "__main__":
    unittest.main()
