#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity Always-On-Top Floating Task Monitor (HUD Pill + Task Card)
----------------------------------------------------------------------
Zero-intrusion, always-on-top floating status pill for Google Antigravity
(App 2.0 / IDE / `agy` CLI) across Windows, macOS, and Linux.

Features:
- Strictly read-only SQLite WAL monitoring (`?mode=ro`) with `mtime` short-circuit
  (~0.0% idle CPU, zero AI quota/token cost, never locks live chats).
- Real-time categorization:
  * Running      : active conversations (`CASCADE_RUN_STATUS_RUNNING`), with aggregated
                   Swarm / Subagent active child counters (`+N 子任务`).
  * Background   : idle main conversations with active background tasks / timers /
                   daemons (`not_fully_idle = 1`) or running Swarm/Subagent children.
  * Completed    : live state-transition tracking (`Running/Background -> Idle`),
                   showing emerald green dot highlight + unread count badge on the pill
                   and a quiet 2-second auto-dismiss toast bubble (zero sound, zero focus steal).
- One-click jump into any listed conversation via zero-coordinate Ctrl+K / Cmd+K.
- Draggable floating pill with persistent screen coordinates, auto-translucency when idle,
  Win11 hardware rounded corners + WS_EX_NOACTIVATE + WS_EX_TOOLWINDOW, and `--toggle` IPC.

CLI usage:
    pythonw task_monitor.py              # Launch always-on-top floating HUD (Windows)
    python3 task_monitor.py              # Launch always-on-top floating HUD (macOS/Linux)
    python  task_monitor.py --toggle     # Toggle show/hide on running instance (or launch)
    python  task_monitor.py --quit       # Cleanly stop running instance
    python  task_monitor.py --once       # Print live task snapshot to terminal (Headless-safe)
    python  task_monitor.py --once --json
    python  task_monitor.py --watch      # Live terminal watch mode (Headless/SSH)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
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

POLL_INTERVAL_SEC = 1.5
COMPLETION_DEBOUNCE_TICKS = 1   # Require 1 extra idle confirmation (~1.5s) to prevent flicker
RECENT_DONE_STARTUP_WINDOW_SEC = 30 * 60
BACKGROUND_STALE_WINDOW_SEC = 48 * 3600
MAX_DONE_ITEMS = 12
TOAST_DURATION_MS = 2000


# ---------------------------------------------------------------------------
# 2. Live Read-Only Task State Engine (Pure Python Stdlib, Zero Lock)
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
    search_token: str = ""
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
        # Handle Go/SQLite timestamps like "2026-12-06 13:01:49.4296798+00:00"
        s_norm = s.replace(" ", "T")
        if s_norm.endswith("Z"):
            s_norm = s_norm[:-1] + "+00:00"
        # Truncate fractional seconds > 6 digits for Python < 3.11 compatibility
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


class TaskMonitorEngine:
    """
    Stateful, strictly read-only monitor over `conversation_summaries.db`.
    Detects active running chats, background/Swarm/subagent work, and clean
    debounced completions (with zero DB queries when WAL mtime has not changed).
    """

    def __init__(
        self,
        agy_root: Path | None = None,
        projects_dir: Path | None = None,
        debounce_ticks: int = COMPLETION_DEBOUNCE_TICKS,
    ) -> None:
        self.agy_root = agy_root or AGY_ROOT
        self.db_path = self.agy_root / "conversation_summaries.db"
        self.projects_dir = projects_dir or PROJECTS_DIR
        self.debounce_ticks = max(0, int(debounce_ticks))

        self._initialized = False
        self._last_db_sig: tuple[int, int, int, int] | None = None
        self._projects_cache: dict[str, str] = {}
        self._projects_cache_ts: float = 0.0

        # Active tracking for state transitions
        self._active_meta: dict[str, TaskItem] = {}       # cid -> last active TaskItem
        self._pending_done_ticks: dict[str, int] = {}     # cid -> consecutive idle ticks
        self._done_items: dict[str, TaskItem] = {}        # cid -> completed TaskItem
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

    def _db_signature(self) -> tuple[int, int, int, int] | None:
        if not self.db_path.is_file():
            return None
        try:
            st_db = self.db_path.stat()
            wal = self.db_path.with_name(self.db_path.name + "-wal")
            if wal.is_file():
                st_w = wal.stat()
                return (st_db.st_mtime_ns, st_db.st_size, st_w.st_mtime_ns, st_w.st_size)
            return (st_db.st_mtime_ns, st_db.st_size, 0, 0)
        except OSError:
            return None

    def mark_read(self, cid: str) -> None:
        item = self._done_items.get(cid)
        if item is not None:
            item.is_unread = False
        self._recompute_unread_on_last()

    def mark_all_read(self) -> None:
        for item in self._done_items.values():
            item.is_unread = False
        self._recompute_unread_on_last()

    def clear_read_done(self) -> None:
        self._done_items = {k: v for k, v in self._done_items.items() if v.is_unread}
        self._recompute_unread_on_last()

    def _recompute_unread_on_last(self) -> None:
        done_sorted = sorted(
            self._done_items.values(),
            key=lambda x: (1 if x.is_unread else 0, x.completed_ts or x.last_modified_ts),
            reverse=True,
        )[:MAX_DONE_ITEMS]
        self._last_snapshot.done = done_sorted
        self._last_snapshot.unread_done_count = sum(1 for x in done_sorted if x.is_unread)

    def poll(self, *, force: bool = False, now: float | None = None) -> TaskSnapshot:
        cur_ts = now if now is not None else time.time()
        sig = self._db_signature()
        if sig is None:
            self._last_snapshot = TaskSnapshot(ts=cur_ts, db_available=False)
            return self._last_snapshot

        # Short-circuit: if DB & WAL haven't changed and there are no pending debounced completions, skip SQLite I/O!
        if (
            not force
            and self._initialized
            and sig == self._last_db_sig
            and not self._pending_done_ticks
        ):
            self._last_snapshot.ts = cur_ts
            self._last_snapshot.newly_completed = []
            return self._last_snapshot

        rows = self._query_summaries_readonly()
        if rows is None:
            # Transient SQLite lock — keep previous snapshot safely
            self._last_snapshot.ts = cur_ts
            self._last_snapshot.newly_completed = []
            return self._last_snapshot

        self._last_db_sig = sig
        pmap = self._load_projects_map(cur_ts)

        # Index all fetched rows by conversation_id and separate parents vs children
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

        # Resolve any parent conversation that was active via a child but wasn't in the top-80 window
        missing_parents = [pid for pid in children_by_parent if pid not in by_cid]
        if missing_parents:
            extra = self._query_specific_cids(missing_parents)
            for r in extra:
                cid = str(r.get("conversation_id") or "")
                if cid:
                    by_cid[cid] = r

        running_items: list[TaskItem] = []
        background_items: list[TaskItem] = []
        current_active_map: dict[str, TaskItem] = {}
        idle_top_rows: list[tuple[dict[str, Any], float]] = []

        for cid, r in by_cid.items():
            parent_id = str(r.get("parent_conversation_id") or "").strip()
            if parent_id:
                continue  # Children are aggregated onto their root parent conversation
            if int(r.get("killed") or 0) != 0:
                continue

            status = str(r.get("status") or "")
            not_fully_idle = int(r.get("not_fully_idle") or 0) != 0
            title = str(r.get("title") or "").strip() or f"未命名对话 ({cid[:8]})"
            proj_id = str(r.get("project_id") or "").strip()
            proj_name = pmap.get(proj_id, "")
            step_count = int(r.get("step_count") or 0)
            lm_ts = _parse_iso_timestamp(r.get("last_modified_time"))

            # Aggregate active Swarm / Subagent children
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
                )
                running_items.append(item)
                current_active_map[cid] = item
                # If it resumed running, remove any stale "done" entry for this CID
                self._done_items.pop(cid, None)
                self._pending_done_ticks.pop(cid, None)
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
                )
                background_items.append(item)
                current_active_map[cid] = item
                self._done_items.pop(cid, None)
                self._pending_done_ticks.pop(cid, None)
            else:
                idle_top_rows.append((r, lm_ts))

        running_items.sort(key=lambda x: x.last_modified_ts, reverse=True)
        background_items.sort(key=lambda x: x.last_modified_ts, reverse=True)

        newly_completed: list[TaskItem] = []

        if not self._initialized:
            # Startup baseline: seed recently finished conversations (read, NO completion toast)
            idle_top_rows.sort(key=lambda pair: pair[1], reverse=True)
            for r, lm_ts in idle_top_rows:
                if lm_ts > 0 and (cur_ts - lm_ts) <= RECENT_DONE_STARTUP_WINDOW_SEC:
                    cid = str(r["conversation_id"])
                    proj_name = pmap.get(str(r.get("project_id") or "").strip(), "")
                    title = str(r.get("title") or "").strip() or f"未命名对话 ({cid[:8]})"
                    self._done_items[cid] = TaskItem(
                        conversation_id=cid,
                        title=title,
                        state="done",
                        project_name=proj_name,
                        step_count=int(r.get("step_count") or 0),
                        last_modified_ts=lm_ts,
                        completed_ts=lm_ts,
                        is_unread=False,
                    )
                    if len(self._done_items) >= 5:
                        break
            self._active_meta = dict(current_active_map)
            self._initialized = True
        else:
            # Detect transitions: previously active -> no longer active
            for prev_cid, prev_item in list(self._active_meta.items()):
                if prev_cid in current_active_map:
                    self._pending_done_ticks.pop(prev_cid, None)
                    continue
                # Verify conversation still exists in DB (ignore deleted conversations)
                cur_row = by_cid.get(prev_cid)
                if cur_row is None:
                    extra = self._query_specific_cids([prev_cid])
                    cur_row = extra[0] if extra else None
                if cur_row is None or int(cur_row.get("killed") or 0) != 0:
                    self._active_meta.pop(prev_cid, None)
                    self._pending_done_ticks.pop(prev_cid, None)
                    continue

                ticks = self._pending_done_ticks.get(prev_cid, 0) + 1
                if ticks <= self.debounce_ticks:
                    self._pending_done_ticks[prev_cid] = ticks
                    # Keep temporarily visible in its previous active bucket while debouncing
                    if prev_item.state == "running":
                        running_items.append(prev_item)
                    else:
                        background_items.append(prev_item)
                    continue

                # Confirmed completed!
                self._pending_done_ticks.pop(prev_cid, None)
                self._active_meta.pop(prev_cid, None)
                lm_ts = _parse_iso_timestamp(cur_row.get("last_modified_time")) or cur_ts
                title = str(cur_row.get("title") or "").strip() or prev_item.title
                proj_name = pmap.get(str(cur_row.get("project_id") or "").strip(), prev_item.project_name)
                done_item = TaskItem(
                    conversation_id=prev_cid,
                    title=title,
                    state="done",
                    project_name=proj_name,
                    step_count=int(cur_row.get("step_count") or prev_item.step_count),
                    last_modified_ts=lm_ts,
                    completed_ts=cur_ts,
                    is_unread=True,
                )
                self._done_items[prev_cid] = done_item
                newly_completed.append(done_item)

            # Merge newly active conversations into _active_meta
            for cid, item in current_active_map.items():
                self._active_meta[cid] = item

        # Prune done list to top MAX_DONE_ITEMS (preserving all unread completions first)
        done_sorted = sorted(
            self._done_items.values(),
            key=lambda x: (1 if x.is_unread else 0, x.completed_ts or x.last_modified_ts),
            reverse=True,
        )[:MAX_DONE_ITEMS]
        self._done_items = {x.conversation_id: x for x in done_sorted}

        unread_cnt = sum(1 for x in done_sorted if x.is_unread)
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

    def _query_summaries_readonly(self) -> list[dict[str, Any]] | None:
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
            return [dict(r) for r in rows]
        except Exception:
            return None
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
# 3. Zero-Coordinate Conversation Jump Helper (Reuses branch_conversation or Built-in)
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
    """
    Bring Antigravity to foreground and open the target conversation using the
    zero-coordinate Ctrl+K / Cmd+K Conversations Picker flow.
    """
    query = (title or "").strip()
    if not query:
        return False
    bc = _find_branch_module()
    if bc is not None and hasattr(bc, "auto_open_in_antigravity"):
        try:
            return bool(bc.auto_open_in_antigravity(query, surface="app", new_cid=cid))
        except Exception:
            pass
    # Minimal standalone fallback if branch_conversation module is not installed
    return _standalone_jump_ctrl_k(query)


def _standalone_jump_ctrl_k(query: str) -> bool:
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "Antigravity" to activate'],
                capture_output=True,
                timeout=2.5,
                check=False,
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
                    capture_output=True,
                    timeout=5.5,
                    check=False,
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
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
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

    # Standalone Windows zero-coord Ctrl+K fallback (when Module 3 is not installed)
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
# 4. Persistent Window Geometry & Theme State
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
# 5. Platform Native Window Styling & Single-Instance IPC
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


def _apply_native_floating_style(win: Any, *, rounded: bool = True, no_activate: bool = True) -> None:
    """Apply OS-native always-on-top, non-activating, rounded floating window styles."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
            if not hwnd:
                return
            u32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi
            GWL_EXSTYLE = -20
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_TOPMOST = 0x00000008
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_APPWINDOW = 0x00040000

            u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.GetWindowLongW.restype = ctypes.c_long
            u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u32.SetWindowLongW.restype = ctypes.c_long
            u32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]

            ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ex = (ex | WS_EX_TOOLWINDOW | WS_EX_TOPMOST) & (~WS_EX_APPWINDOW)
            if no_activate:
                ex |= WS_EX_NOACTIVATE
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)

            # Win11 hardware rounded corners (DWMWCP_ROUND = 2) + subtle shadow
            if rounded:
                DWMWA_WINDOW_CORNER_PREFERENCE = 33
                pref = ctypes.c_int(2)
                dwmapi.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(DWMWA_WINDOW_CORNER_PREFERENCE),
                    ctypes.byref(pref),
                    ctypes.sizeof(pref),
                )

            # Re-apply topmost Z-order without activating
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020
            u32.SetWindowPos(
                hwnd,
                wintypes.HWND(-1),  # HWND_TOPMOST
                0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        except Exception:
            pass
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


def _send_ipc_command(cmd: str) -> bool:
    """Send 'toggle', 'show', or 'quit' to an already-running Task Monitor instance."""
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
            msg_map = {"toggle": WM_TM_TOGGLE, "show": WM_TM_SHOW, "quit": WM_TM_QUIT}
            msg_id = msg_map.get(cmd, WM_TM_TOGGLE)
            return bool(u32.PostMessageW(hwnd, msg_id, 0, 0))
        except Exception:
            return False

    # POSIX: signal existing PID from PID_FILE
    if not PID_FILE.is_file():
        return False
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)  # Check alive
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
    """Start a tiny hidden Win32 window on a daemon thread to receive --toggle / --quit IPC."""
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
    user32.DestroyWindow.argtypes = [wintypes.HWND]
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
        if msg in (WM_TM_QUIT, 0x0010):  # WM_CLOSE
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
# 6. Always-On-Top Floating Pill + Expandable Task Card + 2s Toast GUI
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
        "running": "#38BDF8",       # Sky blue-cyan for active running
        "running_soft": "#0C2A3B",
        "bg_task": "#F59E0B",       # Warm amber for background/Swarm execution
        "bg_task_soft": "#33250B",
        "done": "#10B981",          # Vivid emerald green highlight for completed
        "done_soft": "#0B2E24",
        "done_read": "#6B7280",
        "badge_bg": "#1E293B",
        "badge_fg": "#94A3B8",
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
        "badge_bg": "#F1F5F9",
        "badge_fg": "#475569",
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
    """Always-on-top compact floating pill + expandable card + 2s silent toast."""

    def __init__(self, agy_root: Path | None = None) -> None:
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

        self.root = tk.Tk()
        self.root.title("Antigravity Task Monitor")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        # DPI scale factor for crisp fonts & geometry across 100%–250% scaling
        try:
            dpi = float(self.root.winfo_fpixels("1i"))
            self.scale = max(1.0, min(2.25, dpi / 96.0))
        except Exception:
            self.scale = 1.0

        self._init_fonts()

        self.snapshot: TaskSnapshot = self.engine.poll(force=True)
        self.is_hidden = False
        self.is_expanded = False
        self.is_hovering = False
        self._rebuilding_card = False
        self._last_render_key: Any = None
        self.pulse_phase = 0
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._did_drag = False

        # Sub-windows (lazily created/managed)
        self.card_win: tk.Toplevel | None = None
        self.toast_win: tk.Toplevel | None = None
        self._toast_after_id: str | None = None
        self._toast_hovering = False
        self._toast_item: TaskItem | None = None
        self._toast_queue: list[TaskItem] = []

        # Build compact floating pill UI
        self._build_pill()
        self._position_pill_initial()
        _apply_native_floating_style(self.root, rounded=True, no_activate=True)
        self._render_pill()
        self._update_pill_alpha()

        # Start Win32 IPC / POSIX signal handlers for `--toggle` and `--quit`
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

        # Start periodic non-blocking polling & gentle pulse loop
        self.root.after(int(POLL_INTERVAL_SEC * 1000), self._poll_tick)
        self.root.after(450, self._pulse_tick)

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
        # Use negative pixel sizes scaled cleanly by `self.scale` so HiDPI never double-scales fonts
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
        self.pill_canvas = tk.Canvas(
            self.root,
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
        """Return (left, top, right, bottom) usable desktop work area (excluding Windows taskbar)."""
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                rc = wintypes.RECT()
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):  # SPI_GETWORKAREA
                    return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
            except Exception:
                pass
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        return 0, 0, sw, sh - self._s(48)

    def _position_pill_initial(self) -> None:
        wl, wt, wr, wb = self._get_screen_work_area()
        pill_w = self._s(128)
        pill_h = self._s(24)
        saved_x = self.ui_state.get("x")
        saved_y = self.ui_state.get("y")
        if isinstance(saved_x, int) and isinstance(saved_y, int):
            x = max(wl + self._s(6), min(saved_x, wr - pill_w - self._s(6)))
            y = max(wt + self._s(6), min(saved_y, wb - pill_h - self._s(6)))
        else:
            # Default cleanly to bottom-right corner above the taskbar
            x = wr - pill_w - self._s(12)
            y = wb - pill_h - self._s(10)
        self.root.geometry(f"{pill_w}x{pill_h}+{x}+{y}")

    def _clamp_pill_to_screen(self, new_w: int, new_h: int) -> None:
        wl, wt, wr, wb = self._get_screen_work_area()
        cur_x = self.root.winfo_x()
        cur_y = self.root.winfo_y()
        cur_w = self.root.winfo_width() or new_w
        # Keep right-edge anchored when pill sits on the right half of the screen
        if cur_x + cur_w / 2 > (wl + wr) / 2:
            x = cur_x + (cur_w - new_w)
        else:
            x = cur_x
        x = max(wl + self._s(8), min(x, wr - new_w - self._s(8)))
        y = max(wt + self._s(8), min(cur_y, wb - new_h - self._s(8)))
        self.root.geometry(f"{new_w}x{new_h}+{x}+{y}")

    def _render_pill(self) -> None:
        c = self.c
        cv = self.pill_canvas
        cv.configure(bg=c["bg"])
        cv.delete("all")

        n_run = len(self.snapshot.running)
        n_bg = len(self.snapshot.background)
        n_unread = self.snapshot.unread_done_count
        has_active = (n_run + n_bg) > 0
        has_unread = n_unread > 0

        pad_x = self._s(8)
        h = self._s(24)
        cy = h // 2
        dot_r = self._s(3.2)

        # Build compact pill segments so the capsule stays sleek and unobtrusive
        segments: list[tuple[str, str, str, bool]] = []  # (kind, text, color, is_badge)
        if n_run > 0:
            segments.append(("run", f"{n_run} 运行", c["running"], False))
        if n_bg > 0:
            segments.append(("bg", f"{n_bg} 后台", c["bg_task"], False))
        if n_unread > 0:
            segments.append(("done", f"✓{n_unread}", c["done"], True))
        if not segments:
            segments.append(("idle", "空闲", c["text_sec"], False))

        # Measure total width tightly
        x = pad_x + self._s(8) + self._s(6)
        for idx, (_kind, text, _col, is_badge) in enumerate(segments):
            if idx > 0:
                x += self._s(9)
            tw = self.f_pill_sm.measure(text) if is_badge else self.f_pill.measure(text)
            if is_badge:
                x += tw + self._s(10)
            else:
                x += tw
        x += self._s(7) + self._s(8) + pad_x
        w = max(self._s(72), x)

        cur_w = self.root.winfo_width()
        cur_h = self.root.winfo_height()
        if abs(cur_w - w) > 2 or abs(cur_h - h) > 2:
            self._clamp_pill_to_screen(w, h)

        # Crisp hairline border (highlights emerald green when unread completions exist)
        border_col = c["border_unread"] if has_unread else c["border"]
        bw = self._s(1.2) if has_unread else 1
        cv.create_rectangle(
            bw // 2, bw // 2, w - 1 - bw // 2, h - 1 - bw // 2,
            outline=border_col,
            width=bw,
            fill=c["bg"],
        )

        # Leading status indicator dot (green highlight when unread done, gentle pulse when active)
        dx = pad_x + self._s(4)
        if has_unread:
            halo_r = dot_r + self._s(2.4 if (self.pulse_phase % 2 == 0) else 1.5)
            cv.create_oval(dx - halo_r, cy - halo_r, dx + halo_r, cy + halo_r, fill=c["done_soft"], outline="")
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["done"], outline="")
        elif n_run > 0:
            halo_r = dot_r + self._s(2.2 if (self.pulse_phase % 2 == 0) else 1.1)
            cv.create_oval(dx - halo_r, cy - halo_r, dx + halo_r, cy + halo_r, fill=c["running_soft"], outline="")
            cv.create_oval(dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r, fill=c["running"], outline="")
        elif n_bg > 0:
            halo_r = dot_r + self._s(2.0 if (self.pulse_phase % 2 == 0) else 1.0)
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
                cv.create_text(
                    cx + bw_pill // 2, cy, text=text, fill=c["done"], font=self.f_pill_sm, anchor="center"
                )
                cx += bw_pill
            else:
                tw = self.f_pill.measure(text)
                fg = col if has_active else c["text_sec"]
                cv.create_text(cx, cy, text=text, fill=fg, font=self.f_pill, anchor="w")
                cx += tw

        # Trailing chevron indicating expand/collapse state
        chev = "▴" if self.is_expanded else "▾"
        cv.create_text(w - pad_x - self._s(3), cy, text=chev, fill=c["text_muted"], font=self.f_pill_sm, anchor="center")

    @staticmethod
    def _draw_round_rect(cv: Any, x1: int, y1: int, x2: int, y2: int, r: int, **kwargs: Any) -> int:
        r = min(r, max(1, (x2 - x1) // 2), max(1, (y2 - y1) // 2))
        pts = [
            x1 + r, y1,
            x2 - r, y1,
            x2, y1, x2, y1 + r,
            x2, y2 - r,
            x2, y2, x2 - r, y2,
            x1 + r, y2,
            x1, y2, x1, y2 - r,
            x1, y1 + r,
            x1, y1, x1 + r, y1,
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
        try:
            self.root.attributes("-alpha", alpha)
        except Exception:
            pass

    # ---- Pill Mouse Events (Drag vs Click + Context Menu) -----------------
    def _on_pill_enter(self, _e: Any = None) -> None:
        self.is_hovering = True
        self._update_pill_alpha()

    def _on_pill_leave(self, _e: Any = None) -> None:
        self.is_hovering = False
        self._update_pill_alpha()

    def _on_pill_press(self, event: Any) -> None:
        self._drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())
        self._did_drag = False

    def _on_pill_drag(self, event: Any) -> None:
        if not self._drag_origin:
            return
        ox, oy, wx, wy = self._drag_origin
        dx = event.x_root - ox
        dy = event.y_root - oy
        if abs(dx) > 4 or abs(dy) > 4:
            self._did_drag = True
            if self.is_expanded:
                self._close_card()
            wl, wt, wr, wb = self._get_screen_work_area()
            w = self.root.winfo_width()
            h = self.root.winfo_height()
            nx = max(wl + 4, min(wx + dx, wr - w - 4))
            ny = max(wt + 4, min(wy + dy, wb - h - 4))
            self.root.geometry(f"+{nx}+{ny}")
            if self.toast_win is not None:
                self._position_toast_near_pill()

    def _on_pill_release(self, _event: Any) -> None:
        if self._did_drag:
            self.ui_state["x"] = int(self.root.winfo_x())
            self.ui_state["y"] = int(self.root.winfo_y())
            save_ui_state(self.ui_state)
        else:
            self._toggle_card()
        self._drag_origin = None
        self._did_drag = False

    def _on_pill_right_click(self, event: Any) -> None:
        tk = self.tk
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="展开 / 收起任务列表", command=self._toggle_card)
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
        menu.add_command(label="暂时隐藏浮窗（可在托盘恢复）", command=self._hide_hud)
        menu.add_separator()
        menu.add_command(label="退出任务监控", command=self._quit_app)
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
        self._render_pill()
        if self.is_expanded:
            self._render_card_contents()

    def _set_opacity_preset(self, preset: str) -> None:
        self.opacity_preset = preset
        self.ui_state["opacity"] = preset
        save_ui_state(self.ui_state)
        self._update_pill_alpha()
        if self.is_expanded and self.card_win is not None:
            try:
                self.card_win.attributes("-alpha", 0.88 if preset == "low" else (0.93 if preset == "medium" else 0.97))
            except Exception:
                pass

    def _reset_position(self) -> None:
        self.ui_state.pop("x", None)
        self.ui_state.pop("y", None)
        save_ui_state(self.ui_state)
        wl, wt, wr, wb = self._get_screen_work_area()
        w = self.root.winfo_width() or self._s(128)
        h = self.root.winfo_height() or self._s(24)
        x = wr - w - self._s(12)
        y = wb - h - self._s(10)
        self.root.geometry(f"+{x}+{y}")
        if self.is_expanded:
            self._position_card_near_pill()

    def _on_mark_all_read(self) -> None:
        self.engine.mark_all_read()
        self._render_pill()
        self._update_pill_alpha()
        if self.is_expanded:
            self._render_card_contents()

    # ---- Expandable Task Card ---------------------------------------------
    def _toggle_card(self) -> None:
        if self.is_expanded:
            self._close_card()
        else:
            self._open_card()

    def _open_card(self) -> None:
        self._dismiss_toast()
        self.is_expanded = True
        self._render_pill()
        self._update_pill_alpha()

        tk = self.tk
        if self.card_win is None or not self.card_win.winfo_exists():
            self.card_win = tk.Toplevel(self.root)
            self.card_win.overrideredirect(True)
            self.card_win.attributes("-topmost", True)
            self.card_win.bind("<Escape>", lambda _e: self._close_card())
            self.card_win.bind("<FocusOut>", self._on_card_focus_out)
        self._render_card_contents()
        self.card_win.deiconify()
        self._position_card_near_pill()
        _apply_native_floating_style(self.card_win, rounded=True, no_activate=False)
        card_alpha = 0.88 if self.opacity_preset == "low" else (0.93 if self.opacity_preset == "medium" else 0.97)
        try:
            self.card_win.attributes("-alpha", card_alpha)
            self.card_win.focus_force()
        except Exception:
            pass

    def _on_card_focus_out(self, _e: Any = None) -> None:
        if self._rebuilding_card:
            return
        # Collapse cleanly when user clicks away from the expanded card
        def _check() -> None:
            if self._rebuilding_card or not self.is_expanded or self.card_win is None:
                return
            try:
                focused = self.root.focus_get()
                if focused is None:
                    self._close_card()
            except Exception:
                self._close_card()

        self.root.after(150, _check)

    def _close_card(self) -> None:
        self.is_expanded = False
        if self.card_win is not None:
            try:
                self.card_win.withdraw()
            except Exception:
                pass
        self._render_pill()
        self._update_pill_alpha()

    def _render_card_contents(self) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        self._rebuilding_card = True
        try:
            self._render_card_contents_inner()
        finally:
            self._rebuilding_card = False

    def _render_card_contents_inner(self) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        tk = self.tk
        c = self.c
        for child in self.card_win.winfo_children():
            child.destroy()

        self.card_win.configure(bg=c["border"])
        outer = tk.Frame(self.card_win, bg=c["card_bg"], bd=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        # Header
        hdr = tk.Frame(outer, bg=c["card_bg"])
        hdr.pack(fill="x", padx=self._s(10), pady=(self._s(7), self._s(6)))
        tk.Label(hdr, text="Antigravity 任务监控", font=self.f_hdr, fg=c["text"], bg=c["card_bg"]).pack(side="left")

        close_lbl = tk.Label(hdr, text="✕", font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"], cursor="hand2")
        close_lbl.pack(side="right", padx=(self._s(6), 0))
        close_lbl.bind("<Button-1>", lambda _e: self._close_card())

        if self.snapshot.unread_done_count > 0:
            read_btn = tk.Label(
                hdr, text="全部已读", font=self.f_sub, fg=c["done"], bg=c["done_soft"],
                padx=self._s(6), pady=self._s(1), cursor="hand2",
            )
            read_btn.pack(side="right", padx=(0, self._s(4)))
            read_btn.bind("<Button-1>", lambda _e: self._on_mark_all_read())

        tk.Frame(outer, bg=c["divider"], height=1).pack(fill="x")

        # Scrollable body
        body_holder = tk.Frame(outer, bg=c["card_bg"])
        body_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(body_holder, bg=c["card_bg"], highlightthickness=0, bd=0)
        inner = tk.Frame(canvas, bg=c["card_bg"])
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        card_w = self._s(268)
        canvas.configure(width=card_w - 2)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        canvas.bind_all("<MouseWheel>", lambda e: self._on_card_wheel(canvas, e))
        canvas.pack(side="left", fill="both", expand=True)

        now = time.time()
        sections = [
            ("正在运行", self.snapshot.running, c["running"], c["running_soft"]),
            ("后台执行", self.snapshot.background, c["bg_task"], c["bg_task_soft"]),
            ("运行完毕", self.snapshot.done, c["done"], c["done_soft"]),
        ]

        total_rows = 0
        for sec_title, items, accent, accent_soft in sections:
            if not items:
                continue
            sec_hdr = tk.Frame(inner, bg=c["card_bg"])
            sec_hdr.pack(fill="x", padx=self._s(10), pady=(self._s(6), self._s(3)))
            tk.Label(sec_hdr, text=f"{sec_title}  ({len(items)})", font=self.f_sec, fg=accent, bg=c["card_bg"]).pack(side="left")

            for item in items:
                total_rows += 1
                self._build_task_row(inner, item, accent, accent_soft, now)

        if total_rows == 0:
            empty_msg = "当前没有正在运行或近期完成的任务" if self.snapshot.db_available else "尚未检测到 Antigravity 本地会话数据库"
            tk.Label(
                inner, text=empty_msg, font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"],
                pady=self._s(18),
            ).pack(fill="x")

        # Subtle footer
        tk.Frame(outer, bg=c["divider"], height=1).pack(fill="x")
        ftr = tk.Frame(outer, bg=c["card_bg"])
        ftr.pack(fill="x", padx=self._s(10), pady=(self._s(4), self._s(5)))
        tk.Label(
            ftr, text="点击直达 · 右键胶囊设置", font=self.f_sub, fg=c["text_muted"], bg=c["card_bg"]
        ).pack(side="left")

        inner.update_idletasks()
        req_h = inner.winfo_reqheight()
        max_body_h = self._s(290)
        canvas.configure(height=min(max(self._s(58), req_h + self._s(6)), max_body_h))
        self.card_win.update_idletasks()
        self._position_card_near_pill()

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

    def _build_task_row(self, parent: Any, item: TaskItem, accent: str, accent_soft: str, now: float) -> None:
        tk = self.tk
        c = self.c

        is_unread_done = item.state == "done" and item.is_unread
        row_bg = c["done_soft"] if is_unread_done else c["surface"]
        row = tk.Frame(parent, bg=row_bg, cursor="hand2")
        row.pack(fill="x", padx=self._s(8), pady=self._s(2))

        # Status dot / left accent
        dot_color = c["done"] if is_unread_done else (c["done_read"] if item.state == "done" else accent)
        bar = tk.Frame(row, bg=dot_color, width=self._s(2.5))
        bar.pack(side="left", fill="y")

        content = tk.Frame(row, bg=row_bg)
        content.pack(side="left", fill="both", expand=True, padx=self._s(7), pady=self._s(4.5))

        top_line = tk.Frame(content, bg=row_bg)
        top_line.pack(fill="x")
        title_lbl = tk.Label(
            top_line,
            text=_truncate_text(item.title, 20),
            font=self.f_title,
            fg=c["text"],
            bg=row_bg,
            anchor="w",
        )
        title_lbl.pack(side="left", fill="x", expand=True)

        time_str = (
            f"完成 {format_clock_time(item.completed_ts)}"
            if item.state == "done" and item.completed_ts > 0
            else format_relative_time(item.last_modified_ts, now)
        )
        time_lbl = tk.Label(
            top_line,
            text=time_str,
            font=self.f_sub,
            fg=c["done"] if is_unread_done else c["text_muted"],
            bg=row_bg,
        )
        time_lbl.pack(side="right", padx=(self._s(6), 0))

        # Metadata subtitle line
        meta_parts: list[str] = []
        if item.project_name:
            meta_parts.append(item.project_name)
        if item.sub_running_count > 0:
            names_preview = ", ".join(item.sub_names[:2])
            if item.sub_running_count > 2:
                names_preview += f" 等{item.sub_running_count}个"
            meta_parts.append(f"+{item.sub_running_count} 子任务 ({names_preview})")
        elif item.state == "background":
            meta_parts.append("后台子任务 / 进程进行中")
        elif is_unread_done:
            meta_parts.append("刚刚运行完毕")
        elif item.step_count > 0:
            meta_parts.append(f"{item.step_count} 步")

        sub_lbl = None
        if meta_parts:
            sub_lbl = tk.Label(
                content,
                text=" · ".join(meta_parts),
                font=self.f_sub,
                fg=c["text_sec"],
                bg=row_bg,
                anchor="w",
            )
            sub_lbl.pack(fill="x", pady=(self._s(2), 0))

        # Bind click & hover across the whole row cleanly
        widgets = [row, content, top_line, title_lbl, time_lbl] + ([sub_lbl] if sub_lbl else [])

        def _set_bg(bg_col: str) -> None:
            for w in widgets:
                try:
                    w.configure(bg=bg_col)
                except Exception:
                    pass

        def _on_click(_e: Any) -> None:
            self._on_task_clicked(item)

        for w in widgets:
            w.bind("<Enter>", lambda _e: _set_bg(c["surface_hover"]))
            w.bind("<Leave>", lambda _e: _set_bg(row_bg))
            w.bind("<Button-1>", _on_click)

    def _position_card_near_pill(self) -> None:
        if self.card_win is None or not self.card_win.winfo_exists():
            return
        self.card_win.update_idletasks()
        cw = self.card_win.winfo_reqwidth()
        ch = self.card_win.winfo_reqheight()
        px = self.root.winfo_x()
        py = self.root.winfo_y()
        pw = self.root.winfo_width()
        ph = self.root.winfo_height()
        wl, wt, wr, wb = self._get_screen_work_area()
        gap = self._s(8)

        # Horizontal: align right edges if on right half, else align left edges
        if px + pw / 2 > (wl + wr) / 2:
            x = px + pw - cw
        else:
            x = px
        x = max(wl + self._s(8), min(x, wr - cw - self._s(8)))

        # Vertical: open upward if enough space above pill (or pill is in bottom half), else downward
        if py - gap - ch >= wt + self._s(6):
            y = py - gap - ch
        elif py + ph + gap + ch <= wb - self._s(6):
            y = py + ph + gap
        else:
            y = max(wt + self._s(8), wb - ch - self._s(8))

        self.card_win.geometry(f"{cw}x{ch}+{x}+{y}")

    def _on_task_clicked(self, item: TaskItem) -> None:
        if item.state == "done":
            self.engine.mark_read(item.conversation_id)
        self._close_card()
        self._dismiss_toast()
        self._render_pill()
        self._update_pill_alpha()

        # Run jump off the UI thread so the floating HUD never freezes
        threading.Thread(
            target=jump_to_conversation,
            args=(item.title, item.conversation_id),
            daemon=True,
        ).start()

    # ---- 2-Second Silent Lightweight Completion Toast ---------------------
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
        self._toast_item = item
        self._toast_hovering = False
        tk = self.tk
        c = self.c

        if self.toast_win is not None:
            try:
                self.toast_win.destroy()
            except Exception:
                pass
        self.toast_win = tk.Toplevel(self.root)
        self.toast_win.overrideredirect(True)
        self.toast_win.attributes("-topmost", True)
        self.toast_win.configure(bg=c["toast_border"])

        box = tk.Frame(self.toast_win, bg=c["toast_bg"], cursor="hand2")
        box.pack(fill="both", expand=True, padx=1, pady=1)

        # Emerald left accent stripe
        tk.Frame(box, bg=c["done"], width=self._s(3)).pack(side="left", fill="y")

        txt_box = tk.Frame(box, bg=c["toast_bg"])
        txt_box.pack(side="left", fill="both", expand=True, padx=self._s(8), pady=self._s(5))

        l1 = tk.Label(
            txt_box,
            text=f"✓ {_truncate_text(item.title, 18)}",
            font=self.f_toast_title,
            fg=c["text"],
            bg=c["toast_bg"],
            anchor="w",
        )
        l1.pack(fill="x")
        sub_txt = f"{item.project_name} · 已运行完毕" if item.project_name else "已运行完毕（点击直达）"
        l2 = tk.Label(txt_box, text=sub_txt, font=self.f_toast_sub, fg=c["done"], bg=c["toast_bg"], anchor="w")
        l2.pack(fill="x", pady=(self._s(1), 0))

        for w in (box, txt_box, l1, l2):
            w.bind("<Button-1>", lambda _e, it=item: self._on_task_clicked(it))
            w.bind("<Enter>", self._on_toast_enter)
            w.bind("<Leave>", self._on_toast_leave)

        self._position_toast_near_pill()
        _apply_native_floating_style(self.toast_win, rounded=True, no_activate=True)
        toast_alpha = 0.80 if self.opacity_preset == "low" else (0.88 if self.opacity_preset == "medium" else 0.94)
        try:
            self.toast_win.attributes("-alpha", toast_alpha)
        except Exception:
            pass
        self._schedule_toast_dismiss(TOAST_DURATION_MS)

    def _position_toast_near_pill(self) -> None:
        if self.toast_win is None or not self.toast_win.winfo_exists():
            return
        self.toast_win.update_idletasks()
        tw = max(self._s(176), self.toast_win.winfo_reqwidth())
        th = self.toast_win.winfo_reqheight()
        px = self.root.winfo_x()
        py = self.root.winfo_y()
        pw = self.root.winfo_width()
        ph = self.root.winfo_height()
        wl, wt, wr, wb = self._get_screen_work_area()
        gap = self._s(8)

        if px + pw / 2 > (wl + wr) / 2:
            x = px + pw - tw
        else:
            x = px
        x = max(wl + self._s(8), min(x, wr - tw - self._s(8)))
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
        self._toast_item = None

    def _snapshot_render_key(self, snap: TaskSnapshot) -> Any:
        return (
            snap.db_available,
            snap.unread_done_count,
            tuple((x.conversation_id, x.title, x.sub_running_count, x.step_count) for x in snap.running),
            tuple((x.conversation_id, x.title, x.sub_running_count) for x in snap.background),
            tuple((x.conversation_id, x.title, x.is_unread, int(x.completed_ts)) for x in snap.done),
        )

    # ---- Background Poll & Gentle Pulse Loops -----------------------------
    def _poll_tick(self) -> None:
        try:
            snap = self.engine.poll()
            self.snapshot = snap
            rkey = self._snapshot_render_key(snap)
            changed = rkey != self._last_render_key
            self._last_render_key = rkey
            if not self.is_hidden:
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

    def _pulse_tick(self) -> None:
        if not self.is_hidden:
            has_signal = (
                len(self.snapshot.running) > 0
                or len(self.snapshot.background) > 0
                or self.snapshot.unread_done_count > 0
            )
            if has_signal:
                self.pulse_phase = (self.pulse_phase + 1) % 2
                self._render_pill()
        self.root.after(650, self._pulse_tick)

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
        elif cmd == "toggle":
            if self.is_hidden:
                self._show_hud()
            else:
                self._hide_hud()

    def _hide_hud(self) -> None:
        self.is_hidden = True
        self._close_card()
        self._dismiss_toast()
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _show_hud(self) -> None:
        self.is_hidden = False
        try:
            self.root.deiconify()
            _apply_native_floating_style(self.root, rounded=True, no_activate=True)
            self._render_pill()
            self._update_pill_alpha()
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
# 7. CLI Entry Point (GUI + Headless `--once` / `--watch` + `--toggle` / `--quit`)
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

    if args.toggle:
        if _send_ipc_command("toggle"):
            return 0
    elif args.show:
        if _send_ipc_command("show"):
            return 0

    # Single-instance guard (if already running, just bring it visible and exit cleanly)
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
            if win32_mutex and k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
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

    app = FloatingTaskMonitorApp(agy_root=agy_root)
    app.run()
    _ = win32_mutex  # Keep mutex alive until exit
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
