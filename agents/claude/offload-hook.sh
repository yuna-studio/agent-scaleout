#!/bin/bash
# agent-scaleout PreToolUse hook for Claude Code's Bash tool.
# While a node in the pool has room, a heavy build/test command is refused here (exit 2: Claude reads the message and sends
# the work to the pool, where several machines run items at the same time). Every other command passes untouched.
# A heavy command that does run here is remembered (direct-run.py), so `scaleout top` shows it with the jobs.
# While this machine is busy (a CI runner job runs on it, or its load is full) a test command that would otherwise stay
# here as a quick check (one test file with vitest, jest, pytest, go test, ...) is refused too.
#   bypass for one command : put SCALEOUT_LOCAL=1 in it (a device attached here, a tool only this machine has)
#   settings               : in ~/.config/scaleout/hook.conf
#                              OFFLOAD=always    (default) heavy work goes to the pool whenever a node has room
#                              OFFLOAD=pressure  only when this machine is short:
#                                MIN_FREE=<percent free memory> (default 25), MAX_LOAD_PER_CPU=<load / cores> (default 3)
#                              OFFLOAD=off       never refuse
#                              BUSY_TESTS=off    quick tests stay here even while this machine is busy
#                                (busy = a CI job running here, or load at MAX_LOAD_PER_CPU x cores)
# Any error in here lets the command run: only the last line refuses.
set -u
input="$(cat)"
py="$(command -v python3 || echo /usr/bin/python3)"
cmd="$(printf '%s' "$input" | "$py" -c 'import json,sys; print(json.load(sys.stdin).get("tool_input",{}).get("command",""))' 2>/dev/null)"
[ -n "$cmd" ] || exit 0
[ -n "${SCALEOUT_JOB_ID:-}" ] && exit 0   # already a scaleout job (here or on a node): run it
case "$cmd" in scaleout\ *|*"| scaleout "*|*"/scaleout "*) exit 0 ;; esac
case "$cmd" in ssh\ *|*"&& ssh "*|*"; ssh "*) exit 0 ;; esac   # runs on another machine, not here

heavy='(^|[;&|[:space:]/])(flutter (build|test|drive)|dart test|xcodebuild|gradlew[^;&|]*(assemble|build|test|connected|bundle)|maestro test|playwright test|(npm|pnpm) (run )?(test|build|e2e)|yarn (test|build|e2e)|emulator -avd|simctl boot)'
# a first, loose look for a test runner; is_test below reads the command properly before anything is refused
quick='(^|[;&|[:space:]/(])(vitest|jest|pytest|py\.test|(flutter|dart|dotnet|go|bun|npm|pnpm|yarn)[[:space:]]([^;&|]*[[:space:]])?test)'
printf '%s' "$cmd" | grep -Eq "$heavy|$quick" || exit 0
kind=quick; printf '%s' "$cmd" | grep -Eq "$heavy" && kind=heavy
busy=""
here() {   # it runs on this machine: a heavy command is remembered for the queue (post-hook.sh closes the record),
  # with what kept this machine busy just then (`scaleout insights` counts those)
  [ "$kind" = heavy ] && printf '%s' "$input" | SCALEOUT_BUSY="$busy" "$py" "$(dirname "$0")/direct-run.py" start >/dev/null 2>&1
  exit 0
}

OFFLOAD=always
MIN_FREE=25
MAX_LOAD_PER_CPU=3
BUSY_TESTS=on
[ -f "$HOME/.config/scaleout/hook.conf" ] && . "$HOME/.config/scaleout/hook.conf"
[ "${MIN_FREE:-25}" -gt 100 ] 2>/dev/null && OFFLOAD=always   # the old way to say "always"
if [ "$(uname -s)" = Darwin ]; then
  free="$(sysctl -n kern.memorystatus_level 2>/dev/null || echo 100)"
  load="$(sysctl -n vm.loadavg | awk '{printf "%d", $2}')"; cpus="$(sysctl -n hw.ncpu)"
else
  free="$(awk '/MemTotal/ {t=$2} /MemAvailable/ {a=$2} END {if (t) printf "%d", a*100/t; else print 100}' /proc/meminfo)"
  load="$(cut -d' ' -f1 /proc/loadavg | cut -d. -f1)"; cpus="$(nproc)"
fi
# busy: work outside scaleout's queue fills this machine. A GitHub Actions runner starts one Runner.Worker per job it runs.
ci="$(pgrep -x "${SCALEOUT_CI_PROC:-Runner.Worker}" 2>/dev/null | wc -l | tr -d ' ')"
over=""
awk -v l="$load" -v c="$cpus" -v m="${MAX_LOAD_PER_CPU:-3}" 'BEGIN {exit !(l >= m * c)}' 2>/dev/null && over=1
[ -n "$over" ] && busy="load ${load} on ${cpus} cores"
[ "${ci:-0}" -gt 0 ] 2>/dev/null && busy="${ci} CI job(s) running here, load ${load} on ${cpus} cores"
case "$cmd" in *SCALEOUT_LOCAL=1*) here ;; esac
[ "$OFFLOAD" = off ] && here

is_test() {   # 0 when the first program of one of the command's parts is a test runner (quoted text and here-documents are not commands)
  "$py" - "$cmd" <<'PY' 2>/dev/null
import os, re, shlex, sys
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAP = {"time", "nohup", "command", "exec", "env", "nice", "caffeinate", "timeout", "gtimeout", "npx", "bunx", "pnpx", "fvm"}
TAKES = {("timeout", "-k"), ("timeout", "-s"), ("gtimeout", "-k"), ("gtimeout", "-s"), ("nice", "-n"), ("npx", "-p"), ("npx", "--package")}
PM = {"npm", "pnpm", "yarn", "bun"}
RUNNERS = {"vitest", "jest", "pytest", "py.test"}


def base(word):
    return os.path.basename(word).split("@")[0]


def program(seg):
    """The part's words from its program on: NAME=value settings and wrappers (timeout 600, npx, uv run, ...) taken off."""
    i = 0
    while i < len(seg):
        b = base(seg[i])
        if ASSIGN.match(seg[i]):
            i += 1
        elif b in WRAP:
            i += 1
            while i < len(seg) and (seg[i].startswith("-") or ASSIGN.match(seg[i])):
                i += 2 if (b, seg[i]) in TAKES else 1
            if b in ("timeout", "gtimeout") and i < len(seg) and re.match(r"^\d+(\.\d+)?[smhd]?$", seg[i]):
                i += 1
        elif b in ("uv", "poetry", "pipenv", "pdm") and seg[i + 1:i + 2] == ["run"]:
            i += 2
        elif b in PM and seg[i + 1:i + 2] == ["exec"]:
            i += 3 if seg[i + 2:i + 3] == ["--"] else 2
        else:
            break
    return seg[i:]


def is_test(seg):
    s = program(seg)
    if not s:
        return False
    exe, args = base(s[0]), s[1:]
    if any(a in ("--version", "--help", "-h") for a in args):
        return False
    words = [a for a in args if not a.startswith("-")]
    sub = words[0] if words else ""
    if exe in RUNNERS:
        return True
    if exe in ("flutter", "dart", "dotnet", "go", "bun"):
        return sub == "test"
    if re.match(r"^python[\d.]*$", exe):
        return "-m" in args and args[args.index("-m") + 1:args.index("-m") + 2] == ["pytest"]
    if exe in PM:
        return sub == "test" or base(sub) in RUNNERS or (sub == "run" and len(words) > 1 and words[1].startswith("test"))
    return False


text = sys.argv[1].split("<<", 1)[0].replace("\n", " ; ")   # what follows a here-document mark is text, not commands
try:
    lex = shlex.shlex(text, posix=True, punctuation_chars=True)
    lex.whitespace_split, lex.commenters = True, ""
    toks = list(lex)
except ValueError:   # a quote left open: not read, not refused
    sys.exit(1)
segs, cur, skip = [], [], False
for t in toks:
    if skip:
        skip = False
    elif t and not t.strip("();<>|&"):   # ; | && ( ) start the next part; after < or > comes a file, not a program
        if "<" in t or ">" in t:
            skip = True
        else:
            segs.append(cur)
            cur = []
    else:
        cur.append(t)
segs.append(cur)
sys.exit(0 if any(is_test(s) for s in segs) else 1)
PY
}

why=""
if [ "$kind" = quick ]; then   # a quick test stays here unless this machine is busy
  [ "${BUSY_TESTS:-on}" = off ] && exit 0
  [ -n "$busy" ] || exit 0
  is_test || exit 0
  why="this machine is busy now ($busy)"
elif [ "$OFFLOAD" = pressure ]; then
  [ "$free" -lt "$MIN_FREE" ] && why="this machine has only ${free}% memory free"
  [ -z "$why" ] && [ -n "$over" ] && why="this machine is overloaded (load ${load} on ${cpus} cores)"
  [ -z "$why" ] && [ -n "$busy" ] && why="this machine is busy now ($busy)"
  [ -n "$why" ] || here
else
  why="heavy work runs in the pool, where several machines take items at the same time"
  [ -n "$busy" ] && why="this machine is busy now ($busy)"
fi

# nodes the orchestrator saw healthy in the last 3 minutes, the least busy first (its own name from `scaleout rename`).
# For a quick test only nodes the scheduler would place it on now (load under its limit): it must not wait in a queue.
node="$("$py" - "${SCALEOUT_STATE:-$HOME/.local/state/scaleout}/nodes" "${SCALEOUT_CONF:-$HOME/.config/scaleout}/config.json" "$kind" <<'PY' 2>/dev/null
import json, pathlib, sys, time
try:
    cfg = json.loads(pathlib.Path(sys.argv[2]).read_text())
except Exception:
    cfg = {}
nodes = cfg.get("nodes", {})
limit = float((cfg.get("defaults") or {}).get("max_load_per_cpu") or 2)
free = []
for p in sorted(pathlib.Path(sys.argv[1]).glob("*.json")):
    if p.stem == "orchestrator" or (nodes.get(p.stem) or {}).get("local"):   # this machine itself
        continue
    try:
        s = json.loads(p.read_text())
    except Exception:
        continue
    if s.get("online") and time.time() - s.get("ts", 0) < 180 and s.get("mem_free_pct", 0) >= 15 \
            and s.get("disk_free_gb", 0) >= 5 and s.get("runner") is not False:
        per_cpu = float(s.get("load") or 0) / max(1, int(s.get("cpus") or 1))
        if sys.argv[3] == "quick" and (per_cpu > limit or s.get("slow")):
            continue
        free.append((per_cpu + int(s.get("running") or 0), (nodes.get(p.stem) or {}).get("label") or p.stem))
print(", ".join(n for _, n in sorted(free)[:3]))
PY
)"
[ -n "$node" ] || here

if [ "$kind" = quick ]; then
  cat >&2 <<MSG
agent-scaleout: ${why}, so tests go to the pool too (free now: ${node}).
  echo "<what to run and how to check it>" | scaleout run --repo <git repo> [--subdir <path>] --check
Only if it must run on this machine (a device attached here): prefix the command with SCALEOUT_LOCAL=1.
MSG
  exit 2
fi
cat >&2 <<MSG
agent-scaleout: ${why} (free now: ${node}).
Send it as a job instead of running it here. Several independent items: queue them all, keep working, collect:
  id=\$(echo "<what to run and how to check it>" | scaleout submit --repo <git repo> [--subdir <path>] [--tags mac])
  … then  scaleout wait \$id -m 0  with run_in_background (shows in the task list, notifies when done)
  (or one scaleout subagent per item, started in the same message)
One item you must wait for: echo "<…>" | scaleout run --repo <git repo> [--apply]
If it truly must run on this machine (a device attached here), prefix the command with SCALEOUT_LOCAL=1.
MSG
exit 2
