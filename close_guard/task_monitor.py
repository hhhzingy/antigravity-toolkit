#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity Always-On-Top Floating Task Monitor (Integrated with Close Guard)
-----------------------------------------------------------------------------
Zero-intrusion, zero-taskbar, zero-flicker floating status pill & task card for
Google Antigravity (App 2.0 / IDE / `agy` CLI) across Windows, macOS, and Linux.

Monitors in strictly read-only mode (`?mode=ro`, ~0.0% idle CPU, 0 AI quota):
- Main conversations: Running (`CASCADE_RUN_STATUS_RUNNING`), Background
  (`not_fully_idle = 1` or active Swarm/Subagent children aggregated as `+N 子任务`),
  and Completed (debounced state transition -> green dot + unread badge + quiet 2s toast).
- Side Questions (侧边聊天): Tracks `conversation_parents` + `annotations/*.pbtxt` titles
  + live step status in `conversations/<sq_cid>.db` (`status in (1,2)` -> `3`).

Design guarantees:
- NEVER appears on the Windows Taskbar or Alt+Tab (permanently hidden Tk root +
  withdrawn-before-show `WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE`).
- ZERO flicker on state changes or completions (no periodic redraw loop, no blank
  canvas wipes on unchanged layout, hidden-before-show toasts & cards).
- Deterministic click-to-expand and click-again-to-collapse (zero FocusOut race).
- Managed seamlessly alongside `antigravity_close_guard.pyw` via tray right-click.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any


# ---------------------------------------------------------------------------
# 1. Paths & Constants
# ---------------------------------------------------------------------------
AGY_ROOT = Path.home() / ".gemini" / "antigravity"
SUMMARIES_DB = AGY_ROOT / "conversation_summaries.db"
PROJECTS_DIR = Path.home() / ".gemini" / "config" / "projects"
STATE_FILE = AGY_ROOT / "task_monitor_state.json"
PID_FILE = AGY_ROOT / "task_monitor.pid"

WIN32_MUTEX_NAME = "Local\\AntigravityTaskMonitorMutex"
WIN32_IPC_CLASS = "AntigravityTaskMonitorHiddenWnd"
WM_USER = 0x0400
WM_TM_TOGGLE = WM_USER + 31
WM_TM_SHOW = WM_USER + 32
WM_TM_QUIT = WM_USER + 33
WM_TM_HIDE = WM_USER + 34

POLL_INTERVAL_SEC = 1.5
COMPLETION_DEBOUNCE_TICKS = 2
RECENT_DONE_STARTUP_WINDOW_SEC = 30 * 60
SIDE_Q_ACTIVE_SCAN_WINDOW_SEC = 2 * 3600
SIDE_Q_THINKING_TIMEOUT_SEC = 10 * 60
BACKGROUND_STALE_WINDOW_SEC = 48 * 3600
MAX_DONE_ITEMS = 12
TOAST_DURATION_MS = 2000

# CortexStepStatus values observed in live Antigravity SQLite DBs:
#   1 = PENDING, 2 = RUNNING, 8 = GENERATING (Thinking/Working/streaming)
#   3 = DONE, 4 = WAITING_FOR_USER, 5 = CLEARED (compacted), 6 = ERROR, 7 = CANCELLED
_TERMINAL_OR_STATIC_STEP_STATUSES = frozenset({0, 3, 4, 5, 6, 7})

_SQ_TITLE_RE = re.compile(
    r'side_question_titles\s*:\s*\{\s*key\s*:\s*"([0-9a-f\-]{36})"\s+value\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}',
    re.I,
)
_LAST_VIEW_TIME_RE = re.compile(
    r'last_user_view_time\s*:\s*\{\s*seconds\s*:\s*(\d+)(?:\s+nanos\s*:\s*(\d+))?\s*\}',
    re.I,
)


# ---------------------------------------------------------------------------
# 2. Live Read-Only Task & Side-Question State Engine
# ---------------------------------------------------------------------------
@dataclass
class TaskItem:
    conversation_id: str
    title: str
    state: str  # "running" | "background" | "done"
    project_name: str = ""
    step_count: int = 0
    sub_running_count: int = 0
    sub_names: list[str] = field(default_factory=list)
    last_modified_ts: float = 0.0
    completed_ts: float = 0.0
    is_unread: bool = False
    is_side_question: bool = False
    parent_conversation_id: str = ""
    jump_title: str = ""
    parent_title: str = ""
    surface: str = "app"

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "title": self.title,
            "state": self.state,
            "project_name": self.project_name,
            "step_count": self.step_count,
            "sub_running_count": self.sub_running_count,
            "sub_names": list(self.sub_names),
            "last_modified_ts": self.last_modified_ts,
            "completed_ts": self.completed_ts,
            "is_unread": self.is_unread,
            "is_side_question": self.is_side_question,
            "parent_title": self.parent_title,
            "surface": self.surface,
        }


@dataclass
class TaskSnapshot:
    running: list[TaskItem] = field(default_factory=list)
    background: list[TaskItem] = field(default_factory=list)
    done: list[TaskItem] = field(default_factory=list)
    newly_completed: list[TaskItem] = field(default_factory=list)
    unread_done_count: int = 0
    ts: float = 0.0
    db_available: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.ts,
            "db_available": self.db_available,
            "counts": {
                "running": len(self.running),
                "background": len(self.background),
                "done": len(self.done),
                "unread_done": self.unread_done_count,
            },
            "running": [x.to_dict() for x in self.running],
            "background": [x.to_dict() for x in self.background],
            "done": [x.to_dict() for x in self.done],
            "newly_completed": [x.to_dict() for x in self.newly_completed],
        }


def _parse_iso_timestamp(val: Any) -> float:
    if not val:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return 0.0
    try:
        s_norm = s.replace(" ", "T")
        if s_norm.endswith("Z"):
            s_norm = s_norm[:-1] + "+00:00"
        if "." in s_norm:
            dot_idx = s_norm.index(".")
            tz_idx = len(s_norm)
            for ch in ("+", "-"):
                idx = s_norm.find(ch, dot_idx)
                if idx != -1 and idx < tz_idx:
                    tz_idx = idx
            frac = s_norm[dot_idx + 1 : tz_idx]
            if len(frac) > 6:
                s_norm = s_norm[: dot_idx + 1] + frac[:6] + s_norm[tz_idx:]
        dt = datetime.fromisoformat(s_norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def format_relative_time(ts: float, now: float | None = None) -> str:
    if ts <= 0:
        return ""
    cur = now if now is not None else time.time()
    diff = max(0.0, cur - ts)
    if diff < 15:
        return "刚刚"
    if diff < 60:
        return f"{int(diff)}秒前"
    if diff < 3600:
        return f"{int(diff // 60)}分钟前"
    if diff < 86400:
        return f"{int(diff // 3600)}小时前"
    return f"{int(diff // 86400)}天前"


def format_clock_time(ts: float) -> str:
    if ts <= 0:
        return ""
    try:
        return time.strftime("%H:%M", time.localtime(ts))
    except Exception:
        return ""


def _iter_pb_top_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    """Minimal zero-dependency Protobuf wire-format top-level field reader."""
    if not buf:
        return []
    pos, end = 0, len(buf)
    fields: list[tuple[int, int, int | bytes]] = []
    try:
        while pos < end:
            tag = 0
            shift = 0
            while True:
                if pos >= end or shift > 35:
                    return fields
                b = buf[pos]
                pos += 1
                tag |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fnum, wtype = tag >> 3, tag & 0x07
            if fnum <= 0:
                return fields
            if wtype == 0:
                val = 0
                shift = 0
                while True:
                    if pos >= end or shift > 63:
                        return fields
                    b = buf[pos]
                    pos += 1
                    val |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                fields.append((fnum, 0, val))
            elif wtype == 1:
                if pos + 8 > end:
                    return fields
                fields.append((fnum, 1, buf[pos : pos + 8]))
                pos += 8
            elif wtype == 2:
                ln = 0
                shift = 0
                while True:
                    if pos >= end or shift > 35:
                        return fields
                    b = buf[pos]
                    pos += 1
                    ln |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                if ln < 0 or pos + ln > end:
                    return fields
                fields.append((fnum, 2, buf[pos : pos + ln]))
                pos += ln
            elif wtype == 5:
                if pos + 4 > end:
                    return fields
                fields.append((fnum, 5, buf[pos : pos + 4]))
                pos += 4
            else:
                return fields
    except Exception:
        return fields
    return fields


def _is_active_step_status(status: int) -> bool:
    """
    Returns True for any in-progress step status:
    1 (PENDING), 2 (RUNNING), 8 (GENERATING / Thinking / Working), or any future non-terminal enum.
    """
    return status not in _TERMINAL_OR_STATIC_STEP_STATUSES


def _pb_step15_inspect(payload: bytes | None) -> tuple[bool, bool, bool]:
    """
    Inspect Antigravity `steps.step_payload` for `step_type == 15` (PLANNER_RESPONSE).
    Returns `(has_tool_calls, has_response_text, has_final_meta)`:
    - `field 20` is the PlannerResponse message:
      - `subfield 7`: pending `tool_calls` (mid-turn tool invocation, NOT final reply)
      - `subfield 1` / `8`: assistant response text (must be non-empty for a true final reply;
        thought-only / interrupted frames only have subfield `3` and must NOT trigger completion)
      - `subfield 14`: finalization / rendered output metadata
    """
    if not payload:
        return False, False, False
    has_tool_calls = False
    has_response_text = False
    has_final_meta = False
    for fnum, wtype, val in _iter_pb_top_fields(payload):
        if fnum == 20 and wtype == 2 and isinstance(val, bytes):
            for sfnum, swtype, sval in _iter_pb_top_fields(val):
                if sfnum == 7 and swtype == 2:
                    has_tool_calls = True
                elif sfnum in (1, 8) and swtype == 2 and isinstance(sval, bytes):
                    if sval.strip():
                        has_response_text = True
                elif sfnum == 14 and swtype == 2:
                    has_final_meta = True
    return has_tool_calls, has_response_text, has_final_meta


def _pb_step15_has_tool_calls(payload: bytes | None) -> bool:
    """Compatibility helper: True when `step_type == 15` carries pending tool calls (field 20.7)."""
    has_tc, _has_resp, _has_fin = _pb_step15_inspect(payload)
    return has_tc


def _pb_step_created_ts(payload: bytes | None) -> float:
    """Extract step creation epoch seconds from `step_payload` field 5 (metadata) -> 1 (created_at) -> 1 (seconds)."""
    if not payload:
        return 0.0
    for fnum, wtype, val in _iter_pb_top_fields(payload):
        if fnum == 5 and wtype == 2 and isinstance(val, bytes):
            for mfn, mwt, mv in _iter_pb_top_fields(val):
                if mfn == 1 and mwt == 2 and isinstance(mv, bytes):
                    sec = 0
                    nanos = 0
                    for tfn, twt, tv in _iter_pb_top_fields(mv):
                        if tfn == 1 and twt == 0 and isinstance(tv, int):
                            sec = tv
                        elif tfn == 2 and twt == 0 and isinstance(tv, int):
                            nanos = tv
                    if sec > 0:
                        return float(sec) + (float(nanos) / 1e9)
    return 0.0


def _decode_pbtxt_str(raw: str) -> str:
    try:
        # Handle protobuf text escaped UTF-8 octal or JSON-like escapes gracefully
        if "\\" not in raw:
            return raw
        out = bytearray()
        i = 0
        n = len(raw)
        while i < n:
            ch = raw[i]
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if nxt in "0123" and i + 3 < n and all(c in "01234567" for c in raw[i + 1 : i + 4]):
                    out.append(int(raw[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {'"': b'"', "\\": b"\\", "n": b"\n", "r": b"\r", "t": b"\t"}
                if nxt in esc_map:
                    out.extend(esc_map[nxt])
                    i += 2
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        return out.decode("utf-8", errors="ignore")
    except Exception:
        return raw


class TaskMonitorEngine:
    """
    Strictly read-only monitor over `conversation_summaries.db`, `conversation_parents`,
    `annotations/*.pbtxt`, and active Side Question DBs (`conversations/<sq_cid>.db`).
    """

    def __init__(
        self,
        agy_root: Path | None = None,
        projects_dir: Path | None = None,
        debounce_ticks: int = COMPLETION_DEBOUNCE_TICKS,
    ) -> None:
        self.agy_root = agy_root or AGY_ROOT
        self.db_path = self.agy_root / "conversation_summaries.db"
        self.conv_dir = self.agy_root / "conversations"
        self.ann_dir = self.agy_root / "annotations"
        self.projects_dir = projects_dir or PROJECTS_DIR
        self.debounce_ticks = max(0, int(debounce_ticks))

        self._initialized = False
        self._last_db_sig: tuple[int, int, int, int] | None = None
        self._projects_cache: dict[str, str] = {}
        self._projects_cache_ts: float = 0.0

        # Side Question, conversation step-DB, and annotation view-time caches (mtime-keyed, zero wasted I/O)
        self._sq_parents_cache: list[tuple[str, str]] = []  # [(sq_cid, parent_cid), ...]
        # cid -> (mtime_ns, view_ts, {sq_cid: title})
        self._ann_cache: dict[str, tuple[int, float, dict[str, str]]] = {}
        # cid -> (db_mt, db_sz, wal_mt, wal_sz)
        self._conv_db_sig_cache: dict[str, tuple[int, int, int, int]] = {}
        # cid -> (raw_state, step_cnt, terminal_idx, fresh_ts)
        # raw_state in ("active", "mid_turn", "completed", "waiting", "aborted", "idle")
        self._conv_state_cache: dict[str, tuple[str, int, int, float]] = {}

        # Active tracking, duplicate-alert guard, and in-app read sync state
        self._active_meta: dict[str, TaskItem] = {}
        self._active_start_view_ts: dict[str, float] = {}
        self._pending_done_ticks: dict[str, int] = {}
        self._pending_done_first_ts: dict[str, float] = {}
        self._last_notified_terminal_idx: dict[str, int] = {}
        self._done_items: dict[str, TaskItem] = {}
        # cid -> (baseline_view_ts_at_complete, finish_ts, parent_cid)
        self._done_view_meta: dict[str, tuple[float, float, str]] = {}
        self._last_snapshot: TaskSnapshot = TaskSnapshot(ts=time.time(), db_available=self.db_path.is_file())

    def _load_projects_map(self, now: float) -> dict[str, str]:
        if now - self._projects_cache_ts < 30.0 and self._projects_cache:
            return self._projects_cache
        pmap: dict[str, str] = {}
        if self.projects_dir.is_dir():
            for jf in self.projects_dir.glob("*.json"):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8", errors="ignore"))
                    if data.get("sidecar"):
                        continue
                    pid = str(data.get("id") or jf.stem).strip()
                    name = str(data.get("name") or "").strip()
                    if pid and name:
                        pmap[pid] = name
                except Exception:
                    continue
        self._projects_cache = pmap
        self._projects_cache_ts = now
        return pmap

    def _file_wal_sig(self, db_file: Path) -> tuple[int, int, int, int] | None:
        if not db_file.is_file():
            return None
        try:
            st_db = db_file.stat()
            wal = db_file.with_name(db_file.name + "-wal")
            if wal.is_file():
                st_w = wal.stat()
                return (st_db.st_mtime_ns, st_db.st_size, st_w.st_mtime_ns, st_w.st_size)
            return (st_db.st_mtime_ns, st_db.st_size, 0, 0)
        except OSError:
            return None

    def _read_annotation_meta(self, cid: str) -> tuple[float, dict[str, str]]:
        """Read & mtime-cache `last_user_view_time` and `side_question_titles` from `annotations/<cid>.pbtxt`."""
        if not cid:
            return 0.0, {}
        ann_file = self.ann_dir / f"{cid}.pbtxt"
        if not ann_file.is_file():
            return 0.0, {}
        try:
            mt = ann_file.stat().st_mtime_ns
        except OSError:
            return 0.0, {}
        cached = self._ann_cache.get(cid)
        if cached is not None and cached[0] == mt:
            return cached[1], cached[2]
        view_ts = 0.0
        tmap: dict[str, str] = {}
        try:
            txt = ann_file.read_text(encoding="utf-8", errors="ignore")
            vm = _LAST_VIEW_TIME_RE.search(txt)
            if vm:
                sec = int(vm.group(1))
                nanos = int(vm.group(2) or 0)
                view_ts = float(sec) + (float(nanos) / 1e9)
            for m in _SQ_TITLE_RE.finditer(txt):
                tmap[m.group(1)] = _decode_pbtxt_str(m.group(2)).strip()
        except Exception:
            pass
        self._ann_cache[cid] = (mt, view_ts, tmap)
        return view_ts, tmap

    def _get_sq_title(self, parent_cid: str, sq_cid: str) -> str:
        _vt, tmap = self._read_annotation_meta(parent_cid)
        return tmap.get(sq_cid, "")

    def _get_effective_view_time(self, cid: str, parent_cid: str = "") -> float:
        """
        Return the latest in-app `last_user_view_time` for a conversation.
        Side Questions do not have standalone `.pbtxt` files; viewing them updates their parent's `.pbtxt`.
        """
        v_self, _ = self._read_annotation_meta(cid)
        if parent_cid:
            v_par, _ = self._read_annotation_meta(parent_cid)
            return max(v_self, v_par)
        return v_self

    def _sync_in_app_read_status(self) -> bool:
        """
        Auto-mark unread completed items as read when Antigravity updates `last_user_view_time`
        in `annotations/<cid>.pbtxt` (or parent's `.pbtxt` for Side Questions).
        Returns True if any unread item was cleared.
        """
        if not self._done_items:
            return False
        cleared = False
        for cid in list(self._done_items.keys()):
            item = self._done_items.get(cid)
            if item is None:
                continue
            baseline_vt, finish_ts, par_cid = self._done_view_meta.get(
                cid, (0.0, item.completed_ts or item.last_modified_ts, item.parent_conversation_id)
            )
            cur_vt = self._get_effective_view_time(cid, par_cid)
            if cur_vt <= 0.0:
                continue
            # Clear when Antigravity recorded a fresh view timestamp after completion
            if (cur_vt > baseline_vt + 0.05) and (cur_vt >= finish_ts - 2.0):
                self._done_items.pop(cid, None)
                self._done_view_meta.pop(cid, None)
                cleared = True
        if cleared:
            self._recompute_unread_on_last()
        return cleared

    def _probe_conv_db(self, cid: str, cur_ts: float) -> tuple[str, int, int, float]:
        """
        Strictly read-only probe of `conversations/<cid>.db` to classify true turn state.
        Returns `(turn_state, step_count, terminal_step_idx, effective_ts)` where `turn_state` is:
        - `"missing"`: DB file not present on disk
        - `"running"`: step status in (1=PENDING, 2=RUNNING, 8=GENERATING/Thinking/Working, ...)
                       OR fresh mid-turn step (tool call / user prompt / thought-only / tool_calls in 20.7)
        - `"completed"`: latest step is terminal `step_type == 15, status == 3` with real response text
                         and NO pending `tool_calls` (field 20.7); `terminal_step_idx` is its `idx`
        - `"waiting"`: latest step has `status == 4` (waiting for user tool approval)
        - `"aborted"`: latest step has `status in (6, 7)` (error or cancelled)
        - `"idle"`: empty, cleared (`status == 5`), or stale unfinished historical step
        """
        conv_db = self.conv_dir / f"{cid}.db"
        sig = self._file_wal_sig(conv_db)
        if sig is None:
            return "missing", 0, -1, 0.0
        file_mtime = max(sig[0], sig[2]) / 1e9
        prev_sig = self._conv_db_sig_cache.get(cid)
        if prev_sig == sig and cid in self._conv_state_cache:
            raw_state, step_cnt, term_idx, fresh_ts = self._conv_state_cache[cid]
            if raw_state == "active":
                return "running", step_cnt, term_idx, fresh_ts
            if raw_state == "mid_turn":
                st = "running" if (cur_ts - fresh_ts) <= SIDE_Q_THINKING_TIMEOUT_SEC else "idle"
                return st, step_cnt, term_idx, fresh_ts
            return raw_state, step_cnt, term_idx, fresh_ts

        raw_state = "idle"
        step_cnt = 0
        term_idx = -1
        fresh_ts = file_mtime
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{conv_db.as_posix()}?mode=ro", uri=True, timeout=1.0)
            rows = conn.execute(
                "SELECT idx, step_type, status, step_payload FROM steps ORDER BY idx DESC LIMIT 5"
            ).fetchall()
            if rows:
                last_idx, last_type, last_status, last_payload = rows[0]
                lidx = int(last_idx)
                ltype = int(last_type)
                lst = int(last_status)
                payload_bytes = last_payload if isinstance(last_payload, bytes) else None
                step_cnt = lidx + 1

                # Use real step creation timestamp when WAL is empty (prevents WAL-checkpoint false freshness!)
                step_ts = _pb_step_created_ts(payload_bytes)
                if sig[3] > 0:
                    fresh_ts = max(step_ts, file_mtime)
                elif step_ts > 0.0:
                    fresh_ts = step_ts
                else:
                    fresh_ts = file_mtime

                if _is_active_step_status(lst):
                    # Covers status=1 (PENDING), status=2 (RUNNING), status=8 (GENERATING / Thinking / Working)
                    raw_state = "active"
                elif lst in (6, 7):
                    raw_state = "aborted"
                elif lst == 4:
                    raw_state = "waiting"
                elif lst == 5:
                    raw_state = "idle"
                elif lst == 3:
                    if ltype == 15:
                        has_tc, has_resp, _has_fin = _pb_step15_inspect(payload_bytes)
                        if (not has_tc) and has_resp:
                            raw_state = "completed"
                            term_idx = lidx
                        else:
                            # step_type=15 with pending tool_calls (20.7) OR thought-only/interrupted frame
                            raw_state = "mid_turn"
                    else:
                        # Latest finished step is tool result (132), user input (14), continuation (17),
                        # compaction (23), or system message (101)
                        if any(_is_active_step_status(int(r[2])) for r in rows[1:]):
                            raw_state = "active"
                        else:
                            raw_state = "mid_turn"
        except Exception:
            if cid in self._conv_state_cache:
                raw_state, step_cnt, term_idx, fresh_ts = self._conv_state_cache[cid]
                if raw_state == "active":
                    return "running", step_cnt, term_idx, fresh_ts
                if raw_state == "mid_turn":
                    st = "running" if (cur_ts - fresh_ts) <= SIDE_Q_THINKING_TIMEOUT_SEC else "idle"
                    return st, step_cnt, term_idx, fresh_ts
                return raw_state, step_cnt, term_idx, fresh_ts
            return "idle", 0, -1, file_mtime
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        self._conv_db_sig_cache[cid] = sig
        self._conv_state_cache[cid] = (raw_state, step_cnt, term_idx, fresh_ts)
        if raw_state == "active":
            return "running", step_cnt, term_idx, fresh_ts
        if raw_state == "mid_turn":
            st = "running" if (cur_ts - fresh_ts) <= SIDE_Q_THINKING_TIMEOUT_SEC else "idle"
            return st, step_cnt, term_idx, fresh_ts
        return raw_state, step_cnt, term_idx, fresh_ts

    def _probe_side_question_db(self, sq_cid: str, cur_ts: float) -> tuple[bool, int, float]:
        """Compatibility wrapper around `_probe_conv_db` returning `(is_running, step_count, fresh_ts)`."""
        tstate, step_cnt, _term_idx, fresh_ts = self._probe_conv_db(sq_cid, cur_ts)
        return (tstate == "running"), step_cnt, fresh_ts

    def _has_side_question_changes(self, cur_ts: float) -> bool:
        """
        Fast stat()-only check if any recent/active Side Question DB/WAL or tracked active
        conversation DB/WAL changed or hit mid-turn timeout.
        """
        checked: set[str] = set()
        # 1. Always check all currently tracked active conversations (including main convs held running by step DB)
        for cid in self._active_meta:
            checked.add(cid)
            conv_db = self.conv_dir / f"{cid}.db"
            sig = self._file_wal_sig(conv_db)
            if sig is None:
                continue
            cached = self._conv_state_cache.get(cid)
            if cached and cached[0] == "mid_turn" and (cur_ts - cached[3]) > SIDE_Q_THINKING_TIMEOUT_SEC:
                return True
            if self._conv_db_sig_cache.get(cid) != sig:
                return True

        # 2. Check recent Side Question DBs
        for sq_cid, _parent_cid in self._sq_parents_cache:
            if sq_cid in checked:
                continue
            sq_db = self.conv_dir / f"{sq_cid}.db"
            sig = self._file_wal_sig(sq_db)
            if sig is None:
                continue
            mtime = max(sig[0], sig[2]) / 1e9
            if sig[3] == 0 and (cur_ts - mtime) > SIDE_Q_ACTIVE_SCAN_WINDOW_SEC:
                continue
            if self._conv_db_sig_cache.get(sq_cid) != sig:
                return True
        return False

    def mark_read(self, cid: str) -> None:
        # Completed list shows unread items only: remove immediately once read
        self._done_items.pop(cid, None)
        self._done_view_meta.pop(cid, None)
        self._recompute_unread_on_last()

    def mark_all_read(self) -> None:
        self._done_items.clear()
        self._done_view_meta.clear()
        self._recompute_unread_on_last()

    def _recompute_unread_on_last(self) -> None:
        done_sorted = sorted(
            (x for x in self._done_items.values() if x.is_unread),
            key=lambda x: x.completed_ts or x.last_modified_ts,
            reverse=True,
        )[:MAX_DONE_ITEMS]
        self._done_items = {x.conversation_id: x for x in done_sorted}
        self._last_snapshot.done = done_sorted
        self._last_snapshot.unread_done_count = len(done_sorted)

    def poll(self, *, force: bool = False, now: float | None = None) -> TaskSnapshot:
        cur_ts = now if now is not None else time.time()
        sig = self._file_wal_sig(self.db_path)
        if sig is None:
            self._last_snapshot = TaskSnapshot(ts=cur_ts, db_available=False)
            return self._last_snapshot

        summary_changed = (sig != self._last_db_sig)
        sq_changed = self._has_side_question_changes(cur_ts) if self._initialized else True

        # Short-circuit: zero SQLite I/O when neither summaries DB nor recent Side Question DBs changed
        if (
            not force
            and self._initialized
            and not summary_changed
            and not sq_changed
            and not self._pending_done_ticks
        ):
            # Still perform O(unread) stat-only in-app read sync so reading in Antigravity clears HUD within 1.5s
            self._sync_in_app_read_status()
            self._last_snapshot.ts = cur_ts
            self._last_snapshot.newly_completed = []
            return self._last_snapshot

        rows, sq_pairs = self._query_summaries_and_parents_readonly()
        if rows is None:
            self._last_snapshot.ts = cur_ts
            self._last_snapshot.newly_completed = []
            return self._last_snapshot

        self._last_db_sig = sig
        if sq_pairs is not None:
            self._sq_parents_cache = sq_pairs
        pmap = self._load_projects_map(cur_ts)

        by_cid: dict[str, dict[str, Any]] = {}
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            cid = str(r.get("conversation_id") or "")
            if not cid:
                continue
            by_cid[cid] = r
            parent_id = str(r.get("parent_conversation_id") or "").strip()
            if parent_id:
                children_by_parent.setdefault(parent_id, []).append(r)

        # Resolve missing parents (for Swarm/Subagents AND recent Side Questions)
        needed_parents = {pid for pid in children_by_parent if pid not in by_cid}
        for _sq_cid, pid in self._sq_parents_cache:
            if pid and pid not in by_cid:
                needed_parents.add(pid)
        if needed_parents:
            for r in self._query_specific_cids(list(needed_parents)):
                cid = str(r.get("conversation_id") or "")
                if cid:
                    by_cid[cid] = r

        running_items: list[TaskItem] = []
        background_items: list[TaskItem] = []
        current_active_map: dict[str, TaskItem] = {}
        idle_top_rows: list[tuple[dict[str, Any], float]] = []

        # 1. Main conversations + Swarm/Subagent aggregation
        for cid, r in by_cid.items():
            parent_id = str(r.get("parent_conversation_id") or "").strip()
            if parent_id:
                continue
            if int(r.get("killed") or 0) != 0:
                continue

            status = str(r.get("status") or "")
            not_fully_idle = int(r.get("not_fully_idle") or 0) != 0
            title = str(r.get("title") or "").strip() or f"未命名对话 ({cid[:8]})"
            proj_id = str(r.get("project_id") or "").strip()
            proj_name = pmap.get(proj_id, "")
            step_count = int(r.get("step_count") or 0)
            lm_ts = _parse_iso_timestamp(r.get("last_modified_time"))

            kids = children_by_parent.get(cid, [])
            active_kids: list[dict[str, Any]] = []
            for k in kids:
                if int(k.get("killed") or 0) != 0:
                    continue
                k_st = str(k.get("status") or "")
                k_nfi = int(k.get("not_fully_idle") or 0) != 0
                if k_st == "CASCADE_RUN_STATUS_RUNNING" or k_nfi:
                    active_kids.append(k)
                    k_lm = _parse_iso_timestamp(k.get("last_modified_time"))
                    if k_lm > lm_ts:
                        lm_ts = k_lm

            sub_names = [
                str(k.get("agent_name") or k.get("title") or k.get("conversation_id", "")[:6]).strip()
                for k in active_kids
            ]
            sub_cnt = len(active_kids)

            is_main_running = status == "CASCADE_RUN_STATUS_RUNNING"
            is_bg_active = (
                (not is_main_running)
                and (
                    sub_cnt > 0
                    or (not_fully_idle and (cur_ts - lm_ts) <= BACKGROUND_STALE_WINDOW_SEC)
                )
            )

            if is_main_running:
                item = TaskItem(
                    conversation_id=cid,
                    title=title,
                    state="running",
                    project_name=proj_name,
                    step_count=step_count,
                    sub_running_count=sub_cnt,
                    sub_names=sub_names,
                    last_modified_ts=lm_ts,
                    jump_title=title,
                )
                running_items.append(item)
                current_active_map[cid] = item
                self._done_items.pop(cid, None)
                self._done_view_meta.pop(cid, None)
                self._pending_done_ticks.pop(cid, None)
                self._pending_done_first_ts.pop(cid, None)
            elif is_bg_active:
                item = TaskItem(
                    conversation_id=cid,
                    title=title,
                    state="background",
                    project_name=proj_name,
                    step_count=step_count,
                    sub_running_count=sub_cnt,
                    sub_names=sub_names,
                    last_modified_ts=lm_ts,
                    jump_title=title,
                )
                background_items.append(item)
                current_active_map[cid] = item
                self._done_items.pop(cid, None)
                self._done_view_meta.pop(cid, None)
                self._pending_done_ticks.pop(cid, None)
                self._pending_done_first_ts.pop(cid, None)
            else:
                idle_top_rows.append((r, lm_ts))

        # 2. Side Questions (侧边聊天) real-time monitoring
        sq_parent_lookup = {sq_cid: pid for sq_cid, pid in self._sq_parents_cache}
        for sq_cid, par_cid in self._sq_parents_cache:
            sq_db = self.conv_dir / f"{sq_cid}.db"
            sq_sig = self._file_wal_sig(sq_db)
            if sq_sig is None:
                continue
            sq_mtime = max(sq_sig[0], sq_sig[2]) / 1e9
            is_prev_active = sq_cid in self._active_meta
            if not is_prev_active and sq_sig[3] == 0 and (cur_ts - sq_mtime) > SIDE_Q_ACTIVE_SCAN_WINDOW_SEC:
                continue

            is_sq_running, sq_steps, sq_mtime = self._probe_side_question_db(sq_cid, cur_ts)
            par_row = by_cid.get(par_cid) or {}
            par_title = str(par_row.get("title") or "").strip() or f"主对话 ({par_cid[:6]})"
            proj_name = pmap.get(str(par_row.get("project_id") or "").strip(), "")
            sq_raw_title = self._get_sq_title(par_cid, sq_cid)
            disp_title = f"侧边 · {sq_raw_title}" if sq_raw_title else f"侧边 · {par_title}"

            if is_sq_running:
                sq_item = TaskItem(
                    conversation_id=sq_cid,
                    title=disp_title,
                    state="running",
                    project_name=proj_name,
                    step_count=sq_steps,
                    last_modified_ts=sq_mtime,
                    is_side_question=True,
                    parent_conversation_id=par_cid,
                    jump_title=par_title,
                    parent_title=par_title,
                )
                running_items.append(sq_item)
                current_active_map[sq_cid] = sq_item
                self._done_items.pop(sq_cid, None)
                self._done_view_meta.pop(sq_cid, None)
                self._pending_done_ticks.pop(sq_cid, None)
                self._pending_done_first_ts.pop(sq_cid, None)

        running_items.sort(key=lambda x: x.last_modified_ts, reverse=True)
        background_items.sort(key=lambda x: x.last_modified_ts, reverse=True)

        newly_completed: list[TaskItem] = []

        if not self._initialized:
            # Startup baseline: completed section displays UNREAD live completions only
            self._active_meta = dict(current_active_map)
            for cid, item in current_active_map.items():
                par_cid = item.parent_conversation_id if item.is_side_question else ""
                self._active_start_view_ts[cid] = self._get_effective_view_time(cid, par_cid)
            self._initialized = True
        else:
            for prev_cid, prev_item in list(self._active_meta.items()):
                if prev_cid in current_active_map:
                    self._pending_done_ticks.pop(prev_cid, None)
                    self._pending_done_first_ts.pop(prev_cid, None)
                    continue

                # Validate existence before confirming completion
                if prev_item.is_side_question:
                    if not (self.conv_dir / f"{prev_cid}.db").is_file():
                        self._active_meta.pop(prev_cid, None)
                        self._active_start_view_ts.pop(prev_cid, None)
                        self._pending_done_ticks.pop(prev_cid, None)
                        self._pending_done_first_ts.pop(prev_cid, None)
                        continue
                    cur_row = None
                else:
                    cur_row = by_cid.get(prev_cid)
                    if cur_row is None:
                        extra = self._query_specific_cids([prev_cid])
                        cur_row = extra[0] if extra else None
                    if cur_row is None or int(cur_row.get("killed") or 0) != 0:
                        self._active_meta.pop(prev_cid, None)
                        self._active_start_view_ts.pop(prev_cid, None)
                        self._pending_done_ticks.pop(prev_cid, None)
                        self._pending_done_first_ts.pop(prev_cid, None)
                        continue

                # Cross-verify true turn completion in conversations/<cid>.db (blocks Thinking/Working/tool false alarms!)
                turn_state, db_steps, term_idx, db_ts = self._probe_conv_db(prev_cid, cur_ts)
                if turn_state == "running":
                    # Still actively generating (status=8) or mid-turn between tools/thinking -> keep running!
                    self._pending_done_ticks.pop(prev_cid, None)
                    self._pending_done_first_ts.pop(prev_cid, None)
                    prev_item.step_count = max(prev_item.step_count, db_steps)
                    if prev_item.state == "running":
                        running_items.append(prev_item)
                    else:
                        background_items.append(prev_item)
                    continue

                if turn_state in ("aborted", "waiting", "idle"):
                    # Cancelled, errored, waiting for permission, or timed out mid-turn -> never fire fake completion!
                    self._pending_done_ticks.pop(prev_cid, None)
                    self._pending_done_first_ts.pop(prev_cid, None)
                    self._active_meta.pop(prev_cid, None)
                    self._active_start_view_ts.pop(prev_cid, None)
                    continue

                # Duplicate-alert guard: the exact same terminal step index can NEVER notify twice
                if turn_state == "completed" and term_idx >= 0 and term_idx <= self._last_notified_terminal_idx.get(prev_cid, -1):
                    self._pending_done_ticks.pop(prev_cid, None)
                    self._pending_done_first_ts.pop(prev_cid, None)
                    self._active_meta.pop(prev_cid, None)
                    self._active_start_view_ts.pop(prev_cid, None)
                    continue

                ticks = self._pending_done_ticks.get(prev_cid, 0) + 1
                if prev_cid not in self._pending_done_first_ts:
                    self._pending_done_first_ts[prev_cid] = cur_ts
                if ticks <= self.debounce_ticks:
                    self._pending_done_ticks[prev_cid] = ticks
                    if prev_item.state == "running":
                        running_items.append(prev_item)
                    else:
                        background_items.append(prev_item)
                    continue

                self._pending_done_ticks.pop(prev_cid, None)
                first_done_ts = self._pending_done_first_ts.pop(prev_cid, cur_ts)
                self._active_meta.pop(prev_cid, None)
                start_view_ts = self._active_start_view_ts.pop(prev_cid, 0.0)
                if turn_state == "completed" and term_idx >= 0:
                    self._last_notified_terminal_idx[prev_cid] = term_idx

                if prev_item.is_side_question:
                    par_cid = prev_item.parent_conversation_id or sq_parent_lookup.get(prev_cid, "")
                    sq_raw = self._get_sq_title(par_cid, prev_cid) if par_cid else ""
                    fin_title = f"侧边 · {sq_raw}" if sq_raw else prev_item.title
                    # Use first_done_ts (actual completion observation time, NOT step creation time before Thinking!)
                    finish_ts = max(first_done_ts, db_ts) if db_ts <= cur_ts + 5.0 else first_done_ts
                    cur_view_ts = self._get_effective_view_time(prev_cid, par_cid)
                    if cur_view_ts > start_view_ts + 0.05 and cur_view_ts >= finish_ts - 0.5:
                        # Already viewed in Antigravity after completion -> skip unread badge & toast
                        continue
                    done_item = TaskItem(
                        conversation_id=prev_cid,
                        title=fin_title,
                        state="done",
                        project_name=prev_item.project_name,
                        step_count=max(prev_item.step_count, db_steps),
                        last_modified_ts=finish_ts,
                        completed_ts=cur_ts,
                        is_unread=True,
                        is_side_question=True,
                        parent_conversation_id=par_cid,
                        jump_title=prev_item.jump_title,
                        parent_title=prev_item.parent_title,
                    )
                    self._done_view_meta[prev_cid] = (cur_view_ts, finish_ts, par_cid)
                else:
                    assert cur_row is not None
                    lm_ts = _parse_iso_timestamp(cur_row.get("last_modified_time")) or cur_ts
                    finish_ts = max(first_done_ts, lm_ts)
                    cur_view_ts = self._get_effective_view_time(prev_cid, "")
                    if cur_view_ts > start_view_ts + 0.05 and cur_view_ts >= finish_ts - 0.5:
                        # Already viewed in Antigravity after completion -> skip unread badge & toast
                        continue
                    title = str(cur_row.get("title") or "").strip() or prev_item.title
                    proj_name = pmap.get(str(cur_row.get("project_id") or "").strip(), prev_item.project_name)
                    done_item = TaskItem(
                        conversation_id=prev_cid,
                        title=title,
                        state="done",
                        project_name=proj_name,
                        step_count=max(int(cur_row.get("step_count") or prev_item.step_count), db_steps),
                        last_modified_ts=finish_ts,
                        completed_ts=cur_ts,
                        is_unread=True,
                        jump_title=title,
                    )
                    self._done_view_meta[prev_cid] = (cur_view_ts, finish_ts, "")
                self._done_items[prev_cid] = done_item
                newly_completed.append(done_item)

            for cid, item in current_active_map.items():
                if cid not in self._active_meta:
                    par_cid = item.parent_conversation_id if item.is_side_question else ""
                    self._active_start_view_ts[cid] = self._get_effective_view_time(cid, par_cid)
                self._active_meta[cid] = item

            # Auto-sync read status for all existing unread completed items against annotations/*.pbtxt
            self._sync_in_app_read_status()

        done_sorted = sorted(
            (x for x in self._done_items.values() if x.is_unread),
            key=lambda x: x.completed_ts or x.last_modified_ts,
            reverse=True,
        )[:MAX_DONE_ITEMS]
        self._done_items = {x.conversation_id: x for x in done_sorted}
        for stale_cid in list(self._done_view_meta.keys()):
            if stale_cid not in self._done_items:
                self._done_view_meta.pop(stale_cid, None)

        unread_cnt = len(done_sorted)
        self._last_snapshot = TaskSnapshot(
            running=running_items,
            background=background_items,
            done=done_sorted,
            newly_completed=newly_completed,
            unread_done_count=unread_cnt,
            ts=cur_ts,
            db_available=True,
        )
        return self._last_snapshot

    def _query_summaries_and_parents_readonly(
        self,
    ) -> tuple[list[dict[str, Any]] | None, list[tuple[str, str]] | None]:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT conversation_id, title, step_count, last_modified_time,
                       status, project_id, agent_name, parent_conversation_id,
                       not_fully_idle, killed
                FROM conversation_summaries
                WHERE status != 'CASCADE_RUN_STATUS_IDLE'
                   OR not_fully_idle != 0
                   OR conversation_id IN (
                        SELECT conversation_id FROM conversation_summaries
                        ORDER BY last_modified_time DESC LIMIT 80
                   )
                ORDER BY last_modified_time DESC
                """
            ).fetchall()
            sq_pairs: list[tuple[str, str]] = []
            try:
                for pr in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall():
                    sq_pairs.append((str(pr[0]), str(pr[1])))
            except Exception:
                pass
            return [dict(r) for r in rows], sq_pairs
        except Exception:
            return None, None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _query_specific_cids(self, cids: list[str]) -> list[dict[str, Any]]:
        if not cids:
            return []
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in cids)
            rows = conn.execute(
                f"""
                SELECT conversation_id, title, step_count, last_modified_time,
                       status, project_id, agent_name, parent_conversation_id,
                       not_fully_idle, killed
                FROM conversation_summaries
                WHERE conversation_id IN ({placeholders})
                """,
                cids,
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# 3. Zero-Coordinate Conversation Jump Helper
# ---------------------------------------------------------------------------
def _find_branch_module():
    candidates = [
        Path.home() / "mcp-gui-workspace" / "antigravity-branch",
        Path(__file__).resolve().parent.parent / "branch_conversation",
    ]
    for d in candidates:
        if (d / "branch_conversation.py").is_file():
            ds = str(d)
            if ds not in sys.path:
                sys.path.insert(0, ds)
            try:
                import branch_conversation as bc  # type: ignore

                return bc
            except Exception:
                pass
    return None


def jump_to_conversation(title: str, cid: str) -> bool:
    query = (title or "").strip()
    if not query:
        return False
    bc = _find_branch_module()
    if bc is not None and hasattr(bc, "auto_open_in_antigravity"):
        try:
            return bool(bc.auto_open_in_antigravity(query, surface="app", new_cid=cid))
        except Exception:
            pass
    return _standalone_jump_ctrl_k(query)


def _standalone_jump_ctrl_k(query: str) -> bool:
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "Antigravity" to activate'],
                capture_output=True, timeout=2.5, check=False,
            )
            prev_clip: bytes | None = None
            if shutil.which("pbpaste"):
                out = subprocess.run(["pbpaste"], capture_output=True, timeout=2.0, check=False)
                if out.returncode == 0:
                    prev_clip = out.stdout
            try:
                if shutil.which("pbcopy"):
                    subprocess.run(["pbcopy"], input=query.encode("utf-8"), timeout=2.0, check=False)
                nav = subprocess.run(
                    [
                        "osascript",
                        "-e", "delay 0.22",
                        "-e", 'tell application "System Events" to keystroke "k" using command down',
                        "-e", "delay 0.28",
                        "-e", 'tell application "System Events" to keystroke "a" using command down',
                        "-e", "delay 0.05",
                        "-e", 'tell application "System Events" to keystroke "v" using command down',
                        "-e", "delay 0.55",
                        "-e", 'tell application "System Events" to key code 36',
                    ],
                    capture_output=True, timeout=5.5, check=False,
                )
                return nav.returncode == 0
            finally:
                if prev_clip is not None and shutil.which("pbcopy"):
                    subprocess.run(["pbcopy"], input=prev_clip, timeout=2.0, check=False)
        except Exception:
            return False

    if sys.platform.startswith("linux"):
        if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
            return False
        try:
            out = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--class", "antigravity"],
                capture_output=True, text=True, timeout=2.5, check=False,
            )
            wids = [w.strip() for w in (out.stdout or "").splitlines() if w.strip().isdigit()]
            if not wids:
                return False
            subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], capture_output=True, timeout=3, check=False)
            time.sleep(0.18)
            subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+k"], check=True, timeout=3)
            time.sleep(0.28)
            subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a"], check=True, timeout=3)
            time.sleep(0.04)
            clip_tool = "xclip" if shutil.which("xclip") else ("xsel" if shutil.which("xsel") else None)
            prev_clip = None
            try:
                if clip_tool == "xclip":
                    r = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2, check=False)
                    if r.returncode == 0:
                        prev_clip = r.stdout
                    subprocess.run(["xclip", "-selection", "clipboard", "-i"], input=query.encode("utf-8"), check=True, timeout=2)
                    subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], check=True, timeout=3)
                elif clip_tool == "xsel":
                    r = subprocess.run(["xsel", "--clipboard", "--output"], capture_output=True, timeout=2, check=False)
                    if r.returncode == 0:
                        prev_clip = r.stdout
                    subprocess.run(["xsel", "--clipboard", "--input"], input=query.encode("utf-8"), check=True, timeout=2)
                    subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], check=True, timeout=3)
                else:
                    subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "10", query], check=True, timeout=4)
                time.sleep(0.55)
                subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], check=True, timeout=3)
                return True
            finally:
                if prev_clip is not None:
                    if clip_tool == "xclip":
                        subprocess.run(["xclip", "-selection", "clipboard", "-i"], input=prev_clip, check=False, timeout=2)
                    elif clip_tool == "xsel":
                        subprocess.run(["xsel", "--clipboard", "--input"], input=prev_clip, check=False, timeout=2)
        except Exception:
            return False

    if sys.platform != "win32":
        return False

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t)
    user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_ssize_t]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    vis: list[int] = []
    hid: list[int] = []

    def _cb(h: int, _: int) -> bool:
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(h, cls, 64)
        if cls.value != "Chrome_WidgetWin_1":
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        hp = kernel32.OpenProcess(0x1000, False, pid.value)
        if hp:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(sz)):
                    if buf.value.lower().endswith("\\antigravity.exe"):
                        rc = wintypes.RECT()
                        user32.GetWindowRect(h, ctypes.byref(rc))
                        if (rc.right - rc.left) >= 320 and (rc.bottom - rc.top) >= 200:
                            if user32.IsWindowVisible(h):
                                vis.append(int(h))
                            else:
                                hid.append(int(h))
            finally:
                kernel32.CloseHandle(hp)
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not vis and hid:
        user32.ShowWindow(hid[0], 5)
        time.sleep(0.22)
        vis.append(hid[0])
    if not vis:
        return False

    hwnd = vis[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)
        time.sleep(0.22)
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 0x0002, 0)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.18)
    if user32.GetForegroundWindow() != hwnd:
        return False

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    def _vk(vk: int, up: bool = False) -> INPUT:
        e = INPUT(type=1)
        e.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0x0002 if up else 0, time=0, dwExtraInfo=0)
        return e

    def _chord(m: int, k: int) -> None:
        arr = (INPUT * 4)(_vk(m, False), _vk(k, False), _vk(k, True), _vk(m, True))
        user32.SendInput(4, arr, ctypes.sizeof(INPUT))

    _chord(0x11, 0x4B)  # Ctrl+K
    time.sleep(0.28)
    _chord(0x11, 0x41)  # Ctrl+A
    time.sleep(0.04)
    inps: list[INPUT] = []
    for ch in query:
        c = ord(ch)
        d = INPUT(type=1)
        d.u.ki = KEYBDINPUT(wVk=0, wScan=c, dwFlags=0x0004, time=0, dwExtraInfo=0)
        u = INPUT(type=1)
        u.u.ki = KEYBDINPUT(wVk=0, wScan=c, dwFlags=0x0004 | 0x0002, time=0, dwExtraInfo=0)
        inps.extend([d, u])
    if inps:
        user32.SendInput(len(inps), (INPUT * len(inps))(*inps), ctypes.sizeof(INPUT))
    time.sleep(0.58)
    user32.SendInput(2, (INPUT * 2)(_vk(0x0D, False), _vk(0x0D, True)), ctypes.sizeof(INPUT))
    return True


# ---------------------------------------------------------------------------
# 4. Persistent State
# ---------------------------------------------------------------------------
def load_ui_state() -> dict[str, Any]:
    if STATE_FILE.is_file():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_ui_state(state: dict[str, Any]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 5. Native Zero-Taskbar Floating Styling & Single-Instance IPC
# ---------------------------------------------------------------------------
def _attach_win32_default_desktop() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        u32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        u32.OpenDesktopW.restype = wintypes.HANDLE
        u32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        u32.SetThreadDesktop.restype = wintypes.BOOL
        hd = u32.OpenDesktopW("Default", 0, False, 0x01FF)
        if hd:
            u32.SetThreadDesktop(hd)
    except Exception:
        pass


def _enable_win32_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _prepare_hidden_toolwindow(win: Any, *, rounded: bool = True, no_activate: bool = True) -> int:
    """
    Configure a WITHDRAWN Tk Toplevel as a true zero-taskbar, non-activating,
    Win11-rounded topmost tool window BEFORE it is ever shown on screen.
    """
    win.overrideredirect(True)
    win.attributes("-topmost", True)
    if sys.platform == "win32":
        try:
            win.attributes("-toolwindow", True)
        except Exception:
            pass
        try:
            import ctypes
            from ctypes import wintypes

            win.update_idletasks()
            u32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi
            u32.GetParent.argtypes = [wintypes.HWND]
            u32.GetParent.restype = wintypes.HWND
            u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            u32.GetAncestor.restype = wintypes.HWND
            u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.GetWindowLongW.restype = ctypes.c_long
            u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u32.SetWindowLongW.restype = ctypes.c_long
            u32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]

            raw_id = int(win.winfo_id())
            root_id = int(u32.GetAncestor(raw_id, 2) or 0)  # GA_ROOT = 2
            parent_id = int(u32.GetParent(raw_id) or 0)
            hwnds = {h for h in (raw_id, root_id, parent_id) if h}
            primary_hwnd = root_id or parent_id or raw_id

            GWL_EXSTYLE = -20
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_TOPMOST = 0x00000008
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_APPWINDOW = 0x00040000

            for h in hwnds:
                ex = u32.GetWindowLongW(h, GWL_EXSTYLE)
                ex = (ex | WS_EX_TOOLWINDOW | WS_EX_TOPMOST) & (~WS_EX_APPWINDOW)
                if no_activate:
                    ex |= WS_EX_NOACTIVATE
                else:
                    ex &= ~WS_EX_NOACTIVATE
                u32.SetWindowLongW(h, GWL_EXSTYLE, ex)
                if rounded:
                    pref = ctypes.c_int(2)  # DWMWCP_ROUND
                    dwmapi.DwmSetWindowAttribute(
                        wintypes.HWND(h), wintypes.DWORD(33), ctypes.byref(pref), ctypes.sizeof(pref)
                    )
                u32.SetWindowPos(
                    h, wintypes.HWND(-1), 0, 0, 0, 0,
                    0x0002 | 0x0001 | 0x0010 | 0x0020,  # NOMOVE|NOSIZE|NOACTIVATE|FRAMECHANGED
                )
            return primary_hwnd
        except Exception:
            return 0
    elif sys.platform == "darwin":
        try:
            win.tk.call("::tk::unsupported::MacWindowStyle", "style", win._w, "floating", "noActivates")
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            win.wm_attributes("-type", "utility")
        except Exception:
            pass
    return 0


def _reveal_window_smooth(win: Any, *, no_activate: bool = True) -> None:
    """Reveal a pre-configured hidden floating window with zero white flash and zero taskbar flash."""
    win.deiconify()
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            u32.GetAncestor.restype = wintypes.HWND
            u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.GetWindowLongW.restype = ctypes.c_long
            u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u32.SetWindowLongW.restype = ctypes.c_long
            u32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
            h = int(u32.GetAncestor(int(win.winfo_id()), 2) or win.winfo_id())
            # Re-assert WS_EX_TOOLWINDOW & WS_EX_NOACTIVATE after Tk's deiconify remap
            ex = u32.GetWindowLongW(h, -20)
            ex = (ex | 0x00000080 | 0x00000008) & (~0x00040000)
            if no_activate:
                ex |= 0x08000000
            else:
                ex &= ~0x08000000
            u32.SetWindowLongW(h, -20, ex)
            flags = 0x0002 | 0x0001 | 0x0020 | 0x0040 | (0x0010 if no_activate else 0)
            u32.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, flags)
        except Exception:
            pass


def _send_ipc_command(cmd: str) -> bool:
    if sys.platform == "win32":
        _attach_win32_default_desktop()
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            u32.FindWindowW.restype = wintypes.HWND
            u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
            u32.PostMessageW.restype = wintypes.BOOL
            hwnd = u32.FindWindowW(WIN32_IPC_CLASS, None)
            if not hwnd:
                return False
            msg_map = {
                "toggle": WM_TM_TOGGLE,
                "show": WM_TM_SHOW,
                "hide": WM_TM_HIDE,
                "quit": WM_TM_QUIT,
            }
            return bool(u32.PostMessageW(hwnd, msg_map.get(cmd, WM_TM_TOGGLE), 0, 0))
        except Exception:
            return False

    if not PID_FILE.is_file():
        return False
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
        if cmd == "quit":
            os.kill(pid, signal.SIGTERM)
        elif hasattr(signal, "SIGUSR1"):
            os.kill(pid, signal.SIGUSR1)
        return True
    except Exception:
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _start_win32_ipc_listener(on_command: Any) -> Any:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    state_holder: dict[str, Any] = {"hwnd": None}

    def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_TM_TOGGLE:
            on_command("toggle")
            return 0
        if msg == WM_TM_SHOW:
            on_command("show")
            return 0
        if msg == WM_TM_HIDE:
            on_command("hide")
            return 0
        if msg in (WM_TM_QUIT, 0x0010):
            on_command("quit")
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wnd_proc_ref = WNDPROCTYPE(_wnd_proc)
    state_holder["proc_ref"] = wnd_proc_ref

    def _loop() -> None:
        _attach_win32_default_desktop()
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = wnd_proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = WIN32_IPC_CLASS
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(
            0, WIN32_IPC_CLASS, WIN32_IPC_CLASS, 0,
            0, 0, 0, 0, None, None, hinst, None,
        )
        state_holder["hwnd"] = hwnd
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    th = threading.Thread(target=_loop, daemon=True, name="TaskMonitorIPC")
    th.start()
    return state_holder


# ---------------------------------------------------------------------------
# 6. Zero-Taskbar, Zero-Flicker Floating Pill + Expandable Card + 2s Toast
# ---------------------------------------------------------------------------
THEMES = {
    "dark": {
        "bg": "#141923",
        "card_bg": "#111620",
        "surface": "#1A2230",
        "surface_hover": "#222D40",
        "border": "#2A3548",
        "border_unread": "#10B981",
        "divider": "#1F2937",
        "text": "#F3F4F6",
        "text_sec": "#9CA3AF",
        "text_muted": "#6B7280",
        "running": "#38BDF8",
        "running_soft": "#0C2A3B",
        "bg_task": "#F59E0B",
        "bg_task_soft": "#33250B",
        "done": "#10B981",
        "done_soft": "#0B2E24",
        "done_read": "#6B7280",
        "toast_bg": "#0F1E1A",
        "toast_border": "#10B981",
        "pill_idle_dot": "#4B5563",
    },
    "light": {
        "bg": "#FFFFFF",
        "card_bg": "#FFFFFF",
        "surface": "#F8FAFC",
        "surface_hover": "#EFF6FF",
        "border": "#CBD5E1",
        "border_unread": "#10B981",
        "divider": "#E2E8F0",
        "text": "#0F172A",
        "text_sec": "#475569",
        "text_muted": "#94A3B8",
        "running": "#0284C7",
        "running_soft": "#E0F2FE",
        "bg_task": "#D97706",
        "bg_task_soft": "#FEF3C7",
        "done": "#059669",
        "done_soft": "#D1FAE5",
        "done_read": "#94A3B8",
        "toast_bg": "#ECFDF5",
        "toast_border": "#10B981",
        "pill_idle_dot": "#94A3B8",
    },
}


def _truncate_text(text: str, max_chars: int) -> str:
    s = (text or "").strip().replace("\n", " ")
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + "…"


class FloatingTaskMonitorApp:
    """Zero-taskbar, zero-flicker compact floating pill + click-toggle card + silent 2s toast."""

    def __init__(self, agy_root: Path | None = None, *, start_hidden: bool = False) -> None:
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk = tk
        self.tkfont = tkfont
        self.engine = TaskMonitorEngine(agy_root=agy_root)
        self.ui_state = load_ui_state()
        self.theme_name = self.ui_state.get("theme", "dark")
        if self.theme_name not in THEMES:
            self.theme_name = "dark"
        self.opacity_preset = self.ui_state.get("opacity", "low")
        if self.opacity_preset not in ("low", "medium", "high"):
            self.opacity_preset = "low"

        # Keep Tk root permanently hidden so NOTHING ever creates a Taskbar button!
        self.root = tk.Tk()
        self.root.withdraw()
        if sys.platform == "win32":
            try:
                self.root.attributes("-toolwindow", True)
            except Exception:
                pass

        try:
            dpi = float(self.root.winfo_fpixels("1i"))
            self.scale = max(1.0, min(2.25, dpi / 96.0))
        except Exception:
            self.scale = 1.0

        self._init_fonts()

        self.snapshot: TaskSnapshot = self.engine.poll(force=True)
        self.is_hidden = start_hidden
        self.is_expanded = False
        self.is_hovering = False
        self._rebuilding_card = False
        self._was_expanded_on_press = False
        self._last_pill_sig: Any = None
        self._last_card_sig: Any = None
        self._last_pill_alpha: float | None = None
        self._last_card_alpha: float | None = None
        self._last_card_geom: tuple[int, int, int, int] | None = None
        self._last_card_layout_sig: Any = None
        self._card_chrome_theme: str | None = None
        self._card_widgets: dict[str, Any] = {}
        self._card_row_refs: dict[tuple[str, str], dict[str, Any]] = {}
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._did_drag = False
        self._pill_w = 0
        self._pill_h = self._s(24)

        # Build Pill as a hidden Toplevel first -> apply WS_EX_TOOLWINDOW -> then reveal!
        self.pill_win = tk.Toplevel(self.root)
        self.pill_win.withdraw()
        self.pill_win.title("Antigravity Task Monitor")

        self.card_win: tk.Toplevel | None = None
        self.toast_win: tk.Toplevel | None = None
        self._toast_after_id: str | None = None
        self._toast_hovering = False
        self._toast_queue: list[TaskItem] = []
        self._current_toast_cid: str = ""

        self._build_pill()
        self._position_pill_initial()
        _prepare_hidden_toolwindow(self.pill_win, rounded=True, no_activate=True)
        self._render_pill(force=True)
        self._update_pill_alpha()

        if not self.is_hidden:
            _reveal_window_smooth(self.pill_win, no_activate=True)

        # Win32 IPC / POSIX signal handlers
        self._ipc_holder = None
        if sys.platform == "win32":
            self._ipc_holder = _start_win32_ipc_listener(self._schedule_ipc_cmd)
        else:
            try:
                PID_FILE.parent.mkdir(parents=True, exist_ok=True)
                PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
            except Exception:
                pass
            if hasattr(signal, "SIGUSR1"):
                signal.signal(signal.SIGUSR1, lambda *_: self._schedule_ipc_cmd("toggle"))
            signal.signal(signal.SIGTERM, lambda *_: self._schedule_ipc_cmd("quit"))

        self._last_card_sig = self._snapshot_card_sig(self.snapshot)
        # Single calm polling loop (no 650ms pulse repaint -> literally 0 flicker!)
        self.root.after(int(POLL_INTERVAL_SEC * 1000), self._poll_tick)

    def _s(self, px: float) -> int:
        return max(1, int(round(px * self.scale)))

    @property
    def c(self) -> dict[str, str]:
        return THEMES[self.theme_name]

    def _init_fonts(self) -> None:
        if sys.platform == "win32":
            fam = "Microsoft YaHei UI"
        elif sys.platform == "darwin":
            fam = "PingFang SC"
        else:
            fam = "Noto Sans CJK SC"
        self.f_pill = self.tkfont.Font(family=fam, size=-self._s(11.0), weight="bold")
        self.f_pill_sm = self.tkfont.Font(family=fam, size=-self._s(10.0), weight="bold")
        self.f_hdr = self.tkfont.Font(family=fam, size=-self._s(12.0), weight="bold")
        self.f_sec = self.tkfont.Font(family=fam, size=-self._s(10.5), weight="bold")
        self.f_title = self.tkfont.Font(family=fam, size=-self._s(11.5), weight="bold")
        self.f_sub = self.tkfont.Font(family=fam, size=-self._s(10.0))
        self.f_toast_title = self.tkfont.Font(family=fam, size=-self._s(11.5), weight="bold")
        self.f_toast_sub = self.tkfont.Font(family=fam, size=-self._s(10.0))

    def _build_pill(self) -> None:
        tk = self.tk
        self.pill_win.configure(bg=self.c["bg"])
        self.pill_canvas = tk.Canvas(
            self.pill_win,
            highlightthickness=0,
            bd=0,
            bg=self.c["bg"],
            cursor="hand2",
        )
        self.pill_canvas.pack(fill="both", expand=True)

        self.pill_canvas.bind("<ButtonPress-1>", self._on_pill_press)
        self.pill_canvas.bind("<B1-Motion>", self._on_pill_drag)
        self.pill_canvas.bind("<ButtonRelease-1>", self._on_pill_release)
        self.pill_canvas.bind("<Button-3>", self._on_pill_right_click)
        if sys.platform == "darwin":
            self.pill_canvas.bind("<Button-2>", self._on_pill_right_click)
        self.pill_canvas.bind("<Enter>", self._on_pill_enter)
        self.pill_canvas.bind("<Leave>", self._on_pill_leave)

    def _get_screen_work_area(self) -> tuple[int, int, int, int]:
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                rc = wintypes.RECT()
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
                    return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
            except Exception:
                pass
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        return 0, 0, sw, sh - self._s(48)

    def _position_pill_initial(self) -> None:
        wl, wt, wr, wb = self._get_screen_work_area()
        pill_w = self._s(116)
        pill_h = self._pill_h
        self._pill_w = pill_w
        saved_x = self.ui_state.get("x")
        saved_y = self.ui_state.get("y")
        if isinstance(saved_x, int) and isinstance(saved_y, int):
            x = max(wl + self._s(6), min(saved_x, wr - pill_w - self._s(6)))
            y = max(wt + self._s(6), min(saved_y, wb - pill_h - self._s(6)))
        else:
            x = wr - pill_w - self._s(12)
            y = wb - pill_h - self._s(10)
        self.pill_win.geometry(f"{pill_w}x{pill_h}+{x}+{y}")

    def _resize_pill_if_needed(self, target_w: int, target_h: int) -> None:
        if abs(self._pill_w - target_w) <= 2 and self._pill_h == target_h:
            return
        wl, wt, wr, wb = self._get_screen_work_area()
        cur_x = self.pill_win.winfo_x()
        cur_y = self.pill_win.winfo_y()
        old_w = self._pill_w or target_w
        if cur_x + old_w / 2 > (wl + wr) / 2:
            x = cur_x + (old_w - target_w)
        else:
            x = cur_x
        x = max(wl + self._s(6), min(x, wr - target_w - self._s(6)))
        y = max(wt + self._s(6), min(cur_y, wb - target_h - self._s(6)))
        self._pill_w = target_w
        self._pill_h = target_h
        self.pill_win.geometry(f"{target_w}x{target_h}+{x}+{y}")

    def _render_pill(self, *, force: bool = False) -> None:
        n_run = len(self.snapshot.running)
        n_bg = len(self.snapshot.background)
        n_unread = self.snapshot.unread_done_count
        pill_sig = (n_run, n_bg, n_unread, self.is_expanded, self.theme_name)
        if not force and pill_sig == self._last_pill_sig:
            return
        self._last_pill_sig = pill_sig

        c = self.c
        cv = self.pill_canvas
        self.pill_win.configure(bg=c["bg"])
        cv.configure(bg=c["bg"])

        has_active = (n_run + n_bg) > 0
        has_unread = n_unread > 0
        pad_x = self._s(8)
        h = self._s(24)
        cy = h // 2
        dot_r = self._s(3.2)

        segments: list[tuple[str, str, str, bool]] = []
        if n_run > 0:
            segments.append(("run", f"{n_run} 运行", c["running"], False))
        if n_bg > 0:
            segments.append(("bg", f"{n_bg} 后台", c["bg_task"], False))
        if n_unread > 0:
            segments.append(("done", f"✓{n_unread}", c["done"], True))
        if not segments:
            segments.append(("idle", "空闲", c["text_sec"], False))

        x = pad_x + self._s(14)
        for idx, (_kind, text, _col, is_badge) in enumerate(segments):
            if idx > 0:
                x += self._s(9)
            tw = self.f_pill_sm.measure(text) if is_badge else self.f_pill.measure(text)
            x += (tw + self._s(10)) if is_badge else tw
        x += self._s(15) + pad_x
        w = max(self._s(72), x)

        # Draw new elements BEFORE deleting old ones (double-layer swap prevents empty-frame flicker!)
        old_items = list(cv.find_all())
        self._resize_pill_if_needed(w, h)

        border_col = c["border_unread"] if has_unread else c["border"]
        bw = self._s(1.2) if has_unread else 1
        cv.create_rectangle(
            bw // 2, bw // 2, w - 1 - bw // 2, h - 1 - bw // 2,
            outline=border_col, width=bw, fill=c["bg"],
        )

        # Steady, non-blinking status indicator dot
        dx = pad_x + self._s(4)
        if has_unread:
            halo_r = dot_r + self._s(2.0)
            cv.create_oval(dx - halo_r, cy - halo_r, dx + halo_r, cy + halo_r, fill=c["done_soft"], outline="")
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["done"], outline="")
        elif n_run > 0:
            halo_r = dot_r + self._s(1.8)
            cv.create_oval(dx - halo_r, cy - halo_r, dx + halo_r, cy + halo_r, fill=c["running_soft"], outline="")
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["running"], outline="")
        elif n_bg > 0:
            halo_r = dot_r + self._s(1.8)
            cv.create_oval(dx - halo_r, cy - halo_r, dx + halo_r, cy + halo_r, fill=c["bg_task_soft"], outline="")
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["bg_task"], outline="")
        else:
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["pill_idle_dot"], outline="")

        cx = dx + self._s(10)
        for idx, (_kind, text, col, is_badge) in enumerate(segments):
            if idx > 0:
                cv.create_text(cx + self._s(3), cy, text="·", fill=c["text_muted"], font=self.f_pill, anchor="center")
                cx += self._s(9)
            if is_badge:
                tw = self.f_pill_sm.measure(text)
                bw_pill = tw + self._s(10)
                bh_pill = self._s(15)
                y0 = cy - bh_pill // 2
                y1 = y0 + bh_pill
                self._draw_round_rect(cv, cx, y0, cx + bw_pill, y1, r=self._s(7), fill=c["done_soft"], outline=c["done"])
                cv.create_text(cx + bw_pill // 2, cy, text=text, fill=c["done"], font=self.f_pill_sm, anchor="center")
                cx += bw_pill
            else:
                tw = self.f_pill.measure(text)
                fg = col if has_active else c["text_sec"]
                cv.create_text(cx, cy, text=text, fill=fg, font=self.f_pill, anchor="w")
                cx += tw

        chev = "▴" if self.is_expanded else "▾"
        cv.create_text(w - pad_x - self._s(3), cy, text=chev, fill=c["text_muted"], font=self.f_pill_sm, anchor="center")

        for oid in old_items:
            cv.delete(oid)

    @staticmethod
    def _draw_round_rect(cv: Any, x1: int, y1: int, x2: int, y2: int, r: int, **kwargs: Any) -> int:
        r = min(r, max(1, (x2 - x1) // 2), max(1, (y2 - y1) // 2))
        pts = [
            x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1, x1 + r, y1,
        ]
        return cv.create_polygon(pts, smooth=True, **kwargs)

    def _update_pill_alpha(self) -> None:
        presets = {
            "low": {"idle": 0.36, "active": 0.58, "unread": 0.72, "hover": 0.86, "expanded": 0.90},
            "medium": {"idle": 0.48, "active": 0.74, "unread": 0.84, "hover": 0.94, "expanded": 0.95},
            "high": {"idle": 0.65, "active": 0.90, "unread": 0.95, "hover": 0.98, "expanded": 0.98},
        }
        p = presets.get(self.opacity_preset, presets["low"])
        has_active = len(self.snapshot.running) > 0 or len(self.snapshot.background) > 0
        has_unread = self.snapshot.unread_done_count > 0
        if self.is_expanded:
            alpha = p["expanded"]
        elif self.is_hovering:
            alpha = p["hover"]
        elif has_unread:
            alpha = p["unread"]
        elif has_active:
            alpha = p["active"]
        else:
            alpha = p["idle"]
        if self._last_pill_alpha is not None and abs(self._last_pill_alpha - alpha) < 1e-6:
            return
        self._last_pill_alpha = alpha
        try:
            self.pill_win.attributes("-alpha", alpha)
        except Exception:
            pass

    def _update_card_alpha(self, *, force: bool = False) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        card_alpha = 0.86 if self.opacity_preset == "low" else (0.92 if self.opacity_preset == "medium" else 0.96)
        if not force and self._last_card_alpha is not None and abs(self._last_card_alpha - card_alpha) < 1e-6:
            return
        self._last_card_alpha = card_alpha
        try:
            self.card_win.attributes("-alpha", card_alpha)
        except Exception:
            pass

    # ---- Pill Mouse Events (Deterministic Click-Toggle vs Drag) -----------
    def _on_pill_enter(self, _e: Any = None) -> None:
        self.is_hovering = True
        self._update_pill_alpha()

    def _on_pill_leave(self, _e: Any = None) -> None:
        self.is_hovering = False
        self._update_pill_alpha()

    def _on_pill_press(self, event: Any) -> None:
        # Snapshot expanded state BEFORE any FocusOut can race with the click!
        self._was_expanded_on_press = self.is_expanded
        self._drag_origin = (event.x_root, event.y_root, self.pill_win.winfo_x(), self.pill_win.winfo_y())
        self._did_drag = False

    def _on_pill_drag(self, event: Any) -> None:
        if not self._drag_origin:
            return
        ox, oy, wx, wy = self._drag_origin
        dx = event.x_root - ox
        dy = event.y_root - oy
        if abs(dx) > 4 or abs(dy) > 4:
            self._did_drag = True
            wl, wt, wr, wb = self._get_screen_work_area()
            w = self._pill_w or self.pill_win.winfo_width()
            h = self._pill_h or self.pill_win.winfo_height()
            nx = max(wl + 4, min(wx + dx, wr - w - 4))
            ny = max(wt + 4, min(wy + dy, wb - h - 4))
            self.pill_win.geometry(f"+{nx}+{ny}")
            if self.is_expanded and self.card_win is not None:
                self._position_card_near_pill()
            if self.toast_win is not None:
                self._position_toast_near_pill()

    def _on_pill_release(self, _event: Any) -> None:
        if self._did_drag:
            self.ui_state["x"] = int(self.pill_win.winfo_x())
            self.ui_state["y"] = int(self.pill_win.winfo_y())
            save_ui_state(self.ui_state)
        else:
            # Deterministic toggle: if expanded when clicked -> collapse; else -> expand!
            if self._was_expanded_on_press:
                self._close_card()
            else:
                self._open_card()
        self._drag_origin = None
        self._did_drag = False

    def _on_pill_right_click(self, event: Any) -> None:
        tk = self.tk
        menu = tk.Menu(self.pill_win, tearoff=0)
        menu.add_command(label="折叠任务列表" if self.is_expanded else "展开任务列表", command=self._toggle_card)
        if self.snapshot.unread_done_count > 0:
            menu.add_command(label="全部标为已读", command=self._on_mark_all_read)
        menu.add_separator()
        next_theme = "light" if self.theme_name == "dark" else "dark"
        menu.add_command(
            label="切换为浅色主题" if next_theme == "light" else "切换为深色主题",
            command=lambda: self._switch_theme(next_theme),
        )
        op_menu = tk.Menu(menu, tearoff=0)
        for key, lbl in (("low", "低透明度（更轻盈 · 默认）"), ("medium", "适中透明度"), ("high", "高透明度（更清晰）")):
            mark = "✓ " if self.opacity_preset == key else "   "
            op_menu.add_command(label=f"{mark}{lbl}", command=lambda k=key: self._set_opacity_preset(k))
        menu.add_cascade(label="调整透明度", menu=op_menu)
        menu.add_command(label="重置浮窗到右下角", command=self._reset_position)
        menu.add_separator()
        menu.add_command(label="关闭浮窗（托盘右键可重开）", command=self._hide_hud)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _switch_theme(self, theme_name: str) -> None:
        self.theme_name = theme_name
        self.ui_state["theme"] = theme_name
        save_ui_state(self.ui_state)
        self._render_pill(force=True)
        if self.is_expanded:
            self._render_card_contents(force_chrome=True)

    def _set_opacity_preset(self, preset: str) -> None:
        self.opacity_preset = preset
        self.ui_state["opacity"] = preset
        save_ui_state(self.ui_state)
        self._update_pill_alpha()
        if self.is_expanded and self.card_win is not None:
            self._update_card_alpha(force=True)

    def _reset_position(self) -> None:
        self.ui_state.pop("x", None)
        self.ui_state.pop("y", None)
        save_ui_state(self.ui_state)
        wl, wt, wr, wb = self._get_screen_work_area()
        w = self._pill_w or self._s(116)
        h = self._pill_h or self._s(24)
        x = wr - w - self._s(12)
        y = wb - h - self._s(10)
        self.pill_win.geometry(f"+{x}+{y}")
        if self.is_expanded:
            self._position_card_near_pill()

    def _on_mark_all_read(self) -> None:
        self.engine.mark_all_read()
        self._render_pill(force=True)
        self._update_pill_alpha()
        if self.is_expanded:
            self._render_card_contents()

    # ---- Expandable Task Card (Manual Toggle Only, Pinned & Zero Focus Steal) ---
    def _toggle_card(self) -> None:
        if self.is_expanded:
            self._close_card()
        else:
            self._open_card()

    def _open_card(self) -> None:
        self._dismiss_toast()
        self.is_expanded = True
        self._render_pill(force=True)
        self._update_pill_alpha()

        tk = self.tk
        if self.card_win is None or not self.card_win.winfo_exists():
            self.card_win = tk.Toplevel(self.root)
            self.card_win.withdraw()  # Hidden until fully built & styled (0 flash, 0 taskbar!)
            self.card_win.bind("<Escape>", lambda _e: self._close_card())
            self._card_chrome_theme = None
            self._card_widgets = {}
            self._card_row_refs = {}
            self._last_card_layout_sig = None
            self._last_card_geom = None
            self._last_card_alpha = None

        self._render_card_contents()
        self._position_card_near_pill(force=True)
        # Keep no_activate=True & no FocusOut auto-hide so clicking outside NEVER collapses the pinned card!
        _prepare_hidden_toolwindow(self.card_win, rounded=True, no_activate=True)
        self._update_card_alpha(force=True)
        _reveal_window_smooth(self.card_win, no_activate=True)

    def _close_card(self) -> None:
        if not self.is_expanded and (self.card_win is None or not self.card_win.winfo_viewable()):
            return
        self.is_expanded = False
        if self.card_win is not None:
            try:
                self.card_win.withdraw()
            except Exception:
                pass
        self._render_pill(force=True)
        self._update_pill_alpha()

    @staticmethod
    def _format_row_meta(item: TaskItem) -> str:
        is_unread_done = item.state == "done" and item.is_unread
        meta_parts: list[str] = []
        if item.is_side_question and item.parent_title:
            meta_parts.append(f"主会话: {_truncate_text(item.parent_title, 14)}")
        elif item.project_name:
            meta_parts.append(item.project_name)
        if item.sub_running_count > 0:
            names_preview = ", ".join(item.sub_names[:2])
            if item.sub_running_count > 2:
                names_preview += f" 等{item.sub_running_count}个"
            meta_parts.append(f"+{item.sub_running_count} 子任务 ({names_preview})")
        elif item.state == "background":
            meta_parts.append("后台任务 / 子代理进行中")
        elif is_unread_done:
            meta_parts.append("刚刚运行完毕")
        elif item.step_count > 0:
            meta_parts.append(f"{item.step_count} 步")
        return " · ".join(meta_parts)

    @staticmethod
    def _format_row_time(item: TaskItem, now: float) -> str:
        if item.state == "done" and item.completed_ts > 0:
            return f"完成 {format_clock_time(item.completed_ts)}"
        return format_relative_time(item.last_modified_ts, now)

    def _card_layout_sig(self, snap: TaskSnapshot) -> Any:
        """Structural signature of the expanded card; step_count increments do NOT change this."""
        return (
            self.theme_name,
            snap.db_available,
            snap.unread_done_count > 0,
            tuple((x.conversation_id, x.state, x.is_unread, bool(self._format_row_meta(x))) for x in snap.running),
            tuple((x.conversation_id, x.state, x.is_unread, bool(self._format_row_meta(x))) for x in snap.background),
            tuple((x.conversation_id, x.state, x.is_unread, bool(self._format_row_meta(x))) for x in snap.done),
        )

    def _ensure_card_chrome(self, *, force_chrome: bool = False) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        if (
            not force_chrome
            and self._card_chrome_theme == self.theme_name
            and self._card_widgets
            and self._card_widgets.get("canvas") is not None
            and self._card_widgets["canvas"].winfo_exists()
        ):
            return

        tk = self.tk
        c = self.c
        for child in self.card_win.winfo_children():
            child.destroy()

        self.card_win.configure(bg=c["border"])
        outer = tk.Frame(self.card_win, bg=c["card_bg"], bd=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        hdr = tk.Frame(outer, bg=c["card_bg"])
        hdr.pack(fill="x", padx=self._s(10), pady=(self._s(7), self._s(6)))
        tk.Label(hdr, text="Antigravity 任务监控", font=self.f_hdr, fg=c["text"], bg=c["card_bg"]).pack(side="left")

        close_lbl = tk.Label(hdr, text="✕", font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"], cursor="hand2")
        close_lbl.pack(side="right", padx=(self._s(6), 0))
        close_lbl.bind("<Button-1>", lambda _e: self._close_card())

        read_btn = tk.Label(
            hdr, text="全部已读", font=self.f_sub, fg=c["done"], bg=c["done_soft"],
            padx=self._s(6), pady=self._s(1), cursor="hand2",
        )
        read_btn.bind("<Button-1>", lambda _e: self._on_mark_all_read())

        tk.Frame(outer, bg=c["divider"], height=1).pack(fill="x")

        body_holder = tk.Frame(outer, bg=c["card_bg"])
        body_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(body_holder, bg=c["card_bg"], highlightthickness=0, bd=0)
        inner = tk.Frame(canvas, bg=c["card_bg"])
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        card_w = self._s(268)
        canvas.configure(width=card_w - 2)
        canvas.bind("<Configure>", lambda e, cv=canvas, wid=win_id: cv.itemconfigure(wid, width=e.width))
        canvas.bind_all("<MouseWheel>", lambda e, cv=canvas: self._on_card_wheel(cv, e))
        canvas.pack(side="left", fill="both", expand=True)

        tk.Frame(outer, bg=c["divider"], height=1).pack(fill="x")
        ftr = tk.Frame(outer, bg=c["card_bg"])
        ftr.pack(fill="x", padx=self._s(10), pady=(self._s(4), self._s(5)))
        tk.Label(
            ftr, text="点击直达 · 含主会话/Swarm/侧边聊天", font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"]
        ).pack(side="left")

        self._card_chrome_theme = self.theme_name
        self._card_widgets = {
            "outer": outer,
            "hdr": hdr,
            "read_btn": read_btn,
            "read_btn_shown": False,
            "canvas": canvas,
            "inner": inner,
            "win_id": win_id,
            "canvas_h": -1,
        }
        self._card_row_refs = {}
        self._last_card_layout_sig = None

    def _update_card_rows_in_place(self, now: float) -> bool:
        """
        Update text labels in place without destroying or recreating ANY widget (literally 0 flicker
        during step-by-step execution!). Returns True if all rows were updated cleanly.
        """
        for sec_key, items in (
            ("running", self.snapshot.running),
            ("background", self.snapshot.background),
            ("done", self.snapshot.done),
        ):
            for item in items:
                ref = self._card_row_refs.get((sec_key, item.conversation_id))
                if not ref:
                    return False
                ref["item_box"][0] = item
                new_title = _truncate_text(item.title, 20)
                if ref["title_txt"] != new_title:
                    ref["title_lbl"].configure(text=new_title)
                    ref["title_txt"] = new_title
                new_time = self._format_row_time(item, now)
                if ref["time_txt"] != new_time:
                    ref["time_lbl"].configure(text=new_time)
                    ref["time_txt"] = new_time
                new_meta = self._format_row_meta(item)
                sub_lbl = ref.get("sub_lbl")
                if sub_lbl is not None and ref["meta_txt"] != new_meta:
                    sub_lbl.configure(text=new_meta)
                    ref["meta_txt"] = new_meta
        return True

    def _render_card_contents(self, *, force_chrome: bool = False) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        self._rebuilding_card = True
        try:
            self._render_card_contents_inner(force_chrome=force_chrome)
        finally:
            self._rebuilding_card = False

    def _render_card_contents_inner(self, *, force_chrome: bool = False) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        self._ensure_card_chrome(force_chrome=force_chrome)
        cw_map = self._card_widgets
        now = time.time()

        # Fast path: when sections & item identities haven't changed (e.g. step_count increments),
        # update labels in place -> ZERO widget destruction, ZERO geometry reflow, ZERO flicker!
        layout_sig = self._card_layout_sig(self.snapshot)
        if not force_chrome and layout_sig == self._last_card_layout_sig:
            if self._update_card_rows_in_place(now):
                return

        tk = self.tk
        c = self.c

        # Toggle header "全部已读" button in place without rebuilding chrome
        want_read_btn = self.snapshot.unread_done_count > 0
        if want_read_btn != cw_map["read_btn_shown"]:
            if want_read_btn:
                cw_map["read_btn"].pack(side="right", padx=(0, self._s(4)))
            else:
                cw_map["read_btn"].pack_forget()
            cw_map["read_btn_shown"] = want_read_btn

        canvas = cw_map["canvas"]
        win_id = cw_map["win_id"]
        old_inner = cw_map["inner"]

        # Double-buffered inner frame swap: build complete new_inner BEFORE removing old_inner!
        new_inner = tk.Frame(canvas, bg=c["card_bg"])
        new_refs: dict[tuple[str, str], dict[str, Any]] = {}

        sections = [
            ("running", "正在运行", self.snapshot.running, c["running"], c["running_soft"]),
            ("background", "后台执行", self.snapshot.background, c["bg_task"], c["bg_task_soft"]),
            ("done", "运行完毕", self.snapshot.done, c["done"], c["done_soft"]),
        ]

        total_rows = 0
        for sec_key, sec_title, items, accent, accent_soft in sections:
            if not items:
                continue
            sec_hdr = tk.Frame(new_inner, bg=c["card_bg"])
            sec_hdr.pack(fill="x", padx=self._s(10), pady=(self._s(6), self._s(3)))
            tk.Label(sec_hdr, text=f"{sec_title}  ({len(items)})", font=self.f_sec, fg=accent, bg=c["card_bg"]).pack(side="left")

            for item in items:
                total_rows += 1
                new_refs[(sec_key, item.conversation_id)] = self._build_task_row(
                    new_inner, item, accent, accent_soft, now
                )

        if total_rows == 0:
            empty_msg = "当前没有正在运行或未读完成的任务" if self.snapshot.db_available else "尚未检测到 Antigravity 本地会话数据库"
            tk.Label(
                new_inner, text=empty_msg, font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"],
                pady=self._s(18),
            ).pack(fill="x")

        new_inner.bind("<Configure>", lambda _e, cv=canvas: cv.configure(scrollregion=cv.bbox("all")))
        new_inner.update_idletasks()
        req_h = new_inner.winfo_reqheight()
        max_body_h = self._s(290)
        target_h = min(max(self._s(58), req_h + self._s(6)), max_body_h)

        # Atomic swap inside canvas window (prevents empty blank-card flash on structural change)
        canvas.itemconfigure(win_id, window=new_inner, width=max(self._s(268) - 2, canvas.winfo_width()))
        cw_map["inner"] = new_inner
        self._card_row_refs = new_refs
        self._last_card_layout_sig = layout_sig

        if old_inner is not None and old_inner is not new_inner:
            try:
                old_inner.destroy()
            except Exception:
                pass

        if target_h != cw_map["canvas_h"]:
            canvas.configure(height=target_h)
            cw_map["canvas_h"] = target_h
            self.card_win.update_idletasks()
            self._position_card_near_pill()
        else:
            canvas.configure(scrollregion=canvas.bbox("all"))

    def _on_card_wheel(self, canvas: Any, event: Any) -> None:
        if not self.is_expanded or self.card_win is None:
            return
        try:
            if canvas.winfo_exists():
                delta = int(-1 * (event.delta / 120)) if event.delta else 0
                if delta:
                    canvas.yview_scroll(delta, "units")
        except Exception:
            pass

    def _build_task_row(
        self, parent: Any, item: TaskItem, accent: str, accent_soft: str, now: float
    ) -> dict[str, Any]:
        tk = self.tk
        c = self.c

        is_unread_done = item.state == "done" and item.is_unread
        row_bg = c["done_soft"] if is_unread_done else c["surface"]
        row = tk.Frame(parent, bg=row_bg, cursor="hand2")
        row.pack(fill="x", padx=self._s(8), pady=self._s(2))

        dot_color = c["done"] if is_unread_done else (c["done_read"] if item.state == "done" else accent)
        tk.Frame(row, bg=dot_color, width=self._s(2.5)).pack(side="left", fill="y")

        content = tk.Frame(row, bg=row_bg)
        content.pack(side="left", fill="both", expand=True, padx=self._s(7), pady=self._s(4.5))

        top_line = tk.Frame(content, bg=row_bg)
        top_line.pack(fill="x")
        title_txt = _truncate_text(item.title, 20)
        title_lbl = tk.Label(
            top_line, text=title_txt,
            font=self.f_title, fg=c["text"], bg=row_bg, anchor="w",
        )
        title_lbl.pack(side="left", fill="x", expand=True)

        time_str = self._format_row_time(item, now)
        time_lbl = tk.Label(
            top_line, text=time_str, font=self.f_sub,
            fg=c["done"] if is_unread_done else c["text_muted"], bg=row_bg,
        )
        time_lbl.pack(side="right", padx=(self._s(6), 0))

        meta_str = self._format_row_meta(item)
        sub_lbl = None
        if meta_str:
            sub_lbl = tk.Label(
                content, text=meta_str, font=self.f_sub,
                fg=c["text_sec"], bg=row_bg, anchor="w",
            )
            sub_lbl.pack(fill="x", pady=(self._s(2), 0))

        widgets = [row, content, top_line, title_lbl, time_lbl] + ([sub_lbl] if sub_lbl else [])
        item_box = [item]

        def _set_bg(bg_col: str) -> None:
            for w in widgets:
                try:
                    w.configure(bg=bg_col)
                except Exception:
                    pass

        for w in widgets:
            w.bind("<Enter>", lambda _e: _set_bg(c["surface_hover"]))
            w.bind("<Leave>", lambda _e: _set_bg(row_bg))
            w.bind("<Button-1>", lambda _e, box=item_box: self._on_task_clicked(box[0]))

        return {
            "item_box": item_box,
            "title_lbl": title_lbl,
            "title_txt": title_txt,
            "time_lbl": time_lbl,
            "time_txt": time_str,
            "sub_lbl": sub_lbl,
            "meta_txt": meta_str,
        }

    def _position_card_near_pill(self, *, force: bool = False) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        self.card_win.update_idletasks()
        cw = self.card_win.winfo_reqwidth()
        ch = self.card_win.winfo_reqheight()
        px = self.pill_win.winfo_x()
        py = self.pill_win.winfo_y()
        pw = self._pill_w or self.pill_win.winfo_width()
        ph = self._pill_h or self.pill_win.winfo_height()
        wl, wt, wr, wb = self._get_screen_work_area()
        gap = self._s(6)

        if px + pw / 2 > (wl + wr) / 2:
            x = px + pw - cw
        else:
            x = px
        x = max(wl + self._s(6), min(x, wr - cw - self._s(6)))

        if py - gap - ch >= wt + self._s(6):
            y = py - gap - ch
        elif py + ph + gap + ch <= wb - self._s(6):
            y = py + ph + gap
        else:
            y = max(wt + self._s(6), wb - ch - self._s(6))

        geom = (cw, ch, x, y)
        if not force and geom == self._last_card_geom:
            return
        self._last_card_geom = geom
        self.card_win.geometry(f"{cw}x{ch}+{x}+{y}")

    def _on_task_clicked(self, item: TaskItem) -> None:
        if item.state == "done":
            self.engine.mark_read(item.conversation_id)
        self._dismiss_toast()
        self._render_pill(force=True)
        self._update_pill_alpha()
        if self.is_expanded:
            self._render_card_contents()

        target_title = item.jump_title or item.title
        threading.Thread(
            target=jump_to_conversation,
            args=(target_title, item.conversation_id),
            daemon=True,
        ).start()

    # ---- 2-Second Silent Lightweight Completion Toast (Zero Flash!) -------
    def _enqueue_completion_toasts(self, items: list[TaskItem]) -> None:
        if not items or self.is_hidden:
            return
        self._toast_queue.extend(items)
        if self.toast_win is None or not self.toast_win.winfo_exists():
            self._show_next_toast()

    def _show_next_toast(self) -> None:
        if not self._toast_queue or self.is_hidden:
            return
        item = self._toast_queue.pop(0)
        self._current_toast_cid = item.conversation_id
        self._toast_hovering = False
        tk = self.tk
        c = self.c

        if self.toast_win is not None:
            try:
                self.toast_win.destroy()
            except Exception:
                pass
        # Create WITHDRAWN first -> build + position + WS_EX_TOOLWINDOW -> reveal cleanly!
        self.toast_win = tk.Toplevel(self.root)
        self.toast_win.withdraw()
        self.toast_win.configure(bg=c["toast_border"])

        box = tk.Frame(self.toast_win, bg=c["toast_bg"], cursor="hand2")
        box.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Frame(box, bg=c["done"], width=self._s(2.5)).pack(side="left", fill="y")

        txt_box = tk.Frame(box, bg=c["toast_bg"])
        txt_box.pack(side="left", fill="both", expand=True, padx=self._s(8), pady=self._s(5))

        l1 = tk.Label(
            txt_box, text=f"✓ {_truncate_text(item.title, 18)}",
            font=self.f_toast_title, fg=c["text"], bg=c["toast_bg"], anchor="w",
        )
        l1.pack(fill="x")
        if item.is_side_question and item.parent_title:
            sub_txt = f"{_truncate_text(item.parent_title, 14)} · 侧边已回复"
        elif item.project_name:
            sub_txt = f"{item.project_name} · 已运行完毕"
        else:
            sub_txt = "已运行完毕（点击直达）"
        l2 = tk.Label(txt_box, text=sub_txt, font=self.f_toast_sub, fg=c["done"], bg=c["toast_bg"], anchor="w")
        l2.pack(fill="x", pady=(self._s(1), 0))

        for w in (box, txt_box, l1, l2):
            w.bind("<Button-1>", lambda _e, it=item: self._on_task_clicked(it))
            w.bind("<Enter>", self._on_toast_enter)
            w.bind("<Leave>", self._on_toast_leave)

        self._position_toast_near_pill()
        _prepare_hidden_toolwindow(self.toast_win, rounded=True, no_activate=True)
        toast_alpha = 0.80 if self.opacity_preset == "low" else (0.88 if self.opacity_preset == "medium" else 0.94)
        try:
            self.toast_win.attributes("-alpha", toast_alpha)
        except Exception:
            pass
        _reveal_window_smooth(self.toast_win, no_activate=True)
        self._schedule_toast_dismiss(TOAST_DURATION_MS)

    def _position_toast_near_pill(self) -> None:
        if self.toast_win is None or not self.toast_win.winfo_exists():
            return
        self.toast_win.update_idletasks()
        tw = max(self._s(176), self.toast_win.winfo_reqwidth())
        th = self.toast_win.winfo_reqheight()
        px = self.pill_win.winfo_x()
        py = self.pill_win.winfo_y()
        pw = self._pill_w or self.pill_win.winfo_width()
        ph = self._pill_h or self.pill_win.winfo_height()
        wl, wt, wr, wb = self._get_screen_work_area()
        gap = self._s(6)

        if px + pw / 2 > (wl + wr) / 2:
            x = px + pw - tw
        else:
            x = px
        x = max(wl + self._s(6), min(x, wr - tw - self._s(6)))
        y = (py - gap - th) if (py - gap - th >= wt + self._s(6)) else (py + ph + gap)
        self.toast_win.geometry(f"{tw}x{th}+{x}+{y}")

    def _on_toast_enter(self, _e: Any = None) -> None:
        self._toast_hovering = True
        if self._toast_after_id is not None:
            try:
                self.root.after_cancel(self._toast_after_id)
            except Exception:
                pass
            self._toast_after_id = None

    def _on_toast_leave(self, _e: Any = None) -> None:
        self._toast_hovering = False
        self._schedule_toast_dismiss(900)

    def _schedule_toast_dismiss(self, delay_ms: int) -> None:
        if self._toast_after_id is not None:
            try:
                self.root.after_cancel(self._toast_after_id)
            except Exception:
                pass
        self._toast_after_id = self.root.after(delay_ms, self._dismiss_toast_and_next)

    def _dismiss_toast_and_next(self) -> None:
        self._toast_after_id = None
        if self._toast_hovering:
            return
        self._dismiss_toast()
        if self._toast_queue:
            self.root.after(180, self._show_next_toast)

    def _dismiss_toast(self) -> None:
        if self._toast_after_id is not None:
            try:
                self.root.after_cancel(self._toast_after_id)
            except Exception:
                pass
            self._toast_after_id = None
        if self.toast_win is not None:
            try:
                self.toast_win.destroy()
            except Exception:
                pass
            self.toast_win = None
        self._current_toast_cid = ""

    # ---- Calm Change-Only Poll Loop (Zero Flicker) ------------------------
    def _snapshot_card_sig(self, snap: TaskSnapshot) -> Any:
        return (
            snap.db_available,
            snap.unread_done_count,
            tuple((x.conversation_id, x.title, x.sub_running_count, x.step_count) for x in snap.running),
            tuple((x.conversation_id, x.title, x.sub_running_count) for x in snap.background),
            tuple((x.conversation_id, x.title, x.is_unread, int(x.completed_ts)) for x in snap.done),
        )

    def _poll_tick(self) -> None:
        try:
            snap = self.engine.poll()
            self.snapshot = snap
            csig = self._snapshot_card_sig(snap)
            changed = csig != self._last_card_sig
            self._last_card_sig = csig
            if not self.is_hidden:
                unread_cids = {x.conversation_id for x in snap.done}
                if self._toast_queue:
                    self._toast_queue = [x for x in self._toast_queue if x.conversation_id in unread_cids]
                if self._current_toast_cid and self._current_toast_cid not in unread_cids:
                    self._dismiss_toast()
                if changed:
                    self._render_pill()
                    self._update_pill_alpha()
                    if self.is_expanded:
                        self._render_card_contents()
                if snap.newly_completed and not self.is_expanded:
                    self._enqueue_completion_toasts(snap.newly_completed)
        except Exception:
            pass
        self.root.after(int(POLL_INTERVAL_SEC * 1000), self._poll_tick)

    # ---- IPC Show / Hide / Quit -------------------------------------------
    def _schedule_ipc_cmd(self, cmd: str) -> None:
        try:
            self.root.after(0, lambda: self._handle_ipc_cmd(cmd))
        except Exception:
            pass

    def _handle_ipc_cmd(self, cmd: str) -> None:
        if cmd == "quit":
            self._quit_app()
        elif cmd == "show":
            self._show_hud()
        elif cmd == "hide":
            self._hide_hud()
        elif cmd == "toggle":
            if self.is_hidden:
                self._show_hud()
            else:
                self._hide_hud()

    def _hide_hud(self) -> None:
        self.is_hidden = True
        self.ui_state["enabled"] = False
        save_ui_state(self.ui_state)
        self._close_card()
        self._dismiss_toast()
        try:
            self.pill_win.withdraw()
        except Exception:
            pass

    def _show_hud(self) -> None:
        self.is_hidden = False
        self.ui_state["enabled"] = True
        save_ui_state(self.ui_state)
        try:
            _prepare_hidden_toolwindow(self.pill_win, rounded=True, no_activate=True)
            self._render_pill(force=True)
            self._update_pill_alpha()
            _reveal_window_smooth(self.pill_win, no_activate=True)
        except Exception:
            pass

    def _quit_app(self) -> None:
        self._close_card()
        self._dismiss_toast()
        try:
            if PID_FILE.is_file():
                PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            try:
                if PID_FILE.is_file():
                    PID_FILE.unlink(missing_ok=True)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 7. CLI Entry Point
# ---------------------------------------------------------------------------
def _print_cli_snapshot(snap: TaskSnapshot, *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return
    if not snap.db_available:
        print("[Antigravity Task Monitor] 未检测到 conversation_summaries.db")
        return
    now = snap.ts or time.time()
    print(
        f"Antigravity 任务监控  |  运行中: {len(snap.running)}  ·  后台执行: {len(snap.background)}  ·  "
        f"近期完成: {len(snap.done)} (未读: {snap.unread_done_count})"
    )
    print("-" * 72)
    for label, icon, items in (
        ("正在运行", "[RUN]", snap.running),
        ("后台执行", "[BG ]", snap.background),
        ("运行完毕", "[OK ]", snap.done),
    ):
        if not items:
            continue
        print(f"{label}:")
        for it in items:
            proj = f" [{it.project_name}]" if it.project_name else ""
            sub = f" (+{it.sub_running_count} 子任务)" if it.sub_running_count > 0 else ""
            unread = " *NEW*" if it.is_unread else ""
            rel = format_relative_time(it.completed_ts or it.last_modified_ts, now)
            print(f"  {icon} {it.title}{proj}{sub}{unread}  ({rel})")


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity Always-On-Top Floating Task Monitor")
    parser.add_argument("--toggle", action="store_true", help="Toggle visibility of running HUD (or launch if not running)")
    parser.add_argument("--show", action="store_true", help="Show running HUD (or launch if not running)")
    parser.add_argument("--hide", action="store_true", help="Hide running HUD cleanly")
    parser.add_argument("--quit", action="store_true", help="Cleanly stop running Task Monitor instance")
    parser.add_argument("--once", action="store_true", help="Print a single read-only status snapshot and exit")
    parser.add_argument("--watch", action="store_true", help="Continuously watch tasks in terminal (Headless/SSH)")
    parser.add_argument("--json", action="store_true", help="Output JSON (with --once)")
    parser.add_argument("--agy-root", type=str, default="", help="Override Antigravity data directory (for testing)")
    args = parser.parse_args()

    agy_root = Path(args.agy_root) if args.agy_root else None

    if args.once:
        eng = TaskMonitorEngine(agy_root=agy_root)
        snap = eng.poll(force=True)
        _print_cli_snapshot(snap, as_json=args.json)
        return 0

    if args.watch:
        eng = TaskMonitorEngine(agy_root=agy_root)
        try:
            while True:
                snap = eng.poll(force=False)
                os.system("cls" if sys.platform == "win32" else "clear")
                _print_cli_snapshot(snap, as_json=False)
                if snap.newly_completed:
                    for it in snap.newly_completed:
                        print(f"\n>>> 刚完成: {it.title}")
                time.sleep(POLL_INTERVAL_SEC)
        except KeyboardInterrupt:
            return 0

    if args.quit:
        _send_ipc_command("quit")
        return 0
    if args.hide:
        _send_ipc_command("hide")
        return 0

    if args.toggle:
        if _send_ipc_command("toggle"):
            return 0
    elif args.show:
        if _send_ipc_command("show"):
            return 0

    # Single-instance guard
    win32_mutex = None
    if sys.platform == "win32":
        _attach_win32_default_desktop()
        _enable_win32_dpi_awareness()
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32
            k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.GetLastError.restype = wintypes.DWORD
            win32_mutex = k32.CreateMutexW(None, False, WIN32_MUTEX_NAME)
            if win32_mutex and k32.GetLastError() == 183:
                _send_ipc_command("show")
                return 0
        except Exception:
            pass
    else:
        if _send_ipc_command("show"):
            return 0

    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        print("[Antigravity Task Monitor] 当前为无头终端环境，请使用 `--once` 或 `--watch` 查看实时任务状态。")
        return 0

    saved_state = load_ui_state()
    start_hidden = (not args.show and not args.toggle) and (saved_state.get("enabled") is False)
    if args.show or args.toggle:
        saved_state["enabled"] = True
        save_ui_state(saved_state)

    app = FloatingTaskMonitorApp(agy_root=agy_root, start_hidden=start_hidden)
    app.run()
    _ = win32_mutex
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
