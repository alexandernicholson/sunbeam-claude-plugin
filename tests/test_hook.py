#!/usr/bin/env python3
"""Unit & integration tests for sunbeam-claude-plugin (pure Python stdlib)."""
from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_cli  # noqa: E402
import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_shape  # noqa: E402


class _MockSunbeamHandler(http.server.BaseHTTPRequestHandler):
    last_payload: dict | None = None
    last_headers: dict | None = None
    last_path: str | None = None
    mode: str = "hit"

    probes: list[tuple[str, str | None]] = []
    probe_bodies: list[bytes] = []

    def do_GET(self):
        auth = self.headers.get("Authorization")
        _MockSunbeamHandler.probes.append((self.path, auth))
        _MockSunbeamHandler.probe_bodies.append(
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
        )
        if self.path.endswith("/v1/fold"):
            faults = {"denied": 403, "unauthorized": 401, "limited": 429, "missing": 404, "method": 405, "failed": 500}
            if self.mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/health")
            elif self.mode in faults:
                self.send_response(faults[self.mode], "private diagnostic test-credential")
            elif self.mode == "misrouted":
                self._send_json({"ready": True, "detail": "test-credential"})
                return
            elif self.mode == "accepted":
                self.send_response(202)
            elif auth != "Bearer test-credential":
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
        if self.path.endswith("/health"):
            self._send_json({
                "status": "ok",
                "ready": True,
                "backend": "native-cuda",
                "model": "test-model",
                "exit_depths": [12, 16],
            })
            return
        if self.path.endswith("/metrics"):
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
            self.send_header("Location", "/health")
            self.end_headers()
            return
        if not self.path.endswith("/v1/fold"):
            self.send_response(404)
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        _MockSunbeamHandler.last_path = self.path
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
                "scores": [
                    {
                        "line": i,
                        "score": -2.0 + (0.5 if i in (25, 75, 110) else 0.0),
                        "evidence_prob": 0.09 if i in (25, 75, 110) else 0.01,
                        "dependency_prob": 0.10 if i in (0, 1, 25) else 0.01,
                        "kept": False,
                    }
                    for i in range(len(doc_lines))
                ],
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
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("SUNBEAM_"):
                del os.environ[k]
        os.environ["SUNBEAM_CONFIG_PATH"] = str(self.cfg_path)
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["HOME"] = self.tmp.name
        os.environ["NO_PROXY"] = "*"
        cache = Path(self.tmp.name) / "cache"
        for patcher in (
            mock.patch.multiple(sunbeam_hook, CACHE_DIR=cache, STATE_DIR=cache / "state", STATS_FILE=cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_shape, STATE_DIR=cache / "state", SPILL_DIR=cache / "spills", LOCK_DIR=cache / "locks"),
            mock.patch.object(sunbeam_cli, "STATS_FILE", cache / "stats.jsonl"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        _MockSunbeamHandler.mode = "hit"
        _MockSunbeamHandler.probes.clear()
        _MockSunbeamHandler.probe_bodies.clear()
        _MockSunbeamHandler.last_payload = None
        _MockSunbeamHandler.last_headers = None
        _MockSunbeamHandler.last_path = None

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
        self.assertIn("[showing 3/160 lines — full output at ", upd["stdout"])
        self.assertNotIn("[Sunbeam ·", upd["stdout"])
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
        upd_content = res_high["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        self.assertIn("[showing 3/65 lines — Read(offset, limit) for other ranges]", upd_content)
        self.assertNotIn("[Sunbeam ·", upd_content)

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
        self.assertIn("Key verbatim evidence from earlier turns:", anchor)
        self.assertNotIn("[Sunbeam", anchor)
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
        self.assertIn("[showing 3/160 lines — full output at ", bash_err["hookSpecificOutput"]["updatedToolOutput"]["stderr"])
        self.assertNotIn("[Sunbeam ·", bash_err["hookSpecificOutput"]["updatedToolOutput"]["stderr"])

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
        with self.assertRaises(urllib.error.HTTPError) as refused:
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
        with refused.exception as response:
            self.assertEqual(response.code, 302)
        self.assertEqual(_MockSunbeamHandler.probes, [])

        # _probe_server works even if user saved URL ending in /v1/fold or /v1/spotlight!
        h, _, err = sunbeam_cli._probe_server(f"http://127.0.0.1:{self.port}/v1/spotlight")
        self.assertIsNotNone(h)
        self.assertEqual(err, "")

        # no_hits abstention: Grep and general Bash commands keep strict 0/N abstention,
        # while explicit file views (`Bash(cat CMakeLists.txt)` and `Read`) return a compact preview!
        _MockSunbeamHandler.mode = "no_hits"
        nh = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Grep",
            "tool_input": {"pattern": "missing"},
            "tool_response": {"content": doc},
        })
        self.assertIsNotNone(nh)
        self.assertIn("0/150 matching lines", nh["hookSpecificOutput"]["updatedToolOutput"]["content"])
        self.assertNotIn("[Sunbeam ·", nh["hookSpecificOutput"]["updatedToolOutput"]["content"])

        piped_doc = "\n".join(f"piped_grep_row_{i}: candidate entry {i}" for i in range(150))
        nh_piped = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "cat CMakeLists.txt | grep MISSING"},
            "tool_response": {"stdout": piped_doc, "stderr": ""},
        })
        self.assertIsNotNone(nh_piped)
        self.assertIn("0/150 matching lines", nh_piped["hookSpecificOutput"]["updatedToolOutput"]["stdout"])
        self.assertNotIn("[Sunbeam ·", nh_piped["hookSpecificOutput"]["updatedToolOutput"]["stdout"])

        cmake_doc = "\n".join(
            [
                "cmake_minimum_required(VERSION 3.24)",
                "project(demo_app LANGUAGES CXX)",
                *[f"set(OPT_{i} ON)" for i in range(2, 150)],
            ]
        )
        nh_cat = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "cat CMakeLists.txt"},
            "tool_response": {"stdout": cmake_doc, "stderr": ""},
        })
        self.assertIsNotNone(nh_cat)
        cat_out = nh_cat["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
        self.assertIn("[showing 27/150 lines — full output at ", cat_out)
        self.assertNotIn("[Sunbeam ·", cat_out)
        self.assertNotIn("0/150 relevant lines", cat_out)
        self.assertIn("cmake_minimum_required(VERSION 3.24)", cat_out)
        self.assertIn("set(OPT_75 ON)", cat_out)
        self.assertIn("build targets", _MockSunbeamHandler.last_payload["query"])

        nh_read = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/CMakeLists.txt"},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/CMakeLists.txt", "content": cmake_doc}},
        })
        self.assertIsNotNone(nh_read)
        read_out = nh_read["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        self.assertIn("[showing 27/150 lines — Read(offset, limit) for other ranges]", read_out)
        self.assertNotIn("[Sunbeam ·", read_out)
        self.assertNotIn("0/150 relevant lines", read_out)
        self.assertIn("set(OPT_25 ON)", read_out)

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

    def test_authenticated_probes_and_folds_accept_any_prefix_and_version_suffix(self):
        base = os.environ["SUNBEAM_URL"]
        for prefix in ("", "/context", "/services/folding"):
            for suffix in ("", "/", "/v1", "/v1/", "/v1/fold/", "/v1/spotlight/"):
                with self.subTest(prefix=prefix, suffix=suffix):
                    endpoint = base + prefix + suffix
                    health, metrics, error = sunbeam_cli._probe_server(endpoint, api_key="test-credential")
                    self.assertEqual(error, "")
                    self.assertTrue(health["authenticated"])
                    self.assertIsNone(metrics)
                    self.assertEqual(_MockSunbeamHandler.probes[-1], (prefix + "/v1/fold", "Bearer test-credential"))
                    self.assertEqual(_MockSunbeamHandler.probe_bodies[-1], b"")
                    sunbeam_hook.call_sunbeam_fold(
                        endpoint, "one\ntwo\nthree", "query", "high", 0.2, "test-session", 2.0,
                        api_key="test-credential",
                    )
                    self.assertEqual(_MockSunbeamHandler.last_path, prefix + "/v1/fold")
                    self.assertEqual(_MockSunbeamHandler.last_headers["authorization"], "Bearer test-credential")

    def test_authenticated_status_and_config_show_no_model_metrics_or_key_fragments(self):
        os.environ["SUNBEAM_API_KEY"] = "test-credential"
        os.environ["SUNBEAM_URL"] += "/services/folding/v1"
        for command, expected in (("status", "Bearer · GET /v1/fold · HTTP 204"), ("config", "online")):
            with self.subTest(command=command):
                output = subprocess.check_output(
                    [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), command], text=True
                )
                self.assertIn(expected, output)
                self.assertNotIn("Server Traffic", output)
                self.assertNotIn("Model", output)
                self.assertNotIn("test-credential", output)
                self.assertNotIn("test••••", output)
        self.assertEqual(_MockSunbeamHandler.probes, [("/services/folding/v1/fold", "Bearer test-credential")] * 2)
        self.assertEqual(_MockSunbeamHandler.probe_bodies, [b"", b""])
        self.assertIsNone(_MockSunbeamHandler.last_payload)

    def test_authenticated_status_requires_exact_204_and_never_follows_redirects(self):
        for mode, key, expected in (
            ("hit", "wrong-key", "401"),
            ("denied", "test-credential", "403"),
            ("limited", "test-credential", "429"),
            ("missing", "test-credential", "404"),
            ("method", "test-credential", "405"),
            ("redirect", "test-credential", "Redirect blocked"),
            ("misrouted", "test-credential", "Expected HTTP 204"),
            ("accepted", "test-credential", "Expected HTTP 204"),
            ("failed", "test-credential", "server availability"),
        ):
            with self.subTest(mode=mode):
                _MockSunbeamHandler.mode = mode
                health, metrics, error = sunbeam_cli._probe_server(os.environ["SUNBEAM_URL"], api_key=key)
                self.assertIsNone(health)
                self.assertIsNone(metrics)
                self.assertIn(expected, error)
                self.assertNotIn("private diagnostic", error)
                self.assertNotIn(key, error)
        self.assertEqual([p for p, _ in _MockSunbeamHandler.probes], ["/v1/fold"] * 9)
        self.assertIsNone(_MockSunbeamHandler.last_payload)

    def test_endpoint_changes_clear_saved_credentials_but_equivalent_urls_keep_them(self):
        base = os.environ["SUNBEAM_URL"]
        sunbeam_config.update_setting("url", base + "/context")
        sunbeam_config.update_setting("api-key", "saved-credential")
        os.environ["SUNBEAM_URL"] = base + "/context/v1/fold/"
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertEqual(cfg["api_key"], "saved-credential")
        sunbeam_config.update_setting("url", base + "/context/v1/")
        self.assertEqual(sunbeam_config.load_saved_config()["api_key"], "saved-credential")

        os.environ["SUNBEAM_URL"] = base + "/services/folding"
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertEqual(cfg["api_key"], "")
        health, _, error = sunbeam_cli._probe_config(cfg)
        self.assertEqual(error, "")
        self.assertEqual(health["model"], "test-model")
        self.assertEqual(_MockSunbeamHandler.probes, [("/services/folding/health", None), ("/services/folding/metrics", None)])
        os.environ["SUNBEAM_API_KEY"] = "test-credential"
        cfg, _ = sunbeam_config.load_effective_config()
        self.assertEqual(sunbeam_cli._probe_config(cfg)[2], "")

        sunbeam_config.update_setting("url", base + "/services/folding")
        self.assertEqual(sunbeam_config.load_saved_config()["api_key"], "")
        self.assertEqual(sunbeam_config.load_saved_config()["url"], base + "/services/folding")

    def test_setup_preserves_keys_only_for_the_same_normalized_endpoint(self):
        base = os.environ.pop("SUNBEAM_URL")
        for entered, expected_key, expected_path in (
            (base + "/context/v1/fold/", "test-credential", "/context/v1/fold"),
            (base + "/services/folding", "", "/services/folding/health"),
        ):
            with self.subTest(entered=entered):
                sunbeam_config.update_setting("url", base + "/context")
                sunbeam_config.update_setting("api-key", "test-credential")
                _MockSunbeamHandler.probes.clear()
                output = io.StringIO()
                with mock.patch("builtins.input", side_effect=[entered, "", ""]), \
                        mock.patch.object(sunbeam_cli.getpass, "getpass", return_value=""), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(sunbeam_cli.cmd_setup(), 0)
                self.assertEqual(sunbeam_config.load_saved_config()["api_key"], expected_key)
                self.assertEqual(_MockSunbeamHandler.probes[0][0], expected_path)
                self.assertEqual(_MockSunbeamHandler.probes[0][1], "Bearer test-credential" if expected_key else None)
                self.assertNotIn("test-credential", output.getvalue())

    def test_malformed_urls_fail_before_status_or_fold_can_send_credentials(self):
        invalid_urls = (
            "not-a-url", "ftp://example.org", "https://", "https://example.org:bad",
            "https://example.org:65536", "https://example.org:0", "https://example.org:",
            "http://[::1", "http://[::1]other", "https://bad_host.example",
            "https://example.org?private=hidden", "https://example.org#hidden",
            "https://user:hidden@example.org", "https://@example.org",
            "https://example.org/a\nb", "https://example.org\\hidden",
            "https://example.org/%invalid", "https://example.org/?",
        )
        with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
            for endpoint in invalid_urls:
                with self.subTest(endpoint=endpoint):
                    health, metrics, error = sunbeam_cli._probe_server(endpoint, api_key="test-credential")
                    self.assertIsNone(health)
                    self.assertIsNone(metrics)
                    self.assertTrue(error)
                    self.assertNotIn("hidden", error)
                    with self.assertRaises(ValueError):
                        sunbeam_hook.call_sunbeam_fold(endpoint, "document", "query", "high", 0.2, "s", 2.0, "test-credential")
            opener.assert_not_called()

        for endpoint in invalid_urls:
            os.environ["SUNBEAM_URL"] = endpoint
            cfg, _ = sunbeam_config.load_effective_config()
            self.assertEqual(cfg["url"], "")

    def test_invalid_saved_url_and_reset_never_fall_back_with_a_stale_key(self):
        self.cfg_path.write_text(json.dumps({"url": "https://invalid:port", "api_key": "saved-credential"}))
        os.environ.pop("SUNBEAM_URL")
        for cfg in (sunbeam_config.load_saved_config(), sunbeam_config.reset_config()):
            self.assertEqual(cfg["url"], "")
            with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
                self.assertIn("Invalid Sunbeam URL", sunbeam_cli._probe_config(cfg)[2])
                opener.assert_not_called()

    def test_http_bearer_is_blocked_for_remote_lan_and_loopback_lookalikes(self):
        with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
            for endpoint in (
                "http://example.org", "http://example.org/context",
                "http://192.168.1.10:8091", "http://10.0.0.10",
                "http://localhost.example.org", "http://127.0.0.1.example.org",
                "http://[2001:db8::1]", "http://2130706433",
            ):
                with self.subTest(endpoint=endpoint):
                    health, metrics, error = sunbeam_cli._probe_server(endpoint, api_key="test-credential")
                    self.assertIsNone(health)
                    self.assertIsNone(metrics)
                    self.assertIn("HTTPS is required", error)
                    with self.assertRaisesRegex(ValueError, "HTTPS is required"):
                        sunbeam_hook.call_sunbeam_fold(endpoint, "document", "query", "high", 0.2, "s", 2.0, "test-credential")
            opener.assert_not_called()

    def test_https_and_real_loopback_use_bearer_for_both_status_and_fold(self):
        with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
            response = opener.return_value.__enter__.return_value
            response.status = 204
            response.read.return_value = b'{"folded_document":"one","n_kept":1}'
            for endpoint in (
                "https://fold.example.org", "https://another.example.net/arbitrary/prefix",
                "http://127.0.0.2:8091", "http://localhost:8091", "http://[::1]:8091",
            ):
                with self.subTest(endpoint=endpoint):
                    self.assertEqual(sunbeam_cli._probe_server(endpoint, api_key="test-credential")[2], "")
                    request = opener.call_args.args[0]
                    self.assertEqual(request.full_url, endpoint + "/v1/fold")
                    self.assertEqual(request.get_method(), "GET")
                    self.assertIsNone(request.data)
                    self.assertEqual(request.get_header("Authorization"), "Bearer test-credential")
                    sunbeam_hook.call_sunbeam_fold(endpoint, "document", "query", "high", 0.2, "s", 2.0, "test-credential")
                    request = opener.call_args.args[0]
                    self.assertEqual(request.full_url, endpoint + "/v1/fold")
                    self.assertEqual(request.get_method(), "POST")
                    self.assertEqual(request.get_header("Authorization"), "Bearer test-credential")

    def test_native_mode_keeps_model_metrics_and_uncredentialed_lan_requests(self):
        base = os.environ["SUNBEAM_URL"]
        for prefix in ("", "/context", "/services/folding"):
            health, metrics, error = sunbeam_cli._probe_server(base + prefix + "/v1/")
            self.assertEqual(error, "")
            self.assertEqual(health["model"], "test-model")
            self.assertEqual(metrics["total_requests"], 12)
            self.assertEqual(_MockSunbeamHandler.probes[-2:], [(prefix + "/health", None), (prefix + "/metrics", None)])
        with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
            response = opener.return_value.__enter__.return_value
            response.read.return_value = b'{"ready":true,"model":"lan-model"}'
            health, _, error = sunbeam_cli._probe_server("http://192.168.1.10:8091/context")
            self.assertEqual(error, "")
            self.assertEqual(health["model"], "lan-model")
            sunbeam_hook.call_sunbeam_fold("http://192.168.1.10:8091/context", "document", "query", "high", 0.2, "s", 2.0)
            for call in opener.call_args_list:
                self.assertIsNone(call.args[0].get_header("Authorization"))

    def test_invalid_credentials_and_untrusted_errors_never_leak_to_output(self):
        for key in ("test\r\nInjected: credential", "test credential", "credential\u2600"):
            with self.subTest(key=key), mock.patch.object(sunbeam_hook._HTTP_OPENER, "open") as opener:
                self.assertIn("Invalid API key", sunbeam_cli._probe_server(os.environ["SUNBEAM_URL"], api_key=key)[2])
                with self.assertRaises(ValueError):
                    sunbeam_hook.call_sunbeam_fold(os.environ["SUNBEAM_URL"], "document", "query", "high", 0.2, "s", 2.0, key)
                opener.assert_not_called()
        for key in ("tiny", "test-credential", "very-long-synthetic-credential"):
            masked = sunbeam_cli._mask_key(key)
            self.assertNotIn(key, masked)
            if len(key) > 8:
                self.assertNotIn(key[:4], masked)
                self.assertNotIn(key[-4:], masked)

        os.environ["SUNBEAM_API_KEY"] = "test-credential"
        os.environ["SUNBEAM_DEBUG"] = "true"
        source = Path(self.tmp.name) / "document.txt"
        source.write_text("one\ntwo\nthree")
        errors = (
            urllib.error.HTTPError("https://example.org/test-credential", 403, "private diagnostic test-credential", {}, None),
            ValueError("private diagnostic test-credential"),
        )
        for error in errors:
            output = io.StringIO()
            with mock.patch.object(sunbeam_hook._HTTP_OPENER, "open", side_effect=error), contextlib.redirect_stderr(output):
                self.assertEqual(sunbeam_cli.cmd_fold(str(source), "query"), 1)
                self.assertIsNone(sunbeam_hook.handle_post_tool({
                    "session_id": "redaction", "tool_name": "Bash",
                    "tool_input": {"command": "build"},
                    "tool_response": {"stdout": "\n".join("output" for _ in range(150))},
                }))
            self.assertNotIn("test-credential", output.getvalue())
            self.assertNotIn("private diagnostic", output.getvalue())
            self.assertIn("Sunbeam", output.getvalue())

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
        self.assertIn("Exit Auto-Shake", p_st.stdout)
        self.assertIn("MCP + Scout", p_st.stdout)

    def test_webfetch_and_external_mcp_folding_and_self_exclusion(self):
        sid = "test-v03-tools"
        sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Check API pagination docs", "cwd": self.tmp.name})
        big_doc = "\n".join(f"Section {i}: pagination cursor documentation line {i}" for i in range(150))

        # 1. WebFetch dict folds `result` and updates `bytes`
        wf = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "WebFetch",
            "tool_input": {"url": "https://docs.example.org/api", "prompt": "Find cursor pagination"},
            "tool_response": {"result": big_doc, "bytes": len(big_doc.encode("utf-8")), "code": 200},
        })
        self.assertIsNotNone(wf)
        upd_wf = wf["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIn("[showing 3/150 lines — full output at ", upd_wf["result"])
        self.assertNotIn("[Sunbeam ·", upd_wf["result"])
        self.assertEqual(upd_wf["bytes"], len(upd_wf["result"].encode("utf-8")))
        self.assertIn("https://docs.example.org/api", _MockSunbeamHandler.last_payload["query"])

        # WebFetch uses preview fallback (never wipes to 0/N) on no_hits
        _MockSunbeamHandler.mode = "no_hits"
        wf_nh_doc = "\n".join(f"Changelog release {i}: unrelated release note entry {i}" for i in range(150))
        wf_nh = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "WebFetch",
            "tool_input": {"url": "https://docs.example.org/changelog", "prompt": "Find cursor pagination"},
            "tool_response": {"result": wf_nh_doc},
        })
        self.assertIsNotNone(wf_nh)
        wf_nh_res = wf_nh["hookSpecificOutput"]["updatedToolOutput"]["result"]
        self.assertIn("Changelog release 0", wf_nh_res)
        self.assertNotIn("[Sunbeam ·", wf_nh_res)
        _MockSunbeamHandler.mode = "hit"

        # 2. External MCP tool: folds text blocks, keeps image blocks verbatim, scrubs secret keys from query
        gh_doc = "\n".join(f"Issue #42 comment {i}: reproducing timeout in worker pool {i}" for i in range(150))
        ext = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "tool_name": "mcp__github__get_issue",
            "tool_input": {"repo": "org/app", "issue": 42, "api_token": "SUPER_SECRET_SHOULD_NOT_APPEAR"},
            "tool_response": [
                {"type": "text", "text": gh_doc},
                {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"},
            ],
        })
        self.assertIsNotNone(ext)
        blocks = ext["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIn("[showing 3/150 lines — full output at ", blocks[0]["text"])
        self.assertNotIn("[Sunbeam ·", blocks[0]["text"])
        self.assertEqual(blocks[1]["data"], "iVBORw0KGgo=")
        self.assertNotIn("SUPER_SECRET_SHOULD_NOT_APPEAR", _MockSunbeamHandler.last_payload["query"])

        # 3. Strict self-exclusion: Sunbeam's own MCP tools are NEVER re-folded!
        for own_tool in (
            "mcp__sunbeam__sunbeam_focus_file",
            "mcp__plugin_sunbeam_sunbeam__sunbeam_focus_file",
            "mcp__plugin_sunbeam_sunbeam__sunbeam_ask_many",
        ):
            self.assertIsNone(
                sunbeam_hook.handle_post_tool({
                    "session_id": sid,
                    "tool_name": own_tool,
                    "tool_input": {"path": "app.py", "query": "main"},
                    "tool_response": big_doc,
                })
            )

    def test_live_turn_context_and_cwd_session_bridge(self):
        sid = "test-live-turn"
        transcript = Path(self.tmp.name) / "live.jsonl"
        transcript.write_text(
            "\n".join([
                json.dumps({"type": "user", "message": {"role": "user", "content": "Debug TLS handshake timeout"}}),
                json.dumps({
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Inspecting retry_backoff in client.py next."}],
                    },
                }),
            ]),
            encoding="utf-8",
        )
        sunbeam_hook.handle_prompt({
            "session_id": sid,
            "prompt": "Debug TLS handshake timeout",
            "cwd": self.tmp.name,
            "transcript_path": str(transcript),
        })
        bridged = sunbeam_hook.sunbeam_client.load_cwd_session(self.tmp.name, state_dir=sunbeam_hook.STATE_DIR)
        self.assertIsNotNone(bridged)
        self.assertEqual(bridged["session_id"], sid)
        self.assertEqual(bridged["transcript_path"], str(transcript))

        big_code = "\n".join(f"def step_{i}(): return {i}" for i in range(150))
        res = sunbeam_hook.handle_post_tool({
            "session_id": sid,
            "cwd": self.tmp.name,
            "transcript_path": str(transcript),
            "tool_name": "Read",
            "tool_input": {"file_path": "/repo/client.py"},
            "tool_response": {"type": "text", "file": {"filePath": "/repo/client.py", "content": big_code}},
        })
        self.assertIsNotNone(res)
        self.assertIn("Inspecting retry_backoff in client.py next.", _MockSunbeamHandler.last_payload["query"])

    def test_session_end_detached_exit_shake_gating(self):
        sid = "test-exit-shake"
        transcript = Path(self.tmp.name) / "big_session.jsonl"
        transcript.write_text(
            json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "usage": {"input_tokens": 5000, "cache_read_input_tokens": 90000, "output_tokens": 500}},
            }) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(sunbeam_hook, "_spawn_exit_shake_worker", return_value=True) as spawner:
            # 1. `/clear` must NEVER trigger exit-shake
            self.assertFalse(sunbeam_hook.handle_session_end({
                "session_id": sid, "transcript_path": str(transcript), "reason": "clear", "cwd": self.tmp.name,
            }))
            spawner.assert_not_called()

            # 2. Below threshold (95.5k < 120k) -> skipped
            sunbeam_config.update_setting("shake-min-context", "120k")
            self.assertFalse(sunbeam_hook.handle_session_end({
                "session_id": sid, "transcript_path": str(transcript), "reason": "prompt_input_exit", "cwd": self.tmp.name,
            }))
            spawner.assert_not_called()

            # 3. Above threshold (95.5k >= 80k) -> spawns detached exit-worker!
            sunbeam_config.update_setting("shake-min-context", "80k")
            self.assertTrue(sunbeam_hook.handle_session_end({
                "session_id": sid, "transcript_path": str(transcript), "reason": "prompt_input_exit", "cwd": self.tmp.name,
            }))
            spawner.assert_called_once_with(str(transcript), "prompt_input_exit", self.tmp.name)

            # 4. Disabled via shake-on-exit=off -> skipped
            spawner.reset_mock()
            sunbeam_config.update_setting("shake-on-exit", "off")
            self.assertFalse(sunbeam_hook.handle_session_end({
                "session_id": sid, "transcript_path": str(transcript), "reason": "prompt_input_exit", "cwd": self.tmp.name,
            }))
            spawner.assert_not_called()

            # 5. Non-exit reasons (e.g. "resume") are rejected by allowlist
            sunbeam_config.update_setting("shake-on-exit", "on")
            self.assertFalse(sunbeam_hook.handle_session_end({
                "session_id": sid, "transcript_path": str(transcript), "reason": "resume", "cwd": self.tmp.name,
            }))
            spawner.assert_not_called()

    def test_loop1_hardening_live_turn_boundary_nested_secrets_corrupt_cfg_and_banners(self):
        # 1. Stale assistant text from a prior turn must NOT bleed past the latest human prompt!
        t_cross = Path(self.tmp.name) / "cross_turn.jsonl"
        t_cross.write_text(
            "\n".join([
                json.dumps({"type": "user", "message": {"role": "user", "content": "Old task"}}),
                json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "STALE_PRIOR_TURN_PROSE"}]}}),
                json.dumps({"type": "user", "message": {"role": "user", "content": "Brand new task"}}),
            ]),
            encoding="utf-8",
        )
        asst, usr = sunbeam_hook.extract_live_turn_context(str(t_cross))
        self.assertEqual(usr, "Brand new task")
        self.assertEqual(asst, "")

        # 2. Nested secrets & WebFetch query params scrubbed from remote fold query
        q_mcp = sunbeam_hook.build_query(
            "mcp__api__call",
            {"headers": {"Authorization": "Bearer TOP_SECRET_JWT"}, "nested": {"api_key": "SECRET_KEY_2"}, "repo": "org/app"},
            "Check endpoint",
        )
        self.assertNotIn("TOP_SECRET_JWT", q_mcp)
        self.assertNotIn("SECRET_KEY_2", q_mcp)
        self.assertIn("org/app", q_mcp)

        q_wf = sunbeam_hook.build_query(
            "WebFetch",
            {"url": "https://docs.example.org/v2/guide?token=SECRET_QS&page=1", "prompt": "Summarize"},
            "",
        )
        self.assertIn("https://docs.example.org/v2/guide", q_wf)
        self.assertNotIn("SECRET_QS", q_wf)

        # 3. Double-fold prevention catches all Sunbeam MCP banners
        for banner in ("[Sunbeam Spotlight · x]", "[Sunbeam Repo Search · x]", "[Sunbeam Log · x]"):
            self.assertIsNone(
                sunbeam_hook.handle_post_tool({
                    "session_id": "dup",
                    "tool_name": "Bash",
                    "tool_input": {"command": "cat out.txt"},
                    "tool_response": {"stdout": banner + "\n" + "\n".join(f"ln {i}" for i in range(150))},
                })
            )

        # 4. Corrupt config JSON fails closed (url == ""), never routes to fallback loopback
        self.cfg_path.write_text("{corrupt json", encoding="utf-8")
        os.environ.pop("SUNBEAM_URL", None)
        self.assertEqual(sunbeam_config.load_saved_config()["url"], "")

    def test_loop2_secret_redaction_url_dots_proxy_bypass_and_ancestor_pid(self):
        # 1. Quoted secrets, JSON secrets, Cookie headers, and DB URL userinfo are ALL redacted
        samples = [
            ('password="SuperSecret99"', "SuperSecret99"),
            ('{"password": "abc\\"def_ESCAPED_SECRET"}', "ESCAPED_SECRET"),
            ("api_key='my_secret_123'", "my_secret_123"),
            ('{"private_key": "pk_secret_123456"}', "pk_secret_123456"),
            ('{"access_token": "eyJhbGciOiJIUzI1NiJ9.payload12345.sig999"}', "eyJhbGciOiJIUzI1NiJ9"),
            ("Authorization: Bearer my_super_secret_token_12345", "my_super_secret_token_12345"),
            ("authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ("Proxy-Authorization: Bearer proxy_tok_999", "proxy_tok_999"),
            ('curl -H "Authorization: Bearer header_tok_999" https://example.com', "header_tok_999"),
            ("curl -u alice:hunter2 https://example.com/api", "hunter2"),
            ("curl https://alice:hunter2@example.com/api", "hunter2"),
            ("curl https://token_only_999@example.com/api", "token_only_999"),
            ("Cookie: sessionid=abc123xyz", "abc123xyz"),
            ("postgres://admin:pgpass99@db.internal/prod", "pgpass99"),
        ]
        for raw, secret in samples:
            cleaned = sunbeam_hook.redact_secret_text(raw)
            self.assertNotIn(secret, cleaned, f"Secret leaked in: {cleaned!r}")
        self.assertNotIn("pgpass99", sunbeam_hook.sanitize_url_for_query("postgres://admin:pgpass99@db.internal/prod?ssl=1"))

        # 2. Percent-encoded dot segments rejected in normalize_base_url
        for bad_url in ("https://example.org/%2e%2e/admin", "https://example.org/%2E/v1", "http://[::1%25lo0]:8091"):
            with self.assertRaises(ValueError):
                sunbeam_config.normalize_base_url(bad_url)

        # 3. _LoopbackDirectProxyHandler bypasses HTTP_PROXY for loopback even when NO_PROXY is unset!
        old_no = os.environ.pop("NO_PROXY", None)
        old_http = os.environ.get("HTTP_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        try:
            res = sunbeam_hook.call_sunbeam_fold(
                f"http://127.0.0.1:{self.port}",
                "a\nb\nc",
                "q",
                "high",
                0.2,
                "s-proxy",
                2.0,
            )
            self.assertIn("folded_document", res)
        finally:
            if old_no is not None:
                os.environ["NO_PROXY"] = old_no
            if old_http is not None:
                os.environ["HTTP_PROXY"] = old_http
            else:
                os.environ.pop("HTTP_PROXY", None)

        # 4. _find_claude_ancestor_pid returns 0 if no claude/node, and walks multi-hop sh -> timeout -> claude!
        fake_ps = mock.Mock(returncode=0, stdout="1 timeout\n")
        with mock.patch("subprocess.run", return_value=fake_ps):
            self.assertEqual(sunbeam_hook._find_claude_ancestor_pid(), 0)

        hops = [
            mock.Mock(returncode=0, stdout="500 sh\n"),
            mock.Mock(returncode=0, stdout="400 timeout\n"),
            mock.Mock(returncode=0, stdout="1 claude\n"),
        ]
        with mock.patch("os.getppid", return_value=600), mock.patch("subprocess.run", side_effect=hops):
            self.assertEqual(sunbeam_hook._find_claude_ancestor_pid(), 400)


if __name__ == "__main__":
    unittest.main()
