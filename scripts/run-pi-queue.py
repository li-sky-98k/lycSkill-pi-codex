#!/usr/bin/env python3
"""Pipelined & sequential batch queue (mode Q) for pi-codex-orchestrator.

Runs dependent tasks inside ONE isolated git worktree while overlapping independent
AI verification in a persistent read-only detached shadow worktree (Shadow Verify):

- Preflight: git worktree, attached non-protected branch, no staged/modified
  tracked files (pre-existing untracked files/symlinks are tolerated and never staged)
- Gate modes (`--verify-mode auto|shadow|sync` & per-task `"gate": "auto|shadow|sync"`):
  * `sync`: classic blocking `run-pi-loop.sh` per task (exec -> verify -> <=2+1 repairs)
  * `shadow`: mainline runs `exec` + fast mechanical `post_exec_cmd` (with 1 inline
    mechanical self-fix if `post_exec_cmd` fails), checks whitelist, commits `Ck`,
    and immediately starts task `k+1` with zero AI-verify wait. Concurrently, a
    background worker checks out `Ck` in a persistent read-only shadow worktree
    (mirroring pre-existing workspace symlinks & untracked dependency dirs like
    `node_modules`) and runs stateless `pi verify`:
      - `PASS`: archived seamlessly while mainline is already ahead
      - `FAIL` + `SEVERITY: LOCAL_DEFECT`: queued into Fix Ledger without interrupting
        mainline, then resolved in ONE consolidated batch-repair loop (with 2+1 lock)
        at the end of the queue
      - `FAIL` + `SEVERITY: CONTRACT_BREAKING` or `STATUS: BLOCKED`: immediately aborts
        downstream mainline execution to prevent snowball rework (never runs destructive
        git reset/clean)
  * `auto` (default): single-task / `--no-commit` queues use `sync`; multi-task queues
    use `sync` for `lane="red"` tasks that have downstream dependents (protecting core
    pricing/permission contracts) and `shadow` for all other tasks.
- Optional final module verify via `run-pi.sh --role verify`
- Real-time stderr events + out-of-repo `board.md` / `summary.json`
- `--start-from <task_id>` resumes from a precise checkpoint
"""

import argparse
import datetime
import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
SKILL_ROOT = os.path.realpath(os.path.dirname(SCRIPT_DIR))
DEFAULT_LOOP_SCRIPT = os.path.join(SCRIPT_DIR, "run-pi-loop.sh")
DEFAULT_VERIFY_SCRIPT = os.path.join(SCRIPT_DIR, "run-pi.sh")
PROTECTED_BRANCHES = ("main", "master")
ALLOWED_VERIFY_MODES = ("auto", "shadow", "sync")
UNTRACKED_DEP_DIR_NAMES = ("node_modules", ".venv", "venv", ".pnpm-store")
VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(PASS|FAIL)\s*$")
BLOCKED_RE = re.compile(r"^\s*STATUS:\s*BLOCKED\s*$")
SEVERITY_RE = re.compile(r"^\s*SEVERITY:\s*(CONTRACT_BREAKING|LOCAL_DEFECT)\s*$", re.IGNORECASE)
ANCHOR_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:ts|tsx|js|jsx|mjs|cjs|vue|css|scss|less|html|md|py|go|rs|java|kt|rb|php|cs|sql|sh|json|ya?ml)(?::[0-9]+|#L[0-9]+)"
)
NON_CONVERGING_HINT_RE = re.compile(
    r"(same root cause|identical root cause|同根因|同一根因|原地打转|outside whitelist|"
    r"out of whitelist|白名单外|超白名单|business ambiguity|口径歧义|业务歧义)",
    re.IGNORECASE,
)
TRANSIENT_ERR_RE = re.compile(
    r"(UPSTREAM_STALL_TIMEOUT|Request was aborted|This operation was aborted|"
    r"ECONNRESET|ETIMEDOUT|EAI_AGAIN|ECONNREFUSED|ENETUNREACH|EPIPE|socket hang up|"
    r"Client network socket disconnected|before secure TLS connection|TLS handshake|"
    r"SSL_ERROR|ERR_SSL|ERR_TLS|rate[ _-]?limit|overloaded|fetch failed|network error|"
    r"connection reset|upstream connect error|"
    r"(?:HTTP[/ ]?[0-9.]*\s+|status(?:\s+code)?[:= ]+)(?:429|502|503|504)\b|"
    r"\b(?:429|502|503|504)\s+(?:Too Many Requests|Bad Gateway|Service Unavailable|Gateway Timeout))",
    re.IGNORECASE,
)

THINKING_ORDER = ("off", "low", "medium", "high", "xhigh", "max")


def _load_swarm_helpers():
    path = os.path.join(SCRIPT_DIR, "run-pi-swarm.py")
    spec = importlib.util.spec_from_file_location("pi_swarm_helpers", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load helper module: {0}".format(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


H = _load_swarm_helpers()
QueueError = H.SwarmValidationError

_stderr_lock = threading.Lock()
_state_lock = threading.RLock()


def emit(line: str) -> None:
    with _stderr_lock:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


def die(msg: str, code: int = 1) -> None:
    sys.stderr.write("[run-pi-queue.py] ERROR: {0}\n".format(msg))
    sys.exit(code)


def escalate_thinking(level: str, cap: str = "xhigh") -> str:
    if level not in THINKING_ORDER:
        return level
    idx = THINKING_ORDER.index(level)
    cap_idx = THINKING_ORDER.index(cap) if cap in THINKING_ORDER else len(THINKING_ORDER) - 1
    if idx >= cap_idx:
        return level
    return THINKING_ORDER[min(idx + 1, cap_idx)]


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="run-pi-queue.sh",
        description="Run dependent pi tasks in one isolated worktree with optional async shadow verification (mode Q).",
    )
    p.add_argument("--manifest", required=True, help="Path to queue-manifest.json")
    p.add_argument("--cwd", default=None, help="Override manifest 'cwd' (isolated git worktree)")
    p.add_argument(
        "--verify-mode",
        default=None,
        help="Verification pipeline mode: 'auto' (default: shadow async verify + batch ledger repair, sync for red base tasks), 'shadow', or 'sync'",
    )
    p.add_argument(
        "--start-from",
        default=None,
        help="Resume from this task id (or 'final_verify' to run only final_verify; earlier tasks are skipped)",
    )
    p.add_argument(
        "--only-final-verify",
        action="store_true",
        help="Skip all tasks and run only manifest 'final_verify' (alias for --start-from final_verify)",
    )
    p.add_argument("--log-dir", default=None, help="Out-of-repo log dir (default: mktemp in $TMPDIR)")
    p.add_argument("--task-timeout", default="0", help="Per-task timeout seconds; 0 disables (default: 0)")
    p.add_argument(
        "--step-timeout",
        default="0",
        help="Per-step (single exec/verify) timeout seconds; 0 disables (default: 0)",
    )
    p.add_argument(
        "--stall-timeout",
        default=None,
        help="Upstream connection stall watchdog seconds passed to run-pi.sh / run-pi-loop.sh (default: 240 in run-pi.sh; 0 disables)",
    )
    p.add_argument(
        "--max-thinking",
        default="high",
        help="Default auto-escalation thinking ceiling for repair rounds (default: high; pass xhigh for red-lane core algorithm tasks)",
    )
    p.add_argument(
        "--transient-retries",
        default="1",
        help="Auto-retry count (0..2) per step on transient network/upstream errors like ECONNRESET/429/502-504 (default: 1)",
    )
    p.add_argument(
        "--retry-backoff",
        default="3.0",
        help="Seconds to sleep before a transient retry (default: 3.0)",
    )
    p.add_argument("--summary-lines", default="40", help="Passed to run-pi-loop.sh --summary-lines")
    p.add_argument(
        "--max-whitelist-files",
        default="auto",
        help="Max whitelist entries per task ('auto' uses lane cap red=4/yellow=6/green=10; '0' disables; default: auto)",
    )
    p.add_argument(
        "--converging-extra-repair",
        default="1",
        help="Allow +1 final converging micro-fix round (2+1 lock) when defects strictly decrease in-whitelist (0 or 1, default: 1)",
    )
    p.add_argument(
        "--no-commit",
        action="store_true",
        help="Do not auto-commit after each PASS (only valid for single-task queues)",
    )
    p.add_argument(
        "--allow-branch",
        action="append",
        default=[],
        help="Explicitly allow running on a protected branch name (repeatable)",
    )
    p.add_argument("--loop-script", default=DEFAULT_LOOP_SCRIPT, help=argparse.SUPPRESS)
    p.add_argument("--verify-script", default=DEFAULT_VERIFY_SCRIPT, help=argparse.SUPPRESS)
    p.add_argument("--dry-run", action="store_true", help="Validate everything and print the plan only")
    return p.parse_args(argv)


def git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return H.run_cmd(["git", "-C", cwd] + list(args))


def _task_has_downstream_dependents(tasks: List[Dict[str, Any]], idx: int) -> bool:
    cur = tasks[idx]
    tid = cur["id"]
    cur_wl = cur.get("repo_whitelist") or []
    for later in tasks[idx + 1 :]:
        deps = later.get("depends_on")
        # Implicit dependency when `depends_on` is omitted, explicit dependency if `tid in deps`,
        # or implicit file dependency when whitelists overlap.
        if deps is None or tid in deps:
            return True
        later_wl = later.get("repo_whitelist") or []
        if any(H.paths_overlap(w1, w2) for w1 in cur_wl for w2 in later_wl):
            return True
    return False


def resolve_task_gates(
    tasks: List[Dict[str, Any]],
    verify_mode: str,
    start_idx: int,
    no_commit: bool,
) -> None:
    active_count = max(0, len(tasks) - start_idx)
    for i, t in enumerate(tasks):
        has_dep = _task_has_downstream_dependents(tasks, i)
        t["has_downstream"] = has_dep
        if i < start_idx:
            t["resolved_gate"] = "skip"
            continue
        if no_commit or active_count <= 1:
            t["resolved_gate"] = "sync"
            continue
        raw_gate = t.get("gate", "auto")
        if raw_gate in ("sync", "shadow"):
            t["resolved_gate"] = raw_gate
        elif verify_mode in ("sync", "shadow"):
            t["resolved_gate"] = verify_mode
        else:
            # verify_mode == "auto" and gate == "auto"
            if t.get("lane") == "red" and has_dep:
                t["resolved_gate"] = "sync"
            else:
                t["resolved_gate"] = "shadow"


def load_manifest(
    args: argparse.Namespace,
    max_whitelist_files: Optional[int] = None,
    default_converging_extra: int = 1,
) -> Dict[str, Any]:
    mpath = os.path.abspath(os.path.expanduser(args.manifest))
    if not os.path.isfile(mpath):
        raise QueueError("Manifest file is missing: {0}".format(args.manifest))
    mdir = os.path.dirname(os.path.realpath(mpath))
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise QueueError("Invalid JSON in manifest: {0}".format(exc))
    if not isinstance(data, dict):
        raise QueueError("Manifest top-level JSON value must be an object")

    queue_id = data.get("queue_id", "queue")
    if not isinstance(queue_id, str) or not H.ID_RE.match(queue_id):
        raise QueueError("Invalid 'queue_id' ({0!r})".format(queue_id))

    manifest_vmode = data.get("verify_mode", "auto")
    if not isinstance(manifest_vmode, str) or manifest_vmode.strip().lower() not in ALLOWED_VERIFY_MODES:
        raise QueueError(
            "Invalid manifest 'verify_mode' ({0!r}); allowed {1}".format(
                manifest_vmode, ",".join(ALLOWED_VERIFY_MODES)
            )
        )
    eff_vmode = (args.verify_mode or manifest_vmode).strip().lower()
    if eff_vmode not in ALLOWED_VERIFY_MODES:
        raise QueueError(
            "Invalid --verify-mode '{0}'; allowed {1}".format(args.verify_mode, ",".join(ALLOWED_VERIFY_MODES))
        )

    raw_cwd = args.cwd or data.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd.strip():
        raise QueueError("A 'cwd' (isolated git worktree) is required via manifest or --cwd")
    cwd_abs = H.resolve_manifest_rel(raw_cwd.strip(), mdir)
    if not os.path.isdir(cwd_abs):
        raise QueueError("cwd does not exist: {0}".format(cwd_abs))
    cwd = os.path.realpath(cwd_abs)
    ginfo = H.git_probe(cwd)
    if ginfo is None:
        raise QueueError("cwd is not inside a git work tree: {0}".format(cwd))

    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise QueueError("Manifest 'tasks' must be a non-empty array")

    tasks: List[Dict[str, Any]] = []
    seen = set()
    for idx, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            raise QueueError("tasks[{0}] must be an object".format(idx))
        tid = raw.get("id")
        if not isinstance(tid, str) or not H.ID_RE.match(tid):
            raise QueueError("tasks[{0}].id ({1!r}) is invalid".format(idx, tid))
        if tid in seen:
            raise QueueError("Duplicate task id: {0}".format(tid))
        seen.add(tid)
        title = raw.get("title", tid)
        if not isinstance(title, str) or not title.strip():
            raise QueueError("Task '{0}' title must be a non-empty string".format(tid))
        for key in ("exec_prompt_file", "verify_prompt_file"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise QueueError("Task '{0}' missing valid '{1}'".format(tid, key))
        thinking = raw.get("thinking")
        if thinking not in H.ALLOWED_THINKING:
            raise QueueError("Task '{0}' invalid 'thinking' ({1!r})".format(tid, thinking))
        max_thinking = raw.get("max_thinking", args.max_thinking)
        if not isinstance(max_thinking, str) or max_thinking not in H.ALLOWED_THINKING:
            raise QueueError("Task '{0}' invalid 'max_thinking' ({1!r})".format(tid, max_thinking))
        if H.ALLOWED_THINKING.index(max_thinking) < H.ALLOWED_THINKING.index(thinking):
            max_thinking = thinking
        vthink = raw.get("verify_thinking", "high")
        if vthink not in H.ALLOWED_THINKING:
            raise QueueError("Task '{0}' invalid 'verify_thinking' ({1!r})".format(tid, vthink))
        role = raw.get("exec_role", "exec")
        if role not in H.ALLOWED_EXEC_ROLES:
            raise QueueError("Task '{0}' invalid 'exec_role' ({1!r})".format(tid, role))
        mr = raw.get("max_repairs", 2)
        if isinstance(mr, bool) or not isinstance(mr, int) or mr not in H.ALLOWED_MAX_REPAIRS:
            raise QueueError("Task '{0}' invalid 'max_repairs' ({1!r}); allowed 0,1,2".format(tid, mr))
        lane = raw.get("lane")
        if lane is not None:
            if not isinstance(lane, str) or lane.strip().lower() not in H.ALLOWED_LANES:
                raise QueueError(
                    "Task '{0}' invalid 'lane' ({1!r}); allowed {2}".format(tid, lane, ",".join(H.ALLOWED_LANES))
                )
            lane = lane.strip().lower()
        gate = raw.get("gate", "auto")
        if not isinstance(gate, str) or gate.strip().lower() not in ALLOWED_VERIFY_MODES:
            raise QueueError(
                "Task '{0}' invalid 'gate' ({1!r}); allowed {2}".format(tid, gate, ",".join(ALLOWED_VERIFY_MODES))
            )
        gate = gate.strip().lower()
        post_exec_cmd = raw.get("post_exec_cmd")
        if post_exec_cmd is not None and not isinstance(post_exec_cmd, str):
            raise QueueError("Task '{0}' 'post_exec_cmd' must be a string".format(tid))
        if isinstance(post_exec_cmd, str):
            post_exec_cmd = post_exec_cmd.strip() or None
        conv_extra = raw.get("converging_extra_repair", default_converging_extra)
        if isinstance(conv_extra, bool) or not isinstance(conv_extra, int) or conv_extra not in (0, 1):
            raise QueueError(
                "Task '{0}' invalid 'converging_extra_repair' ({1!r}); allowed 0,1".format(tid, conv_extra)
            )
        allow_large_wl = raw.get("allow_large_whitelist", False)
        if not isinstance(allow_large_wl, bool):
            raise QueueError("Task '{0}' 'allow_large_whitelist' must be a boolean".format(tid))
        deps_raw = raw.get("depends_on")
        deps: Optional[List[str]] = None
        if deps_raw is not None:
            if not isinstance(deps_raw, list) or any(not isinstance(d, str) for d in deps_raw):
                raise QueueError("Task '{0}' 'depends_on' must be an array of prior task ids".format(tid))
            deps = []
            for d in deps_raw:
                d_clean = d.strip()
                if d_clean not in seen or d_clean == tid:
                    raise QueueError(
                        "Task '{0}' 'depends_on' references unknown or non-prior task id '{1}'".format(tid, d)
                    )
                if d_clean not in deps:
                    deps.append(d_clean)
        wl_raw = raw.get("whitelist")
        if not isinstance(wl_raw, list) or not wl_raw:
            raise QueueError("Task '{0}' 'whitelist' must be a non-empty array".format(tid))
        wl = []
        for e in wl_raw:
            n = H.normalize_whitelist_entry(e, tid)
            if n not in wl:
                wl.append(n)
        H.validate_whitelist_granularity(tid, wl, lane, max_whitelist_files, allow_large_wl)
        prefix = ginfo["prefix"]
        repo_wl = [H.posixpath.normpath(prefix + w) if prefix else w for w in wl]
        tasks.append(
            {
                "id": tid,
                "title": title.strip(),
                "exec_prompt_file": H.validate_prompt_file(
                    H.resolve_manifest_rel(raw["exec_prompt_file"].strip(), mdir),
                    "Task '{0}' exec_prompt_file".format(tid),
                ),
                "verify_prompt_file": H.validate_prompt_file(
                    H.resolve_manifest_rel(raw["verify_prompt_file"].strip(), mdir),
                    "Task '{0}' verify_prompt_file".format(tid),
                ),
                "thinking": thinking,
                "max_thinking": max_thinking,
                "verify_thinking": vthink,
                "exec_role": role,
                "max_repairs": mr,
                "lane": lane,
                "gate": gate,
                "post_exec_cmd": post_exec_cmd,
                "converging_extra_repair": conv_extra,
                "allow_large_whitelist": allow_large_wl,
                "depends_on": deps,
                "provider": raw.get("provider") or None,
                "model": raw.get("model") or None,
                "whitelist": wl,
                "repo_whitelist": repo_wl,
            }
        )

    final_verify = None
    fv = data.get("final_verify")
    if fv is not None:
        if not isinstance(fv, dict) or not isinstance(fv.get("prompt_file"), str):
            raise QueueError("'final_verify' must be an object with 'prompt_file'")
        fthink = fv.get("thinking", "high")
        if fthink not in H.ALLOWED_THINKING:
            raise QueueError("Invalid final_verify.thinking ({0!r})".format(fthink))
        final_verify = {
            "prompt_file": H.validate_prompt_file(
                H.resolve_manifest_rel(fv["prompt_file"].strip(), mdir), "final_verify.prompt_file"
            ),
            "thinking": fthink,
        }

    only_fv = bool(args.only_final_verify) or (args.start_from == "final_verify")
    if args.only_final_verify and args.start_from not in (None, "final_verify"):
        raise QueueError("Cannot combine --only-final-verify with --start-from '{0}'".format(args.start_from))
    if only_fv:
        if final_verify is None:
            raise QueueError("--only-final-verify / --start-from final_verify requires 'final_verify' in the manifest")
    elif args.start_from is not None and args.start_from not in seen:
        raise QueueError("--start-from '{0}' is not a task id in the manifest (or 'final_verify')".format(args.start_from))
    if args.no_commit and len(tasks) > 1 and not only_fv:
        raise QueueError("--no-commit is only allowed for single-task queues (later tasks need a committed baseline)")

    return {
        "queue_id": queue_id,
        "manifest": os.path.realpath(mpath),
        "verify_mode": eff_vmode,
        "cwd": cwd,
        "toplevel": ginfo["toplevel"],
        "prefix": ginfo["prefix"],
        "tasks": tasks,
        "final_verify": final_verify,
    }


def preflight_git(q: Dict[str, Any], allow_branches: List[str]) -> Dict[str, str]:
    top = q["toplevel"]
    br = git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
    if br.returncode != 0 or not br.stdout.strip():
        raise QueueError("cwd is on a detached HEAD; check out a dedicated task branch first")
    branch = br.stdout.strip()
    if branch in PROTECTED_BRANCHES and branch not in allow_branches:
        raise QueueError("Refusing to run on protected branch '{0}' (use an isolated task branch/worktree)".format(branch))
    st = git(top, "status", "--porcelain=v1", "--untracked-files=no")
    if st.returncode != 0:
        raise QueueError("git status failed: {0}".format(st.stderr.strip()))
    dirty = [ln for ln in st.stdout.splitlines() if ln.strip()]
    if dirty:
        raise QueueError(
            "Tracked files are modified or staged; commit or stash them first:\n  " + "\n  ".join(dirty[:20])
        )
    head = git(top, "rev-parse", "HEAD").stdout.strip()
    return {"branch": branch, "head": head}


def resolve_log_dir(args: argparse.Namespace, q: Dict[str, Any]) -> str:
    protected = [("skill directory", SKILL_ROOT), ("git repository", q["toplevel"]), ("cwd", q["cwd"])]
    if args.log_dir:
        p = os.path.abspath(os.path.expanduser(args.log_dir))
        H.ensure_outside_protected_dirs(p, "--log-dir", protected)
        if args.dry_run:
            return p
        os.makedirs(p, exist_ok=True)
        return H.ensure_outside_protected_dirs(p, "--log-dir", protected)
    base = os.path.realpath(os.environ.get("TMPDIR") or "/tmp")
    for _, d in protected:
        if H.is_same_or_inside(base, d):
            base = os.path.realpath("/tmp")
            break
    if args.dry_run:
        return os.path.join(base, "pi-queue.XXXXXX")
    return os.path.realpath(tempfile.mkdtemp(prefix="pi-queue.", dir=base))


def _terminate_proc_group(proc: subprocess.Popen, grace_sec: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    for sig, wait_s in ((signal.SIGTERM, grace_sec), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        if wait_s is not None:
            try:
                proc.wait(timeout=wait_s)
                break
            except subprocess.TimeoutExpired:
                continue


class ActiveProcessTracker:
    """Thread-safe holder for an active subprocess group with TOCTOU-free abort termination."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._aborted_reason: Optional[str] = None

    def register_or_kill_if_aborted(self, proc: subprocess.Popen) -> bool:
        """Atomically register `proc`, or kill it immediately if abort was already triggered."""
        kill_now = False
        with self._lock:
            if self._aborted_reason is not None:
                kill_now = True
            else:
                self._proc = proc
        if kill_now:
            _terminate_proc_group(proc, grace_sec=1.0)
            return False
        return True

    def clear_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def abort_reason(self) -> Optional[str]:
        with self._lock:
            return self._aborted_reason

    def trigger_abort(self, reason: str) -> None:
        proc_to_kill = None
        with self._lock:
            if self._aborted_reason is None:
                self._aborted_reason = reason
            proc_to_kill = self._proc
        if proc_to_kill is not None:
            _terminate_proc_group(proc_to_kill, grace_sec=2.0)


def run_with_timeout(
    cmd: List[str],
    cwd: str,
    log_path: str,
    timeout: float,
    tracker: Optional[ActiveProcessTracker] = None,
) -> Tuple[int, bool]:
    H.check_no_symlink_target(log_path, os.path.basename(log_path))
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    if tracker is not None and tracker.abort_reason() is not None:
        with open(log_path, "w", encoding="utf-8") as lf:
            lf.write("[run-pi-queue.py] Skipped launch because abort is active: {0}\n".format(tracker.abort_reason()))
        return 130, False
    with open(log_path, "w", encoding="utf-8") as lf:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
        if tracker is not None:
            if not tracker.register_or_kill_if_aborted(proc):
                return proc.wait(), False
        try:
            return proc.wait(timeout=timeout if timeout > 0 else None), False
        except subprocess.TimeoutExpired:
            _terminate_proc_group(proc, grace_sec=3.0)
            return proc.wait(), True
        finally:
            if tracker is not None:
                tracker.clear_proc(proc)


def parse_verify_log(path: str) -> Dict[str, Any]:
    lines: List[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip("\r\n") for ln in f]
    blocked = any(BLOCKED_RE.match(ln) for ln in lines)
    nonempty = [ln for ln in lines if ln.strip()]
    verdicts = {m.group(1) for ln in lines for m in [VERDICT_RE.match(ln)] if m}
    verdict = None
    if nonempty and len(verdicts) == 1:
        m = VERDICT_RE.match(nonempty[-1])
        if m:
            verdict = m.group(1)
    severity = None
    for ln in lines:
        sm = SEVERITY_RE.match(ln)
        if sm:
            severity = sm.group(1).upper()
    anchors = set()
    for ln in lines:
        for am in ANCHOR_RE.findall(ln):
            anchors.add(am)
    has_non_converging_hint = any(NON_CONVERGING_HINT_RE.search(ln) for ln in lines)
    return {
        "blocked": blocked,
        "verdict": verdict,
        "severity": severity,
        "anchor_count": len(anchors),
        "non_converging_hint": has_non_converging_hint,
    }


def has_blocked_in_log(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for ln in f:
            if BLOCKED_RE.match(ln.rstrip("\r\n")):
                return True
    return False


def find_transient_error_reason(log_path: str, loop_dir: Optional[str] = None) -> Optional[str]:
    candidates = [log_path]
    if loop_dir and os.path.isdir(loop_dir):
        for name in sorted(os.listdir(loop_dir)):
            if name.endswith(".log"):
                candidates.append(os.path.join(loop_dir, name))
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    m = TRANSIENT_ERR_RE.search(ln)
                    if m:
                        return m.group(1)
        except OSError:
            continue
    return None


def count_loop_retries(log_path: str) -> int:
    if not log_path or not os.path.isfile(log_path):
        return 0
    cnt = 0
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if "[run-pi-loop.sh] RETRY " in ln:
                    cnt += 1
    except OSError:
        return 0
    return cnt


class ShadowWorktreeManager:
    """Manages a persistent read-only detached git worktree in log_dir for async shadow verification."""

    def __init__(self, toplevel: str, prefix: str, log_dir: str) -> None:
        self.toplevel = os.path.realpath(toplevel)
        self.prefix = prefix
        self.wt_top = os.path.join(log_dir, "shadow-worktree")
        self._initialized = False
        # Frozen preflight environment links: list of (rel_path, abs_target, points_inside_src)
        self._baseline_links: List[Tuple[str, str, bool]] = []

    @property
    def shadow_cwd(self) -> str:
        if self.prefix:
            return os.path.join(self.wt_top, self.prefix.rstrip("/"))
        return self.wt_top

    def capture_baseline_links(self) -> None:
        """Capture untracked symlinks & untracked real dependency dirs (e.g. node_modules) once at preflight."""
        ls_res = git(self.toplevel, "ls-files", "-z")
        tracked_files: Set[str] = set()
        tracked_dirs: Set[str] = set()
        if ls_res.returncode == 0 and ls_res.stdout:
            for raw_p in ls_res.stdout.split("\0"):
                if not raw_p:
                    continue
                norm_p = os.path.normpath(raw_p)
                tracked_files.add(norm_p)
                parent = os.path.dirname(norm_p)
                while parent and parent != ".":
                    tracked_dirs.add(parent)
                    parent = os.path.dirname(parent)

        prefix_depth = len([p for p in self.prefix.strip("/").split("/") if p]) if self.prefix else 0
        max_depth = 4 + prefix_depth
        discovered: List[Tuple[str, str, bool]] = []
        src_top = self.toplevel

        def _walk(cur_src: str, depth: int) -> None:
            if depth > max_depth:
                return
            try:
                entries = os.scandir(cur_src)
            except OSError:
                return
            with entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue
                    full_src = entry.path
                    rel = os.path.normpath(os.path.relpath(full_src, src_top))
                    if entry.is_symlink():
                        # Never mirror git-tracked symlinks as untracked baseline links
                        if rel in tracked_files:
                            continue
                        try:
                            raw_target = os.readlink(full_src)
                            abs_target = (
                                raw_target
                                if os.path.isabs(raw_target)
                                else os.path.abspath(os.path.join(os.path.dirname(full_src), raw_target))
                            )
                            inside = H.is_same_or_inside(abs_target, src_top)
                            discovered.append((rel, abs_target, inside))
                        except OSError:
                            continue
                    elif entry.is_dir(follow_symlinks=False):
                        # If this is a real untracked dependency directory (e.g. npm-installed node_modules),
                        # symlink the entire directory as one unit and DO NOT descend into `.bin`!
                        if entry.name in UNTRACKED_DEP_DIR_NAMES and rel not in tracked_dirs and rel not in tracked_files:
                            discovered.append((rel, os.path.realpath(full_src), False))
                            continue
                        _walk(full_src, depth + 1)

        _walk(src_top, 1)
        self._baseline_links = discovered

    def _apply_baseline_links(self) -> None:
        dst_top = os.path.realpath(self.wt_top)
        src_top = self.toplevel
        for rel, abs_target, inside in self._baseline_links:
            full_dst = os.path.join(dst_top, rel)
            if os.path.exists(full_dst) or os.path.islink(full_dst):
                continue
            try:
                if inside:
                    inner_rel = os.path.relpath(abs_target, src_top)
                    mapped = os.path.join(dst_top, inner_rel)
                    link_target = mapped if os.path.exists(mapped) else abs_target
                else:
                    link_target = abs_target
                os.makedirs(os.path.dirname(full_dst), exist_ok=True)
                os.symlink(link_target, full_dst)
            except OSError:
                continue

    def checkout_commit(self, commit_sha: str) -> None:
        if not self._initialized:
            if os.path.exists(self.wt_top):
                shutil.rmtree(self.wt_top, ignore_errors=True)
            res = git(self.toplevel, "worktree", "add", "--detach", self.wt_top, commit_sha)
            if res.returncode != 0:
                raise RuntimeError(
                    "Failed creating shadow worktree at {0}: {1}".format(
                        self.wt_top, (res.stderr or res.stdout).strip()
                    )
                )
            self._initialized = True
            self._apply_baseline_links()
        else:
            res = git(self.wt_top, "checkout", "--detach", "--force", commit_sha)
            if res.returncode != 0:
                raise RuntimeError(
                    "Failed switching shadow worktree to {0}: {1}".format(
                        commit_sha[:12], (res.stderr or res.stdout).strip()
                    )
                )
            self._apply_baseline_links()

    def cleanup(self) -> None:
        if not self._initialized and not os.path.exists(self.wt_top):
            return
        git(self.toplevel, "worktree", "remove", "--force", self.wt_top)
        if os.path.exists(self.wt_top):
            shutil.rmtree(self.wt_top, ignore_errors=True)
        git(self.toplevel, "worktree", "prune")
        self._initialized = False


def build_shadow_verify_prompt(
    orig_verify_prompt_path: str,
    task: Dict[str, Any],
    pre_head: str,
    commit_sha: str,
    shadow_cwd: str,
    out_prompt_path: str,
    prior_fail_reports: Optional[List[str]] = None,
) -> None:
    with open(orig_verify_prompt_path, "r", encoding="utf-8") as f:
        orig_text = f.read()

    wl_display = ", ".join(task["whitelist"])
    wl_quoted = " ".join('"{0}"'.format(w) for w in task["whitelist"])

    parts = [
        orig_text.rstrip(),
        "",
        "---",
        "## 独立影子工作区验收上下文与路径隔离硬约束（系统自动注入，优先级高于上方静态路径）",
        "- **【路径隔离最高优先级覆盖】**：上方原提示词中若写有主线工作目录绝对路径，请**一律忽略**！当前进程已位于**独立只读影子工作区** `{0}`（与主线开发工作区物理隔离）。所有文件读取（`read`/`grep`/`find`/`ls`）与 `bash` 命令**必须仅在当前工作目录 `{0}` 下以相对路径执行**，严禁 `cd` 或按绝对路径读取主线目录，且严禁修改或创建任何文件。".format(
            shadow_cwd
        ),
    ]

    if prior_fail_reports:
        parts += [
            "- 本次复验任务：`{0}`（{1}），当前集中修复快照提交：`{2}`（任务前基线：`{3}`）。".format(
                task["id"], task["title"], commit_sha[:12], pre_head[:12]
            ),
            "- **【集中消单复验 Git 范围重要说明】**：`{0}..{1}` 区间内同时包含队列中其他已授权任务的合法提交（各任务与集中修复的白名单已由编排器完成机械校验）。核查本任务代码变更时，请**务必带上本任务白名单路径过滤**执行：`git diff {0}..{1} -- {2}` 与 `git show --stat {1} -- {2}`；**严禁因区间内包含队列其他任务的合法提交而误判本任务白名单越界**。".format(
                pre_head[:12], commit_sha[:12], wl_quoted
            ),
            "",
            "### 复验轮（Round {0}）锁定球门硬约束".format(len(prior_fail_reports)),
            "- 本轮为集中返修后的复验轮，严格锁定核验范围：① 下方前序阻断项是否彻底修好、② 本轮修补是否引入新破坏或安全/越权回归、③ 本任务白名单（`{0}`）内格式与必跑命令是否通过。".format(
                wl_display
            ),
            "- 与前序阻断项无关且非本轮修补引入的假设性边缘建议，只写入「遗留风险与跨模块建议」，**严禁移动球门判 `VERDICT: FAIL` 或 `STATUS: BLOCKED`**。",
            "- 白名单内可由代码/测试直接修复的实现缺陷只准输出 `VERDICT: FAIL`，**严禁误打 `STATUS: BLOCKED`**。",
            "",
        ]
        for idx, rep in enumerate(prior_fail_reports):
            parts += [
                "#### 前序 Round {0} 独立 Verify 失败报告原文".format(idx),
                rep.strip(),
                "",
            ]
    else:
        if commit_sha == pre_head:
            parts += [
                "- 本次待验收任务：`{0}`（{1}）。注意：本任务在主线未产生任何文件修改（零新增提交，当前 `HEAD={2}`），**切勿将 `git show HEAD` 的前序提交误认为本任务改动**；请直接基于当前目录现有代码与必跑命令核验规格是否已满足。".format(
                    task["id"], task["title"], commit_sha[:12]
                ),
            ]
        else:
            parts += [
                "- 本次待验收任务：`{0}`（{1}），精确单任务提交范围：`{2}..{3}`。".format(
                    task["id"], task["title"], pre_head[:12], commit_sha[:12]
                ),
                "- 请使用 `git show --stat {0}` 与 `git diff {1}..{0}` 精确核查本任务的小粒度变更及白名单：`{2}`。".format(
                    commit_sha[:12], pre_head[:12], wl_display
                ),
            ]
        parts += [
            "- **若判定为 `VERDICT: FAIL`（且非真红线 `STATUS: BLOCKED`），必须在 `VERDICT: FAIL` 的上一行单独输出严重度分级标签（二选一）**：",
            "  - `SEVERITY: CONTRACT_BREAKING` —— 接口契约/共享类型签名错误、核心金额/税率/毛利/权限口径错误或基础结构崩溃，会导致依赖本任务的下游任务基于错误前提返工；",
            "  - `SEVERITY: LOCAL_DEFECT` —— 局部边界分支遗漏、提示文案偏差、定向单测覆盖不足等局部可修缺陷，不影响下游任务继续编写（将于队列收口集中修复）。",
            "- 白名单内规格明确的可修缺陷只准输出 `VERDICT: FAIL`，**严禁误打 `STATUS: BLOCKED`**。",
        ]
    parts.append("")
    H.atomic_write_text(out_prompt_path, "\n".join(parts))


def build_batch_repair_prompt(
    pending_items: List[Dict[str, Any]],
    merged_whitelist: List[str],
    round_idx: int,
    max_rounds: int,
    cwd: str,
    out_prompt_path: str,
) -> None:
    lines = [
        "你是本次队列收口集中消单工程师（pi Batch Ledger Executor），正在执行第 {0}/{1} 轮集中缺陷修复。".format(
            round_idx, max_rounds
        ),
        "",
        "## 工作区与红线约束",
        "- 工作目录：`{0}`".format(cwd),
        "- **严格合并文件白名单（严禁修改、重命名或创建以下列表之外的任何文件）**：",
    ]
    for w in merged_whitelist:
        lines.append("  - `{0}`".format(w))
    lines += [
        "- **最小整改原则**：仅针对下方各任务独立 Verifier 指出的具体阻断缺陷做精准修复与必要回归单测补齐，严禁顺带重构或破坏队列中已通过的其他逻辑。",
        "- 严禁执行 `git push`、`git reset --hard`、`git clean -fd` 或触碰生产数据。",
        "- 若发现必须修改白名单外文件、存在未拍板的业务口径歧义或受保护功能冲突，立即停止修改、保持工作区干净并在最后一行单独输出：`STATUS: BLOCKED`。",
        "",
        "## 待集中修复的任务账单与前序独立 Verify 报告原文（双盲，不含改码自述）",
    ]
    post_cmds = []
    for item in pending_items:
        rec = item["rec"]
        lines += [
            "",
            "### 任务 `{0}`：{1}".format(rec["id"], rec["title"]),
            "- 任务专属白名单：`{0}`".format(", ".join(rec["whitelist"])),
            "- 原执行规格文件参考：`{0}`".format(rec["exec_prompt_file"]),
        ]
        if rec.get("post_exec_cmd"):
            post_cmds.append((rec["id"], rec["post_exec_cmd"]))
        for r_i, rep in enumerate(item["fail_reports"]):
            lines += [
                "#### `{0}` Round {1} 独立 Verify 失败报告原文".format(rec["id"], r_i),
                rep.strip(),
            ]
    if post_cmds:
        lines += ["", "## 完成后本地将自动校验的机械门禁命令"]
        for tid, pcmd in post_cmds:
            lines.append("- `{0}`: `{1}`".format(tid, pcmd))
    lines += [
        "",
        "完成后请运行必要的定向验证及 `git diff --check`、`git status --short`，并按任务逐项简明汇报修复点（若触发真阻断，最后一行单独输出 `STATUS: BLOCKED`）。",
        "",
    ]
    H.atomic_write_text(out_prompt_path, "\n".join(lines))


def run_pi_step_with_retries(
    verify_script: str,
    role: str,
    thinking: str,
    cwd: str,
    toplevel: str,
    prompt_file: str,
    base_log_path: str,
    step_timeout: float,
    task_timeout: float,
    transient_retries: int,
    retry_backoff: float,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    stall_timeout: Optional[float] = None,
    tracker: Optional[ActiveProcessTracker] = None,
    require_clean_for_retry: bool = True,
) -> Tuple[int, bool, str, int]:
    """Run a single `run-pi.sh` invocation with transient network retry protection."""
    eff_timeout = step_timeout if step_timeout > 0 else task_timeout
    pre_head = git(toplevel, "rev-parse", "HEAD").stdout.strip()
    pre_status = H.capture_git_status_snapshot(toplevel)
    attempt = 0
    while True:
        if tracker is not None and tracker.abort_reason() is not None:
            return 130, False, base_log_path, attempt
        suffix = "" if attempt == 0 else "-retry{0}".format(attempt)
        root, ext = os.path.splitext(base_log_path)
        cur_log = "{0}{1}{2}".format(root, suffix, ext or ".log")
        cmd = [
            verify_script,
            "--role",
            role,
            "--thinking",
            thinking,
            "--cwd",
            cwd,
            "--prompt-file",
            prompt_file,
        ]
        if provider:
            cmd += ["--provider", provider]
        if model:
            cmd += ["--model", model]
        if stall_timeout is not None:
            cmd += ["--stall-timeout", str(stall_timeout)]
        rc, timed_out = run_with_timeout(cmd, cwd, cur_log, eff_timeout, tracker=tracker)
        if rc == 0 and not timed_out:
            return rc, False, cur_log, attempt
        if tracker is not None and tracker.abort_reason() is not None:
            return rc, timed_out, cur_log, attempt
        if timed_out or has_blocked_in_log(cur_log) or attempt >= transient_retries:
            return rc, timed_out, cur_log, attempt
        reason = find_transient_error_reason(cur_log)
        if not reason:
            return rc, timed_out, cur_log, attempt
        if require_clean_for_retry:
            try:
                changed = H.collect_changed_paths_since_snapshot(toplevel, pre_head, pre_status)
            except Exception:
                changed = ["(dirty)"]
            if changed:
                return rc, timed_out, cur_log, attempt
        attempt += 1
        emit("[pi-queue] RETRY role={0} attempt={1}/{2} reason={3}".format(role, attempt, transient_retries, reason))
        if retry_backoff > 0:
            time.sleep(retry_backoff)


def stage_and_commit_whitelisted(
    top: str,
    queue_id: str,
    title: str,
    task_id_label: str,
    changed: List[str],
    repo_whitelist: List[str],
    pre_head: str,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Stage ONLY changed whitelisted paths explicitly and create a local commit."""
    violations = [c for c in changed if not H.path_matches_whitelist(c, repo_whitelist)]
    if violations:
        return "WHITELIST_VIOLATION", "Modified files outside whitelist: {0}".format(", ".join(violations)), None
    post_status = H.capture_git_status_snapshot(top)
    pending = [c for c in changed if c in post_status]
    if pending:
        add = git(top, "add", "--", *pending)
        if add.returncode != 0:
            return "ERROR", "git add failed: {0}".format(add.stderr.strip()), None
    staged = [s for s in git(top, "diff", "--cached", "--name-only").stdout.splitlines() if s.strip()]
    bad = [s for s in staged if not H.path_matches_whitelist(s, repo_whitelist)]
    if bad:
        return "WHITELIST_VIOLATION", "Staged files outside whitelist: {0}".format(", ".join(bad)), None
    if staged:
        msg = "pi-queue({0}): {1} [{2}]".format(queue_id, title, task_id_label)
        cm = git(top, "commit", "-m", msg)
        if cm.returncode != 0:
            return "ERROR", "git commit failed: {0}".format((cm.stderr or cm.stdout).strip()), None
    head = git(top, "rev-parse", "HEAD").stdout.strip()
    return "PASS", None, head


def run_batch_ledger_repair(
    fix_ledger: List[Dict[str, Any]],
    q: Dict[str, Any],
    top: str,
    log_dir: str,
    shadow_mgr: ShadowWorktreeManager,
    verify_script: str,
    step_timeout: float,
    timeout: float,
    transient_retries: int,
    retry_backoff: float,
    state: Dict[str, Any],
    persist_fn: Any,
    stall_timeout: Optional[float] = None,
) -> bool:
    """Resolve queued LOCAL_DEFECT items in consolidated batch repair rounds. Returns True if all PASS."""
    pending_items = list(fix_ledger)
    if not pending_items:
        return True
    max_std_repairs = max(it["rec"]["max_repairs"] for it in pending_items)
    allow_conv = (
        1
        if max_std_repairs == 2 and any(it["rec"]["converging_extra_repair"] == 1 for it in pending_items)
        else 0
    )
    br_dir = os.path.join(log_dir, "batch-repair")
    os.makedirs(br_dir, exist_ok=True)
    br_commits: List[str] = []
    br_rounds_run = 0
    prev_total_anchors = sum(max(1, it["last_anchor_count"]) for it in pending_items)
    prev_pending_count = len(pending_items)

    if max_std_repairs == 0:
        with _state_lock:
            for it in pending_items:
                it["rec"].update({
                    "status": "FAIL_MAX_REPAIRS",
                    "final_status": "VERDICT_FAIL_MAX_REPAIRS",
                    "error": "Shadow verify found LOCAL_DEFECT and max_repairs=0 (log: {0})".format(
                        it["rec"].get("shadow_verify_log")
                    ),
                })
            state["batch_repair"] = {"status": "FAIL_MAX_REPAIRS", "rounds_run": 0, "commits": []}
        persist_fn()
        return False

    # Keep commit baseline snapshot across un-committed post_exec_cmd retry rounds so earlier round edits are never skipped!
    commit_base_head = git(top, "rev-parse", "HEAD").stdout.strip()
    commit_base_status = H.capture_git_status_snapshot(top)
    has_uncommitted_from_prev_round = False
    last_pe_fail_msg: Optional[str] = None

    round_idx = 1
    hard_cap = max_std_repairs
    cur_repair_tier = max(
        (it["rec"]["thinking"] for it in pending_items),
        key=lambda lv: THINKING_ORDER.index(lv) if lv in THINKING_ORDER else 0,
    )
    batch_max_cap = max(
        [it["rec"].get("max_thinking", "high") for it in pending_items] + [cur_repair_tier],
        key=lambda lv: THINKING_ORDER.index(lv) if lv in THINKING_ORDER else 0,
    )

    while pending_items and round_idx <= hard_cap:
        br_rounds_run = round_idx
        cur_repair_tier = escalate_thinking(cur_repair_tier, cap=batch_max_cap)
        merged_wl: List[str] = []
        merged_repo_wl: List[str] = []
        for it in pending_items:
            for w in it["rec"]["whitelist"]:
                if w not in merged_wl:
                    merged_wl.append(w)
            for rw in it["rec"]["repo_whitelist"]:
                if rw not in merged_repo_wl:
                    merged_repo_wl.append(rw)

        ids_str = ",".join(it["rec"]["id"] for it in pending_items)
        emit(
            "[pi-queue] BATCH_REPAIR round={0}/{1} tier={2} tasks={3}".format(
                round_idx, hard_cap, cur_repair_tier, ids_str
            )
        )
        br_prompt = os.path.join(br_dir, "round-{0}-repair-prompt.txt".format(round_idx))
        br_log_base = os.path.join(br_dir, "round-{0}-exec.log".format(round_idx))
        build_batch_repair_prompt(pending_items, merged_wl, round_idx, hard_cap, q["cwd"], br_prompt)

        all_exec_edit = all(it["rec"]["exec_role"] == "exec-edit" for it in pending_items)
        br_role = "exec-edit" if all_exec_edit else "exec"
        brc, bto, blog, _ = run_pi_step_with_retries(
            verify_script,
            br_role,
            cur_repair_tier,
            q["cwd"],
            top,
            br_prompt,
            br_log_base,
            step_timeout,
            timeout,
            transient_retries,
            retry_backoff,
            provider=pending_items[0]["rec"].get("provider"),
            model=pending_items[0]["rec"].get("model"),
            stall_timeout=stall_timeout,
            require_clean_for_retry=(not has_uncommitted_from_prev_round),
        )
        try:
            br_changed = H.collect_changed_paths_since_snapshot(top, commit_base_head, commit_base_status)
        except Exception as exc:
            br_changed = []
            brc = 1
            emit("[pi-queue] ALERT batch_repair git snapshot error: {0}".format(exc))

        br_violations = [c for c in br_changed if not H.path_matches_whitelist(c, merged_repo_wl)]
        if bto or has_blocked_in_log(blog) or brc != 0 or br_violations:
            err_tag = (
                "WHITELIST_VIOLATION"
                if br_violations
                else ("TIMEOUT" if bto else ("BLOCKED" if has_blocked_in_log(blog) else "ERROR"))
            )
            err_msg = (
                "Batch repair modified files outside merged whitelist: {0}".format(", ".join(br_violations))
                if br_violations
                else "Batch repair failed ({0}, log={1})".format(err_tag, blog)
            )
            with _state_lock:
                for it in pending_items:
                    it["rec"].update({
                        "status": err_tag,
                        "error": err_msg,
                        "whitelist_violations": br_violations,
                    })
                state["batch_repair"] = {"status": err_tag, "rounds_run": br_rounds_run, "commits": br_commits}
            persist_fn()
            return False

        # Run post_exec_cmd checks for repaired tasks
        pe_failed_item = None
        for it in pending_items:
            pcmd = it["rec"].get("post_exec_cmd")
            if pcmd:
                pe_log = os.path.join(br_dir, "round-{0}-post-exec-{1}.log".format(round_idx, it["rec"]["id"]))
                prc, pto = run_with_timeout(
                    ["bash", "-c", pcmd],
                    q["cwd"],
                    pe_log,
                    step_timeout if step_timeout > 0 else timeout,
                )
                if pto or prc != 0:
                    pe_failed_item = (it, pe_log, prc, pto)
                    break

        if pe_failed_item is not None:
            it_f, pe_log, prc, pto = pe_failed_item
            if pto:
                t_msg = "Batch repair post_exec_cmd timed out for '{0}' (log: {1})".format(
                    it_f["rec"]["id"], pe_log
                )
                with _state_lock:
                    for it in pending_items:
                        it["rec"].update({"status": "TIMEOUT", "final_status": "POST_EXEC_TIMEOUT", "error": t_msg})
                    state["batch_repair"] = {"status": "TIMEOUT", "rounds_run": br_rounds_run, "commits": br_commits}
                persist_fn()
                return False
            last_pe_fail_msg = "Batch repair post_exec_cmd failed for '{0}' in r{1} (rc={2}, log={3}; uncommitted edits remain in worktree)".format(
                it_f["rec"]["id"], round_idx, prc, pe_log
            )
            it_f["fail_reports"].append(
                "Mechanical post_exec_cmd `{0}` failed (rc={1}):\n{2}".format(
                    it_f["rec"]["post_exec_cmd"], prc, H.read_tail_lines(pe_log, 80)
                )
            )
            has_uncommitted_from_prev_round = bool(br_changed)
            with _state_lock:
                it_f["rec"]["error"] = last_pe_fail_msg
            persist_fn()
            round_idx += 1
            continue

        last_pe_fail_msg = None
        c_stat, c_err, repair_sha = stage_and_commit_whitelisted(
            top,
            q["queue_id"],
            "batch-ledger-repair r{0}".format(round_idx),
            ids_str,
            br_changed,
            merged_repo_wl,
            commit_base_head,
        )
        if c_stat != "PASS" or not repair_sha:
            with _state_lock:
                for it in pending_items:
                    it["rec"].update({"status": c_stat, "error": c_err or "Batch repair commit failed"})
                state["batch_repair"] = {"status": c_stat, "rounds_run": br_rounds_run, "commits": br_commits}
            persist_fn()
            return False
        if repair_sha != commit_base_head:
            br_commits.append(repair_sha)
        # Refresh commit baseline after successful commit!
        commit_base_head = repair_sha
        commit_base_status = H.capture_git_status_snapshot(top)
        has_uncommitted_from_prev_round = False

        # Re-verify pending ledger tasks on the repaired commit in shadow worktree
        shadow_mgr.checkout_commit(repair_sha)
        scwd = shadow_mgr.shadow_cwd
        still_pending: List[Dict[str, Any]] = []
        cur_total_anchors = 0
        any_non_conv = False
        hard_verify_err = False
        hard_err_tag = "ERROR"
        hard_err_msg = ""

        for idx_it, it in enumerate(pending_items):
            rec_i = it["rec"]
            rv_prompt = os.path.join(br_dir, "round-{0}-verify-{1}-prompt.txt".format(round_idx, rec_i["id"]))
            rv_log_base = os.path.join(br_dir, "round-{0}-verify-{1}.log".format(round_idx, rec_i["id"]))
            build_shadow_verify_prompt(
                rec_i["verify_prompt_file"],
                rec_i,
                it["pre_head"],
                repair_sha,
                scwd,
                rv_prompt,
                prior_fail_reports=it["fail_reports"],
            )
            pre_rv_status = H.capture_git_status_snapshot(shadow_mgr.wt_top)
            vrc, vto, vlog, _ = run_pi_step_with_retries(
                verify_script,
                "verify",
                rec_i["verify_thinking"],
                scwd,
                shadow_mgr.wt_top,
                rv_prompt,
                rv_log_base,
                step_timeout,
                timeout,
                transient_retries,
                retry_backoff,
                provider=rec_i.get("provider"),
                model=rec_i.get("model"),
                stall_timeout=stall_timeout,
                require_clean_for_retry=True,
            )
            pv = parse_verify_log(vlog)
            try:
                sv_changed = H.collect_changed_paths_since_snapshot(shadow_mgr.wt_top, repair_sha, pre_rv_status)
            except Exception:
                sv_changed = ["(shadow git snapshot check failed)"]
            with _state_lock:
                rec_i["shadow_verify_log"] = vlog
            if sv_changed or vto or pv["blocked"] or vrc != 0 or pv["verdict"] is None:
                hard_err_tag = "TIMEOUT" if vto else ("BLOCKED" if pv["blocked"] else "ERROR")
                hard_err_msg = "Batch re-verify failed ({0}, log={1})".format(hard_err_tag, vlog)
                with _state_lock:
                    rec_i.update({"status": hard_err_tag, "error": hard_err_msg})
                    # Mark any remaining un-inspected items in this round consistently
                    for rem_it in pending_items[idx_it + 1 :] + still_pending:
                        if rem_it["rec"]["status"] == "LEDGER_PENDING":
                            rem_it["rec"].update({
                                "status": "ABORTED_BY_SHADOW",
                                "error": "Aborted during batch re-verify due to '{0}': {1}".format(
                                    rec_i["id"], hard_err_msg
                                ),
                            })
                hard_verify_err = True
                persist_fn()
                break
            if pv["verdict"] == "PASS":
                with _state_lock:
                    rec_i.update({
                        "status": "PASS",
                        "final_status": "VERDICT_PASS",
                        "commit": repair_sha,
                        "error": None,
                    })
                emit("[pi-queue] BATCH_REPAIR_PASS task={0} round={1}".format(rec_i["id"], round_idx))
            else:
                with open(vlog, "r", encoding="utf-8", errors="replace") as rf:
                    it["fail_reports"].append(rf.read())
                it["last_anchor_count"] = pv["anchor_count"]
                cur_total_anchors += max(1, pv["anchor_count"])
                if pv["non_converging_hint"]:
                    any_non_conv = True
                still_pending.append(it)
            persist_fn()

        if hard_verify_err:
            with _state_lock:
                state["batch_repair"] = {"status": hard_err_tag, "rounds_run": br_rounds_run, "commits": br_commits}
            persist_fn()
            return False

        pending_items = still_pending
        if not pending_items:
            with _state_lock:
                state["batch_repair"] = {"status": "PASS", "rounds_run": br_rounds_run, "commits": br_commits}
            persist_fn()
            return True

        # Check 2+1 converging extra repair eligibility at the end of round 2
        if (
            round_idx == max_std_repairs
            and allow_conv == 1
            and hard_cap == max_std_repairs
            and not any_non_conv
            and (len(pending_items) < prev_pending_count or cur_total_anchors < prev_total_anchors)
            and cur_total_anchors <= 2
            and all(it["last_anchor_count"] >= 1 for it in pending_items)
        ):
            hard_cap = max_std_repairs + 1
            emit(
                "[pi-queue] BATCH_REPAIR_CONVERGING +1 extra micro-fix round unlocked (remaining_anchors={0})".format(
                    cur_total_anchors
                )
            )

        prev_total_anchors = cur_total_anchors
        prev_pending_count = len(pending_items)
        round_idx += 1

    if pending_items:
        with _state_lock:
            for it in pending_items:
                err_detail = last_pe_fail_msg or "Reached batch ledger repair cap without PASS (log: {0})".format(
                    it["rec"].get("shadow_verify_log")
                )
                it["rec"].update({
                    "status": "FAIL_MAX_REPAIRS",
                    "final_status": "VERDICT_FAIL_MAX_REPAIRS",
                    "error": err_detail,
                })
            state["batch_repair"] = {
                "status": "FAIL_MAX_REPAIRS",
                "rounds_run": br_rounds_run,
                "commits": br_commits,
            }
        persist_fn()
        return False
    return True


def render_board(state: Dict[str, Any]) -> str:
    out = [
        "# Pi Queue Board: `{0}`".format(state["queue_id"]),
        "",
        "- **cwd / branch**: `{0}` / `{1}`".format(state["cwd"], state["branch"]),
        "- **Base HEAD**: `{0}`".format(state["base_head"]),
        "- **Verify Mode**: `{0}`".format(state.get("verify_mode", "auto")),
        "- **Started / Updated**: `{0}` / `{1}`".format(state["started_at"], state["updated_at"]),
        "- **Log Dir**: `{0}`".format(state["log_dir"]),
    ]
    if state.get("queue_status"):
        out.append("- **Queue Status**: `{0}`".format(state["queue_status"]))
    out += [
        "",
        "| # | Task ID | Title | Gate | Tier (exec/verify) | Status | Duration | Commit | Changed | Runner Log |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for i, t in enumerate(state["tasks"], 1):
        dur = "{0:.1f}s".format(t["duration_sec"]) if t.get("duration_sec") is not None else "-"
        out.append(
            "| {0} | `{1}` | {2} | `{3}` | `{4}/{5}` | **{6}** | {7} | `{8}` | {9} | `{10}` |".format(
                i,
                t["id"],
                t["title"].replace("|", "\\|"),
                t.get("resolved_gate") or "sync",
                t["thinking"],
                t["verify_thinking"],
                t["status"],
                dur,
                (t.get("commit") or "-")[:12],
                len(t.get("changed_files") or []),
                t.get("runner_log") or "-",
            )
        )
    br = state.get("batch_repair")
    if br and br.get("rounds_run", 0) > 0:
        out += [
            "",
            "## Batch Ledger Repair",
            "- Status: **{0}** (rounds={1}, commits={2})".format(
                br.get("status"), br.get("rounds_run"), ", ".join(c[:12] for c in br.get("commits", [])) or "-"
            ),
        ]
    fv = state.get("final_verify")
    if fv:
        out += ["", "## Final Module Verify", "- Status: **{0}** (log `{1}`)".format(fv.get("status"), fv.get("log"))]
        if fv.get("changed_files"):
            out.append("- Unexpected writes during verify: `{0}`".format(", ".join(fv["changed_files"])))
        if fv.get("status") != "PASS":
            out.append("- Resume after fixing/approval: `--only-final-verify`")
    issues = [
        t
        for t in state["tasks"]
        if t["status"] not in ("QUEUED", "RUNNING", "SHADOW_VERIFYING", "LEDGER_PENDING", "PASS", "SKIPPED")
    ]
    if issues:
        out += ["", "## Suspended At (coordinator / user decision required)"]
        for t in issues:
            out.append("- `{0}` **{1}**: {2}".format(t["id"], t["status"], t.get("error") or ""))
            if t.get("whitelist_violations"):
                out.append("  - Whitelist violations: `{0}`".format(", ".join(t["whitelist_violations"])))
            out.append("  - Resume after fixing/approval: `--start-from {0}`".format(t["id"]))
    out += [
        "",
        "> Local commits only. Coordinator must review `git log` / `git diff {0}..HEAD` before any merge.".format(
            state["base_head"][:12]
        ),
        "",
    ]
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        try:
            timeout = float(args.task_timeout)
        except ValueError:
            raise QueueError("Invalid --task-timeout '{0}'".format(args.task_timeout))
        if timeout < 0 or timeout != timeout:
            raise QueueError("Invalid --task-timeout '{0}'".format(args.task_timeout))
        try:
            step_timeout = float(args.step_timeout)
        except ValueError:
            raise QueueError("Invalid --step-timeout '{0}'".format(args.step_timeout))
        if step_timeout < 0 or step_timeout != step_timeout:
            raise QueueError("Invalid --step-timeout '{0}'".format(args.step_timeout))
        stall_timeout: Optional[float] = None
        if args.stall_timeout is not None:
            try:
                stall_timeout = float(args.stall_timeout)
            except ValueError:
                raise QueueError("Invalid --stall-timeout '{0}'".format(args.stall_timeout))
            if stall_timeout < 0 or stall_timeout != stall_timeout:
                raise QueueError("Invalid --stall-timeout '{0}'".format(args.stall_timeout))
        if args.max_thinking not in H.ALLOWED_THINKING:
            raise QueueError("Invalid --max-thinking '{0}'".format(args.max_thinking))
        try:
            transient_retries = int(str(args.transient_retries))
        except ValueError:
            raise QueueError("Invalid --transient-retries '{0}' (allowed 0..2)".format(args.transient_retries))
        if transient_retries < 0 or transient_retries > 2:
            raise QueueError("Invalid --transient-retries '{0}' (allowed 0..2)".format(args.transient_retries))
        try:
            retry_backoff = float(args.retry_backoff)
        except ValueError:
            raise QueueError("Invalid --retry-backoff '{0}'".format(args.retry_backoff))
        if retry_backoff < 0 or retry_backoff != retry_backoff:
            raise QueueError("Invalid --retry-backoff '{0}'".format(args.retry_backoff))
        if not re.match(r"^[1-9][0-9]*$", str(args.summary_lines)):
            raise QueueError("Invalid --summary-lines '{0}'".format(args.summary_lines))
        max_wl_files = H.parse_max_whitelist_files_opt(args.max_whitelist_files)
        if str(args.converging_extra_repair) not in ("0", "1"):
            raise QueueError(
                "Invalid --converging-extra-repair '{0}' (allowed 0 or 1)".format(args.converging_extra_repair)
            )
        conv_extra_default = int(str(args.converging_extra_repair))
        for label, s in (("--loop-script", args.loop_script), ("--verify-script", args.verify_script)):
            if not (os.path.isfile(s) and os.access(s, os.X_OK)):
                raise QueueError("Missing or non-executable {0}: {1}".format(label, s))
        q = load_manifest(args, max_wl_files, conv_extra_default)
        git_state = preflight_git(q, args.allow_branch)
        log_dir = resolve_log_dir(args, q)
    except QueueError as exc:
        die(str(exc), 1)

    only_fv = bool(args.only_final_verify) or (args.start_from == "final_verify")
    start_idx = len(q["tasks"]) if only_fv else 0
    if not only_fv and args.start_from:
        start_idx = [t["id"] for t in q["tasks"]].index(args.start_from)
    start_label = "final_verify" if only_fv else q["tasks"][start_idx]["id"]

    resolve_task_gates(q["tasks"], q["verify_mode"], start_idx, bool(args.no_commit))

    if args.dry_run:
        print("=== run-pi-queue.sh DRY RUN ===")
        print("queue_id:     {0}".format(q["queue_id"]))
        print("cwd:          {0}".format(q["cwd"]))
        print("branch/head:  {0} @ {1}".format(git_state["branch"], git_state["head"][:12]))
        print("verify_mode:  {0}".format(q["verify_mode"]))
        print("log_dir:      {0}".format(log_dir))
        print("auto_commit:  {0}".format(not args.no_commit))
        print("retries:      {0} (backoff={1}s)".format(transient_retries, retry_backoff))
        print("step_timeout: {0}s".format(step_timeout))
        print("start_from:   {0}".format(start_label))
        for i, t in enumerate(q["tasks"]):
            flag = "SKIP" if i < start_idx else "RUN "
            lane_tag = " lane={0}".format(t["lane"]) if t.get("lane") else ""
            gate_tag = " gate={0}".format(t["resolved_gate"])
            print(
                "[{0}] {1} {2}{3}{4} tier={5}/{6} repairs={7}+{8} whitelist({9})={10}".format(
                    flag,
                    i + 1,
                    t["id"],
                    lane_tag,
                    gate_tag,
                    t["thinking"],
                    t["verify_thinking"],
                    t["max_repairs"],
                    t["converging_extra_repair"],
                    len(t["whitelist"]),
                    ", ".join(t["whitelist"]),
                )
            )
        if q["final_verify"]:
            print(
                "final_verify: thinking={0} prompt={1}".format(
                    q["final_verify"]["thinking"], q["final_verify"]["prompt_file"]
                )
            )
        return 0

    now = lambda: datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
    state: Dict[str, Any] = {
        "queue_id": q["queue_id"],
        "manifest": q["manifest"],
        "verify_mode": q["verify_mode"],
        "cwd": q["cwd"],
        "branch": git_state["branch"],
        "base_head": git_state["head"],
        "log_dir": log_dir,
        "started_at": now(),
        "updated_at": now(),
        "queue_status": None,
        "batch_repair": None,
        "final_verify": None,
        "tasks": [],
    }
    for i, t in enumerate(q["tasks"]):
        rec = dict(t)
        tdir = os.path.join(log_dir, "tasks", t["id"])
        os.makedirs(tdir, exist_ok=True)
        rec.update(
            {
                "status": "SKIPPED" if i < start_idx else "QUEUED",
                "runner_log": os.path.join(tdir, "runner.log"),
                "loop_log_dir": os.path.join(tdir, "loop"),
                "shadow_verify_log": None,
                "shadow_severity": None,
                "duration_sec": None,
                "shadow_verify_sec": None,
                "exit_code": None,
                "final_status": None,
                "transient_retries_used": 0,
                "changed_files": [],
                "whitelist_violations": [],
                "commit": None,
                "error": None,
            }
        )
        state["tasks"].append(rec)
    board = os.path.join(log_dir, "board.md")
    summary = os.path.join(log_dir, "summary.json")

    def persist() -> None:
        with _state_lock:
            state["updated_at"] = now()
            H.atomic_write_text(board, render_board(state))
            H.atomic_write_text(summary, json.dumps(state, indent=2, ensure_ascii=False) + "\n")

    persist()
    emit(
        "[pi-queue] START queue={0} verify_mode={1} tasks={2} start_from={3} board={4}".format(
            q["queue_id"], q["verify_mode"], len(q["tasks"]), start_label, board
        )
    )

    top = q["toplevel"]
    stopped = False
    unpassed_ids = set()
    unpassed_whitelists: List[List[str]] = []

    tracker = ActiveProcessTracker()
    shadow_tracker = ActiveProcessTracker()
    shadow_mgr = ShadowWorktreeManager(top, q["prefix"], log_dir)
    shadow_q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
    fix_ledger: List[Dict[str, Any]] = []
    shadow_critical_failure: List[Dict[str, Any]] = []

    any_shadow = any(r.get("resolved_gate") == "shadow" for r in state["tasks"][start_idx:])
    if any_shadow:
        # Freeze untracked symlinks & real dependency directories (e.g. node_modules) on clean preflight baseline
        shadow_mgr.capture_baseline_links()

    def shadow_worker() -> None:
        while True:
            job = shadow_q.get()
            try:
                if job is None:
                    break
                rec = job["rec"]
                pre_head = job["pre_head"]
                commit_sha = job["commit_sha"]
                tdir = os.path.join(log_dir, "tasks", rec["id"])
                sv_t0 = time.monotonic()

                if shadow_critical_failure or shadow_tracker.abort_reason() is not None:
                    reason = (
                        shadow_critical_failure[0]["reason"]
                        if shadow_critical_failure
                        else (shadow_tracker.abort_reason() or "Queue shutting down")
                    )
                    with _state_lock:
                        if rec["status"] == "SHADOW_VERIFYING":
                            rec.update({
                                "status": "ABORTED_BY_SHADOW",
                                "final_status": "SHADOW_SKIPPED_AFTER_ABORT",
                                "error": "Shadow verify skipped due to earlier critical alert: {0}".format(reason),
                            })
                    persist()
                    continue

                shadow_mgr.checkout_commit(commit_sha)
                scwd = shadow_mgr.shadow_cwd
                sv_prompt = os.path.join(tdir, "shadow-verify-r0-prompt.txt")
                sv_base_log = os.path.join(tdir, "shadow-verify-r0.log")
                build_shadow_verify_prompt(rec["verify_prompt_file"], rec, pre_head, commit_sha, scwd, sv_prompt)

                pre_sv_status = H.capture_git_status_snapshot(shadow_mgr.wt_top)
                emit(
                    "[pi-queue] SHADOW_VERIFY task={0} commit={1} tier={2}".format(
                        rec["id"], commit_sha[:12], rec["verify_thinking"]
                    )
                )
                vrc, vtimeout, vlog, vretries = run_pi_step_with_retries(
                    args.verify_script,
                    "verify",
                    rec["verify_thinking"],
                    scwd,
                    shadow_mgr.wt_top,
                    sv_prompt,
                    sv_base_log,
                    step_timeout,
                    timeout,
                    transient_retries,
                    retry_backoff,
                    provider=rec.get("provider"),
                    model=rec.get("model"),
                    stall_timeout=stall_timeout,
                    tracker=shadow_tracker,
                    require_clean_for_retry=True,
                )
                if shadow_tracker.abort_reason() is not None:
                    with _state_lock:
                        rec.update({
                            "status": "ABORTED_BY_SHADOW",
                            "error": "Shadow verify interrupted during shutdown",
                        })
                    persist()
                    continue

                pv = parse_verify_log(vlog)
                try:
                    sv_changed = H.collect_changed_paths_since_snapshot(shadow_mgr.wt_top, commit_sha, pre_sv_status)
                except Exception:
                    sv_changed = ["(shadow git snapshot check failed)"]

                sv_dur = round(time.monotonic() - sv_t0, 3)
                with _state_lock:
                    rec["shadow_verify_log"] = vlog
                    rec["shadow_verify_sec"] = sv_dur
                    rec["transient_retries_used"] = rec.get("transient_retries_used", 0) + vretries

                if sv_changed:
                    reason = "Shadow verifier modified files: {0}".format(", ".join(sv_changed[:5]))
                    with _state_lock:
                        rec.update({"status": "ERROR", "final_status": "VERIFY_WROTE_FILES", "error": reason})
                        shadow_critical_failure.append({"rec": rec, "reason": reason})
                    persist()
                    emit("[pi-queue] SHADOW_ALERT task={0} status=VERIFY_WROTE_FILES detail={1}".format(rec["id"], reason))
                    tracker.trigger_abort(reason)
                elif vtimeout:
                    reason = "Shadow verify timed out"
                    with _state_lock:
                        rec.update({"status": "TIMEOUT", "final_status": "VERIFY_TIMEOUT", "error": reason})
                        shadow_critical_failure.append({"rec": rec, "reason": reason})
                    persist()
                    emit("[pi-queue] SHADOW_ALERT task={0} status=TIMEOUT".format(rec["id"]))
                    tracker.trigger_abort(reason)
                elif pv["blocked"]:
                    reason = "Blocked: BLOCKED_BY_VERIFIER (shadow)"
                    with _state_lock:
                        rec.update({"status": "BLOCKED", "final_status": "BLOCKED_BY_VERIFIER", "error": reason})
                        shadow_critical_failure.append({"rec": rec, "reason": reason})
                    persist()
                    emit("[pi-queue] SHADOW_ALERT task={0} status=BLOCKED log={1}".format(rec["id"], vlog))
                    tracker.trigger_abort(reason)
                elif vrc != 0 or pv["verdict"] is None:
                    fs_tag = "VERIFY_ERROR" if vrc != 0 else "INVALID_VERDICT"
                    reason = "Shadow verify failed ({0}, rc={1})".format(fs_tag, vrc)
                    with _state_lock:
                        rec.update({"status": "ERROR", "final_status": fs_tag, "error": reason})
                        shadow_critical_failure.append({"rec": rec, "reason": reason})
                    persist()
                    emit("[pi-queue] SHADOW_ALERT task={0} status={1} log={2}".format(rec["id"], fs_tag, vlog))
                    tracker.trigger_abort(reason)
                elif pv["verdict"] == "PASS":
                    with _state_lock:
                        rec.update({"status": "PASS", "final_status": "VERDICT_PASS", "shadow_severity": None, "error": None})
                    persist()
                    emit("[pi-queue] SHADOW_PASS task={0} verify_dur={1}s".format(rec["id"], sv_dur))
                else:
                    # VERDICT: FAIL
                    sev = pv["severity"]
                    if sev is None:
                        sev = (
                            "CONTRACT_BREAKING"
                            if (rec.get("lane") == "red" and rec.get("has_downstream"))
                            else "LOCAL_DEFECT"
                        )
                    with open(vlog, "r", encoding="utf-8", errors="replace") as rf:
                        fail_report = rf.read()
                    if sev == "CONTRACT_BREAKING" and rec.get("has_downstream"):
                        reason = "Shadow verify detected CONTRACT_BREAKING defect in '{0}'; aborting downstream mainline to prevent snowball rework".format(
                            rec["id"]
                        )
                        with _state_lock:
                            rec.update({
                                "status": "CONTRACT_BREAKING_FAIL",
                                "final_status": "SHADOW_CONTRACT_BREAKING",
                                "shadow_severity": sev,
                                "error": reason,
                            })
                            shadow_critical_failure.append({"rec": rec, "reason": reason})
                        persist()
                        emit("[pi-queue] SHADOW_ALERT task={0} status=CONTRACT_BREAKING log={1}".format(rec["id"], vlog))
                        tracker.trigger_abort(reason)
                    else:
                        with _state_lock:
                            rec.update({
                                "status": "LEDGER_PENDING",
                                "final_status": "SHADOW_LEDGER_QUEUED",
                                "shadow_severity": sev,
                            })
                            fix_ledger.append({
                                "rec": rec,
                                "pre_head": pre_head,
                                "commit_sha": commit_sha,
                                "fail_reports": [fail_report],
                                "last_anchor_count": pv["anchor_count"],
                                "non_converging_hint": pv["non_converging_hint"],
                            })
                        persist()
                        emit(
                            "[pi-queue] SHADOW_LEDGER task={0} severity={1} verify_dur={2}s (queued for batch repair)".format(
                                rec["id"], sev, sv_dur
                            )
                        )
            except Exception as exc:
                reason = "Shadow worker internal error: {0}".format(exc)
                if job is not None:
                    with _state_lock:
                        job["rec"].update({"status": "ERROR", "final_status": "SHADOW_INTERNAL_ERROR", "error": reason})
                        shadow_critical_failure.append({"rec": job["rec"], "reason": reason})
                    persist()
                    emit("[pi-queue] SHADOW_ALERT task={0} status=ERROR detail={1}".format(job["rec"]["id"], reason))
                tracker.trigger_abort(reason)
            finally:
                # Single authoritative task_done() call — never call task_done() inside try body!
                shadow_q.task_done()

    shadow_thread: Optional[threading.Thread] = None
    if any_shadow:
        shadow_thread = threading.Thread(target=shadow_worker, name="pi-shadow-verifier", daemon=True)
        shadow_thread.start()

    suspended_task_id: Optional[str] = None

    try:
        for rec in state["tasks"][start_idx:]:
            if tracker.abort_reason() is not None or shadow_critical_failure:
                stopped = True
                break

            if unpassed_ids:
                deps = rec.get("depends_on")
                overlaps_failed = any(
                    H.paths_overlap(w1, w2)
                    for failed_wl in unpassed_whitelists
                    for w1 in failed_wl
                    for w2 in rec["repo_whitelist"]
                )
                if deps is None or any(d in unpassed_ids for d in deps) or overlaps_failed:
                    with _state_lock:
                        rec["status"] = "QUEUED"
                    unpassed_ids.add(rec["id"])
                    unpassed_whitelists.append(rec["repo_whitelist"])
                    persist()
                    continue

            # If transitioning to a `sync` gate task while earlier `shadow` tasks are still verifying,
            # settle in-flight shadow checks first so the sync core task runs on a verified upstream baseline
            # and avoids nested-session signal isolation inside run-pi-loop.sh.
            if rec["resolved_gate"] == "sync" and shadow_thread is not None and shadow_q.unfinished_tasks > 0:
                shadow_q.join()
                if tracker.abort_reason() is not None or shadow_critical_failure:
                    stopped = True
                    break

            t0 = time.monotonic()
            pre_head = git(top, "rev-parse", "HEAD").stdout.strip()
            pre_status = H.capture_git_status_snapshot(top)
            tdir = os.path.join(log_dir, "tasks", rec["id"])
            os.makedirs(tdir, exist_ok=True)
            with _state_lock:
                rec["status"] = "RUNNING"
                rec["runner_log"] = os.path.join(tdir, "runner.log")
                rec["loop_log_dir"] = os.path.join(tdir, "loop")
            persist()
            emit(
                "[pi-queue] RUNNING task={0} gate={1} tier={2}/{3}".format(
                    rec["id"], rec["resolved_gate"], rec["thinking"], rec["verify_thinking"]
                )
            )

            if rec["resolved_gate"] == "shadow":
                exec_log_base = rec["runner_log"]
                erc, etimeout, elog, eretries = run_pi_step_with_retries(
                    args.verify_script,
                    rec["exec_role"],
                    rec["thinking"],
                    q["cwd"],
                    top,
                    rec["exec_prompt_file"],
                    exec_log_base,
                    step_timeout,
                    timeout,
                    transient_retries,
                    retry_backoff,
                    provider=rec.get("provider"),
                    model=rec.get("model"),
                    stall_timeout=stall_timeout,
                    tracker=tracker,
                    require_clean_for_retry=True,
                )
                if elog != rec["runner_log"]:
                    with _state_lock:
                        rec["runner_log"] = elog

                if tracker.abort_reason() is not None:
                    with _state_lock:
                        rec.update({
                            "status": "ABORTED_BY_SHADOW",
                            "error": "Aborted due to upstream shadow verification alert: {0}".format(
                                tracker.abort_reason()
                            ),
                            "duration_sec": round(time.monotonic() - t0, 3),
                        })
                    persist()
                    stopped = True
                    break

                status = "PASS"
                err = None
                fs = "EXEC_DONE"
                if etimeout:
                    status, fs, err = "TIMEOUT", "EXEC_TIMEOUT", "Exec step timed out"
                elif has_blocked_in_log(elog):
                    status, fs, err = "BLOCKED", "BLOCKED_BY_EXECUTOR", "Blocked: BLOCKED_BY_EXECUTOR"
                elif erc != 0:
                    status, fs, err = "ERROR", "EXEC_ERROR", "Exec exited rc={0}".format(erc)

                try:
                    changed = H.collect_changed_paths_since_snapshot(top, pre_head, pre_status)
                except Exception as exc:
                    changed, status, fs, err = [], "ERROR", "GIT_CHECK_ERROR", "Post-exec git check failed: {0}".format(exc)
                violations = [c for c in changed if not H.path_matches_whitelist(c, rec["repo_whitelist"])]
                if violations:
                    status, fs, err = (
                        "WHITELIST_VIOLATION",
                        "WHITELIST_VIOLATION",
                        "Modified files outside whitelist: {0}".format(", ".join(violations)),
                    )

                # Mechanical post_exec_cmd gate (with 1 inline mechanical self-fix if post_exec_cmd fails)
                if status == "PASS" and rec.get("post_exec_cmd"):
                    pe_log = os.path.join(tdir, "post-exec-r0.log")
                    pe_rc, pe_to = run_with_timeout(
                        ["bash", "-c", rec["post_exec_cmd"]],
                        q["cwd"],
                        pe_log,
                        step_timeout if step_timeout > 0 else timeout,
                        tracker=tracker,
                    )
                    if tracker.abort_reason() is not None:
                        with _state_lock:
                            rec.update({
                                "status": "ABORTED_BY_SHADOW",
                                "error": "Aborted during post_exec_cmd: {0}".format(tracker.abort_reason()),
                                "duration_sec": round(time.monotonic() - t0, 3),
                            })
                        persist()
                        stopped = True
                        break
                    if pe_to or pe_rc != 0:
                        if rec["max_repairs"] >= 1 and not pe_to:
                            emit(
                                "[pi-queue] POST_EXEC_REPAIR task={0} (mechanical gate failed, running 1 inline fix)".format(
                                    rec["id"]
                                )
                            )
                            pe_tail = H.read_tail_lines(pe_log, 100)
                            fix_prompt = os.path.join(tdir, "post-exec-fix-prompt.txt")
                            with open(rec["exec_prompt_file"], "r", encoding="utf-8") as ef:
                                orig_exec = ef.read()
                            H.atomic_write_text(
                                fix_prompt,
                                "{0}\n\n---\n## 机械门禁（post_exec_cmd）失败快速修复\n命令 `{1}` 退出码 `{2}`，报错日志如下，请在原白名单内立即修复编译/单测错误（若属真阻断输出 `STATUS: BLOCKED`）：\n```\n{3}\n```\n".format(
                                    orig_exec.rstrip(), rec["post_exec_cmd"], pe_rc, pe_tail
                                ),
                            )
                            fix_log = os.path.join(tdir, "post-exec-fix.log")
                            fix_rc_cap = rec.get("max_thinking", "high")
                            if THINKING_ORDER.index(rec["thinking"]) > THINKING_ORDER.index(fix_rc_cap):
                                fix_rc_cap = rec["thinking"]
                            frc, fto, flog, fretries = run_pi_step_with_retries(
                                args.verify_script,
                                rec["exec_role"],
                                escalate_thinking(rec["thinking"], cap=fix_rc_cap),
                                q["cwd"],
                                top,
                                fix_prompt,
                                fix_log,
                                step_timeout,
                                timeout,
                                transient_retries,
                                retry_backoff,
                                provider=rec.get("provider"),
                                model=rec.get("model"),
                                stall_timeout=stall_timeout,
                                tracker=tracker,
                                require_clean_for_retry=False,
                            )
                            eretries += fretries
                            if tracker.abort_reason() is not None:
                                with _state_lock:
                                    rec.update({
                                        "status": "ABORTED_BY_SHADOW",
                                        "error": "Aborted during post_exec inline repair: {0}".format(
                                            tracker.abort_reason()
                                        ),
                                        "duration_sec": round(time.monotonic() - t0, 3),
                                    })
                                persist()
                                stopped = True
                                break
                            if fto:
                                status, fs, err = "TIMEOUT", "EXEC_TIMEOUT", "Inline post_exec repair timed out"
                            elif has_blocked_in_log(flog):
                                status, fs, err = "BLOCKED", "BLOCKED_BY_EXECUTOR", "Blocked during post_exec repair"
                            elif frc != 0:
                                status, fs, err = "ERROR", "EXEC_ERROR", "Inline post_exec repair exited rc={0}".format(frc)
                            else:
                                pe_log2 = os.path.join(tdir, "post-exec-r1.log")
                                pe_rc2, pe_to2 = run_with_timeout(
                                    ["bash", "-c", rec["post_exec_cmd"]],
                                    q["cwd"],
                                    pe_log2,
                                    step_timeout if step_timeout > 0 else timeout,
                                    tracker=tracker,
                                )
                                if tracker.abort_reason() is not None:
                                    with _state_lock:
                                        rec.update({
                                            "status": "ABORTED_BY_SHADOW",
                                            "error": "Aborted during post_exec re-check: {0}".format(
                                                tracker.abort_reason()
                                            ),
                                            "duration_sec": round(time.monotonic() - t0, 3),
                                        })
                                    persist()
                                    stopped = True
                                    break
                                if pe_to2:
                                    status, fs, err = "TIMEOUT", "POST_EXEC_TIMEOUT", "post_exec_cmd timed out after inline repair"
                                elif pe_rc2 != 0:
                                    status, fs, err = (
                                        "FAIL_MAX_REPAIRS",
                                        "POST_EXEC_FAIL",
                                        "Mechanical post_exec_cmd still failing after inline repair (log: {0})".format(
                                            pe_log2
                                        ),
                                    )
                            try:
                                changed = H.collect_changed_paths_since_snapshot(top, pre_head, pre_status)
                            except Exception as exc:
                                changed, status, fs, err = [], "ERROR", "GIT_CHECK_ERROR", str(exc)
                            violations = [c for c in changed if not H.path_matches_whitelist(c, rec["repo_whitelist"])]
                            if violations:
                                status, fs, err = (
                                    "WHITELIST_VIOLATION",
                                    "WHITELIST_VIOLATION",
                                    "Modified files outside whitelist: {0}".format(", ".join(violations)),
                                )
                        else:
                            status = "TIMEOUT" if pe_to else "FAIL_MAX_REPAIRS"
                            fs = "POST_EXEC_TIMEOUT" if pe_to else "POST_EXEC_FAIL"
                            err = "Mechanical post_exec_cmd failed (rc={0}, log={1})".format(pe_rc, pe_log)

                commit_sha = None
                if status == "PASS":
                    c_stat, c_err, commit_sha = stage_and_commit_whitelisted(
                        top, q["queue_id"], rec["title"], rec["id"], changed, rec["repo_whitelist"], pre_head
                    )
                    if c_stat != "PASS":
                        status, fs, err = c_stat, c_stat, c_err

                dur = round(time.monotonic() - t0, 3)
                if status == "PASS" and commit_sha:
                    recorded_commit = commit_sha if commit_sha != pre_head else None
                    with _state_lock:
                        rec.update({
                            "status": "SHADOW_VERIFYING",
                            "error": None,
                            "exit_code": erc,
                            "final_status": "SHADOW_QUEUED",
                            "transient_retries_used": eretries,
                            "changed_files": changed,
                            "whitelist_violations": [],
                            "commit": recorded_commit,
                            "duration_sec": dur,
                        })
                    persist()
                    emit(
                        "[pi-queue] EXEC_COMMITTED task={0} dur={1}s changed={2} commit={3} -> shadow verify queued".format(
                            rec["id"], dur, len(changed), (recorded_commit or "no-diff")[:12]
                        )
                    )
                    shadow_q.put({"rec": rec, "pre_head": pre_head, "commit_sha": commit_sha})
                    continue

                with _state_lock:
                    rec.update({
                        "status": status,
                        "error": err,
                        "exit_code": erc,
                        "final_status": fs,
                        "transient_retries_used": eretries,
                        "changed_files": changed,
                        "whitelist_violations": violations,
                        "duration_sec": dur,
                    })
                persist()
                emit(
                    "[pi-queue] ALERT task={0} status={1} dur={2}s detail={3} log={4} board={5}".format(
                        rec["id"], status, dur, (err or status).replace("\n", " ")[:240], rec["runner_log"], board
                    )
                )
                stopped = True
                if suspended_task_id is None:
                    suspended_task_id = rec["id"]
                unpassed_ids.add(rec["id"])
                unpassed_whitelists.append(rec["repo_whitelist"])
                has_explicit_independent = any(
                    later.get("depends_on") is not None and not any(d in unpassed_ids for d in later["depends_on"])
                    for later in state["tasks"][state["tasks"].index(rec) + 1 :]
                )
                dirty_tracked = [
                    ln
                    for ln in git(top, "status", "--porcelain=v1", "--untracked-files=no").stdout.splitlines()
                    if ln.strip()
                ]
                if not changed and not dirty_tracked and has_explicit_independent and not args.no_commit:
                    emit(
                        "[pi-queue] SOFT_ISOLATE task={0} worktree is clean -> continuing independent zero-overlap tasks".format(
                            rec["id"]
                        )
                    )
                    continue
                break

            # Classic `sync` gate via run-pi-loop.sh
            cmd = [
                args.loop_script,
                "--exec-prompt-file",
                rec["exec_prompt_file"],
                "--verify-prompt-file",
                rec["verify_prompt_file"],
                "--thinking",
                rec["thinking"],
                "--max-thinking",
                rec["max_thinking"],
                "--verify-thinking",
                rec["verify_thinking"],
                "--exec-role",
                rec["exec_role"],
                "--max-repairs",
                str(rec["max_repairs"]),
                "--cwd",
                q["cwd"],
                "--log-dir",
                rec["loop_log_dir"],
                "--summary-lines",
                str(args.summary_lines),
                "--transient-retries",
                str(transient_retries),
                "--retry-backoff",
                str(retry_backoff),
                "--step-timeout",
                str(step_timeout),
                "--converging-extra-repair",
                str(rec["converging_extra_repair"]),
            ]
            if rec.get("post_exec_cmd"):
                cmd += ["--post-exec-cmd", rec["post_exec_cmd"]]
            if rec.get("provider"):
                cmd += ["--provider", rec["provider"]]
            if rec.get("model"):
                cmd += ["--model", rec["model"]]
            if stall_timeout is not None:
                cmd += ["--stall-timeout", str(stall_timeout)]
            rc, timed_out = run_with_timeout(cmd, q["cwd"], rec["runner_log"], timeout, tracker=tracker)
            if tracker.abort_reason() is not None:
                with _state_lock:
                    rec.update({
                        "status": "ABORTED_BY_SHADOW",
                        "error": "Aborted due to upstream shadow verification alert: {0}".format(tracker.abort_reason()),
                        "duration_sec": round(time.monotonic() - t0, 3),
                    })
                persist()
                stopped = True
                break

            retries_used = count_loop_retries(rec["runner_log"])
            fs = H.parse_final_status(rec["runner_log"])
            if timed_out:
                status, err = "TIMEOUT", "Task timed out after {0}s".format(timeout)
            elif rc == 0 and fs == "VERDICT_PASS":
                status, err = "PASS", None
            elif rc == 1 and fs == "VERDICT_FAIL_MAX_REPAIRS":
                status, err = "FAIL_MAX_REPAIRS", "Reached max repairs without PASS"
            elif rc == 2 and fs in ("BLOCKED_BY_EXECUTOR", "BLOCKED_BY_VERIFIER"):
                status, err = "BLOCKED", "Blocked: {0}".format(fs)
            elif rc == 2 and fs in ("EXEC_TIMEOUT", "VERIFY_TIMEOUT"):
                status, err = "TIMEOUT", "Step timed out ({0}, step_timeout={1}s)".format(fs, step_timeout)
            else:
                status, err = "ERROR", "Loop exited rc={0}, FINAL_STATUS={1}".format(rc, fs or "(missing)")

            try:
                changed = H.collect_changed_paths_since_snapshot(top, pre_head, pre_status)
            except Exception as exc:
                changed, status, err = [], "ERROR", "Post-run git check failed: {0}".format(exc)
            violations = [c for c in changed if not H.path_matches_whitelist(c, rec["repo_whitelist"])]
            if violations:
                status, err = "WHITELIST_VIOLATION", "Modified files outside whitelist: {0}".format(", ".join(violations))

            recorded_sync_commit = rec.get("commit")
            if status == "PASS" and not args.no_commit:
                c_stat, c_err, commit_sha = stage_and_commit_whitelisted(
                    top, q["queue_id"], rec["title"], rec["id"], changed, rec["repo_whitelist"], pre_head
                )
                if c_stat != "PASS":
                    status, err = c_stat, c_err
                else:
                    recorded_sync_commit = commit_sha if (commit_sha and commit_sha != pre_head) else None

            with _state_lock:
                rec.update({
                    "status": status,
                    "error": err,
                    "exit_code": rc,
                    "final_status": fs,
                    "transient_retries_used": retries_used,
                    "changed_files": changed,
                    "whitelist_violations": violations,
                    "commit": recorded_sync_commit,
                    "duration_sec": round(time.monotonic() - t0, 3),
                })
            persist()
            if status == "PASS":
                emit(
                    "[pi-queue] DONE task={0} status=PASS dur={1}s changed={2} commit={3}".format(
                        rec["id"], rec["duration_sec"], len(changed), (rec["commit"] or "-")[:12]
                    )
                )
                continue
            emit(
                "[pi-queue] ALERT task={0} status={1} dur={2}s detail={3} log={4} board={5}".format(
                    rec["id"], status, rec["duration_sec"], (err or status).replace("\n", " ")[:240], rec["runner_log"], board
                )
            )
            if status == "BLOCKED":
                for ln in H.extract_blocked_alert_lines(rec["runner_log"], 3, 240):
                    emit("[pi-queue] ALERT_DETAIL task={0} | {1}".format(rec["id"], ln))
            stopped = True
            if suspended_task_id is None:
                suspended_task_id = rec["id"]
            unpassed_ids.add(rec["id"])
            unpassed_whitelists.append(rec["repo_whitelist"])
            has_explicit_independent = any(
                later.get("depends_on") is not None and not any(d in unpassed_ids for d in later["depends_on"])
                for later in state["tasks"][state["tasks"].index(rec) + 1 :]
            )
            dirty_tracked = [
                ln for ln in git(top, "status", "--porcelain=v1", "--untracked-files=no").stdout.splitlines() if ln.strip()
            ]
            if not changed and not dirty_tracked and has_explicit_independent and not args.no_commit:
                emit(
                    "[pi-queue] SOFT_ISOLATE task={0} worktree is clean -> continuing independent zero-overlap tasks before suspending".format(
                        rec["id"]
                    )
                )
                continue
            break

        # Drain background shadow verifier queue before final batch repair / suspension accounting
        if shadow_thread is not None:
            shadow_q.put(None)
            shadow_q.join()
            shadow_thread.join()
            shadow_thread = None

        if shadow_critical_failure:
            stopped = True

        # Step 6: Consolidated Batch Ledger Repair
        # Also runs when a downstream task stopped cleanly (no dirty tracked files and no critical shadow failure)
        # so already-committed upstream LOCAL_DEFECT commits are repaired before `--start-from <downstream>`!
        if fix_ledger and not shadow_critical_failure:
            dirty_tracked_now = [
                ln for ln in git(top, "status", "--porcelain=v1", "--untracked-files=no").stdout.splitlines() if ln.strip()
            ]
            if not stopped or not dirty_tracked_now:
                ledger_ok = run_batch_ledger_repair(
                    fix_ledger,
                    q,
                    top,
                    log_dir,
                    shadow_mgr,
                    args.verify_script,
                    step_timeout,
                    timeout,
                    transient_retries,
                    retry_backoff,
                    state,
                    persist,
                    stall_timeout=stall_timeout,
                )
                if not ledger_ok:
                    stopped = True
            else:
                # Worktree has dirty uncommitted edits from the failed downstream task; preserve committed ledger
                # tasks as `LEDGER_UNREPAIRED` (soft fail exit code 1, never misrepresented as ABORTED_BY_SHADOW!)
                with _state_lock:
                    for it in fix_ledger:
                        it["rec"].update({
                            "status": "LEDGER_UNREPAIRED",
                            "final_status": "SHADOW_LEDGER_UNREPAIRED_DIRTY_WT",
                            "error": (
                                "Committed on HEAD with LOCAL_DEFECT (log: {0}); batch repair deferred because "
                                "downstream task '{1}' left uncommitted tracked edits in worktree. Clean/fix '{1}' "
                                "and repair '{2}' before resuming."
                            ).format(
                                it["rec"].get("shadow_verify_log"),
                                suspended_task_id or "downstream",
                                it["rec"]["id"],
                            ),
                        })
                persist()

        if stopped and suspended_task_id:
            # Find earliest non-PASS task in manifest order so `--start-from` never skips an unrepaired task
            first_unpassed = next(
                (r["id"] for r in state["tasks"][start_idx:] if r["status"] not in ("PASS", "SKIPPED")),
                suspended_task_id,
            )
            emit("[pi-queue] SUSPEND resume_with=--start-from {0}".format(first_unpassed))
    finally:
        shadow_tracker.trigger_abort("Queue shutting down")
        if shadow_thread is not None:
            shadow_q.put(None)
            shadow_thread.join(timeout=5.0)
        shadow_mgr.cleanup()

    if stopped:
        with _state_lock:
            for r in state["tasks"]:
                if r["status"] in ("SHADOW_VERIFYING", "LEDGER_PENDING"):
                    r["status"] = "ABORTED_BY_SHADOW"
                    if not r.get("error"):
                        r["error"] = "Interrupted before shadow verification / ledger repair completed"
        failed_recs = [r for r in state["tasks"] if r["status"] not in ("PASS", "SKIPPED", "QUEUED")]
        # Soft failures (exit code 1): FAIL_MAX_REPAIRS and LEDGER_UNREPAIRED; everything else is hard error/blocked (exit code 2)
        has_hard_err = any(r["status"] not in ("FAIL_MAX_REPAIRS", "LEDGER_UNREPAIRED") for r in failed_recs)
        queue_status, code = ("HAS_BLOCKED_OR_ERROR", 2) if has_hard_err else ("HAS_FAIL", 1)
    else:
        queue_status, code = "ALL_PASS", 0
        if q["final_verify"]:
            emit("[pi-queue] RUNNING final_verify tier={0}".format(q["final_verify"]["thinking"]))
            fcmd = [
                args.verify_script,
                "--role",
                "verify",
                "--thinking",
                q["final_verify"]["thinking"],
                "--cwd",
                q["cwd"],
                "--prompt-file",
                q["final_verify"]["prompt_file"],
            ]
            if stall_timeout is not None:
                fcmd += ["--stall-timeout", str(stall_timeout)]
            pre_fv_head = git(top, "rev-parse", "HEAD").stdout.strip()
            pre_fv_status = H.capture_git_status_snapshot(top)
            fv_timeout = step_timeout if step_timeout > 0 else timeout
            fattempt = 0
            fv_changed: List[str] = []
            while True:
                fsuffix = "" if fattempt == 0 else "-retry{0}".format(fattempt)
                fv_log = os.path.join(log_dir, "final-verify{0}.log".format(fsuffix))
                frc, ftimeout = run_with_timeout(fcmd, q["cwd"], fv_log, fv_timeout)
                pv = parse_verify_log(fv_log)
                if ftimeout:
                    fstat = "TIMEOUT"
                elif pv["blocked"]:
                    fstat = "BLOCKED"
                elif frc != 0:
                    fstat = "VERIFY_ERROR"
                elif pv["verdict"] is None:
                    fstat = "INVALID_VERDICT"
                else:
                    fstat = pv["verdict"]
                try:
                    fv_changed = H.collect_changed_paths_since_snapshot(top, pre_fv_head, pre_fv_status)
                except Exception:
                    fv_changed = ["(git snapshot check failed)"]
                if fv_changed:
                    fstat = "VERIFY_WROTE_FILES"
                if fstat == "VERIFY_ERROR" and not fv_changed and fattempt < transient_retries:
                    reason = find_transient_error_reason(fv_log)
                    if reason:
                        fattempt += 1
                        emit(
                            "[pi-queue] RETRY final_verify attempt={0}/{1} reason={2}".format(
                                fattempt, transient_retries, reason
                            )
                        )
                        if retry_backoff > 0:
                            time.sleep(retry_backoff)
                        continue
                break
            state["final_verify"] = {
                "status": fstat,
                "log": fv_log,
                "exit_code": frc,
                "transient_retries_used": fattempt,
                "changed_files": fv_changed,
            }
            if fstat == "PASS":
                emit("[pi-queue] DONE final_verify status=PASS")
            else:
                extra = " changed={0}".format(",".join(fv_changed[:5])) if fv_changed else ""
                emit(
                    "[pi-queue] ALERT final_verify status={0}{1} log={2} (module repair is coordinator-driven, <=2 rounds; resume_with=--only-final-verify)".format(
                        fstat, extra, fv_log
                    )
                )
                queue_status, code = ("HAS_FAIL", 1) if fstat == "FAIL" else ("HAS_BLOCKED_OR_ERROR", 2)

    state["queue_status"] = queue_status
    persist()
    print("=== pi-queue COMPLETE ===")
    print("queue_id:     {0}".format(q["queue_id"]))
    print("cwd/branch:   {0} / {1}".format(q["cwd"], git_state["branch"]))
    print("base_head:    {0}".format(git_state["head"]))
    print("verify_mode:  {0}".format(q["verify_mode"]))
    print("board_file:   {0}".format(board))
    print("summary_json: {0}".format(summary))
    for r in state["tasks"]:
        print(
            "- {0}: gate={1} status={2} dur={3}s commit={4} changed={5}".format(
                r["id"],
                r.get("resolved_gate", "sync"),
                r["status"],
                r["duration_sec"],
                (r["commit"] or "-")[:12],
                len(r["changed_files"]),
            )
        )
        if r["status"] not in ("PASS", "SKIPPED", "QUEUED"):
            print("  error: {0}".format(r["error"]))
            err_log = r.get("shadow_verify_log") or r["runner_log"]
            print("  --- log tail ({0}) ---".format(err_log))
            print(H.read_tail_lines(err_log, 20))
            print("  resume: --start-from {0}".format(r["id"]))
    if state.get("batch_repair"):
        print(
            "batch_repair: {0} (rounds={1})".format(
                state["batch_repair"]["status"], state["batch_repair"]["rounds_run"]
            )
        )
    if state["final_verify"]:
        print("final_verify: {0} ({1})".format(state["final_verify"]["status"], state["final_verify"]["log"]))
    print("QUEUE_STATUS: {0}".format(queue_status))
    return code


if __name__ == "__main__":
    sys.exit(main())
