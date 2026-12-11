#!/usr/bin/env bash
set -euo pipefail

ROLE=""
THINKING=""
CWD=""
PROVIDER="${PI_ORCH_PROVIDER:-openai-codex}"
MODEL="${PI_ORCH_MODEL:-gpt-6.2-sol}"
PROMPT_FILE=""
STALL_TIMEOUT="${PI_ORCH_STALL_TIMEOUT:-240}"
DRY_RUN=0
POSITIONAL_ARGS=()

usage() {
  cat <<'EOF'
Usage:
  run-pi.sh --role <critique|exec-edit|exec|verify> --thinking <off|low|medium|high|xhigh|max> [options] [-- <prompt...>]

Required:
  --role <role>         Worker role and tool whitelist:
                          critique   -> read,grep,find,ls
                          exec-edit  -> read,edit,write,grep,find,ls
                          exec       -> read,edit,write,grep,find,ls,bash
                          verify     -> read,grep,find,ls,bash
  --thinking <level>    Reasoning level: off, low, medium, high, xhigh, max

Options:
  --cwd <dir>           Working directory to run pi in (defaults to current directory)
  --provider <name>     Provider name (default: openai-codex)
  --model <id>          Model ID (default: gpt-6.2-sol)
  --prompt-file <path>  Read prompt from a file instead of positional args / stdin
  --stall-timeout <sec> Upstream connection stall watchdog in seconds (default: 240; 0 disables).
                        Aborts with exit code 75 only when pi has NO active local tool subprocess
                        AND its session jsonl shows 0 bytes progress for <sec> seconds.
  --dry-run             Print resolved configuration and command without executing pi
  -h, --help            Show this help message and exit

Prompt input precedence:
  1. --prompt-file <path>
  2. Positional arguments (after options or --)
  3. Standard input (stdin, e.g. heredoc)

Environment overrides:
  PI_BIN                Path to pi executable (auto-detected via PATH / ~/.local/bin/pi / Homebrew)
  PI_ORCH_PROVIDER      Default provider if --provider is omitted (default: openai-codex)
  PI_ORCH_MODEL         Default model ID if --model is omitted (default: gpt-6.2-sol)
  PI_ORCH_SESSION_DIR   Isolated session log directory (default: ~/.pi/agent/sessions/--pi-codex-orchestrator--)
  PI_ORCH_LEDGER_FILE   JSONL invocation ledger path (default: ~/.pi/agent/pi-skill-ledger.jsonl)
  PI_ORCH_NO_SESSION    Set to 1 to disable local session persistence (default: 0)
  PI_ORCH_STALL_TIMEOUT Default --stall-timeout seconds when flag is omitted (default: 240; 0 disables)
  PI_ORCH_CALLER        Optional caller tag override (auto-detected: swarm|queue|loop|direct)
EOF
}

die() {
  echo "[run-pi.sh] ERROR: $*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role)
      [[ $# -ge 2 ]] || die "--role requires an argument"
      ROLE="$2"
      shift 2
      ;;
    --thinking)
      [[ $# -ge 2 ]] || die "--thinking requires an argument"
      THINKING="$2"
      shift 2
      ;;
    --cwd)
      [[ $# -ge 2 ]] || die "--cwd requires an argument"
      CWD="$2"
      shift 2
      ;;
    --provider)
      [[ $# -ge 2 ]] || die "--provider requires an argument"
      PROVIDER="$2"
      shift 2
      ;;
    --model)
      [[ $# -ge 2 ]] || die "--model requires an argument"
      MODEL="$2"
      shift 2
      ;;
    --prompt-file)
      [[ $# -ge 2 ]] || die "--prompt-file requires an argument"
      PROMPT_FILE="$2"
      shift 2
      ;;
    --stall-timeout)
      [[ $# -ge 2 ]] || die "--stall-timeout requires an argument"
      STALL_TIMEOUT="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while [[ $# -gt 0 ]]; do
        POSITIONAL_ARGS+=("$1")
        shift
      done
      ;;
    -*)
      die "Unknown option: $1 (use --help for usage)"
      ;;
    *)
      POSITIONAL_ARGS+=("$1")
      shift
      ;;
  esac
done

[[ -n "$ROLE" ]] || die "--role is required"
[[ -n "$THINKING" ]] || die "--thinking is required"

case "$ROLE" in
  critique)
    TOOLS="read,grep,find,ls"
    ;;
  exec-edit)
    TOOLS="read,edit,write,grep,find,ls"
    ;;
  exec)
    TOOLS="read,edit,write,grep,find,ls,bash"
    ;;
  verify)
    TOOLS="read,grep,find,ls,bash"
    ;;
  *)
    die "Invalid --role '$ROLE'. Allowed: critique, exec-edit, exec, verify"
    ;;
esac

case "$THINKING" in
  off|low|medium|high|xhigh|max)
    ;;
  *)
    die "Invalid --thinking '$THINKING'. Allowed: off, low, medium, high, xhigh, max"
    ;;
esac

if ! [[ "$STALL_TIMEOUT" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  die "Invalid --stall-timeout '$STALL_TIMEOUT'. Must be a non-negative number"
fi

if [[ -n "$PROMPT_FILE" && ${#POSITIONAL_ARGS[@]} -gt 0 ]]; then
  die "Cannot combine --prompt-file with positional prompt arguments"
fi

if [[ -n "$CWD" ]]; then
  [[ -d "$CWD" ]] || die "Target --cwd directory does not exist: $CWD"
  RESOLVED_CWD="$(cd "$CWD" && pwd)"
else
  RESOLVED_CWD="$(pwd)"
fi

PI_BIN="${PI_BIN:-$(command -v pi || true)}"
if [[ -z "$PI_BIN" ]]; then
  for candidate in "${HOME}/.local/bin/pi" "/opt/homebrew/bin/pi" "/usr/local/bin/pi"; do
    if [[ -x "$candidate" ]]; then
      PI_BIN="$candidate"
      break
    fi
  done
fi
[[ -n "$PI_BIN" && -x "$PI_BIN" ]] || die "Could not locate executable 'pi' binary (checked PATH, ~/.local/bin/pi, /opt/homebrew/bin/pi, /usr/local/bin/pi; or set PI_BIN)"

PROMPT=""
if [[ -n "$PROMPT_FILE" ]]; then
  [[ -f "$PROMPT_FILE" && -r "$PROMPT_FILE" ]] || die "Prompt file is missing or unreadable: $PROMPT_FILE"
  PROMPT="$(<"$PROMPT_FILE")"
elif [[ ${#POSITIONAL_ARGS[@]} -gt 0 ]]; then
  PROMPT="${POSITIONAL_ARGS[*]}"
else
  if [[ -t 0 ]]; then
    die "No prompt provided. Pass --prompt-file, positional arguments, or pipe prompt via stdin."
  fi
  PROMPT="$(cat)"
fi

if [[ -z "${PROMPT//[[:space:]]/}" ]]; then
  die "Prompt cannot be empty or whitespace-only"
fi

detect_caller() {
  if [[ -n "${PI_ORCH_CALLER:-}" ]]; then
    echo "$PI_ORCH_CALLER"
    return
  fi
  local pid="${PPID:-}"
  local depth=0
  local has_loop=0
  while [[ -n "$pid" && "$pid" -gt 1 && "$depth" -lt 6 ]]; do
    local cmd=""
    cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
    case "$cmd" in
      *run-pi-swarm*)
        echo "swarm"
        return
        ;;
      *run-pi-queue*)
        echo "queue"
        return
        ;;
      *run-pi-loop*)
        has_loop=1
        ;;
    esac
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
    depth=$((depth + 1))
  done
  if [[ "$has_loop" -eq 1 ]]; then
    echo "loop"
  else
    echo "direct"
  fi
}

CALLER="$(detect_caller)"
NO_SESSION="${PI_ORCH_NO_SESSION:-0}"
SESSION_DIR="${PI_ORCH_SESSION_DIR:-${HOME}/.pi/agent/sessions/--pi-codex-orchestrator--}"
LEDGER_FILE="${PI_ORCH_LEDGER_FILE:-${HOME}/.pi/agent/pi-skill-ledger.jsonl}"
RUN_ID="$(date +%s)-$$-${RANDOM}"
SESSION_TAG="pi-orch|${RUN_ID}|${CALLER}|${ROLE}|${THINKING}"

CMD=(
  "$PI_BIN"
  --provider "$PROVIDER"
  --model "$MODEL"
  --thinking "$THINKING"
)
if [[ "$NO_SESSION" == "1" ]]; then
  CMD+=(--no-session)
else
  CMD+=(--session-dir "$SESSION_DIR" --name "$SESSION_TAG")
fi
CMD+=(
  --no-mcp
  --no-extensions
  --no-skills
  --no-context-files
  --tools "$TOOLS"
  -p "$PROMPT"
)

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "=== run-pi.sh DRY RUN ==="
  echo "cwd:         $RESOLVED_CWD"
  echo "caller:      $CALLER"
  echo "role:        $ROLE"
  echo "tools:       $TOOLS"
  echo "provider:    $PROVIDER"
  echo "model:       $MODEL"
  echo "thinking:    $THINKING"
  echo "stall_to:    ${STALL_TIMEOUT}s"
  echo "session_dir: $( [[ "$NO_SESSION" == "1" ]] && echo '<disabled>' || echo "$SESSION_DIR" )"
  echo "ledger_file: $LEDGER_FILE"
  printf 'command: '
  printf '%q ' "${CMD[@]}"
  printf '\n'
  exit 0
fi

if [[ "$NO_SESSION" != "1" ]]; then
  mkdir -p "$SESSION_DIR" 2>/dev/null || true
fi

START_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
START_EPOCH="$(date +%s)"
LEDGER_WRITTEN=0
CHILD_PID=""

write_ledger_once() {
  local rc="${1:-0}"
  if [[ "$LEDGER_WRITTEN" -eq 1 ]]; then
    return
  fi
  LEDGER_WRITTEN=1
  local end_ts end_epoch
  end_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  end_epoch="$(date +%s)"
  command -v python3 >/dev/null 2>&1 || return 0
  python3 - "$LEDGER_FILE" "$SESSION_DIR" "$NO_SESSION" "$RUN_ID" "$SESSION_TAG" \
    "$START_TS" "$end_ts" "$START_EPOCH" "$end_epoch" \
    "$CALLER" "$ROLE" "$THINKING" "$PROVIDER" "$MODEL" "$RESOLVED_CWD" "$rc" <<'PY' 2>/dev/null || true
import glob, json, os, sys

(
    ledger_file, session_dir, no_session, run_id, session_tag,
    start_ts, end_ts, start_epoch_s, end_epoch_s,
    caller, role, thinking, provider, model, cwd, rc_s
) = sys.argv[1:17]

start_epoch = int(start_epoch_s)
end_epoch = int(end_epoch_s)
rc = int(rc_s)

matched_session = ""
turns = 0
inp = 0
cache_read = 0
cache_write = 0
outp = 0
reasoning = 0
total_tokens = 0
cost_usd = 0.0
actual_provider = provider
actual_model = model

if no_session != "1" and os.path.isdir(session_dir):
    candidates = glob.glob(os.path.join(session_dir, "*.jsonl"))
    # Only scan recently modified files to keep overhead <10ms
    recent = []
    for p in candidates:
        try:
            mt = os.path.getmtime(p)
            if mt >= start_epoch - 5:
                recent.append((mt, p))
        except OSError:
            pass
    recent.sort(reverse=True)
    for _, p in recent[:40]:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(65536)
                if session_tag not in head:
                    continue
                matched_session = p
                f.seek(0)
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get("type") == "message":
                        msg = d.get("message")
                        if isinstance(msg, dict) and msg.get("role") == "assistant":
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                turns += 1
                                inp += int(usage.get("input") or 0)
                                cache_read += int(usage.get("cacheRead") or 0)
                                cache_write += int(usage.get("cacheWrite") or 0)
                                outp += int(usage.get("output") or 0)
                                reasoning += int(usage.get("reasoning") or 0)
                                total_tokens += int(usage.get("totalTokens") or 0)
                                cost = usage.get("cost")
                                if isinstance(cost, dict):
                                    cost_usd += float(cost.get("total") or 0.0)
                                if msg.get("provider"):
                                    actual_provider = str(msg["provider"])
                                if msg.get("model"):
                                    actual_model = str(msg["model"])
                break
        except OSError:
            continue

record = {
    "run_id": run_id,
    "started_at": start_ts,
    "finished_at": end_ts,
    "duration_sec": max(0, end_epoch - start_epoch),
    "caller": caller,
    "role": role,
    "thinking": thinking,
    "provider": actual_provider,
    "model": actual_model,
    "cwd": cwd,
    "exit_code": rc,
    "session_file": matched_session,
    "turns": turns,
    "input_tokens": inp,
    "cache_read_tokens": cache_read,
    "cache_write_tokens": cache_write,
    "output_tokens": outp,
    "reasoning_tokens": reasoning,
    "total_tokens": total_tokens,
    "cost_usd": round(cost_usd, 6),
}

os.makedirs(os.path.dirname(os.path.abspath(ledger_file)), exist_ok=True)
payload = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
fd = os.open(ledger_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
try:
    os.write(fd, payload)
finally:
    os.close(fd)
PY
}

handle_signal() {
  local sig="$1"
  local sig_rc="$2"
  if [[ -n "$CHILD_PID" ]]; then
    kill -"$sig" "$CHILD_PID" 2>/dev/null || true
    wait "$CHILD_PID" 2>/dev/null || true
  fi
  write_ledger_once "$sig_rc"
  exit "$sig_rc"
}

trap 'handle_signal INT 130' INT
trap 'handle_signal TERM 143' TERM

cd "$RESOLVED_CWD"
if [[ "$NO_SESSION" != "1" ]] && ! [[ "$STALL_TIMEOUT" =~ ^0+([.]0+)?$ ]] && command -v python3 >/dev/null 2>&1; then
  python3 - "$STALL_TIMEOUT" "$NO_SESSION" "$SESSION_DIR" "$SESSION_TAG" "${CMD[@]}" <<'PY' &
import collections, glob, os, signal, subprocess, sys, time

stall_timeout = float(sys.argv[1])
no_session = sys.argv[2]
session_dir = sys.argv[3]
session_tag = sys.argv[4]
cmd = sys.argv[5:]

start_wall = time.time()
proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True)

if stall_timeout <= 0 or no_session == "1":
    rc = proc.wait()
    sys.exit(rc if rc >= 0 else 128 + (-rc))

def _forward_sig(signum, _frame):
    try:
        os.killpg(proc.pid, signum)
    except OSError:
        pass
    try:
        rc = proc.wait(timeout=1.2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        rc = proc.wait()
    sys.exit(rc if rc >= 0 else 128 + (-rc))

signal.signal(signal.SIGINT, _forward_sig)
signal.signal(signal.SIGTERM, _forward_sig)

def _has_local_tool_children(root_pid: int) -> bool:
    try:
        r = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid=,pgid=,state="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
        if r.returncode != 0:
            return False
        children = collections.defaultdict(list)
        alive_pids = set()
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if len(parts) < 4:
                continue
            state_str = parts[3].upper()
            if state_str.startswith("Z"):
                continue
            try:
                c_pid, p_pid, pg_id = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if c_pid != root_pid and pg_id == root_pid:
                return True
            alive_pids.add(c_pid)
            children[p_pid].append(c_pid)
        q = collections.deque(children.get(root_pid, []))
        visited = set()
        while q:
            cur = q.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            if cur in alive_pids:
                return True
            for nxt in children.get(cur, []):
                if nxt not in visited:
                    q.append(nxt)
        return False
    except Exception:
        return False

matched_session = None
last_progress_sig = None
last_activity = time.monotonic()

while True:
    rc = proc.poll()
    if rc is not None:
        sys.exit(rc if rc >= 0 else 128 + (-rc))

    now_mono = time.monotonic()
    progressed = False

    # 1) Never kill while pi has active local tool child processes (e.g. bash running jest/tsc)
    if _has_local_tool_children(proc.pid):
        progressed = True

    # 2) Check session jsonl growth for live LLM/tool turn progress
    if no_session != "1" and os.path.isdir(session_dir):
        if matched_session is None:
            for p in glob.glob(os.path.join(session_dir, "*.jsonl")):
                try:
                    st = os.stat(p)
                    if st.st_mtime < start_wall - 5:
                        continue
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        if session_tag in f.read(65536):
                            matched_session = p
                            last_progress_sig = (st.st_size, st.st_mtime_ns)
                            progressed = True
                            break
                except OSError:
                    continue
        else:
            try:
                st = os.stat(matched_session)
                sig = (st.st_size, st.st_mtime_ns)
                if sig != last_progress_sig:
                    last_progress_sig = sig
                    progressed = True
            except OSError:
                pass

    if progressed:
        last_activity = now_mono
    elif (now_mono - last_activity) >= stall_timeout:
        for sig_kill, wait_s in ((signal.SIGTERM, 2.0), (signal.SIGKILL, None)):
            try:
                os.killpg(proc.pid, sig_kill)
            except OSError:
                pass
            if wait_s is not None:
                try:
                    proc.wait(timeout=wait_s)
                    break
                except subprocess.TimeoutExpired:
                    continue
        proc.wait()
        sys.stderr.write(
            f"\n[run-pi.sh] UPSTREAM_STALL_TIMEOUT: upstream HTTP connection stalled with 0 session progress for {stall_timeout:.0f}s\n"
        )
        sys.stderr.flush()
        sys.exit(75)

    time.sleep(2.0)
PY
  CHILD_PID=$!
  set +e
  wait "$CHILD_PID"
  RC=$?
  set -e
  CHILD_PID=""
else
  "${CMD[@]}" < /dev/null &
  CHILD_PID=$!
  set +e
  wait "$CHILD_PID"
  RC=$?
  set -e
  CHILD_PID=""
fi

write_ledger_once "$RC"
exit "$RC"
