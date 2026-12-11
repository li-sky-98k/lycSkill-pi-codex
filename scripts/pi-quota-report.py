#!/usr/bin/env python3
"""
pi-quota-report.py — Purely offline, read-only daily usage & official quota reconciliation tool.

Reads ONLY local files already produced by existing tools (zero network calls, zero auth/key access):
  1. ~/.pi/agent/pi-skill-ledger.jsonl & ~/.pi/agent/sessions/--pi-codex-orchestrator--/*.jsonl
  2. ~/.codex/sessions/**/*.jsonl (native Codex sessions)
  3. ~/.gemini/antigravity*/brain/*/.system_generated/logs/transcript*.jsonl (Antigravity Gemini)
  4. ~/.antigravity_cockpit/codex-quota-history-v1.sqlite & platform-quota-history-v1.sqlite (read-only)
"""

import argparse
import datetime
import glob
import json
import os
import sqlite3
import sys
from collections import defaultdict


HOME = os.path.expanduser("~")
DEFAULT_LEDGER = os.path.join(HOME, ".pi", "agent", "pi-skill-ledger.jsonl")
DEFAULT_PI_SESSIONS = os.path.join(HOME, ".pi", "agent", "sessions")
ORCH_SUBDIR = "--pi-codex-orchestrator--"
DEFAULT_CODEX_SESSIONS = os.path.join(HOME, ".codex", "sessions")
DEFAULT_AGY_DIRS = [
    os.path.join(HOME, ".gemini", "antigravity", "brain"),
    os.path.join(HOME, ".gemini", "antigravity-ide", "brain"),
    os.path.join(HOME, ".gemini", "antigravity-cli", "brain"),
]
DEFAULT_COCKPIT_DIR = os.path.join(HOME, ".antigravity_cockpit")


def parse_iso_local_day(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d")
    except Exception:
        if len(ts_str) >= 10 and ts_str[4] == "-" and ts_str[7] == "-":
            return ts_str[:10]
        return None


def fmt_tokens(n):
    n = int(n or 0)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def weighted_tokens(fresh_in, cache_read, out_tok):
    # Approximate relative billing weight: fresh input=1.0, cached input=0.1, output=5.0
    return float(fresh_in) * 1.0 + float(cache_read) * 0.1 + float(out_tok) * 5.0


def build_date_range(args):
    today = datetime.date.today()
    if args.date:
        d = datetime.date.fromisoformat(args.date)
        return d, d
    if args.start or args.end:
        start = datetime.date.fromisoformat(args.start) if args.start else (today - datetime.timedelta(days=args.days - 1))
        end = datetime.date.fromisoformat(args.end) if args.end else today
        if start > end:
            start, end = end, start
        return start, end
    days = max(1, int(args.days))
    return today - datetime.timedelta(days=days - 1), today


def iter_days(start_date, end_date):
    out = []
    cur = start_date
    while cur <= end_date:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += datetime.timedelta(days=1)
    return out


def load_pi_skill_data(start_s, end_s, start_epoch, ledger_path, pi_sessions_root):
    """Load pi-skill invocations from ledger + backfill any unlogged orchestrator session files."""
    daily = defaultdict(lambda: {
        "workers": 0,
        "turns": 0,
        "fresh_in": 0,
        "cache_read": 0,
        "output": 0,
        "reasoning": 0,
        "cost_usd": 0.0,
        "duration_sec": 0,
        "errors": 0,
        "by_role_thinking": defaultdict(lambda: {"workers": 0, "turns": 0, "fresh_in": 0, "cache_read": 0, "output": 0, "duration_sec": 0}),
        "by_caller": defaultdict(int),
        "by_project": defaultdict(lambda: {"workers": 0, "turns": 0, "fresh_in": 0, "output": 0}),
    })
    manual_pi = defaultdict(lambda: {"sessions": 0, "turns": 0, "fresh_in": 0, "cache_read": 0, "output": 0})

    seen_run_ids = set()
    seen_session_files = set()

    def add_record(day, caller, role, thinking, cwd, turns, fresh_in, cache_read, output, reasoning, cost_usd, duration_sec, exit_code):
        if not day or day < start_s or day > end_s:
            return
        d = daily[day]
        d["workers"] += 1
        d["turns"] += turns
        d["fresh_in"] += fresh_in
        d["cache_read"] += cache_read
        d["output"] += output
        d["reasoning"] += reasoning
        d["cost_usd"] += cost_usd
        d["duration_sec"] += duration_sec
        if exit_code not in (0, None):
            d["errors"] += 1
        rt_key = f"{role}/{thinking}"
        rt = d["by_role_thinking"][rt_key]
        rt["workers"] += 1
        rt["turns"] += turns
        rt["fresh_in"] += fresh_in
        rt["cache_read"] += cache_read
        rt["output"] += output
        rt["duration_sec"] += duration_sec
        d["by_caller"][caller or "direct"] += 1
        proj = os.path.basename(cwd.rstrip("/")) if cwd else "unknown"
        pr = d["by_project"][proj]
        pr["workers"] += 1
        pr["turns"] += turns
        pr["fresh_in"] += fresh_in
        pr["output"] += output

    # 1. Read ledger file
    if os.path.isfile(ledger_path):
        with open(ledger_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                rid = rec.get("run_id")
                sf = rec.get("session_file") or ""
                if rid and rid in seen_run_ids:
                    continue
                if rid:
                    seen_run_ids.add(rid)
                if sf:
                    seen_session_files.add(os.path.realpath(sf))
                day = parse_iso_local_day(rec.get("started_at") or rec.get("finished_at"))
                add_record(
                    day=day,
                    caller=rec.get("caller") or "direct",
                    role=rec.get("role") or "unknown",
                    thinking=rec.get("thinking") or "unknown",
                    cwd=rec.get("cwd") or "",
                    turns=int(rec.get("turns") or 0),
                    fresh_in=int(rec.get("input_tokens") or 0),
                    cache_read=int(rec.get("cache_read_tokens") or 0),
                    output=int(rec.get("output_tokens") or 0),
                    reasoning=int(rec.get("reasoning_tokens") or 0),
                    cost_usd=float(rec.get("cost_usd") or 0.0),
                    duration_sec=int(rec.get("duration_sec") or 0),
                    exit_code=rec.get("exit_code"),
                )

    # 2. Scan orchestrator session dir to backfill any killed/unlogged runs
    orch_dir = os.path.join(pi_sessions_root, ORCH_SUBDIR)
    if os.path.isdir(orch_dir):
        for p in glob.glob(os.path.join(orch_dir, "*.jsonl")):
            try:
                if os.path.getmtime(p) < start_epoch - 86400:
                    continue
            except OSError:
                continue
            rp = os.path.realpath(p)
            if rp in seen_session_files:
                continue
            run_id = ""
            caller, role, thinking = "direct", "unknown", "unknown"
            cwd = ""
            day = None
            turns = fresh_in = cache_read = output = reasoning = 0
            cost_usd = 0.0
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        t = obj.get("type")
                        if t == "session":
                            cwd = obj.get("cwd") or cwd
                            if not day:
                                day = parse_iso_local_day(obj.get("timestamp"))
                        elif t == "session_info":
                            nm = obj.get("name") or ""
                            if nm.startswith("pi-orch|"):
                                parts = nm.split("|")
                                if len(parts) >= 5:
                                    run_id, caller, role, thinking = parts[1], parts[2], parts[3], parts[4]
                        elif t == "message":
                            msg = obj.get("message")
                            if isinstance(msg, dict) and msg.get("role") == "assistant":
                                usage = msg.get("usage")
                                if isinstance(usage, dict):
                                    turns += 1
                                    fresh_in += int(usage.get("input") or 0)
                                    cache_read += int(usage.get("cacheRead") or 0)
                                    output += int(usage.get("output") or 0)
                                    reasoning += int(usage.get("reasoning") or 0)
                                    cost = usage.get("cost")
                                    if isinstance(cost, dict):
                                        cost_usd += float(cost.get("total") or 0.0)
                                    if not day:
                                        day = parse_iso_local_day(obj.get("timestamp"))
            except OSError:
                continue
            if run_id and run_id in seen_run_ids:
                continue
            if run_id:
                seen_run_ids.add(run_id)
            if turns > 0 or run_id:
                add_record(day, caller, role, thinking, cwd, turns, fresh_in, cache_read, output, reasoning, cost_usd, 0, 0)

    # 3. Also scan manual (non-orchestrator) pi sessions for openai-codex usage
    if os.path.isdir(pi_sessions_root):
        for entry in os.listdir(pi_sessions_root):
            if entry == ORCH_SUBDIR:
                continue
            sub = os.path.join(pi_sessions_root, entry)
            if not os.path.isdir(sub):
                continue
            for p in glob.glob(os.path.join(sub, "*.jsonl")):
                try:
                    if os.path.getmtime(p) < start_epoch - 86400:
                        continue
                except OSError:
                    continue
                session_days = set()
                try:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if "openai-codex" not in line or '"usage"' not in line:
                                continue
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            msg = obj.get("message")
                            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                                continue
                            if msg.get("provider") != "openai-codex":
                                continue
                            day = parse_iso_local_day(obj.get("timestamp"))
                            if not day or day < start_s or day > end_s:
                                continue
                            usage = msg.get("usage")
                            if not isinstance(usage, dict):
                                continue
                            m = manual_pi[day]
                            m["turns"] += 1
                            m["fresh_in"] += int(usage.get("input") or 0)
                            m["cache_read"] += int(usage.get("cacheRead") or 0)
                            m["output"] += int(usage.get("output") or 0)
                            session_days.add(day)
                except OSError:
                    continue
                for d in session_days:
                    manual_pi[d]["sessions"] += 1

    return daily, manual_pi


def load_native_codex_data(start_s, end_s, start_epoch, codex_sessions_root):
    """Parse ~/.codex/sessions/**/*.jsonl with deduplicated token_count events and unified fresh_in semantics."""
    daily = defaultdict(lambda: {"turns": 0, "fresh_in": 0, "cache_read": 0, "output": 0, "reasoning": 0})
    if not os.path.isdir(codex_sessions_root):
        return daily

    for root, _, files in os.walk(codex_sessions_root):
        for fn in files:
            if not fn.endswith(".jsonl"):
                continue
            p = os.path.join(root, fn)
            try:
                if os.path.getmtime(p) < start_epoch - 86400:
                    continue
            except OSError:
                continue
            last_cum_total = -1
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if "token_count" not in line or "last_token_usage" not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        payload = obj.get("payload")
                        if not isinstance(payload, dict) or payload.get("type") != "token_count":
                            continue
                        info = payload.get("info")
                        if not isinstance(info, dict):
                            continue
                        tot_info = info.get("total_token_usage") or {}
                        cum_total = int(tot_info.get("total_tokens") or 0)
                        if cum_total <= last_cum_total:
                            continue
                        last_cum_total = cum_total
                        lu = info.get("last_token_usage")
                        if not isinstance(lu, dict):
                            continue
                        day = parse_iso_local_day(obj.get("timestamp"))
                        if not day or day < start_s or day > end_s:
                            continue
                        raw_in = int(lu.get("input_tokens") or 0)
                        cached = int(lu.get("cached_input_tokens") or 0)
                        fresh = max(0, raw_in - cached)
                        outp = int(lu.get("output_tokens") or 0)
                        reas = int(lu.get("reasoning_output_tokens") or 0)
                        d = daily[day]
                        d["turns"] += 1
                        d["fresh_in"] += fresh
                        d["cache_read"] += cached
                        d["output"] += outp
                        d["reasoning"] += reas
            except OSError:
                continue
    return daily


def load_antigravity_data(start_s, end_s, start_epoch, agy_dirs):
    """Parse Antigravity transcript_full.jsonl for Gemini turns/tokens and top-level run-pi*.sh command counts."""
    gemini_daily = defaultdict(lambda: {
        "turns": 0,
        "fresh_in": 0,
        "cache_read": 0,
        "output": 0,
        "by_model": defaultdict(lambda: {"turns": 0, "fresh_in": 0, "cache_read": 0, "output": 0}),
    })
    pi_cmds_daily = defaultdict(lambda: defaultdict(int))

    seen_files = set()
    for base in agy_dirs:
        if not os.path.isdir(base):
            continue
        pattern = os.path.join(base, "*", ".system_generated", "logs", "transcript_full.jsonl")
        for p in glob.glob(pattern):
            rp = os.path.realpath(p)
            if rp in seen_files:
                continue
            seen_files.add(rp)
            try:
                if os.path.getmtime(p) < start_epoch - 86400:
                    continue
            except OSError:
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if "PLANNER_RESPONSE" not in line and "run-pi" not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        day = parse_iso_local_day(obj.get("created_at") or obj.get("timestamp"))
                        if not day or day < start_s or day > end_s:
                            continue
                        if obj.get("type") == "PLANNER_RESPONSE":
                            model = str(obj.get("model") or "unknown")
                            inp = int(obj.get("input_tokens") or 0)
                            cread = int(obj.get("cache_read_tokens") or 0)
                            outp = int(obj.get("output_tokens") or 0)
                            if inp > 0 or cread > 0 or outp > 0:
                                g = gemini_daily[day]
                                g["turns"] += 1
                                g["fresh_in"] += inp
                                g["cache_read"] += cread
                                g["output"] += outp
                                m = g["by_model"][model]
                                m["turns"] += 1
                                m["fresh_in"] += inp
                                m["cache_read"] += cread
                                m["output"] += outp
                        tcs = obj.get("tool_calls")
                        if isinstance(tcs, list):
                            for tc in tcs:
                                if not isinstance(tc, dict):
                                    continue
                                if tc.get("name") != "run_command":
                                    continue
                                tc_args = tc.get("args")
                                cmd = str(tc_args.get("CommandLine") or "") if isinstance(tc_args, dict) else ""
                                if "run-pi" not in cmd:
                                    continue
                                if "--dry-run" in cmd or "bash -n" in cmd or " --help" in cmd:
                                    continue
                                for script in ("run-pi-swarm.sh", "run-pi-queue.sh", "run-pi-loop.sh", "run-pi.sh"):
                                    if script in cmd:
                                        pi_cmds_daily[day][script] += 1
                                        break
            except OSError:
                continue

    return gemini_daily, pi_cmds_daily


def load_cockpit_quotas(start_s, end_s, start_epoch, cockpit_dir):
    """Read official quota snapshots from Cockpit SQLite databases in strict read-only mode."""
    codex_daily = defaultdict(lambda: {"weekly": 0.0, "5h": 0.0})
    codex_latest = None
    gemini_daily = defaultdict(lambda: {"5h": 0.0, "weekly": 0.0, "3p_weekly": 0.0})
    gemini_latest = {}

    cutoff_ms = int((start_epoch - 2 * 86400) * 1000)

    # 1. Codex quota history
    cq_db = os.path.join(cockpit_dir, "codex-quota-history-v1.sqlite")
    if os.path.isfile(cq_db):
        try:
            conn = sqlite3.connect(f"file:{cq_db}?mode=ro", uri=True, timeout=3.0)
            cur = conn.cursor()
            rows = cur.execute(
                """
                SELECT identity, observed_at, short_remaining, weekly_remaining
                FROM quota_samples
                WHERE observed_at >= ?
                ORDER BY identity, observed_at ASC
                """,
                (cutoff_ms,),
            ).fetchall()
            latest_row = cur.execute(
                "SELECT observed_at, short_remaining, weekly_remaining FROM quota_samples ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
            conn.close()

            if latest_row:
                codex_latest = {
                    "observed_at": datetime.datetime.fromtimestamp(latest_row[0] / 1000).strftime("%Y-%m-%d %H:%M"),
                    "short_remaining": latest_row[1],
                    "weekly_remaining": latest_row[2],
                }

            by_ident = defaultdict(list)
            for ident, ts, s_rem, w_rem in rows:
                by_ident[ident].append((ts, s_rem, w_rem))

            for ident, pts in by_ident.items():
                # Filter single-point 100% fallback spikes for weekly
                w_pts = [(ts, w) for ts, _, w in pts if w is not None]
                filtered_w = []
                for i, (ts, w) in enumerate(w_pts):
                    if w == 100 and 0 < i < len(w_pts) - 1:
                        prev_w = w_pts[i - 1][1]
                        next_w = w_pts[i + 1][1]
                        if prev_w < 85 and next_w <= prev_w:
                            continue
                    filtered_w.append((ts, w))
                for i in range(1, len(filtered_w)):
                    ts, w = filtered_w[i]
                    pw = filtered_w[i - 1][1]
                    if w < pw:
                        day = datetime.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
                        if start_s <= day <= end_s:
                            codex_daily[day]["weekly"] += float(pw - w)

                s_pts = [(ts, s) for ts, s, _ in pts if s is not None]
                for i in range(1, len(s_pts)):
                    ts, s = s_pts[i]
                    ps = s_pts[i - 1][1]
                    if s < ps:
                        day = datetime.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
                        if start_s <= day <= end_s:
                            codex_daily[day]["5h"] += float(ps - s)
        except Exception:
            pass

    # 2. Platform (Antigravity Gemini) quota history
    pq_db = os.path.join(cockpit_dir, "platform-quota-history-v1.sqlite")
    if os.path.isfile(pq_db):
        try:
            conn = sqlite3.connect(f"file:{pq_db}?mode=ro", uri=True, timeout=3.0)
            cur = conn.cursor()
            rows = cur.execute(
                """
                SELECT account_id, metric, observed_at, remaining, reset_at
                FROM quota_observations
                WHERE observed_at >= ?
                  AND platform = 'antigravity'
                  AND metric IN ('gemini-5h', 'gemini-weekly', '3p-weekly')
                ORDER BY account_id, metric, observed_at ASC
                """,
                (cutoff_ms,),
            ).fetchall()

            # Latest snapshot per metric (from most recent observed_at)
            for metric in ("gemini-5h", "gemini-weekly", "3p-weekly"):
                lr = cur.execute(
                    """
                    SELECT observed_at, remaining
                    FROM quota_observations
                    WHERE platform = 'antigravity' AND metric = ? AND remaining IS NOT NULL
                    ORDER BY observed_at DESC LIMIT 1
                    """,
                    (metric,),
                ).fetchone()
                if lr:
                    gemini_latest[metric] = {
                        "observed_at": datetime.datetime.fromtimestamp(lr[0] / 1000).strftime("%Y-%m-%d %H:%M"),
                        "remaining": lr[1],
                    }
            conn.close()

            # Strictly group by (account_id, metric, reset_at) to eliminate account-switch false drops
            prev = {}
            for acct, metric, ts, rem, rst in rows:
                if rem is None or not rst:
                    continue
                key = (acct, metric, rst)
                day = datetime.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
                if key in prev and rem < prev[key]:
                    if start_s <= day <= end_s:
                        if metric == "gemini-5h":
                            gemini_daily[day]["5h"] += float(prev[key] - rem)
                        elif metric == "gemini-weekly":
                            gemini_daily[day]["weekly"] += float(prev[key] - rem)
                        elif metric == "3p-weekly":
                            gemini_daily[day]["3p_weekly"] += float(prev[key] - rem)
                prev[key] = rem
        except Exception:
            pass

    return codex_daily, codex_latest, gemini_daily, gemini_latest


def print_table(headers, rows, alignments=None):
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(str(cell)))

    def pad(text, width, align):
        text = str(text)
        extra = max(0, width - display_width(text))
        if align == "r":
            return (" " * extra) + text
        return text + (" " * extra)

    aligns = alignments or (["l"] * len(headers))
    sep = "-+-".join("-" * w for w in widths)
    print(" | ".join(pad(h, widths[i], aligns[i]) for i, h in enumerate(headers)))
    print(sep)
    for row in rows:
        print(" | ".join(pad(row[i], widths[i], aligns[i]) for i in range(len(headers))))


def display_width(s):
    w = 0
    for ch in str(s):
        o = ord(ch)
        if (
            0x4E00 <= o <= 0x9FFF
            or 0x3000 <= o <= 0x303F
            or 0xFF00 <= o <= 0xFFEF
            or 0x3400 <= o <= 0x4DBF
        ):
            w += 2
        else:
            w += 1
    return w


def main():
    parser = argparse.ArgumentParser(
        description="Offline daily reconciliation report for pi-skill Codex & Antigravity Gemini usage and official quotas."
    )
    parser.add_argument("--days", type=int, default=7, help="Number of recent days to include (default: 7)")
    parser.add_argument("--date", help="Inspect a single specific date (YYYY-MM-DD)")
    parser.add_argument("--from", dest="start", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="end", help="End date (YYYY-MM-DD)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON instead of terminal tables")
    args = parser.parse_args()

    start_date, end_date = build_date_range(args)
    days = iter_days(start_date, end_date)
    start_s, end_s = days[0], days[-1]
    start_epoch = datetime.datetime(start_date.year, start_date.month, start_date.day).timestamp()

    pi_daily, manual_pi = load_pi_skill_data(start_s, end_s, start_epoch, DEFAULT_LEDGER, DEFAULT_PI_SESSIONS)
    codex_daily_tok = load_native_codex_data(start_s, end_s, start_epoch, DEFAULT_CODEX_SESSIONS)
    gemini_daily_tok, pi_cmds_daily = load_antigravity_data(start_s, end_s, start_epoch, DEFAULT_AGY_DIRS)
    codex_q, codex_latest, gemini_q, gemini_latest = load_cockpit_quotas(start_s, end_s, start_epoch, DEFAULT_COCKPIT_DIR)

    summary_rows = []
    for day in reversed(days):
        pi = pi_daily[day]
        mp = manual_pi[day]
        cx = codex_daily_tok[day]
        gm = gemini_daily_tok[day]
        pc = pi_cmds_daily[day]
        cq = codex_q[day]
        gq = gemini_q[day]

        top_cmds = sum(pc.values())
        pi_w = weighted_tokens(pi["fresh_in"], pi["cache_read"], pi["output"])
        mp_w = weighted_tokens(mp["fresh_in"], mp["cache_read"], mp["output"])
        cx_w = weighted_tokens(cx["fresh_in"], cx["cache_read"], cx["output"])
        total_cx_w = pi_w + mp_w + cx_w

        codex_week_pct = cq["weekly"]
        if pi["workers"] > 0 and total_cx_w > 0 and codex_week_pct > 0:
            pi_est_pct = codex_week_pct * (pi_w / total_cx_w)
            native_est_pct = codex_week_pct * ((cx_w + mp_w) / total_cx_w)
            codex_split_str = f"{codex_week_pct:.0f}% (pi≈{pi_est_pct:.1f}%)"
        elif codex_week_pct > 0:
            codex_split_str = f"{codex_week_pct:.0f}% (历史缺pi明细)" if top_cmds > 0 and pi["workers"] == 0 else f"{codex_week_pct:.0f}%"
        else:
            codex_split_str = "0%"

        summary_rows.append({
            "date": day,
            "pi_top_cmds": top_cmds,
            "pi_top_cmds_detail": dict(pc),
            "pi_workers": pi["workers"],
            "pi_turns": pi["turns"],
            "pi_fresh_in": pi["fresh_in"],
            "pi_cache_read": pi["cache_read"],
            "pi_output": pi["output"],
            "manual_pi_turns": mp["turns"],
            "native_codex_turns": cx["turns"],
            "native_codex_fresh_in": cx["fresh_in"],
            "native_codex_cache_read": cx["cache_read"],
            "native_codex_output": cx["output"],
            "codex_weekly_quota_pct": round(codex_week_pct, 2),
            "codex_5h_quota_pct": round(cq["5h"], 2),
            "codex_split_display": codex_split_str,
            "gemini_turns": gm["turns"],
            "gemini_fresh_in": gm["fresh_in"],
            "gemini_cache_read": gm["cache_read"],
            "gemini_output": gm["output"],
            "gemini_5h_quota_pct": round(gq["5h"], 2),
            "gemini_weekly_quota_pct": round(gq["weekly"], 2),
            "third_party_weekly_quota_pct": round(gq["3p_weekly"], 2),
        })

    if args.json:
        out = {
            "range": {"from": start_s, "to": end_s},
            "latest_quota_snapshot": {"codex": codex_latest, "gemini": gemini_latest},
            "daily": summary_rows,
            "pi_skill_breakdown": {
                day: {
                    "by_role_thinking": dict(pi_daily[day]["by_role_thinking"]),
                    "by_caller": dict(pi_daily[day]["by_caller"]),
                    "by_project": dict(pi_daily[day]["by_project"]),
                }
                for day in reversed(days)
                if pi_daily[day]["workers"] > 0
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    print(f"=== Pi Skill / Codex / Gemini 每日用量与官方额度对账单 ({start_s} ~ {end_s}) ===")
    print("数据源: 纯离线只读本机日志 (pi-skill-ledger + pi/codex/antigravity sessions + Cockpit Quota SQLite)\n")

    # Latest remaining quota banner
    parts = []
    if codex_latest:
        w_rem = codex_latest["weekly_remaining"]
        s_rem = codex_latest["short_remaining"]
        s_txt = f" / 5h余 {s_rem}%" if s_rem is not None else ""
        parts.append(f"Codex 周额度剩余 {w_rem}%{s_txt} (采样 {codex_latest['observed_at']})")
    if "gemini-weekly" in gemini_latest:
        gw = gemini_latest["gemini-weekly"]
        g5 = gemini_latest.get("gemini-5h")
        g5_txt = f" / 5h余 {g5['remaining']}%" if g5 else ""
        parts.append(f"Gemini 周额度剩余 {gw['remaining']}%{g5_txt} (采样 {gw['observed_at']})")
    if parts:
        print("当前余额快照: " + "  |  ".join(parts) + "\n")

    headers = [
        "日期",
        "pi命令/进程/轮次",
        "pi Token(新In/Cache/Out)",
        "原生Codex轮次(新In/Out)",
        "Codex周额度消耗",
        "Gemini轮次(新In/Out)",
        "Gemini额度(5h/周)",
    ]
    tbl = []
    for r in summary_rows:
        pi_cnt = f"{r['pi_top_cmds']} / {r['pi_workers']} / {r['pi_turns']}"
        if r["pi_workers"] > 0:
            pi_tok = f"{fmt_tokens(r['pi_fresh_in'])}/{fmt_tokens(r['pi_cache_read'])}/{fmt_tokens(r['pi_output'])}"
        elif r["manual_pi_turns"] > 0:
            pi_tok = f"(手动pi {r['manual_pi_turns']}轮)"
        elif r["pi_top_cmds"] > 0:
            pi_tok = "(旧--no-session未录)"
        else:
            pi_tok = "-"

        cx_txt = (
            f"{r['native_codex_turns']} ({fmt_tokens(r['native_codex_fresh_in'])}/{fmt_tokens(r['native_codex_output'])})"
            if r["native_codex_turns"] > 0
            else "0"
        )
        gm_txt = (
            f"{r['gemini_turns']} ({fmt_tokens(r['gemini_fresh_in'])}/{fmt_tokens(r['gemini_output'])})"
            if r["gemini_turns"] > 0
            else "0"
        )
        gq_txt = f"{r['gemini_5h_quota_pct']:.0f}% / {r['gemini_weekly_quota_pct']:.0f}%"
        if r["third_party_weekly_quota_pct"] > 0:
            gq_txt += f" (+3p {r['third_party_weekly_quota_pct']:.0f}%)"

        tbl.append([r["date"], pi_cnt, pi_tok, cx_txt, r["codex_split_display"], gm_txt, gq_txt])

    print_table(headers, tbl, ["l", "r", "r", "r", "r", "r", "r"])

    # Aggregate pi-skill breakdown across range
    agg_rt = defaultdict(lambda: {"workers": 0, "turns": 0, "fresh_in": 0, "cache_read": 0, "output": 0, "duration_sec": 0})
    agg_caller = defaultdict(int)
    agg_proj = defaultdict(lambda: {"workers": 0, "turns": 0, "fresh_in": 0, "output": 0})
    total_workers = 0
    for day in days:
        p = pi_daily[day]
        total_workers += p["workers"]
        for k, v in p["by_role_thinking"].items():
            a = agg_rt[k]
            for f in ("workers", "turns", "fresh_in", "cache_read", "output", "duration_sec"):
                a[f] += v[f]
        for k, v in p["by_caller"].items():
            agg_caller[k] += v
        for k, v in p["by_project"].items():
            a = agg_proj[k]
            for f in ("workers", "turns", "fresh_in", "output"):
                a[f] += v[f]

    print()
    if total_workers > 0:
        print(f"--- Pi Skill 精细台账明细 ({start_s} ~ {end_s}，共 {total_workers} 次 Worker 启动) ---")
        caller_summary = ", ".join(f"{k}={v}" for k, v in sorted(agg_caller.items(), key=lambda x: -x[1]))
        print(f"调用入口分布: {caller_summary}")
        rt_rows = []
        for k, v in sorted(agg_rt.items(), key=lambda x: (-x[1]["workers"], x[0])):
            rt_rows.append([
                k,
                str(v["workers"]),
                str(v["turns"]),
                fmt_tokens(v["fresh_in"]),
                fmt_tokens(v["cache_read"]),
                fmt_tokens(v["output"]),
                f"{v['duration_sec']}s",
            ])
        print_table(["角色/档位", "Worker次数", "模型轮次", "纯新Input", "CacheRead", "Output", "总耗时"], rt_rows, ["l", "r", "r", "r", "r", "r", "r"])
        if agg_proj:
            print()
            proj_rows = [
                [k, str(v["workers"]), str(v["turns"]), fmt_tokens(v["fresh_in"]), fmt_tokens(v["output"])]
                for k, v in sorted(agg_proj.items(), key=lambda x: (-x[1]["workers"], x[0]))
            ]
            print_table(["项目目录", "Worker次数", "模型轮次", "纯新Input", "Output"], proj_rows, ["l", "r", "r", "r", "r"])
    else:
        print("提示: 当前日期区间内尚未产生新的 pi-skill 台账记录；自下次调用 run-pi*.sh 起将自动精确记录每一笔 Worker 角色/档位与 Token。")

    print("\n口径说明:")
    print("  1. 「pi命令/进程/轮次」= Antigravity 顶层调用 run-pi*.sh 次数 / 实际启动 pi Worker 次数 / 底层模型 API Turns。")
    print("  2. 所有「新In」均已统一换算为不含缓存命中的纯新增 Input Token（已自动扣除 Codex 原生日志里混入的 cached_input_tokens）。")
    print("  3. 官方额度 % 来自 Cockpit 本地只读历史库，已过滤多账号切换伪降幅与单点 100% 采样毛刺；pi≈X% 为按加权 Token 占比拆算。")


if __name__ == "__main__":
    main()
