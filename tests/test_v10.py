#!/usr/bin/env python3
"""Comprehensive tests for v1.0.0: Single-Pass Cross-File Find & Diff, Infinite Lossless Memory (`sunbeam_recall`), SubagentStart Spotlight, and hook timeout alignment."""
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

import sunbeam_client  # noqa: E402
import sunbeam_config  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_mcp  # noqa: E402
import sunbeam_memory  # noqa: E402
import sunbeam_shake  # noqa: E402
import sunbeam_shape  # noqa: E402


class _MockV10Server:
    def __init__(self) -> None:
        self.spotlight_payloads: list[dict] = []
        self.fold_payloads: list[dict] = []
        self.spotlight_enabled = True
        self._srv: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def __enter__(self) -> "_MockV10Server":
        outer = self

        class _H(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                ln = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(ln).decode("utf-8"))
                if self.path.endswith("/v1/spotlight"):
                    if not outer.spotlight_enabled:
                        self.send_response(404)
                        self.end_headers()
                        return
                    outer.spotlight_payloads.append(body)
                    items = body.get("items") or []
                    questions = body.get("questions") or {}
                    answers = {}
                    for qk, qv in questions.items():
                        probe = str((qv or {}).get("probe") or "").lower()
                        probs = []
                        for it in items:
                            low = str(it).lower()
                            if any(tok in low for tok in ("verify_jwt", "bug_needle", "broken_caller", "redis_err_9941")):
                                probs.append(0.94)
                            elif any(w in low for w in probe.split() if len(w) >= 6):
                                probs.append(0.42)
                            else:
                                probs.append(0.02)
                        answers[qk] = {"evidence_probs": probs, "latency_ms": 8.0}
                    resp = {
                        "answers": answers,
                        "usage": {"input_tokens": len(items) * 5, "cached_tokens": len(items) * 4},
                    }
                    raw = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                # Real FastAPI/Pydantic `/v1/fold`-only proxies return 422 if `"document"` is absent!
                if "document" not in body:
                    self.send_response(422)
                    self.end_headers()
                    return
                outer.fold_payloads.append(body)
                doc = str(body.get("document") or "")
                lines = doc.splitlines()
                scores = []
                kept = []
                for idx, line in enumerate(lines):
                    low = line.lower()
                    hit = any(k in low for k in ("redis_err_9941", "parent_decision_alpha", "verify_jwt", "bug_needle"))
                    ev = 0.96 if hit else 0.01
                    scores.append({"line": idx, "evidence_prob": ev, "dependency_prob": 0.02, "kept": hit})
                    if hit:
                        kept.append(line)
                if not kept and lines:
                    kept = lines[: min(4, len(lines))]
                    scores[0]["kept"] = True
                    scores[0]["evidence_prob"] = 0.55
                resp = {
                    "folded_document": "\n".join(kept),
                    "n_kept": len(kept),
                    "scores": scores,
                    "abstention_tier": "hit",
                    "latency_ms": 6.5,
                    "tokens_in": max(10, len(doc) // 4),
                    "cached_tokens": max(0, len(doc) // 8),
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        port = self._srv.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


class TestV10Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self._orig_env = dict(os.environ)

        # Redirect state/cache/memory dirs into isolated tempdir
        self._orig_state = sunbeam_client.STATE_DIR
        self._orig_cache = sunbeam_client.CACHE_DIR
        self._orig_lock = sunbeam_client.LOCK_DIR
        self._orig_mem_dirs = (
            sunbeam_memory.MEMORY_DIR,
            sunbeam_memory.MEMORY_BLOBS_DIR,
            sunbeam_memory.MEMORY_SESSIONS_DIR,
            sunbeam_memory.MEMORY_CWD_DIR,
        )
        self._orig_spill = sunbeam_shape.SPILL_DIR
        self._orig_hook_state = sunbeam_hook.STATE_DIR

        st_dir = self.base / "state"
        ca_dir = self.base / "cache"
        lk_dir = self.base / "locks"
        sunbeam_client.STATE_DIR = st_dir
        sunbeam_client.CACHE_DIR = ca_dir
        sunbeam_client.LOCK_DIR = lk_dir
        sunbeam_hook.STATE_DIR = st_dir
        sunbeam_shape.SPILL_DIR = ca_dir / "spills"
        sunbeam_memory.MEMORY_DIR = ca_dir / "memory"
        sunbeam_memory.MEMORY_BLOBS_DIR = ca_dir / "memory" / "blobs"
        sunbeam_memory.MEMORY_SESSIONS_DIR = ca_dir / "memory" / "sessions"
        sunbeam_memory.MEMORY_CWD_DIR = ca_dir / "memory" / "cwd"
        sunbeam_memory.LOCK_DIR = lk_dir
        sunbeam_shape.LOCK_DIR = lk_dir
        sunbeam_shape.STATE_DIR = st_dir

        os.environ["SUNBEAM_CONFIG_PATH"] = str(self.base / "cfg.json")

    def tearDown(self) -> None:
        sunbeam_client.STATE_DIR = self._orig_state
        sunbeam_client.CACHE_DIR = self._orig_cache
        sunbeam_client.LOCK_DIR = self._orig_lock
        sunbeam_hook.STATE_DIR = self._orig_hook_state
        sunbeam_shape.SPILL_DIR = self._orig_spill
        sunbeam_shape.LOCK_DIR = self._orig_lock
        sunbeam_shape.STATE_DIR = self._orig_state
        (
            sunbeam_memory.MEMORY_DIR,
            sunbeam_memory.MEMORY_BLOBS_DIR,
            sunbeam_memory.MEMORY_SESSIONS_DIR,
            sunbeam_memory.MEMORY_CWD_DIR,
        ) = self._orig_mem_dirs
        sunbeam_memory.LOCK_DIR = self._orig_lock
        os.environ.clear()
        os.environ.update(self._orig_env)
        self.tmp.cleanup()

    def test_hooks_json_timeouts_and_subagent_start_registered(self):
        data = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        hooks = data["hooks"]
        self.assertGreaterEqual(hooks["PostToolUse"][0]["hooks"][0]["timeout"], 45)
        self.assertGreaterEqual(hooks["PreCompact"][0]["hooks"][0]["timeout"], 135)
        self.assertGreaterEqual(hooks["Stop"][0]["hooks"][0]["timeout"], 135)
        self.assertIn("SubagentStart", hooks)
        self.assertIn("subagent-start", hooks["SubagentStart"][0]["hooks"][0]["command"])

    def test_single_pass_cross_file_find_alphabetical_pack_and_fold_fallback(self):
        ws = self.base / "ws_find"
        ws.mkdir()
        (ws / "z_caller.py").write_text("from a_auth import verify_jwt\ndef handle(): return verify_jwt('x')\n" * 8, encoding="utf-8")
        (ws / "a_auth.py").write_text("def verify_jwt(tok):\n    return tok.startswith('sb_')\n" * 8, encoding="utf-8")
        (ws / "m_misc.py").write_text("VALUE = 123\n" * 10, encoding="utf-8")

        with _MockV10Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(ws)
            cfg, _ = sunbeam_config.load_effective_config()
            out, is_err = sunbeam_mcp._handle_find({"query": "verify_jwt caller chain", "max_files": 5}, cfg)
            self.assertFalse(is_err)
            self.assertIn("🔍 Find:", out)
            self.assertIn("a_auth.py", out)
            self.assertIn("z_caller.py", out)
            # Only 1 spotlight call (<=max_files skips Stage 1!) and files packed alphabetically for KV prefix reuse
            self.assertEqual(len(srv.spotlight_payloads), 1)
            packed_items = srv.spotlight_payloads[0]["items"]
            hdrs = [ln for ln in packed_items if ln.startswith("=== FILE: ")]
            self.assertEqual(
                [h.split("=== FILE: ", 1)[1].split(" (", 1)[0] for h in hdrs],
                ["a_auth.py", "m_misc.py", "z_caller.py"],
            )

            # Fallback to single-pass /v1/fold when /v1/spotlight returns 404
            srv.spotlight_enabled = False
            out_fb, is_err_fb = sunbeam_mcp._handle_find({"query": "verify_jwt", "max_files": 5}, cfg)
            self.assertFalse(is_err_fb)
            self.assertIn("a_auth.py", out_fb)
            self.assertGreaterEqual(len(srv.fold_payloads), 1)

    def test_sunbeam_diff_cross_file_pack_and_ref_injection_guard(self):
        repo = self.base / "git_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            # Introduce working-tree diff on app.py + a secret .env file that MUST be excluded!
        (repo / "app.py").write_text("def run():\n    bug_needle = broken_caller()\n    return bug_needle\n", encoding="utf-8")
        (repo / ".env").write_text("API_SECRET=super_secret_should_never_leave\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", ".env"], check=True)
        (repo / "sub").mkdir()
        (repo / "sub" / "mod.py").write_text("def sub_fn(): return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "sub/mod.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add sub"], check=True)
        (repo / "sub" / "mod.py").write_text("def sub_fn():\n    bug_needle = 2\n    return bug_needle\n", encoding="utf-8")
        (repo / ".env").write_text("API_SECRET=rotated_secret_value_xyz\n", encoding="utf-8")

        with _MockV10Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(repo)
            cfg, _ = sunbeam_config.load_effective_config()

            # Flag-injection ref MUST be rejected
            bad_out, bad_err = sunbeam_mcp._handle_diff({"ref": "--ext-diff"}, cfg)
            self.assertTrue(bad_err)
            self.assertIn("Invalid git ref", bad_out)

            # Valid working diff packs `<git-diff:HEAD>` + `app.py` in ONE pass and NEVER leaks `.env`!
            out, is_err = sunbeam_mcp._handle_diff({"query": "find broken callers"}, cfg)
            self.assertFalse(is_err)
            self.assertIn("Diff (HEAD,", out)
            self.assertNotIn("[Sunbeam", out)
            self.assertIn("<git-diff:HEAD>", out)
            self.assertIn("app.py", out)
            self.assertIn("bug_needle", out)
            self.assertEqual(len(srv.spotlight_payloads), 1)
            sent_joined = "\n".join(srv.spotlight_payloads[0]["items"])
            self.assertNotIn("rotated_secret_value_xyz", sent_joined)
            self.assertNotIn(".env", sent_joined)

            # Subdirectory `root` scopes both diff and context files accurately!
            sub_out, sub_err = sunbeam_mcp._handle_diff({"root": str(repo / "sub"), "query": "find bug_needle"}, cfg)
            self.assertFalse(sub_err)
            self.assertIn("mod.py", sub_out)
            self.assertNotIn("app.py", sub_out)

    def test_infinite_lossless_memory_and_sunbeam_recall_across_fork_lineage(self):
        ws = self.base / "ws_mem"
        ws.mkdir()
        parent_sid = "parent-sess-0001"
        child_sid = "child-sess-0002"

        # 1) Record a folded tool spill on parent session
        spill_text = "\n".join(
            [f"log line {i}: status=ok" for i in range(60)]
            + ["FATAL: REDIS_ERR_9941 shard=east-3 connection reset by peer"]
            + [f"log line {i}: cleanup=done" for i in range(60, 120)]
        )
        dig = sunbeam_memory.record_memory_artifact(
            parent_sid,
            kind="tool_spill",
            label="pytest tests/test_redis.py",
            text=spill_text,
            cwd=str(ws),
            tool_name="Bash",
        )
        self.assertTrue(dig)
        blob_p = sunbeam_memory._blob_path(dig)
        self.assertEqual(stat.S_IMODE(os.lstat(blob_p).st_mode), 0o600)

        # 2) Link child compacted fork to parent lineage
        self.assertTrue(sunbeam_memory.link_parent_session(child_sid, parent_sid, cwd=str(ws)))

        # 3) Bridge active cwd -> child_sid and call `sunbeam_recall`
        sunbeam_client.save_cwd_session(str(ws), child_sid, "")
        with _MockV10Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(ws)
            cfg, _ = sunbeam_config.load_effective_config()
            out, is_err = sunbeam_mcp._handle_recall({"query": "What was the exact REDIS error code?"}, cfg)
            self.assertFalse(is_err)
            self.assertIn("Archived session memory", out)
            self.assertNotIn("[Sunbeam", out)
            self.assertIn("REDIS_ERR_9941", out)
            self.assertIn("tool_spill:Bash", out)

            # 4) Strict `scope="session"` isolation: an unrelated session in the same repo MUST NOT bleed!
            sunbeam_client.save_cwd_session(str(ws), "unrelated-sess-9999", "")
            iso_out, iso_err = sunbeam_mcp._handle_recall({"query": "REDIS_ERR_9941", "scope": "session"}, cfg)
            self.assertFalse(iso_err)
            self.assertNotIn("REDIS_ERR_9941", iso_out)
            self.assertIn("scope='repo'", iso_out)
            # Explicitly passing scope="repo" DOES find it across sessions!
            repo_out, repo_err = sunbeam_mcp._handle_recall({"query": "REDIS_ERR_9941", "scope": "repo"}, cfg)
            self.assertFalse(repo_err)
            self.assertIn("REDIS_ERR_9941", repo_out)

    def test_subagent_start_spotlight_hook(self):
        tp = self.base / "parent.jsonl"
        rows = []
        for i in range(12):
            rows.append(
                json.dumps(
                    {
                        "type": "user",
                        "message": {"role": "user", "content": f"Step {i}: investigating auth bug and PARENT_DECISION_ALPHA in scripts/auth.py " + ("x" * 160)},
                    }
                )
            )
            rows.append(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"role": "assistant", "content": f"Checked file {i}: found detail {i}\n" * 4},
                    }
                )
            )
        # Include an Agent tool_use block so SubagentStart recovers the prompt even when event omits it!
        rows.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_agent_1",
                                "name": "Agent",
                                "input": {
                                    "subagent_type": "Explore",
                                    "description": "Verify auth callers",
                                    "prompt": "Find all callers respecting PARENT_DECISION_ALPHA",
                                },
                            }
                        ],
                    },
                }
            )
        )
        tp.write_text("\n".join(rows) + "\n", encoding="utf-8")

        with _MockV10Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            # Real Claude Code SubagentStart payload has NO `prompt` field — hook must recover it from transcript!
            res = sunbeam_hook.handle_subagent_start(
                {
                    "session_id": "parent-sub-1",
                    "transcript_path": str(tp),
                    "agent_type": "Explore",
                }
            )
            self.assertIsNotNone(res)
            hso = res["hookSpecificOutput"]
            self.assertEqual(hso["hookEventName"], "SubagentStart")
            self.assertIn("PARENT_DECISION_ALPHA", hso["additionalContext"])
            self.assertEqual(srv.fold_payloads[-1]["effort"], "med")
            self.assertIs(srv.fold_payloads[-1]["prompt_cache"], False)
            self.assertIn("Find all callers respecting PARENT_DECISION_ALPHA", srv.fold_payloads[-1]["query"])

            # Parallel subagent dedup cache hits without a second HTTP call!
            n_before = len(srv.fold_payloads)
            res2 = sunbeam_hook.handle_subagent_start(
                {"session_id": "parent-sub-1", "transcript_path": str(tp), "agent_type": "Explore"}
            )
            self.assertIsNotNone(res2)
            self.assertEqual(len(srv.fold_payloads), n_before)

            # Disabled via env/config returns None cleanly
            os.environ["SUNBEAM_SUBAGENT_SPOTLIGHT"] = "false"
            self.assertIsNone(
                sunbeam_hook.handle_subagent_start(
                    {"session_id": "parent-sub-1", "transcript_path": str(tp), "agent_type": "Explore"}
                )
            )

    def test_shake_fork_archives_shaken_tools_and_links_lineage(self):
        proj_dir = self.base / "claude_proj" / "-tmp-ws"
        proj_dir.mkdir(parents=True)
        orig_proj = sunbeam_shake.CLAUDE_PROJECTS_DIR
        sunbeam_shake.CLAUDE_PROJECTS_DIR = self.base / "claude_proj"
        try:
            sid = "11111111-1111-1111-1111-111111111111"
            tp = proj_dir / f"{sid}.jsonl"
            big_log = "\n".join([f"ok line {i} padding text for shake threshold" for i in range(90)] + ["FATAL: REDIS_ERR_9941 in shaken fork!"])
            rows = [
                {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": sid, "cwd": str(self.base), "message": {"role": "user", "content": "Run tests"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": sid, "cwd": str(self.base), "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "pytest"}}]}},
                {"type": "user", "uuid": "r1", "parentUuid": "a1", "sessionId": sid, "cwd": str(self.base), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": big_log}]}},
                {"type": "user", "uuid": "u2", "parentUuid": "r1", "sessionId": sid, "cwd": str(self.base), "message": {"role": "user", "content": "Continue"}},
                {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "sessionId": sid, "cwd": str(self.base), "message": {"role": "assistant", "content": [{"type": "text", "text": "Done"}]}},
            ]
            tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            with _MockV10Server() as srv:
                os.environ["SUNBEAM_URL"] = srv.url
                os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(self.base)
                res = sunbeam_shake.shake_session(tp, mode="fork", keep_recent_turns=1)
                self.assertTrue(res.get("ok"), res)
                new_sid = res["new_session_id"]
                pack_doc, sections, _ = sunbeam_memory.load_memory_pack(new_sid, scope="session", cwd=str(self.base))
                self.assertIn("REDIS_ERR_9941 in shaken fork!", pack_doc)
                self.assertTrue(any(s["entry"]["kind"] == "shaken_tool" for s in sections))
        finally:
            sunbeam_shake.CLAUDE_PROJECTS_DIR = orig_proj

    def test_v11_monorepo_50k_find_heat_bars_tau_cutoff_and_parallel_stage1(self):
        # 1. Exact OMP 6-segment Unicode heat-bar gauge
        self.assertEqual(sunbeam_mcp._render_heat_gauge(0.97), "━━━━━━")
        self.assertEqual(sunbeam_mcp._render_heat_gauge(0.89), "━━━━━─")
        self.assertEqual(sunbeam_mcp._render_heat_gauge(0.70), "━━━━──")
        self.assertEqual(sunbeam_mcp._render_heat_gauge(0.34), "━━────")
        self.assertEqual(sunbeam_mcp._render_heat_gauge(0.00), "──────")
        self.assertEqual(sunbeam_mcp.MAX_REPO_DISCOVERY, 50_000)
        self.assertEqual(sunbeam_mcp.MAX_CROSS_FILE_PACK_CHARS, 72_000)

        # 2. Large monorepo (> 1,200 files -> parallel 2,500-path Stage-1 Spotlight + rg union)
        ws = self.base / "monorepo"
        ws.mkdir()
        # Create 2,600 files so old MAX_REPO_DISCOVERY=2000 would have missed file #2,599!
        for d_i in range(26):
            sub = ws / f"pkg_{d_i:02d}"
            sub.mkdir()
            for f_i in range(100):
                (sub / f"mod_{f_i:02d}.py").write_text(f"def stub_{d_i}_{f_i}():\n    return {f_i}\n", encoding="utf-8")
        # Place target file in the very last directory (`pkg_25/z_verify_jwt_target.py`, past index 2,500!)
        target = ws / "pkg_25" / "z_verify_jwt_target.py"
        target.write_text(
            "def unrelated():\n    return 0\n\n"
            "def verify_jwt_webhook(api_key):\n    return not api_key.disabled\n",
            encoding="utf-8",
        )

        with _MockV10Server() as srv:
            os.environ["SUNBEAM_URL"] = srv.url
            os.environ["SUNBEAM_WORKSPACE_ROOT"] = str(ws)
            cfg, _ = sunbeam_config.load_effective_config()

            txt, is_err = sunbeam_mcp._handle_find(
                {"query": "Where is verify_jwt_webhook implemented?", "max_files": 20, "top_k": 5},
                cfg,
            )
            self.assertFalse(is_err)
            self.assertIn("🔍 Find:", txt)
            self.assertNotIn("Sunbeam", txt)
            self.assertIn("2,601 ranked", txt)
            self.assertIn("τ 0.20", txt)
            self.assertIn("━━━━━━ 0.94 pkg_25/z_verify_jwt_target.py", txt)
            self.assertIn("lines judged", txt)
            self.assertIn("verify_jwt_webhook", txt)
            # Noise files (0.02 < τ 0.20) MUST be filtered out!
            self.assertNotIn("pkg_00/mod_00.py", txt)

            # 3. Query with zero hits above τ=0.20 returns clean OMP-style 0-hits notice
            txt_zero, is_err_zero = sunbeam_mcp._handle_find(
                {"query": "xyzzynonexistentfeature999", "root": str(ws / "pkg_00"), "max_files": 5, "top_k": 5, "threshold": 0.20},
                cfg,
            )
            self.assertFalse(is_err_zero)
            self.assertIn("0 hits", txt_zero)
            self.assertIn("No relevant passages found above τ 0.20", txt_zero)


if __name__ == "__main__":
    unittest.main()
