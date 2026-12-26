"""GUI live-probe tests with a fake attach agent (no game required)."""

import contextlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

from gtnh_save_inspector.gui import server as server_module
from gtnh_save_inspector.gui.server import GuiServer
from gtnh_save_inspector.live import attach


def fake_attach(pid, args, java=None, acknowledge=True):
    params = {}
    for part in str(args).split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            params[key] = value
    out = params.get("out")
    mode = params.get("mode")
    if not out:
        return
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if mode == "chunk":
        payload = {
            "mode": "chunk", "dim": 180, "blockX": 1, "blockZ": 1,
            "chunkX": 0, "chunkZ": 0, "isModified": True,
            "hasEntities": False, "tileEntities": 3,
        }
    elif mode == "te":
        payload = {
            "mode": "te", "dim": 180, "x": 1, "y": 2, "z": 3,
            "teClass": "BaseMetaTileEntity", "mteClass": "MTEUnknown",
            "chunkModified": True, "inventory": None, "fields": {"mProgress": 5},
        }
    else:
        payload = {
            "tick": 42,
            "machines": [
                {
                    "class": "MTEUnknown", "dim": 180, "x": 1, "y": 2, "z": 3,
                    "fields": {"mProgress": 5, "mUpdate": 1},
                }
            ],
        }
        if params.get("filter") == "#15410":
            payload["machines"][0].update({"class": "MTEEyeOfHarmony", "mID": 15410})
    with open(out, "a", encoding="utf-8") as handle:
        payload["_session"] = Path(params["stop"]).name
        handle.write(json.dumps(payload) + "\n")
        if mode in ("chunk", "te") and acknowledge:
            handle.write(json.dumps({"status": "done", "_session": payload["_session"]}) + "\n")

    if acknowledge and not mode:
        # Agent 15 consumes the per-session flag on exit.
        flag = Path(params["stop"])

        def wait_for_stop():
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if flag.exists():
                    flag.unlink(missing_ok=True)
                    return
                time.sleep(0.02)

        threading.Thread(target=wait_for_stop, daemon=True).start()


class GuiLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = contextlib.ExitStack()
        cls.addClassCleanup(stack.close)
        cls.workspace = stack.enter_context(tempfile.TemporaryDirectory(prefix="gtnh-gui-live-"))
        stack.enter_context(mock.patch.dict(os.environ, {
            "GTNH_INSPECTOR_CONFIG": os.path.join(cls.workspace, "config.json"),
        }))
        stack.enter_context(mock.patch.object(attach, "stop_flag_path",
                                              return_value=Path(cls.workspace) / "probe.stop"))
        stack.enter_context(mock.patch.object(server_module, "attach_agent", fake_attach))
        stack.enter_context(mock.patch.object(server_module, "_cleanup_later"))
        cls.server = GuiServer(port=0, workspace=cls.workspace)
        stack.callback(cls.server.stop)
        cls.server.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.port
        cls.token = cls.server.token

    def request(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-GTNH-Token", self.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    def wait_state(self, predicate, seconds=10):
        deadline = time.time() + seconds
        state = {}
        while time.time() < deadline:
            status, state = self.request("GET", "/api/probe/state")
            self.assertEqual(status, 200)
            if predicate(state):
                return state
            time.sleep(0.1)
        self.fail("live state did not reach expectation: %r" % state)

    def test_connect_state_stop(self):
        status, state = self.request(
            "POST",
            "/api/probe/connect",
            {"pid": os.getpid(), "all": True, "dims": [180], "interval": 100},
        )
        self.assertEqual(status, 200)
        state = self.wait_state(lambda item: item.get("samples", 0) >= 1)
        self.assertEqual(state["status"], "running")
        self.assertEqual(len(state["entries"]), 1)
        status, stopped = self.request("POST", "/api/probe/stop", {})
        self.assertEqual(status, 200)
        self.assertEqual(stopped["status"], "stopped")
        status, state = self.request("GET", "/api/probe/state")
        self.assertEqual(state["status"], "disconnected")

    def test_invalid_filter_is_400(self):
        status, payload = self.request(
            "POST", "/api/probe/connect", {"pid": os.getpid(), "until": "bogus"}
        )
        self.assertEqual(status, 400)
        self.assertIn("invalid filter", payload["error"])

    def test_late_stop_keeps_session_until_ack(self):
        body = {"pid": os.getpid(), "all": True}
        with mock.patch.object(server_module, "attach_agent", side_effect=lambda *a, **kw:
                               fake_attach(*a, **kw, acknowledge=False)) as attach:
            self.request("POST", "/api/probe/connect", body)
            self.wait_state(lambda item: item.get("samples"))
            session = self.server._live
            stop = server_module.stop_session
            with mock.patch.object(server_module, "stop_session",
                                   side_effect=lambda flag, out: stop(flag, out, timeout=0)):
                self.assertEqual(self.request("POST", "/api/probe/stop", {})[1]["status"], "stopping")
            self.assertTrue(session.stop_path.exists())
            self.assertEqual(self.request("GET", "/api/probe/state")[1]["status"], "stopping")
            self.assertEqual(self.request("POST", "/api/probe/connect", body)[0], 409)
            self.assertEqual(self.request("POST", "/api/probe/te", {
                **body, "dim": 0, "pos": [1, 2, 3],
            })[0], 409)
            self.assertEqual(attach.call_count, 1)
            session.stop_path.unlink()
            self.assertEqual(self.request("GET", "/api/probe/state")[1]["status"], "stopped")
            self.assertEqual(self.request("GET", "/api/probe/state")[1]["status"], "disconnected")
            self.assertFalse(os.path.exists(session.out))
            self.assertFalse(session.stop_path.exists())

    def test_inspect_requires_integers(self):
        status, _ = self.request(
            "POST", "/api/probe/chunk", {"pid": os.getpid(), "dim": 180, "x": "a", "z": 1}
        )
        self.assertEqual(status, 400)
        status, _ = self.request(
            "POST", "/api/probe/te", {"pid": os.getpid(), "dim": 180, "pos": "a,b,c"}
        )
        self.assertEqual(status, 400)

    def test_inspect_stops_active_watch(self):
        status, _ = self.request(
            "POST",
            "/api/probe/connect",
            {"pid": os.getpid(), "all": True, "dims": [180], "interval": 100},
        )
        self.assertEqual(status, 200)
        self.wait_state(lambda item: item.get("samples", 0) >= 1)
        status, chunk = self.request(
            "POST", "/api/probe/chunk", {"pid": os.getpid(), "dim": 180, "x": 1, "z": 1}
        )
        self.assertEqual(status, 200)
        self.assertTrue(chunk.get("watch_stopped"))
        self.assertTrue(chunk.get("watch_resumed"))
        state = self.wait_state(lambda item: item.get("samples", 0) >= 1)
        self.assertEqual(state["status"], "running")
        self.request("POST", "/api/probe/stop", {})


if __name__ == "__main__":
    unittest.main()
