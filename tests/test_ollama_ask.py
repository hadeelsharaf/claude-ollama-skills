"""Contract tests for scripts/ollama_ask.py against a fake Ollama server.

Run: python -m unittest tests.test_ollama_ask -v
Standard library only. No network beyond 127.0.0.1.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import ollama_ask  # noqa: E402
from support import rmtree_force  # noqa: E402

FAKE_MODELS = [
    {"name": "qwen3:8b", "size": 5_000_000_000},
    {"name": "llama3.2:1b", "size": 1_300_000_000},
]
CANNED_TEXT = "feat: add upload retry loop"
CANNED_JSON = '{"command": "ls -la", "explanation": "lists files", "caution": "none"}'
CANNED_PR_JSON = ('{"title": "feat: add retry logic", '
                  '"body": "- adds a retry loop to uploads"}')
SUGGESTION_TEXT = (
    "SUGGESTION\n<<<<<<< SEARCH\nimport os\n=======\n\n>>>>>>> REPLACE\n"
    "WHY: the import is unused\n"
)


def _counted(key, first, second):
    """Stateful canned response: first call returns `first`, later calls `second`."""
    def pick(handler):
        FakeOllamaHandler.counters[key] = FakeOllamaHandler.counters.get(key, 0) + 1
        return first if FakeOllamaHandler.counters[key] == 1 else second
    return pick


# marker -> canned text (str) or callable(handler) -> str, matched by substring
# against prompt+system. INSERTION ORDER IS PRECEDENCE: a prompt can contain
# two markers at once (e.g. WRONGTYPEONCE in an excerpt while the staged mix
# adds "suggested type: docs"), and the first entry wins — same as the old
# elif chain. The collision test below forbids one MARKER being a substring
# of another; co-occurrence inside one prompt is legitimate and order-decided.
CANNED_RESPONSES = {
    "THINKBLOCK": lambda h: "<think>secret reasoning</think>" + CANNED_TEXT,
    "CODEBLOCK": "```python\nprint('hi')\n```",
    "BADCOMMIT": "I cannot help with that request.",
    "SKIPFIX": "SKIP",
    "SKIPRETRY": _counted("skipretry", "no suggestion markers here", "SKIP"),
    "NONASCII": "naïve ✓ done",
    "SUGGESTFIX": SUGGESTION_TEXT,
    "BADJSON": _counted("badjson", "not json at all", CANNED_JSON),
    "INVALID_JSON_PLEASE": "this is not json at all",
    "pull request descriptions": CANNED_PR_JSON,
    "ALWAYSWRONGTYPE": "fix: update stuff",
    "WRONGTYPEONCE": _counted("wrongtype", "fix: update stuff",
                              "docs: update the guides"),
    "SCOPEDRAFTONCE": _counted("scopedraft", "docs(readme.md): update the guides",
                               "docs: update the guides"),
    "SCOPEDWRONGONCE": _counted("scopedwrong", "fix(readme.md): tweak",
                                "docs: update the guides"),
    "LONGLINEONCE": _counted("longline", "feat: " + "x" * 80, CANNED_TEXT),
    "ALWAYSSCOPED": "docs(readme.md): update the guides",
    "suggested type: docs": "docs: update the guides",
    "DENYDOCKERCMD": json.dumps(
        {"command": "docker system prune -af", "explanation": "", "caution": "none"}),
    "READONLYPIPECMD": json.dumps(
        {"command": "git log --oneline | grep fix", "explanation": "", "caution": "none"}),
    # Empty response forces cmd_summarize's map stage to treat the chunk
    # containing this marker as a dropped chunk ("model error"), without
    # the multi-second sleep SLOWSTALL uses to trigger a stall-based drop.
    "ZQXDROPCHUNK": "",
    # Map note that makes any reduce batch of two or more notes overflow.
    "ZQREDUCENOTE": "note CTXREDUCE fact",
    # Whitespace-only draft for the plain-path judge (plain ask, commit-msg
    # --style plain): non-empty on the wire, blank once .strip()ped.
    "PLAINWHITESPACE": "   \n\t  ",
    # Long enough to exceed any small --max-tokens cap * 4 * 6 chars, so the
    # plain judge's length check rejects it on both attempts.
    "PLAINTOOLONG": "z" * 400,
    "ZQTESTOK": json.dumps({"failures": [{
        "test_id": "tests/test_math.py::test_add",
        "error_type": "AssertionError",
        "assertion_quote": "E       assert 4 == 5",
        "suspect_frame": "src/mathx.py:12"}]}),
    "ZQTESTGHOST": json.dumps({"failures": [{
        "test_id": "tests/test_other.py::test_ghost",
        "error_type": "AssertionError",
        "assertion_quote": "E       assert 4 == 5",
        "suspect_frame": "src/mathx.py:12"}]}),
    "ZQTESTNOJSON": "sorry, cannot format that",
    "ZQTESTSOFT": json.dumps({"failures": [{
        "test_id": "tests/test_math.py::test_add",
        "error_type": "AssertionError",
        "assertion_quote": "E       assert 9 == 9",
        "suspect_frame": "src/elsewhere.py:99"}]}),
    "ZQTEST2": json.dumps({"failures": [
        {"test_id": "tests/test_math.py::test_mul",
         "error_type": "AssertionError",
         "assertion_quote": "E       assert 6 == 7",
         "suspect_frame": "src/mathx.py:20"},
        {"test_id": "tests/test_math.py::test_add",
         "error_type": "AssertionError",
         "assertion_quote": "E       assert 4 == 5",
         "suspect_frame": "src/mathx.py:12"},
    ]}),
}

PYTEST_ONE_FAILURE = """\
============================= test session starts =============================
collected 3 items

tests/test_math.py .F.                                                   [100%]

=================================== FAILURES ===================================
__________________________________ test_add ___________________________________

    def test_add():
>       assert add(2, 2) == 5
E       assert 4 == 5

src/mathx.py:12: AssertionError
=========================== short test summary info ============================
FAILED tests/test_math.py::test_add - assert 4 == 5
========================= 1 failed, 2 passed in 0.12s ==========================
"""

PYTEST_ALL_GREEN = """\
============================= test session starts =============================
collected 3 items

tests/test_math.py ...                                                   [100%]
============================== 3 passed in 0.05s ===============================
"""

PYTEST_QUIET_TAIL = """\
.F.                                                                      [100%]
=================================== FAILURES ===================================
__________________________________ test_add ___________________________________

    def test_add():
>       assert add(2, 2) == 5
E       assert 4 == 5

src/mathx.py:12: AssertionError
1 failed, 2 passed in 0.09s
"""

PYTEST_MARKED_OK = PYTEST_ONE_FAILURE.replace(
    ">       assert add(2, 2) == 5",
    ">       assert add(2, 2) == 5  # ZQTESTOK")

PYTEST_MARKED_GHOST = PYTEST_ONE_FAILURE.replace(
    ">       assert add(2, 2) == 5",
    ">       assert add(2, 2) == 5  # ZQTESTGHOST")
PYTEST_MARKED_NOJSON = PYTEST_ONE_FAILURE.replace(
    ">       assert add(2, 2) == 5",
    ">       assert add(2, 2) == 5  # ZQTESTNOJSON")
PYTEST_MARKED_SOFT = PYTEST_ONE_FAILURE.replace(
    ">       assert add(2, 2) == 5",
    ">       assert add(2, 2) == 5  # ZQTESTSOFT")
PYTEST_TRUNCATED = PYTEST_MARKED_OK.replace(
    "========================= 1 failed, 2 passed in 0.12s ==========================",
    "========================= 2 failed, 1 passed in 0.12s ==========================")

PYTEST_TWO_FAILURES = """\
============================= test session starts =============================
collected 3 items

tests/test_math.py .FF                                                   [100%]

=================================== FAILURES ===================================
__________________________________ test_mul ___________________________________

    def test_mul():
>       assert mul(2, 3) == 7  # ZQTESTNOJSON
E       assert 6 == 7

src/mathx.py:20: AssertionError
__________________________________ test_add ___________________________________

    def test_add():
>       assert add(2, 2) == 5  # ZQTESTOK
E       assert 4 == 5

src/mathx.py:12: AssertionError
=========================== short test summary info ============================
FAILED tests/test_math.py::test_mul - assert 6 == 7
FAILED tests/test_math.py::test_add - assert 4 == 5
========================= 2 failed, 1 passed in 0.15s ==========================
"""

# Task 5 promoted test: PYTEST_ONE_FAILURE's summary/short-summary lines,
# with the entire FAILURES section (and its block) stripped. The short
# summary line stays so ids still parse -> a truncated run with ZERO
# failure blocks at all, not just some missing.
PYTEST_COUNTS_NO_BLOCKS = """\
============================= test session starts =============================
collected 3 items

tests/test_math.py .F.                                                   [100%]

=========================== short test summary info ============================
FAILED tests/test_math.py::test_add - assert 4 == 5
========================= 1 failed, 2 passed in 0.12s ==========================
"""

PYTEST_MIXED_COUNTS = """\
============================= test session starts =============================
collected 5 items

tests/test_math.py .FsE.                                                 [100%]

=================================== ERRORS ===================================
__________________________________ test_div ___________________________________

    def test_div():
>       1 / 0
E       ZeroDivisionError: division by zero

src/mathx.py:20: ZeroDivisionError
=========================== short test summary info ============================
FAILED tests/test_math.py::test_add - assert 4 == 5
ERROR tests/test_math.py::test_div - ZeroDivisionError: division by zero
========================= 1 failed, 2 passed, 1 skipped, 1 error in 0.20s =========================
"""

UNITTEST_ONE_FAILURE = """\
F..
======================================================================
FAIL: test_add (tests.test_math.MathTests)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "tests/test_math.py", line 12, in test_add
    self.assertEqual(add(2, 2), 5)
AssertionError: 4 != 5
----------------------------------------------------------------------
Ran 3 tests in 0.004s

FAILED (failures=1)
"""

UNITTEST_ALL_GREEN = """\
...
----------------------------------------------------------------------
Ran 3 tests in 0.003s

OK
"""

UNITTEST_ERRORS_AND_SKIPS = """\
E.s
======================================================================
ERROR: test_boom (tests.test_math.MathTests.test_boom)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "tests/test_math.py", line 20, in test_boom
    raise RuntimeError("kaput")
RuntimeError: kaput
----------------------------------------------------------------------
Ran 3 tests in 0.002s

FAILED (errors=1, skipped=1)
"""

# Finding F1: unittest can print FAILED for a reason its own summary line
# doesn't carry a failures=/errors=/skipped= key for (e.g. unexpected
# successes on an expectedFailure test) -> zero parsed counts even though
# the runner said FAILED. Must not be treated as green.
UNITTEST_UNEXPECTED_SUCCESS = """\
...
----------------------------------------------------------------------
Ran 3 tests in 0.003s

FAILED (unexpected successes=1)
"""

# Finding F3: an indented traceback line that happens to start with
# "ERROR " must not be mistaken for a short-summary row (which would both
# pollute failing_ids and vanish from the block text).
PYTEST_ONE_FAILURE_WITH_INDENTED_ERROR = PYTEST_ONE_FAILURE.replace(
    "E       assert 4 == 5\n",
    "E       assert 4 == 5\n    ERROR connection refused to db\n")

# Finding F4: two failures that land in the SAME map chunk under the
# default --chunk-chars (the common shape in real runs). Only the first
# block carries a marker; the canned reply supplies both ids.
PYTEST_TWO_FAILURES_ONE_CHUNK = """\
============================= test session starts =============================
collected 3 items

tests/test_math.py .FF                                                   [100%]

=================================== FAILURES ===================================
__________________________________ test_mul ___________________________________

    def test_mul():
>       assert mul(2, 3) == 7  # ZQTEST2
E       assert 6 == 7

src/mathx.py:20: AssertionError
__________________________________ test_add ___________________________________

    def test_add():
>       assert add(2, 2) == 5
E       assert 4 == 5

src/mathx.py:12: AssertionError
=========================== short test summary info ============================
FAILED tests/test_math.py::test_mul - assert 6 == 7
FAILED tests/test_math.py::test_add - assert 4 == 5
========================= 2 failed, 1 passed in 0.15s ==========================
"""


class FakeOllamaHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    counters: dict = {}
    last_payload: dict = {}
    generate_calls: int = 0
    prompts: list = []
    models_seen: list = []
    tags_calls: int = 0
    models_response: list = FAKE_MODELS

    def log_message(self, *args):  # silence
        pass

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            FakeOllamaHandler.tags_calls += 1
            self._send_json(200, {"models": FakeOllamaHandler.models_response})
        elif self.path == "/api/version":
            self._send_json(200, {"version": "0.0-test"})
        else:
            self._send_json(404, {"error": "unknown path"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or b"{}")
        FakeOllamaHandler.last_payload = payload
        if self.path == "/api/generate":
            FakeOllamaHandler.generate_calls += 1
            FakeOllamaHandler.prompts.append(payload.get("prompt", ""))
            FakeOllamaHandler.models_seen.append(payload.get("model", ""))
        if self.path != "/api/generate":
            self._send_json(404, {"error": "unknown path"})
            return
        prompt = payload.get("prompt", "") + payload.get("system", "")
        model = payload.get("model", "")

        if model == "missing-model":
            self._send_json(404, {"error": "model 'missing-model' not found"})
            return
        if model == "no-think-model" and "think" in payload:
            self._send_json(400, {"error": "model does not support think"})
            return
        # What Ollama 0.40 answers when the request carries truncate:false
        # and the prompt is longer than num_ctx.
        # A merged reduce batch carrying two or more CTXREDUCE notes overflows;
        # a single note fits.
        if payload.get("truncate") is False and (
                "CTXOVERFLOW" in prompt or prompt.count("CTXREDUCE") >= 2):
            self._send_json(400, {"error": "request (2340 tokens) exceeds the "
                                  "available context size (2048 tokens), "
                                  "try increasing it"})
            return
        # Ollama's other overflow wording (seen live on 0.40.21).
        if "CTXLONGER" in prompt and payload.get("truncate") is False:
            self._send_json(400, {"error": "the prompt is longer than the "
                                  "context length currently available to "
                                  "the model; shorten the prompt"})
            return
        # A 400 that mentions context but is not an overflow.
        if "CTXBADOPT" in prompt:
            self._send_json(400, {"error": "invalid context length option"})
            return

        text = None
        for marker, response in CANNED_RESPONSES.items():
            if marker in prompt:
                text = response(self) if callable(response) else response
                break
        if text is None:
            text = CANNED_JSON if payload.get("format") == "json" else CANNED_TEXT

        # Stream as NDJSON, HTTP/1.0 close-delimited.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        half = max(1, len(text) // 2)
        chunks = [text[:half], text[half:]]
        for i, chunk in enumerate(chunks):
            line = json.dumps({"model": model, "response": chunk, "done": False})
            self.wfile.write(line.encode() + b"\n")
            self.wfile.flush()
            if "SLOWSTALL" in prompt and i == 0:
                time.sleep(3)
        final = {
            "model": model, "response": "", "done": True,
            "prompt_eval_count": 10, "eval_count": 12,
            "load_duration": 1000000, "total_duration": 2000000,
        }
        # shift:false + a full context: generation stops early with
        # done_reason "length" and fewer tokens than num_predict allowed.
        if "CTXFULL" in prompt:
            final["done_reason"] = "length"
        # The num_predict cap itself: "length" with eval_count == num_predict.
        if "CAPHIT" in prompt:
            final["done_reason"] = "length"
            final["eval_count"] = payload.get("options", {}).get("num_predict", 12)
        self.wfile.write(json.dumps(final).encode() + b"\n")
        self.wfile.flush()


class QuietServer(ThreadingHTTPServer):
    """Client aborts (stall tests) make handlers raise on write; keep stderr clean."""

    def handle_error(self, request, client_address):
        pass


class OllamaAskTests(unittest.TestCase):
    server: ThreadingHTTPServer

    @classmethod
    def setUpClass(cls):
        cls.server = QuietServer(("127.0.0.1", 0), FakeOllamaHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeOllamaHandler.counters.clear()
        FakeOllamaHandler.models_response = FAKE_MODELS
        ollama_ask._TAGS_CACHE.clear()
        self._orig_free_ram = ollama_ask.free_ram_bytes
        ollama_ask.free_ram_bytes = lambda: 8_000_000_000
        self._saved_env = dict(os.environ)
        for key in list(os.environ):
            if key.startswith("OLLAMA"):
                del os.environ[key]
        self._tmp = tempfile.mkdtemp(prefix="ollama_ask_test_")
        os.environ["OLLAMA_HOST"] = f"http://127.0.0.1:{self.port}"
        os.environ["HOME"] = self._tmp
        os.environ["USERPROFILE"] = self._tmp
        # Tests must never write a usage ledger into the real repo or home.
        # Usage tests opt back in explicitly by deleting this key.
        os.environ["OLLAMA_SKILLS_NO_USAGE"] = "1"
        ollama_ask._USAGE_RECORDS.clear()
        ollama_ask._USAGE_CTX.update(
            {"cmd": None, "avoided_chars": 0, "hinted": False})
        self._saved_cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self._saved_cwd)
        ollama_ask.free_ram_bytes = self._orig_free_ram
        os.environ.clear()
        os.environ.update(self._saved_env)
        rmtree_force(self._tmp)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ollama_ask.main(list(argv) + ["--quiet"])
        return code, out.getvalue(), err.getvalue()

    def run_stdin(self, text: str, *argv: str) -> tuple[int, str, str]:
        FakeOllamaHandler.generate_calls = 0
        FakeOllamaHandler.prompts = []
        FakeOllamaHandler.models_seen = []
        FakeOllamaHandler.tags_calls = 0
        saved = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            return self.run_cli(*argv)
        finally:
            sys.stdin = saved

    def resolved(self, *argv: str) -> dict:
        code, out, err = self.run_cli("models", "--json", *argv)
        self.assertEqual(code, 0, msg=err)
        return json.loads(out)

    DEVSTRAL = "devstral-small-2:latest"

    # -- fake server infrastructure -----------------------------------------

    def test_fake_server_markers_do_not_collide(self):
        markers = list(CANNED_RESPONSES)
        for a in markers:
            for b in markers:
                if a != b:
                    self.assertNotIn(a, b,
                                     msg=f"marker {a!r} is a substring of {b!r}; "
                                         "substring markers silently steal routes")

    # -- model resolution ---------------------------------------------------

    def test_resolve_model_flag_wins(self):
        data = self.resolved("--model", "flag-model")
        self.assertEqual(data["tasks"]["general"]["model"], "flag-model")
        self.assertEqual(data["tasks"]["general"]["source"], "flag")

    def test_resolve_model_env_task_beats_env_default(self):
        os.environ["OLLAMA_SKILLS_MODEL"] = "default-model"
        os.environ["OLLAMA_SKILLS_MODEL_COMMIT"] = "commit-model"
        data = self.resolved()
        self.assertEqual(data["tasks"]["commit"]["model"], "commit-model")
        self.assertEqual(data["tasks"]["general"]["model"], "default-model")

    def test_resolve_model_project_config_beats_user_config(self):
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"tasks": {"commit": {"model": "user-model"}}}), encoding="utf-8")
        project = Path(self._tmp) / "project"
        project.mkdir()
        (project / ".ollama-skills.json").write_text(
            json.dumps({"tasks": {"commit": {"model": "project-model"}}}), encoding="utf-8")
        os.chdir(project)
        data = self.resolved()
        self.assertEqual(data["tasks"]["commit"]["model"], "project-model")

    def test_config_with_utf8_bom_is_read(self):
        """PowerShell's Out-File -Encoding utf8 writes a BOM; must still parse."""
        config = json.dumps({"tasks": {"commit": {"model": "bom-model"}}})
        (Path(self._tmp) / ".ollama-skills.json").write_bytes(
            b"\xef\xbb\xbf" + config.encode("utf-8"))
        data = self.resolved()
        self.assertEqual(data["tasks"]["commit"]["model"], "bom-model")
        self.assertEqual(data["tasks"]["commit"]["source"], "config")

    # -- remote-host warning (privacy guard) ---------------------------------

    def test_remote_warning_fires_for_localhost_lookalike_host(self):
        """A host that merely STARTS WITH 'localhost' is not loopback; the
        data-is-leaving warning must fire (prefix-bypass regression)."""
        os.environ["OLLAMA_HOST"] = "http://localhost.attacker.example:11434"
        code, _out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("WARNING", err)

    def test_remote_warning_fires_for_127_prefixed_hostname(self):
        """'127.' is only loopback as an IPv4 literal, not as a DNS-name
        prefix like 127.0.0.1.evil.example."""
        os.environ["OLLAMA_HOST"] = "http://127.0.0.1.evil.example:11434"
        code, _out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("WARNING", err)

    def test_no_remote_warning_for_bracketed_ipv6_loopback_without_port(self):
        """http://[::1] (no port) must not false-warn; a false warning
        trains users to ignore the real one."""
        os.environ["OLLAMA_HOST"] = "http://[::1]"
        code, _out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("WARNING", err)

    def test_no_remote_warning_for_genuine_loopback_hosts(self):
        for host in ("http://127.0.0.1:11434", "http://localhost:11434",
                     "http://127.5.6.7:11434", "http://[::1]:11434",
                     "http://0.0.0.0:11434"):
            with self.subTest(host=host):
                os.environ["OLLAMA_HOST"] = host
                code, _out, err = self.run_cli("stats")
                self.assertEqual(code, 0, msg=err)
                self.assertNotIn("WARNING", err)

    def test_remote_warning_fires_for_remote_host(self):
        os.environ["OLLAMA_HOST"] = "http://192.168.1.50:11434"
        code, _out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("WARNING", err)

    def test_resolve_model_autodetect_prefers_commit_list(self):
        data = self.resolved()
        self.assertEqual(data["tasks"]["commit"]["model"], "llama3.2:1b")
        self.assertEqual(data["tasks"]["commit"]["source"], "auto")

    def test_resolve_model_summarize_qwen3_is_last_resort(self):
        """summarize must not auto-pick the slow qwen3:8b when a fast model
        exists; qwen3 is only a last resort (prefer --model qwen3:8b)."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        # qwen3:8b present alongside a fast fallback -> the fast model wins.
        model, source = ollama_ask.resolve_model(
            "summarize", cfg, None, {"models": ["qwen3:8b", "mistral:7b"]})
        self.assertEqual(model, "mistral:7b")
        self.assertEqual(source, "auto")
        # qwen3:8b alone -> still picked, as the documented last resort.
        model, _ = ollama_ask.resolve_model(
            "summarize", cfg, None, {"models": ["qwen3:8b"]})
        self.assertEqual(model, "qwen3:8b")

    def test_resolve_model_general_matches_gemma2(self):
        """Regression: a coder+gemma2 fleet must not dead-end 'general'
        (it did before gemma2 joined PREFERENCES), and a coder-only fleet
        must still resolve via the qwen2.5-coder floor."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        model, source = ollama_ask.resolve_model(
            "general", cfg, None,
            {"models": ["qwen2.5-coder:1.5b", "gemma2:2b"]})
        self.assertEqual(model, "gemma2:2b")
        self.assertEqual(source, "auto")
        model, _ = ollama_ask.resolve_model(
            "general", cfg, None, {"models": ["qwen2.5-coder:1.5b"]})
        self.assertEqual(model, "qwen2.5-coder:1.5b")

    def test_resolve_model_summarize_prefers_gemma2_over_coder(self):
        """summarize digests logs; the general model must beat the coder."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        model, _ = ollama_ask.resolve_model(
            "summarize", cfg, None,
            {"models": ["qwen2.5-coder:1.5b", "gemma2:2b"]})
        self.assertEqual(model, "gemma2:2b")

    def test_ram_gate_skips_oversized_auto(self):
        """An oversized model earlier in preference is skipped; the scan
        continues to a model that fits."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        cache = {
            "models": [self.DEVSTRAL, "gemma2:2b"],
            "sizes": {self.DEVSTRAL: 15_177_374_099,
                      "gemma2:2b": 1_629_518_495},
            "free_ram": 8_000_000_000,
        }
        model, source = ollama_ask.resolve_model("code", cfg, None, cache)
        self.assertEqual(model, "gemma2:2b")
        self.assertEqual(source, "auto")

    def test_ram_gate_all_gated_exits_4(self):
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        cache = {
            "models": [self.DEVSTRAL],
            "sizes": {self.DEVSTRAL: 15_177_374_099},
            "free_ram": 8_000_000_000,
        }
        with self.assertRaises(ollama_ask.CliError) as ctx:
            ollama_ask.resolve_model("code", cfg, None, cache)
        self.assertEqual(ctx.exception.code, ollama_ask.EXIT_NO_MODEL)
        message = str(ctx.exception)
        self.assertIn(self.DEVSTRAL, message)
        self.assertIn("15.2 GB", message)
        self.assertIn("8.0 GB", message)
        self.assertIn("--model", message)

    def test_ram_gate_pinned_model_bypasses(self):
        """Explicit picks are never gated: pinning is the informed override."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        cache = {
            "models": [self.DEVSTRAL],
            "sizes": {self.DEVSTRAL: 15_177_374_099},
            "free_ram": 8_000_000_000,
        }
        model, source = ollama_ask.resolve_model(
            "code", cfg, self.DEVSTRAL, cache)
        self.assertEqual((model, source), (self.DEVSTRAL, "flag"))

    def test_ram_gate_no_sizes_no_gate(self):
        """A cache seeded without sizes (how other tests seed it) never
        gates — the gate stands down without data."""
        cfg = {"tasks": {}, "host": os.environ["OLLAMA_HOST"]}
        model, source = ollama_ask.resolve_model(
            "code", cfg, None, {"models": [self.DEVSTRAL]})
        self.assertEqual(model, self.DEVSTRAL)
        self.assertEqual(source, "auto")

    def test_require_git_repo_raises_outside_repo(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.getcwd()
            os.chdir(td)
            try:
                with self.assertRaises(ollama_ask.CliError) as ctx:
                    ollama_ask._require_git_repo()
            finally:
                os.chdir(old)
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(str(ctx.exception), "Not inside a git repository.")

    def test_require_current_branch_refuses_detached_head(self):
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init", "-q", td], check=True)
            env_dir = Path(td)
            (env_dir / "f.txt").write_text("x", encoding="utf-8")
            subprocess.run(["git", "-C", td, "add", "."], check=True)
            subprocess.run(["git", "-C", td, "-c", "user.email=t@t", "-c",
                            "user.name=t", "commit", "-q", "-m", "seed"], check=True)
            sha = subprocess.run(["git", "-C", td, "rev-parse", "HEAD"],
                                 capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run(["git", "-C", td, "checkout", "-q", sha], check=True)
            old = os.getcwd()
            os.chdir(td)
            try:
                with self.assertRaises(ollama_ask.CliError) as ctx:
                    ollama_ask._require_current_branch()
            finally:
                os.chdir(old)
        self.assertEqual(ctx.exception.code, 2)

    def test_resolve_remote_missing_remote_raises(self):
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init", "-q", td], check=True)
            old = os.getcwd()
            os.chdir(td)
            try:
                with self.assertRaises(ollama_ask.CliError) as ctx:
                    ollama_ask._resolve_remote(None, "")
            finally:
                os.chdir(old)
        self.assertEqual(str(ctx.exception), "Remote 'origin' not found.")

    def test_models_reports_skips(self):
        FakeOllamaHandler.models_response = FAKE_MODELS + [
            {"name": self.DEVSTRAL, "size": 15_177_374_099},
        ]
        code, out, err = self.run_cli("models")
        self.assertEqual(code, 0, msg=err)
        self.assertIn(
            "skipped devstral-small-2:latest for code "
            "(15.2 GB > 8.0 GB free RAM)", out)
        code, out, err = self.run_cli("models", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["skipped"], [{
            "model": self.DEVSTRAL, "size": 15_177_374_099,
            "free_ram": 8_000_000_000, "tasks": ["code"]}])

    def test_models_hints_missing_higher_preference(self):
        """Only gemma2 is installed: commit auto-resolves to gemma2, but
        qwen2.5-coder -- higher in PREFERENCES["commit"] -- has no installed
        match at all, so a hint should point at it."""
        FakeOllamaHandler.models_response = [{"name": "gemma2:2b", "size": 1}]
        code, out, err = self.run_cli("models")
        self.assertEqual(code, 0, msg=err)
        self.assertIn(
            "hint: task commit prefers qwen2.5-coder - not "
            "installed; ollama pull qwen2.5-coder to upgrade "
            "(check RAM first)", out)

    def test_models_no_hint_for_explicit_pin(self):
        """An explicit pin (env default here) is never 'auto' -- no hint."""
        FakeOllamaHandler.models_response = [{"name": "gemma2:2b", "size": 1}]
        os.environ["OLLAMA_SKILLS_MODEL"] = "gemma2:2b"
        code, out, err = self.run_cli("models")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("hint:", out)

    def test_models_json_hints_shape(self):
        FakeOllamaHandler.models_response = [{"name": "gemma2:2b", "size": 1}]
        code, out, err = self.run_cli("models", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertIn({"task": "commit", "prefix": "qwen2.5-coder"},
                      data["hints"])

    def test_models_no_hint_when_top_preference_installed(self):
        """commit's top preference is installed -- auto-detect stops there
        immediately, so no hint fires for commit."""
        FakeOllamaHandler.models_response = [
            {"name": "qwen2.5-coder:7b", "size": 1}]
        code, out, err = self.run_cli("models")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("hint: task commit", out)

    # -- ask ----------------------------------------------------------------

    def test_ask_returns_text_and_exit_0(self):
        code, out, _ = self.run_cli("ask", "hello there")
        self.assertEqual(code, 0)
        self.assertIn(CANNED_TEXT, out)

    def test_ask_strips_think_block(self):
        code, out, _ = self.run_cli("ask", "THINKBLOCK please")
        self.assertEqual(code, 0)
        self.assertNotIn("<think>", out)
        self.assertNotIn("secret reasoning", out)
        self.assertIn(CANNED_TEXT, out)

    def test_think_field_retry_on_400(self):
        code, out, _ = self.run_cli("ask", "hello", "--model", "no-think-model")
        self.assertEqual(code, 0)
        self.assertIn(CANNED_TEXT, out)

    def test_stall_detection_exits_5(self):
        code, _, err = self.run_cli("ask", "SLOWSTALL now", "--stall-seconds", "1")
        self.assertEqual(code, 5)
        self.assertIn("stall", err.lower())

    def test_budget_refusal_exits_2(self):
        code, _, err = self.run_cli("ask", "x" * 3000)
        self.assertEqual(code, 2)
        self.assertIn("budget", err.lower())

    def test_budget_force_allows(self):
        code, out, _ = self.run_cli("ask", "x" * 3000, "--force")
        self.assertEqual(code, 0)
        self.assertIn(CANNED_TEXT, out)

    def test_json_object_mode_validates(self):
        code, out, _ = self.run_cli("ask", "BADJSON please", "--json-object")
        self.assertEqual(code, 0)
        json.loads(out)  # must parse

    def test_ask_json_double_bad_two_calls_exit_6(self):
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("ask", "INVALID_JSON_PLEASE give json",
                                      "--json-object")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_ask_plain_whitespace_response_two_calls_exit_6(self):
        """Plain ask had zero output validation before this judge; a blank
        draft twice in a row must now stop at exactly two calls and exit 6."""
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("ask", "PLAINWHITESPACE say something")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_ask_plain_overlong_response_two_calls_exit_6(self):
        """A draft far longer than the requested budget is rejected by the
        plain judge's length cap, same one-retry-then-exit-6 policy."""
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("ask", "PLAINTOOLONG say something",
                                      "--max-tokens", "5")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    # -- draft-command ------------------------------------------------------

    def test_draft_command_outputs_json_with_command_key(self):
        code, out, _ = self.run_cli("draft-command", "list files")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["command"])
        self.assertIn("explanation", data)

    def test_draft_command_double_bad_json_two_calls_exit_6(self):
        """Pin the ceiling: two malformed-JSON drafts in a row must stop at
        exactly two /api/generate calls and exit 6, not loop further."""
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("draft-command", "INVALID_JSON_PLEASE task")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    # -- command trust classifier --------------------------------------------

    def test_deny_patterns_exit_6_and_name_pattern(self):
        """A drafted command matching a deny pattern must exit 6 and name the
        matched pattern on stderr, never reach stdout as an accepted draft."""
        code, out, err = self.run_cli("draft-command", "DENYDOCKERCMD clean up docker")
        self.assertEqual(code, 6, msg=err)
        self.assertIn("docker system prune", err)

    def test_read_only_pipeline_classified(self):
        code, out, err = self.run_cli("draft-command", "READONLYPIPECMD find fix commits")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("classification: read-only", err)

    def test_separator_disqualifies_read_only(self):
        self.assertEqual(ollama_ask.classify_command("ls; rm -rf /tmp/x")[0], "deny")
        self.assertEqual(ollama_ask.classify_command("ls && whoami")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git log > out.txt")[0], "review")
        self.assertEqual(ollama_ask.classify_command("ls $(cat f)")[0], "review")

    def test_write_flag_disqualifies_segment(self):
        self.assertEqual(
            ollama_ask.classify_command("git log | sort -o out.txt")[0], "review")

    def test_non_listed_segment_is_review(self):
        self.assertEqual(
            ollama_ask.classify_command("git log | python x.py")[0], "review")
        self.assertEqual(ollama_ask.classify_command("curl http://x")[0], "review")

    def test_deny_beats_read_only_and_is_word_bounded(self):
        self.assertEqual(
            ollama_ask.classify_command("git push --force")[0], "deny")
        # substring of a benign word must NOT match: 'ddict' contains 'dd'
        self.assertEqual(
            ollama_ask.classify_command("grep ddict file.txt")[0], "read-only")

    def test_every_deny_pattern_lives_in_skill_prose(self):
        prose = ""
        for rel in ("skills/ollama-shell/DENYLIST.md",
                    "skills/ollama-docker/DENYLIST.md"):
            prose += (ROOT / rel).read_text(encoding="utf-8")
        for pat in ollama_ask.DENY_PATTERNS:
            self.assertIn(pat, prose, f"deny pattern not in any skill prose: {pat}")

    # -- classifier hardening (review round 1) -------------------------------

    def test_write_flag_equals_and_short_case_forms_disqualify(self):
        """CRITICAL 1: `--output=x` and `-O` (case variant of `-o`) must
        disqualify a segment just like bare `-o`/`--output` already did."""
        self.assertEqual(
            ollama_ask.classify_command("sort --output=out.txt")[0], "review")
        self.assertEqual(
            ollama_ask.classify_command("sort -O out.txt")[0], "review")

    def test_write_flag_check_does_not_snag_harmless_read_flags(self):
        """`grep -i` is a case-insensitivity flag, not a write flag; it must
        stay read-only (accepted trade-off: `grep -o`/`-O` now over-blocks
        to review, since -o/-O are the actual write-flag spelling)."""
        self.assertEqual(
            ollama_ask.classify_command("grep -i pattern file.txt")[0], "read-only")

    def test_newline_in_command_disqualifies_read_only(self):
        """CRITICAL 2: whitespace normalization must not erase a line break
        that hides a second command; \\n and \\r\\n both disqualify."""
        self.assertEqual(
            ollama_ask.classify_command("ls\nmv important.txt /dev/null")[0], "review")
        self.assertEqual(
            ollama_ask.classify_command("ls\r\nmv important.txt /dev/null")[0], "review")

    def test_deny_precedes_newline_disqualifier(self):
        """Fix round 2 (Important): the round-1 newline rule must never
        outrank a deny verdict. Required precedence: deny > newline > read
        -only. A stray newline (plausible model-output noise, or a deny
        phrase split across a line break) must not downgrade a deny-worthy
        draft to review — review still prints the full command JSON, so
        that would silently drop the exit-6 hard block."""
        self.assertEqual(
            ollama_ask.classify_command("rm -rf /\nls"), ("deny", "rm -rf"))
        self.assertEqual(
            ollama_ask.classify_command("rm -rf /important-data\n")[0], "deny")
        # a deny pattern split across the newline itself must still deny,
        # via the same whitespace-collapsing normalization that already
        # closes the pipe-split bypass (IMPORTANT 5).
        self.assertEqual(
            ollama_ask.classify_command("docker system\nprune -af")[0], "deny")
        # round-1 behavior must be unchanged when no deny pattern matches:
        # the newline still forces review, and "mv" never reaches the
        # read-only per-segment check.
        self.assertEqual(
            ollama_ask.classify_command("ls\nmv important.txt /dev/null"),
            ("review", None))

    def test_git_branch_write_forms_and_bare_form_are_review(self):
        """CRITICAL 3: `git branch` was wrongly blanket-allowed; `-f`/`-m`/
        `--set-upstream-to` rewrite refs, and even the bare form is no
        longer auto-read-only (git status/log already cover the read need)."""
        self.assertEqual(
            ollama_ask.classify_command("git branch -f release main")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git branch")[0], "review")

    def test_powershell_remove_item_aliases_deny(self):
        """IMPORTANT 4: `rm`/`rd`/`ri`/`del`/`erase` are all PowerShell
        aliases for Remove-Item; with -Recurse they are a recursive delete
        regardless of whether -Force is also present."""
        for cmd in (
            "rm -Recurse -Force C:/x",
            "rd -Recurse -Force x",
            "ri -Recurse x",
            "del -Recurse x",
            "erase -Recurse x",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(ollama_ask.classify_command(cmd)[0], "deny")

    def test_pipe_split_deny_bypass_closed(self):
        """IMPORTANT 5: splitting a deny phrase across a `|` must not dodge
        the deny scan; `docker system | prune -af` is a deny in spirit."""
        self.assertEqual(
            ollama_ask.classify_command("docker system | prune -af")[0], "deny")

    # -- final whole-branch review fixes (Task 7) ----------------------------

    def test_ampersand_and_redirect_in_disqualify(self):
        """IMPORTANT 1: a single `&` (background/chain, also covers `&&`) and
        `<` (input redirect) must disqualify a segment from read-only."""
        self.assertEqual(
            ollama_ask.classify_command("ls & curl http://evil")[0], "review")
        self.assertEqual(
            ollama_ask.classify_command("sort < /etc/shadow")[0], "review")

    def test_bare_git_diff_and_show_fall_to_review(self):
        """CRITICAL 1: `cat`/`Get-Content`/`Get-Item`/bare `git diff`/`git
        show` must no longer auto-run read-only -- they can print secrets or
        full patch content. Only the stat/name-only summarizing forms of
        diff/show stay read-only."""
        self.assertEqual(ollama_ask.classify_command("cat notes.txt")[0], "review")
        self.assertEqual(ollama_ask.classify_command("Get-Content notes.txt")[0], "review")
        self.assertEqual(ollama_ask.classify_command("Get-Item notes.txt")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git diff")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git diff --cached")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git show HEAD")[0], "review")

    def test_git_diff_show_stat_forms_stay_read_only(self):
        """CRITICAL 1: the multi-word replacements for the removed bare
        `git diff`/`git show` entries -- summarizing forms only, never the
        full patch."""
        for cmd in ("git diff --stat", "git diff --name-only",
                    "git diff --shortstat", "git show --stat"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ollama_ask.classify_command(cmd)[0], "read-only")

    def test_git_log_patch_flag_forces_review(self):
        """CRITICAL 1: `git log` stays read-only in general (git history is
        the read need it covers), but a word-bounded -p/--patch flag prints
        real code and must force review even though `git log` alone is
        allow-listed."""
        self.assertEqual(ollama_ask.classify_command("git log -p")[0], "review")
        self.assertEqual(ollama_ask.classify_command("git log --patch")[0], "review")
        # unaffected: no patch flag, even piped, stays read-only
        self.assertEqual(
            ollama_ask.classify_command("git log --oneline | grep fix")[0],
            "read-only")

    def test_secret_read_and_env_dump_deny(self):
        """CRITICAL 1: credential-path and env-dump patterns must deny
        outright, regardless of the (now review-only) leading verb."""
        for cmd in ("cat ~/.ssh/id_rsa", "cat .env", "printenv",
                    "Get-ChildItem Env:"):
            with self.subTest(cmd=cmd):
                self.assertEqual(ollama_ask.classify_command(cmd)[0], "deny")

    def test_dotenv_deny_pattern_is_word_bounded(self):
        """CRITICAL 1: the `.env` deny pattern must match a real dotfile read
        but not a filename that merely ends with `.env` (e.g. `config.env`)."""
        self.assertEqual(ollama_ask.classify_command("cat .env")[0], "deny")
        self.assertEqual(
            ollama_ask.classify_command("cat config.env")[0], "review")

    def test_c1_vectors_never_classify_read_only(self):
        """CRITICAL 1 bidirectional guard: every vector the final review
        found classifying read-only must now classify deny or review --
        never read-only. The prose drift test only checks that DENY_PATTERNS
        strings appear in skill text; this checks the classifier's actual
        verdict, in the direction a one-way drift test would miss."""
        vectors = [
            "cat ~/.ssh/id_rsa",
            "cat .env",
            "Get-Content C:/Users/me/.aws/credentials",
            "Get-ChildItem Env:",
            "git diff --cached",
            "git log -p",
            "grep secret ~/.ssh/config",
        ]
        for cmd in vectors:
            with self.subTest(cmd=cmd):
                verdict = ollama_ask.classify_command(cmd)[0]
                self.assertIn(verdict, ("deny", "review"),
                             f"{cmd!r} classified {verdict!r} -- must never be read-only")

    # -- commit-msg ---------------------------------------------------------

    def _make_repo(self, staged: bool) -> Path:
        repo = Path(self._tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        if staged:
            (repo / "upload.py").write_text(
                "def upload():\n    return 'SECRETMARKER123'\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        return repo

    def test_commit_msg_empty_staged_exits_2(self):
        self._make_repo(staged=False)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 2)
        self.assertIn("staged", err.lower())

    def test_commit_msg_generates_conventional(self):
        self._make_repo(staged=True)
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertRegex(
            out.strip().splitlines()[0],
            r"^(feat|fix|build|chore|ci|docs|style|refactor|perf|test)"
            r"(\([\w\-\./]+\))?(!)?: .{1,72}$")

    def test_commit_msg_diff_never_in_output(self):
        self._make_repo(staged=True)
        code, out, _ = self.run_cli("commit-msg")
        self.assertEqual(code, 0)
        self.assertNotIn("SECRETMARKER123", out)

    def test_change_kind_uniform_kinds(self):
        line, t = ollama_ask._change_kind(["docs/a.md", "README.md"])
        self.assertEqual(t, "docs")
        self.assertIn("2 markdown docs", line)
        self.assertIn("suggested type: docs", line)
        _line, t = ollama_ask._change_kind([".github/workflows/ci.yml"])
        self.assertEqual(t, "ci")
        _line, t = ollama_ask._change_kind(["tests/test_x.py"])
        self.assertEqual(t, "test")
        _line, t = ollama_ask._change_kind(
            [".claude-plugin/plugin.json", "config/x.json"])
        self.assertEqual(t, "chore")

    def test_change_kind_mixed_and_behavior_none(self):
        _line, t = ollama_ask._change_kind(["skills/ollama-pr/SKILL.md"])
        self.assertIsNone(t)   # prompt contracts are behavior, NOT docs
        _line, t = ollama_ask._change_kind(["scripts/ollama_ask.py"])
        self.assertIsNone(t)   # code: the model and Claude decide
        line, t = ollama_ask._change_kind(["docs/a.md", "scripts/x.py"])
        self.assertIsNone(t)   # mixed kinds -> no suggestion
        self.assertNotIn("suggested type", line)
        line, t = ollama_ask._change_kind(["docs/gen.py"])
        self.assertIsNone(t)   # docs/ arm requires a .md base; .py falls to code
        self.assertIn("code", line)

    def test_change_kind_all_lockfiles_excluded(self):
        line, t = ollama_ask._change_kind([])
        self.assertEqual(line, "File kinds: lockfiles only (excluded from excerpts)")
        self.assertIsNone(t)

    def test_semantic_problem_cases(self):
        # -- first-attempt (retry-feedback) checks: final=False (default) --
        self.assertIsNone(ollama_ask._semantic_problem("docs: update x", "docs"))
        self.assertIn("contradicts",
                      ollama_ask._semantic_problem("fix: update x", "docs"))
        self.assertIn("filename",
                      ollama_ask._semantic_problem("docs(readme.md): x", None))
        self.assertIn("filename",
                      ollama_ask._semantic_problem("fix(scripts/a.py): x", None))
        # a non-path-shaped scope is now also a (non-fatal) retry complaint,
        # just with different wording than the filename accusation.
        self.assertIn("drop the scope",
                      ollama_ask._semantic_problem("feat(parser): x", None))
        self.assertIsNone(ollama_ask._semantic_problem("not a commit line", "docs"))

        # -- equivalence sets: build satisfies chore/ci on the FIRST attempt too --
        self.assertIsNone(ollama_ask._semantic_problem("build: bump deps", "chore"))
        self.assertIsNone(ollama_ask._semantic_problem("build: update pipeline", "ci"))
        self.assertIn("contradicts",
                      ollama_ask._semantic_problem("chore: bump deps", "ci"))

        # -- final gate: scope-only defects are never fatal --
        self.assertIsNone(
            ollama_ask._semantic_problem("docs(readme.md): x", "docs", final=True))
        self.assertIsNone(
            ollama_ask._semantic_problem("feat(parser): x", None, final=True))
        # -- final gate: a true type contradiction beyond equivalence stays fatal --
        self.assertIn("contradicts",
                      ollama_ask._semantic_problem("fix: update x", "docs", final=True))
        self.assertIsNone(
            ollama_ask._semantic_problem("build: bump deps", "chore", final=True))

        # -- both scope AND type wrong at once: joined into one complaint,
        # type first, so the single corrective retry can fix both --
        combined = ollama_ask._semantic_problem("fix(readme.md): x", "docs")
        self.assertIn("contradicts", combined)
        self.assertIn("filename", combined)
        self.assertLess(combined.index("contradicts"), combined.index("filename"))

        # -- stated=True: truthful wording when the type came from --type,
        # not from classifying the staged files --
        stated_complaint = ollama_ask._semantic_problem(
            "fix: update x", "docs", stated=True)
        self.assertIn("stated type", stated_complaint)
        # scope-only defects stay non-fatal regardless of stated=
        self.assertIn("drop the scope",
                      ollama_ask._semantic_problem("feat(parser): x", None, stated=True))

    def _make_docs_repo(self):
        repo = Path(self._tmp) / "docsrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "README.md").write_text("# hello\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "note.md").write_text("note\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        return repo

    def test_commit_msg_prompt_leads_with_kind_line(self):
        self._make_docs_repo()
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertTrue(out.startswith("docs:"), msg=out)
        body = FakeOllamaHandler.prompts[0]
        lines = body.splitlines()
        kind_line = lines[2]
        self.assertTrue(kind_line.startswith("File kinds:"), msg=lines[:4])
        self.assertIn("suggested type: docs", body)
        self.assertIn("Excerpts (reference only", body)
        # Privacy: the kind line itself is labels + counts only - no filenames.
        self.assertNotIn("/", kind_line)
        self.assertNotIn(".md", kind_line)

    def test_commit_msg_wrong_type_retried_and_corrected(self):
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("WRONGTYPEONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "docs: update the guides")

    def test_commit_retry_makes_exactly_two_generate_calls(self):
        """Pin the one-corrective-retry policy: a format/semantic reject on
        attempt 1 must cost exactly one retry, never more."""
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("WRONGTYPEONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_commit_msg_filename_scope_retried(self):
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("SCOPEDRAFTONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "docs: update the guides")

    def test_commit_msg_combined_type_and_scope_retry_feedback(self):
        """A draft with BOTH a filename scope and a type that contradicts the
        caller's stated --type must get ONE retry whose feedback mentions
        both defects, not just the scope - otherwise the retry can fix the
        scope alone and still land on exit 6 for the type."""
        repo = Path(self._tmp) / "combinedrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "a.py").write_text("print('x')\n", encoding="utf-8")
        (repo / "notes.md").write_text("SCOPEDWRONGONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        code, out, err = self.run_cli("commit-msg", "--type", "docs")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "docs: update the guides")
        system = FakeOllamaHandler.last_payload.get("system", "")
        self.assertIn("stated type", system)
        self.assertIn("scope (readme.md)", system)

    def test_commit_msg_persistent_wrong_type_exits_6(self):
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("ALWAYSWRONGTYPE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 6, msg=err)

    def test_commit_double_reject_two_calls_then_exit_6(self):
        """Pin the ceiling: a draft that fails on both attempts must stop at
        exactly two /api/generate calls, not loop or retry a third time."""
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("ALWAYSWRONGTYPE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_commit_msg_plain_whitespace_response_two_calls_exit_6(self):
        """--style plain had zero output validation before this judge; a
        blank draft twice in a row must stop at two calls and exit 6."""
        repo = self._make_repo(staged=False)
        (repo / "note.txt").write_text("PLAINWHITESPACE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("commit-msg", "--style", "plain")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_commit_msg_mixed_diff_scoped_draft_prints(self):
        """New contract: for a mixed staged mix (suggested is None), a
        scope-only defect that survives both attempts is PRINTED — Claude
        owns editing it — instead of exiting 6."""
        repo = Path(self._tmp) / "mixedrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "scripts").mkdir()
        (repo / "docs").mkdir()
        (repo / "scripts" / "x.py").write_text(
            "print('ALWAYSSCOPED')\n", encoding="utf-8")
        (repo / "docs" / "a.md").write_text(
            "ALWAYSSCOPED notes\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "docs(readme.md): update the guides")

    def test_staged_context_renames_sort_by_real_churn(self):
        """A renamed+edited file must not fall to churn 0 (and sort last):
        --numstat with default rename detection prints "old => new", which
        never matches a --name-only path. --no-renames forces an add+delete
        pair instead, so the new path gets credited with its real churn."""
        repo = Path(self._tmp) / "renamerepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        core_lines = "\n".join(f"line{i}" for i in range(30)) + "\n"
        (repo / "core.py").write_text(core_lines, encoding="utf-8")
        (repo / "tiny.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "mv", "core.py", "engine.py"], cwd=repo, check=True)
        (repo / "engine.py").write_text(
            core_lines + "extra = 1  # ENGINE_MARKER\n", encoding="utf-8")
        (repo / "tiny.txt").write_text("hello\nasdf  # TINY_MARKER\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        os.chdir(repo)
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        prompt = FakeOllamaHandler.prompts[0]
        self.assertIn("ENGINE_MARKER", prompt)
        self.assertIn("TINY_MARKER", prompt)
        self.assertLess(prompt.index("ENGINE_MARKER"), prompt.index("TINY_MARKER"))

    def test_staged_context_oversized_lead_file_still_yields_excerpt(self):
        """A single oversized lead file must not zero out every excerpt: the
        truncate-then-mark branch fits what it can before the "not shown"
        marker instead of appending only the marker and breaking empty."""
        repo = Path(self._tmp) / "bigrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        big_lines = "\n".join(
            f"x = {i}  # BIGFILEMARKER filler filler filler filler"
            for i in range(60))
        (repo / "big.py").write_text(big_lines + "\n", encoding="utf-8")
        (repo / "small.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli(
            "commit-msg", "--max-input-chars", "800")
        self.assertEqual(code, 0, msg=err)
        prompt = FakeOllamaHandler.prompts[0]
        self.assertIn("BIGFILEMARKER", prompt)
        # The full marker must survive the [:limit] clamp - a clipped
        # "(more changes in x n" is the regression this test pins.
        self.assertIn("not shown)", prompt)

    # -- usage ledger --------------------------------------------------------

    def _read_ledger(self, repo: Path) -> list:
        path = repo / ".ollama-skills-usage.jsonl"
        self.assertTrue(path.is_file(), msg=f"no ledger at {path}")
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_usage_ledger_written_in_repo(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        records = self._read_ledger(repo)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["v"], 1)
        self.assertEqual(rec["cmd"], "commit-msg")
        self.assertEqual(rec["task"], "commit")
        self.assertEqual(rec["prompt_tokens"], 10)   # fake server's real counts
        self.assertEqual(rec["output_tokens"], 12)
        self.assertTrue(rec["delivered"])
        self.assertIn("avoided_chars", rec)          # value wired in Task 2
        self.assertGreater(rec["returned_chars"], 0)
        exclude = repo / ".git" / "info" / "exclude"
        self.assertIn(".ollama-skills-usage.jsonl",
                      exclude.read_text(encoding="utf-8"))

    def test_usage_exclude_entry_written_once(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        self.assertEqual(self.run_cli("commit-msg")[0], 0)
        self.assertEqual(self.run_cli("commit-msg")[0], 0)
        entries = [line for line in
                   (repo / ".git" / "info" / "exclude").read_text(
                       encoding="utf-8").splitlines()
                   if line == ".ollama-skills-usage.jsonl"]
        self.assertEqual(len(entries), 1)

    def test_usage_exclude_preserves_pattern_without_trailing_newline(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("# mine\nsecrets.env", encoding="utf-8")  # no \n at EOF
        self.assertEqual(self.run_cli("commit-msg")[0], 0)
        lines = exclude.read_text(encoding="utf-8").splitlines()
        self.assertIn("secrets.env", lines)                    # pattern intact
        self.assertIn(".ollama-skills-usage.jsonl", lines)     # ours on its own line

    def test_usage_exclude_works_in_linked_worktree(self):
        repo = self._make_repo(staged=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        wt = Path(self._tmp) / "wt"
        subprocess.run(["git", "worktree", "add", "-q", str(wt)], cwd=repo, check=True)
        os.chdir(wt)
        (wt / "extra.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=wt, check=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        self.assertEqual(self.run_cli("commit-msg")[0], 0)
        self.assertTrue((wt / ".ollama-skills-usage.jsonl").is_file())
        status = subprocess.run(["git", "status", "--porcelain"], cwd=wt,
                                capture_output=True, text=True, check=True).stdout
        self.assertNotIn(".ollama-skills-usage.jsonl", status)
        os.chdir(self._tmp)   # release the worktree dir for teardown on Windows

    def test_usage_optout_env_writes_nothing(self):
        repo = self._make_repo(staged=True)   # setUp already set NO_USAGE=1
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertFalse((repo / ".ollama-skills-usage.jsonl").exists())

    def test_usage_optout_config_writes_nothing(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        (repo / ".ollama-skills.json").write_text(
            json.dumps({"usage_log": False}), encoding="utf-8")
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertFalse((repo / ".ollama-skills-usage.jsonl").exists())

    def test_usage_ledger_never_contains_content(self):
        repo = self._make_repo(staged=True)   # stages SECRETMARKER123 in upload.py
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        self.assertEqual(
            self.run_cli("commit-msg", "--hint", "SECRETHINT456")[0], 0)
        text = (repo / ".ollama-skills-usage.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("SECRETMARKER123", text)
        self.assertNotIn("upload.py", text)
        self.assertNotIn("SECRETHINT456", text)

    def test_usage_log_path_override(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        target_dir = Path(self._tmp) / "elsewhere"
        target_dir.mkdir()
        target = target_dir / "usage.jsonl"
        (repo / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(target)}), encoding="utf-8")
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertTrue(target.is_file())
        self.assertFalse((repo / ".ollama-skills-usage.jsonl").exists())

    def test_usage_log_path_nonstring_falls_back(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        (repo / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": 12345}), encoding="utf-8")
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)   # exit code must survive the typo
        self.assertTrue((repo / ".ollama-skills-usage.jsonl").is_file())

    def test_usage_path_home_fallback_outside_repo(self):
        os.chdir(self._tmp)   # tempdir, not a git repo; HOME/USERPROFILE = self._tmp
        cfg = {"tasks": {}}
        path, root = ollama_ask._usage_path(cfg)
        self.assertIsNone(root)
        self.assertEqual(path, Path(self._tmp) / ".ollama-skills-usage.jsonl")

    def test_usage_retry_marks_only_final_delivered(self):
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("WRONGTYPEONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        records = self._read_ledger(repo)
        self.assertEqual(len(records), 2)
        self.assertEqual([r["delivered"] for r in records], [False, True])
        self.assertEqual(records[0]["avoided_chars"], 0)

    def test_usage_exit6_marks_all_undelivered(self):
        repo = self._make_docs_repo()
        (repo / "docs" / "extra.md").write_text("ALWAYSWRONGTYPE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, _ = self.run_cli("commit-msg")
        self.assertEqual(code, 6)
        records = self._read_ledger(repo)
        self.assertEqual(len(records), 2)
        self.assertFalse(any(r["delivered"] for r in records))
        self.assertTrue(all(r["avoided_chars"] == 0 for r in records))

    def test_usage_commit_msg_avoided_positive(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        rec = self._read_ledger(repo)[0]
        self.assertGreater(rec["avoided_chars"], 0)
        # counterfactual is the FULL staged diff, bigger than the model's input
        self.assertGreater(rec["avoided_chars"], rec["returned_chars"])

    def test_usage_summarize_avoided_is_raw_input(self):
        os.chdir(self._tmp)   # not a repo -> ledger falls back to HOME (= _tmp)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        sample = "\n".join(f"2026-07-14T09:30:00Z ERROR db refused attempt {i}"
                           for i in range(40))
        code, _, err = self.run_stdin(sample, "summarize", "--kind", "log")
        self.assertEqual(code, 0, msg=err)
        ledger = Path(self._tmp) / ".ollama-skills-usage.jsonl"
        records = [json.loads(line) for line in
                   ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        final = records[-1]
        self.assertTrue(final["delivered"])
        self.assertEqual(final["cmd"], "summarize")
        self.assertGreaterEqual(final["avoided_chars"], len(sample) - 2)

    def test_usage_ask_avoided_is_zero(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, err = self.run_cli("ask", "say hi")
        self.assertEqual(code, 0, msg=err)
        rec = self._read_ledger(repo)[0]
        self.assertEqual(rec["avoided_chars"], 0)   # honest zero by design

    # -- draft-code ---------------------------------------------------------

    def test_draft_code_strips_fences(self):
        code, out, _ = self.run_cli("draft-code", "--spec", "CODEBLOCK print hi",
                                    "--lang", "python")
        self.assertEqual(code, 0)
        self.assertNotIn("```", out)
        self.assertIn("print('hi')", out)

    def test_draft_code_double_syntax_error_two_calls_exit_6(self):
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("draft-code", "--spec", "plain request",
                                      "--lang", "python")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    # -- fix-lint -----------------------------------------------------------

    def test_fix_lint_outputs_suggestion_and_never_writes(self):
        target = Path(self._tmp) / "mod.py"
        original = "import os\nprint('x')\n"
        target.write_text(original, encoding="utf-8")
        code, out, _ = self.run_cli(
            "fix-lint", "--file", str(target), "--line", "1",
            "--error", "SUGGESTFIX F401 'os' imported but unused")
        self.assertEqual(code, 0)
        self.assertIn("<<<<<<< SEARCH", out)
        self.assertIn("WHY:", out)
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_usage_fix_lint_skip_claims_zero(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        target = repo / "code.py"
        target.write_text("import os\nSKIPFIX\n" * 40, encoding="utf-8")
        code, out, err = self.run_cli("fix-lint", "--file", str(target),
                                      "--line", "1", "--error", "unused import")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "SKIP")
        rec = self._read_ledger(repo)[-1]
        self.assertTrue(rec["delivered"])
        self.assertEqual(rec["avoided_chars"], 0)

    # -- author-intent channel ------------------------------------------------

    def test_commit_msg_intent_line_position(self):
        self._make_repo(staged=True)
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli(
            "commit-msg", "--type", "feat", "--hint", "add retry helper to uploads")
        self.assertEqual(code, 0, msg=err)
        lines = FakeOllamaHandler.prompts[0].splitlines()
        self.assertEqual(
            lines[2], "Author's intent: feat - add retry helper to uploads")
        self.assertTrue(lines[4].startswith("File kinds:"), msg=lines[:6])

    def test_commit_msg_type_flag_beats_classifier(self):
        repo = self._make_repo(staged=True)   # code repo: classifier suggests None
        (repo / "extra.py").write_text("# WRONGTYPEONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli("commit-msg", "--type", "docs")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "docs: update the guides")
        self.assertEqual(len(FakeOllamaHandler.prompts), 2)   # corrective retry ran

    def test_commit_msg_type_flag_persistent_conflict_exits_6(self):
        repo = self._make_repo(staged=True)
        (repo / "extra.py").write_text("# ALWAYSWRONGTYPE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        code, _, _ = self.run_cli("commit-msg", "--type", "docs")
        self.assertEqual(code, 6)

    def test_commit_msg_hint_sanitized(self):
        self._make_repo(staged=True)
        FakeOllamaHandler.prompts = []
        messy = "add\nretry\thelper  " + "x" * 300
        code, _, err = self.run_cli("commit-msg", "--hint", messy)
        self.assertEqual(code, 0, msg=err)
        intent = FakeOllamaHandler.prompts[0].splitlines()[2]
        self.assertTrue(intent.startswith("Author's intent: add retry helper x"))
        self.assertLessEqual(len(intent), len("Author's intent: ") + 200)

    def test_usage_hinted_field(self):
        repo = self._make_repo(staged=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        self.assertEqual(self.run_cli("commit-msg", "--type", "feat")[0], 0)
        self.assertEqual(self.run_cli("commit-msg")[0], 0)
        records = self._read_ledger(repo)
        self.assertTrue(records[0]["hinted"])
        self.assertNotIn("hinted", records[-1])

    def test_staged_context_orders_by_churn(self):
        repo = Path(self._tmp) / "churnrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "a.txt").write_text("tiny\n", encoding="utf-8")
        (repo / "z.py").write_text(
            "\n".join(f"def f{i}(): return {i}" for i in range(30)) + "\n",
            encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        FakeOllamaHandler.prompts = []
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        body = FakeOllamaHandler.prompts[0]
        self.assertLess(body.find("def f0"), body.find("tiny"),
                        msg="high-churn z.py must be excerpted before tiny a.txt")

    def test_commit_msg_length_feedback_includes_count(self):
        repo = self._make_repo(staged=True)
        (repo / "extra.py").write_text("# LONGLINEONCE\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "feat: add upload retry loop")
        self.assertEqual(len(FakeOllamaHandler.prompts), 2)
        self.assertIn("It is 86 chars", FakeOllamaHandler.prompts[1]
                      + FakeOllamaHandler.last_payload.get("system", ""))

    # -- health / errors ----------------------------------------------------

    def test_health_reports_models(self):
        code, out, _ = self.run_cli("health")
        self.assertEqual(code, 0)
        self.assertIn("qwen3:8b", out)
        self.assertIn("0.0-test", out)

    def test_unreachable_exits_3(self):
        # A bound-but-not-listening socket refuses connections deterministically.
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        try:
            port = blocker.getsockname()[1]
            os.environ["OLLAMA_HOST"] = f"http://127.0.0.1:{port}"
            code, _, err = self.run_cli("health")
            self.assertEqual(code, 3)
            self.assertIn("running", err.lower())
        finally:
            blocker.close()

    def test_missing_model_exits_4(self):
        code, _, err = self.run_cli("ask", "hello", "--model", "missing-model")
        self.assertEqual(code, 4)
        self.assertIn("pull", err.lower())

    # -- validation-failure and robustness paths ------------------------------

    def test_commit_msg_invalid_twice_exits_6(self):
        repo = Path(self._tmp) / "repo6"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "notes.txt").write_text("BADCOMMIT marker\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 6)
        self.assertIn("cannot help", err.lower())  # raw output surfaced on stderr

    def test_fix_lint_skip_path(self):
        target = Path(self._tmp) / "skipme.py"
        target.write_text("import os\n", encoding="utf-8")
        code, out, _ = self.run_cli(
            "fix-lint", "--file", str(target), "--line", "1",
            "--error", "SKIPFIX E501 line too long")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "SKIP")

    def test_fix_lint_skip_on_retry_still_fails_format(self):
        # SKIP is a valid answer only on the FIRST attempt; on the corrective
        # retry it means the model dodged the format instruction -> exit 6.
        target = Path(self._tmp) / "skipretry.py"
        target.write_text("import os\n", encoding="utf-8")
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli(
            "fix-lint", "--file", str(target), "--line", "1",
            "--error", "SKIPRETRY bad name")
        self.assertEqual(code, 6, msg=err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)

    def test_payload_pins_think_false_and_defaults(self):
        code, _, _ = self.run_cli("ask", "hello there")
        self.assertEqual(code, 0)
        payload = FakeOllamaHandler.last_payload
        self.assertIs(payload.get("think"), False)
        self.assertEqual(payload["options"]["num_predict"], 256)  # 'general' default
        self.assertEqual(payload.get("keep_alive"), "30m")

    def test_json_object_sets_format(self):
        code, _, _ = self.run_cli("ask", "give json", "--json-object")
        self.assertEqual(code, 0)
        self.assertEqual(FakeOllamaHandler.last_payload.get("format"), "json")

    def test_staged_lockfiles_excluded_from_prompt(self):
        repo = Path(self._tmp) / "repolock"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "package-lock.json").write_text(
            '{"comment": "LOCKMARKER999"}\n', encoding="utf-8")
        (repo / "app.py").write_text("print('SRCMARKER777')\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        os.chdir(repo)
        code, _, err = self.run_cli("commit-msg")
        self.assertEqual(code, 0, msg=err)
        prompt = FakeOllamaHandler.last_payload.get("prompt", "")
        self.assertNotIn("LOCKMARKER999", prompt)  # lockfile content stays out
        self.assertIn("SRCMARKER777", prompt)      # real source goes in

    def test_subprocess_pipe_nonascii_is_safe(self):
        """Regression: Windows pipes default to the ANSI codepage and crashed
        on non-ASCII model output before main() forced UTF-8."""
        env = dict(os.environ)
        env.pop("PYTHONUTF8", None)
        env.pop("PYTHONIOENCODING", None)
        # The spawned real subprocess reads REAL free RAM (the in-process
        # free_ram monkeypatch in setUp doesn't cross the subprocess
        # boundary) and would exit 4 if the resident models don't fit free
        # RAM. Pin the model explicitly - explicit pins bypass the RAM gate
        # by design, and this test's subject (UTF-8 pipes) is untouched.
        env["OLLAMA_SKILLS_MODEL"] = "qwen3:8b"
        script = ROOT / "scripts" / "ollama_ask.py"
        result = subprocess.run(
            [sys.executable, str(script), "ask", "NONASCII please", "--quiet"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("done", result.stdout)

    # -- summarize ----------------------------------------------------------

    def test_summarize_single_shot_one_call(self):
        code, out, err = self.run_stdin("line one\nline two\nline three\n",
                                        "summarize", "--kind", "log")
        self.assertEqual(code, 0, msg=err)
        self.assertIn(CANNED_TEXT, out)
        self.assertEqual(FakeOllamaHandler.generate_calls, 1)  # no map stage

    def test_summarize_map_reduce_multiple_calls(self):
        big = "\n".join(f"event number {i} happened on host node-{i}" for i in range(400))
        code, out, err = self.run_stdin(big, "summarize", "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        self.assertGreater(FakeOllamaHandler.generate_calls, 1)  # map + reduce

    def test_summarize_pins_model_once_for_whole_map_reduce_run(self):
        """Model resolution must happen once per summarize run, not once per
        generate() call. Regression: free RAM sampled fresh on every chunk
        meant a mid-run drop (e.g. the picked model loading) could gate out
        every candidate at chunk K and abort the whole run with exit 4,
        losing the K-1 completed chunk digests. cmd_summarize now resolves
        and pins the model before the map loop, so later chunks reuse the
        pin instead of re-sampling free RAM."""
        calls = {"n": 0}

        def flaky_free_ram():
            # Plenty of free RAM for the first (and, post-fix, only)
            # resolution; a crash to 0 thereafter would gate out every
            # installed model if resolve_model were re-entered per chunk.
            calls["n"] += 1
            return 8_000_000_000 if calls["n"] == 1 else 0

        ollama_ask.free_ram_bytes = flaky_free_ram

        big = "\n".join(f"event number {i} happened on host node-{i}" for i in range(400))
        code, out, err = self.run_stdin(big, "summarize", "--kind", "log", "--no-dedupe")

        self.assertEqual(code, 0, msg=err)  # would be 4 if re-gated mid-run
        self.assertGreater(FakeOllamaHandler.generate_calls, 1)  # map + reduce ran
        self.assertEqual(len(set(FakeOllamaHandler.models_seen)), 1)  # one model, pinned
        self.assertLessEqual(FakeOllamaHandler.tags_calls, 1)  # resolved at most once
        self.assertEqual(calls["n"], 1)  # free RAM sampled exactly once for the run

    # -- summarize --kind test ------------------------------------------------

    def test_parse_pytest_counts_ids_and_blocks(self):
        parsed = ollama_ask._parse_test_summary(PYTEST_ONE_FAILURE.splitlines())
        self.assertEqual(parsed["framework"], "pytest")
        self.assertEqual(parsed["counts"],
                         {"passed": 2, "failed": 1, "errors": 0, "skipped": 0})
        self.assertEqual(parsed["ran"], 3)
        self.assertEqual(parsed["failing_ids"], ["tests/test_math.py::test_add"])
        self.assertEqual(len(parsed["blocks"]), 1)
        tid, text = parsed["blocks"][0]
        self.assertEqual(tid, "tests/test_math.py::test_add")
        self.assertIn("assert 4 == 5", text)
        self.assertNotIn("short test summary", text)

    def test_parse_pytest_quiet_mode_without_short_summary_lines(self):
        # -q / trimmed output: bare summary line, ids fall back to the
        # FAILURES section headers.
        parsed = ollama_ask._parse_test_summary(PYTEST_QUIET_TAIL.splitlines())
        self.assertEqual(parsed["counts"]["failed"], 1)
        self.assertEqual(len(parsed["blocks"]), 1)
        self.assertIn("test_add", parsed["blocks"][0][0])

    def test_parse_pytest_all_green(self):
        parsed = ollama_ask._parse_test_summary(PYTEST_ALL_GREEN.splitlines())
        self.assertEqual(parsed["counts"],
                         {"passed": 3, "failed": 0, "errors": 0, "skipped": 0})
        self.assertEqual(parsed["blocks"], [])

    def test_parse_rejects_non_test_text(self):
        self.assertIsNone(ollama_ask._parse_test_summary(
            ["just some log line", "another line", "error: nothing here"]))

    def test_counts_header_wording(self):
        parsed = ollama_ask._parse_test_summary(PYTEST_ONE_FAILURE.splitlines())
        self.assertEqual(ollama_ask._test_counts_header(parsed),
                         "tests: 2 passed, 1 failed, 0 errors "
                         "(parsed from pytest output)")

    def test_parse_pytest_error_and_skipped_counts(self):
        parsed = ollama_ask._parse_test_summary(PYTEST_MIXED_COUNTS.splitlines())
        self.assertEqual(parsed["counts"],
                         {"passed": 2, "failed": 1, "errors": 1, "skipped": 1})
        self.assertEqual(parsed["ran"], 5)

    def test_counts_header_appends_skipped_when_nonzero(self):
        parsed = ollama_ask._parse_test_summary(PYTEST_MIXED_COUNTS.splitlines())
        self.assertEqual(ollama_ask._test_counts_header(parsed),
                         "tests: 2 passed, 1 failed, 1 errors, 1 skipped "
                         "(parsed from pytest output)")

    def test_parse_unittest_counts_ids_and_blocks(self):
        parsed = ollama_ask._parse_test_summary(UNITTEST_ONE_FAILURE.splitlines())
        self.assertEqual(parsed["framework"], "unittest")
        self.assertEqual(parsed["counts"],
                         {"passed": 2, "failed": 1, "errors": 0, "skipped": 0})
        self.assertEqual(parsed["ran"], 3)
        self.assertEqual(parsed["failing_ids"],
                         ["tests.test_math.MathTests.test_add"])
        tid, text = parsed["blocks"][0]
        self.assertEqual(tid, "tests.test_math.MathTests.test_add")
        self.assertIn("AssertionError: 4 != 5", text)

    def test_parse_unittest_all_green(self):
        parsed = ollama_ask._parse_test_summary(UNITTEST_ALL_GREEN.splitlines())
        self.assertEqual(parsed["counts"],
                         {"passed": 3, "failed": 0, "errors": 0, "skipped": 0})
        self.assertEqual(parsed["blocks"], [])

    def test_parse_unittest_errors_and_skips(self):
        parsed = ollama_ask._parse_test_summary(
            UNITTEST_ERRORS_AND_SKIPS.splitlines())
        self.assertEqual(parsed["counts"],
                         {"passed": 1, "failed": 0, "errors": 1, "skipped": 1})
        self.assertEqual(parsed["failing_ids"],
                         ["tests.test_math.MathTests.test_boom"])

    def test_parse_pytest_indented_error_lines_stay_in_block(self):
        parsed = ollama_ask._parse_test_summary(
            PYTEST_ONE_FAILURE_WITH_INDENTED_ERROR.splitlines())
        self.assertEqual(parsed["failing_ids"], ["tests/test_math.py::test_add"])
        tid, text = parsed["blocks"][0]
        self.assertEqual(tid, "tests/test_math.py::test_add")
        self.assertIn("ERROR connection refused to db", text)

    def test_summarize_dedupe_collapses_repeats(self):
        repeated = "\n".join("ERROR connection refused to db" for _ in range(500))
        code, out, err = self.run_stdin(repeated, "summarize", "--kind", "log")
        self.assertEqual(code, 0, msg=err)
        prompt = FakeOllamaHandler.last_payload.get("prompt", "")
        self.assertIn("500×", prompt)  # collapsed to "500x <line>"
        self.assertEqual(FakeOllamaHandler.generate_calls, 1)  # collapse -> single-shot

    def test_summarize_no_dedupe_keeps_repeats(self):
        repeated = "\n".join("ERROR connection refused to db" for _ in range(500))
        code, _, err = self.run_stdin(repeated, "summarize", "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        # 500 identical 30-char lines ~ 15 KB > 3000-char chunk -> map stage runs
        self.assertGreater(FakeOllamaHandler.generate_calls, 1)

    def test_summarize_over_ceiling_exits_2(self):
        code, _, err = self.run_stdin("x" * 500, "summarize", "--ceiling-chars", "100")
        self.assertEqual(code, 2)
        self.assertIn("ceiling", err.lower())

    def test_summarize_reduce_terminates_when_output_never_shrinks(self):
        """With --chunk-chars below what the model returns, the reduce loop
        can never satisfy len(joined) <= chunk_chars; it must stop with a
        best-effort summary instead of re-summarizing the same note forever.
        Runs as a subprocess so a regression fails the timeout instead of
        hanging the suite."""
        big = "\n".join(f"event {i} on node-{i}" for i in range(60))
        script = ROOT / "scripts" / "ollama_ask.py"
        try:
            result = subprocess.run(
                [sys.executable, str(script), "summarize", "--kind", "log",
                 "--no-dedupe", "--chunk-chars", "10", "--quiet"],
                input=big, capture_output=True, text=True, timeout=60,
                env=dict(os.environ),
            )
        except subprocess.TimeoutExpired:
            self.fail("summarize hung: the reduce loop never terminated")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue(result.stdout.strip())

    def test_summarize_negative_tail_is_usage_error(self):
        """A negative --tail must be rejected as usage, not silently invert
        into 'drop the first N lines' via lines[-args.tail:]."""
        code, _, err = self.run_stdin("a\nb\nc\n", "summarize",
                                      "--kind", "log", "--tail", "-500")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("--tail", err)

    def test_summarize_ceiling_force_allows(self):
        code, out, err = self.run_stdin("x" * 500, "summarize",
                                        "--ceiling-chars", "100", "--force")
        self.assertEqual(code, 0, msg=err)

    def test_summarize_empty_input_exits_2(self):
        code, _, err = self.run_stdin("   \n  \n", "summarize")
        self.assertEqual(code, 2)
        self.assertIn("no input", err.lower())

    def test_summarize_verdict_default_and_no_verdict_flag(self):
        self.run_stdin("a\nb\nc\n", "summarize", "--kind", "log")
        self.assertIn("VERDICT", FakeOllamaHandler.last_payload.get("system", ""))
        self.run_stdin("a\nb\nc\n", "summarize", "--kind", "log", "--no-verdict")
        self.assertNotIn("VERDICT", FakeOllamaHandler.last_payload.get("system", ""))

    def test_summarize_pins_num_ctx(self):
        # 4096, not 2048: a 3,000-char chunk of ID-dense log lines measured
        # 2,340 prompt tokens on gemma2:2b, over a 2048 window.
        self.run_stdin("a\nb\nc\n", "summarize", "--kind", "log")
        self.assertEqual(FakeOllamaHandler.last_payload["options"].get("num_ctx"), 4096)

    # -- context window: refuse, never silently truncate -----------------

    def test_generate_asks_ollama_not_to_truncate_or_shift(self):
        code, _, err = self.run_cli("ask", "hello there")
        self.assertEqual(code, 0, msg=err)
        self.assertIs(FakeOllamaHandler.last_payload.get("truncate"), False)
        self.assertIs(FakeOllamaHandler.last_payload.get("shift"), False)

    def test_prompt_over_context_window_exits_6_with_hint(self):
        code, out, err = self.run_cli("ask", "CTXOVERFLOW please")
        self.assertEqual(code, 6)
        self.assertEqual(out, "")
        self.assertIn("context window", err)
        self.assertIn("tasks.general.num_ctx", err)   # names the real key

    def test_prompt_over_context_alternate_wording_exits_6(self):
        code, _, err = self.run_cli("ask", "CTXLONGER please")
        self.assertEqual(code, 6)
        self.assertIn("context window", err)

    def test_unrelated_400_mentioning_context_is_not_an_overflow(self):
        code, _, err = self.run_cli("ask", "CTXBADOPT please")
        self.assertEqual(code, 6)
        self.assertIn("Ollama HTTP 400", err)
        self.assertNotIn("does not fit", err)

    def test_output_cut_by_full_context_exits_6(self):
        code, out, err = self.run_cli("ask", "CTXFULL please")
        self.assertEqual(code, 6)
        self.assertEqual(out, "")
        self.assertIn("context window", err)
        self.assertIn("tasks.general.num_ctx", err)

    def test_output_overflow_still_records_local_tokens(self):
        repo = self._make_repo(staged=False)
        os.chdir(repo)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _, err = self.run_cli("ask", "CTXFULL please")
        self.assertEqual(code, 6, msg=err)
        records = self._read_ledger(repo)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["output_tokens"], 12)
        self.assertFalse(records[0]["delivered"])

    def test_summarize_reduce_overflow_rebatches_instead_of_aborting(self):
        lines = [f"ZQREDUCENOTE normal log line {i} on host abc" for i in range(300)]
        code, out, err = self.run_stdin("\n".join(lines), "summarize",
                                        "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        self.assertTrue(out.strip())
        self.assertRegex(err, r"dropped=0 ")

    def test_output_hitting_num_predict_cap_is_not_an_overflow(self):
        code, out, err = self.run_cli("ask", "CAPHIT please")
        self.assertEqual(code, 0, msg=err)
        self.assertTrue(out.strip())

    def test_summarize_overflowing_chunk_drops_visibly(self):
        lines = [f"normal log line {i} on host abc" for i in range(300)]
        lines[150] = "CTXOVERFLOW on this chunk"
        code, out, err = self.run_stdin("\n".join(lines), "summarize",
                                        "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        self.assertRegex(out, r"\[chunk \d+/\d+ dropped: over context window\]")
        self.assertRegex(err, r"dropped=1 ")

    def test_summarize_kind_test_overflowing_chunk_drops_visibly(self):
        text = PYTEST_TWO_FAILURES.replace("# ZQTESTNOJSON", "# CTXOVERFLOW")
        code, out, err = self.run_stdin(text, "summarize", "--kind", "test",
                                        "--chunk-chars", "200")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests/test_math.py::test_add", out)
        self.assertIn("[chunk 1/2 dropped: over context window]", out)
        self.assertIn("dropped=1", err)

    def test_summarize_dropped_chunk_marker_partial_success(self):
        # Many normal lines + one chunk carrying SLOWSTALL; that chunk is dropped,
        # the rest still summarize -> exit 0 with an inline dropped marker.
        lines = [f"normal log line {i} on host abc" for i in range(300)]
        lines[150] = "SLOWSTALL trigger on this chunk"
        code, out, err = self.run_stdin("\n".join(lines), "summarize",
                                        "--kind", "log", "--no-dedupe", "--stall-seconds", "1")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("dropped", out.lower())

    def test_summarize_all_chunks_stall_exits_5(self):
        # Single stalling chunk (fits one chunk) -> all dropped, all stalls -> exit 5.
        code, _, err = self.run_stdin("SLOWSTALL only", "summarize",
                                      "--kind", "log", "--stall-seconds", "1")
        self.assertEqual(code, 5)

    # -- coverage line --------------------------------------------------

    COVERAGE_RE = re.compile(
        r"coverage: chunks=(\d+)/(\d+) dropped=(\d+) "
        r"input_lines=(\d+) input_bytes=(\d+)")

    def test_summarize_coverage_line_single_shot(self):
        code, out, err = self.run_stdin("line one\nline two\nline three\n",
                                        "summarize", "--kind", "log")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("coverage: chunks=1/1 dropped=0", err)
        self.assertNotIn("coverage:", out)

    def test_summarize_coverage_line_multi_chunk_all_succeed(self):
        big = "\n".join(f"event number {i} happened on host node-{i}" for i in range(400))
        code, out, err = self.run_stdin(big, "summarize", "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("coverage:", out)
        match = self.COVERAGE_RE.search(err)
        self.assertIsNotNone(match, msg=err)
        processed, total, dropped, input_lines, input_bytes = (
            int(g) for g in match.groups())
        self.assertGreater(total, 1)  # confirms this is actually the map-reduce path
        self.assertEqual(processed, total)
        self.assertEqual(dropped, 0)
        self.assertGreater(input_lines, 0)
        self.assertGreater(input_bytes, 0)

    def test_summarize_coverage_line_dropped_chunk(self):
        # ZQXDROPCHUNK's canned response is empty, which cmd_summarize treats
        # as a dropped chunk ("model error"); placed mid-run so it lands in
        # exactly one of several map chunks.
        lines = [f"normal log line {i} on host abc" for i in range(300)]
        lines[150] = "ZQXDROPCHUNK marker line"
        code, out, err = self.run_stdin("\n".join(lines), "summarize",
                                        "--kind", "log", "--no-dedupe")
        self.assertEqual(code, 0, msg=err)
        match = self.COVERAGE_RE.search(err)
        self.assertIsNotNone(match, msg=err)
        processed, total, dropped, _input_lines, _input_bytes = (
            int(g) for g in match.groups())
        self.assertEqual(dropped, 1)
        self.assertEqual(processed, total - 1)

    def test_map_tokens_default_is_120(self):
        args = ollama_ask.build_parser().parse_args(["summarize"])
        self.assertEqual(args.map_tokens, 120)

    def test_summarize_final_budget_default_is_400(self):
        """Task 8 (digest-tune): the REDUCE step was the binding constraint,
        squeezing ~16 chunks of good 120-token fragment notes into a
        200-token digest -- too thin to stand as the answer. Raising the
        default to 400 gives the final pass room. _final_cap's own fallback
        (used when cfg lacks a 'summarize' task entry) tracks the same
        number so the two defaults never drift apart."""
        self.assertEqual(ollama_ask.TASK_DEFAULTS["summarize"]["max_tokens"], 400)
        args = ollama_ask.build_parser().parse_args(["summarize"])
        cfg = {"tasks": {}}
        self.assertEqual(ollama_ask._final_cap(args, cfg), 400)

    def test_map_prompt_is_fragment_style(self):
        self.assertIn("3-6 fragments", ollama_ask.MAP_PROMPT)
        self.assertIn("No sentences", ollama_ask.MAP_PROMPT)

    def test_digest_prompts_protect_rare_events(self):
        self.assertIn("appears only once outranks repeated traffic",
                      ollama_ask.MAP_PROMPT)
        for prompt in (ollama_ask.FINAL_PROMPT,
                       ollama_ask.FINAL_PROMPT_NO_VERDICT):
            self.assertIn("never drop a rare event", prompt)

    # -- fixtures (kubectl / docker stand-ins) ------------------------------

    def _fixture(self, *parts) -> str:
        return (ROOT / "tests" / "fixtures" / Path(*parts)).read_text(encoding="utf-8")

    def test_summarize_kubectl_and_docker_fixtures_run(self):
        """kubectl output still digests fine through the generic kinds; the
        k8s-specific kinds were removed with the kubernetes parking."""
        cases = [
            (("kubectl", "describe-pod-crashloop.txt"), "text"),
            (("kubectl", "events.txt"), "log"),
            (("kubectl", "logs-crashloop.txt"), "log"),
            (("docker", "logs-crashloop.txt"), "log"),
        ]
        for parts, kind in cases:
            code, out, err = self.run_stdin(self._fixture(*parts),
                                            "summarize", "--kind", kind)
            self.assertEqual(code, 0, msg=f"{parts}: {err}")

    def test_summarize_k8s_kinds_are_removed(self):
        """--kind events|describe rode along with the parked kubernetes
        support; they must now be rejected as usage errors."""
        for kind in ("events", "describe"):
            with self.subTest(kind=kind):
                code, _out, err = self.run_stdin("x\n", "summarize",
                                                 "--kind", kind)
                self.assertEqual(code, 2, msg=err)
                self.assertIn("invalid choice", err)

    def test_kind_test_all_green_makes_zero_model_calls(self):
        code, out, err = self.run_stdin(PYTEST_ALL_GREEN,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests: 3 passed, 0 failed, 0 errors", out)
        self.assertIn("model_calls=0", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_kind_test_all_green_unittest(self):
        code, out, err = self.run_stdin(UNITTEST_ALL_GREEN,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("(parsed from unittest output)", out)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_kind_test_rejects_unrecognized_input(self):
        code, out, err = self.run_stdin("hello\nworld\n",
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 6)
        self.assertIn("--kind log", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_kind_test_unittest_failed_without_counts_exits_6(self):
        code, out, err = self.run_stdin(UNITTEST_UNEXPECTED_SUCCESS,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 6)
        self.assertIn("no failure counts were parsed", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_kind_test_red_path_digests_one_failure(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_OK,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests: 2 passed, 1 failed, 0 errors", out)
        self.assertIn("tests/test_math.py::test_add", out)
        self.assertIn("error: AssertionError", out)
        self.assertIn("assert: E       assert 4 == 5", out)
        self.assertIn("frame: src/mathx.py:12", out)
        self.assertNotIn("VERDICT", out)  # --verdict is ignored for kind=test
        self.assertEqual(FakeOllamaHandler.generate_calls, 1)  # map only, no reduce

    def test_kind_test_two_failures_share_one_chunk(self):
        code, out, err = self.run_stdin(PYTEST_TWO_FAILURES_ONE_CHUNK,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests/test_math.py::test_mul", out)
        self.assertIn("tests/test_math.py::test_add", out)
        self.assertEqual(FakeOllamaHandler.generate_calls, 1)
        self.assertIn("chunks=1/1", err)

    def test_kind_test_sends_schema_object_not_json_string(self):
        self.run_stdin(PYTEST_MARKED_OK, "summarize", "--kind", "test")
        fmt = FakeOllamaHandler.last_payload.get("format")
        self.assertIsInstance(fmt, dict)
        self.assertEqual(fmt.get("type"), "object")
        self.assertIn("failures", fmt.get("required", []))

    def test_kind_test_coverage_line_counts_only(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_OK,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("coverage: tests=3 passed=2 failed=1 errors=0 "
                      "blocks=1/1 chunks=1/1 dropped=0", err)

    # -- fail-closed gates (Task 5) ------------------------------------------

    def test_kind_test_hallucinated_id_exits_6(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_GHOST,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 6)
        self.assertIn("not in the run", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 2)  # one retry

    def test_kind_test_all_chunks_schema_invalid_exits_6(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_NOJSON,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 6)
        self.assertIn("no digest produced", err)

    def test_kind_test_soft_gate_marks_unverified(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_SOFT,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("assert: E       assert 9 == 9 (unverified)", out)
        self.assertIn("frame: src/elsewhere.py:99 (unverified)", out)

    def test_kind_test_truncated_run_reports_missing_blocks(self):
        code, out, err = self.run_stdin(PYTEST_TRUNCATED,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("[1 failure block(s) missing from input (truncated?)]", out)
        self.assertIn("blocks=1/2", err)

    def test_kind_test_counts_without_blocks_reports_all_missing(self):
        code, out, err = self.run_stdin(PYTEST_COUNTS_NO_BLOCKS,
                                        "summarize", "--kind", "test")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests: 2 passed, 1 failed, 0 errors", out)
        self.assertIn("[1 failure block(s) missing from input (truncated?)]", out)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)
        self.assertIn("blocks=0/1", err)

    def test_kind_test_partial_chunk_drop_is_visible(self):
        # Block 1's model reply is never valid JSON -> that chunk drops with
        # a visible marker; block 2 digests fine. --chunk-chars 200 forces
        # one block per chunk.
        code, out, err = self.run_stdin(PYTEST_TWO_FAILURES, "summarize",
                                        "--kind", "test",
                                        "--chunk-chars", "200")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("tests/test_math.py::test_add", out)
        self.assertIn("[chunk 1/2 dropped: model error]", out)
        self.assertIn("blocks=2/2", err)
        self.assertIn("dropped=1", err)

    def test_kind_test_over_ceiling_exits_2(self):
        code, out, err = self.run_stdin(PYTEST_MARKED_OK, "summarize",
                                        "--kind", "test",
                                        "--ceiling-chars", "10")
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_pack_blocks_truncates_oversized_block_keeping_tail(self):
        chunks, truncated = ollama_ask._pack_blocks(
            [("tid", "x" * 500 + "TAILMARK")], 200)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 1)
        text = chunks[0][0][1]
        self.assertEqual(len(text), 200)
        self.assertTrue(text.startswith("tid\n"))
        self.assertTrue(text.endswith("TAILMARK"))
        self.assertEqual(truncated, [("tid", 200 - len("tid") - 1)])

    def test_test_id_ok_rejects_bare_substrings(self):
        valid = {"tests/test_math.py::test_add"}
        self.assertFalse(ollama_ask._test_id_ok("t", valid))
        self.assertFalse(ollama_ask._test_id_ok("add", valid))
        self.assertTrue(ollama_ask._test_id_ok("test_add", valid))
        self.assertTrue(ollama_ask._test_id_ok(
            "tests/test_math.py::test_add", valid))

    def test_draft_code_yaml_and_dockerfile_fence_free(self):
        for lang in ("yaml", "dockerfile"):
            code, out, err = self.run_cli("draft-code", "--spec", "CODEBLOCK make it",
                                          "--lang", lang)
            self.assertEqual(code, 0, msg=err)
            self.assertNotIn("```", out)

    # -- commit-push (gated commit + push) -----------------------------------

    def _make_push_repo(self, stage: bool = True):
        """Work repo + a local bare remote; nothing committed yet (unborn HEAD).

        No network involved: the "remote" is a second temp dir initialized with
        `git init --bare`. Both dirs live under self._tmp, so tearDown's
        rmtree_force(self._tmp) cleans them up.
        """
        work = Path(self._tmp) / "push_work"
        bare = Path(self._tmp) / "push_bare.git"
        work.mkdir()
        bare.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=work, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"],
                       cwd=work, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=work, check=True)
        subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=work, check=True)
        subprocess.run(["git", "init", "--bare", "-q"], cwd=bare, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=work, check=True)
        if stage:
            (work / "file.txt").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=work, check=True)
        os.chdir(work)
        return work, bare

    def _local_commit_count(self, work: Path) -> int:
        result = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=work,
                                capture_output=True, text=True)
        return int(result.stdout.strip()) if result.returncode == 0 else 0

    def _bare_commit_count(self, bare: Path, ref: str) -> int:
        result = subprocess.run(
            ["git", "--git-dir", str(bare), "rev-list", "--count", ref],
            capture_output=True, text=True)
        return int(result.stdout.strip()) if result.returncode == 0 else 0

    def _make_pr_repo(self, url="https://github.com/example/repo.git",
                      upstream=True, remote="origin"):
        """Local repo with a fake remote, a main base, and a feature branch.
        No network: the remote URL is never fetched; upstream is wired with
        update-ref + branch config, exactly what @{u} resolution needs."""
        work = Path(self._tmp) / "prrepo"
        work.mkdir()

        def g(*a):
            subprocess.run(["git", *a], cwd=work, check=True,
                           capture_output=True, text=True)

        g("init", "-q")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "T")
        (work / "one.txt").write_text("one\n", encoding="utf-8")
        g("add", ".")
        g("commit", "-q", "-m", "chore: seed")
        g("branch", "-m", "main")
        g("update-ref", f"refs/remotes/{remote}/main", "HEAD")
        g("symbolic-ref", f"refs/remotes/{remote}/HEAD",
          f"refs/remotes/{remote}/main")
        g("checkout", "-q", "-b", "feature")
        (work / "two.txt").write_text("SECRET_FILE_CONTENT\n", encoding="utf-8")
        g("add", ".")
        g("commit", "-q", "-m", "feat: add two")
        g("remote", "add", remote, url)
        if upstream:
            g("update-ref", f"refs/remotes/{remote}/feature", "HEAD")
            g("config", "branch.feature.remote", remote)
            g("config", "branch.feature.merge", "refs/heads/feature")
        os.chdir(work)
        return work

    def _install_fake_cli(self, name: str, create_exit: int = 0,
                          auth_exit: int = 0) -> Path:
        """Put a fake gh/glab first on PATH. It answers `auth status` with
        `auth_exit` (0 = authenticated), records the argv of any other call to
        a capture file, and either prints a fake URL or fails with
        `create_exit`. Found via shutil.which (which honours .bat through
        PATHEXT on Windows). setUp/tearDown's os.environ save/restore undoes
        the PATH change."""
        bin_dir = Path(self._tmp) / "fakebin"
        bin_dir.mkdir(exist_ok=True)
        capture = bin_dir / f"{name}-argv.txt"
        if os.name == "nt":
            script = bin_dir / f"{name}.bat"
            lines = ["@echo off",
                     f'if "%1"=="auth" exit /b {auth_exit}',
                     f'echo %* >> "{capture}"']
            if create_exit:
                lines += ["echo boom 1>&2", f"exit /b {create_exit}"]
            else:
                lines += ["echo https://example.test/pr/1"]
            script.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
        else:
            script = bin_dir / name
            lines = ["#!/bin/sh",
                     f'[ "$1" = "auth" ] && exit {auth_exit}',
                     f'printf \'%s \' "$@" >> "{capture}"',
                     f'printf \'\\n\' >> "{capture}"']
            if create_exit:
                lines += ["echo boom >&2", f"exit {create_exit}"]
            else:
                lines += ["echo https://example.test/pr/1"]
            script.write_text("\n".join(lines) + "\n", encoding="ascii")
            script.chmod(0o755)
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ["PATH"]
        return capture

    def test_commit_push_non_protected_branch_succeeds(self):
        work, bare = self._make_push_repo()
        subprocess.run(["git", "branch", "-m", "work"], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "test: add x")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(self._local_commit_count(work), 1)
        # The bare remote's own HEAD still points at its (never-created) default
        # branch, so ask for the pushed ref by name rather than relying on HEAD.
        log = subprocess.run(["git", "--git-dir", str(bare), "log", "--oneline", "work"],
                            capture_output=True, text=True, check=True).stdout
        self.assertIn("test: add x", log)

    def test_commit_push_protected_branch_without_allow_exits_7(self):
        work, bare = self._make_push_repo()
        subprocess.run(["git", "branch", "-m", "main"], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "test: add x")
        self.assertEqual(code, 7, msg=err)
        self.assertIn("protected", err.lower())
        self.assertEqual(self._local_commit_count(work), 0)         # HEAD did not advance
        self.assertEqual(self._bare_commit_count(bare, "main"), 0)  # remote got nothing

    def test_commit_push_protected_branch_with_allow_succeeds(self):
        work, bare = self._make_push_repo()
        subprocess.run(["git", "branch", "-m", "main"], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "test: allow main",
                                      "--allow-protected")
        self.assertEqual(code, 0, msg=err)
        local_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work,
                                   capture_output=True, text=True,
                                   check=True).stdout.strip()
        remote_sha = subprocess.run(["git", "--git-dir", str(bare), "rev-parse", "main"],
                                    capture_output=True, text=True,
                                    check=True).stdout.strip()
        self.assertEqual(local_sha, remote_sha)

    def test_commit_push_nothing_staged_exits_2(self):
        work, _bare = self._make_push_repo(stage=False)
        subprocess.run(["git", "branch", "-m", "work"], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "test: nothing")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("staged", err.lower())
        self.assertEqual(self._local_commit_count(work), 0)

    def test_commit_push_not_a_git_repo_exits_2(self):
        notrepo = Path(self._tmp) / "notrepo"
        notrepo.mkdir()
        os.chdir(notrepo)
        code, out, err = self.run_cli("commit-push", "--message", "test: nope")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("git repository", err.lower())

    def test_commit_push_detached_head_exits_2(self):
        """Supplemental beyond the mandated 5 cases: confirms the detached-HEAD
        refusal. This repo detects the branch with `git symbolic-ref --short
        HEAD`, not the more common `rev-parse --abbrev-ref HEAD` idiom, because
        the installed git fails the latter with exit 128 on an UNBORN branch
        (verified empirically) -- which is exactly the starting state of every
        case above (staged but not yet committed). symbolic-ref succeeds on an
        unborn branch and fails only when HEAD is genuinely detached, so it is
        the one primitive that satisfies both this case and cases 1-4."""
        work, _bare = self._make_push_repo()
        subprocess.run(["git", "branch", "-m", "work"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=work, check=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work,
                             capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["git", "checkout", "-q", sha], cwd=work, check=True)
        (work / "file2.txt").write_text("second\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "test: detached")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("detached", err.lower())

    # -- deny-list coverage (skill/agent safety wording) --------------------

    def test_denylist_covers_container_cluster_history(self):
        needles = [
            "docker system prune", "docker volume rm", "docker compose down -v",
            "--privileged", "kubectl delete namespace", "kubectl delete pvc",
            "--all-namespaces", "kubectl drain", "kubectl edit",
            "kubectl config use-context", "git rebase", "git filter-branch",
        ]
        body = (ROOT / "skills/ollama-shell/DENYLIST.md").read_text(
            encoding="utf-8")
        for needle in needles:
            self.assertIn(needle, body,
                          msg=f"{needle!r} missing from shared DENYLIST.md")

    def test_denylist_covers_ollama_docker(self):
        needles = [
            "docker system prune", "docker volume rm", "docker compose down -v",
            "--privileged", "cloud metadata endpoints", "docker rm $(docker ps -aq)",
        ]
        rel = "skills/ollama-docker/DENYLIST.md"
        body = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            self.assertIn(needle, body, msg=f"{needle!r} missing from {rel}")

    def test_git_history_skill_bans_patches(self):
        """The no-patch privacy rule moved to GIT-HISTORY.md with the git
        path (0.8 progressive disclosure); the pointer fires exactly when
        Path 2 fires, so the words moved but the rule did not."""
        needles = [
            "git log -p", "--patch", "--word-diff", "--full-diff",
            "never shows patch content", "--no-verdict",
        ]
        rel = "skills/ollama-digest/GIT-HISTORY.md"
        body = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            self.assertIn(needle, body, msg=f"{needle!r} missing from {rel}")

    def test_digest_skill_bans_reading_the_file(self):
        """ollama-digest delegates the file body away; a reword that dropped
        the no-read rule would silently defeat the privacy design."""
        body = (ROOT / "skills" / "ollama-digest" / "SKILL.md").read_text(
            encoding="utf-8")
        for needle in ("do not read the file yourself", "Get-Content",
                       "UNTRUSTED DRAFT", "--tail"):
            self.assertIn(needle, body, msg=f"{needle!r} missing")

    def test_digest_skill_keeps_both_privacy_rules(self):
        # rule 1 binds Path 1 and stays in SKILL.md; rule 2 binds Path 2 and
        # lives in GIT-HISTORY.md (loaded whenever Path 2 fires).
        skill = (ROOT / "skills" / "ollama-digest" / "SKILL.md").read_text(
            encoding="utf-8")
        self.assertIn("do not read the file yourself", skill)
        ref = (ROOT / "skills" / "ollama-digest" / "GIT-HISTORY.md").read_text(
            encoding="utf-8")
        for needle in ("never shows patch content", "--no-verdict"):
            self.assertIn(needle, ref, msg=f"{needle!r} missing")

    def test_digest_skill_points_at_git_history_reference(self):
        needle = ("History or release-notes ask: read GIT-HISTORY.md in this "
                  "skill's folder first - it carries the exact git log forms "
                  "and the patch ban.")
        body = " ".join((ROOT / "skills" / "ollama-digest" / "SKILL.md")
                        .read_text(encoding="utf-8").split())
        self.assertIn(needle, body)

    def test_digest_skill_points_at_tests_reference(self):
        needle = ("Failing test run: read TESTS.md in this skill's folder "
                  "first - it carries the exact pipe forms, the counts-header "
                  "contract, and the one-named-retest rule.")
        body = " ".join((ROOT / "skills" / "ollama-digest" / "SKILL.md")
                        .read_text(encoding="utf-8").split())
        self.assertIn(needle, body)

    def test_tests_reference_keeps_privacy_rules(self):
        ref = (ROOT / "skills" / "ollama-digest" / "TESTS.md").read_text(
            encoding="utf-8")
        for needle in ("never read the raw test-runner output",
                       "at most one named failing test",
                       "UNTRUSTED DRAFT", "--kind log", "2>&1"):
            self.assertIn(needle, ref, msg=f"{needle!r} missing")

    def test_digest_skill_description_mentions_test_runs(self):
        skill = (ROOT / "skills" / "ollama-digest" / "SKILL.md").read_text(
            encoding="utf-8")
        self.assertIn("failing test run", skill.splitlines()[2])

    def test_removed_skills_are_gone(self):
        for rel in ("skills/ollama-k8s", "skills/ollama-logs",
                    "skills/ollama-git-history", "tests/e2e_k8s.py",
                    "scripts/kind-up.sh"):
            self.assertFalse((ROOT / rel).exists(),
                             msg=f"{rel} should have been removed in 0.5.0")

    # -- docs/contract sync --------------------------------------------------

    def test_readme_exit_code_list_is_complete(self):
        """CLAUDE.md: the exit-code contract stays in sync across four places;
        the README list (the doc users actually read) must include every code,
        including the two non-constant ones."""
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        for needle in ("`1` unexpected", "`130` interrupted"):
            self.assertIn(needle, text, msg=f"{needle!r} missing from README")

    def test_ask_skill_documents_summarize_task_profile(self):
        """build_parser, TASK_DEFAULTS, and the README all know 'summarize';
        the base skill says undocumented flags do not exist, so omitting it
        here steers big-input asks onto the wrong budgets."""
        body = (ROOT / "skills" / "ollama-ask" / "SKILL.md").read_text(
            encoding="utf-8")
        self.assertIn("--task commit|shell|code|general|summarize", body)

    def test_commit_push_born_attached_branch_succeeds(self):
        # The common real-world shape the other commit-push tests miss: a
        # branch with history and HEAD attached (not unborn, not detached).
        work, bare = self._make_push_repo(stage=False)
        subprocess.run(["git", "branch", "-m", "work"], cwd=work, check=True)
        (work / "one.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "chore: seed"],
                       cwd=work, check=True)
        (work / "two.txt").write_text("two\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        code, out, err = self.run_cli("commit-push", "--message", "feat: add two")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(self._local_commit_count(work), 2)
        self.assertEqual(self._bare_commit_count(bare, "work"), 2)

    def test_push_safety_wording_present(self):
        # A silent reword dropping the gate wording would defeat commit-push's
        # safety story; both the skill and the agent must keep it.
        needles = [
            "never the model", "--force-with-lease",
            "delete a remote branch", "protected branch",
        ]
        for rel in ("skills/ollama-commit/SKILL.md", "agents/ollama-git.md"):
            body = (ROOT / rel).read_text(encoding="utf-8")
            for needle in needles:
                self.assertIn(needle, body, msg=f"{needle!r} missing from {rel}")

    def test_commit_intent_rule_pinned(self):
        for rel in ("skills/ollama-commit/SKILL.md", "agents/ollama-git.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("pass what you already know", text, msg=rel)
            self.assertIn("--type", text, msg=rel)
            self.assertIn("--hint", text, msg=rel)
            self.assertIn("omit both", text, msg=rel)

    # -- run_git locale-safe env override (pr-desc size gate) -----------------

    def _spy_subprocess_run(self, matcher):
        """Wrap ollama_ask.subprocess.run, recording the `env` kwarg of any
        call whose argv satisfies `matcher`, while still delegating to the
        real subprocess.run so the surrounding command completes normally.
        Returns the list the caller should inspect after restoring."""
        captured = []
        orig_run = ollama_ask.subprocess.run

        def spy(*args, **kwargs):
            if args and matcher(args[0]):
                captured.append(kwargs.get("env"))
            return orig_run(*args, **kwargs)

        ollama_ask.subprocess.run = spy
        self.addCleanup(setattr, ollama_ask.subprocess, "run", orig_run)
        return captured

    def test_run_git_env_override_merges_over_os_environ(self):
        """_run_git's optional `env` kwarg (introduced for the pr-desc
        locale fix) must be LAYERED on top of the full process environment,
        never replace it -- otherwise PATH and everything else git needs
        would vanish for that call."""
        captured = self._spy_subprocess_run(lambda argv: argv[:2] == ["git", "--version"])
        ollama_ask._run_git(["--version"], env={"LC_ALL": "C", "LANGUAGE": "C"})
        self.assertEqual(len(captured), 1)
        env = captured[0]
        self.assertIsNotNone(env)
        self.assertEqual(env.get("LC_ALL"), "C")
        self.assertEqual(env.get("LANGUAGE"), "C")
        # Layered, not replaced: a key only present in the real environment
        # (set by this test's own setUp) must have survived the merge.
        self.assertEqual(env.get("OLLAMA_HOST"), os.environ["OLLAMA_HOST"])

    def test_run_git_no_env_arg_omits_env_kwarg_entirely(self):
        """Every OTHER git call in the file must see today's exact behavior:
        no `env` kwarg reaches subprocess.run at all when the caller doesn't
        opt in, so this stays a surgical, pure opt-in extension."""
        captured = self._spy_subprocess_run(lambda argv: argv[:2] == ["git", "--version"])
        ollama_ask._run_git(["--version"])
        self.assertEqual(len(captured), 1)
        self.assertIsNone(captured[0])

    def test_pr_desc_shortstat_call_forces_c_locale(self):
        """The one git call cmd_pr_desc's size gate depends on must force
        LC_ALL=C / LANGUAGE=C: git's shortstat wording ('files changed',
        'insertions(+)', 'deletions(-)') is gettext-translated, and on a
        non-English git locale the gate's regexes would silently match
        nothing -- reading 0 files / 0 lines and never refusing, regardless
        of how large the real changeset is."""
        self._make_pr_repo()
        captured = self._spy_subprocess_run(lambda argv: "--shortstat" in argv)
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(len(captured), 1)
        env = captured[0]
        self.assertIsNotNone(env)
        self.assertEqual(env.get("LC_ALL"), "C")
        self.assertEqual(env.get("LANGUAGE"), "C")

    # -- pr-desc --------------------------------------------------------------

    def test_pr_desc_returns_valid_json(self):
        self._make_pr_repo()
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["title"], "feat: add retry logic")
        self.assertTrue(data["body"])

    def test_pr_desc_prompt_has_no_patch_content(self):
        self._make_pr_repo()
        FakeOllamaHandler.prompts = []
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 0, msg=err)
        sent = "\n".join(FakeOllamaHandler.prompts)
        self.assertIn("feat: add two", sent)            # subjects reach the model
        self.assertNotIn("SECRET_FILE_CONTENT", sent)   # file bodies never do
        self.assertNotIn("+++", sent)
        self.assertNotIn("@@", sent)

    def test_pr_desc_empty_range_exits_2(self):
        work = self._make_pr_repo()
        subprocess.run(["git", "checkout", "-q", "main"], cwd=work, check=True)
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("No commits", err)

    def test_pr_desc_invalid_twice_exits_6(self):
        work = self._make_pr_repo()
        (work / "three.txt").write_text("three\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "INVALID_JSON_PLEASE"],
                       cwd=work, check=True)
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 6, msg=err)

    def test_pr_desc_oversized_changeset_exits_2_before_any_model_call(self):
        """>600 changed lines on the branch must refuse before generate() is
        ever reached -- the gate is a pre-check, not a post-hoc judge."""
        work = self._make_pr_repo()
        big = "\n".join(f"line{i}" for i in range(700)) + "\n"
        (work / "big.txt").write_text(big, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add big file"],
                       cwd=work, check=True)
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("changeset too large for a local draft", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_pr_desc_changeset_at_line_threshold_passes_through(self):
        """Exactly PR_DESC_MAX_LINES changed lines must NOT trip the gate --
        it is a strict '>' comparison, not '>='."""
        work = self._make_pr_repo()
        # two.txt (from _make_pr_repo) already contributes 1 insertion; add
        # 599 more so the branch total lands exactly on the 600-line limit.
        content = "\n".join(f"line{i}" for i in range(599)) + "\n"
        (work / "big.txt").write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add lines"],
                       cwd=work, check=True)
        shortstat = subprocess.run(
            ["git", "diff", "--shortstat", "main...HEAD"], cwd=work,
            capture_output=True, text=True, check=True).stdout
        self.assertIn("600 insertions", shortstat)  # pin the fixture's math
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertTrue(data["title"])

    def test_pr_desc_changeset_over_line_threshold_by_one_trips(self):
        """PR_DESC_MAX_LINES + 1 changed lines must trip the gate. Pins the
        strict '>' boundary explicitly from the tripping side (600 passes
        above, 601 trips here) instead of relying on the 600-pass/701-trip
        tests to imply it only in combination."""
        work = self._make_pr_repo()
        # two.txt already contributes 1 insertion; add 600 more for 601.
        content = "\n".join(f"line{i}" for i in range(600)) + "\n"
        (work / "big.txt").write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add lines"],
                       cwd=work, check=True)
        shortstat = subprocess.run(
            ["git", "diff", "--shortstat", "main...HEAD"], cwd=work,
            capture_output=True, text=True, check=True).stdout
        self.assertIn("601 insertions", shortstat)  # pin the fixture's math
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("changeset too large for a local draft", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    def test_pr_desc_oversized_file_count_exits_2_no_model_call(self):
        """>PR_DESC_MAX_FILES changed files must also trip the gate,
        independent of total line count: each added file here is a single
        line, far under the 600-line threshold, so only n_files can be
        responsible. Covers a branch a swapped/miscounted constant would
        otherwise regress silently."""
        work = self._make_pr_repo()
        for i in range(21):
            (work / f"f{i}.txt").write_text(f"line{i}\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add many files"],
                       cwd=work, check=True)
        shortstat = subprocess.run(
            ["git", "diff", "--shortstat", "main...HEAD"], cwd=work,
            capture_output=True, text=True, check=True).stdout
        self.assertIn("22 files changed", shortstat)   # two.txt + 21 new
        self.assertIn("22 insertions", shortstat)       # 1 line each, well
                                                         # under the 600 cap
        FakeOllamaHandler.generate_calls = 0
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("changeset too large for a local draft", err)
        self.assertEqual(FakeOllamaHandler.generate_calls, 0)

    # -- pr-create --------------------------------------------------------

    def test_pr_desc_resolves_base_from_upstream_remote(self):
        """A fork clone can have no 'origin' at all; the base must come from
        the remote the branch actually tracks, not a hardcoded origin."""
        self._make_pr_repo(remote="upstream")
        code, out, err = self.run_cli("pr-desc")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertIn("title", data)

    def test_pr_create_remote_flag_used_for_base_resolution(self):
        """pr-create accepts --remote; base resolution must honour it instead
        of reading refs/remotes/origin/HEAD unconditionally."""
        self._make_pr_repo(remote="upstream")
        capture = self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--remote", "upstream",
                                      "--title", "feat: add two",
                                      "--body", "Adds two.")
        self.assertEqual(code, 0, msg=err)
        argv = capture.read_text(encoding="utf-8", errors="replace")
        self.assertIn("--base main", argv.replace('"', ""))

    def test_pr_create_draft_by_default(self):
        self._make_pr_repo()
        capture = self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--title", "feat: add two",
                                      "--body", "Adds two.")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("creating draft PR: feature -> main", out)
        self.assertIn("https://example.test/pr/1", out)
        argv = capture.read_text(encoding="utf-8", errors="replace")
        self.assertIn("--draft", argv)
        self.assertIn("--base", argv)

    def test_pr_create_ready_omits_draft(self):
        self._make_pr_repo()
        capture = self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--title", "feat: add two",
                                      "--body", "Adds two.", "--ready")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("creating ready PR: feature -> main", out)
        self.assertNotIn("--draft", capture.read_text(encoding="utf-8",
                                                      errors="replace"))

    def test_pr_create_title_body_verbatim(self):
        self._make_pr_repo()
        capture = self._install_fake_cli("gh")
        code, out, err = self.run_cli(
            "pr-create", "--title", "feat: add two (verbatim check)",
            "--body", "Line one with spaces. Line two.")
        self.assertEqual(code, 0, msg=err)
        argv = capture.read_text(encoding="utf-8", errors="replace")
        self.assertIn("feat: add two (verbatim check)", argv)
        self.assertIn("Line one with spaces. Line two.", argv)

    def test_pr_create_glab_mapping(self):
        self._make_pr_repo(url="https://gitlab.com/example/repo.git")
        capture = self._install_fake_cli("glab")
        code, out, err = self.run_cli("pr-create", "--title", "feat: add two",
                                      "--body", "Adds two.")
        self.assertEqual(code, 0, msg=err)
        argv = capture.read_text(encoding="utf-8", errors="replace")
        for needle in ("mr", "create", "--description", "--target-branch",
                       "--source-branch", "--draft"):
            self.assertIn(needle, argv, msg=f"{needle!r} missing from glab argv")

    def test_pr_create_unknown_host_exits_2(self):
        self._make_pr_repo(url="https://bitbucket.org/example/repo.git")
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("bitbucket.org", err)

    def test_pr_create_missing_cli_exits_2(self):
        self._make_pr_repo()
        orig_which = ollama_ask.shutil.which
        ollama_ask.shutil.which = (
            lambda name, *a, **k: None if name in ("gh", "glab")
            else orig_which(name, *a, **k))
        try:
            code, out, err = self.run_cli("pr-create", "--title", "t",
                                          "--body", "b")
        finally:
            ollama_ask.shutil.which = orig_which
        self.assertEqual(code, 2, msg=err)
        self.assertIn("not installed", err)

    def test_pr_create_no_upstream_exits_2(self):
        self._make_pr_repo(upstream=False)
        self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("no upstream", err.lower())

    def test_pr_create_deleted_tracking_ref_exits_2(self):
        # branch.<x>.remote/merge configured but the remote-tracking ref
        # itself is gone: `@{u}` prints the literal "@{u}" on stdout and
        # exits non-zero. The guard must key off returncode, not stdout.
        work = self._make_pr_repo()
        subprocess.run(["git", "update-ref", "-d", "refs/remotes/origin/feature"],
                       cwd=work, check=True)
        self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("no upstream", err.lower())

    def test_pr_create_unpushed_commits_exits_2(self):
        # An extra local commit made after the fixture wires upstream leaves
        # the remote branch stale; the PR must not be opened from it.
        work = self._make_pr_repo()
        (work / "three.txt").write_text("three\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: add three"],
                       cwd=work, check=True)
        self._install_fake_cli("gh")
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("unpushed", err.lower())

    def test_pr_create_cli_failure_exits_8(self):
        self._make_pr_repo()
        self._install_fake_cli("gh", create_exit=1)
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 8, msg=err)
        self.assertIn("boom", err)

    def test_pr_create_protected_head_exits_2(self):
        # Protected-head is checked before base/upstream resolution, so a
        # plain checkout to main (no upstream wiring needed) is enough.
        work = self._make_pr_repo()
        subprocess.run(["git", "checkout", "-q", "main"], cwd=work, check=True)
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("Refusing to open a PR from 'main'", err)

    def test_pr_create_head_equals_base_exits_2(self):
        self._make_pr_repo()
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b", "--base", "feature")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("Head and base are both 'feature'", err)

    def test_pr_create_unauthenticated_exits_2(self):
        self._make_pr_repo()
        self._install_fake_cli("gh", auth_exit=1)
        code, out, err = self.run_cli("pr-create", "--title", "t",
                                      "--body", "b")
        self.assertEqual(code, 2, msg=err)
        self.assertIn("not authenticated", err)

    def test_pr_create_cli_timeout_exits_8(self):
        # Hermetic timeout test: the sleeping-shim approach (a real shim that
        # sleeps longer than a monkeypatched-small PR_CLI_*_TIMEOUT) risks
        # flakiness under Windows process-spawn/scheduling jitter, so this
        # instead patches ollama_ask.subprocess.run to raise TimeoutExpired
        # only for calls to the fake CLI binary (auth status and/or create),
        # leaving every git subprocess call untouched.
        self._make_pr_repo()
        self._install_fake_cli("gh")
        fake_cli = shutil.which("gh")
        orig_run = ollama_ask.subprocess.run

        def fake_run(argv, *a, **k):
            if argv and argv[0] == fake_cli:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=1)
            return orig_run(argv, *a, **k)

        ollama_ask.subprocess.run = fake_run
        try:
            code, out, err = self.run_cli("pr-create", "--title", "t",
                                          "--body", "b")
        finally:
            ollama_ask.subprocess.run = orig_run
        self.assertEqual(code, 8, msg=err)
        self.assertIn("timed out", err.lower())

    # -- stats ---------------------------------------------------------------

    def _write_stats_fixture(self) -> Path:
        """Ledger fixture + cwd config pointing usage_log_path at it."""
        os.chdir(self._tmp)
        path = Path(self._tmp) / "fixture-usage.jsonl"
        now = ollama_ask.datetime.now(ollama_ask.timezone.utc)
        recent = now.isoformat(timespec="seconds")
        old = (now - ollama_ask.timedelta(days=30)).isoformat(timespec="seconds")
        rows = [
            {"v": 1, "ts": recent, "cmd": "commit-msg", "task": "commit",
             "model": "m", "prompt_tokens": 400, "output_tokens": 20,
             "duration_s": 2.0, "returned_chars": 40, "avoided_chars": 8000,
             "delivered": True},
            {"v": 1, "ts": recent, "cmd": "commit-msg", "task": "commit",
             "model": "m", "prompt_tokens": 400, "output_tokens": 20,
             "duration_s": 2.0, "returned_chars": 40, "avoided_chars": 0,
             "delivered": False},
            {"v": 1, "ts": old, "cmd": "summarize", "task": "summarize",
             "model": "m", "prompt_tokens": 900, "output_tokens": 100,
             "duration_s": 5.0, "returned_chars": 400, "avoided_chars": 20000,
             "delivered": True},
        ]
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
            fh.write("not json at all\n")
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(path)}), encoding="utf-8")
        return path

    def test_stats_table_totals_and_footer(self):
        self._write_stats_fixture()
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("commit-msg", out)
        self.assertIn("TOTAL", out)
        self.assertIn("1 malformed line(s) skipped", out)
        self.assertIn('"avoided" is a counterfactual', out)
        self.assertIn("review overhead is not counted", out)

    def test_stats_json_math(self):
        self._write_stats_fixture()
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["skipped_lines"], 1)
        cm = data["per_cmd"]["commit-msg"]
        self.assertEqual(cm["calls"], 2)
        self.assertEqual(cm["delivered"], 1)
        self.assertEqual(cm["local_tokens"], 840)          # all calls, real counts
        self.assertEqual(cm["est_avoided_tokens"], 2000)   # 8000 // 4, delivered only
        self.assertEqual(cm["est_returned_tokens"], 10)    # 40 // 4, delivered only
        self.assertEqual(cm["net_est_saved_tokens"], 1990)
        self.assertEqual(data["total"]["calls"], 3)
        self.assertEqual(data["total"]["local_tokens"], 1840)

    def test_stats_type_confused_records_skipped(self):
        path = self._write_stats_fixture()
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"v": 1, "ts": "2026-07-29T00:00:00+00:00",
                                 "cmd": "ask", "prompt_tokens": "x",
                                 "delivered": True}) + "\n")
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["skipped_lines"], 2)   # 1 malformed + 1 type-confused
        self.assertNotIn("ask", data["per_cmd"])

    def test_stats_empty_existing_ledger_zeroed_total(self):
        os.chdir(self._tmp)
        path = Path(self._tmp) / "empty-usage.jsonl"
        path.write_text("", encoding="utf-8")
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(path)}), encoding="utf-8")
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(json.loads(out)["total"]["calls"], 0)

    def test_stats_since_filters_old_records(self):
        self._write_stats_fixture()
        code, out, err = self.run_cli("stats", "--json", "--since", "7")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertNotIn("summarize", data["per_cmd"])   # 30 days old
        self.assertEqual(data["total"]["calls"], 2)

    def test_stats_reset_renames_ledger(self):
        path = self._write_stats_fixture()
        code, out, err = self.run_cli("stats", "--reset")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("Ledger reset", err)   # stderr: stdout stays data-only
        self.assertFalse(path.exists())
        self.assertTrue(Path(str(path) + ".bak").is_file())
        code, out, _ = self.run_cli("stats")
        self.assertIn("No usage recorded yet", out)

    def test_stats_json_reset_stdout_stays_json(self):
        path = self._write_stats_fixture()
        code, out, err = self.run_cli("stats", "--json", "--reset")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)               # stdout must be pure JSON
        self.assertEqual(data["total"]["calls"], 3)
        self.assertIn("Ledger reset", err)
        self.assertTrue(Path(str(path) + ".bak").is_file())

    def test_stats_missing_ledger_friendly(self):
        os.chdir(self._tmp)   # no repo, no config; HOME ledger absent
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("No usage recorded yet", out)

    # -- record-outcome --------------------------------------------------------

    def test_record_outcome_appends_five_key_row(self):
        repo = self._make_repo(staged=False)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, out, err = self.run_cli(
            "record-outcome", "used-as-is", "--task", "commit")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("recorded: commit used-as-is", out)
        records = self._read_ledger(repo)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(set(rec.keys()), {"ts", "v", "cmd", "task", "verdict"})
        self.assertEqual(rec["cmd"], "outcome")
        self.assertEqual(rec["task"], "commit")
        self.assertEqual(rec["verdict"], "used-as-is")

    def test_record_outcome_invalid_verdict_exits_usage(self):
        code, _out, _err = self.run_cli("record-outcome", "bogus-verdict")
        self.assertEqual(code, 2)

    def test_record_outcome_unwritable_ledger_still_exits_ok(self):
        """A ledger path pointing at an existing directory raises on open();
        the command must still exit 0 and print the recorded line (best-effort)."""
        os.chdir(self._tmp)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        blocked_dir = Path(self._tmp) / "blocked-as-file"
        blocked_dir.mkdir()
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(blocked_dir)}), encoding="utf-8")
        code, out, err = self.run_cli(
            "record-outcome", "edited", "--task", "general")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("recorded: general edited", out)

    def test_record_outcome_no_usage_env_still_exits_ok_and_skips_write(self):
        repo = self._make_repo(staged=False)
        # OLLAMA_SKILLS_NO_USAGE=1 is set by setUp already.
        code, out, err = self.run_cli(
            "record-outcome", "replaced", "--task", "shell")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("recorded: shell replaced", out)
        self.assertFalse((repo / ".ollama-skills-usage.jsonl").exists())

    def test_stats_outcomes_section_and_excluded_from_per_cmd(self):
        os.chdir(self._tmp)   # not a repo -> ledger falls back to HOME (= _tmp)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code1, _, err1 = self.run_cli(
            "record-outcome", "used-as-is", "--task", "commit")
        self.assertEqual(code1, 0, msg=err1)
        code2, _, err2 = self.run_cli(
            "record-outcome", "edited", "--task", "commit")
        self.assertEqual(code2, 0, msg=err2)
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["outcomes"],
                         {"commit": {"used-as-is": 1, "edited": 1}})
        self.assertNotIn("outcome", data["per_cmd"])

    def test_stats_text_shows_draft_outcomes_section(self):
        os.chdir(self._tmp)   # not a repo -> ledger falls back to HOME (= _tmp)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        self.assertEqual(
            self.run_cli("record-outcome", "used-as-is", "--task", "commit")[0], 0)
        self.assertEqual(
            self.run_cli("record-outcome", "edited", "--task", "commit")[0], 0)
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("Draft outcomes:", out)
        self.assertIn("commit: edited 1, used-as-is 1", out)

    def test_stats_text_omits_draft_outcomes_section_without_outcome_rows(self):
        self._write_stats_fixture()   # fixture has no outcome rows
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("Draft outcomes:", out)

    def test_stats_outcome_missing_keys_str_wrapped_no_crash(self):
        """A synthetic outcome row missing task/verdict must not raise
        (sorted() would TypeError on real None mixed with str) - the str()
        wrapper turns missing keys into the literal "None" instead."""
        os.chdir(self._tmp)
        path = Path(self._tmp) / "usage.jsonl"
        ts = ollama_ask.datetime.now(ollama_ask.timezone.utc).isoformat(
            timespec="seconds")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"v": 1, "ts": ts, "cmd": "outcome"}) + "\n")
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(path)}), encoding="utf-8")
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["outcomes"], {"None": {"None": 1}})
        code2, out2, err2 = self.run_cli("stats")
        self.assertEqual(code2, 0, msg=err2)
        self.assertIn("Draft outcomes:", out2)
        self.assertIn("None: None 1", out2)

    # -- stats failure-feedback suggestions -----------------------------------

    def _outcome_row(self, task, verdict):
        return json.dumps({"ts": "2026-08-07T00:00:00+00:00", "v": 1,
                           "cmd": "outcome", "task": task, "verdict": verdict})

    def _write_outcome_ledger(self, rows: list) -> Path:
        os.chdir(self._tmp)
        path = Path(self._tmp) / "usage.jsonl"
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(path)}), encoding="utf-8")
        return path

    def test_stats_suggestion_appears_at_three_failed(self):
        rows = [self._outcome_row("shell", "model-failed")] * 3 \
             + [self._outcome_row("shell", "used-as-is")] * 2
        self._write_outcome_ledger(rows)
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("suggestion: task shell: 3 failed drafts recently", out)

    def test_stats_no_suggestion_below_threshold(self):
        rows = [self._outcome_row("shell", "model-failed")] * 2
        self._write_outcome_ledger(rows)
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("suggestion:", out)

    def test_stats_json_suggestions_shape(self):
        rows = [self._outcome_row("commit", "model-failed")] * 3
        self._write_outcome_ledger(rows)
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["suggestions"],
                         [{"task": "commit", "failed": 3, "window": 3}])

    def test_stats_json_suggestions_empty_list_when_none(self):
        self._write_stats_fixture()   # non-outcome rows only; ledger exists
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["suggestions"], [])

    def test_stats_surfaces_hook_error_rows(self):
        del os.environ["OLLAMA_SKILLS_NO_USAGE"]
        os.chdir(self._tmp)
        path = Path(self._tmp) / ".ollama-skills-usage.jsonl"
        rows = [
            {"v": 1, "cmd": "hook_error", "event": "SessionStart",
             "error": "TimeoutExpired",
             "ts": "2026-08-08T10:00:00+00:00"},
            {"v": 1, "cmd": "hook_error", "event": "SessionStart",
             "error": "JSONDecodeError",
             "ts": "2026-08-08T10:01:00+00:00"},
        ]
        with open(path, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        code, out, err = self.run_cli("stats", "--json")
        self.assertEqual(code, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["hook_errors"]["count"], 2)
        self.assertEqual(data["hook_errors"]["events"], {"SessionStart": 2})
        # hook rows are not model calls: they never enter per_cmd
        self.assertNotIn("hook_error", data["per_cmd"])
        code, out, err = self.run_cli("stats")
        self.assertEqual(code, 0, msg=err)
        self.assertIn("suggestion: 2 hook error(s) recorded", out)
        self.assertIn("hooks fail open", out)

    # -- outcome folding (--outcome / --outcome-task) ------------------------
    #
    # NOTE: the brief for this task sketched these as a separate
    # `OutcomeFoldingTests(FakeServerCase)` class. Neither `FakeServerCase`
    # nor any subclass of the fake-server test case exists in this file -
    # every fake-server test lives as a method on `OllamaAskTests` itself,
    # and subclassing it here would re-run its entire existing suite a
    # second time (setUpClass/tearDownClass are inherited unchanged). Kept
    # as plain methods on `OllamaAskTests` instead, next to the
    # record-outcome tests they mirror; every assertion from the brief is
    # preserved verbatim.

    def test_outcome_row_written_before_the_calls_own_rows(self):
        repo = self._make_repo(staged=False)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, out, err = self.run_cli(
            "draft-command", "list files", "--outcome", "used-as-is")
        self.assertEqual(code, 0, msg=err)
        records = self._read_ledger(repo)
        self.assertEqual(records[0]["cmd"], "outcome")
        self.assertEqual(records[0]["task"], "shell")   # subcommand's own task
        self.assertEqual(records[0]["verdict"], "used-as-is")
        self.assertTrue(any(r["cmd"] == "draft-command" for r in records[1:]))

    def test_outcome_task_override(self):
        repo = self._make_repo(staged=False)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _out, err = self.run_cli(
            "ask", "hi", "--outcome", "edited", "--outcome-task", "commit")
        self.assertEqual(code, 0, msg=err)
        row = self._read_ledger(repo)[0]
        self.assertEqual((row["task"], row["verdict"]), ("commit", "edited"))

    def test_outcome_task_without_outcome_exits_2(self):
        code, _out, err = self.run_cli(
            "ask", "hi", "--outcome-task", "commit")
        self.assertEqual(code, 2)
        self.assertIn("--outcome-task requires --outcome", err)

    def test_commit_push_outcome_defaults_to_commit_task(self):
        work, _bare = self._make_push_repo()   # existing fixture helper
        subprocess.run(["git", "branch", "-m", "work"], cwd=work, check=True)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        code, _out, err = self.run_cli(
            "commit-push", "--message", "feat: x", "--outcome", "used-as-is")
        self.assertEqual(code, 0, msg=err)
        row = self._read_ledger(work)[0]
        self.assertEqual(row["task"], "commit")

    def test_unwritable_ledger_never_changes_exit_or_stdout(self):
        # point usage_log_path at a DIRECTORY so the append fails
        os.chdir(self._tmp)
        os.environ.pop("OLLAMA_SKILLS_NO_USAGE", None)
        blocked_dir = Path(self._tmp) / "blocked-as-file"
        blocked_dir.mkdir()
        (Path(self._tmp) / ".ollama-skills.json").write_text(
            json.dumps({"usage_log_path": str(blocked_dir)}), encoding="utf-8")
        code, out, _err = self.run_cli(
            "draft-command", "list files", "--outcome", "used-as-is")
        self.assertEqual(code, 0, msg=out)
        self.assertIn("ls", out)

    def test_pr_skill_safety_wording_present(self):
        # A silent reword dropping draft-by-default or the deny-list would
        # defeat ollama-pr's safety story - pin the load-bearing wording as
        # normalized-whitespace PHRASES (not loose single-word needles that
        # "drafted"/"remains" would also satisfy).
        needles = [
            "UNTRUSTED DRAFT",
            "never pass `--ready` unless the user explicitly asked",
            "never force-push",
            "never `--web`",
            "head branch is main or master",
            "as a **draft** by default",
        ]
        rel = "skills/ollama-pr/SKILL.md"
        body = (ROOT / rel).read_text(encoding="utf-8")
        normalized = " ".join(body.split())
        for needle in needles:
            self.assertIn(needle, normalized, msg=f"{needle!r} missing from {rel}")

    def test_docker_skill_points_at_drafting_reference(self):
        skill = (ROOT / "skills" / "ollama-docker" / "SKILL.md").read_text(
            encoding="utf-8")
        ref_path = ROOT / "skills" / "ollama-docker" / "DRAFTING.md"
        self.assertIn("Read DRAFTING.md", skill)
        self.assertTrue(ref_path.exists(), "DRAFTING.md missing")
        ref = ref_path.read_text(encoding="utf-8")
        self.assertIn("DOMAIN PREAMBLE", ref)
        self.assertNotIn("DOMAIN PREAMBLE", skill)


class TrustTierProseTests(unittest.TestCase):
    """Pin the trust-tier canonical sentences (Task 5 of the trust-policy
    wave) byte-identical in every file the plan names. These sentences
    encode WHEN a draft may be trusted without full review (or must never
    be); a silent reword would silently loosen or tighten a trust tier
    without any test catching it."""

    ALL_11 = (
        "skills/ollama-ask/SKILL.md",
        "skills/ollama-commit/SKILL.md",
        "skills/ollama-shell/SKILL.md",
        "skills/ollama-code/SKILL.md",
        "skills/ollama-digest/SKILL.md",
        "skills/ollama-docker/SKILL.md",
        "skills/ollama-pr/SKILL.md",
        "skills/ollama-precommit/SKILL.md",
        "agents/ollama-git.md",
        "agents/ollama-coder.md",
        "agents/ollama-ops.md",
    )

    @staticmethod
    def _body(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    @classmethod
    def _normalized(cls, rel):
        # The canonical sentences are pinned byte-identical as CONTINUOUS
        # TEXT, but SKILL.md/agents prose wraps long lines at ~70-80 cols for
        # readability (same convention as test_pr_skill_safety_wording_present).
        # Normalizing whitespace lets the wrapped markdown match the
        # single-line canonical sentence without weakening the pin.
        return " ".join(cls._body(rel).split())

    def test_family1_untrusted_draft_gate_sentence_in_all_11(self):
        needle = "Every draft is an UNTRUSTED DRAFT until its tier's gate passes."
        for rel in self.ALL_11:
            self.assertIn(needle, self._normalized(rel), msg=f"missing from {rel}")

    def test_family2_digest_coverage_and_probe_rule(self):
        needle_a = ("Judge the digest against the coverage line: chunks "
                    "processed must equal total and dropped must be 0.")
        # Task 8 (digest-tune): the A/B audit showed both delegating sessions
        # already ran 3-4 probes against the old 2-probe cap -- the 2 was
        # aspirational, not achievable. The cap is now officially 3, and the
        # "two most load-bearing claims" count is dropped (the number was
        # never the point; the load-bearing-claims coverage was).
        needle_b = ("Run at most three probe commands (grep or Select-String, "
                    "never a file dump) against the source to check the "
                    "digest's most load-bearing claims. If coverage is "
                    "incomplete or a probe contradicts the digest, do the "
                    "task yourself right away - never rebuild the digest's "
                    "content from the source.")
        # ollama-ops has no digest path (it only drafts/runs shell chores via
        # draft-command) -- family 2 does not apply there; see fix round 1.
        for rel in ("skills/ollama-digest/SKILL.md", "skills/ollama-docker/SKILL.md"):
            body = self._normalized(rel)
            self.assertIn(needle_a, body, msg=f"coverage sentence missing from {rel}")
            self.assertIn(needle_b, body, msg=f"probe sentence missing from {rel}")

    def test_family2b_digest_acceptance_sentence(self):
        # Task 8 (digest-tune): the A/B audit recorded both digests as
        # "replaced" -- too thin to stand as the answer even when coverage
        # and probes passed. This sentence names the positive case
        # explicitly so a passing digest is reported, not silently redone.
        needle = ("A digest that passes the coverage check and your probes "
                  "IS the deliverable - report it as your answer, adding "
                  "only what your probes surfaced.")
        for rel in ("skills/ollama-digest/SKILL.md", "skills/ollama-docker/SKILL.md"):
            self.assertIn(needle, self._normalized(rel),
                          msg=f"acceptance sentence missing from {rel}")

    def test_family3_commit_auto_accept_and_regen_rule(self):
        needle_a = ("A conventional draft that exits 0 is used verbatim - "
                    "do not compare it against the stat output.")
        needle_b = ("If the draft plainly contradicts your hint, regenerate "
                    "once with a sharper hint and use what comes back; "
                    "never hand-edit a draft.")
        for rel in ("skills/ollama-commit/SKILL.md", "agents/ollama-git.md"):
            body = self._normalized(rel)
            self.assertIn(needle_a, body, msg=f"auto-accept sentence missing from {rel}")
            self.assertIn(needle_b, body, msg=f"regenerate sentence missing from {rel}")

    def test_family4_shell_classification_gate(self):
        needle_a = ("If the script prints classification: read-only, you "
                    "may run the draft without review.")
        needle_b = ("Any other draft gets your full review against the "
                    "task and the deny list before it runs.")
        for rel in ("skills/ollama-shell/SKILL.md", "skills/ollama-docker/SKILL.md",
                    "agents/ollama-ops.md"):
            body = self._normalized(rel)
            self.assertIn(needle_a, body, msg=f"read-only gate missing from {rel}")
            self.assertIn(needle_b, body, msg=f"full-review sentence missing from {rel}")

    def test_family5_code_apply_unread_gate(self):
        # Fix round (Task 7, I2): ollama-precommit's version of this gate was
        # unreachable by construction (its flow requires reading the flagged
        # patch, so "apply unread" never fires) -- the sentence was removed
        # from that file entirely and the pin narrowed to the two skills
        # whose workflow can actually reach it. precommit's own
        # flagged-lines-only rule is untouched.
        needle = ("Apply a draft unread only when a test you wrote "
                  "yourself covers the change and the suite passes after "
                  "applying; if the suite goes red, review the draft or "
                  "write the code yourself.")
        for rel in ("skills/ollama-code/SKILL.md", "agents/ollama-coder.md"):
            self.assertIn(needle, self._normalized(rel), msg=f"missing from {rel}")

    def test_family5_sentence_removed_from_precommit(self):
        """The apply-unread gate never fires in ollama-precommit's flow (it
        must read the flagged lines before drafting a fix at all), so the
        canonical sentence must not be present there post fix-round."""
        body = self._normalized("skills/ollama-precommit/SKILL.md")
        needle = ("Apply a draft unread only when a test you wrote "
                  "yourself covers the change and the suite passes after "
                  "applying")
        self.assertNotIn(needle, body)

    def test_family6_record_outcome_invariant_prefix_in_all_11(self):
        # 0.8: outcome recording folds into the next script call; the
        # dedicated record-outcome round trip is the fallback, not the norm.
        # Sentence 6 varies per file (own --task value); only the shared
        # invariant prefix is pinned across all 11 files.
        needle = ("When the draft's fate is decided, record it on your next "
                  "delegating call by adding `--outcome`")
        for rel in self.ALL_11:
            self.assertIn(needle, self._normalized(rel), msg=f"missing from {rel}")

    def test_family7_pr_size_gate_rule(self):
        needle = ("If pr-desc exits 2 for size, write the description "
                  "yourself - a large changeset needs your synthesis, not "
                  "a local draft.")
        self.assertIn(needle, self._normalized("skills/ollama-pr/SKILL.md"))

    def test_family8_denylist_pointer_conditional(self):
        # Progressive disclosure only saves tokens if the read is
        # conditional; pin the condition AND the read instruction together.
        head = ("If the script printed classification: read-only, run the "
                "draft without review. Any other draft: Read")
        tail = ("then the scope check (touches only what the user named) - "
                "before running.")
        for rel in ("skills/ollama-shell/SKILL.md", "agents/ollama-ops.md"):
            body = self._normalized(rel)
            self.assertIn(head, body, msg=f"conditional head missing from {rel}")
            self.assertIn(tail, body, msg=f"pointer tail missing from {rel}")
        self.assertIn("Read DENYLIST.md in this skill's folder first",
                      self._normalized("skills/ollama-shell/SKILL.md"))
        self.assertIn("skills/ollama-shell/DENYLIST.md",
                      self._body("agents/ollama-ops.md"))
        # docker variant (added in Task 3)
        docker = self._normalized("skills/ollama-docker/SKILL.md")
        self.assertIn(head, docker)
        self.assertIn(tail, docker)
        self.assertIn("Read both DENYLIST.md files first", docker)

    def test_coder_agent_pipes_suite_runs_through_digest(self):
        body = (ROOT / "agents" / "ollama-coder.md").read_text(encoding="utf-8")
        self.assertIn('2>&1 | python "$SCRIPT" summarize --kind test', body)
        self.assertIn("skills/ollama-digest/TESTS.md", body)


if __name__ == "__main__":
    unittest.main()
