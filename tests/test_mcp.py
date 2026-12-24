#!/usr/bin/env python3
"""Unit & stdio JSON-RPC integration tests for `scripts/sunbeam_mcp.py` (pure Python stdlib)."""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


class _MockMcpSunbeamHandler(http.server.BaseHTTPRequestHandler):
    mode: str = "hit"
    last_fold: dict | None = None
    last_spotlight: dict | None = None

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        if self.path.endswith("/v1/fold"):
            _MockMcpSunbeamHandler.last_fold = body
            lines = body["document"].splitlines()
            if _MockMcpSunbeamHandler.mode == "no_hits":
                resp = {
                    "n_lines": len(lines),
                    "n_kept": 0,
                    "abstention_tier": "no_hits",
                    "latency_ms": 11.5,
                    "tokens_in": 400,
                    "cached_tokens": 0,
                    "scores": [
                        {
                            "line": i,
                            "score": -1.5 + (0.9 if i == 42 else 0.0),
                            "evidence_prob": 0.12 if i == 42 else 0.01,
                            "dependency_prob": 0.05 if i < 2 else 0.01,
                            "kept": False,
                        }
                        for i in range(len(lines))
                    ],
                    "folded_document": "[Sunbeam: 0 relevant lines]",
                }
            else:
                kept_idx = sorted({0, min(10, len(lines) - 1), min(42, len(lines) - 1), len(lines) - 1})
                resp = {
                    "n_lines": len(lines),
                    "n_kept": len(kept_idx),
                    "abstention_tier": "hit",
                    "latency_ms": 14.2,
                    "tokens_in": 1500,
                    "cached_tokens": 1100,
                    "scores": [
                        {
                            "line": i,
                            "score": 4.2 if i in kept_idx else -3.0,
                            "evidence_prob": 0.94 if i in kept_idx else 0.01,
                            "dependency_prob": 0.80 if i == 0 else 0.02,
                            "kept": i in kept_idx,
                        }
                        for i in range(len(lines))
                    ],
                    "folded_document": "\n".join(lines[i] for i in kept_idx),
                }
            self._send_json(resp)
            return

        if self.path.endswith("/v1/spotlight"):
            _MockMcpSunbeamHandler.last_spotlight = body
            items = body.get("items") or []
            questions = body.get("questions") or {}
            answers = {}
            for idx, qid in enumerate(questions):
                if qid == "q3":
                    answers[qid] = {
                        "abstention_tier": "no_hits",
                        "latency_ms": 6.0,
                        "fused_scores": [-4.0] * len(items),
                        "evidence_probs": [0.01] * len(items),
                    }
                else:
                    target = min(len(items) - 1, 15 + idx * 30)
                    scores = [5.0 if i == target else -2.0 for i in range(len(items))]
                    ev = [0.95 if i == target else 0.02 for i in range(len(items))]
                    answers[qid] = {
                        "abstention_tier": "hit",
                        "latency_ms": 8.4,
                        "fused_scores": scores,
                        "evidence_probs": ev,
                    }
            self._send_json({
                "answers": answers,
                "usage": {"input_tokens": 2200, "cached_tokens": 1800},
            })
            return

        self.send_response(404)
        self.end_headers()

    def _send_json(self, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        return


class _McpClient:
    def __init__(self, proc: subprocess.Popen[str]):
        self.proc = proc
        self._id = 0

    def send_notification(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg: dict = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={stderr!r}")
        return json.loads(line)


class TestSunbeamMcpServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockMcpSunbeamHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "repo"
        self.workspace.mkdir()
        _MockMcpSunbeamHandler.mode = "hit"
        _MockMcpSunbeamHandler.last_fold = None
        _MockMcpSunbeamHandler.last_spotlight = None

        env = dict(os.environ)
        for k in list(env):
            if k.startswith("SUNBEAM_"):
                del env[k]
        env["HOME"] = self.tmp.name
        env["SUNBEAM_CONFIG_PATH"] = str(Path(self.tmp.name) / "config.json")
        env["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        env["NO_PROXY"] = "*"

        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_mcp.py")],
            cwd=str(self.workspace),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.client = _McpClient(self.proc)
        init = self.client.call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], "sunbeam")
        self.client.send_notification("notifications/initialized")

    def tearDown(self):
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        for s in (self.proc.stdout, self.proc.stderr):
            if s:
                s.close()
        self.tmp.cleanup()

    def test_protocol_handshake_tools_list_and_ping(self):
        pong = self.client.call("ping")
        self.assertEqual(pong["result"], {})

        tl = self.client.call("tools/list")
        tools = tl["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            [
                "sunbeam_find",
                "sunbeam_diff",
                "sunbeam_recall",
                "sunbeam_focus_file",
                "sunbeam_ask_many",
                "sunbeam_search_repo",
                "sunbeam_focus_log",
                "sunbeam_shake_session",
            ],
        )
        for t in tools:
            self.assertIn("inputSchema", t)
            self.assertIn("annotations", t)

        self.assertEqual(self.client.call("prompts/list")["result"]["prompts"], [])
        self.assertEqual(self.client.call("resources/list")["result"]["resources"], [])

    def test_focus_file_ask_many_search_repo_and_focus_log(self):
        # Create sample workspace files + ignored dirs + binary file
        py_lines = [f"def func_{i}(x): return x + {i}" for i in range(140)]
        py_lines[42] = "def verify_auth_token(tok): return tok.startswith('sb_')"
        src = self.workspace / "auth.py"
        src.write_text("\n".join(py_lines) + "\n", encoding="utf-8")

        (self.workspace / "small.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (self.workspace / "bin.dat").write_bytes(b"\x00\x01\x02binary")
        (self.workspace / "node_modules").mkdir()
        (self.workspace / "node_modules" / "ignored.js").write_text("def verify_auth_token() {}\n", encoding="utf-8")

        # 1. sunbeam_focus_file with 1-based line numbers & KV cache badge
        r_focus = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "auth.py", "query": "verify_auth_token"}},
        )["result"]
        self.assertFalse(r_focus["isError"])
        txt = r_focus["content"][0]["text"]
        self.assertIn("43→def verify_auth_token", txt)
        self.assertIn("[showing 16/140 lines — Read(offset, limit) for other ranges]", txt)
        self.assertNotIn("[Sunbeam ·", txt)

        # Small file returns verbatim without calling server
        r_small = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "small.py", "query": "x"}},
        )["result"]
        self.assertFalse(r_small["isError"])
        self.assertIn("small.py (2 lines):", r_small["content"][0]["text"])
        self.assertNotIn("[Sunbeam ·", r_small["content"][0]["text"])

        # Binary file returns clean error
        r_bin = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "bin.dat", "query": "header"}},
        )["result"]
        self.assertTrue(r_bin["isError"])
        self.assertIn("Binary file", r_bin["content"][0]["text"])

        # no_hits falls back to preview with 1-based line numbers
        _MockMcpSunbeamHandler.mode = "no_hits"
        r_prev = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "auth.py", "query": "unrelated"}},
        )["result"]
        self.assertFalse(r_prev["isError"])
        self.assertIn("43→def verify_auth_token", r_prev["content"][0]["text"])
        self.assertNotIn("[Sunbeam ·", r_prev["content"][0]["text"])
        _MockMcpSunbeamHandler.mode = "hit"

        # 2. sunbeam_ask_many batches 3 questions into one /v1/spotlight call
        r_many = self.client.call(
            "tools/call",
            {
                "name": "sunbeam_ask_many",
                "arguments": {
                    "path": "auth.py",
                    "questions": ["Where is auth verified?", "What prefix is checked?", "Where is SQL?"],
                },
            },
        )["result"]
        self.assertFalse(r_many["isError"])
        mtxt = r_many["content"][0]["text"]
        self.assertIn("auth.py (140 lines, 3 questions):", mtxt)
        self.assertNotIn("[Sunbeam", mtxt)
        self.assertIn("### Q1:", mtxt)
        self.assertIn("### Q3: Where is SQL?\n[0 matching lines]", mtxt)

        # 3. sunbeam_search_repo ranks auth.py and skips node_modules + binary
        r_repo = self.client.call(
            "tools/call",
            {"name": "sunbeam_search_repo", "arguments": {"query": "verify_auth_token", "root": str(self.workspace)}},
        )["result"]
        self.assertFalse(r_repo["isError"])
        rtxt = r_repo["content"][0]["text"]
        self.assertIn("`auth.py`", rtxt)
        self.assertNotIn("ignored.js", rtxt)
        self.assertNotIn("bin.dat", rtxt)

        # 4. sunbeam_focus_log strips ANSI escape codes from log file and raw text
        log_path = self.workspace / "build.log"
        log_lines = [f"\x1b[32mINFO\x1b[0m step {i} ok" for i in range(120)]
        log_lines[42] = "\x1b[31mERROR\x1b[0m AssertionError: expected 200 got 500"
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        r_log = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_log", "arguments": {"path": str(log_path), "query": "AssertionError"}},
        )["result"]
        self.assertFalse(r_log["isError"])
        ltxt = r_log["content"][0]["text"]
        self.assertNotIn("\x1b[", ltxt)
        self.assertIn("AssertionError: expected 200 got 500", ltxt)

    def test_mcp_shake_session_estimate_fork_and_compact(self):
        # Create a valid synthetic Claude Code session under temp HOME/.claude/projects/proj/
        proj_dir = Path(self.tmp.name) / ".claude" / "projects" / "demo-proj"
        proj_dir.mkdir(parents=True)
        sid = str(uuid.uuid4())
        tp = proj_dir / f"{sid}.jsonl"

        u1, a1, u2, a2, u3, a3 = [str(uuid.uuid4()) for _ in range(6)]
        big_out = "\n".join(f"log_line_{i}: processing item {i} with details" for i in range(160))
        rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": "Inspect server.py"}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "server.py"}}]}},
            {"type": "user", "uuid": u2, "parentUuid": a1, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": big_out}]}},
            {"type": "assistant", "uuid": a2, "parentUuid": u2, "sessionId": sid, "message": {"role": "assistant", "usage": {"input_tokens": 9000, "cache_read_input_tokens": 41000, "output_tokens": 500}, "content": [{"type": "text", "text": "Found bug at line 42."}]}},
            {"type": "user", "uuid": u3, "parentUuid": a2, "sessionId": sid, "message": {"role": "user", "content": "Fix line 42 now"}},
            {"type": "assistant", "uuid": a3, "parentUuid": u3, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Done!"}]}},
            {"type": "last-prompt", "leafUuid": a3, "sessionId": sid, "lastPrompt": "Fix line 42 now"},
        ]
        orig_raw = "\n".join(json.dumps(r) for r in rows) + "\n"
        tp.write_text(orig_raw, encoding="utf-8")

        r_est = self.client.call(
            "tools/call",
            {"name": "sunbeam_shake_session", "arguments": {"mode": "estimate", "transcript_path": sid, "keep_recent_turns": 1}},
        )["result"]
        self.assertFalse(r_est["isError"])
        est_obj = json.loads(r_est["content"][0]["text"])
        self.assertTrue(est_obj["ok"])
        self.assertEqual(est_obj["eligible_blocks"], 1)

        r_fork = self.client.call(
            "tools/call",
            {"name": "sunbeam_shake_session", "arguments": {"mode": "fork", "transcript_path": sid, "keep_recent_turns": 1}},
        )["result"]
        self.assertFalse(r_fork["isError"])
        fork_obj = json.loads(r_fork["content"][0]["text"])
        self.assertTrue(fork_obj["ok"])
        self.assertIn("claude --resume ", fork_obj["resume_cmd"])

        r_cmp = self.client.call(
            "tools/call",
            {"name": "sunbeam_shake_session", "arguments": {"mode": "compact", "transcript_path": sid, "keep_recent_turns": 1}},
        )["result"]
        self.assertFalse(r_cmp["isError"])
        cmp_obj = json.loads(r_cmp["content"][0]["text"])
        self.assertTrue(cmp_obj["ok"])
        self.assertEqual(cmp_obj["mode"], "compact")
        self.assertIn("claude --resume ", cmp_obj["resume_cmd"])
        # Original session is NEVER mutated by MCP tool!
        self.assertEqual(tp.read_text(encoding="utf-8"), orig_raw)

    def test_mcp_jsonrpc_strict_protocol_and_workspace_containment(self):
        # 1. Invalid JSON-RPC payloads return -32600 instead of hanging
        assert self.proc.stdin is not None and self.proc.stdout is not None
        for raw_payload in (
            "[]",
            '{"jsonrpc":"2.0","id":null,"method":"ping"}',
            '{"jsonrpc":"1.0","id":99,"method":"ping"}',
            '{"jsonrpc":"2.0","id":100}',
        ):
            self.proc.stdin.write(raw_payload + "\n")
            self.proc.stdin.flush()
            resp = json.loads(self.proc.stdout.readline())
            self.assertEqual(resp["error"]["code"], -32600)

        # Non-dict params / arguments return -32602
        bad_params = self.client.call("tools/call", {"name": "sunbeam_focus_file", "arguments": "not-an-object"})
        self.assertEqual(bad_params["error"]["code"], -32602)

        # 2. Invalid tool arguments return parameter validation errors (not network errors!)
        src = self.workspace / "ok.py"
        src.write_text("\n".join(f"x_{i} = {i}" for i in range(100)) + "\n", encoding="utf-8")
        bad_budget = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "ok.py", "query": "x", "budget": "not-a-float"}},
        )["result"]
        self.assertTrue(bad_budget["isError"])
        self.assertIn("budget", bad_budget["content"][0]["text"])
        self.assertNotIn("SUNBEAM_URL", bad_budget["content"][0]["text"])

        too_many_q = self.client.call(
            "tools/call",
            {"name": "sunbeam_ask_many", "arguments": {"path": "ok.py", "questions": [f"q{i}" for i in range(21)]}},
        )["result"]
        self.assertTrue(too_many_q["isError"])
        self.assertIn("At most 20", too_many_q["content"][0]["text"])

        # 3. Workspace containment blocks `../` traversal and symlinks pointing outside workspace!
        outside = Path(self.tmp.name) / "secret_outside.txt"
        outside.write_text("TOP_SECRET_OUTSIDE_WORKSPACE\n", encoding="utf-8")
        r_trav = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "../secret_outside.txt", "query": "secret"}},
        )["result"]
        self.assertTrue(r_trav["isError"])
        self.assertIn("escapes workspace root", r_trav["content"][0]["text"])

        link = self.workspace / "evil_link.txt"
        link.symlink_to(outside)
        r_sym = self.client.call(
            "tools/call",
            {"name": "sunbeam_focus_file", "arguments": {"path": "evil_link.txt", "query": "secret"}},
        )["result"]
        self.assertTrue(r_sym["isError"])
        self.assertIn("escapes workspace root", r_sym["content"][0]["text"])

        # 4. Non-string question element rejected & shake schema bounds (budget <= 0.50, keep <= 30) enforced
        bad_q_type = self.client.call(
            "tools/call",
            {"name": "sunbeam_ask_many", "arguments": {"path": "ok.py", "questions": [None]}},
        )["result"]
        self.assertTrue(bad_q_type["isError"])
        self.assertIn("must be a string", bad_q_type["content"][0]["text"])

        bad_shake_budget = self.client.call(
            "tools/call",
            {"name": "sunbeam_shake_session", "arguments": {"mode": "estimate", "budget": 0.90}},
        )["result"]
        self.assertTrue(bad_shake_budget["isError"])
        self.assertIn("0.5", bad_shake_budget["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
