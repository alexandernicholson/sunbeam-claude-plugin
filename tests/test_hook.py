#!/usr/bin/env python3
"""Unit & integration tests for sunbeam-claude-plugin (pure Python stdlib)."""
from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_cli  # noqa: E402
import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402


class _MockSunbeamHandler(http.server.BaseHTTPRequestHandler):
    last_payload: dict | None = None
    last_headers: dict | None = None
    mode: str = "hit"

    probes: list[tuple[str, str | None]] = []

    def do_GET(self):
        auth = self.headers.get("Authorization")
        _MockSunbeamHandler.probes.append((self.path, auth))
        if self.path == "/ai/sunbeam/v1/fold":
            if self.mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/health")
            elif self.mode == "denied":
                self.send_response(403, "private diagnostic")
            elif self.mode == "misrouted":
                self._send_json({"ready": True})
                return
            elif auth != "Bearer pantheon-test-key":
                self.send_response(401)
            else:
                self.send_response(204)
            self.end_headers()
            return
        if self.path == "/redirect-test":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()
            return
        if self.path == "/health":
            self._send_json({
                "status": "ok",
                "ready": True,
                "backend": "native-cuda",
                "model": "sunbeam-muse-glimmer",
                "exit_depths": [12, 16],
            })
            return
        if self.path == "/metrics":
            self._send_json({
                "total_requests": 12,
                "total_queries": 18,
                "total_tokens_in": 48000,
                "total_cached_tokens": 24000,
                "total_errors": 0,
                "avg_latency_ms": 210.5,
            })
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path.startswith("/redir"):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        _MockSunbeamHandler.last_payload = body
        _MockSunbeamHandler.last_headers = {k.lower(): v for k, v in self.headers.items()}
        doc_lines = body["document"].splitlines()
        if _MockSunbeamHandler.mode == "no_hits":
            resp = {
                "n_lines": len(doc_lines),
                "n_kept": 0,
                "abstention_tier": "no_hits",
                "latency_ms": 18.2,
                "tokens_in": 900,
                "cached_tokens": 0,
                "folded_document": "[Sunbeam: 0 relevant lines]",
            }
        else:
            kept = [doc_lines[0], doc_lines[min(5, len(doc_lines) - 1)], doc_lines[-1]]
            resp = {
                "n_lines": len(doc_lines),
                "n_kept": len(kept),
                "abstention_tier": "hit",
                "latency_ms": 24.5,
                "tokens_in": 1200,
                "cached_tokens": 800,
                "folded_document": "\n".join(f"{i+1:4d} | {ln}" for i, ln in enumerate(kept)),
            }
        self._send_json(resp)

    def _send_json(self, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        return


class TestSunbeamPluginV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSunbeamHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("SUNBEAM_"):
                del os.environ[k]
        os.environ["SUNBEAM_CONFIG_PATH"] = str(self.cfg_path)
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        _MockSunbeamHandler.mode = "hit"
        _MockSunbeamHandler.probes.clear()
        _MockSunbeamHandler.last_payload = None
        _MockSunbeamHandler.last_headers = None

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_config_presets_aliases_permissions_and_env_override(self):
        cfg = sunbeam_config.apply_preset("aggressive")
        self.assertEqual(cfg["preset"], "aggressive")
        self.assertEqual(cfg["budget"], 0.15)
        self.assertEqual(cfg["high_context_tokens"], 64000)
        mode = stat.S_IMODE(os.stat(self.cfg_path).st_mode)
        self.assertEqual(mode, 0o600)

        # Human-friendly aliases: percentage 20 -> 0.20, 45k -> 45000
        k, v, _ = sunbeam_config.update_setting("budget", "20")
        self.assertEqual((k, v), ("budget", 0.2))
        k2, v2, _ = sunbeam_config.update_setting("min-context", "45k")
        self.assertEqual((k2, v2), ("min_context_tokens", 45000))

        # Env override wins without mutating saved file
        os.environ["SUNBEAM_EFFORT"] = "low"
        eff_cfg, overrides = sunbeam_config.load_effective_config()
        self.assertEqual(eff_cfg["effort"], "low")
        self.assertEqual(overrides["effort"], "SUNBEAM_EFFORT")
        self.assertEqual(sunbeam_config.load_saved_config()["effort"], "high")

    def test_prompt_roundtrip_and_bash_fold(self):
        sid = "test-bash-v2"
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Why did pytest fail?"})
        big_out = "\n".join(f"test_case_{i} PASSED" for i in range(160))
        out = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -q"},
            "tool_response": {"stdout": big_out, "stderr": "", "interrupted": False},
        })
        self.assertIsNotNone(out)
        upd = out["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIn("Sunbeam · Bash", upd["stdout"])
        self.assertEqual(upd["interrupted"], False)
        self.assertIn("Why did pytest fail?", _MockSunbeamHandler.last_payload["query"])
        self.assertEqual(_MockSunbeamHandler.last_headers.get("x-session-id"), sid)
        sunbeam_hook.handle_session_end({"session_id": sid})

    def test_context_threshold_and_adaptive_pressure(self):
        sid = "test-adaptive"
        transcript = Path(self.tmp.name) / "transcript.jsonl"
        # Configure min_context=20k, high_context=50k
        sunbeam_config.update_setting("min-context", "20k")
        sunbeam_config.update_setting("high-context", "50k")
        sunbeam_config.update_setting("high-budget", "0.12")
        sunbeam_config.update_setting("high-min-lines", "50")

        # 1. Small transcript (~10k bytes -> ~2.2k tok < 20k) -> skipped!
        transcript.write_text("x" * 10_000, encoding="utf-8")
        doc_80 = "\n".join(f"line_{i} = {i}" for i in range(120))
        res_small = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "transcript_path": str(transcript),
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/a.py"},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/a.py", "content": doc_80}},
        })
        self.assertIsNone(res_small)

        # 2. Large transcript (~270k bytes -> ~60k tok >= 50k) -> adaptive pressure engages!
        # Even a 65-line doc (>= high_min_lines=50, < normal min_lines=100) gets folded at budget=0.12!
        transcript.write_text("x" * 270_000, encoding="utf-8")
        doc_65 = "\n".join(f"def fn_{i}(): return {i}  # padding text for size" for i in range(65))
        res_high = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "transcript_path": str(transcript),
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/b.py"},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/b.py", "content": doc_65}},
        })
        self.assertIsNotNone(res_high)
        self.assertAlmostEqual(_MockSunbeamHandler.last_payload["budget"], 0.12, places=3)
        self.assertIn("adaptive", res_high["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"])

    def test_pre_compact_and_post_compact_anchor_roundtrip(self):
        sid = "test-compact-anchor"
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Fix JWT expiry bug in auth.py"})
        transcript = Path(self.tmp.name) / "session.jsonl"
        entries = [
            {"message": {"role": "user", "content": "Fix JWT expiry bug in auth.py"}},
            {
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Checking auth.py for verify_jwt_expiry."},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "auth.py"}},
                    ],
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "content": "\n".join(f"def helper_{i}(): return {i}" for i in range(80))
                            + "\ndef verify_jwt_expiry(exp, now): raise TokenExpiredError()",
                        }
                    ],
                }
            },
        ]
        transcript.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")

        sunbeam_hook.handle_pre_compact({
            "session_id": sid,
            "transcript_path": str(transcript),
            "custom_instructions": "Keep exact error line",
        })
        anchor = sunbeam_hook.handle_post_compact({"session_id": sid})
        self.assertIsNotNone(anchor)
        self.assertIn("Sunbeam Compaction Anchor", anchor)
        # Consumed once so subsequent non-compact starts don't re-inject stale anchors
        self.assertIsNone(sunbeam_hook.handle_post_compact({"session_id": sid}))

    def test_read_narrow_limit_bypass_and_no_hits_and_fail_open(self):
        sid = "test-guards"
        doc = "\n".join(f"def fn_{i}(): return {i}" for i in range(150))
        # Narrow Read(limit=60) and explicit Read(offset=120, limit=120) both bypass folding!
        skipped = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/app.py", "offset": 40, "limit": 60},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/app.py", "content": doc}},
        })
        self.assertIsNone(skipped)
        skipped_zoom = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/app.py", "offset": 120, "limit": 120},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/app.py", "content": doc}},
        })
        self.assertIsNone(skipped_zoom)

        # Bash with 1-line stdout and 160-line stderr MUST fold stderr cleanly!
        err_out = "\n".join(f"error[E00{i}]: compiler failure line {i}" for i in range(160))
        bash_err = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "cargo check"},
            "tool_response": {"stdout": "ok\n", "stderr": err_out},
        })
        self.assertIsNotNone(bash_err)
        self.assertEqual(bash_err["hookSpecificOutput"]["updatedToolOutput"]["stdout"], "ok\n")
        self.assertIn("Sunbeam · Bash", bash_err["hookSpecificOutput"]["updatedToolOutput"]["stderr"])

        # Real Claude Code JSONL: tool_result inside role="user" must NOT overwrite latest_user
        tfile = Path(self.tmp.name) / "real_cc.jsonl"
        tfile.write_text(
            "\n".join([
                json.dumps({"message": {"role": "user", "content": "Fix auth bug"}}),
                json.dumps({"message": {"role": "assistant", "usage": {"input_tokens": 5000, "cache_read_input_tokens": 12000, "output_tokens": 400}, "content": [{"type": "text", "text": "Reading"}]}}),
                json.dumps({"message": {"role": "user", "content": [{"type": "tool_result", "content": "RAW_TOOL_DUMP_NOT_A_USER_PROMPT"}]}}),
            ]),
            encoding="utf-8",
        )
        doc_txt, latest_u = sunbeam_hook.extract_transcript_lines(str(tfile))
        self.assertEqual(latest_u, "Fix auth bug")
        self.assertIn("## [TOOL_RESULT]", doc_txt)
        # Active context tokens come from exact latest message.usage (17,400), ignoring file size!
        self.assertEqual(sunbeam_hook.estimate_context_tokens({"transcript_path": str(tfile)}), 17400)

        # Redirects blocked so Authorization header never leaks cross-origin!
        with self.assertRaises(Exception):
            sunbeam_hook.call_sunbeam_fold(
                base_url=f"http://127.0.0.1:{self.port}/redir",
                document="a\nb",
                query="q",
                effort="high",
                budget=0.2,
                session_id="s",
                timeout_s=2.0,
                api_key="secret-token",
            )

        # _probe_server works even if user saved URL ending in /v1/fold or /v1/spotlight!
        h, _, err = sunbeam_cli._probe_server(f"http://127.0.0.1:{self.port}/v1/spotlight")
        self.assertIsNotNone(h)
        self.assertEqual(err, "")

        # no_hits abstention
        _MockSunbeamHandler.mode = "no_hits"
        nh = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Grep",
            "tool_input": {"pattern": "missing"},
            "tool_response": {"content": doc},
        })
        self.assertIsNotNone(nh)
        self.assertIn("0/150 relevant lines", nh["hookSpecificOutput"]["updatedToolOutput"]["content"])

        # Fail-open on unreachable endpoint
        os.environ["SUNBEAM_URL"] = "http://127.0.0.1:1"
        os.environ["SUNBEAM_TIMEOUT_MS"] = "1000"
        self.assertIsNone(
            sunbeam_hook.handle_post_tool({
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": "cat big.log"},
                "tool_response": {"stdout": doc},
            })
        )

    def test_pantheon_status_and_config_use_the_free_authenticated_probe(self):
        root = os.environ["SUNBEAM_URL"] + "/ai/sunbeam"
        os.environ["SUNBEAM_API_KEY"] = "pantheon-test-key"
        for command, suffix, expected in [
            ("status", "", "ACTIVE"),
            ("config", "/v1/", "online"),
            ("status", "/v1/fold", "authenticated /v1/fold"),
        ]:
            with self.subTest(command=command, suffix=suffix):
                os.environ["SUNBEAM_URL"] = root + suffix
                output = subprocess.check_output(
                    [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), command], text=True
                )
                self.assertIn(expected, output)
                self.assertNotIn("Server Traffic", output)
                self.assertNotIn("pantheon-test-key", output)
        self.assertEqual(_MockSunbeamHandler.probes, [("/ai/sunbeam/v1/fold", "Bearer pantheon-test-key")] * 3)
        self.assertIsNone(_MockSunbeamHandler.last_payload)

    def test_pantheon_status_fails_closed_for_auth_errors_and_redirects(self):
        base = os.environ["SUNBEAM_URL"] + "/ai/sunbeam"
        for mode, key, expected in [
            ("hit", "", "SUNBEAM_API_KEY"),
            ("hit", "wrong-key", "401"),
            ("denied", "pantheon-test-key", "403"),
            ("redirect", "pantheon-test-key", "302"),
            ("misrouted", "pantheon-test-key", "200"),
        ]:
            with self.subTest(mode=mode, expected=expected):
                _MockSunbeamHandler.mode = mode
                health, metrics, error = sunbeam_cli._probe_server(base, api_key=key)
                self.assertIsNone(health)
                self.assertIsNone(metrics)
                self.assertIn(expected, error)
                self.assertNotIn("private diagnostic", error)
                self.assertNotIn("pantheon-test-key", error)
        self.assertEqual([p for p, _ in _MockSunbeamHandler.probes], ["/ai/sunbeam/v1/fold"] * 4)

    def test_status_does_not_reuse_another_servers_key_or_an_invalid_url(self):
        native = os.environ["SUNBEAM_URL"]
        root = native + "/ai/sunbeam"
        sunbeam_config.update_setting("url", native)
        sunbeam_config.update_setting("api-key", "native-only")
        os.environ["SUNBEAM_URL"] = root
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertIn("SUNBEAM_API_KEY", sunbeam_cli._probe_config(cfg)[2])

        sunbeam_config.update_setting("url", root)
        self.assertFalse(sunbeam_config.load_saved_config()["api_key"])
        os.environ["SUNBEAM_API_KEY"] = "pantheon-test-key"
        for invalid in ("http://example.org/ai/sunbeam", root + "?key=private", root + "#private"):
            os.environ["SUNBEAM_URL"] = invalid
            cfg, _ = sunbeam_config.load_effective_config()
            self.assertIn("Invalid Sunbeam URL", sunbeam_cli._probe_config(cfg)[2])
        self.assertEqual(_MockSunbeamHandler.probes, [])

    def test_native_probe_does_not_send_the_pantheon_key(self):
        health, metrics, error = sunbeam_cli._probe_server(
            os.environ["SUNBEAM_URL"], api_key="pantheon-test-key"
        )
        self.assertEqual(error, "")
        self.assertTrue(health["ready"])
        self.assertEqual(metrics["total_requests"], 12)
        self.assertEqual(_MockSunbeamHandler.probes, [("/health", None), ("/metrics", None)])

    def test_aesthetic_cli_status_and_config(self):
        env = dict(os.environ)
        p_cfg = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "config"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Configuration", p_cfg.stdout)
        self.assertIn("balanced", p_cfg.stdout)

        p_st = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "status"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Status", p_st.stdout)
        self.assertIn("● ACTIVE", p_st.stdout)


if __name__ == "__main__":
    unittest.main()
