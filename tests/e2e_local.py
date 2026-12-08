#!/usr/bin/env python3
"""Opt-in end-to-end test against a REAL local Ollama.

Run: RUN_OLLAMA_E2E=1 python tests/e2e_local.py
Optional: OLLAMA_SKILLS_MODEL=qwen2.5-coder:1.5b to pick the model for every task.

Prints one `E2E <name> <seconds>s` line per step. Exits 1 on any failure.
Skips politely (exit 0) when RUN_OLLAMA_E2E is not set.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ollama_ask.py"
sys.path.insert(0, str(ROOT / "tests"))

from support import rmtree_force  # noqa: E402

FAILING_PYTEST_CAPTURE = """\
============================= test session starts =============================
collected 2 items

tests/test_upload.py .F                                                  [100%]

=================================== FAILURES ===================================
_________________________________ test_retry __________________________________

    def test_retry():
>       assert upload(FailingClient(), b"blob") is True
E       assert False is True

src/uploader.py:31: AssertionError
=========================== short test summary info ============================
FAILED tests/test_upload.py::test_retry - assert False is True
========================= 1 failed, 1 passed in 0.08s ==========================
"""


def run_step(name: str, argv: list, cwd=None, stdin_text=None, env=None) -> str:
    started = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, str(SCRIPT)] + argv + ["--quiet"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=cwd, timeout=600, input=stdin_text,
            env={**os.environ, **env} if env else None,
        )
    except subprocess.TimeoutExpired:
        print(f"E2E {name} FAILED: no answer within 600s (is the model too big for this machine?)")
        sys.exit(1)
    seconds = time.monotonic() - started
    if result.returncode != 0:
        print(f"E2E {name} FAILED (exit {result.returncode}) after {seconds:.1f}s")
        print("stdout:", result.stdout.strip())
        print("stderr:", result.stderr.strip())
        sys.exit(1)
    print(f"E2E {name} {seconds:.1f}s")
    return result.stdout.strip()


def _server_refuses_overflow(model: str, prompt: str, num_ctx: int) -> bool:
    """True when the Ollama server itself answers HTTP 400 to an over-long
    prompt sent with truncate:false (stdlib only, no script involved)."""
    import json
    import urllib.error
    import urllib.request
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    if "://" not in host:
        host = "http://" + host
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "truncate": False,
                       "options": {"num_ctx": num_ctx, "num_predict": 1}})
    request = urllib.request.Request(
        host + "/api/generate", data=body.encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=600):
            return False
    except urllib.error.HTTPError as exc:
        return exc.code == 400


def main() -> int:
    if os.environ.get("RUN_OLLAMA_E2E") != "1":
        print("skipped (set RUN_OLLAMA_E2E=1 to run against a real local Ollama)")
        return 0

    run_step("health", ["health"])
    run_step("warmup", ["warmup", "--task", "commit"])
    out = run_step("ask", ["ask", "Reply with the single word OK"])
    print(f"  ask said: {out[:60]!r}")

    tmp = tempfile.mkdtemp(prefix="ollama_e2e_")
    try:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        (repo / "notify.py").write_text(
            "def notify(user, message):\n"
            "    if not user.email:\n"
            "        return False\n"
            "    send_email(user.email, message)\n"
            "    return True\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        message = run_step("commit-msg", ["commit-msg"], cwd=repo)
        print(f"  commit-msg said: {message!r}")
    finally:
        rmtree_force(tmp)

    docs_tmp = tempfile.mkdtemp(prefix="ollama_e2e_docs_")
    try:
        docs_repo = Path(docs_tmp) / "repo"
        docs_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=docs_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"],
                       cwd=docs_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=docs_repo, check=True)
        (docs_repo / "README.md").write_text(
            "# Sample project\n\nThis is a small sample project used for e2e testing.\n",
            encoding="utf-8",
        )
        (docs_repo / "docs").mkdir()
        (docs_repo / "docs" / "note.md").write_text(
            "# Note\n\nSome documentation notes about how this works.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=docs_repo, check=True)
        out = run_step("commit-msg-docs", ["commit-msg"], cwd=docs_repo)
        if not out.strip().startswith("docs:"):
            print(f"E2E commit-msg-docs FAILED: expected a docs: draft, got {out.strip()!r}")
            sys.exit(1)
        print(f"  commit-msg-docs said: {out!r}")
    finally:
        rmtree_force(docs_tmp)

    mixed_tmp = tempfile.mkdtemp(prefix="ollama_e2e_mixed_")
    try:
        mixed_repo = Path(mixed_tmp) / "repo"
        mixed_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=mixed_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"],
                       cwd=mixed_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=mixed_repo, check=True)
        (mixed_repo / "upload.py").write_text(
            "def upload(client, blob):\n"
            "    for attempt in range(3):\n"
            "        if client.put(blob):\n"
            "            return True\n"
            "    return False\n",
            encoding="utf-8",
        )
        (mixed_repo / "README.md").write_text(
            "# Uploader\n\nRetries uploads three times.\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=mixed_repo, check=True)
        out = run_step("commit-msg-hinted",
                       ["commit-msg", "--type", "feat",
                        "--hint", "add upload retry helper"], cwd=mixed_repo)
        if not out.strip().startswith("feat:"):
            print(f"E2E commit-msg-hinted FAILED: expected a feat: draft, got {out.strip()!r}")
            sys.exit(1)
        print(f"  commit-msg-hinted said: {out!r}")
    finally:
        rmtree_force(mixed_tmp)

    out = run_step("summarize-test",
                   ["summarize", "--kind", "test"],
                   stdin_text=FAILING_PYTEST_CAPTURE)
    if "tests: 1 passed, 1 failed, 0 errors" not in out:
        print(f"E2E summarize-test FAILED: counts header missing, got {out[:200]!r}")
        sys.exit(1)
    if "test_retry" not in out:
        print(f"E2E summarize-test FAILED: failing test id missing, got {out[:200]!r}")
        sys.exit(1)
    print(f"  summarize-test said: {out[:120]!r}")

    out = run_step("draft-command", ["draft-command", "show the five newest files in this folder"])
    print(f"  draft-command said: {out[:100]!r}...")

    sample = "\n".join(
        f"2026-07-14T09:30:0{i % 10}Z ERROR connection refused to db attempt {i}"
        for i in range(30)
    )
    digest = run_step("summarize", ["summarize", "--kind", "log"], stdin_text=sample)
    print(f"  summarize said: {digest[:100]!r}...")

    import json as _json
    usage_tmp = tempfile.mkdtemp(prefix="ollama_e2e_usage_")
    try:
        ledger = Path(usage_tmp) / "usage.jsonl"
        cfg_file = Path(usage_tmp) / "cfg.json"
        cfg_file.write_text(_json.dumps({"usage_log_path": str(ledger)}),
                            encoding="utf-8")
        env = {"OLLAMA_SKILLS_CONFIG": str(cfg_file)}
        run_step("ask-usage", ["ask", "Reply with the single word OK"], env=env)
        stats_json = run_step("stats-json", ["stats", "--json"], env=env)
        data = _json.loads(stats_json)
        if data["total"]["calls"] < 1 or data["total"]["local_tokens"] <= 0:
            print(f"E2E stats FAILED: no real usage recorded: {stats_json[:200]}")
            sys.exit(1)
        table = run_step("stats-table", ["stats"], env=env)
        print("  stats table:")
        for line in table.splitlines():
            print(f"    {line}")
    finally:
        rmtree_force(usage_tmp)

    # A prompt longer than num_ctx must be refused (exit 6), never silently
    # cut: the request carries truncate:false. On a server too old to know
    # the field the call succeeds instead, which is reported, not failed.
    ctx_tmp = tempfile.mkdtemp(prefix="ollama_e2e_ctx_")
    try:
        cfg_file = Path(ctx_tmp) / "cfg.json"
        cfg_file.write_text(_json.dumps(
            {"tasks": {"general": {"num_ctx": 256}}}), encoding="utf-8")
        long_prompt = "Summarize: " + " ".join(
            f"req={i:04d}-a7f3 status=503" for i in range(80))
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "ask", long_prompt, "--quiet"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600,
            env={**os.environ, "OLLAMA_SKILLS_CONFIG": str(cfg_file)})
        seconds = time.monotonic() - started
        if result.returncode == 6 and "context window" in result.stderr:
            print(f"E2E context-overflow {seconds:.1f}s (refused, exit 6)")
        elif result.returncode == 0:
            # Accepted: either the server is too old to know truncate:false,
            # or the script stopped sending it (a regression). Ask the
            # server directly with the same prompt and window to tell which.
            model = _json.loads(run_step("models-json", ["models", "--json"])
                                )["tasks"]["general"]["model"]
            if _server_refuses_overflow(model, long_prompt, 256):
                print("E2E context-overflow FAILED: this Ollama refuses "
                      "over-long prompts, but the script's request was "
                      "accepted - is truncate:false still being sent?")
                sys.exit(1)
            print(f"E2E context-overflow {seconds:.1f}s: NOT refused - this "
                  "Ollama ignores truncate:false (older server)")
        else:
            print(f"E2E context-overflow FAILED (exit {result.returncode})")
            print("stderr:", result.stderr.strip())
            sys.exit(1)
    finally:
        rmtree_force(ctx_tmp)

    print("E2E all green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
