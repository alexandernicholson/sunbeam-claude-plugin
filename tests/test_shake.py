#!/usr/bin/env python3
"""Unit & safety tests for `scripts/sunbeam_shake.py` and CLI shake/compact/restore commands."""
from __future__ import annotations

import hashlib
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
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_cli  # noqa: E402
import sunbeam_client  # noqa: E402
import sunbeam_shake  # noqa: E402


class _MockShakeHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.path.endswith("/v1/fold"):
            self.send_response(404)
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        if "document" not in body:
            self.send_response(404)
            self.end_headers()
            return
        lines = body["document"].splitlines()
        kept = [lines[0], lines[min(10, len(lines) - 1)], lines[-1]]
        resp = {
            "n_lines": len(lines),
            "n_kept": len(kept),
            "abstention_tier": "hit",
            "latency_ms": 12.0,
            "tokens_in": 1000,
            "cached_tokens": 500,
            "folded_document": "\n".join(kept),
        }
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        return


def _build_synthetic_session(proj_dir: Path, sid: str) -> tuple[Path, dict[str, str]]:
    """Builds a realistic Claude Code 2.1.x JSONL session with branches, thinking signatures, Edit, images & bulky reads."""
    u1, a1, u2_tr, a2, u_branch, u3, a3_edit, u3_tr, a4, u_recent, a_recent = [str(uuid.uuid4()) for _ in range(11)]
    big_read = "\n".join(f"line_{i:03d}: def compute_{i}(x): return x * {i}" for i in range(180))
    big_edit = "\n".join(f"edit_diff_line_{i}: + new_value_{i}" for i in range(140))
    big_recent = "\n".join(f"recent_line_{i}: active work output {i}" for i in range(150))
    big_abandoned = "\n".join(f"abandoned_branch_line_{i}: do not touch" for i in range(150))

    rows = [
        {"type": "ai-title", "sessionId": sid, "aiTitle": "Fix Auth Cache"},
        {"type": "mode", "sessionId": sid, "mode": "default"},
        {
            "type": "user",
            "uuid": u1,
            "parentUuid": None,
            "sessionId": sid,
            "session_id": sid,
            "cwd": "/repo/app",
            "version": "2.1.356",
            "message": {"role": "user", "content": "Investigate auth cache invalidation"},
        },
        {
            "type": "assistant",
            "uuid": a1,
            "parentUuid": u1,
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Let me inspect cache.py", "signature": "SIG_CRYPTO_EXACT_123456"},
                    {"type": "text", "text": "Reading cache.py now."},
                    {"type": "tool_use", "id": "tu_read1", "name": "Read", "input": {"file_path": "/repo/app/cache.py"}},
                ],
            },
        },
        {
            "type": "user",
            "uuid": u2_tr,
            "parentUuid": a1,
            "sessionId": sid,
            "session_id": sid,
            "sourceToolAssistantUUID": a1,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_read1", "content": big_read}],
            },
            "toolUseResult": {"type": "text", "file": {"filePath": "/repo/app/cache.py", "content": big_read, "numLines": 180}},
        },
        # Abandoned non-active branch off a1 — MUST stay 100% byte-identical!
        {
            "type": "user",
            "uuid": u_branch,
            "parentUuid": a1,
            "sessionId": sid,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_read1", "content": big_abandoned}],
            },
        },
        {
            "type": "assistant",
            "uuid": a2,
            "parentUuid": u2_tr,
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Found stale TTL in cache.py."},
                    {"type": "tool_use", "id": "tu_img", "name": "mcp__browser__screenshot", "input": {"url": "http://localhost"}},
                ],
            },
        },
        # Tool result containing an image block — MUST be skipped completely!
        {
            "type": "user",
            "uuid": u3,
            "parentUuid": a2,
            "sessionId": sid,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_img",
                        "content": [
                            {"type": "text", "text": "\n".join(f"dom_{i}" for i in range(140))},
                            {"type": "image", "source": {"type": "base64", "data": "AA=="}},
                        ],
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": a3_edit,
            "parentUuid": u3,
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "tu_edit", "name": "Edit", "input": {"file_path": "/repo/app/cache.py", "old_string": "a", "new_string": "b"}},
                ],
            },
        },
        # Edit tool_result — MUST NEVER be folded!
        {
            "type": "user",
            "uuid": u3_tr,
            "parentUuid": a3_edit,
            "sessionId": sid,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_edit", "content": big_edit}],
            },
        },
        {
            "type": "assistant",
            "uuid": a4,
            "parentUuid": u3_tr,
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "usage": {"input_tokens": 12000, "cache_read_input_tokens": 88000, "output_tokens": 1200},
                "content": [{"type": "text", "text": "Edited cache.py."}],
            },
        },
        # Recent human turn — protected verbatim when keep_recent_turns >= 1!
        {
            "type": "user",
            "uuid": u_recent,
            "parentUuid": a4,
            "sessionId": sid,
            "message": {"role": "user", "content": "Run the cache test suite and report results"},
        },
        {
            "type": "assistant",
            "uuid": a_recent,
            "parentUuid": u_recent,
            "sessionId": sid,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "All 42 tests pass."},
                    {"type": "tool_use", "id": "tu_recent", "name": "Bash", "input": {"command": "pytest"}},
                ],
            },
        },
        {
            "type": "user",
            "uuid": str(uuid.uuid4()),
            "parentUuid": a_recent,
            "sessionId": sid,
            "sourceToolAssistantUUID": a_recent,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_recent", "content": big_recent}],
            },
        },
    ]
    leaf = rows[-1]["uuid"]
    rows.append({"type": "last-prompt", "leafUuid": leaf, "sessionId": sid, "lastPrompt": "Run the cache test suite and report results"})
    tp = proj_dir / f"{sid}.jsonl"
    tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return tp, {"a1": a1, "u2_tr": u2_tr, "u_branch": u_branch, "u3": u3, "u3_tr": u3_tr, "leaf": leaf}


class TestSunbeamShakeAndCompact(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockShakeHandler)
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
        self.old_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("SUNBEAM_"):
                del os.environ[k]
        os.environ["HOME"] = self.tmp.name
        os.environ["SUNBEAM_CONFIG_PATH"] = str(Path(self.tmp.name) / "config.json")
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["NO_PROXY"] = "*"

        self.proj_root = Path(self.tmp.name) / ".claude" / "projects"
        self.proj_dir = self.proj_root / "-repo-app"
        self.proj_dir.mkdir(parents=True)
        cache = Path(self.tmp.name) / "cache"

        for patcher in (
            mock.patch.multiple(
                sunbeam_shake,
                CLAUDE_PROJECTS_DIR=self.proj_root,
                BACKUP_DIR=cache / "backups",
                LOCK_DIR=cache / "locks",
                STATE_DIR=cache / "state",
            ),
            mock.patch.multiple(
                sunbeam_client,
                CACHE_DIR=cache,
                STATE_DIR=cache / "state",
                BACKUP_DIR=cache / "backups",
                LOCK_DIR=cache / "locks",
                STATS_FILE=cache / "stats.jsonl",
            ),
            mock.patch.object(sunbeam_cli, "STATS_FILE", cache / "stats.jsonl"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.sid = str(uuid.uuid4())
        self.tp, self.ids = _build_synthetic_session(self.proj_dir, self.sid)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_shake_fork_preserves_invariants_and_rewrites_dual_session_ids(self):
        orig_bytes = self.tp.read_bytes()
        est = sunbeam_shake.shake_session(self.tp, mode="estimate", keep_recent_turns=1)
        self.assertTrue(est["ok"])
        # Only u2_tr (Read) is eligible; Edit, image-containing, abandoned branch, and recent turn are all excluded!
        self.assertEqual(est["eligible_blocks"], 1)
        self.assertEqual(est["active_tokens"], 101200)

        res = sunbeam_shake.shake_session(self.tp, mode="fork", keep_recent_turns=1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["folded_blocks"], 1)
        # Original file untouched
        self.assertEqual(self.tp.read_bytes(), orig_bytes)

        fork_path = Path(res["fork_path"])
        new_sid = res["new_session_id"]
        self.assertTrue(fork_path.is_file())
        fork_rows = [json.loads(ln) for ln in fork_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        by_uuid = {r["uuid"]: r for r in fork_rows if r.get("uuid")}

        # Dual sessionId / session_id rewrite across all rows
        for r in fork_rows:
            if "sessionId" in r:
                self.assertEqual(r["sessionId"], new_sid)
            if "session_id" in r:
                self.assertEqual(r["session_id"], new_sid)

        # u2_tr is superseded by later Edit on `/repo/app/cache.py` -> collapsed in 0ms AND toolUseResult mirrored!
        u2_row = by_uuid[self.ids["u2_tr"]]
        folded_val = u2_row["message"]["content"][0]["content"]
        self.assertTrue(folded_val.startswith("[superseded Read(cache.py)"))
        self.assertNotIn("[Sunbeam ·", folded_val)
        self.assertEqual(res.get("superseded_blocks"), 1)
        self.assertEqual(u2_row["toolUseResult"]["file"]["content"], folded_val)

        # Thinking signature byte-preserved
        a1_row = by_uuid[self.ids["a1"]]
        self.assertEqual(a1_row["message"]["content"][0]["signature"], "SIG_CRYPTO_EXACT_123456")

        # Abandoned branch, image tool_result, Edit tool_result, and recent turn all untouched
        self.assertIn("abandoned_branch_line_149", by_uuid[self.ids["u_branch"]]["message"]["content"][0]["content"])
        self.assertIn("dom_139", by_uuid[self.ids["u3"]]["message"]["content"][0]["content"][0]["text"])
        self.assertIn("edit_diff_line_139", by_uuid[self.ids["u3_tr"]]["message"]["content"][0]["content"])
        self.assertIn("recent_line_149", by_uuid[self.ids["leaf"]]["message"]["content"][0]["content"])

    def test_shake_in_place_backup_restore_and_toctou_safety(self):
        orig_bytes = self.tp.read_bytes()
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()

        # Concurrent flock prevents clobbering
        fd = sunbeam_shake._acquire_session_lock(self.sid)
        self.assertIsNotNone(fd)
        try:
            locked = sunbeam_shake.shake_session(self.tp, mode="in_place", keep_recent_turns=1)
            self.assertFalse(locked["ok"])
            self.assertEqual(locked["skipped"], "locked")
        finally:
            sunbeam_shake._release_session_lock(fd)

        # Real in_place shake creates .jsonl.gz backup & shrinks file
        res = sunbeam_shake.shake_session(self.tp, mode="in_place", keep_recent_turns=1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["folded_blocks"], 1)
        self.assertLess(self.tp.stat().st_size, len(orig_bytes))

        # Re-shaking the already-shaken file is a no-op (never double-folds `[Sunbeam · ...]`!)
        res2 = sunbeam_shake.shake_session(self.tp, mode="in_place", keep_recent_turns=1)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["folded_blocks"], 0)

        # Backup listed and SHA-256 restore recovers exact original bytes!
        baks = sunbeam_shake.list_backups()
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0]["session_id"], self.sid)

        restored = sunbeam_shake.restore_session(self.sid, force=True)
        self.assertTrue(restored["ok"])
        self.assertEqual(hashlib.sha256(self.tp.read_bytes()).hexdigest(), orig_sha)

    def test_instant_compact_drop_and_keep_history(self):
        orig_bytes = self.tp.read_bytes()
        for drop_history in (True, False):
            with self.subTest(drop_history=drop_history):
                res = sunbeam_shake.compact_session(self.tp, keep_recent_turns=1, drop_history=drop_history)
                self.assertTrue(res["ok"])
                self.assertEqual(res["touched_files"], 1)
                self.assertEqual(self.tp.read_bytes(), orig_bytes)

                fork_path = Path(res["fork_path"])
                new_sid = res["new_session_id"]
                rows = [json.loads(ln) for ln in fork_path.read_text(encoding="utf-8").splitlines() if ln.strip()]

                # Verify omp-style native message pruning: compact_boundary + native kept turns + remapped tail + last-prompt
                # (ZERO synthetic isCompactSummary wall, ZERO [Sunbeam Verbatim Evidence] or debug score headers!)
                boundaries = [r for r in rows if r.get("type") == "system" and r.get("subtype") == "compact_boundary"]
                summaries = [r for r in rows if r.get("isCompactSummary") is True]
                self.assertEqual(len(boundaries), 1)
                self.assertEqual(len(summaries), 0)
                self.assertIsNone(boundaries[0]["parentUuid"])
                fork_txt = fork_path.read_text(encoding="utf-8")
                self.assertIn("/repo/app/cache.py", fork_txt)
                self.assertNotIn("[Sunbeam Verbatim Evidence]", fork_txt)
                self.assertNotIn("(verbatim · score", fork_txt)

                # Active chain walks from last-prompt leaf cleanly back to compact_boundary
                chain, b_idx = sunbeam_shake._extract_active_chain(rows)
                self.assertIsNotNone(b_idx)
                self.assertEqual(rows[b_idx]["uuid"], boundaries[0]["uuid"])
                # boundary + native pruned Turn 1 rows + preserved recent Turn 2 rows (at least 4 rows)
                self.assertGreaterEqual(len(chain), 5)
                self.assertEqual(rows[chain[1]]["type"], "user")
                self.assertEqual(rows[-1]["type"], "last-prompt")
                self.assertEqual(rows[-1]["leafUuid"], rows[chain[-1]]["uuid"])
                self.assertEqual(rows[-1]["sessionId"], new_sid)

                # Verify sourceToolAssistantUUID was remapped to the new assistant UUID in preserved tail
                tail_asst = rows[chain[-2]]
                tail_tr = rows[chain[-1]]
                self.assertEqual(tail_tr["sourceToolAssistantUUID"], tail_asst["uuid"])

    def test_path_traversal_symlink_and_subagent_rejected(self):
        outside = Path(self.tmp.name) / "outside.jsonl"
        outside.write_text("{}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            sunbeam_shake.shake_session(outside, mode="estimate")

        link = self.proj_dir / f"{uuid.uuid4()}.jsonl"
        link.symlink_to(self.tp)
        with self.assertRaises(ValueError):
            sunbeam_shake.shake_session(link, mode="estimate")

        sub_dir = self.proj_dir / "subagents"
        sub_dir.mkdir()
        sub_file = sub_dir / f"{uuid.uuid4()}.jsonl"
        sub_file.write_text("{}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            sunbeam_shake.shake_session(sub_file, mode="estimate")

    def test_cli_shake_compact_and_restore_commands(self):
        env = dict(os.environ)
        p_est = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "shake", self.sid, "--estimate", "--keep-turns", "1"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Transcript Shake", p_est.stdout)
        self.assertIn("1 historical tool outputs", p_est.stdout)

        p_cmp = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "compact", self.sid, "--keep-turns", "1"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Instant Compact", p_cmp.stdout)
        self.assertIn("claude --resume ", p_cmp.stdout)

        p_lst = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "restore", "--list"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Session Backups", p_lst.stdout)

        # --key=value works, unknown flags fail cleanly with exit 2
        p_eq = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "shake", self.sid, "--estimate", "--keep-turns=1"],
            env=env, text=True, capture_output=True, check=True,
        )
        self.assertIn("Sunbeam Transcript Shake", p_eq.stdout)

        p_bad = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "shake", "--bogus-flag"],
            env=env, text=True, capture_output=True,
        )
        self.assertEqual(p_bad.returncode, 2)
        self.assertIn("Unknown option", p_bad.stderr)

    def test_loop1_compact_short_session_stale_leaf_project_scope_and_server_error(self):
        # 1. Default keep_recent_turns=2 on our 2-turn session MUST preserve latest turn (actual_keep=1), NOT 0!
        res = sunbeam_shake.compact_session(self.tp, keep_recent_turns=2, drop_history=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["preserved_turns"], 1)
        rows = [json.loads(ln) for ln in Path(res["fork_path"]).read_text(encoding="utf-8").splitlines() if ln.strip()]
        chain, _ = sunbeam_shake._extract_active_chain(rows)
        # boundary + native pruned Turn 1 rows + 3 rows of preserved recent turn
        self.assertGreaterEqual(len(chain), 5)

        # 2. Stale `last-prompt` followed by a newer trailing turn must NOT drop the trailing turn!
        stale_sid = str(uuid.uuid4())
        u1, a1, u2, a2 = [str(uuid.uuid4()) for _ in range(4)]
        stale_rows = [
            {"type": "user", "uuid": u1, "parentUuid": None, "sessionId": stale_sid, "message": {"role": "user", "content": "First"}},
            {"type": "assistant", "uuid": a1, "parentUuid": u1, "sessionId": stale_sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Reply 1"}]}},
            {"type": "last-prompt", "leafUuid": a1, "sessionId": stale_sid, "lastPrompt": "First"},
            {"type": "user", "uuid": u2, "parentUuid": a1, "sessionId": stale_sid, "message": {"role": "user", "content": "Second"}},
            {"type": "assistant", "uuid": a2, "parentUuid": u2, "sessionId": stale_sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Reply 2"}]}},
        ]
        chain_s, _ = sunbeam_shake._extract_active_chain(stale_rows)
        self.assertEqual(len(chain_s), 4)
        self.assertEqual(stale_rows[chain_s[-1]]["uuid"], a2)

        # 3. resolve_transcript_path must NEVER fall back to an unrelated project!
        unrelated_cwd = Path(self.tmp.name) / "brand_new_unrelated_project"
        unrelated_cwd.mkdir()
        with self.assertRaises(FileNotFoundError):
            sunbeam_shake.resolve_transcript_path("", cwd=str(unrelated_cwd))

        # 4. Unreachable server returns ok=False + sanitized error for non-superseded tool outputs!
        bash_sid = str(uuid.uuid4())
        b_u1, b_a1, b_u2, b_a2, b_u3 = [str(uuid.uuid4()) for _ in range(5)]
        big_bash = "\n".join(f"stdout_line_{i}: compiling module {i}" for i in range(150))
        bash_rows = [
            {"type": "user", "uuid": b_u1, "parentUuid": None, "sessionId": bash_sid, "message": {"role": "user", "content": "Build project"}},
            {"type": "assistant", "uuid": b_a1, "parentUuid": b_u1, "sessionId": bash_sid, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_b1", "name": "Bash", "input": {"command": "make all"}}]}},
            {"type": "user", "uuid": b_u2, "parentUuid": b_a1, "sessionId": bash_sid, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_b1", "content": big_bash}]}},
            {"type": "assistant", "uuid": b_a2, "parentUuid": b_u2, "sessionId": bash_sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "Build done."}]}},
            {"type": "user", "uuid": b_u3, "parentUuid": b_a2, "sessionId": bash_sid, "message": {"role": "user", "content": "Now run tests"}},
        ]
        bash_tp = self.proj_dir / f"{bash_sid}.jsonl"
        bash_tp.write_text("\n".join(json.dumps(r) for r in bash_rows) + "\n", encoding="utf-8")
        os.environ["SUNBEAM_URL"] = "http://127.0.0.1:1"
        os.environ["SUNBEAM_TIMEOUT_MS"] = "1000"
        fail_res = sunbeam_shake.shake_session(bash_tp, mode="fork", keep_recent_turns=1)
        self.assertFalse(fail_res["ok"])
        self.assertTrue(fail_res.get("error"))

        # 5. in_place shake aborts safely without overwriting when backup creation fails!
        os.environ["SUNBEAM_URL"] = f"http://127.0.0.1:{self.port}"
        orig_bytes = self.tp.read_bytes()
        with mock.patch.object(sunbeam_shake, "_save_backup", return_value=None):
            bak_fail = sunbeam_shake.shake_session(self.tp, mode="in_place", keep_recent_turns=1)
            self.assertFalse(bak_fail["ok"])
            self.assertEqual(bak_fail["skipped"], "backup_failed")
        self.assertEqual(self.tp.read_bytes(), orig_bytes)

        # 6. CLI rejects unquoted extra positional args cleanly with exit code 2
        p_extra = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sunbeam_cli.py"), "shake", self.sid, "--query", "auth", "bug"],
            env=dict(os.environ), text=True, capture_output=True,
        )
        self.assertEqual(p_extra.returncode, 2)
        self.assertIn("unexpected extra positional", p_extra.stderr)

        # 7. Sidechain leafUuid is ignored by _extract_active_chain, and keep_recent_turns=0 folds all eligible blocks
        sc_rows = [
            {"type": "user", "uuid": "u1", "parentUuid": None, "message": {"role": "user", "content": "Hi"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"role": "assistant", "content": [{"type": "text", "text": "Ok"}]}},
            {"type": "assistant", "uuid": "a_side", "parentUuid": "u1", "isSidechain": True, "message": {"role": "assistant", "content": [{"type": "text", "text": "Side"}]}},
            {"type": "last-prompt", "leafUuid": "a_side", "lastPrompt": "Hi"},
        ]
        ch_sc, _ = sunbeam_shake._extract_active_chain(sc_rows)
        self.assertEqual([sc_rows[i]["uuid"] for i in ch_sc], ["u1", "a1"])

        est_zero = sunbeam_shake.shake_session(self.tp, mode="estimate", keep_recent_turns=0)
        self.assertEqual(est_zero["eligible_blocks"], 2)  # both older Read and recent Bash

        # 8. restore_session rejects manifest session_id mismatch
        sunbeam_shake.shake_session(self.tp, mode="in_place", keep_recent_turns=1)
        sdir = sunbeam_shake.BACKUP_DIR / sunbeam_shake.session_hash(self.sid)
        mp = sdir / "manifest.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        m["session_id"] = str(uuid.uuid4())
        mp.write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            sunbeam_shake.restore_session(self.sid, force=True)


if __name__ == "__main__":
    unittest.main()
