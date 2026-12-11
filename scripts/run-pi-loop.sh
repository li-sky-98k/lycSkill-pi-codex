#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
RUN_PI_SH="$SCRIPT_DIR/run-pi.sh"

EXEC_PROMPT_FILE=""
VERIFY_PROMPT_FILE=""
THINKING=""
MAX_THINKING="high"
VERIFY_THINKING=""
VERIFY_THINKING_EXPLICIT=0
EXEC_ROLE="exec"
CWD=""
MAX_REPAIRS="2"
CONVERGING_EXTRA_REPAIR="1"
POST_EXEC_CMD=""
LOG_DIR=""
SUMMARY_LINES="40"
TRANSIENT_RETRIES="1"
RETRY_BACKOFF="3.0"
STEP_TIMEOUT="0"
STALL_TIMEOUT=""
PROVIDER=""
MODEL=""
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage:
  run-pi-loop.sh --exec-prompt-file <path> --verify-prompt-file <path> --thinking <off|low|medium|high|xhigh|max> [options]

Required:
  --exec-prompt-file <path>    Initial execution prompt file for pi Executor
  --verify-prompt-file <path>  Independent verification prompt file for pi Verifier
  --thinking <level>           Initial reasoning level: off, low, medium, high, xhigh, max

Options:
  --max-thinking <level>       Auto-escalation ceiling for repair rounds (default: high; raised to match --thinking if initial --thinking is higher; pass xhigh explicitly for red-lane core algorithm tasks)
  --verify-thinking <level>    Reasoning level for pi Verifier (default: high for off..high, auto-aligns to xhigh/max when current round exec tier is xhigh/max; fixed if explicitly set)
  --exec-role <exec|exec-edit> Executor role (default: exec)
  --post-exec-cmd <cmd>        Optional local shell check run after each clean exec/exec-edit step (decouples heavy tsc/tests from pi step timeout)
  --cwd <dir>                  Working directory for pi execution/verification (default: current directory)
  --max-repairs <0|1|2>        Maximum standard automatic repair rounds after FAIL (default: 2; max allowed: 2)
  --converging-extra-repair <0|1>
                               Allow +1 final converging micro-fix round after round 2 when defects strictly decrease in-whitelist with no BLOCKED (default: 1)
  --log-dir <dir>              Directory to store round logs outside repo/skill dir (default: mktemp -d in $TMPDIR/pi-loop.XXXXXX)
  --summary-lines <N>          Max tail lines per summary section printed to stdout (default: 40)
  --transient-retries <0|1|2>  Auto-retry count per step on transient network/upstream errors (default: 1; exec retries only if workspace is unchanged)
  --retry-backoff <sec>        Seconds to sleep before a transient retry (default: 3.0)
  --step-timeout <sec>         Per-step (single exec/verify) timeout seconds; 0 disables (default: 0)
  --stall-timeout <sec>        Upstream connection stall watchdog seconds passed to run-pi.sh (default: 240 in run-pi.sh; 0 disables)
  --provider <name>            Provider override passed through to run-pi.sh
  --model <id>                 Model override passed through to run-pi.sh
  --dry-run                    Validate arguments and print escalation plan without invoking pi
  -h, --help                   Show this help message and exit
EOF
}

die() {
  echo "[run-pi-loop.sh] ERROR: $*" >&2
  exit 1
}

validate_thinking() {
  local level="$1"
  local flag="$2"
  case "$level" in
    off|low|medium|high|xhigh|max) ;;
    *) die "Invalid $flag '$level'. Allowed: off, low, medium, high, xhigh, max" ;;
  esac
}

thinking_rank() {
  case "$1" in
    off) echo 0 ;;
    low) echo 1 ;;
    medium) echo 2 ;;
    high) echo 3 ;;
    xhigh) echo 4 ;;
    max) echo 5 ;;
    *) die "Unknown thinking level: $1" ;;
  esac
}

escalate_thinking() {
  local cur="$1"
  local cur_r cap_r next_lv
  cur_r="$(thinking_rank "$cur")"
  cap_r="$(thinking_rank "$EFFECTIVE_MAX_THINKING")"
  if [[ "$cur_r" -ge "$cap_r" ]]; then
    echo "$cur"
    return 0
  fi
  case "$cur" in
    off) next_lv="low" ;;
    low) next_lv="medium" ;;
    medium) next_lv="high" ;;
    high) next_lv="xhigh" ;;
    xhigh) next_lv="max" ;;
    max) next_lv="max" ;;
    *) die "Cannot escalate unknown thinking level: $cur" ;;
  esac
  if [[ "$(thinking_rank "$next_lv")" -gt "$cap_r" ]]; then
    echo "$EFFECTIVE_MAX_THINKING"
  else
    echo "$next_lv"
  fi
}

resolve_round_verify_thinking() {
  local cur_exec="$1"
  if [[ "$VERIFY_THINKING_EXPLICIT" -eq 1 ]]; then
    echo "$VERIFY_THINKING"
  else
    case "$cur_exec" in
      xhigh|max) echo "$cur_exec" ;;
      *) echo "high" ;;
    esac
  fi
}

validate_prompt_file() {
  local file="$1"
  local label="$2"
  [[ -n "$file" ]] || die "$label is required"
  [[ -f "$file" && -r "$file" ]] || die "$label is missing or unreadable: $file"
  if ! LC_ALL=C awk '/[^[:space:]]/ { found = 1; exit 0 } END { exit (found ? 0 : 1) }' "$file"; then
    die "$label cannot be empty or whitespace-only: $file"
  fi
}

resolve_abs_path_maybe_missing() {
  local raw="$1"
  local cur="$raw"
  if [[ "$cur" != /* ]]; then
    cur="$(pwd -P)/$cur"
  fi

  local IFS='/'
  local -a parts=()
  read -r -a parts <<< "$cur"

  local resolved="/"
  local missing_mode=0
  local part
  for part in ${parts[@]+"${parts[@]}"}; do
    if [[ -z "$part" || "$part" == "." ]]; then
      continue
    elif [[ "$part" == ".." ]]; then
      if [[ "$resolved" != "/" ]]; then
        resolved="$(dirname "$resolved")"
        if [[ -d "$resolved" ]]; then
          resolved="$(cd "$resolved" && pwd -P)"
          missing_mode=0
        fi
      fi
      continue
    fi

    local next_path
    if [[ "$resolved" == "/" ]]; then
      next_path="/$part"
    else
      next_path="$resolved/$part"
    fi

    if [[ "$missing_mode" -eq 0 && -e "$next_path" ]]; then
      if [[ -d "$next_path" ]]; then
        resolved="$(cd "$next_path" && pwd -P)"
      else
        resolved="$(cd "$(dirname "$next_path")" && pwd -P)/$(basename "$next_path")"
        missing_mode=1
      fi
    else
      missing_mode=1
      resolved="$next_path"
    fi
  done
  echo "$resolved"
}

is_same_or_inside() {
  local target="$1"
  local parent="$2"
  [[ -n "$parent" ]] || return 1
  if [[ "$parent" == "/" || ( -e "$parent" && "$parent" -ef "/" ) ]]; then
    return 0
  fi
  if [[ "$target" == "$parent" || "$target" == "$parent/"* ]]; then
    return 0
  fi
  if [[ -e "$parent" ]]; then
    local probe="$target"
    while true; do
      if [[ -e "$probe" && "$probe" -ef "$parent" ]]; then
        return 0
      fi
      [[ "$probe" == "/" || "$probe" == "." ]] && break
      local next_probe
      next_probe="$(dirname "$probe")"
      [[ "$next_probe" == "$probe" ]] && break
      probe="$next_probe"
    done
  fi
  return 1
}

ensure_log_dir_outside_repo() {
  local candidate="$1"
  local resolved
  resolved="$(resolve_abs_path_maybe_missing "$candidate")"
  if is_same_or_inside "$resolved" "$REAL_CWD"; then
    die "--log-dir must not be inside working directory ($REAL_CWD): $resolved"
  fi
  if [[ -n "$GIT_ROOT" ]] && is_same_or_inside "$resolved" "$GIT_ROOT"; then
    die "--log-dir must not be inside git repository ($GIT_ROOT): $resolved"
  fi
  if is_same_or_inside "$resolved" "$SKILL_ROOT"; then
    die "--log-dir must not be inside skill directory ($SKILL_ROOT): $resolved"
  fi
}

ensure_safe_output_file() {
  local target="$1"
  if [[ -L "$target" || -e "$target" ]]; then
    die "Refusing to overwrite existing file, hardlink, or symlink in log_dir: $target"
  fi
  ensure_log_dir_outside_repo "$target"
}

has_blocked_marker() {
  local log_file="$1"
  awk '
    {
      sub(/\r$/, "")
      if ($0 ~ /^[[:space:]]*STATUS:[[:space:]]*BLOCKED[[:space:]]*$/) {
        found = 1
        exit 0
      }
    }
    END { exit (found ? 0 : 1) }
  ' "$log_file"
}

extract_last_verdict() {
  local log_file="$1"
  awk '
    BEGIN {
      last_nonempty = ""
      seen_verdict = ""
      conflict = 0
    }
    {
      sub(/\r$/, "")
      if ($0 ~ /[^[:space:]]/) {
        last_nonempty = $0
      }
      if ($0 ~ /^[[:space:]]*VERDICT:[[:space:]]*(PASS|FAIL)[[:space:]]*$/) {
        line = $0
        sub(/^[[:space:]]*VERDICT:[[:space:]]*/, "", line)
        sub(/[[:space:]]*$/, "", line)
        if (seen_verdict != "" && seen_verdict != line) {
          conflict = 1
        }
        seen_verdict = line
      }
    }
    END {
      if (conflict || last_nonempty !~ /^[[:space:]]*VERDICT:[[:space:]]*(PASS|FAIL)[[:space:]]*$/) {
        exit 0
      }
      sub(/^[[:space:]]*VERDICT:[[:space:]]*/, "", last_nonempty)
      sub(/[[:space:]]*$/, "", last_nonempty)
      print last_nonempty
    }
  ' "$log_file"
}

print_tail_section() {
  local title="$1"
  local file="$2"
  echo "--- $title (tail -$SUMMARY_LINES of $file) ---"
  if [[ -f "$file" ]]; then
    tail -n "$SUMMARY_LINES" "$file"
  else
    echo "(log file not created)"
  fi
}

is_converging_for_micro_fix() {
  # Returns 0 (true) only when round 0..2 verify logs exist, none are BLOCKED,
  # and extracted defect item counts are monotonically non-increasing with <=2 concrete items left
  # (or round 2 explicitly cites file:line anchors and strictly fewer defects than round 0).
  local log0="$1"
  local log1="$2"
  local log2="$3"
  [[ -f "$log0" && -f "$log1" && -f "$log2" ]] || return 1
  if has_blocked_marker "$log0" || has_blocked_marker "$log1" || has_blocked_marker "$log2"; then
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    return 1
  fi
  python3 - "$log0" "$log1" "$log2" <<'PY'
import re, sys

def analyze(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    # Count numbered defect items (e.g., "1. ...", "2) ...") or bullet lines mentioning file:line
    numbered = [ln for ln in lines if re.match(r"^\d+[.)、]\s+", ln)]
    anchors = re.findall(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+(?::\d+|#L\d+)", txt)
    # Reject if verifier explicitly flags same-root-cause loop or business ambiguity
    loop_pat = re.compile(r"(同一根因重复打转|同根因打转|同因打转|死循环|业务口径歧义|超白名单|超出白名单)")
    has_hard_stop = bool(loop_pat.search(txt))
    return len(numbered), len(anchors), has_hard_stop

c0, a0, stop0 = analyze(sys.argv[1])
c1, a1, stop1 = analyze(sys.argv[2])
c2, a2, stop2 = analyze(sys.argv[3])

if stop2:
    sys.exit(1)
# Require concrete file/line anchor in round 2
if a2 < 1:
    sys.exit(1)
# Monotonic convergence: either numbered findings decreased (e.g. 3 -> 2 -> 1) and <=2 remain,
# or round 2 has only 1-2 numbered items left without increasing over round 0/1.
if c2 >= 1 and c2 <= 2:
    if (c0 == 0 and c1 == 0) or (c2 < c0) or (c1 > 0 and c2 < c1) or (c0 == 1 and c1 == 1 and c2 == 1):
        # Note: if 1 -> 1 -> 1, the injected prompt still forces executor/verifier to abort with STATUS: BLOCKED if identical root cause
        sys.exit(0)
sys.exit(1)
PY
}

find_transient_error_reason() {
  local log_file="$1"
  [[ -f "$log_file" ]] || return 1
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$log_file" <<'PY'
import re, sys
pat = re.compile(
    r"(UPSTREAM_STALL_TIMEOUT|Request was aborted|This operation was aborted|"
    r"ECONNRESET|ETIMEDOUT|EAI_AGAIN|ECONNREFUSED|ENETUNREACH|EPIPE|socket hang up|"
    r"Client network socket disconnected|before secure TLS connection|TLS handshake|"
    r"SSL_ERROR|ERR_SSL|ERR_TLS|rate[ _-]?limit|overloaded|fetch failed|network error|"
    r"connection reset|upstream connect error|"
    r"(?:HTTP[/ ]?[0-9.]*\s+|status(?:\s+code)?[:= ]+)(?:429|502|503|504)\b|"
    r"\b(?:429|502|503|504)\s+(?:Too Many Requests|Bad Gateway|Service Unavailable|Gateway Timeout))",
    re.IGNORECASE,
)
with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as f:
    for ln in f:
        m = pat.search(ln)
        if m:
            print(m.group(1))
            sys.exit(0)
sys.exit(1)
PY
    return $?
  fi
  local hit
  hit="$(grep -Eio 'UPSTREAM_STALL_TIMEOUT|Request was aborted|This operation was aborted|ECONNRESET|ETIMEDOUT|EAI_AGAIN|ECONNREFUSED|ENETUNREACH|EPIPE|socket hang up|TLS handshake|rate[_ -]?limit|overloaded|fetch failed|connection reset|upstream connect error|(429|502|503|504)' "$log_file" | head -n 1 || true)"
  if [[ -n "$hit" ]]; then
    echo "$hit"
    return 0
  fi
  return 1
}

capture_workspace_fingerprint() {
  if [[ -z "$GIT_ROOT" ]]; then
    echo ""
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$GIT_ROOT" <<'PY'
import hashlib, os, subprocess, sys
root = sys.argv[1]
h = hashlib.sha256()
for cmd in (
    ["git", "-C", root, "rev-parse", "HEAD"],
    ["git", "-C", root, "status", "--porcelain=v1", "-uall", "-z"],
    ["git", "-C", root, "diff", "--no-ext-diff", "--binary"],
    ["git", "-C", root, "diff", "--cached", "--no-ext-diff", "--binary"],
):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    h.update(str(r.returncode).encode())
    h.update(b"\0")
    h.update(r.stdout)
    h.update(b"\0")
st = subprocess.run(["git", "-C", root, "status", "--porcelain=v1", "-uall", "-z"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
for entry in st.stdout.split(b"\0"):
    if entry.startswith(b"?? "):
        rel = entry[3:].decode("utf-8", errors="surrogateescape")
        p = os.path.join(root, rel)
        h.update(entry + b":")
        try:
            if os.path.islink(p):
                h.update(b"L:" + os.readlink(p).encode("utf-8", errors="surrogateescape"))
            elif os.path.isfile(p):
                with open(p, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
        except OSError:
            h.update(b"ERR")
        h.update(b"\0")
print(h.hexdigest())
PY
  else
    echo ""
  fi
}

run_pi_step_to_log() {
  local log_file="$1"
  shift
  ensure_safe_output_file "$log_file"
  if [[ "$STEP_TIMEOUT" == "0" || "$STEP_TIMEOUT" == "0.0" ]]; then
    (
      set -C
      "$@" > "$log_file" 2>&1
    )
    return $?
  fi
  python3 - "$STEP_TIMEOUT" "$log_file" "$@" <<'PY'
import os, signal, subprocess, sys
timeout = float(sys.argv[1])
log_path = sys.argv[2]
cmd = sys.argv[3:]
fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "wb") as lf:
    proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
    def _fwd(signum, _frame):
        try:
            os.killpg(proc.pid, signum)
        except OSError:
            pass
        try:
            rc_sig = proc.wait(timeout=1.2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            rc_sig = proc.wait()
        sys.exit(rc_sig if rc_sig >= 0 else 128 + (-rc_sig))
    signal.signal(signal.SIGINT, _fwd)
    signal.signal(signal.SIGTERM, _fwd)
    try:
        rc = proc.wait(timeout=timeout)
        sys.exit(rc)
    except subprocess.TimeoutExpired:
        for sig, wait_s in ((signal.SIGTERM, 3.0), (signal.SIGKILL, None)):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                pass
            try:
                proc.wait(timeout=wait_s)
                break
            except subprocess.TimeoutExpired:
                continue
        lf.write(f"\n[run-pi-loop.sh] STEP TIMEOUT after {timeout}s\n".encode("utf-8"))
        sys.exit(124)
PY
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --exec-prompt-file)
      [[ $# -ge 2 ]] || die "--exec-prompt-file requires an argument"
      EXEC_PROMPT_FILE="$2"
      shift 2
      ;;
    --verify-prompt-file)
      [[ $# -ge 2 ]] || die "--verify-prompt-file requires an argument"
      VERIFY_PROMPT_FILE="$2"
      shift 2
      ;;
    --thinking)
      [[ $# -ge 2 ]] || die "--thinking requires an argument"
      THINKING="$2"
      shift 2
      ;;
    --max-thinking)
      [[ $# -ge 2 ]] || die "--max-thinking requires an argument"
      MAX_THINKING="$2"
      shift 2
      ;;
    --verify-thinking)
      [[ $# -ge 2 ]] || die "--verify-thinking requires an argument"
      VERIFY_THINKING="$2"
      VERIFY_THINKING_EXPLICIT=1
      shift 2
      ;;
    --exec-role)
      [[ $# -ge 2 ]] || die "--exec-role requires an argument"
      EXEC_ROLE="$2"
      shift 2
      ;;
    --post-exec-cmd)
      [[ $# -ge 2 ]] || die "--post-exec-cmd requires an argument"
      POST_EXEC_CMD="$2"
      shift 2
      ;;
    --cwd)
      [[ $# -ge 2 ]] || die "--cwd requires an argument"
      CWD="$2"
      shift 2
      ;;
    --max-repairs)
      [[ $# -ge 2 ]] || die "--max-repairs requires an argument"
      MAX_REPAIRS="$2"
      shift 2
      ;;
    --converging-extra-repair)
      [[ $# -ge 2 ]] || die "--converging-extra-repair requires an argument"
      CONVERGING_EXTRA_REPAIR="$2"
      shift 2
      ;;
    --log-dir)
      [[ $# -ge 2 ]] || die "--log-dir requires an argument"
      LOG_DIR="$2"
      shift 2
      ;;
    --summary-lines)
      [[ $# -ge 2 ]] || die "--summary-lines requires an argument"
      SUMMARY_LINES="$2"
      shift 2
      ;;
    --transient-retries)
      [[ $# -ge 2 ]] || die "--transient-retries requires an argument"
      TRANSIENT_RETRIES="$2"
      shift 2
      ;;
    --retry-backoff)
      [[ $# -ge 2 ]] || die "--retry-backoff requires an argument"
      RETRY_BACKOFF="$2"
      shift 2
      ;;
    --step-timeout)
      [[ $# -ge 2 ]] || die "--step-timeout requires an argument"
      STEP_TIMEOUT="$2"
      shift 2
      ;;
    --stall-timeout)
      [[ $# -ge 2 ]] || die "--stall-timeout requires an argument"
      STALL_TIMEOUT="$2"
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
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help for usage)"
      ;;
  esac
done

[[ -x "$RUN_PI_SH" ]] || die "Missing executable run-pi.sh at: $RUN_PI_SH"

validate_prompt_file "$EXEC_PROMPT_FILE" "--exec-prompt-file"
validate_prompt_file "$VERIFY_PROMPT_FILE" "--verify-prompt-file"
[[ -n "$THINKING" ]] || die "--thinking is required"
validate_thinking "$THINKING" "--thinking"
validate_thinking "$MAX_THINKING" "--max-thinking"
if [[ "$(thinking_rank "$THINKING")" -gt "$(thinking_rank "$MAX_THINKING")" ]]; then
  EFFECTIVE_MAX_THINKING="$THINKING"
else
  EFFECTIVE_MAX_THINKING="$MAX_THINKING"
fi

if [[ -n "$STALL_TIMEOUT" ]] && ! [[ "$STALL_TIMEOUT" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  die "Invalid --stall-timeout '$STALL_TIMEOUT'. Must be a non-negative number"
fi

case "$EXEC_ROLE" in
  exec|exec-edit) ;;
  *) die "Invalid --exec-role '$EXEC_ROLE'. Allowed: exec, exec-edit" ;;
esac

case "$MAX_REPAIRS" in
  0|1|2) ;;
  *) die "Invalid --max-repairs '$MAX_REPAIRS'. Allowed: 0, 1, 2 (hard cap is 2; use --converging-extra-repair 1 for 2+1 converging micro-fix)" ;;
esac

case "$CONVERGING_EXTRA_REPAIR" in
  0|1) ;;
  *) die "Invalid --converging-extra-repair '$CONVERGING_EXTRA_REPAIR'. Allowed: 0, 1" ;;
esac

if ! [[ "$SUMMARY_LINES" =~ ^[1-9][0-9]*$ ]]; then
  die "Invalid --summary-lines '$SUMMARY_LINES'. Must be a positive integer"
fi

case "$TRANSIENT_RETRIES" in
  0|1|2) ;;
  *) die "Invalid --transient-retries '$TRANSIENT_RETRIES'. Allowed: 0, 1, 2" ;;
esac

if ! [[ "$RETRY_BACKOFF" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  die "Invalid --retry-backoff '$RETRY_BACKOFF'. Must be a non-negative number"
fi

if ! [[ "$STEP_TIMEOUT" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  die "Invalid --step-timeout '$STEP_TIMEOUT'. Must be a non-negative number"
fi
if [[ "$STEP_TIMEOUT" != "0" && "$STEP_TIMEOUT" != "0.0" ]] && ! command -v python3 >/dev/null 2>&1; then
  die "--step-timeout requires python3 in PATH"
fi

if [[ "$VERIFY_THINKING_EXPLICIT" -eq 1 ]]; then
  validate_thinking "$VERIFY_THINKING" "--verify-thinking"
else
  VERIFY_THINKING="$(resolve_round_verify_thinking "$THINKING")"
fi

if [[ -n "$CWD" ]]; then
  [[ -d "$CWD" ]] || die "Target --cwd directory does not exist: $CWD"
  RESOLVED_CWD="$(cd "$CWD" && pwd)"
  REAL_CWD="$(cd "$CWD" && pwd -P)"
else
  RESOLVED_CWD="$(pwd)"
  REAL_CWD="$(pwd -P)"
fi

GIT_ROOT=""
if command -v git >/dev/null 2>&1; then
  GIT_ROOT="$(git -C "$REAL_CWD" rev-parse --show-toplevel 2>/dev/null || true)"
  if [[ -n "$GIT_ROOT" && -d "$GIT_ROOT" ]]; then
    GIT_ROOT="$(cd "$GIT_ROOT" && pwd -P)"
  else
    GIT_ROOT=""
  fi
fi

DEFAULT_BASE_TMP="$(resolve_abs_path_maybe_missing "${TMPDIR:-/tmp}")"
if is_same_or_inside "$DEFAULT_BASE_TMP" "$REAL_CWD" || ([[ -n "$GIT_ROOT" ]] && is_same_or_inside "$DEFAULT_BASE_TMP" "$GIT_ROOT") || is_same_or_inside "$DEFAULT_BASE_TMP" "$SKILL_ROOT"; then
  DEFAULT_BASE_TMP="$(resolve_abs_path_maybe_missing "/tmp")"
fi

if [[ -n "$LOG_DIR" ]]; then
  LOG_DIR="$(resolve_abs_path_maybe_missing "$LOG_DIR")"
  ensure_log_dir_outside_repo "$LOG_DIR"
else
  ensure_log_dir_outside_repo "${DEFAULT_BASE_TMP%/}/pi-loop.probe"
fi

EXTRA_ARGS=()
if [[ -n "$PROVIDER" ]]; then
  EXTRA_ARGS+=(--provider "$PROVIDER")
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_ARGS+=(--model "$MODEL")
fi
if [[ -n "$STALL_TIMEOUT" ]]; then
  EXTRA_ARGS+=(--stall-timeout "$STALL_TIMEOUT")
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  ESCALATION_PATH="$THINKING"
  SIM_THINKING="$THINKING"
  SIM_VERIFY_THINKING="$(resolve_round_verify_thinking "$SIM_THINKING")"
  VERIFY_ESCALATION_PATH="$SIM_VERIFY_THINKING"
  r=1
  while [[ "$r" -le "$MAX_REPAIRS" ]]; do
    SIM_THINKING="$(escalate_thinking "$SIM_THINKING")"
    SIM_VERIFY_THINKING="$(resolve_round_verify_thinking "$SIM_THINKING")"
    ESCALATION_PATH="$ESCALATION_PATH -> $SIM_THINKING"
    VERIFY_ESCALATION_PATH="$VERIFY_ESCALATION_PATH -> $SIM_VERIFY_THINKING"
    r=$((r + 1))
  done

  echo "=== run-pi-loop.sh DRY RUN ==="
  echo "cwd:              $RESOLVED_CWD"
  echo "exec_role:        $EXEC_ROLE"
  echo "init_thinking:    $THINKING"
  echo "max_thinking:     $EFFECTIVE_MAX_THINKING"
  echo "verify_thinking:  $VERIFY_THINKING"
  echo "max_repairs:      $MAX_REPAIRS (converging_extra_repair=$CONVERGING_EXTRA_REPAIR)"
  if [[ -n "$POST_EXEC_CMD" ]]; then
    echo "post_exec_cmd:    $POST_EXEC_CMD"
  fi
  echo "escalation_path:  $ESCALATION_PATH"
  echo "verify_path:      $VERIFY_ESCALATION_PATH"
  echo "summary_lines:    $SUMMARY_LINES"
  echo "retries:          $TRANSIENT_RETRIES (backoff=${RETRY_BACKOFF}s)"
  echo "step_timeout:     ${STEP_TIMEOUT}s"
  if [[ -n "$LOG_DIR" ]]; then
    echo "log_dir:          $LOG_DIR"
  else
    echo "log_dir:          (auto mktemp in ${DEFAULT_BASE_TMP%/}/pi-loop.XXXXXX)"
  fi
  echo "exec_prompt_file: $EXEC_PROMPT_FILE"
  echo "verify_prompt:    $VERIFY_PROMPT_FILE"
  printf 'round_0_exec:     %q --role %q --thinking %q --cwd %q ' "$RUN_PI_SH" "$EXEC_ROLE" "$THINKING" "$RESOLVED_CWD"
  if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
    printf '%q ' "${EXTRA_ARGS[@]}"
  fi
  printf -- '--prompt-file %q\n' "$EXEC_PROMPT_FILE"
  printf 'round_0_verify:   %q --role verify --thinking %q --cwd %q ' "$RUN_PI_SH" "$VERIFY_THINKING" "$RESOLVED_CWD"
  if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
    printf '%q ' "${EXTRA_ARGS[@]}"
  fi
  printf -- '--prompt-file %q\n' "$VERIFY_PROMPT_FILE"
  exit 0
fi

if [[ -n "$LOG_DIR" ]]; then
  ensure_log_dir_outside_repo "$LOG_DIR"
  mkdir -p "$LOG_DIR"
  LOG_DIR="$(cd "$LOG_DIR" && pwd -P)"
  ensure_log_dir_outside_repo "$LOG_DIR"
else
  ensure_log_dir_outside_repo "${DEFAULT_BASE_TMP%/}/pi-loop.probe"
  LOG_DIR="$(mktemp -d "${DEFAULT_BASE_TMP%/}/pi-loop.XXXXXX")"
  LOG_DIR="$(cd "$LOG_DIR" && pwd -P)"
  ensure_log_dir_outside_repo "$LOG_DIR"
fi

CUR_THINKING="$THINKING"
ROUND=0
EFFECTIVE_MAX_REPAIRS="$MAX_REPAIRS"
CONVERGING_BONUS_USED=0
declare -a ROUND_VERIFY_LOGS=()

while [[ "$ROUND" -le "$EFFECTIVE_MAX_REPAIRS" ]]; do
  EXEC_LOG="$LOG_DIR/round-${ROUND}-exec.log"
  VERIFY_LOG="$LOG_DIR/round-${ROUND}-verify.log"

  if [[ "$ROUND" -eq 0 ]]; then
    ACTIVE_EXEC_PROMPT="$EXEC_PROMPT_FILE"
  else
    CUR_THINKING="$(escalate_thinking "$CUR_THINKING")"
    ACTIVE_EXEC_PROMPT="$LOG_DIR/round-${ROUND}-repair-prompt.txt"
    ensure_safe_output_file "$ACTIVE_EXEC_PROMPT"
    (
      set -C
      {
        if [[ "$CONVERGING_BONUS_USED" -eq 1 && "$ROUND" -gt "$MAX_REPAIRS" ]]; then
          echo "你正在执行 2+1 收敛弹性锁授权的唯一 1 次【收敛态精准微修（Round ${ROUND} Converging Micro-Fix）】（推理档位：${CUR_THINKING}）。"
        else
          echo "你正在执行自动闭环内的第 ${ROUND}/${MAX_REPAIRS} 轮定向返修（推理档位已自动上调至 ${CUR_THINKING}）。"
        fi
        echo ""
        echo "## 原始执行合同与严格文件白名单"
        cat "$EXEC_PROMPT_FILE"
        echo ""
        echo "## 前序各轮独立 Verifier 失败记录（用于定位根因与检测是否同一根因重复打转）"
        prev=0
        while [[ "$prev" -lt "$ROUND" ]]; do
          echo "### Round ${prev} Verify 失败报告 / 本地检查记录"
          cat "${ROUND_VERIFY_LOGS[$prev]}"
          echo ""
          prev=$((prev + 1))
        done
        echo "## 本轮返修硬约束（5 项语义放行前提）"
        echo "1. 仅允许在同时满足「原白名单内可修、无受保护功能冲突、无业务口径歧义、非与前序轮次同一根因重复打转、无环境硬阻断」时，针对上述失败根因做最小精准修补；严禁顺带重构或修改已通过逻辑。"
        if [[ "$CONVERGING_BONUS_USED" -eq 1 && "$ROUND" -gt "$MAX_REPAIRS" ]]; then
          echo "2. 【2+1 收敛微修额外死锁】：本轮仅限修补 Round $((ROUND - 1)) 报告中已明确指出具体文件与行号、且确实属于单调收敛剩余的 ≤2 处代码尾项；若发现与前序轮次属同一代码根因原地打转、需猜测业务口径或需跨出白名单，必须立即停止修改并在最后一行单独输出：STATUS: BLOCKED"
        else
          echo "2. 上述任一前提不满足（包括发现与前序轮次属同一根因重复打转无法突破）时，严禁强改或猜改：请立即停止修改、保持工作区干净，并在输出最后一行单独输出：STATUS: BLOCKED"
        fi
      } > "$ACTIVE_EXEC_PROMPT"
    ) || die "Failed to atomically create repair prompt: $ACTIVE_EXEC_PROMPT"
  fi

  EXEC_ATTEMPT=0
  while true; do
    if [[ "$EXEC_ATTEMPT" -eq 0 ]]; then
      EXEC_LOG="$LOG_DIR/round-${ROUND}-exec.log"
    else
      EXEC_LOG="$LOG_DIR/round-${ROUND}-exec-retry${EXEC_ATTEMPT}.log"
    fi
    PRE_EXEC_FP="$(capture_workspace_fingerprint)"
    set +e
    run_pi_step_to_log "$EXEC_LOG" \
      "$RUN_PI_SH" --role "$EXEC_ROLE" --thinking "$CUR_THINKING" --cwd "$RESOLVED_CWD" \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} --prompt-file "$ACTIVE_EXEC_PROMPT"
    EXEC_RC=$?
    set -e

    if [[ -f "$EXEC_LOG" ]] && has_blocked_marker "$EXEC_LOG"; then
      break
    fi
    if [[ "$EXEC_RC" -ne 0 && "$EXEC_RC" -ne 124 && "$EXEC_ATTEMPT" -lt "$TRANSIENT_RETRIES" ]]; then
      POST_EXEC_FP="$(capture_workspace_fingerprint)"
      if [[ -n "$PRE_EXEC_FP" && "$PRE_EXEC_FP" == "$POST_EXEC_FP" ]]; then
        TRANSIENT_REASON="$(find_transient_error_reason "$EXEC_LOG" || true)"
        if [[ -n "$TRANSIENT_REASON" ]]; then
          EXEC_ATTEMPT=$((EXEC_ATTEMPT + 1))
          echo "[run-pi-loop.sh] RETRY step=exec round=$ROUND attempt=${EXEC_ATTEMPT}/${TRANSIENT_RETRIES} reason=$TRANSIENT_REASON" >&2
          if [[ "$RETRY_BACKOFF" != "0" && "$RETRY_BACKOFF" != "0.0" ]]; then
            sleep "$RETRY_BACKOFF"
          fi
          continue
        fi
      fi
    fi
    break
  done

  if [[ -f "$EXEC_LOG" ]] && has_blocked_marker "$EXEC_LOG"; then
    echo "=== pi-loop BLOCKED BY EXECUTOR (round=$ROUND, thinking=$CUR_THINKING, rc=$EXEC_RC) ==="
    echo "log_dir: $LOG_DIR"
    print_tail_section "EXECUTOR SUMMARY" "$EXEC_LOG"
    echo "FINAL_STATUS: BLOCKED_BY_EXECUTOR"
    exit 2
  fi

  if [[ "$EXEC_RC" -eq 124 && "$STEP_TIMEOUT" != "0" && "$STEP_TIMEOUT" != "0.0" ]]; then
    echo "=== pi-loop EXEC TIMEOUT (round=$ROUND, thinking=$CUR_THINKING, timeout=${STEP_TIMEOUT}s) ==="
    echo "log_dir: $LOG_DIR"
    echo "failed_log: $EXEC_LOG"
    print_tail_section "EXEC TIMEOUT" "$EXEC_LOG"
    echo "FINAL_STATUS: EXEC_TIMEOUT"
    exit 2
  fi

  if [[ "$EXEC_RC" -ne 0 ]]; then
    echo "=== pi-loop EXEC ERROR (round=$ROUND, thinking=$CUR_THINKING, rc=$EXEC_RC) ==="
    echo "log_dir: $LOG_DIR"
    echo "failed_log: $EXEC_LOG"
    print_tail_section "EXEC ERROR" "$EXEC_LOG"
    echo "FINAL_STATUS: EXEC_ERROR"
    exit 2
  fi

  if [[ -n "$POST_EXEC_CMD" ]]; then
    POST_EXEC_LOG="$LOG_DIR/round-${ROUND}-post-exec.log"
    ensure_safe_output_file "$POST_EXEC_LOG"
    set +e
    (
      cd "$RESOLVED_CWD"
      bash -c "$POST_EXEC_CMD"
    ) > "$POST_EXEC_LOG" 2>&1
    POST_EXEC_RC=$?
    set -e
    if [[ "$POST_EXEC_RC" -ne 0 ]]; then
      {
        echo "本地外置验证命令 (--post-exec-cmd) 未通过（exit code=${POST_EXEC_RC}），跳过本轮耗时 Verify，直接进入返修或判定："
        echo "command: $POST_EXEC_CMD"
        echo "--- post-exec output (tail -80) ---"
        tail -n 80 "$POST_EXEC_LOG"
        echo ""
        echo "VERDICT: FAIL"
      } > "$VERIFY_LOG"
      ROUND_VERIFY_LOGS[$ROUND]="$VERIFY_LOG"
      if [[ "$ROUND" -ge "$EFFECTIVE_MAX_REPAIRS" ]]; then
        echo "=== pi-loop FAILED AT MAX REPAIRS (post-exec check failed) ==="
        echo "rounds_used:     $ROUND"
        echo "max_repairs:     $EFFECTIVE_MAX_REPAIRS"
        echo "final_exec_tier: $CUR_THINKING"
        echo "log_dir:         $LOG_DIR"
        print_tail_section "FINAL POST-EXEC FAILURE SUMMARY (round $ROUND)" "$VERIFY_LOG"
        echo "FINAL_STATUS: VERDICT_FAIL_MAX_REPAIRS"
        exit 1
      fi
      echo "[run-pi-loop.sh] Round $ROUND --post-exec-cmd failed (rc=$POST_EXEC_RC, repair $ROUND < $EFFECTIVE_MAX_REPAIRS) -> fast-forwarding to repair $((ROUND + 1))/$EFFECTIVE_MAX_REPAIRS (log: $POST_EXEC_LOG)" >&2
      ROUND=$((ROUND + 1))
      continue
    fi
  fi

  if [[ "$ROUND" -eq 0 ]]; then
    ACTIVE_VERIFY_PROMPT="$VERIFY_PROMPT_FILE"
  else
    ACTIVE_VERIFY_PROMPT="$LOG_DIR/round-${ROUND}-verify-prompt.txt"
    ensure_safe_output_file "$ACTIVE_VERIFY_PROMPT"
    (
      set -C
      {
        cat "$VERIFY_PROMPT_FILE"
        echo ""
        echo "## 前序独立 Verifier 历史失败记录（仅含前序独立 Verify 输出，不含任何 Executor 自述；仅供独立实测后比对是否同一根因重复打转）"
        prev=0
        while [[ "$prev" -lt "$ROUND" ]]; do
          echo "### Round ${prev} 独立 Verify 报告"
          cat "${ROUND_VERIFY_LOGS[$prev]}"
          echo ""
          prev=$((prev + 1))
        done
        echo "## 复验轮锁定球门与同因打转熔断硬约束（Round ${ROUND} >= 1 强制遵守）"
        echo "- 你必须先按上方原始必查核验项在当前工作区独立执行全部实测，严禁跳过实跑。"
        echo "- **锁定球门**：本轮为返修后的复验轮，验收范围严格锁定为：① 前序轮次已列出的阻断项是否彻底修好、② 本轮修补本身是否引入新功能破坏或安全/越权回归、③ 白名单/格式与必跑命令是否通过。与前序缺陷无关且非本轮改动新引入的极端假设性边缘设想，一律写入「遗留风险与跨模块建议」，严禁在复验轮移动球门继续输出 VERDICT: FAIL 或 STATUS: BLOCKED。"
        echo "- 若上述锁定范围内核验全部通过，最后一行单独输出：VERDICT: PASS。"
        echo "- **严禁误打 STATUS: BLOCKED**：若发现的缺陷完全位于当前授权白名单内、业务规格明确且可由代码/单测直接修补（尤其是前序缺陷已修好，仅剩紧邻并列参数或收敛边界尾项），只准输出 VERDICT: FAIL，绝对禁止输出 STATUS: BLOCKED！"
        echo "- 仅当本轮失败根因属于「与前序轮次完全同一代码根因原地打转零实质推进（真死循环）、必须修改白名单外文件、受保护功能冲突、未拍板业务口径歧义、或无法自愈的环境硬阻断」时，才在倒数第二行单独输出 STATUS: BLOCKED，最后一行单独输出 VERDICT: FAIL。"
      } > "$ACTIVE_VERIFY_PROMPT"
    ) || die "Failed to atomically create verify prompt: $ACTIVE_VERIFY_PROMPT"
  fi

  CUR_VERIFY_THINKING="$(resolve_round_verify_thinking "$CUR_THINKING")"
  VERIFY_ATTEMPT=0
  while true; do
    if [[ "$VERIFY_ATTEMPT" -eq 0 ]]; then
      VERIFY_LOG="$LOG_DIR/round-${ROUND}-verify.log"
    else
      VERIFY_LOG="$LOG_DIR/round-${ROUND}-verify-retry${VERIFY_ATTEMPT}.log"
    fi
    set +e
    run_pi_step_to_log "$VERIFY_LOG" \
      "$RUN_PI_SH" --role verify --thinking "$CUR_VERIFY_THINKING" --cwd "$RESOLVED_CWD" \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} --prompt-file "$ACTIVE_VERIFY_PROMPT"
    VERIFY_RC=$?
    set -e

    if [[ -f "$VERIFY_LOG" ]] && has_blocked_marker "$VERIFY_LOG"; then
      break
    fi
    if [[ "$VERIFY_RC" -ne 0 && "$VERIFY_RC" -ne 124 && "$VERIFY_ATTEMPT" -lt "$TRANSIENT_RETRIES" ]]; then
      TRANSIENT_REASON="$(find_transient_error_reason "$VERIFY_LOG" || true)"
      if [[ -n "$TRANSIENT_REASON" ]]; then
        VERIFY_ATTEMPT=$((VERIFY_ATTEMPT + 1))
        echo "[run-pi-loop.sh] RETRY step=verify round=$ROUND attempt=${VERIFY_ATTEMPT}/${TRANSIENT_RETRIES} reason=$TRANSIENT_REASON" >&2
        if [[ "$RETRY_BACKOFF" != "0" && "$RETRY_BACKOFF" != "0.0" ]]; then
          sleep "$RETRY_BACKOFF"
        fi
        continue
      fi
    fi
    break
  done
  ROUND_VERIFY_LOGS[$ROUND]="$VERIFY_LOG"

  if [[ -f "$VERIFY_LOG" ]] && has_blocked_marker "$VERIFY_LOG"; then
    echo "=== pi-loop BLOCKED BY VERIFIER (round=$ROUND, verify_thinking=$CUR_VERIFY_THINKING, rc=$VERIFY_RC) ==="
    echo "log_dir: $LOG_DIR"
    print_tail_section "VERIFIER SUMMARY" "$VERIFY_LOG"
    echo "FINAL_STATUS: BLOCKED_BY_VERIFIER"
    exit 2
  fi

  if [[ "$VERIFY_RC" -eq 124 && "$STEP_TIMEOUT" != "0" && "$STEP_TIMEOUT" != "0.0" ]]; then
    echo "=== pi-loop VERIFY TIMEOUT (round=$ROUND, verify_thinking=$CUR_VERIFY_THINKING, timeout=${STEP_TIMEOUT}s) ==="
    echo "log_dir: $LOG_DIR"
    echo "failed_log: $VERIFY_LOG"
    print_tail_section "VERIFY TIMEOUT" "$VERIFY_LOG"
    echo "FINAL_STATUS: VERIFY_TIMEOUT"
    exit 2
  fi

  if [[ "$VERIFY_RC" -ne 0 ]]; then
    echo "=== pi-loop VERIFY ERROR (round=$ROUND, verify_thinking=$CUR_VERIFY_THINKING, rc=$VERIFY_RC) ==="
    echo "log_dir: $LOG_DIR"
    echo "failed_log: $VERIFY_LOG"
    print_tail_section "VERIFY ERROR" "$VERIFY_LOG"
    echo "FINAL_STATUS: VERIFY_ERROR"
    exit 2
  fi

  VERDICT="$(extract_last_verdict "$VERIFY_LOG")"
  if [[ -z "$VERDICT" ]]; then
    echo "=== pi-loop INVALID VERDICT (round=$ROUND, verify_thinking=$CUR_VERIFY_THINKING) ==="
    echo "log_dir: $LOG_DIR"
    print_tail_section "VERIFIER OUTPUT" "$VERIFY_LOG"
    echo "FINAL_STATUS: INVALID_VERDICT"
    exit 2
  fi

  if [[ "$VERDICT" == "PASS" ]]; then
    echo "=== pi-loop PASSED ==="
    echo "rounds_used:     $ROUND"
    echo "final_exec_tier: $CUR_THINKING"
    echo "verify_tier:     $CUR_VERIFY_THINKING"
    echo "log_dir:         $LOG_DIR"
    print_tail_section "FINAL EXECUTOR SUMMARY (round $ROUND)" "$EXEC_LOG"
    print_tail_section "FINAL VERIFIER SUMMARY (round $ROUND)" "$VERIFY_LOG"
    echo "FINAL_STATUS: VERDICT_PASS"
    exit 0
  fi

  if [[ "$ROUND" -ge "$EFFECTIVE_MAX_REPAIRS" ]]; then
    if [[ "$CONVERGING_BONUS_USED" -eq 0 && "$CONVERGING_EXTRA_REPAIR" -eq 1 && "$MAX_REPAIRS" -eq 2 && "$ROUND" -eq 2 ]]; then
      if is_converging_for_micro_fix "${ROUND_VERIFY_LOGS[0]}" "${ROUND_VERIFY_LOGS[1]}" "${ROUND_VERIFY_LOGS[2]}"; then
        CONVERGING_BONUS_USED=1
        EFFECTIVE_MAX_REPAIRS=3
        echo "[run-pi-loop.sh] Round 2 VERDICT: FAIL with monotonic convergence detected (<=2 anchored in-whitelist tail items, no BLOCKED) -> granting +1 converging micro-fix round (3/2+1)" >&2
        ROUND=$((ROUND + 1))
        continue
      fi
    fi
    echo "=== pi-loop FAILED AT MAX REPAIRS ==="
    echo "rounds_used:     $ROUND"
    echo "max_repairs:     $MAX_REPAIRS (converging_bonus_used=$CONVERGING_BONUS_USED)"
    echo "final_exec_tier: $CUR_THINKING"
    echo "verify_tier:     $CUR_VERIFY_THINKING"
    echo "log_dir:         $LOG_DIR"
    print_tail_section "FINAL VERIFIER FAILURE SUMMARY (round $ROUND)" "$VERIFY_LOG"
    echo "FINAL_STATUS: VERDICT_FAIL_MAX_REPAIRS"
    exit 1
  fi

  echo "[run-pi-loop.sh] Round $ROUND VERDICT: FAIL (no STATUS: BLOCKED, repair $ROUND < $EFFECTIVE_MAX_REPAIRS) -> escalating for repair $((ROUND + 1))/$EFFECTIVE_MAX_REPAIRS (full verify log: $VERIFY_LOG)" >&2
  ROUND=$((ROUND + 1))
done
