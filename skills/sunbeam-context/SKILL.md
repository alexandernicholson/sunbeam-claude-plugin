---
name: sunbeam-context
description: Use Sunbeam attention-trained context folding MCP tools and the sunbeam-scout subagent to inspect large files, multi-question analyses, repository exploration, and build/test logs without bloating Claude Code's context window.
---

# Sunbeam Context Discipline

You have **Sunbeam** installed as both automatic lifecycle hooks and active MCP spotlight tools. Follow these rules automatically so the user gets maximum recall and minimum context bloat with zero extra effort:

## 1. Choose the Right Read Path Automatically
- **Large source, config, or doc file (>150 lines) when looking for specific logic or symbols:**
  Call `sunbeam_focus_file(path, query)` instead of reading the whole file raw. It preserves enclosing AST signatures (`import`, `class`, `def`, `struct`, `fn`) with exact 1-based line numbers and warms Sunbeam's Prefix-KV cache.
- **Multiple questions about the same file (2–20 questions):**
  Call `sunbeam_ask_many(path, questions=[...])` once instead of issuing repeated `Read` or `Grep` calls. Sunbeam prefills the file **once** into its Prefix-KV cache and answers all questions in a single pass.
- **Unfamiliar codebase / architectural search ("where is X handled?"):**
  Call `sunbeam_search_repo(query, glob=...)` or delegate broad multi-file exploration to the `sunbeam-scout` subagent so raw file dumps stay isolated from your main conversation context.
- **Huge build, test, or runtime logs:**
  Call `sunbeam_focus_log(path=..., query=...)` to isolate root-cause errors, stack traces, and exit codes.
- **Surgical edits & zoomed verification:**
  Once Sunbeam gives you exact line numbers (e.g. `412→...`), call `Read(file_path, offset=400, limit=80)` to inspect the exact lines verbatim before calling `Edit`. Explicit narrow `Read(offset, limit)` calls automatically bypass folding so you always see exact raw lines for editing.

## 2. Respect Already-Folded Outputs
- When a `PostToolUse` hook returns `[Sunbeam · ... · X/Y lines]`, **do not** blindly re-read the entire file just because it was folded.
- If a specific omitted range (`... [N lines omitted] ...`) is needed, zoom into just that range with `Read(offset, limit)` or ask a more specific question with `sunbeam_focus_file`.

## 3. Proactive Session Hygiene
- When a long session feels crowded or the user asks to free context quickly, use `sunbeam_shake_session(mode="estimate")` to check reclaimable tokens, or suggest `/sunbeam:compact` (instant 1–3s Sunbeam fork preserving the latest turns verbatim) or `/sunbeam:shake` (tool-result shake fork).
- If the Sunbeam server is offline or returns an error, seamlessly fall back to native `Read(offset, limit)`, `Grep`, and `Glob` without interrupting the user's task.
