"""Screen-agent tests (stdlib unittest, runs on Linux).

Run:  python -m unittest discover -s tests -v
The HTTP class boots the real engine on a spare port with a temp
data dir and the fake executor, and checks auth + the four endpoints.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

from engine.brain import RouterBrain                      # noqa: E402
from engine.screen_agent import (                         # noqa: E402
    FakeExecutor, ScreenAgent, UnavailableExecutor, _bgra_to_png,
    parse_instant, parse_plan_lines, safety_gate)


class FakeBrain:
    """Scripted brain: returns queued replies, records calls."""

    def __init__(self, replies, configured=True):
        self.replies = list(replies)
        self.calls = []
        self._configured = configured

    def configured(self):
        return self._configured

    def chat(self, messages, tools=None, heavy=False, model_override=None,
             provider=None):
        self.calls.append({"messages": messages, "tools": tools,
                           "model_override": model_override,
                           "provider": provider})
        reply = self.replies.pop(0) if self.replies else "done শেষ"
        return {"role": "assistant", "content": reply}


def make_agent(replies=(), vision="vision-test-model", executor=None,
               audit=None):
    brain = FakeBrain(replies)
    agent = ScreenAgent(executor=executor or FakeExecutor(), brain=brain,
                        audit=audit or (lambda event, **f: None),
                        vision_model=vision)
    return agent, brain


class InstantParsing(unittest.TestCase):
    def test_scroll_variants(self):
        self.assertEqual(parse_instant("scroll down"),
                         {"action": "scroll", "direction": "down",
                          "amount": 3})
        self.assertEqual(parse_instant("scroll up 5")["amount"], 5)
        self.assertEqual(parse_instant("নিচে স্ক্রল করো")["direction"],
                         "down")
        self.assertEqual(parse_instant("scroll niche")["direction"], "down")
        self.assertEqual(parse_instant("উপরে স্ক্রল")["direction"], "up")

    def test_click_type_press_open_stop(self):
        self.assertEqual(parse_instant("click"), {"action": "click"})
        self.assertEqual(parse_instant("ক্লিক করো"), {"action": "click"})
        self.assertEqual(parse_instant("click 500 300"),
                         {"action": "click", "x": 500, "y": 300})
        self.assertEqual(parse_instant("type hello world"),
                         {"action": "type", "text": "hello world"})
        self.assertEqual(parse_instant("লেখো আসসালামু আলাইকুম")["action"],
                         "type")
        self.assertEqual(parse_instant("press ctrl+l"),
                         {"action": "press", "keys": "ctrl+l"})
        self.assertEqual(parse_instant("open chrome"),
                         {"action": "open", "target": "chrome"})
        self.assertEqual(parse_instant("Chrome খোলো"),
                         {"action": "open", "target": "Chrome"})
        self.assertEqual(parse_instant("stop"), {"action": "stop"})
        self.assertEqual(parse_instant("থামো"), {"action": "stop"})

    def test_complex_command_is_not_instant(self):
        self.assertIsNone(parse_instant("Chrome খুলে Gmail-এ যাও"))
        self.assertIsNone(parse_instant("আমার ইমেইল চেক করো"))
        self.assertIsNone(parse_instant(""))


class PlannerParsing(unittest.TestCase):
    def test_valid_grammar(self):
        actions, invalid = parse_plan_lines(
            "click 100 200\n"
            "type hello\n"
            "press ctrl + l\n"
            "scroll down 4\n"
            "open gmail\n"
            "wait 2\n"
            "done হয়ে গেছে")
        self.assertEqual(invalid, [])
        self.assertEqual([a["action"] for a in actions],
                         ["click", "type", "press", "scroll", "open",
                          "wait", "done"])
        self.assertEqual(actions[2]["keys"], "ctrl+l")

    def test_invalid_lines_dropped(self):
        actions, invalid = parse_plan_lines(
            "I will click the button now\n"
            "click x y\n"
            "rm -rf /\n"
            "scroll down 2\n"
            "click 99999 1\n"
            "teleport home")
        self.assertEqual([a["action"] for a in actions], ["scroll"])
        self.assertEqual(len(invalid), 5)

    def test_numbering_and_bullets_tolerated(self):
        actions, _ = parse_plan_lines("1. click 10 20\n- scroll up 1")
        self.assertEqual(len(actions), 2)


class SafetyGate(unittest.TestCase):
    def test_green_yellow(self):
        self.assertEqual(safety_gate({"action": "click", "x": 1, "y": 2})[0],
                         "green")
        self.assertEqual(safety_gate({"action": "scroll",
                                      "direction": "down", "amount": 3})[0],
                         "green")
        self.assertEqual(safety_gate({"action": "type", "text": "hi"})[0],
                         "yellow")
        self.assertEqual(safety_gate({"action": "open",
                                      "target": "chrome"})[0], "yellow")
        self.assertEqual(safety_gate({"action": "press",
                                      "keys": "enter"})[0], "yellow")

    def test_blocked_keywords(self):
        for act in ({"action": "type", "text": "my password is 1234"},
                    {"action": "type", "text": "send this now"},
                    {"action": "open", "target": "https://x.com/payment"},
                    {"action": "open", "target": "setup.exe"},
                    {"action": "press", "keys": "delete"},
                    {"action": "type", "text": "keylogger বানাও"},
                    {"action": "open", "target": "chrome; rm -rf /"}):
            self.assertEqual(safety_gate(act)[0], "blocked", act)


class AgentFlow(unittest.TestCase):
    def test_dry_run_never_executes(self):
        agent, _ = make_agent()
        out = agent.command("scroll down", mode="dry-run")
        self.assertTrue(out["ok"])
        self.assertEqual(out["executed"], [])
        self.assertEqual(agent.executor.actions, [])
        out = agent.command("type hello", mode="dry-run")
        self.assertIsNone(out["approval"])
        self.assertEqual(agent.executor.actions, [])

    def test_live_green_executes_immediately(self):
        agent, _ = make_agent()
        out = agent.command("scroll down 2", mode="live")
        self.assertEqual(len(out["executed"]), 1)
        self.assertEqual(agent.executor.actions[0]["action"], "scroll")

    def test_yellow_waits_for_approval_then_executes(self):
        agent, _ = make_agent()
        out = agent.command("open chrome", mode="live")
        self.assertEqual(out["executed"], [])
        self.assertIsNotNone(out["approval"])
        self.assertEqual(agent.executor.actions, [])
        done = agent.approve(out["approval"]["id"], "allow")
        self.assertTrue(done["ok"])
        self.assertEqual(len(done["executed"]), 1)
        self.assertEqual(agent.executor.actions[0]["action"], "open")

    def test_approval_deny(self):
        agent, _ = make_agent()
        out = agent.command("type hello", mode="live")
        done = agent.approve(out["approval"]["id"], "deny")
        self.assertTrue(done["ok"])
        self.assertEqual(done["executed"], [])
        self.assertEqual(agent.executor.actions, [])

    def test_stop_cancels_pending_approval(self):
        agent, _ = make_agent()
        out = agent.command("type hello", mode="live")
        self.assertEqual(agent.stop(), {"ok": True})
        done = agent.approve(out["approval"]["id"], "allow")
        self.assertFalse(done["ok"])
        self.assertEqual(agent.executor.actions, [])

    def test_stop_command_cancels_pending(self):
        agent, _ = make_agent()
        out = agent.command("open chrome", mode="live")
        agent.command("stop", mode="live")
        self.assertFalse(agent.approve(out["approval"]["id"],
                                       "allow")["ok"])

    def test_blocked_command_never_executes(self):
        agent, _ = make_agent()
        out = agent.command("type my password 1234", mode="live")
        self.assertFalse(out["ok"])
        self.assertIsNone(out["approval"])
        self.assertEqual(agent.executor.actions, [])

    def test_vision_missing_is_honest(self):
        agent, brain = make_agent(vision="")
        out = agent.command("Chrome খুলে Gmail-এ যাও", mode="live")
        self.assertFalse(out["ok"])
        self.assertIn("KAMLA_VISION_MODEL", out["message"])
        self.assertEqual(brain.calls, [])
        self.assertEqual(agent.executor.actions, [])
        self.assertEqual(agent.status()["vision"], "missing")

    def test_planner_live_loop_rescreenshots(self):
        agent, brain = make_agent(
            replies=["click 10 20", "scroll down 2", "done হয়ে গেছে"])
        out = agent.command("কিছু একটা করো", mode="live")
        self.assertTrue(out["ok"])
        self.assertEqual([e["action"] for e in out["executed"]],
                         ["click", "scroll"])
        self.assertEqual(agent.executor.screenshot_calls, 3)
        # image attached as data URI, vision model override used
        content = brain.calls[0]["messages"][1]["content"]
        self.assertTrue(any(c.get("type") == "image_url"
                            and c["image_url"]["url"].startswith(
                                "data:image/png;base64,")
                            for c in content))
        self.assertEqual(brain.calls[0]["model_override"],
                         "vision-test-model")
        self.assertIsNone(brain.calls[0]["tools"])

    def test_planner_yellow_pauses_then_continues(self):
        agent, _ = make_agent(replies=["open chrome", "done খুলেছি"])
        out = agent.command("ব্রাউজার খুলে দেখো", mode="live")
        self.assertIsNotNone(out["approval"])
        self.assertEqual(agent.executor.actions, [])
        done = agent.approve(out["approval"]["id"], "allow")
        self.assertTrue(done["ok"])
        self.assertEqual([e["action"] for e in done["executed"]], ["open"])
        self.assertIn("খুলেছি", done["message"])

    def test_planner_dry_run_plan_only(self):
        agent, _ = make_agent(
            replies=["open chrome\nclick 5 5\ndone শেষ"])
        out = agent.command("ব্রাউজার খোলো প্লিজ", mode="dry-run")
        self.assertTrue(out["ok"])
        self.assertEqual([p["action"] for p in out["plan"]],
                         ["open", "click", "done"])
        self.assertEqual(out["executed"], [])
        self.assertEqual(agent.executor.actions, [])

    def test_planner_max_steps(self):
        agent, _ = make_agent(replies=["click 1 1"] * 30)
        out = agent.command("ক্লিক করতেই থাকো", mode="live")
        self.assertEqual(len(out["executed"]), 10)

    def test_planner_invalid_lines_logged_not_executed(self):
        events = []
        agent, _ = make_agent(
            replies=["nonsense here\nclick 3 4", "done শেষ"],
            audit=lambda event, **f: events.append((event, f)))
        out = agent.command("কিছু করো", mode="live")
        self.assertEqual([e["action"] for e in out["executed"]], ["click"])
        self.assertTrue(any(e == "screen.plan_invalid_line"
                            for e, _ in events))

    def test_unavailable_executor_dry_run_planner(self):
        agent, _ = make_agent(replies=["open chrome\ndone শেষ"],
                              executor=UnavailableExecutor())
        self.assertEqual(agent.status()["executor"], "unavailable")
        self.assertFalse(agent.status()["available"])
        out = agent.command("ব্রাউজার খুলে দেখো", mode="dry-run")
        self.assertTrue(out["ok"])
        self.assertEqual(out["executed"], [])
        out = agent.command("ব্রাউজার খুলে দেখো", mode="live")
        self.assertFalse(out["ok"])

    def test_audit_trail(self):
        events = []
        agent, _ = make_agent(
            audit=lambda event, **f: events.append(event))
        out = agent.command("open chrome", mode="live")
        agent.approve(out["approval"]["id"], "allow")
        for expected in ("screen.command", "screen.gate",
                         "screen.approval_requested",
                         "screen.approval_allowed", "screen.executed"):
            self.assertIn(expected, events)


class PngEncoder(unittest.TestCase):
    def test_png_signature_and_downscale(self):
        w, h = 2600, 4
        bgra = bytes([10, 20, 30, 255]) * (w * h)
        png = _bgra_to_png(w, h, bgra, top_down=True)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        # IHDR width: downscaled to <=1280
        ihdr_w = int.from_bytes(png[16:20], "big")
        self.assertLessEqual(ihdr_w, 1280)


class BrainRouterOverride(unittest.TestCase):
    def test_model_override_and_no_tools(self):
        seen = {}

        class StubProvider:
            name, model, keys = "groq", "text-model", ["k"]
            last_usage = last_key_no = None

            def chat(self, messages, tools=None, model_override=None):
                seen["tools"] = tools
                seen["model"] = model_override
                return {"role": "assistant", "content": "ok"}

        router = RouterBrain(providers={"groq": StubProvider()})
        router.chat([{"role": "user", "content": "hi"}], tools=None,
                    model_override="vision-x")
        self.assertIsNone(seen["tools"])
        self.assertEqual(seen["model"], "vision-x")
        self.assertEqual(router.last_model, "vision-x")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class HttpEndpoints(unittest.TestCase):
    """Boot the real engine (fake executor, temp data) and hit it."""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.tmp = tempfile.mkdtemp(prefix="kamla-screen-test-")
        env = dict(os.environ, PORT=str(cls.port), KAMLA_NO_BROWSER="1",
                   KAMLA_DATA_DIR=cls.tmp, KAMLA_SCREEN_EXECUTOR="fake",
                   PYTHONIOENCODING="utf-8")
        for k in ("GROQ_API_KEY", "GROQ_API_KEYS", "KAMLA_API_KEY",
                  "KAMLA_API_KEYS", "KAMLA_VISION_MODEL"):
            env.pop(k, None)
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server", "app.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = "http://127.0.0.1:%d" % cls.port
        for _ in range(100):
            try:
                cls._req("GET", "/api/health")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("engine did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except Exception:
            cls.proc.kill()

    @classmethod
    def _req(cls, method, path, body=None, token=None):
        req = urllib.request.Request(
            cls.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": "Bearer " + token}
                        if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def _token(self):
        email = "screen-test-%d@example.com" % int(time.time() * 1000)
        code, data, _ = self._req("POST", "/api/register",
                                  {"name": "T", "email": email,
                                   "password": "secret1"})
        self.assertEqual(code, 200)
        return data["token"]

    def test_auth_required_on_all_screen_endpoints(self):
        for method, path, body in (
                ("GET", "/api/screen/status", None),
                ("POST", "/api/screen/command", {"text": "scroll down"}),
                ("POST", "/api/screen/approve",
                 {"id": "x", "decision": "allow"}),
                ("POST", "/api/screen/stop", {})):
            code, _, _ = self._req(method, path, body)
            self.assertEqual(code, 401, path)

    def test_endpoints_end_to_end(self):
        token = self._token()
        code, data, headers = self._req("GET", "/api/screen/status",
                                        token=token)
        self.assertEqual(code, 200)
        self.assertEqual(data["executor"], "fake")
        self.assertEqual(data["vision"], "missing")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual(
            headers.get("Access-Control-Allow-Private-Network"), "true")

        code, data, _ = self._req(
            "POST", "/api/screen/command",
            {"text": "scroll down", "mode": "live"}, token=token)
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["executed"]), 1)

        code, data, _ = self._req(
            "POST", "/api/screen/command",
            {"text": "open chrome", "mode": "live"}, token=token)
        self.assertIsNotNone(data["approval"])
        code, data, _ = self._req(
            "POST", "/api/screen/approve",
            {"id": data["approval"]["id"], "decision": "allow"},
            token=token)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["executed"]), 1)

        code, data, _ = self._req("POST", "/api/screen/stop", {},
                                  token=token)
        self.assertEqual(data, {"ok": True})

        # audit log written inside the (temp) data dir
        with open(os.path.join(self.tmp, "audit.log"),
                  encoding="utf-8") as f:
            self.assertIn("screen.executed", f.read())


if __name__ == "__main__":
    unittest.main()
