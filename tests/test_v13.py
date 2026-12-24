#!/usr/bin/env python3
"""Unit tests for v1.3.0: Sunbeam Spot attention heatmap X-ray + Resumed-Session Visual Savings Badge."""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sunbeam_client  # noqa: E402
import sunbeam_hook  # noqa: E402
import sunbeam_shake  # noqa: E402
import sunbeam_spot  # noqa: E402
import sunbeam_statusline  # noqa: E402


class _MockSpotServer:
    def __init__(self, *, spotlight_enabled: bool = True):
        self.spotlight_enabled = spotlight_enabled
        self.srv = None
        self.thread = None
        self.url = ""

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path.endswith("/spotlight"):
                    if not parent.spotlight_enabled:
                        self.send_response(404)
                        self.end_headers()
                        return
                    items = req.get("items") or []
                    scores = [0.92 if ("NEVER" in it or "CRITICAL" in it) else 0.12 for it in items]
                    body = json.dumps(
                        {
                            "answers": {
                                "line": {
                                    "scores": scores,
                                    "fused_scores": [2.4 if s > 0.5 else -2.1 for s in scores],
                                    "evidence_probs": scores,
                                }
                            },
                            "usage": {"input_tokens": 120},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.endswith("/fold"):
                    doc = str(req.get("document") or "")
                    lines = sunbeam_client.split_lines_lf(doc)
                    probs = [0.90 if ("NEVER" in ln or "CRITICAL" in ln) else 0.10 for ln in lines]
                    body = json.dumps(
                        {
                            "folded_document": "\n".join(ln for ln, p in zip(lines, probs) if p > 0.5),
                            "probs": probs,
                            "evidence_probs": probs,
                            "n_lines": len(lines),
                            "n_kept": sum(1 for p in probs if p > 0.5),
                            "tokens_in": 95,
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self.srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


class TestV13SpotAndVisualBadge(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.state_dir = self.base / "state"
        self.state_dir.mkdir(mode=0o700)
        self.orig_env = dict(os.environ)
        os.environ["SUNBEAM_CONFIG_PATH"] = str(self.base / "config.json")
        self.patches = [
            mock.patch.object(sunbeam_client, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_shake, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_statusline, "STATE_DIR", self.state_dir),
            mock.patch.object(sunbeam_statusline, "STATS_FILE", self.state_dir / "stats.jsonl"),
            mock.patch.object(sunbeam_hook, "STATE_DIR", self.state_dir),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        os.environ.clear()
        os.environ.update(self.orig_env)
        self.td.cleanup()

    def test_spot_heatmap_quantile_ranking_rules_discovery_and_json_mode(self):
        ws = self.base / "repo"
        ws.mkdir()
        (ws / "CLAUDE.md").write_text(
            "# Rules\n\n- NEVER push secrets to origin\n- Keep formatting clean\n- CRITICAL: verify tests pass\n",
            encoding="utf-8",
        )
        with _MockSpotServer(spotlight_enabled=True) as srv:
            os.environ["SUNBEAM_URL"] = srv.url

            # 1) `--rules` discovers CLAUDE.md and ranks NEVER/CRITICAL lines hot (digit >= 7)!
            out, rc = sunbeam_spot.render_spot_command(["--rules", "--no-color"], cwd=str(ws), width=96, color_mode="never")
            self.assertEqual(rc, 0, msg=out)
            self.assertIn("spot workspace rules", out)
            self.assertIn("NEVER push secrets", out)
            self.assertIn("hot≥7:", out)

            # 2) `--json` emits exact aligned scores, ranks, and compact heat string
            j_out, j_rc = sunbeam_spot.render_spot_command(
                ["CLAUDE.md", "--json"], cwd=str(ws), color_mode="never"
            )
            self.assertEqual(j_rc, 0, msg=j_out)
            obj = json.loads(j_out)
            self.assertEqual(obj["lines"], 5)
            self.assertIsNone(obj["scores"][1])  # blank line
            self.assertGreater(obj["scores"][2], obj["scores"][3])
            self.assertEqual(obj["usage"]["endpoint"], "spotlight")

            # 3) Zero-LLM `/sunbeam:spot` local slash command works cleanly!
            r_cmd = sunbeam_hook.handle_prompt({"session_id": "s1", "cwd": str(ws), "prompt": "/sunbeam:spot CLAUDE.md"})
            self.assertIs(r_cmd["continue"], False)
            self.assertIn("NEVER push secrets", r_cmd["stopReason"])

            # 4) Chat-mode path containment blocks paths outside workspace!
            outside = self.base / "outside.txt"
            outside.write_text("secret\n", encoding="utf-8")
            bad_out, bad_rc = sunbeam_spot.render_spot_command([str(outside)], cwd=str(ws), chat_mode=True)
            self.assertEqual(bad_rc, 1)
            self.assertIn("Refusing to read path outside workspace", bad_out)

        # 5) Automatic fallback to `/v1/fold` when `/v1/spotlight` returns 404
        with _MockSpotServer(spotlight_enabled=False) as srv_fb:
            os.environ["SUNBEAM_URL"] = srv_fb.url
            fb_out, fb_rc = sunbeam_spot.render_spot_command(
                ["CLAUDE.md", "--json"], cwd=str(ws), color_mode="never"
            )
            self.assertEqual(fb_rc, 0, msg=fb_out)
            fb_obj = json.loads(fb_out)
            self.assertEqual(fb_obj["usage"]["endpoint"], "fold")
            self.assertGreater(fb_obj["scores"][2], fb_obj["scores"][3])

    def test_resumed_session_visual_savings_badge_and_auto_fade(self):
        sid = str(uuid.uuid4())
        sunbeam_shake._write_session_badge(sid, kind="compact", saved_tokens=53_868, pre_tokens=55_200, post_tokens=1_332)
        wide = sunbeam_statusline.render_sunbeam_segment({"session_id": sid}, columns=120, use_color=False)
        med = sunbeam_statusline.render_sunbeam_segment({"session_id": sid}, columns=80, use_color=False)
        narrow = sunbeam_statusline.render_sunbeam_segment({"session_id": sid}, columns=50, use_color=False)
        self.assertIn("compacted 55k→1.3k (-98% · 54k saved)", wide)
        self.assertIn("-98% (55k→1.3k)", med)
        self.assertIn("-98%", narrow)

        # Once context grows significantly past post_tokens, badge fades smoothly back to standard statusLine!
        grown = sunbeam_statusline.render_sunbeam_segment(
            {"session_id": sid, "context_window": {"context_window_size": 200_000, "current_usage": {"input_tokens": 25_000}}},
            columns=120,
            use_color=False,
        )
        self.assertNotIn("compacted", grown)

        # Shake badge renders cleanly too
        sid2 = str(uuid.uuid4())
        sunbeam_shake._write_session_badge(sid2, kind="shake", saved_tokens=42_500)
        sh_wide = sunbeam_statusline.render_sunbeam_segment({"session_id": sid2}, columns=120, use_color=False)
        self.assertIn("shaken -42k tok (0 turns dropped)", sh_wide)


if __name__ == "__main__":
    unittest.main()
