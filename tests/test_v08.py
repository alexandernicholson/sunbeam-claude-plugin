#!/usr/bin/env python3
"""Comprehensive tests for v0.8.0: Stateful Tool Shaping (A), Dual-Probe Compact + supersedeReads + Early Auto-Shake (B), and 2-Stage Semantic sunbeam_find (C)."""
from __future__ import annotations

import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_cli  # noqa: E402
import sunbeam_client  # noqa: E402
import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_mcp  # noqa: E402
import sunbeam_reload  # noqa: E402
import sunbeam_shake  # noqa: E402
import sunbeam_shape  # noqa: E402


class _MockV08Server:
    """Controllable local mock supporting both `/v1/fold` and `/v1/spotlight`."""

    def __init__(self) -> None:
        self.fold_calls = 0
        self.spotlight_calls = 0
        self.spotlight_enabled = True
        self.last_spotlight: dict | None = None
        self.last_fold: dict | None = None
        outer = self

        class _H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                if self.path.endswith("/v1/spotlight"):
                    outer.spotlight_calls += 1
                    outer.last_spotlight = body
                    if not outer.spotlight_enabled:
                        self.send_response(404)
                        self.end_headers()
                        return
                    items = body.get("items") or []
                    qs = body.get("questions") or {}
                    answers = {}
                    for qid, qobj in qs.items():
                        probe = str((qobj or {}).get("probe") or "").lower()
                        scores = []
                        for item in items:
                            il = str(item).lower()
                            if "auth" in il or "token" in il or "priority" in il or "hotfix" in il:
                                scores.append(0.94 if qid in ("focus", "rank") else 0.80)
                            elif "schema" in il or "migration" in il:
                                scores.append(0.28 if qid == "focus" else 0.78)
                            else:
                                scores.append(0.06)
                        answers[qid] = {
                            "abstention_tier": "hit",
                            "latency_ms": 14.0,
                            "fused_scores": scores,
                            "scores": scores,
                            "evidence_probs": scores,
                        }
                    self._send_json(
                        {
                            "answers": answers,
                            "usage": {"input_tokens": 900, "cached_tokens": 450},
                        }
                    )
                    return

                if self.path.endswith("/v1/fold"):
                    outer.fold_calls += 1
                    outer.last_fold = body
                    lines = (body.get("document") or "").splitlines()
                    kept_idx = sorted({0, min(5, len(lines) - 1), len(lines) - 1}) if lines else []
                    # Score any line containing `verify_` or `FAIL` or `assert` higher
                    for i, ln in enumerate(lines):
                        if any(k in ln for k in ("verify_jwt", "CRITICAL_TARGET", "def route_request")):
                            if i not in kept_idx:
                                kept_idx.append(i)
                    kept_idx = sorted(set(kept_idx))
                    scores = [
                        {
                            "line": i,
                            "score": 4.0 if i in kept_idx else -3.0,
                            "evidence_prob": 0.92 if i in kept_idx else 0.02,
                            "dependency_prob": 0.75 if i == 0 else 0.01,
                            "kept": i in kept_idx,
                        }
                        for i in range(len(lines))
                    ]
                    self._send_json(
                        {
                            "n_lines": len(lines),
                            "n_kept": len(kept_idx),
                            "abstention_tier": "hit",
                            "latency_ms": 12.0,
                            "tokens_in": 800,
                            "cached_tokens": 300,
                            "scores": scores,
                            "folded_document": "\n".join(lines[i] for i in kept_idx),
                        }
                    )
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

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self) -> "_MockV08Server":
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join()


class TestSunbeamV08(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith(("SUNBEAM_", "CLAUDE_PLUGIN_OPTION_", "HC_", "TMUX", "KITTY_", "WEZTERM_")):
                del os.environ[k]
        os.environ["HOME"] = self.tmp.name
        os.environ["SUNBEAM_CONFIG_PATH"] = str(Path(self.tmp.name) / "config.json")
        os.environ["NO_PROXY"] = "*"

        cache = Path(self.tmp.name) / "cache"
        self.proj_root = Path(self.tmp.name) / ".claude" / "projects"
        self.proj_dir = self.proj_root / "-v08-demo"
        self.proj_dir.mkdir(parents=True)

        for p in (
            mock.patch.multiple(sunbeam_client, CACHE_DIR=cache, STATE_DIR=cache / "state", BACKUP_DIR=cache / "backups", LOCK_DIR=cache / "locks", STATS_FILE=cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_hook, CACHE_DIR=cache, STATE_DIR=cache / "state", LOCK_DIR=cache / "locks", STATS_FILE=cache / "stats.jsonl"),
            mock.patch.multiple(sunbeam_shape, STATE_DIR=cache / "state", SPILL_DIR=cache / "spills", LOCK_DIR=cache / "locks"),
            mock.patch.multiple(sunbeam_reload, STATE_DIR=cache / "state", LOCK_DIR=cache / "locks"),
            mock.patch.multiple(sunbeam_shake, CLAUDE_PROJECTS_DIR=self.proj_root, BACKUP_DIR=cache / "backups", LOCK_DIR=cache / "locks", STATE_DIR=cache / "state"),
            mock.patch.object(sunbeam_cli, "STATS_FILE", cache / "stats.jsonl"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    # ── Milestone A: Model-First PostToolUse + Spillback + Re-Ask ───────────

    def test_milestone_a_model_first_json_spillback_diff_headers_and_reask(self):
        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            sid = "sess-v08-shape"
            sunbeam_hook.handle_prompt({"session_id": sid, "prompt": "Find CRITICAL_TARGET in the API response", "cwd": self.tmp.name})

            # 1) Compact 1-line JSON (>=6KB) is pretty-printed and sent STRAIGHT to Sunbeam-1 `/v1/fold`
            #    so the model finds item #37 (`CRITICAL_TARGET`) instead of blind head/tail slicing!
            calls_before = srv.fold_calls
            items = [
                {"id": i, "payload": ("CRITICAL_TARGET_RECORD_37" if i == 37 else f"record_value_{i}_" + ("x" * 100))}
                for i in range(60)
            ]
            big_json = json.dumps(items)
            j_out = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "Bash",
                    "tool_input": {"command": "curl -s http://api/items"},
                    "tool_response": {"stdout": big_json, "stderr": ""},
                }
            )
            self.assertIsNotNone(j_out)
            self.assertEqual(srv.fold_calls, calls_before + 1)  # Model scored it!
            j_txt = j_out["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
            self.assertIn("CRITICAL_TARGET_RECORD_37", j_txt)
            # Verbatim line-addressable spill file created with mode 0600 and pointer embedded!
            self.assertIn("Read(", j_txt)
            spill_files = list((sunbeam_shape.SPILL_DIR / sunbeam_client.session_hash(sid)).glob("*.txt"))
            self.assertEqual(len(spill_files), 1)
            self.assertEqual(stat.S_IMODE(os.stat(spill_files[0]).st_mode), 0o600)
            self.assertIn("CRITICAL_TARGET_RECORD_37", spill_files[0].read_text(encoding="utf-8"))

            # 2) Structural diff headers restored when a line inside a diff hunk is kept
            diff_lines = [
                "diff --git a/src/auth.py b/src/auth.py",
                "--- a/src/auth.py",
                "+++ b/src/auth.py",
                "@@ -80,8 +80,10 @@ def verify_token(tok):",
                *[f" context_line_{i} = {i}" for i in range(120)],
            ]
            diff_lines[60] = "+    CRITICAL_TARGET = True"
            d_out = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "Bash",
                    "tool_input": {"command": "git diff"},
                    "tool_response": {"stdout": "\n".join(diff_lines), "stderr": ""},
                }
            )
            self.assertIsNotNone(d_out)
            d_txt = d_out["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
            self.assertIn("diff --git a/src/auth.py b/src/auth.py", d_txt)
            self.assertIn("@@ -80,8 +80,10 @@ def verify_token(tok):", d_txt)
            self.assertIn("CRITICAL_TARGET = True", d_txt)

            # 3) Read range re-ask auto-expands verbatim instead of folding a second time!
            src_lines = [f"def helper_{i}(x): return x + {i}" for i in range(140)]
            r1 = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "Read",
                    "tool_input": {"file_path": "/repo/helpers.py"},
                    "tool_response": {"file": {"filePath": "/repo/helpers.py", "content": "\n".join(src_lines), "numLines": 140, "startLine": 1}},
                }
            )
            self.assertIsNotNone(r1)  # First read folds
            r2 = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "Read",
                    "tool_input": {"file_path": "/repo/helpers.py"},
                    "tool_response": {"file": {"filePath": "/repo/helpers.py", "content": "\n".join(src_lines), "numLines": 140, "startLine": 1}},
                }
            )
            self.assertIsNone(r2)  # Re-ask auto-expands verbatim!

            # 4) Non-JSON truly pathological single-line blob (>2000 chars) capped with spill pointer
            long_blob = "MINIFIED_BUNDLE=" + ("a" * 5000)
            c_out = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "Bash",
                    "tool_input": {"command": "cat bundle.min.js"},
                    "tool_response": {"stdout": long_blob, "stderr": ""},
                }
            )
            self.assertIsNotNone(c_out)
            self.assertIn("capped 1 long line(s)", c_out["hookSpecificOutput"]["updatedToolOutput"]["stdout"])
            self.assertNotIn("[Sunbeam ·", c_out["hookSpecificOutput"]["updatedToolOutput"]["stdout"])

    # ── Milestone B: supersedeReads + Dual-Probe Compact + Early Auto-Shake ──

    def test_milestone_b_supersede_reads_respects_errors_and_ranges(self):
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        u1, a1, r1, a2, r2, a3, r3, a4, r4, u_rec, a_rec = [str(uuid.uuid4()) for _ in range(11)]
        big_a = "\n".join(f"alpha_line_{i} = {i}" for i in range(60))  # <100 lines, >=600 chars!
        big_b = "\n".join(f"beta_line_{i} = {i}" for i in range(130))
        rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": "Inspect alpha and beta"}},
            # Read alpha.py (will be superseded by successful Edit)
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_r_alpha", "name": "Read", "input": {"file_path": "/repo/alpha.py"}}]}},
            {"type": "user", "uuid": r1, "parentUuid": a1, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_r_alpha", "content": big_a}]}},
            # Read beta.py (followed ONLY by a FAILED Edit -> MUST NOT be superseded!)
            {"type": "assistant", "uuid": a2, "parentUuid": r1, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_r_beta", "name": "Read", "input": {"file_path": "/repo/beta.py"}}]}},
            {"type": "user", "uuid": r2, "parentUuid": a2, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_r_beta", "content": big_b}]}},
            # Successful Edit on alpha.py
            {"type": "assistant", "uuid": a3, "parentUuid": r2, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_e_alpha", "name": "Edit", "input": {"file_path": "/repo/alpha.py"}}]}},
            {"type": "user", "uuid": r3, "parentUuid": a3, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_e_alpha", "content": "Edited ok"}]}},
            # Failed Edit on beta.py (is_error=True)
            {"type": "assistant", "uuid": a4, "parentUuid": r3, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_e_beta", "name": "Edit", "input": {"file_path": "/repo/beta.py"}}]}},
            {"type": "user", "uuid": r4, "parentUuid": a4, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_e_beta", "is_error": True, "content": "old_string not found"}]}},
            # Recent turn
            {"type": "user", "uuid": u_rec, "parentUuid": r4, "sessionId": sid, "message": {"role": "user", "content": "Continue"}},
            {"type": "assistant", "uuid": a_rec, "parentUuid": u_rec, "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Continuing."}]}},
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            est = sunbeam_shake.shake_session(tp, mode="estimate", keep_recent_turns=1)
            self.assertEqual(est["superseded_blocks"], 1)  # alpha.py ONLY, NOT beta.py!
            self.assertEqual(est["eligible_blocks"], 2)    # alpha.py (superseded) + beta.py (normal fold)

            res = sunbeam_shake.shake_session(tp, mode="fork", keep_recent_turns=1)
            self.assertTrue(res["ok"])
            self.assertEqual(res["superseded_blocks"], 1)
            self.assertEqual(res["folded_blocks"], 2)
            self.assertEqual(srv.fold_calls, 1)  # ONLY beta.py hit network; alpha.py collapsed in 0ms!

            fork_rows = [json.loads(ln) for ln in Path(res["fork_path"]).read_text(encoding="utf-8").splitlines() if ln.strip()]
            by_u = {r["uuid"]: r for r in fork_rows if r.get("uuid")}
            self.assertIn("[superseded Read(alpha.py)", by_u[r1]["message"]["content"][0]["content"])
            self.assertIn("lines omitted — call sunbeam_recall(query) to recover]", by_u[r2]["message"]["content"][0]["content"])
            self.assertNotIn("[Sunbeam ·", by_u[r2]["message"]["content"][0]["content"])

    def test_milestone_b_dual_probe_spotlight_compact_and_fallback(self):
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        rows = []
        prev = None
        prompts = [
            ("Inspect unrelated CSS colors and footer margins", "Checked CSS colors."),
            ("Fix critical auth token expiry hotfix in auth.py", "Patched auth.py JWT expiry check."),
            ("Check database schema migration version", "Verified migration v12."),
            ("Investigate random typo in README", "Ignored README typo."),
            ("Deploy the auth token hotfix now", "Ready to deploy."),
        ]
        for idx, (up, ap) in enumerate(prompts):
            u_id, a_id = str(uuid.uuid4()), str(uuid.uuid4())
            rows.append({"type": "user", "uuid": u_id, "parentUuid": prev, "sessionId": sid, "message": {"role": "user", "content": up}})
            content = [{"type": "text", "text": ap + "\n" + "\n".join(f"turn_{idx}_detail_{k}" for k in range(25))}]
            if idx == 1:
                content.append({"type": "tool_use", "id": "tu_e1", "name": "Edit", "input": {"file_path": "/repo/auth.py"}})
            rows.append(
                {
                    "type": "assistant",
                    "uuid": a_id,
                    "parentUuid": u_id,
                    "sessionId": sid,
                    "usage": {"input_tokens": 20000, "cache_read_input_tokens": 60000, "output_tokens": 500},
                    "message": {"role": "assistant", "content": content},
                }
            )
            prev = a_id
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            # 1) Dual-probe Spotlight compaction runs 1 /v1/spotlight call with focus+state probes!
            r1 = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["ranking_mode"], "dual_probe_spotlight")
            self.assertEqual(srv.spotlight_calls, 1)
            self.assertIn("focus", srv.last_spotlight["questions"])
            self.assertIn("state", srv.last_spotlight["questions"])
            self.assertEqual(srv.last_spotlight["thinking"], "med")
            self.assertEqual(r1["granularity"], "region")
            self.assertGreaterEqual(r1["turns_verbatim"], 1)
            # Auth turn kept verbatim as REAL native JSONL rows — zero [Sunbeam Verbatim Evidence] or score headers!
            fork_txt = Path(r1["fork_path"]).read_text(encoding="utf-8")
            fork_rows = [json.loads(ln) for ln in fork_txt.splitlines() if ln.strip()]
            self.assertIn("auth.py", fork_txt)
            self.assertNotIn("[Sunbeam Verbatim Evidence]", fork_txt)
            self.assertNotIn("Turn 2 (verbatim", fork_txt)
            self.assertNotIn("score 0.", fork_txt)
            self.assertFalse(any(r.get("isCompactSummary") for r in fork_rows))

            # 2) Repeat compact hits 15-min spotlight + fold cache (0 new network calls!)
            sp_before, f_before = srv.spotlight_calls, srv.fold_calls
            r2 = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            self.assertTrue(r2["ok"])
            self.assertEqual(srv.spotlight_calls, sp_before)
            self.assertEqual(srv.fold_calls, f_before)

            # 3) Graceful fallback to chunk_fold when server lacks /v1/spotlight (404)!
            srv.spotlight_enabled = False
            fc_dir = sunbeam_shake.STATE_DIR / "fold_cache"
            if fc_dir.is_dir():
                for f in fc_dir.iterdir():
                    f.unlink(missing_ok=True)
            r3 = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["ranking_mode"], "chunk_fold")

    def test_milestone_b_early_proactive_auto_shake_at_200k(self):
        sid = str(uuid.uuid4())
        tp = self.proj_dir / f"{sid}.jsonl"
        u1, a1, r1, a2, r2, u_rec, a_rec = [str(uuid.uuid4()) for _ in range(7)]
        # Huge 240k-char (~60k tok) superseded read + 1M model stamp (usage=230k tok, well below 640k auto-compact!)
        huge_read = "\n".join(f"file_line_{i}: " + ("x" * 110) for i in range(2000))
        rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid, "message": {"role": "user", "content": "Refactor huge_mod.py"}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid, "message": {"role": "assistant", "model": "claude-opus-4-7[1m]", "content": [{"type": "tool_use", "id": "tu_hr", "name": "Read", "input": {"file_path": "/repo/huge_mod.py"}}]}},
            {"type": "user", "uuid": r1, "parentUuid": a1, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_hr", "content": huge_read}]}},
            {"type": "assistant", "uuid": a2, "parentUuid": r1, "sessionId": sid, "message": {"role": "assistant", "model": "claude-opus-4-7[1m]", "content": [{"type": "tool_use", "id": "tu_he", "name": "Edit", "input": {"file_path": "/repo/huge_mod.py"}}]}},
            {"type": "user", "uuid": r2, "parentUuid": a2, "sessionId": sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_he", "content": "Edited ok"}]}},
            {"type": "user", "uuid": u_rec, "parentUuid": r2, "sessionId": sid, "message": {"role": "user", "content": "Run tests"}},
            {
                "type": "assistant",
                "uuid": a_rec,
                "parentUuid": u_rec,
                "sessionId": sid,
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-7[1m]",
                    "usage": {"input_tokens": 10000, "cache_read_input_tokens": 220000, "output_tokens": 500},
                    "content": [{"type": "text", "text": "Tests pass."}],
                },
            },
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_SHAKE_KEEP_RECENT_TURNS"] = "1"
            with mock.patch.object(
                sunbeam_reload,
                "detect_reload_backend",
                return_value={"kind": "tmux", "in_place": True, "label": "tmux in-place"},
            ), mock.patch.object(
                sunbeam_reload,
                "schedule_reload",
                return_value={"scheduled": True, "backend": "tmux", "in_place": True, "label": "tmux in-place"},
            ) as m_rel:
                out = sunbeam_hook.handle_stop({"session_id": sid, "transcript_path": str(tp), "cwd": self.tmp.name})
                self.assertIsNotNone(out)
                self.assertIn("Early Auto-Shake", out["systemMessage"])
                self.assertIn("0 turns dropped", out["systemMessage"])
                self.assertIn("1 superseded reads", out["systemMessage"])
                m_rel.assert_called_once()
                # Immediate second Stop hits 300s cooldown -> None!
                out2 = sunbeam_hook.handle_stop({"session_id": sid, "transcript_path": str(tp), "cwd": self.tmp.name})
                self.assertIsNone(out2)

    # ── Milestone C: 2-Stage Semantic sunbeam_find ──────────────────────────

    def test_milestone_c_two_stage_sunbeam_find_and_explicit_pinning(self):
        ws = Path(self.tmp.name) / "ws"
        ws.mkdir()
        # Create 15 files so Stage 1 must actually run /v1/spotlight ranking across the catalog!
        for i in range(12):
            (ws / f"noise_{i}.py").write_text(f"def helper_{i}():\n    return {i}\n" * 15, encoding="utf-8")
        (ws / "auth_service.py").write_text(
            "import hashlib\n"
            + "\n".join(f"pad_{i} = {i}" for i in range(25))
            + "\ndef verify_jwt(token: str) -> bool:\n    return token.startswith('sb_')\n",
            encoding="utf-8",
        )
        # Explicitly named file with unrelated name (Stage 1 scores it 0.06, yet pinning MUST keep it #1!)
        (ws / "weird_notes.txt").write_text("config_flag = True\nCRITICAL_TARGET = 42\n" + "x = 1\n" * 20, encoding="utf-8")

        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(ws)
            cfg, _ = sunbeam_config.load_effective_config()

            txt, is_err = sunbeam_mcp._handle_find(
                {"query": "Where is verify_jwt implemented and also check weird_notes.txt", "max_files": 4, "top_k": 3},
                cfg,
            )
            self.assertFalse(is_err)
            self.assertIn("🔍 Find:", txt)
            self.assertNotIn("Sunbeam", txt)
            # Stage 1 (low) + Stage 2 single-pass cross-file spotlight (high) = 2 /v1/spotlight calls total!
            self.assertEqual(srv.spotlight_calls, 2)
            # Pinned explicitly named file MUST appear #1 with `pinned` tag!
            self.assertIn("1. `weird_notes.txt`", txt)
            self.assertIn("pinned", txt)
            # Semantic Stage-1 winner `auth_service.py` MUST appear with exact line range & `verify_jwt`!
            self.assertIn("`auth_service.py`", txt)
            self.assertIn("verify_jwt", txt)
            self.assertIn("L", txt)

            # Graceful lexical fallback when /v1/spotlight returns 404!
            srv.spotlight_enabled = False
            txt_fb, is_err_fb = sunbeam_mcp._handle_find(
                {"query": "Where is verify_jwt implemented", "max_files": 4, "top_k": 3},
                cfg,
            )
            self.assertFalse(is_err_fb)
            self.assertIn("`auth_service.py`", txt_fb)

    def test_v08_audit_hardening_post_compact_line_numbers_globs_secrets_and_pending_reads(self):
        # 1) P0 #1: handle_post_compact clears ShapeState AND session spills!
        sid = "sess-post-compact-clear"
        sunbeam_shape.update_shape_state(sid, shown_lines=[], hidden_lines=["line_a_content_unique_123456"])
        sp = sunbeam_shape.save_spill_artifact(sid, "Bash", "secret output")
        self.assertTrue(Path(sp).is_file())
        sunbeam_hook.handle_post_compact({"session_id": sid})
        st_after = sunbeam_shape.load_shape_state(sid)
        self.assertEqual(st_after["hidden"], [])
        self.assertFalse(Path(sp).exists())

        # 2) P0 #2: short Read re-reads NEVER enter infinite collapse loop!
        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            sid_short = "sess-short-read"
            short_file = "\n".join(f"def short_func_{i}(x): return x * {i}" for i in range(40))
            ev_read = {
                "session_id": sid_short,
                "tool_name": "Read",
                "tool_input": {"file_path": "/repo/short.py"},
                "tool_response": {"file": {"filePath": "/repo/short.py", "content": short_file, "numLines": 40, "startLine": 1}},
            }
            self.assertIsNone(sunbeam_hook.handle_post_tool(ev_read))
            self.assertIsNone(sunbeam_hook.handle_post_tool(ev_read))

            # 3) P1 #5: Folded Read preserves exact 1-based line numbers (`N→code`)!
            long_file = "\n".join(f"def long_func_{i}(x): return x + {i}" for i in range(140))
            r_long = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid_short,
                    "tool_name": "Read",
                    "tool_input": {"file_path": "/repo/long.py"},
                    "tool_response": {"file": {"filePath": "/repo/long.py", "content": long_file, "numLines": 140, "startLine": 1}},
                }
            )
            self.assertIsNotNone(r_long)
            self.assertIn("140→def long_func_139", r_long["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"])

            # 4) Exact 1-based raw spill line offset on pathological >2000-char line inside masked fold!
            mixed_lines = [f"normal_line_{i}: value={i}" for i in range(130)]
            mixed_lines[100] = "CRITICAL_TARGET=" + ("Z" * 2400)
            r_cap = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid_short,
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo log"},
                    "tool_response": {"stdout": "\n".join(mixed_lines), "stderr": ""},
                }
            )
            self.assertIsNotNone(r_cap)
            cap_out = r_cap["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
            self.assertIn("offset=101, limit=1", cap_out)

            # 5) Test run #2 stays folded (passing noise excluded from hidden re-ask targets!)
            ansi_test = [f"\x1b[32mtest mod::ok_{i} ... ok\x1b[0m" for i in range(120)]
            ansi_test[60] = "\x1b[31mCRITICAL_TARGET error[E0308]: mismatched types in src/main.rs:42\x1b[0m"
            ansi_test[119] = "test result: FAILED. 119 passed; 1 failed"
            t_ev = {
                "session_id": sid_short,
                "tool_name": "Bash",
                "tool_input": {"command": "cargo test --color=always"},
                "tool_response": {"stdout": "\n".join(ansi_test), "stderr": ""},
            }
            t1 = sunbeam_hook.handle_post_tool(t_ev)
            t2 = sunbeam_hook.handle_post_tool(t_ev)
            self.assertIsNotNone(t1)
            self.assertIsNotNone(t2)  # Run #2 MUST remain folded by Sunbeam!
            self.assertIn("error[E0308]", t1["hookSpecificOutput"]["updatedToolOutput"]["stdout"])

        # 6) P1 #5 (Helium): Pending/interrupted Edit without tool_result & PDF `pages` Read NEVER supersede!
        sid_sup = str(uuid.uuid4())
        tp_sup = self.proj_dir / f"{sid_sup}.jsonl"
        u1, a1, r1, a2, a3, r3, u4, a4 = [str(uuid.uuid4()) for _ in range(8)]
        rows_sup = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": sid_sup, "message": {"role": "user", "content": "Read file and pdf"}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": sid_sup, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_r_ok", "name": "Read", "input": {"file_path": "/repo/f.py"}}, {"type": "tool_use", "id": "tu_pdf1", "name": "Read", "input": {"file_path": "/repo/doc.pdf", "pages": "1-5"}}]}},
            {"type": "user", "uuid": r1, "parentUuid": a1, "sessionId": sid_sup, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_r_ok", "content": "x = 1\n" * 100}, {"type": "tool_result", "tool_use_id": "tu_pdf1", "content": "page 1..5\n" * 100}]}},
            # Interrupted Edit with NO matching tool_result!
            {"type": "assistant", "uuid": a2, "parentUuid": r1, "sessionId": sid_sup, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_e_aborted", "name": "Edit", "input": {"file_path": "/repo/f.py"}}]}},
            # PDF pages 6-10 must NOT supersede pages 1-5!
            {"type": "assistant", "uuid": a3, "parentUuid": a2, "sessionId": sid_sup, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_pdf2", "name": "Read", "input": {"file_path": "/repo/doc.pdf", "pages": "6-10"}}]}},
            {"type": "user", "uuid": r3, "parentUuid": a3, "sessionId": sid_sup, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_pdf2", "content": "page 6..10\n" * 100}]}},
            {"type": "user", "uuid": u4, "parentUuid": r3, "sessionId": sid_sup, "message": {"role": "user", "content": "Done"}},
            {"type": "assistant", "uuid": a4, "parentUuid": u4, "sessionId": sid_sup, "message": {"role": "assistant", "content": [{"type": "text", "text": "Ok"}]}},
        ]
        tp_sup.write_text("\n".join(json.dumps(r) for r in rows_sup) + "\n", encoding="utf-8")
        chain_sup, _ = sunbeam_shake._extract_active_chain(rows_sup)
        self.assertEqual(sunbeam_shake._find_superseded_read_ids(rows_sup, chain_sup), {})

        # 7) P1 #10 (Neon) + P2 #10 (Helium): `src/**/*.ts` matches `src/app.ts`, secret `.pem`/`.key` skipped, ambiguous `index.ts` not over-pinned!
        ws2 = Path(self.tmp.name) / "ws2"
        (ws2 / "src").mkdir(parents=True)
        (ws2 / "src" / "app.ts").write_text("export function run() {}\n", encoding="utf-8")
        (ws2 / "src" / "private.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
        for pkg in ("a", "b", "c", "d"):
            (ws2 / "packages" / pkg).mkdir(parents=True)
            (ws2 / "packages" / pkg / "index.ts").write_text(f"export const p = '{pkg}';\n", encoding="utf-8")
        found_ts = sunbeam_mcp._discover_repo_files(ws2, "src/**/*.ts")
        self.assertEqual([p.name for p in found_ts], ["app.ts"])
        all_ws2 = sunbeam_mcp._discover_repo_files(ws2)
        self.assertNotIn("private.pem", [p.name for p in all_ws2])
        # Explicit rel path pins ONLY `packages/b/index.ts`, NOT all 4 `index.ts` files!
        pins = sunbeam_mcp._find_explicitly_named_files(all_ws2, ws2.resolve(), "Check packages/b/index.ts")
        self.assertEqual([p.relative_to(ws2.resolve()).as_posix() for p in pins], ["packages/b/index.ts"])

        # 8) P1 #11 (Neon): `light` & `compaction-only` presets disable `auto_shake_proactive`!
        cfg_light = sunbeam_config.apply_preset("light")
        self.assertFalse(cfg_light["auto_shake_proactive"])
        cfg_co = sunbeam_config.apply_preset("compaction-only")
        self.assertFalse(cfg_co["auto_shake_proactive"])
        self.assertFalse(cfg_co["auto_compact_proactive"])

        # 9) P1 #1 (Helium): `_try_acquire_cooldown` fails closed when LOCK_DIR cannot be secured!
        with mock.patch.object(sunbeam_hook, "ensure_secure_dir", return_value=False):
            self.assertFalse(sunbeam_hook._try_acquire_cooldown("x", Path(self.tmp.name) / "cd.json", 60.0, {}))

        # 10) P1 #6 (Helium): `NaN` scores clamp to 0.0 (never 1.0)!
        self.assertEqual(sunbeam_shake._extract_probe_scores({"scores": [float("nan"), 0.5]}, 2), [0.0, 0.5])

    def test_v09_dynamic_prob_budget_char_trigger_and_region_compaction(self):
        # 1) Dynamic probability budgeting trims p=0.002 padding noise when Sunbeam-1 has sharp hits!
        lines = [f"noise_line_{i}" for i in range(100)]
        lines[50] = "EXACT_NEEDLE_LINE_50"
        scores = [
            {
                "line": i,
                "evidence_prob": 0.96 if i == 50 else 0.002,
                "dependency_prob": 0.90 if i == 50 else 0.003,
                "kept": i < 25 or i == 50,  # server padded 25 noise lines!
            }
            for i in range(100)
        ]
        mask = sunbeam_shape.keep_mask_from_fold_response(lines, {"scores": scores}, budget=0.25, dynamic_prob=True)
        self.assertIsNotNone(mask)
        kept_indices = [i for i, k in enumerate(mask) if k]
        self.assertIn(50, kept_indices)
        # Only ~5 lines (50 +/- 2) kept instead of 26 padded lines!
        self.assertLessEqual(len(kept_indices), 8)

        # 2) Char-threshold trigger: 30-line 9KB non-JSON Markdown WebFetch goes straight to Sunbeam-1!
        with _MockV08Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            sid = "sess-v09-char"
            md_lines = [f"Paragraph {i}: " + ("general documentation filler text " * 10) for i in range(30)]
            md_lines[18] = "CRITICAL_TARGET: exponential retry schedule 10s, 60s, 300s"
            calls_before = srv.fold_calls
            r_md = sunbeam_hook.handle_post_tool(
                {
                    "session_id": sid,
                    "tool_name": "WebFetch",
                    "tool_input": {"url": "https://docs.example.org/retry", "prompt": "retry schedule"},
                    "tool_response": {"result": "\n".join(md_lines), "bytes": len("\n".join(md_lines))},
                }
            )
            self.assertIsNotNone(r_md)
            self.assertEqual(srv.fold_calls, calls_before + 1)
            self.assertIn("CRITICAL_TARGET", r_md["hookSpecificOutput"]["updatedToolOutput"]["result"])

            # 3) Region-level Dual-Probe Spotlight keeps buried 4.5KB error inside a tool_result (no 3k chop!)
            csid = str(uuid.uuid4())
            tp = self.proj_dir / f"{csid}.jsonl"
            u1, a1, r1, a2, r2, u3, a3 = [str(uuid.uuid4()) for _ in range(7)]
            buried = ("INFO ok line\n" * 320) + "priority FATAL_POOL_EXHAUSTED_AT_4500\n"
            noisy = "\n".join(f"asset_{k}.png" for k in range(120))
            rows = [
                {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": csid, "message": {"role": "user", "content": "Debug outage"}},
                {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": csid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls assets"}}]}},
                {"type": "user", "uuid": r1, "parentUuid": a1, "sessionId": csid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": noisy}]}},
                {"type": "assistant", "uuid": a2, "parentUuid": r1, "sessionId": csid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "tail prod.log"}}]}},
                {"type": "user", "uuid": r2, "parentUuid": a2, "sessionId": csid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": buried}]}},
                {"type": "user", "uuid": u3, "parentUuid": r2, "sessionId": csid, "message": {"role": "user", "content": "Fix priority pool bug"}},
                {"type": "assistant", "uuid": a3, "parentUuid": u3, "sessionId": csid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Fixing."}]}},
            ]
            tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            cp = sunbeam_shake.compact_session(tp, keep_recent_turns=1)
            self.assertTrue(cp["ok"])
            self.assertEqual(cp["granularity"], "region")
            ftxt = Path(cp["fork_path"]).read_text(encoding="utf-8")
            self.assertIn("FATAL_POOL_EXHAUSTED_AT_4500", ftxt)
            self.assertNotIn("[Sunbeam Verbatim Evidence]", ftxt)
            self.assertNotIn("score 0.", ftxt)

            # 4) Native omp-style pruning strips pre-tail thinking blocks, drops omitted tangent turns atomically,
            # and preserves exact 1:1 tool_use <-> tool_result pairing across kept native rows!
            nsid = str(uuid.uuid4())
            ntp = self.proj_dir / f"{nsid}.jsonl"
            u1, a1, tr1, u2, a2, tr2, u3, a3 = [str(uuid.uuid4()) for _ in range(8)]
            nrows = [
                {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": nsid, "message": {"role": "user", "content": "Unrelated lunch chat"}},
                {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": nsid, "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "long private reasoning " * 100, "signature": "sig1"},
                    {"type": "tool_use", "id": "tu_tan", "name": "Bash", "input": {"command": "echo tangent"}},
                ]}},
                {"type": "user", "uuid": tr1, "parentUuid": a1, "sessionId": nsid, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu_tan", "content": ("tangent noise line\n" * 80)}
                ]}},
                {"type": "user", "uuid": u2, "parentUuid": tr1, "sessionId": nsid, "message": {"role": "user", "content": "Fix priority auth bug in auth.py"}},
                {"type": "assistant", "uuid": a2, "parentUuid": u2, "sessionId": nsid, "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "older thinking block to strip " * 80, "signature": "sig2"},
                    {"type": "tool_use", "id": "tu_auth", "name": "Edit", "input": {"file_path": "/repo/auth.py"}},
                ]}},
                {"type": "user", "uuid": tr2, "parentUuid": a2, "sessionId": nsid, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu_auth", "content": "Edited /repo/auth.py: priority token_ttl = 3600"}
                ]}},
                {"type": "user", "uuid": u3, "parentUuid": tr2, "sessionId": nsid, "message": {"role": "user", "content": "Verify priority auth tests"}},
                {"type": "assistant", "uuid": a3, "parentUuid": u3, "sessionId": nsid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Running tests."}]}},
            ]
            ntp.write_text("\n".join(json.dumps(r) for r in nrows) + "\n", encoding="utf-8")
            ncp = sunbeam_shake.compact_session(ntp, keep_recent_turns=1)
            self.assertTrue(ncp["ok"])
            frows = [json.loads(ln) for ln in Path(ncp["fork_path"]).read_text(encoding="utf-8").splitlines() if ln.strip()]
            # Zero synthetic isCompactSummary walls & zero pre-tail thinking blocks!
            self.assertFalse(any(r.get("isCompactSummary") for r in frows))
            for r in frows:
                c = (r.get("message") or {}).get("content") if isinstance(r.get("message"), dict) else None
                if isinstance(c, list):
                    self.assertFalse(any(isinstance(b, dict) and b.get("type") == "thinking" for b in c))
            # Exact 1:1 tool_use <-> tool_result pairing across all kept rows
            tu_ids = {
                b["id"]
                for r in frows if isinstance(r.get("message"), dict) and isinstance(r["message"].get("content"), list)
                for b in r["message"]["content"] if isinstance(b, dict) and b.get("type") == "tool_use"
            }
            tr_ids = {
                b["tool_use_id"]
                for r in frows if isinstance(r.get("message"), dict) and isinstance(r["message"].get("content"), list)
                for b in r["message"]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
            }
            self.assertEqual(tu_ids, tr_ids)
            self.assertIn("tu_auth", tu_ids)
            self.assertIn("token_ttl = 3600", Path(ncp["fork_path"]).read_text(encoding="utf-8"))

            # 5) Helium + Neon v1.2.0 invariants:
            #    (a) Role alternation coalescing across thinking-only rows & leading assistant behind system row
            #    (b) Huge 160KB single-line blob is capped even under /v1/spotlight (never sneaks through verbatim!)
            #    (c) Re-compacting an already-compacted session is idempotent (no duplicate omitted footers!)
            #    (d) is_already_folded never false-positives on multi-line docs or generic `[showing 5/10 lines]`
            san = sunbeam_shake._sanitize_combined_native_chain(
                [
                    {"type": "system", "uuid": "s0", "content": "note"},
                    {"type": "assistant", "uuid": "a_orphan", "message": {"role": "assistant", "content": [{"type": "text", "text": "orphan"}]}},
                    {"type": "user", "uuid": "u_a", "isCompactSummary": True, "isVisibleInTranscriptOnly": True, "message": {"role": "user", "content": "first"}},
                    {"type": "user", "uuid": "u_b", "message": {"role": "user", "content": "second"}},
                    {"type": "assistant", "uuid": "a_1", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_keep", "name": "Read", "input": {}}, {"type": "tool_use", "id": "tu_dangling", "name": "Bash", "input": {}}]}},
                    {"type": "user", "uuid": "u_tr", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_keep", "content": "ok"}]}},
                    {"type": "user", "uuid": "u_tail", "message": {"role": "user", "content": "next prompt"}},
                ]
            )
            conv_roles = [r["type"] for r in san if r.get("type") in ("user", "assistant")]
            self.assertEqual(conv_roles, ["user", "assistant", "user"])
            # Merging a real human prompt into a prior isCompactSummary clears stale summary flags!
            self.assertFalse(bool(san[1].get("isCompactSummary")))
            self.assertFalse(bool(san[1].get("isVisibleInTranscriptOnly")))
            # Merged user row puts tool_result BEFORE text!
            self.assertEqual(san[-1]["message"]["content"][0]["type"], "tool_result")
            self.assertEqual(san[-1]["message"]["content"][1]["type"], "text")
            # Dangling tu_dangling stripped!
            self.assertEqual([b["id"] for b in san[2]["message"]["content"]], ["tu_keep"])

            # Huge 160KB single-line paste under /v1/spotlight MUST shrink cleanly (not bypass as verbatim!)
            bsid = str(uuid.uuid4())
            btp = self.proj_dir / f"{bsid}.jsonl"
            bu1, ba1, bu2, ba2 = [str(uuid.uuid4()) for _ in range(4)]
            brows = [
                {"type": "user", "uuid": bu1, "parentUuid": None, "sessionId": bsid, "message": {"role": "user", "content": "priority " + ("x" * 160_000)}},
                {"type": "assistant", "uuid": ba1, "parentUuid": bu1, "sessionId": bsid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Noted priority blob."}]}},
                {"type": "user", "uuid": bu2, "parentUuid": ba1, "sessionId": bsid, "message": {"role": "user", "content": "Continue priority work"}},
                {"type": "assistant", "uuid": ba2, "parentUuid": bu2, "sessionId": bsid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Continuing."}]}},
            ]
            btp.write_text("\n".join(json.dumps(r) for r in brows) + "\n", encoding="utf-8")
            bcp = sunbeam_shake.compact_session(btp, keep_recent_turns=1)
            self.assertTrue(bcp["ok"])
            self.assertLess(bcp["post_tokens"], 5_000)

            # is_already_folded rejects multi-line files & generic `[showing 5/10 lines]`
            self.assertFalse(sunbeam_client.is_already_folded("[superseded Read(x)]\nline 2\nline 3"))
            self.assertFalse(sunbeam_client.is_already_folded("log line 1\n[showing 5/10 lines]"))
            self.assertTrue(sunbeam_client.is_already_folded("code\n[showing 5/10 lines — Read(offset, limit) for other ranges]"))
            self.assertTrue(sunbeam_client.is_already_folded("code\n[... 50 lines omitted — call sunbeam_recall(query) to recover]"))
            self.assertTrue(sunbeam_client.is_already_folded("[superseded Read(foo.py) (edited later) — call sunbeam_recall(query) to recover]"))


if __name__ == "__main__":
    unittest.main()
