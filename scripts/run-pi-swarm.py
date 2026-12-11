#!/usr/bin/env python3
"""Concurrent Wave orchestrator for pi-codex-orchestrator.

Runs multiple independent run-pi-loop.sh tasks in parallel with:
- Pre-flight whitelist collision detection across tasks sharing a repository/workspace
- Optional automatic isolated git worktree creation per task
- Optional per-worktree bootstrap command
- Staggered launch & bounded concurrency (default 2, max 4)
- Per-task timeout with process-group termination
- Post-run git whitelist verification against pre-run snapshots
- Out-of-repo atomic board.md and summary.json generation
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

ALLOWED_THINKING = ("off", "low", "medium", "high", "xhigh", "max")
ALLOWED_EXEC_ROLES = ("exec", "exec-edit")
ALLOWED_MAX_REPAIRS = (0, 1, 2)
ALLOWED_LANES = ("green", "yellow", "red")
LANE_DEFAULT_MAX_WHITELIST = {"green": 10, "yellow": 6, "red": 4}
DEFAULT_MAX_WHITELIST_FILES = 6
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FINAL_STATUS_RE = re.compile(r"^\s*FINAL_STATUS:\s*(\S+)\s*$")

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
SKILL_ROOT = os.path.realpath(os.path.dirname(SCRIPT_DIR))
DEFAULT_LOOP_SCRIPT = os.path.join(SCRIPT_DIR, "run-pi-loop.sh")


class SwarmValidationError(Exception):
    """Raised when CLI arguments, manifest, paths, or git preconditions fail."""


def die(msg: str, code: int = 1) -> None:
    sys.stderr.write("[run-pi-swarm.py] ERROR: {0}\n".format(msg))
    sys.exit(code)


def is_same_or_inside(target: str, parent: str) -> bool:
    """Return True if resolved realpath `target` equals or lies inside `parent`."""
    if not parent:
        return False
    t = os.path.realpath(target)
    p = os.path.realpath(parent)
    if p == "/":
        return True
    return t == p or t.startswith(p + os.sep)


def check_no_symlink_target(raw_path: str, label: str) -> None:
    abs_path = os.path.abspath(raw_path)
    if os.path.islink(abs_path):
        raise SwarmValidationError(
            "{0} must not be a symlink: {1}".format(label, raw_path)
        )


def ensure_outside_protected_dirs(
    candidate: str,
    label: str,
    protected_dirs: List[Tuple[str, str]],
) -> str:
    check_no_symlink_target(candidate, label)
    resolved = os.path.realpath(candidate)
    for desc, pdir in protected_dirs:
        if is_same_or_inside(resolved, pdir):
            raise SwarmValidationError(
                "{0} ({1}) must not be inside {2} ({3})".format(
                    label, resolved, desc, pdir
                )
            )
    return resolved


def run_cmd(
    cmd: List[str],
    cwd: Optional[str] = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        check=False,
    )


def git_probe(directory: str) -> Optional[Dict[str, str]]:
    """Return git metadata for `directory`, or None if not in a git work tree."""
    res_top = run_cmd(["git", "-C", directory, "rev-parse", "--show-toplevel"])
    if res_top.returncode != 0:
        return None
    toplevel = os.path.realpath(res_top.stdout.strip())

    res_prefix = run_cmd(["git", "-C", directory, "rev-parse", "--show-prefix"])
    prefix = ""
    if res_prefix.returncode == 0:
        prefix = res_prefix.stdout.strip().replace("\\", "/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"

    res_common = run_cmd(
        ["git", "-C", directory, "rev-parse", "--path-format=absolute", "--git-common-dir"]
    )
    if res_common.returncode == 0 and res_common.stdout.strip():
        common_dir = os.path.realpath(res_common.stdout.strip())
    else:
        res_common_rel = run_cmd(
            ["git", "-C", directory, "rev-parse", "--git-common-dir"]
        )
        if res_common_rel.returncode != 0 or not res_common_rel.stdout.strip():
            common_dir = toplevel
        else:
            raw_common = res_common_rel.stdout.strip()
            if not os.path.isabs(raw_common):
                raw_common = os.path.join(directory, raw_common)
            common_dir = os.path.realpath(raw_common)

    return {
        "toplevel": toplevel,
        "prefix": prefix,
        "common_dir": common_dir,
    }


def resolve_git_commit(repo_dir: str, ref: str) -> str:
    res = run_cmd(
        ["git", "-C", repo_dir, "rev-parse", "--verify", "{0}^{{commit}}".format(ref)]
    )
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or "unknown git error"
        raise SwarmValidationError(
            "Invalid git base ref '{0}' in repo '{1}': {2}".format(ref, repo_dir, err)
        )
    return res.stdout.strip()


def validate_prompt_file(path: str, label: str) -> str:
    if not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise SwarmValidationError("{0} is missing or unreadable: {1}".format(label, path))
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            has_content = any(line.strip() != "" for line in f)
    except OSError as exc:
        raise SwarmValidationError("Failed reading {0} ({1}): {2}".format(label, path, exc))
    if not has_content:
        raise SwarmValidationError("{0} cannot be empty or whitespace-only: {1}".format(label, path))
    return os.path.realpath(path)


def normalize_whitelist_entry(raw_entry: Any, task_id: str) -> str:
    if not isinstance(raw_entry, str):
        raise SwarmValidationError(
            "Task '{0}' whitelist entries must be strings, got {1}".format(
                task_id, type(raw_entry).__name__
            )
        )
    s = raw_entry.strip().replace("\\", "/")
    if not s:
        raise SwarmValidationError(
            "Task '{0}' contains an empty whitelist path".format(task_id)
        )
    if s.startswith("/"):
        raise SwarmValidationError(
            "Task '{0}' whitelist path must be relative, got absolute path: {1}".format(
                task_id, raw_entry
            )
        )
    if re.match(r"^[A-Za-z]:/", s):
        raise SwarmValidationError(
            "Task '{0}' whitelist path must be relative, got drive path: {1}".format(
                task_id, raw_entry
            )
        )
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    if not s or s in (".", ".."):
        raise SwarmValidationError(
            "Task '{0}' whitelist path is invalid: {1}".format(task_id, raw_entry)
        )
    segments = [seg for seg in s.split("/") if seg != ""]
    if any(seg == ".." for seg in segments):
        raise SwarmValidationError(
            "Task '{0}' whitelist path must not contain '..': {1}".format(
                task_id, raw_entry
            )
        )
    norm = posixpath.normpath("/".join(segments))
    if norm in ("", ".", "..") or norm.startswith("/") or norm.startswith("../"):
        raise SwarmValidationError(
            "Task '{0}' whitelist path resolves outside workspace: {1}".format(
                task_id, raw_entry
            )
        )
    return norm


def paths_overlap(p1: str, p2: str) -> bool:
    return p1 == p2 or p1.startswith(p2 + "/") or p2.startswith(p1 + "/")


def path_matches_whitelist(changed_path: str, whitelist: List[str]) -> bool:
    c = changed_path.strip().replace("\\", "/")
    while c.startswith("./"):
        c = c[2:]
    c = c.rstrip("/")
    if not c:
        return True
    for w in whitelist:
        if c == w or c.startswith(w + "/"):
            return True
    return False


def parse_max_whitelist_files_opt(raw_val: str) -> Optional[int]:
    s = str(raw_val).strip().lower()
    if s in ("auto", "lane"):
        return None
    if s in ("0", "unlimited", "none", "off"):
        return 0
    try:
        v = int(s)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --max-whitelist-files '{0}' (use 'auto', '0'/'unlimited', or positive integer)".format(
                raw_val
            )
        )
    if v < 0:
        raise SwarmValidationError(
            "Invalid --max-whitelist-files '{0}' (must be >= 0 or 'auto')".format(raw_val)
        )
    return v


def validate_whitelist_granularity(
    task_id: str,
    whitelist: List[str],
    lane: Optional[str],
    cli_max_files: Optional[int],
    allow_large_whitelist: bool,
) -> None:
    if allow_large_whitelist or cli_max_files == 0:
        return
    if cli_max_files is not None and cli_max_files > 0:
        cap = cli_max_files
    elif lane in LANE_DEFAULT_MAX_WHITELIST:
        cap = LANE_DEFAULT_MAX_WHITELIST[lane]
    else:
        cap = DEFAULT_MAX_WHITELIST_FILES
    if len(whitelist) > cap:
        lane_hint = "lane='{0}'".format(lane) if lane else "default/yellow lane"
        raise SwarmValidationError(
            "Task '{0}' has {1} whitelist entries, exceeding {2} cap of {3} files "
            "(fat tasks cause 600s/900s step timeouts and burn repair budgets; "
            "split into 3~5-file cohesive tasks, or set \"allow_large_whitelist\": true if unavoidable)".format(
                task_id, len(whitelist), lane_hint, cap
            )
        )


def resolve_manifest_rel(raw_path: str, base_dir: str) -> str:
    expanded = os.path.expanduser(raw_path)
    if os.path.isabs(expanded):
        return expanded
    return os.path.join(base_dir, expanded)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run-pi-swarm.sh",
        description="Run multiple independent run-pi-loop.sh tasks in parallel with worktree isolation and whitelist guards.",
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to wave-manifest.json",
    )
    parser.add_argument(
        "--concurrency",
        default="2",
        help="Max concurrent pi-loop workers (1..4, default: 2)",
    )
    parser.add_argument(
        "--stagger",
        default="3.0",
        help="Minimum seconds between consecutive task starts (default: 3.0)",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Override manifest top-level git repository path for auto-worktree tasks",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Override manifest top-level git base ref (default: HEAD)",
    )
    parser.add_argument(
        "--worktree-root",
        default=None,
        help="Directory for auto-created git worktrees (default: <log-dir>/worktrees)",
    )
    parser.add_argument(
        "--bootstrap-cmd",
        default=None,
        help="Override manifest top-level bootstrap command executed inside each newly created worktree",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for swarm board/summary/task logs outside repos & skill dir (default: mktemp in $TMPDIR)",
    )
    parser.add_argument(
        "--task-timeout",
        default="0",
        help="Per-task timeout in seconds; 0 disables timeout (default: 0)",
    )
    parser.add_argument(
        "--step-timeout",
        default="0",
        help="Per-step (single exec/verify) timeout seconds passed to run-pi-loop.sh; 0 disables (default: 0)",
    )
    parser.add_argument(
        "--stall-timeout",
        default=None,
        help="Upstream connection stall watchdog seconds passed to run-pi-loop.sh / run-pi.sh (default: 240 in run-pi.sh; 0 disables)",
    )
    parser.add_argument(
        "--max-thinking",
        default="high",
        help="Default auto-escalation thinking ceiling for repair rounds (default: high; pass xhigh for red-lane core algorithm waves)",
    )
    parser.add_argument(
        "--transient-retries",
        default="1",
        help="Auto-retry count (0..2) per step on transient network/upstream errors (default: 1)",
    )
    parser.add_argument(
        "--retry-backoff",
        default="3.0",
        help="Seconds to sleep before a transient retry (default: 3.0)",
    )
    parser.add_argument(
        "--summary-lines",
        default="40",
        help="Max tail lines passed to run-pi-loop.sh --summary-lines (default: 40)",
    )
    parser.add_argument(
        "--max-whitelist-files",
        default="auto",
        help="Max whitelist entries per task to prevent fat-task timeouts ('auto' uses lane cap red=4/yellow=6/green=10; '0' disables; default: auto)",
    )
    parser.add_argument(
        "--converging-extra-repair",
        default="1",
        help="Allow +1 final converging micro-fix round (2+1 lock) when defects strictly decrease in-whitelist with no BLOCKED (0 or 1, default: 1)",
    )
    parser.add_argument(
        "--loop-script",
        default=DEFAULT_LOOP_SCRIPT,
        help="Path to run-pi-loop.sh (default: sibling scripts/run-pi-loop.sh)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate manifest, paths, and whitelist collisions without creating directories or running tasks",
    )
    return parser.parse_args(argv)


def parse_validated_options(args: argparse.Namespace) -> Dict[str, Any]:
    # Concurrency
    try:
        concurrency = int(args.concurrency)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --concurrency '{0}'. Must be an integer between 1 and 4".format(
                args.concurrency
            )
        )
    if concurrency < 1 or concurrency > 4:
        raise SwarmValidationError(
            "Invalid --concurrency '{0}'. Allowed range: 1..4".format(concurrency)
        )

    # Stagger
    try:
        stagger = float(args.stagger)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --stagger '{0}'. Must be a number >= 0".format(args.stagger)
        )
    if stagger < 0 or stagger != stagger:  # reject negative & NaN
        raise SwarmValidationError(
            "Invalid --stagger '{0}'. Must be >= 0".format(args.stagger)
        )

    # Task timeout
    try:
        task_timeout = float(args.task_timeout)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --task-timeout '{0}'. Must be a number >= 0".format(
                args.task_timeout
            )
        )
    if task_timeout < 0 or task_timeout != task_timeout:
        raise SwarmValidationError(
            "Invalid --task-timeout '{0}'. Must be >= 0".format(args.task_timeout)
        )

    # Step timeout
    try:
        step_timeout = float(args.step_timeout)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --step-timeout '{0}'. Must be a number >= 0".format(
                args.step_timeout
            )
        )
    if step_timeout < 0 or step_timeout != step_timeout:
        raise SwarmValidationError(
            "Invalid --step-timeout '{0}'. Must be >= 0".format(args.step_timeout)
        )

    stall_timeout: Optional[float] = None
    if args.stall_timeout is not None:
        try:
            stall_timeout = float(args.stall_timeout)
        except ValueError:
            raise SwarmValidationError(
                "Invalid --stall-timeout '{0}'. Must be a number >= 0".format(args.stall_timeout)
            )
        if stall_timeout < 0 or stall_timeout != stall_timeout:
            raise SwarmValidationError(
                "Invalid --stall-timeout '{0}'. Must be >= 0".format(args.stall_timeout)
            )

    if args.max_thinking not in ALLOWED_THINKING:
        raise SwarmValidationError(
            "Invalid --max-thinking '{0}'; allowed: {1}".format(
                args.max_thinking, ", ".join(ALLOWED_THINKING)
            )
        )
    max_thinking = args.max_thinking

    # Transient retries & backoff
    try:
        transient_retries = int(str(args.transient_retries))
    except ValueError:
        raise SwarmValidationError(
            "Invalid --transient-retries '{0}'. Allowed integers: 0, 1, 2".format(
                args.transient_retries
            )
        )
    if transient_retries < 0 or transient_retries > 2:
        raise SwarmValidationError(
            "Invalid --transient-retries '{0}'. Allowed range: 0..2".format(
                args.transient_retries
            )
        )
    try:
        retry_backoff = float(args.retry_backoff)
    except ValueError:
        raise SwarmValidationError(
            "Invalid --retry-backoff '{0}'. Must be a number >= 0".format(
                args.retry_backoff
            )
        )
    if retry_backoff < 0 or retry_backoff != retry_backoff:
        raise SwarmValidationError(
            "Invalid --retry-backoff '{0}'. Must be >= 0".format(args.retry_backoff)
        )

    # Summary lines
    if not re.match(r"^[1-9][0-9]*$", str(args.summary_lines)):
        raise SwarmValidationError(
            "Invalid --summary-lines '{0}'. Must be a positive integer".format(
                args.summary_lines
            )
        )
    summary_lines = int(args.summary_lines)

    max_whitelist_files = parse_max_whitelist_files_opt(args.max_whitelist_files)
    if str(args.converging_extra_repair) not in ("0", "1"):
        raise SwarmValidationError(
            "Invalid --converging-extra-repair '{0}'. Allowed: 0, 1".format(
                args.converging_extra_repair
            )
        )
    converging_extra_repair = int(str(args.converging_extra_repair))

    # Loop script
    loop_script_raw = os.path.abspath(os.path.expanduser(args.loop_script))
    if not os.path.isfile(loop_script_raw) or not os.access(loop_script_raw, os.X_OK):
        raise SwarmValidationError(
            "Missing or non-executable --loop-script: {0}".format(loop_script_raw)
        )
    loop_script = os.path.realpath(loop_script_raw)

    # Manifest file
    manifest_abs = os.path.abspath(os.path.expanduser(args.manifest))
    if not os.path.isfile(manifest_abs) or not os.access(manifest_abs, os.R_OK):
        raise SwarmValidationError(
            "Manifest file is missing or unreadable: {0}".format(args.manifest)
        )
    manifest_real = os.path.realpath(manifest_abs)

    return {
        "concurrency": concurrency,
        "stagger": stagger,
        "task_timeout": task_timeout,
        "step_timeout": step_timeout,
        "stall_timeout": stall_timeout,
        "max_thinking": max_thinking,
        "transient_retries": transient_retries,
        "retry_backoff": retry_backoff,
        "summary_lines": summary_lines,
        "max_whitelist_files": max_whitelist_files,
        "converging_extra_repair": converging_extra_repair,
        "loop_script": loop_script,
        "manifest_path": manifest_real,
        "manifest_dir": os.path.dirname(manifest_real),
        "cli_repo": os.path.abspath(os.path.expanduser(args.repo)) if args.repo else None,
        "cli_base": args.base,
        "cli_bootstrap_cmd": args.bootstrap_cmd,
        "cli_log_dir": os.path.abspath(os.path.expanduser(args.log_dir)) if args.log_dir else None,
        "cli_worktree_root": os.path.abspath(os.path.expanduser(args.worktree_root)) if args.worktree_root else None,
        "dry_run": bool(args.dry_run),
    }


def load_and_validate_manifest(opts: Dict[str, Any]) -> Dict[str, Any]:
    manifest_path = opts["manifest_path"]
    manifest_dir = opts["manifest_dir"]
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise SwarmValidationError(
            "Invalid JSON in manifest '{0}': {1}".format(manifest_path, exc)
        )
    except OSError as exc:
        raise SwarmValidationError(
            "Failed reading manifest '{0}': {1}".format(manifest_path, exc)
        )

    if not isinstance(data, dict):
        raise SwarmValidationError("Manifest top-level JSON value must be an object")

    wave_id = data.get("wave_id", "wave")
    if not isinstance(wave_id, str) or not ID_RE.match(wave_id):
        raise SwarmValidationError(
            "Invalid 'wave_id' ({0!r}). Must match {1}".format(wave_id, ID_RE.pattern)
        )

    top_repo_raw = data.get("repo")
    if top_repo_raw is not None and not isinstance(top_repo_raw, str):
        raise SwarmValidationError("Manifest top-level 'repo' must be a string")
    top_repo = (
        resolve_manifest_rel(top_repo_raw, manifest_dir)
        if isinstance(top_repo_raw, str) and top_repo_raw.strip()
        else None
    )

    top_base = data.get("base")
    if top_base is not None and not isinstance(top_base, str):
        raise SwarmValidationError("Manifest top-level 'base' must be a string")
    if isinstance(top_base, str) and not top_base.strip():
        top_base = None

    top_bootstrap = data.get("bootstrap_cmd")
    if top_bootstrap is not None and not isinstance(top_bootstrap, str):
        raise SwarmValidationError("Manifest top-level 'bootstrap_cmd' must be a string")
    if isinstance(top_bootstrap, str) and not top_bootstrap.strip():
        top_bootstrap = None

    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list) or len(raw_tasks) == 0:
        raise SwarmValidationError("Manifest 'tasks' must be a non-empty array")

    seen_ids: Set[str] = set()
    seen_manual_cwds: Dict[str, str] = {}
    protected_dirs: List[Tuple[str, str]] = [("skill directory", SKILL_ROOT)]
    seen_protected_set: Set[str] = {SKILL_ROOT}

    def add_protected_dir(desc: str, path: str) -> None:
        rp = os.path.realpath(path)
        if rp not in seen_protected_set:
            seen_protected_set.add(rp)
            protected_dirs.append((desc, rp))

    tasks: List[Dict[str, Any]] = []
    repo_base_cache: Dict[Tuple[str, str], str] = {}

    for idx, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            raise SwarmValidationError("tasks[{0}] must be a JSON object".format(idx))

        task_id = raw.get("id")
        if not isinstance(task_id, str) or not ID_RE.match(task_id):
            raise SwarmValidationError(
                "tasks[{0}].id ({1!r}) is invalid; must match {2}".format(
                    idx, task_id, ID_RE.pattern
                )
            )
        if task_id in seen_ids:
            raise SwarmValidationError("Duplicate task id in manifest: '{0}'".format(task_id))
        seen_ids.add(task_id)

        title = raw.get("title", task_id)
        if not isinstance(title, str) or not title.strip():
            raise SwarmValidationError("Task '{0}' title must be a non-empty string".format(task_id))

        exec_pf_raw = raw.get("exec_prompt_file")
        verify_pf_raw = raw.get("verify_prompt_file")
        if not isinstance(exec_pf_raw, str) or not exec_pf_raw.strip():
            raise SwarmValidationError("Task '{0}' missing valid 'exec_prompt_file'".format(task_id))
        if not isinstance(verify_pf_raw, str) or not verify_pf_raw.strip():
            raise SwarmValidationError("Task '{0}' missing valid 'verify_prompt_file'".format(task_id))

        exec_prompt_file = validate_prompt_file(
            resolve_manifest_rel(exec_pf_raw, manifest_dir),
            "Task '{0}' exec_prompt_file".format(task_id),
        )
        verify_prompt_file = validate_prompt_file(
            resolve_manifest_rel(verify_pf_raw, manifest_dir),
            "Task '{0}' verify_prompt_file".format(task_id),
        )

        thinking = raw.get("thinking")
        if not isinstance(thinking, str) or thinking not in ALLOWED_THINKING:
            raise SwarmValidationError(
                "Task '{0}' invalid 'thinking' ({1!r}); allowed: {2}".format(
                    task_id, thinking, ", ".join(ALLOWED_THINKING)
                )
            )

        task_max_thinking = raw.get("max_thinking", opts["max_thinking"])
        if not isinstance(task_max_thinking, str) or task_max_thinking not in ALLOWED_THINKING:
            raise SwarmValidationError(
                "Task '{0}' invalid 'max_thinking' ({1!r}); allowed: {2}".format(
                    task_id, task_max_thinking, ", ".join(ALLOWED_THINKING)
                )
            )
        if ALLOWED_THINKING.index(task_max_thinking) < ALLOWED_THINKING.index(thinking):
            task_max_thinking = thinking

        verify_thinking = raw.get("verify_thinking")
        if verify_thinking is None:
            verify_thinking = "high"
        else:
            if not isinstance(verify_thinking, str):
                raise SwarmValidationError(
                    "Task '{0}' 'verify_thinking' must be a string".format(task_id)
                )
            verify_thinking = verify_thinking.strip()
            if verify_thinking == "":
                verify_thinking = "high"
            elif verify_thinking == "auto":
                verify_thinking = None
            elif verify_thinking not in ALLOWED_THINKING:
                raise SwarmValidationError(
                    "Task '{0}' invalid 'verify_thinking' ({1!r}); allowed: {2}, auto".format(
                        task_id, verify_thinking, ", ".join(ALLOWED_THINKING)
                    )
                )

        exec_role = raw.get("exec_role", "exec")
        if not isinstance(exec_role, str) or exec_role not in ALLOWED_EXEC_ROLES:
            raise SwarmValidationError(
                "Task '{0}' invalid 'exec_role' ({1!r}); allowed: {2}".format(
                    task_id, exec_role, ", ".join(ALLOWED_EXEC_ROLES)
                )
            )

        max_repairs = raw.get("max_repairs", 2)
        if (
            isinstance(max_repairs, bool)
            or not isinstance(max_repairs, int)
            or max_repairs not in ALLOWED_MAX_REPAIRS
        ):
            raise SwarmValidationError(
                "Task '{0}' invalid 'max_repairs' ({1!r}); allowed integers: 0, 1, 2".format(
                    task_id, max_repairs
                )
            )

        lane = raw.get("lane")
        if lane is not None:
            if not isinstance(lane, str) or lane.strip().lower() not in ALLOWED_LANES:
                raise SwarmValidationError(
                    "Task '{0}' invalid 'lane' ({1!r}); allowed: {2}".format(
                        task_id, lane, ", ".join(ALLOWED_LANES)
                    )
                )
            lane = lane.strip().lower()

        post_exec_cmd = raw.get("post_exec_cmd")
        if post_exec_cmd is not None and not isinstance(post_exec_cmd, str):
            raise SwarmValidationError("Task '{0}' 'post_exec_cmd' must be a string".format(task_id))
        if isinstance(post_exec_cmd, str):
            post_exec_cmd = post_exec_cmd.strip() or None

        conv_extra = raw.get("converging_extra_repair", opts["converging_extra_repair"])
        if isinstance(conv_extra, bool) or not isinstance(conv_extra, int) or conv_extra not in (0, 1):
            raise SwarmValidationError(
                "Task '{0}' invalid 'converging_extra_repair' ({1!r}); allowed integers: 0, 1".format(
                    task_id, conv_extra
                )
            )

        allow_large_wl = raw.get("allow_large_whitelist", False)
        if not isinstance(allow_large_wl, bool):
            raise SwarmValidationError(
                "Task '{0}' 'allow_large_whitelist' must be a boolean".format(task_id)
            )

        provider = raw.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise SwarmValidationError("Task '{0}' 'provider' must be a string".format(task_id))
        if isinstance(provider, str) and not provider.strip():
            provider = None

        model = raw.get("model")
        if model is not None and not isinstance(model, str):
            raise SwarmValidationError("Task '{0}' 'model' must be a string".format(task_id))
        if isinstance(model, str) and not model.strip():
            model = None

        raw_whitelist = raw.get("whitelist")
        if not isinstance(raw_whitelist, list) or len(raw_whitelist) == 0:
            raise SwarmValidationError(
                "Task '{0}' 'whitelist' must be a non-empty array of relative paths".format(task_id)
            )
        norm_whitelist: List[str] = []
        seen_wl: Set[str] = set()
        for entry in raw_whitelist:
            norm = normalize_whitelist_entry(entry, task_id)
            if norm not in seen_wl:
                seen_wl.add(norm)
                norm_whitelist.append(norm)
        validate_whitelist_granularity(
            task_id, norm_whitelist, lane, opts["max_whitelist_files"], allow_large_wl
        )

        # Workspace configuration: manual cwd OR auto-worktree repo
        raw_cwd = raw.get("cwd")
        if raw_cwd is not None and not isinstance(raw_cwd, str):
            raise SwarmValidationError("Task '{0}' 'cwd' must be a string".format(task_id))

        task_repo_raw = raw.get("repo")
        if task_repo_raw is not None and not isinstance(task_repo_raw, str):
            raise SwarmValidationError("Task '{0}' 'repo' must be a string".format(task_id))

        task_base = raw.get("base")
        if task_base is not None and not isinstance(task_base, str):
            raise SwarmValidationError("Task '{0}' 'base' must be a string".format(task_id))
        if isinstance(task_base, str) and not task_base.strip():
            task_base = None

        task_bootstrap = raw.get("bootstrap_cmd")
        if task_bootstrap is not None and not isinstance(task_bootstrap, str):
            raise SwarmValidationError("Task '{0}' 'bootstrap_cmd' must be a string".format(task_id))
        if isinstance(task_bootstrap, str) and not task_bootstrap.strip():
            task_bootstrap = None

        task_info: Dict[str, Any] = {
            "id": task_id,
            "title": title.strip(),
            "exec_prompt_file": exec_prompt_file,
            "verify_prompt_file": verify_prompt_file,
            "thinking": thinking,
            "max_thinking": task_max_thinking,
            "verify_thinking": verify_thinking,
            "exec_role": exec_role,
            "max_repairs": max_repairs,
            "lane": lane,
            "post_exec_cmd": post_exec_cmd,
            "converging_extra_repair": conv_extra,
            "allow_large_whitelist": allow_large_wl,
            "provider": provider.strip() if provider else None,
            "model": model.strip() if model else None,
            "whitelist": norm_whitelist,
        }

        if raw_cwd and raw_cwd.strip():
            cwd_candidate = resolve_manifest_rel(raw_cwd.strip(), manifest_dir)
            if not os.path.isdir(cwd_candidate):
                raise SwarmValidationError(
                    "Task '{0}' cwd does not exist or is not a directory: {1}".format(
                        task_id, cwd_candidate
                    )
                )
            cwd_real = os.path.realpath(cwd_candidate)
            if cwd_real in seen_manual_cwds:
                raise SwarmValidationError(
                    "Tasks '{0}' and '{1}' share the same cwd ({2}); concurrent tasks must have isolated working directories".format(
                        seen_manual_cwds[cwd_real], task_id, cwd_real
                    )
                )
            seen_manual_cwds[cwd_real] = task_id
            add_protected_dir("task '{0}' cwd".format(task_id), cwd_real)

            ginfo = git_probe(cwd_real)
            if ginfo is not None:
                add_protected_dir(
                    "task '{0}' git repository".format(task_id), ginfo["toplevel"]
                )
                group_key = "git:" + ginfo["common_dir"]
                git_prefix = ginfo["prefix"]
            else:
                group_key = "dir:" + cwd_real
                git_prefix = ""

            repo_rel_whitelist = [
                posixpath.normpath(git_prefix + w) if git_prefix else w
                for w in norm_whitelist
            ]
            task_info.update(
                {
                    "mode": "manual-cwd",
                    "cwd": cwd_real,
                    "repo": ginfo["toplevel"] if ginfo else None,
                    "base": None,
                    "base_sha": None,
                    "bootstrap_cmd": None,
                    "group_key": group_key,
                    "git_prefix": git_prefix,
                    "repo_rel_whitelist": repo_rel_whitelist,
                    "in_git": ginfo is not None,
                    "git_toplevel": ginfo["toplevel"] if ginfo else None,
                    "branch": None,
                }
            )
        else:
            effective_repo_raw = (
                resolve_manifest_rel(task_repo_raw.strip(), manifest_dir)
                if isinstance(task_repo_raw, str) and task_repo_raw.strip()
                else (opts["cli_repo"] or top_repo)
            )
            if not effective_repo_raw:
                raise SwarmValidationError(
                    "Task '{0}' specifies neither 'cwd' nor 'repo' (and no --repo / top-level 'repo' was given)".format(
                        task_id
                    )
                )
            if not os.path.isdir(effective_repo_raw):
                raise SwarmValidationError(
                    "Task '{0}' repo directory does not exist: {1}".format(
                        task_id, effective_repo_raw
                    )
                )
            repo_real = os.path.realpath(effective_repo_raw)
            ginfo = git_probe(repo_real)
            if ginfo is None:
                raise SwarmValidationError(
                    "Task '{0}' repo is not a valid git repository: {1}".format(
                        task_id, repo_real
                    )
                )
            repo_toplevel = ginfo["toplevel"]
            add_protected_dir("git repository", repo_toplevel)

            effective_base = task_base or opts["cli_base"] or top_base or "HEAD"
            cache_key = (repo_toplevel, effective_base)
            if cache_key not in repo_base_cache:
                repo_base_cache[cache_key] = resolve_git_commit(
                    repo_toplevel, effective_base
                )
            base_sha = repo_base_cache[cache_key]

            effective_bootstrap = (
                task_bootstrap
                if task_bootstrap is not None
                else (
                    opts["cli_bootstrap_cmd"]
                    if opts["cli_bootstrap_cmd"] is not None
                    else top_bootstrap
                )
            )

            task_info.update(
                {
                    "mode": "auto-worktree",
                    "cwd": None,
                    "repo": repo_toplevel,
                    "base": effective_base,
                    "base_sha": base_sha,
                    "bootstrap_cmd": effective_bootstrap,
                    "group_key": "git:" + ginfo["common_dir"],
                    "git_prefix": "",
                    "repo_rel_whitelist": list(norm_whitelist),
                    "in_git": True,
                    "git_toplevel": None,  # filled after worktree creation
                    "branch": None,
                }
            )

        tasks.append(task_info)

    # Whitelist collision check within each repository/workspace group
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for t in tasks:
        groups.setdefault(t["group_key"], []).append(t)

    for gkey, gtasks in groups.items():
        n = len(gtasks)
        for i in range(n):
            for j in range(i + 1, n):
                t1 = gtasks[i]
                t2 = gtasks[j]
                for p1 in t1["repo_rel_whitelist"]:
                    for p2 in t2["repo_rel_whitelist"]:
                        if paths_overlap(p1, p2):
                            raise SwarmValidationError(
                                "Whitelist collision in {0}: task '{1}' ({2}) overlaps with task '{3}' ({4})".format(
                                    gkey, t1["id"], p1, t2["id"], p2
                                )
                            )

    # Also ensure non-git manual cwds are not parent/child directories of each other
    manual_nongit = [t for t in tasks if not t["in_git"]]
    for i in range(len(manual_nongit)):
        for j in range(i + 1, len(manual_nongit)):
            t1 = manual_nongit[i]
            t2 = manual_nongit[j]
            if is_same_or_inside(t1["cwd"], t2["cwd"]) or is_same_or_inside(t2["cwd"], t1["cwd"]):
                raise SwarmValidationError(
                    "Non-git manual cwd directories overlap: '{0}' ({1}) and '{2}' ({3})".format(
                        t1["id"], t1["cwd"], t2["id"], t2["cwd"]
                    )
                )

    return {
        "wave_id": wave_id,
        "tasks": tasks,
        "protected_dirs": protected_dirs,
    }


def resolve_dirs(opts: Dict[str, Any], protected_dirs: List[Tuple[str, str]]) -> Tuple[str, str, bool]:
    """Validate and compute (log_dir_real, worktree_root_real, log_dir_is_auto) without creating dirs."""
    raw_tmp = os.path.abspath(os.path.expanduser(os.environ.get("TMPDIR") or "/tmp"))
    default_tmp = os.path.realpath(raw_tmp) if os.path.exists(raw_tmp) else raw_tmp
    for _, pdir in protected_dirs:
        if is_same_or_inside(default_tmp, pdir):
            default_tmp = os.path.realpath("/tmp")
            break

    if opts["cli_log_dir"]:
        log_dir_real = ensure_outside_protected_dirs(
            opts["cli_log_dir"], "--log-dir", protected_dirs
        )
        log_dir_is_auto = False
    else:
        probe = os.path.join(default_tmp, "pi-swarm.probe")
        ensure_outside_protected_dirs(probe, "default log_dir", protected_dirs)
        log_dir_real = os.path.join(default_tmp, "pi-swarm.XXXXXX")
        log_dir_is_auto = True

    if opts["cli_worktree_root"]:
        wt_root_real = ensure_outside_protected_dirs(
            opts["cli_worktree_root"], "--worktree-root", protected_dirs
        )
        if not log_dir_is_auto and wt_root_real == log_dir_real:
            raise SwarmValidationError(
                "--worktree-root must not equal --log-dir ({0}); use a subdirectory like {0}/worktrees".format(
                    log_dir_real
                )
            )
    else:
        wt_root_real = os.path.join(log_dir_real, "worktrees")

    return log_dir_real, wt_root_real, log_dir_is_auto


def print_dry_run(
    opts: Dict[str, Any],
    manifest: Dict[str, Any],
    log_dir_preview: str,
    wt_root_preview: str,
) -> None:
    print("=== run-pi-swarm.sh DRY RUN ===")
    print("wave_id:        {0}".format(manifest["wave_id"]))
    print("manifest:       {0}".format(opts["manifest_path"]))
    print("concurrency:    {0}".format(opts["concurrency"]))
    print("stagger_sec:    {0}".format(opts["stagger"]))
    print("task_timeout:   {0}".format(opts["task_timeout"]))
    print("step_timeout:   {0}".format(opts["step_timeout"]))
    print("retries:        {0} (backoff={1}s)".format(opts["transient_retries"], opts["retry_backoff"]))
    print("summary_lines:  {0}".format(opts["summary_lines"]))
    print("loop_script:    {0}".format(opts["loop_script"]))
    print("log_dir:        {0}".format(log_dir_preview))
    print("worktree_root:  {0}".format(wt_root_preview))
    print("task_count:     {0}".format(len(manifest["tasks"])))
    for idx, t in enumerate(manifest["tasks"], 1):
        print("")
        print("[Task {0}/{1}] id={2} title={3}".format(idx, len(manifest["tasks"]), t["id"], t["title"]))
        print("  mode:             {0}".format(t["mode"]))
        if t["mode"] == "auto-worktree":
            print("  repo:             {0}".format(t["repo"]))
            print("  base:             {0} ({1})".format(t["base"], t["base_sha"][:12]))
            print("  planned_worktree: {0}".format(os.path.join(wt_root_preview, t["id"])))
            if t["bootstrap_cmd"]:
                print("  bootstrap_cmd:    {0}".format(t["bootstrap_cmd"]))
        else:
            print("  cwd:              {0}".format(t["cwd"]))
        print("  thinking:         {0} (max={1})".format(t["thinking"], t["max_thinking"]))
        print("  verify_thinking:  {0}".format(t["verify_thinking"] or "(auto)"))
        print("  exec_role:        {0}".format(t["exec_role"]))
        print("  max_repairs:      {0}".format(t["max_repairs"]))
        if t["provider"]:
            print("  provider:         {0}".format(t["provider"]))
        if t["model"]:
            print("  model:            {0}".format(t["model"]))
        print("  whitelist:        {0}".format(", ".join(t["whitelist"])))
        print("  exec_prompt_file: {0}".format(t["exec_prompt_file"]))
        print("  verify_prompt:    {0}".format(t["verify_prompt_file"]))


def atomic_write_text(path: str, content: str) -> None:
    check_no_symlink_target(path, os.path.basename(path))
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(
        parent,
        ".tmp.{0}.{1}.{2}".format(
            os.path.basename(path), os.getpid(), threading.get_ident()
        ),
    )
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, path)


def file_fingerprint(full_path: str) -> Optional[str]:
    if os.path.islink(full_path):
        try:
            target = os.readlink(full_path)
            return "SYMLINK:" + hashlib.sha256(
                target.encode("utf-8", "surrogateescape")
            ).hexdigest()
        except OSError:
            return None
    if os.path.isfile(full_path):
        h = hashlib.sha256()
        try:
            with open(full_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            return "FILE:" + h.hexdigest()
        except OSError:
            return None
    if os.path.isdir(full_path):
        return "DIR"
    return None


def capture_git_status_snapshot(toplevel: str) -> Dict[str, Tuple[str, Optional[str]]]:
    """Capture {repo_rel_path: (xy_status, fingerprint)} from git status --porcelain=v1 -uall -z."""
    res = subprocess.run(
        ["git", "-C", toplevel, "status", "--porcelain=v1", "-uall", "-z"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    tokens = res.stdout.split(b"\x00")
    snapshot: Dict[str, Tuple[str, Optional[str]]] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", "replace")
        path = tok[3:].decode("utf-8", "surrogateescape").replace("\\", "/")
        fp = file_fingerprint(os.path.join(toplevel, path))
        snapshot[path] = (xy, fp)
        if ("R" in xy or "C" in xy) and i < len(tokens):
            old_path = tokens[i].decode("utf-8", "surrogateescape").replace("\\", "/")
            i += 1
            old_fp = file_fingerprint(os.path.join(toplevel, old_path))
            snapshot[old_path] = (xy + ":ORIG", old_fp)
    return snapshot


def collect_committed_paths(toplevel: str, pre_head: str, post_head: str) -> Set[str]:
    if pre_head == post_head:
        return set()
    res = subprocess.run(
        ["git", "-C", toplevel, "diff", "--name-status", "-z", "{0}..{1}".format(pre_head, post_head)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    tokens = res.stdout.split(b"\x00")
    changed: Set[str] = set()
    i = 0
    while i < len(tokens):
        st_tok = tokens[i]
        i += 1
        if not st_tok:
            continue
        status = st_tok.decode("ascii", "replace")
        if status.startswith("R") or status.startswith("C"):
            if i < len(tokens):
                changed.add(tokens[i].decode("utf-8", "surrogateescape").replace("\\", "/"))
                i += 1
            if i < len(tokens):
                changed.add(tokens[i].decode("utf-8", "surrogateescape").replace("\\", "/"))
                i += 1
        else:
            if i < len(tokens):
                changed.add(tokens[i].decode("utf-8", "surrogateescape").replace("\\", "/"))
                i += 1
    return changed


def collect_changed_paths_since_snapshot(
    toplevel: str,
    pre_head: str,
    pre_status: Dict[str, Tuple[str, Optional[str]]],
) -> List[str]:
    post_head = run_cmd(["git", "-C", toplevel, "rev-parse", "HEAD"]).stdout.strip()
    changed: Set[str] = set()
    if post_head and pre_head:
        changed.update(collect_committed_paths(toplevel, pre_head, post_head))
    post_status = capture_git_status_snapshot(toplevel)
    for path, val in post_status.items():
        if path not in pre_status or pre_status[path] != val:
            changed.add(path)
    for path in pre_status:
        if path not in post_status:
            changed.add(path)
    return sorted(changed)


def parse_final_status(log_path: str) -> Optional[str]:
    if not os.path.isfile(log_path):
        return None
    found: Optional[str] = None
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = FINAL_STATUS_RE.match(line.rstrip("\r\n"))
            if m:
                found = m.group(1)
    return found


def render_board_md(state: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# Pi Swarm Wave Board: `{0}`".format(state["wave_id"]))
    lines.append("")
    lines.append("- **Started**: `{0}`".format(state["started_at"]))
    lines.append("- **Updated**: `{0}`".format(state["updated_at"]))
    lines.append("- **Log Dir**: `{0}`".format(state["log_dir"]))
    lines.append(
        "- **Concurrency / Stagger**: `{0}` workers / `{1}s`".format(
            state["concurrency"], state["stagger"]
        )
    )
    if state.get("swarm_status"):
        lines.append("- **Swarm Status**: `{0}`".format(state["swarm_status"]))
    lines.append("")
    lines.append("| Task ID | Title | Tier | Status | Duration | Branch / Worktree | Changed | Runner Log |")
    lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for t in state["tasks"]:
        dur = "{0:.1f}s".format(t["duration_sec"]) if t["duration_sec"] is not None else "-"
        loc = t.get("branch") or t.get("cwd") or "-"
        if t.get("branch") and t.get("cwd"):
            loc = "`{0}` (`{1}`)".format(t["branch"], t["cwd"])
        else:
            loc = "`{0}`".format(loc)
        chg = str(len(t.get("changed_files", [])))
        if t.get("whitelist_violations"):
            chg += " (VIOLATION: {0})".format(len(t["whitelist_violations"]))
        rlog = "`{0}`".format(t["runner_log"]) if t.get("runner_log") else "-"
        lines.append(
            "| `{0}` | {1} | `{2}` | **{3}** | {4} | {5} | {6} | {7} |".format(
                t["id"],
                t["title"].replace("|", "\\|"),
                t["thinking"],
                t["status"],
                dur,
                loc.replace("|", "\\|"),
                chg,
                rlog,
            )
        )

    issues = [
        t
        for t in state["tasks"]
        if t["status"] not in ("QUEUED", "BOOTSTRAPPING", "RUNNING", "PASS")
    ]
    if issues:
        lines.append("")
        lines.append("## Exceptions / Blockers / Violations")
        for t in issues:
            lines.append("### `{0}` ({1})".format(t["id"], t["status"]))
            if t.get("error"):
                lines.append("- Detail: {0}".format(t["error"]))
            if t.get("final_status"):
                lines.append("- Loop FINAL_STATUS: `{0}` (rc={1})".format(t["final_status"], t.get("exit_code")))
            if t.get("whitelist_violations"):
                lines.append(
                    "- Whitelist violations: `{0}`".format(
                        ", ".join(t["whitelist_violations"])
                    )
                )
            if t.get("runner_log"):
                lines.append("- Runner log: `{0}`".format(t["runner_log"]))

    auto_wts = [t for t in state["tasks"] if t["mode"] == "auto-worktree" and t.get("cwd")]
    if auto_wts:
        lines.append("")
        lines.append("## Review & Cleanup Hints (Manual Coordinator Action Required)")
        lines.append("Auto-created worktrees and branches are preserved for diff review:")
        for t in auto_wts:
            lines.append(
                "- `{0}`: `git -C {1} status --short && git -C {1} diff` (branch `{2}`; remove after merge: `git -C {3} worktree remove {1}`)"
                .format(t["id"], t["cwd"], t.get("branch") or "-", t["repo"])
            )

    lines.append("")
    return "\n".join(lines)


def create_auto_worktree(
    task: Dict[str, Any],
    wave_id: str,
    wt_root: str,
) -> Tuple[str, str]:
    repo = task["repo"]
    base_sha = task["base_sha"]
    wt_dir = os.path.join(wt_root, task["id"])
    if os.path.exists(wt_dir) or os.path.islink(wt_dir):
        raise RuntimeError("Target worktree directory already exists: {0}".format(wt_dir))

    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    branch = None
    for _ in range(5):
        candidate = "pi-swarm/{0}/{1}-{2}-{3}".format(
            wave_id, task["id"], ts, secrets.token_hex(2)
        )
        chk = run_cmd(
            ["git", "-C", repo, "show-ref", "--verify", "--quiet", "refs/heads/" + candidate]
        )
        if chk.returncode != 0:
            branch = candidate
            break
    if not branch:
        raise RuntimeError("Failed generating unique git branch name for task '{0}'".format(task["id"]))

    res = run_cmd(
        ["git", "-C", repo, "worktree", "add", "-b", branch, wt_dir, base_sha]
    )
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or "git worktree add failed"
        raise RuntimeError(err)
    return os.path.realpath(wt_dir), branch


def read_tail_lines(path: str, n: int = 20) -> str:
    if not path or not os.path.isfile(path):
        return "(log file not created)"
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    return "".join(lines[-n:]).rstrip("\n")


def extract_blocked_alert_lines(
    log_path: str, max_lines: int = 3, max_chars: int = 240
) -> List[str]:
    """Extract up to `max_lines` readable blocker summary lines from `runner.log`."""
    if not log_path or not os.path.isfile(log_path):
        return []
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        raw_lines = [ln.rstrip("\r\n").strip() for ln in f]

    def is_noise(s: str) -> bool:
        if not s:
            return True
        if s.startswith("===") or s.startswith("---"):
            return True
        if s.startswith("log_dir:") or s.startswith("STATUS:") or s.startswith("FINAL_STATUS:"):
            return True
        return False

    priority: List[str] = []
    for s in raw_lines:
        if is_noise(s):
            continue
        if ("阻断原因" in s) or ("待确认" in s) or ("原因" in s) or ("conflict" in s.lower()):
            priority.append(s[:max_chars])

    if priority:
        return priority[:max_lines]

    # Fallback: last non-noise lines before STATUS: BLOCKED (or EOF)
    cutoff = len(raw_lines)
    for idx in range(len(raw_lines) - 1, -1, -1):
        if re.match(r"^STATUS:\s*BLOCKED\s*$", raw_lines[idx]):
            cutoff = idx
            break
    fallback: List[str] = []
    for s in raw_lines[:cutoff]:
        if not is_noise(s):
            fallback.append(s[:max_chars])
    return fallback[-max_lines:]


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        opts = parse_validated_options(args)
        manifest = load_and_validate_manifest(opts)
        log_dir_preview, wt_root_preview, log_dir_is_auto = resolve_dirs(
            opts, manifest["protected_dirs"]
        )
    except SwarmValidationError as exc:
        die(str(exc), 1)

    if opts["dry_run"]:
        print_dry_run(opts, manifest, log_dir_preview, wt_root_preview)
        return 0

    # Materialize out-of-repo log_dir & worktree_root
    if log_dir_is_auto:
        raw_tmp = os.path.abspath(os.path.expanduser(os.environ.get("TMPDIR") or "/tmp"))
        base_tmp = os.path.realpath(raw_tmp) if os.path.exists(raw_tmp) else raw_tmp
        for _, pdir in manifest["protected_dirs"]:
            if is_same_or_inside(base_tmp, pdir):
                base_tmp = os.path.realpath("/tmp")
                break
        log_dir = os.path.realpath(tempfile.mkdtemp(prefix="pi-swarm.", dir=base_tmp))
    else:
        os.makedirs(log_dir_preview, exist_ok=True)
        log_dir = ensure_outside_protected_dirs(
            log_dir_preview, "--log-dir", manifest["protected_dirs"]
        )

    if opts["cli_worktree_root"]:
        os.makedirs(wt_root_preview, exist_ok=True)
        wt_root = ensure_outside_protected_dirs(
            wt_root_preview, "--worktree-root", manifest["protected_dirs"]
        )
    else:
        wt_root = os.path.join(log_dir, "worktrees")
        os.makedirs(wt_root, exist_ok=True)
        wt_root = os.path.realpath(wt_root)

    started_dt = datetime.datetime.now(datetime.timezone.utc).astimezone()
    state_lock = threading.Lock()
    start_lock = threading.Lock()
    stderr_lock = threading.Lock()
    last_start_monotonic: Optional[float] = None

    def emit_event(line: str) -> None:
        with stderr_lock:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()

    task_records: Dict[str, Dict[str, Any]] = {}
    ordered_records: List[Dict[str, Any]] = []
    for t in manifest["tasks"]:
        task_dir = os.path.join(log_dir, "tasks", t["id"])
        os.makedirs(task_dir, exist_ok=True)
        rec = dict(t)
        rec.update(
            {
                "status": "QUEUED",
                "task_dir": task_dir,
                "runner_log": os.path.join(task_dir, "runner.log"),
                "bootstrap_log": os.path.join(task_dir, "bootstrap.log"),
                "loop_log_dir": os.path.join(task_dir, "loop"),
                "duration_sec": None,
                "exit_code": None,
                "final_status": None,
                "changed_files": [],
                "whitelist_violations": [],
                "error": None,
                "original_status": None,
            }
        )
        task_records[t["id"]] = rec
        ordered_records.append(rec)

    board_path = os.path.join(log_dir, "board.md")
    summary_path = os.path.join(log_dir, "summary.json")

    swarm_state: Dict[str, Any] = {
        "wave_id": manifest["wave_id"],
        "manifest": opts["manifest_path"],
        "log_dir": log_dir,
        "worktree_root": wt_root,
        "concurrency": opts["concurrency"],
        "stagger": opts["stagger"],
        "task_timeout": opts["task_timeout"],
        "started_at": started_dt.isoformat(timespec="seconds"),
        "updated_at": started_dt.isoformat(timespec="seconds"),
        "finished_at": None,
        "duration_sec": None,
        "swarm_status": None,
        "tasks": ordered_records,
    }

    def persist_board() -> None:
        with state_lock:
            swarm_state["updated_at"] = (
                datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
            )
            atomic_write_text(board_path, render_board_md(swarm_state))
            serializable_tasks = []
            for r in ordered_records:
                sr = {k: v for k, v in r.items()}
                serializable_tasks.append(sr)
            payload = dict(swarm_state)
            payload["tasks"] = serializable_tasks
            atomic_write_text(
                summary_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
            )

    # Phase 1: Create auto-worktrees sequentially to avoid .git/worktrees index races
    for rec in ordered_records:
        if rec["mode"] == "auto-worktree":
            try:
                wt_dir, branch = create_auto_worktree(rec, manifest["wave_id"], wt_root)
                rec["cwd"] = wt_dir
                rec["git_toplevel"] = wt_dir
                rec["branch"] = branch
            except Exception as exc:
                rec["status"] = "BOOTSTRAP_ERROR"
                rec["error"] = "git worktree setup failed: {0}".format(exc)

    persist_board()

    def execute_task(rec: Dict[str, Any]) -> None:
        nonlocal last_start_monotonic
        if rec["status"] == "BOOTSTRAP_ERROR":
            brief = (rec.get("error") or "BOOTSTRAP_ERROR").replace("\r", " ").replace("\n", " ")[:240]
            emit_event(
                "[pi-swarm] ALERT task={0} status=BOOTSTRAP_ERROR dur=0.0s detail={1} log={2} board={3}".format(
                    rec["id"], brief, rec["bootstrap_log"], board_path
                )
            )
            return

        t0 = time.monotonic()

        # Optional bootstrap command in newly created auto-worktree
        if rec["mode"] == "auto-worktree" and rec.get("bootstrap_cmd"):
            with state_lock:
                rec["status"] = "BOOTSTRAPPING"
            persist_board()

            env = os.environ.copy()
            env["PI_SWARM_REPO_ROOT"] = rec["repo"]
            env["PI_SWARM_WORKTREE"] = rec["cwd"]
            env["PI_SWARM_TASK_ID"] = rec["id"]
            env["PI_SWARM_BASE_SHA"] = rec["base_sha"]

            check_no_symlink_target(rec["bootstrap_log"], "bootstrap.log")
            with open(rec["bootstrap_log"], "w", encoding="utf-8") as bf:
                bres = subprocess.run(
                    ["bash", "-c", rec["bootstrap_cmd"]],
                    cwd=rec["cwd"],
                    env=env,
                    stdout=bf,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            if bres.returncode != 0:
                with state_lock:
                    rec["status"] = "BOOTSTRAP_ERROR"
                    rec["exit_code"] = bres.returncode
                    rec["duration_sec"] = round(time.monotonic() - t0, 3)
                    rec["error"] = "bootstrap_cmd exited with code {0} (see {1})".format(
                        bres.returncode, rec["bootstrap_log"]
                    )
                persist_board()
                brief = rec["error"].replace("\r", " ").replace("\n", " ")[:240]
                emit_event(
                    "[pi-swarm] ALERT task={0} status=BOOTSTRAP_ERROR dur={1}s detail={2} log={3} board={4}".format(
                        rec["id"], rec["duration_sec"], brief, rec["bootstrap_log"], board_path
                    )
                )
                return

        # Pre-execution git snapshot (after bootstrap_cmd)
        pre_head = ""
        pre_status: Dict[str, Tuple[str, Optional[str]]] = {}
        if rec["in_git"] and rec.get("git_toplevel"):
            try:
                pre_head = run_cmd(
                    ["git", "-C", rec["git_toplevel"], "rev-parse", "HEAD"]
                ).stdout.strip()
                pre_status = capture_git_status_snapshot(rec["git_toplevel"])
            except Exception as exc:
                with state_lock:
                    rec["status"] = "ERROR"
                    rec["duration_sec"] = round(time.monotonic() - t0, 3)
                    rec["error"] = "Failed capturing pre-run git snapshot: {0}".format(exc)
                persist_board()
                brief = rec["error"].replace("\r", " ").replace("\n", " ")[:240]
                emit_event(
                    "[pi-swarm] ALERT task={0} status=ERROR dur={1}s detail={2} log={3} board={4}".format(
                        rec["id"], rec["duration_sec"], brief, rec["runner_log"], board_path
                    )
                )
                return

        # Staggered launch
        with start_lock:
            if last_start_monotonic is not None and opts["stagger"] > 0:
                elapsed = time.monotonic() - last_start_monotonic
                wait_s = opts["stagger"] - elapsed
                if wait_s > 0:
                    time.sleep(wait_s)
            last_start_monotonic = time.monotonic()

        with state_lock:
            rec["status"] = "RUNNING"
        persist_board()
        emit_event(
            "[pi-swarm] RUNNING task={0} tier={1} cwd={2}".format(
                rec["id"], rec["thinking"], rec["cwd"]
            )
        )

        cmd = [
            opts["loop_script"],
            "--exec-prompt-file",
            rec["exec_prompt_file"],
            "--verify-prompt-file",
            rec["verify_prompt_file"],
            "--thinking",
            rec["thinking"],
            "--max-thinking",
            rec["max_thinking"],
            "--exec-role",
            rec["exec_role"],
            "--max-repairs",
            str(rec["max_repairs"]),
            "--cwd",
            rec["cwd"],
            "--log-dir",
            rec["loop_log_dir"],
            "--summary-lines",
            str(opts["summary_lines"]),
            "--transient-retries",
            str(opts["transient_retries"]),
            "--retry-backoff",
            str(opts["retry_backoff"]),
            "--step-timeout",
            str(opts["step_timeout"]),
            "--converging-extra-repair",
            str(rec["converging_extra_repair"]),
        ]
        if rec.get("post_exec_cmd"):
            cmd.extend(["--post-exec-cmd", rec["post_exec_cmd"]])
        if rec.get("verify_thinking"):
            cmd.extend(["--verify-thinking", rec["verify_thinking"]])
        if rec.get("provider"):
            cmd.extend(["--provider", rec["provider"]])
        if rec.get("model"):
            cmd.extend(["--model", rec["model"]])
        if opts.get("stall_timeout") is not None:
            cmd.extend(["--stall-timeout", str(opts["stall_timeout"])])

        timed_out = False
        rc: Optional[int] = None
        check_no_symlink_target(rec["runner_log"], "runner.log")
        run_t0 = time.monotonic()
        with open(rec["runner_log"], "w", encoding="utf-8") as rf:
            proc = subprocess.Popen(
                cmd,
                cwd=rec["cwd"],
                stdout=rf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            timeout_arg = opts["task_timeout"] if opts["task_timeout"] > 0 else None
            try:
                rc = proc.wait(timeout=timeout_arg)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    rc = proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    rc = proc.wait()

        total_dur = round(time.monotonic() - t0, 3)
        final_status = parse_final_status(rec["runner_log"])

        if timed_out:
            status = "TIMEOUT"
            err_msg = "Task timed out after {0}s".format(opts["task_timeout"])
        elif rc == 0 and final_status == "VERDICT_PASS":
            status = "PASS"
            err_msg = None
        elif rc == 1 and final_status == "VERDICT_FAIL_MAX_REPAIRS":
            status = "FAIL_MAX_REPAIRS"
            err_msg = "Reached max repairs without PASS"
        elif rc == 2 and final_status in ("BLOCKED_BY_EXECUTOR", "BLOCKED_BY_VERIFIER"):
            status = "BLOCKED"
            err_msg = "Blocked: {0}".format(final_status)
        elif rc == 2 and final_status in ("EXEC_TIMEOUT", "VERIFY_TIMEOUT"):
            status = "TIMEOUT"
            err_msg = "Step timed out ({0}, step_timeout={1}s)".format(
                final_status, opts["step_timeout"]
            )
        else:
            status = "ERROR"
            err_msg = "Loop exited with rc={0}, FINAL_STATUS={1}".format(
                rc, final_status or "(missing)"
            )

        changed_files: List[str] = []
        violations: List[str] = []
        original_status: Optional[str] = None
        if rec["in_git"] and rec.get("git_toplevel"):
            try:
                changed_files = collect_changed_paths_since_snapshot(
                    rec["git_toplevel"], pre_head, pre_status
                )
                for cf in changed_files:
                    if not path_matches_whitelist(cf, rec["repo_rel_whitelist"]):
                        violations.append(cf)
                if violations:
                    original_status = status
                    status = "WHITELIST_VIOLATION"
                    err_msg = "Modified files outside whitelist: {0}".format(
                        ", ".join(violations)
                    )
            except Exception as exc:
                original_status = status
                status = "ERROR"
                err_msg = "Failed post-run whitelist check: {0}".format(exc)

        with state_lock:
            rec["duration_sec"] = total_dur
            rec["exit_code"] = rc
            rec["final_status"] = final_status
            rec["changed_files"] = changed_files
            rec["whitelist_violations"] = violations
            rec["original_status"] = original_status
            rec["status"] = status
            rec["error"] = err_msg
        persist_board()

        if status == "PASS":
            emit_event(
                "[pi-swarm] DONE task={0} status=PASS dur={1}s changed={2}".format(
                    rec["id"], total_dur, len(changed_files)
                )
            )
        else:
            brief = (err_msg or status).replace("\r", " ").replace("\n", " ")[:240]
            emit_event(
                "[pi-swarm] ALERT task={0} status={1} dur={2}s detail={3} log={4} board={5}".format(
                    rec["id"], status, total_dur, brief, rec["runner_log"], board_path
                )
            )
            if status == "BLOCKED":
                for dl in extract_blocked_alert_lines(rec["runner_log"], 3, 240):
                    emit_event(
                        "[pi-swarm] ALERT_DETAIL task={0} | {1}".format(rec["id"], dl)
                    )

    # Phase 2: Concurrent execution
    emit_event(
        "[pi-swarm] START wave={0} tasks={1} concurrency={2} stagger={3}s board={4}".format(
            manifest["wave_id"],
            len(ordered_records),
            opts["concurrency"],
            opts["stagger"],
            board_path,
        )
    )
    wall_t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=opts["concurrency"]) as pool:
        futures = [pool.submit(execute_task, rec) for rec in ordered_records]
        for fut in concurrent.futures.as_completed(futures):
            fut.result()
    wall_dur = round(time.monotonic() - wall_t0, 3)

    # Phase 3: Compute overall status
    statuses = [r["status"] for r in ordered_records]
    if all(s == "PASS" for s in statuses):
        swarm_status = "ALL_PASS"
        exit_code = 0
    elif any(
        s in ("BLOCKED", "WHITELIST_VIOLATION", "TIMEOUT", "ERROR", "BOOTSTRAP_ERROR")
        for s in statuses
    ):
        swarm_status = "HAS_BLOCKED_OR_ERROR"
        exit_code = 2
    else:
        swarm_status = "HAS_FAIL"
        exit_code = 1

    with state_lock:
        swarm_state["finished_at"] = (
            datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
        )
        swarm_state["duration_sec"] = wall_dur
        swarm_state["swarm_status"] = swarm_status
    persist_board()

    # Concise stdout summary
    print("=== pi-swarm COMPLETE ===")
    print("wave_id:      {0}".format(manifest["wave_id"]))
    print("duration_sec: {0}".format(wall_dur))
    print("log_dir:      {0}".format(log_dir))
    print("board_file:   {0}".format(board_path))
    print("summary_json: {0}".format(summary_path))
    print("")
    for r in ordered_records:
        print(
            "- {0}: status={1} tier={2} dur={3}s changed={4} violations={5} branch={6} cwd={7} log={8}".format(
                r["id"],
                r["status"],
                r["thinking"],
                r["duration_sec"],
                len(r["changed_files"]),
                len(r["whitelist_violations"]),
                r["branch"] or "-",
                r["cwd"] or "-",
                r["runner_log"],
            )
        )
        if r["status"] != "PASS":
            if r.get("error"):
                print("  error: {0}".format(r["error"]))
            if r["status"] == "BOOTSTRAP_ERROR" and os.path.isfile(r["bootstrap_log"]):
                print("  --- bootstrap tail ---")
                print(read_tail_lines(r["bootstrap_log"], 20))
            elif os.path.isfile(r["runner_log"]):
                print("  --- runner tail ---")
                print(read_tail_lines(r["runner_log"], 20))

    auto_wts = [r for r in ordered_records if r["mode"] == "auto-worktree" and r.get("cwd")]
    if auto_wts:
        print("")
        print("worktrees_preserved:")
        for r in auto_wts:
            print(
                "  - {0}: cwd={1} branch={2} (cleanup after review: git -C {3} worktree remove {1})".format(
                    r["id"], r["cwd"], r["branch"], r["repo"]
                )
            )

    print("SWARM_STATUS: {0}".format(swarm_status))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
