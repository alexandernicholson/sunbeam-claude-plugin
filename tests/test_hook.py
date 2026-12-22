#!/usr/bin/env python3
"""Unit and mock-HTTP integration tests for sunbeam_hook.py (zero external dependencies)."""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sunbeam_hook as sh


class _MockSunbeamHandler(BaseHTTPRequestHandler):
    mode = "hit"
    last_req: dict = {}
    last_headers: dict = {}

    def log_message(self, format, *args):
        return

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        _MockSunbeamHandler.last_req = body
        _MockSunbeamHandler.last_headers = {k.lower(): v for k, v in self.headers.items()}
        lines = body["document"].splitlines()
        if _MockSunbeamHandler.mode == "no_hits":
            resp = {
                "n_lines": len(lines),
                "n_kept": 0,
                "abstention_tier": "no_hits",
                "latency_ms": 18.4,
                "tokens_in": 1200,
                "cached_tokens": 0,
                "folded_document": f"... [{len(lines)} lines omitted] ...",
            }
        else:
            kept = lines[:5]
            resp = {
                "n_lines": len(lines),
                "n_kept": len(kept),
                "abstention_tier": "hit",
                "latency_ms": 22.7,
                "tokens_in": 1200,
                "cached_tokens": 900,
                "folded_document": "\n".join(kept) + f"\n... [{len(lines) - 5} trailing lines omitted] ...",
            }
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestSunbeamHook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _MockSunbeamHandler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["SUNBEAM_MIN_LINES"] = "50"
        os.environ["SUNBEAM_DISABLED"] = "0"
        _MockSunbeamHandler.mode = "hit"

    def test_prompt_roundtrip_and_bash_fold(self):
        sh.handle_prompt({"session_id": "ses-test-1", "prompt": "Fix the auth token expiration bug"})
        long_out = "\n".join(f"line {i}: log entry payload value={i}" for i in range(200))
        out = sh.handle_post_tool({
            "session_id": "ses-test-1",
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_auth.py"},
            "tool_response": {"stdout": long_out, "stderr": "", "interrupted": False, "isImage": False},
        })
        self.assertIsNotNone(out)
        upd = out["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(upd["interrupted"], False)
        self.assertEqual(upd["isImage"], False)
        self.assertIn("[Sunbeam folded Bash:", upd["stdout"])
        self.assertIn("Fix the auth token expiration bug", _MockSunbeamHandler.last_req["query"])
        self.assertEqual(_MockSunbeamHandler.last_headers.get("x-session-id"), "ses-test-1")

    def test_read_file_shape_and_narrow_limit_bypass(self):
        long_code = "\n".join(f"def fn_{i}(): return {i}" for i in range(180))
        # Explicit narrow limit should bypass folding so Claude can zoom in!
        bypass = sh.handle_post_tool({
            "session_id": "ses-test-1",
            "tool_name": "Read",
            "tool_input": {"file_path": "src/app.py", "offset": 40, "limit": 40},
            "tool_response": {"type": "text", "file": {"filePath": "src/app.py", "content": long_code}},
        })
        self.assertIsNone(bypass)

        # Unbounded large Read folds cleanly and preserves nested file object shape
        folded = sh.handle_post_tool({
            "session_id": "ses-test-1",
            "tool_name": "Read",
            "tool_input": {"file_path": "src/app.py"},
            "tool_response": {"type": "text", "file": {"filePath": "src/app.py", "content": long_code}},
        })
        self.assertIsNotNone(folded)
        upd = folded["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(upd["type"], "text")
        self.assertEqual(upd["file"]["filePath"], "src/app.py")
        self.assertIn("use Read with explicit offset/limit", upd["file"]["content"])

    def test_no_hits_abstention(self):
        _MockSunbeamHandler.mode = "no_hits"
        long_out = "\n".join(f"noise line {i}" for i in range(120))
        out = sh.handle_post_tool({
            "session_id": "ses-test-2",
            "tool_name": "Grep",
            "tool_input": {"pattern": "missing_symbol"},
            "tool_response": {"content": long_out},
        })
        self.assertIsNotNone(out)
        self.assertIn("0 relevant lines detected", out["hookSpecificOutput"]["updatedToolOutput"]["content"])

    def test_short_output_and_fail_open_on_unreachable(self):
        short_out = "\n".join(f"line {i}" for i in range(10))
        self.assertIsNone(sh.handle_post_tool({
            "session_id": "ses-test-3",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "tool_response": {"stdout": short_out, "stderr": ""},
        }))

        os.environ["SUNBEAM_URL"] = "http://127.0.0.1:1"
        os.environ["SUNBEAM_TIMEOUT_MS"] = "500"
        long_out = "\n".join(f"line {i}" for i in range(120))
        self.assertIsNone(sh.handle_post_tool({
            "session_id": "ses-test-3",
            "tool_name": "Bash",
            "tool_input": {"command": "pytest"},
            "tool_response": {"stdout": long_out, "stderr": ""},
        }))


if __name__ == "__main__":
    unittest.main()
