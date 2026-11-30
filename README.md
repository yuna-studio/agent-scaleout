# agent-scaleout

**Turn the spare computers on your network into a pool for coding agents.**
One machine (the *orchestrator*) keeps a queue of jobs for Claude Code, Codex, Gemini CLI or any command,
watches every *node*'s memory, disk and load, hands each job to the least-busy healthy node, collects the result,
notices when something hangs, retries elsewhere, and cleans nodes up before their disks fill.

```
            ┌──────────────── orchestrator ─────────────────┐
 you ──►    │ queue · scheduler · health · retries · cleanup │
 (CLI or    └───────┬──────────────┬──────────────┬──────────┘
  a Claude          │ ssh          │ ssh          │ ssh (or reverse tunnel)
  subagent)   ┌─────▼────┐   ┌─────▼────┐   ┌─────▼────┐
              │  node A  │   │  node B  │   │  node C  │   old laptops, mini PCs,
              │  macOS   │   │  Linux   │   │ Windows  │   a desktop under the desk…
              └──────────┘   └──────────┘   └──────────┘
```

- **No server, no cloud, no daemon on nodes beyond a tiny runner.** Plain SSH. The orchestrator is one Python 3.9+ file (stdlib only); nodes run small shell / PowerShell scripts.
- **Bring any agent and any account.** Each node uses whatever agent CLI is installed and signed in there — different Claude accounts, Codex, Gemini, or your own command.
- **Built for cheap, mismatched hardware.** Nodes below the free-disk / free-memory thresholds get no work and are cleaned automatically; one or two jobs per node.
- **Set up once, then hands-off.** Attaching a node is one command on the orchestrator, or one pasted line on the node. After that the orchestrator administers it: updates, cleanup, skills, runners, shell commands.

> Status: **v0.2, early.** A macOS orchestrator with macOS nodes is used daily. **Linux and Windows node support is written but has not been tested on real machines yet** — reports and fixes are very welcome.

## Contents
[Install](#install) · [Attach nodes](#attach-nodes) · [Run jobs](#run-jobs) · [Use from Claude Code](#use-from-claude-code) · [How it works](#how-it-works) · [Resource guard](#resource-guard--self-healing) · [Machine specs](#machine-specs) · [Skills sync](#skills-sync) · [Orchestrator folders](#working-on-orchestrator-folders) · [GitHub runners](#github-actions-runners) · [Security](#security) · [Commands](#command-reference) · [Troubleshooting](#troubleshooting) · [Relocating folders](#bonus-relocate-heavy-folders-to-another-disk)

## Install

On the orchestrator (macOS or Linux; needs `python3`, `ssh`, `tar`):

```bash
curl -fsSL https://raw.githubusercontent.com/yuna-studio/agent-scaleout/main/install.sh | sh
scaleout install-daemon      # recommended: keep scheduling and healing in the background
```

The installer copies everything to `~/.local/share/agent-scaleout`, links `~/.local/bin/scaleout`, runs `scaleout init`
(creates an SSH key, records this machine's LAN address) and, if Claude Code is present, installs a `scaleout` subagent.
The orchestrator's own SSH server must be on for invites (macOS: *System Settings → General → Sharing → Remote Login*).

## Attach nodes

Every node needs an SSH server (the invite turns it on), a signed-in coding agent (e.g. Claude Code), and power settings that keep it awake.

**A. From the orchestrator only** — the node already accepts SSH (macOS / Linux):

```bash
scaleout add build-01 alice@192.168.1.23 --dir ~/scaleout-work --tags linux,docker
```
You type the node's password once (to install the key). The orchestrator uploads the node package, registers the runner service,
pins the host key (no yes/no prompt) and runs a test job.

**B. One line on the node** — a new machine, SSH maybe off:

```bash
scaleout invite build-02                 # macOS / Linux node
scaleout invite build-win --os windows   # Windows 10/11 node
```
On the same network it prints a short line to type on the node, e.g.
`bash <(curl -fsSL http://192.168.1.10:51234/Xy… 2>/dev/null || wget -qO- http://192.168.1.10:51234/Xy…)` — the orchestrator serves the
script on its LAN address for an hour (`--serve MIN`, `0` for none) or until the invite is used. Elsewhere, paste the long line it prints too
(or the Windows line into an Administrator PowerShell).
On macOS it also installs Homebrew (with the Xcode command line tools) and Claude Code when they are missing
(`--no-brew`, `--no-claude` to skip); you then run `claude` once there to sign in.
On Linux (apt) it first sets the machine up as a node, asking for its password once: the SSH server, curl, git, build tools and JDK 17,
no sleep or suspend, and `loginctl enable-linger` so the node runs while nobody is logged in (`--no-prep` skips it; `--autologin` also logs
the desktop in by itself after a restart, for emulators that need a screen). It waits for automatic updates that hold the package lock.
The line turns the SSH server on (asking for that machine's password once), downloads the node package *from the orchestrator*,
installs it, registers the node and exchanges keys. Invite keys are single-use, expire after 24 h and can do nothing but enroll.

**A node the orchestrator cannot reach** (behind a second router, or away from home): the node keeps a reverse tunnel to the orchestrator.
It goes straight to the orchestrator's LAN address whenever that answers (a node behind a second router at home reaches it this way), and
only otherwise through a public SSH endpoint. On Linux without Homebrew, the node fetches `cloudflared` itself when that endpoint needs it.

**Nodes outside the LAN.** If the orchestrator has a public SSH endpoint, nodes keep a reverse tunnel to it and work from anywhere:

```bash
scaleout init --tunnel-host ssh.example.com                                                        # plain SSH
scaleout init --tunnel-host ssh.example.com --tunnel-proxy "cloudflared access ssh --hostname %h"  # e.g. Cloudflare Tunnel
```
Tunnels are optional; on one LAN nothing extra is needed. (Reverse tunnels are not implemented for Windows nodes yet.)

## Run jobs

```bash
scaleout status                                   # health, route, free memory/disk, CPU load, GPU load, jobs and agents per node
echo "Run the test suite in ./api and summarise failures" | scaleout run -d ~/src/app
id=$(scaleout submit -f task.md --tags xcode)     # queue and return immediately
scaleout wait "$id"                               # result (exit 2 = still running, run it again)
scaleout jobs · logs ID · cancel ID · result ID
scaleout exec build-01 -- df -h                   # any shell command on a node
scaleout hold build-01 --from 07:30 --until 10:00 # no new jobs there for a while (before a reboot); `hold build-01 off` ends it
```

| option | meaning |
|---|---|
| `-w NODE` | prefer a node (default `auto`: least-loaded healthy node). After `unpin_min` minutes (10, 0 = never) without room there, a job that brings its own files (`--repo`, `--sync`) and names nothing of that machine (emulator, device, OS, GPU, its name, a benchmark …) may go to another node |
| `--pin` | with `-w`: that node only, however long it takes |
| `-a claude\|codex\|gemini` | pick an agent (default: the node's default) |
| `-d DIR` | working folder on the node (default: the node's `--dir`) |
| `--repo DIR` | work on a git repo of this machine: the node gets its current working tree (uncommitted changes too; git sends only what changed), the result comes back as branch `scaleout/JOB` |
| `--apply` | with `--repo`: also apply the result to this working tree (never forced; conflicts are reported) |
| `--sync DIR` | non-git folders: copied to the node before, copied back after |
| `--tags a,b` | node requirements, e.g. `xcode`, `gpu` (a Linux node with a working NVIDIA driver gets it by itself); a node's OS counts as a tag (`mac`, `linux`, `windows`; `scaleout status` shows each machine's OS); `android-device` / `ios-device` = needs a phone plugged into the node |
| `--timeout MIN` | hard limit (default 180) |

Exit codes: `0` ok · `1` agent failed · `2` still running · `3` no reachable node · `4` usage · `5` not found.

## Use from Claude Code

```bash
scaleout claude-setup          # installs the Claude Code plugin scaleout@agent-scaleout
scaleout claude-setup --remove
```

The plugin is read from the installed package (`~/.local/share/agent-scaleout/plugin`), so `scaleout update` keeps it
current. It carries:

- **Offload hook** (`PreToolUse` on Bash): while a node has room, heavy commands (`flutter build/test`, `xcodebuild`,
  `gradlew assemble/test`, Maestro, Playwright, `npm test/build`, emulators) are refused here with a message naming the
  least busy machines and showing how to queue several items at once. The pool has several machines; work run here runs
  one at a time. `SCALEOUT_LOCAL=1` in a command bypasses it (a device attached here). `~/.config/scaleout/hook.conf`:
  `OFFLOAD=always` (default) · `OFFLOAD=pressure` (only when this machine has less than `MIN_FREE` % memory free or load
  above `MAX_LOAD_PER_CPU` × cores, defaults 25 and 3) · `OFFLOAD=off`.
  While this machine is busy (a GitHub Actions job runs on it, or its load is at `MAX_LOAD_PER_CPU` × cores), the test
  runners that otherwise stay here as quick checks (`vitest`, `jest`, `pytest`, `go test`, `dotnet test`, `bun test`, also
  behind `npx`, `uv run`, `timeout` …) are refused too, with a three-line message, as long as a node can take them right
  now. Only a command whose own first program is a test runner counts: reading, editing, git, grep and `analyze` always
  pass, and so does everything when the hook cannot tell. `BUSY_TESTS=off` in `hook.conf` turns this off.
- **Rules for every session** (`SessionStart`): what to keep here (conversation, edits, quick checks), what to send to the
  pool, and how: split independent items, queue them all with `scaleout submit`, keep working, collect with
  `scaleout wait`. Items do not have to stay in the session.
- **Record of heavy commands run here** (`PostToolUse`): `scaleout top` shows them next to the jobs, and
  `scaleout insights` counts them (how many ran while this machine was busy).
- **The `scaleout` subagent** relays one task to the pool and returns the report verbatim; start one per item, several
  in one message. **`/scaleout:status`**, **`/scaleout:top`**, **`/scaleout:usage`**.

> "Use the scaleout subagent to run the full E2E suite on a free machine and report failures. Repo: …, branch: …, push fixes to a new branch."

The subagent is a cheap relay (Haiku): it queues the task, waits, and returns the node agent's report verbatim.
Write tasks so they stand alone — the node's agent has not seen your conversation.

## How it works

- **Queue on the orchestrator** (`~/.local/state/scaleout`). `scaleout daemon` (or any `run`/`wait`) does a *tick*: refresh node metrics → collect finished work → retry lost work → dispatch queued jobs → maintenance.
- **Node control is one script** (`~/.scaleout/bin/ctl`, or `ctl.ps1` on Windows) with verbs such as `metrics`, `submit`, `state`, `result`, `cleanup`. The orchestrator never needs to know a node's OS.
- **Jobs run inside the node's login session**, started by its service manager whenever the node's queue is non-empty: a LaunchAgent with `QueueDirectories` (macOS), a `systemd --user` path unit (Linux, cron fallback), a scheduled task (Windows). On macOS this matters: an SSH session cannot read the login keychain, so agents look "not logged in" when started over plain SSH.
- **Heartbeats.** The node runner touches a heartbeat every 10 s and enforces the timeout. A stale heartbeat (default 5 min), a vanished job, or a node offline for 10 min puts the job back in the queue (2 retries by default) and the next try goes to another machine for 15 min; the orphan is cancelled when that node returns, before the job may go back there. Repo jobs work in one of a node's work trees (`<repo>-wt1…`, as many as its `max_jobs` + 2, at least 8); the lock on it names its job, so a cancelled, moved or vanished job gives it back at once (the orchestrator sweeps every 10 minutes) instead of after 12 hours. A cancel written while a tick holds an older copy of the job stays cancelled. When a job ends, is cancelled or its work tree is given back, the node stops what the job left running in its folder (a game window, a server, a watcher; not simulators, emulators or anything run from a terminal) and lists it in `leftovers.txt` among the job's artifacts. A runner unit that systemd gave up on (failed) counts as `runner-down`.
- **Scheduling** — among nodes that are healthy, have the required tags and agent, and have room (jobs, memory, load, CPU units, disk), the job goes to the one least strained once it has it: jobs ÷ its share (`max_jobs`), load ÷ 2 × cores, memory in use and the part of its free disk the job would fill (the job's own memory and disk counted in). On top: **how fast the job runs there** (see [Machine specs](#machine-specs)), and Macs are kept for what only a Mac can do — Android work goes to other machines first, any-machine work leans away from Macs, untagged work that reads like iOS leans to Macs. The disk a job fills is guessed by kind: iOS 10 GB heavy / 3 light, Android 6 / 2, other 4 / 1; jobs handed out in the last 10 minutes count as already using theirs.

## Resource guard & self-healing

| check | default | what happens |
|---|---|---|
| free disk on a node | `< 5 GB` | no new jobs (`disk-full`) |
| free memory on a node | `< 15 %` | no new jobs (`mem-full`) |
| memory a job needs | `--mem`, else learned per node and job kind, else by tag (emulator 7.5 GB, simulator 4.5, phone 3.5, other 3) | a busy node gets another job only if it fits in its free memory minus `mem_reserve_gb` (1.5); jobs handed out in the last 3 minutes count as already using theirs. No fixed limit on simulators or emulators; `max_jobs` is only a CPU-based upper bound |
| free disk on a node | `< 8 GB` | node cleanup: old job folders, package caches, then idle repo work trees, least recently used first, until 20 GB is free (`cleanup_target_disk_gb`); below 5 GB also caches under the node's home if that was not enough. At most hourly, every 10 minutes while the node is `disk-full` |
| finished job folders | 3 days | removed — results are fetched and deleted right away anyway |
| idle repo work trees | 3 days | removed — they only keep build caches for the next job in the same repo; a running job's tree is never touched |
| Xcode build caches (DerivedData) | with their work tree | Xcode keeps one per workspace path (4-8 GB for a Flutter app) and never removes it: it goes when its work tree goes, and gc drops the caches of workspaces that no longer exist (not those on an unmounted disk). The orchestrator's own machine gets the same disk cleanup as the nodes |
| job folder left running | 1 day | no `rc`, its process gone, nothing written for a day (a runner that died): removed, so it stops holding a job slot. A killed `bench --load` job's memory holder ends with it |
| runner service missing | — | re-registered (`ctl repair`) |
| free disk when a job starts | `< 2 GB` | job refused (exit 28) instead of filling the disk |
| free memory when a job starts | `< 12 %` | the node holds the job (never starts a second agent into swap); after 10 min the orchestrator moves it to another node |
| phones attached | — | `android-device` / `ios-device` jobs go only to nodes with a free phone of that kind, one job per phone |
| CPU load | 1-minute load above `max_load_per_cpu` (2) × cores | no new jobs, busy or idle (the load may be someone else's, e.g. CI); the node runner checks the same before starting one |
| CI runner jobs on a machine | a `Runner.Worker` process (a GitHub Actions runner starts one per job) | counted with the machine's metrics and shown apart from the queue's jobs (`top`, `status`, `insights`); a job kept off that machine by its load says so (`waits: … 1 CI job (runner-a, 2.8 cores) running there`). While one runs there: disk cleanup keeps the Xcode build caches (DerivedData) and says so, the idle node stops no simulator, emulator or build daemon (it looks again the next time it is idle), and the 20-minute idle simulator shutdown passes over the machine |
| simulators, emulators, build daemons left running | node idle | the node stops what its jobs started and only that: simulators and emulators that were not running when it got busy, and Gradle / Kotlin daemons whose environment carries a scaleout job id and no mark of CI (`GITHUB_ACTIONS`, a runner's work folder). A daemon whose environment cannot be read stays. `KEEP_DEVICES=1` in `node.conf` keeps everything |
| CPU units | node: `cpu_slots` from `scaleout bench` (M1 2, M4 3, M4 Pro 5); job: 2 for builds, test suites, simulators, emulators (guessed from tags and the task text), else 1, or `--cpu N` | a busy node gets another job only while its units are free, or while its load is below its core count (a heavy job in a quiet phase leaves room) |
| node too loaded to answer | `ctl metrics` times out, but it answered within `offline_grace_min` | `busy`, not offline: no new job, running jobs stay; offline only when it stays silent past the grace |

Change with `scaleout config KEY VALUE` (e.g. `scaleout config min_free_disk_gb 10`) or per node (`scaleout config --node build-01 max_jobs 1`).

### The orchestrator runs jobs too

`scaleout local on [--max-jobs N]` lets the orchestrator take jobs itself while it has room (same memory, CPU and unit
rules, and it is tried first); when it is busy, jobs go to nodes, and when nobody has room they wait in the queue.
It needs no node install and no SSH: its jobs run from `~/.local/state/scaleout/local`, repository jobs from a copy on
that disk reached by a plain path (the first job copies the repository once, later ones send only what changed).
`scaleout top` shows it as the `orchestrator` row. `scaleout local off` stops it (running jobs finish).
Its agent asks before commands outside the allow list (nodes run with `PERMISSION_MODE=bypass` in their `node.conf`), so it
passes over jobs that name Godot, .NET, Blender or an emulator, or carry an Android tag: those wait for a node. A job sent to
it with `-w orchestrator` still goes; `PERMISSION_MODE=bypass` in `~/.local/state/scaleout/local/node.conf` lets it take them.

macOS note: under launchd, a program that is not Apple's (Claude Code, Homebrew or uv Python, node) waits forever for a
privacy prompt when it touches an external disk, even through a work tree's `.git` link. That is why the daemon runs on
`/usr/bin/python3` and the orchestrator's own work stays on its internal disk. Keep the work folders of any launchd
service on the internal disk too.
Machine-wide cleanup (Docker prune, unavailable simulators) runs only when you ask: `scaleout cleanup NODE --deep`.

## Screenshots, videos, logs (artifacts)

Every job gets a folder on the node, named by the `SCALEOUT_ARTIFACTS` environment variable; the prompt tells the agent
to save screenshots, screen recordings, logs and reports there. When the job finishes the orchestrator fetches the folder
(`~/.local/state/scaleout/results/JOB/`, up to `max_artifacts_mb`) and lists the files under the answer.
`scaleout artifacts JOB [--to DIR]` prints or copies them, so the requesting session can show or post them.

## Node agent permissions

Node agents run headless (`claude -p`): they never wait for a permission prompt — anything outside the allow list is
refused at once and the agent works around it or reports it. `scaleout config --node NAME …` plus `ctl conf PERMISSION_MODE bypass`
on the node runs the agent with `--permission-mode bypassPermissions` (never asks); the deny list in
`~/.scaleout/settings/claude.json` (force pushes, protected branches, deploys, `rm -rf`, `sudo`, or any path you add)
still applies. macOS privacy permissions (Full Disk Access, Screen Recording, network volumes) cannot be granted by
software, not even root — click them once per node, or push a PPPC profile with an MDM when you run many nodes.

## Continue a session on another machine

`scaleout run --resume SESSION -w NODE -d DIR` continues a Claude Code session on a node, provided the node sees the same
folder and the same `~/.claude/projects` (e.g. SMB shares of the orchestrator mounted on the node). It refuses a session
written in the last 2 minutes, so two machines never write one transcript. Over a slow tunnel this is impractical; on a
LAN it works. For heavy work across many nodes, prefer normal jobs: each node works in its own folder.

## Real devices

Nodes count USB-attached phones (`adb devices`, `xcrun devicectl`) and report them in `scaleout status` (`A1 I1`).
Tag a job `android-device` or `ios-device` and it waits for a node with a free phone. Pairing a phone (USB debugging,
"Trust this computer", iOS Developer Mode) is a one-time step on the node. Real phones are also the cheapest way to make
small nodes useful: an Android emulator alone takes ~4.5 GB of RAM, a phone takes none.

## Sizing nodes

What one mobile job roughly needs (measured on Apple Silicon Macs running Flutter projects):

| part | memory |
|---|---|
| coding agent (Claude Code CLI) | 0.3–0.5 GB |
| Gradle / Xcode build | 2–3 GB |
| iOS Simulator | ~2 GB |
| Android emulator | ~4.5 GB |
| real phone | ~0 GB |

So an 8 GB node runs one job with a real phone (no emulator), a 16 GB node runs two or three, and the CPU becomes the
limit after that. 256 GB of disk is enough for Xcode, one simulator runtime, the Android SDK and caches (the node cleans
itself below 8 GB free). Start with `--max-jobs 1` on 8 GB nodes; the node's memory guard also holds extra jobs.

## Same tools on every node

```bash
scaleout provision NODE [--dry-run] [--flutter 3.35.6,3.41.9] [--android android-36] [--skip firebase]
```
Installs, without sudo and at this machine's versions: fvm and its Flutter versions, CocoaPods, Node.js, Firebase CLI,
Android SDK platforms (into an SDK whose licenses were accepted on the node), Java for Android builds. Things that need a
person are reported, not attempted: Homebrew itself (admin password), Xcode (Apple ID), Android license acceptance.

## Token saving
Every tool call re-reads the session's whole context from the cache, so tokens ≈ calls × context size, and cache reads
are usually over 95% of them. Claude Code auto-compacts near the model's full window (~967k on 1M-context models), so a
long session pays for 500k–1M on every step. One switch, for every session here and on every node:
```bash
scaleout tokens on [--window 300k] [--auto]   # off · status (default) · tune
```
- **Earlier compaction.** `CLAUDE_CODE_AUTO_COMPACT_WINDOW` goes into Claude Code's user settings here and on each node
  (`scaleout update` re-applies it to new nodes). Claude Code compacts about 35k below the window, and right after a
  compaction the context is already 90k–130k (tools, skills, memory files, the summary, files put back; from a 250k window
  up also what was said since a summary taken in advance), so a window under 200k makes a session compact again every few
  steps and costs more than it saves; 250k–300k cost about the same, and 300k compacts 40% less. `scaleout tokens` replays the
  last 24 h of requests at 150k–400k with what was measured here, and warns when the window is too small.
- **Nothing important lost to the summary.** Each session has two files in its folder (its worktree when it works in one
  under `.claude/worktrees/`), kept out of git through the local exclude: `.scaleout/notes-<session>.md`, the agent's own
  notes (it is told to keep them, and reminded once when the context nears the point where Claude Code compacts), and
  `.scaleout/ledger-<session>.md`, taken from the transcript with no model call (the task list, job ids, the user's latest
  messages word for word, files changed and read, recent commands). Right after the compaction both go back word for
  word, each through a `SessionStart` hook of its own: Claude Code takes up to 10,000 characters from one hook and turns a
  longer text into a 2 KB preview. A new session in the folder is told which notes other sessions left.
- **Working rules** for every new session (one task per session, long output to files, batched calls, verbose work to the
  pool), and forks are refused from sessions above `--fork-max` (100k): a fork re-reads the parent's whole context on
  every step. Node jobs get a short version through `--append-system-prompt`.
- **No skill list in node jobs** (about 11k tokens in every request of a job). Kept when the task names one of the node's
  skills, says "skill", or is about documents, charts or pages; `JOB_SKILLS=on` in `node.conf` keeps it always.
- **Checks on a cheaper model** (off by default): `scaleout config check_model claude-sonnet-5-5`. A job that says it changes no
  code and only runs tests, builds or E2E (or is sent with `--check`) gets `--model` and has to see a failure twice, with
  evidence, before reporting it; fixes, reviews and play tests stay on the node's own model (`--model default` forces that).
  It runs at `check_effort` (high unless set otherwise): a machine may set an effort for its own model only, and the other one
  would fall to its default. The session that looks into a failure records what it was, `scaleout check JOB real=1 false=0`, and `scaleout check` shows
  how many reported failures were real. When that model is limited or not available, the job runs again on the node's own.
- **Self-tuning (`--auto`).** Once a day the daemon replays the last 7 days at each window and charges every compaction
  what it costs, in cache reads at API prices: reading the context once more, writing the summary, putting the new context
  in the cache, and re-reading files the session had read before it (measured in the transcripts; assumed until three
  compactions are). It moves the window at most 50k a day toward the cheapest (within 3%, the one that compacts least),
  never under the context right after a compaction + 105k (at least 200k), up to 400k, and raises it when sessions compact
  again within 25 requests.
- **When it takes effect.** Running sessions take the window at once (Claude Code re-reads its settings). New hooks come
  with a new session, a restart or `/reload-plugins`; a session without them still gets its ledger and the reminder.

## Dashboard and Claude usage

```bash
scaleout top          # live: orchestrator + nodes (memory, swap, disk, load, jobs, phones), queue, recent jobs,
                      #   Claude sessions working now with their running subagents, tokens (subagents included)
scaleout usage        # Claude tokens of every machine (all sessions there): today / 7 / 30 days, the days as grass, jobs per machine
scaleout rename macbook studio   # your own name for a machine (orchestrator and node are roles); commands take either
scaleout insights     # last 7 days from the logs: strain and bottleneck per machine, waits and their reasons,
                      #   work outside the queue (CI jobs, commands run in sessions), parallel speed-up per day,
                      #   memory reserved vs used, failures by cause, and suggestions
scaleout unblock pc   # let a node's agent take jobs again after signing it in (a usage limit lifts by itself)
```
`top` has an **EFFICIENCY** panel: per machine how full each gate is (jobs / cap, load / 2× cores, memory), which one
binds, and its benchmark score scaled by the room it has left (live capacity); then the pool's use, why jobs wait and how
long they waited today.

**Work outside the queue.** A machine can be full with no job on it, because a GitHub Actions runner on it is building.
Each machine counts the CI jobs it runs now (its `Runner.Worker` processes with their runner names and CPU; GitHub is not
asked). `top` shows `ci2` (two jobs) next to the machine's state and a `◆ GitHub Actions` line per machine in WORK, `status` gets a
`ci` column, and `insights` has an **OUTSIDE THE QUEUE** block: about how long each machine ran CI jobs (from the 5-minute
samples) and the heavy commands sessions ran on this machine themselves. With no CI job running, every view looks as
before. Nodes older than 0.9.22 and Windows nodes report none.

**Not lost, not stuck.** A job whose node stops reporting is retried elsewhere; one whose agent hit a usage limit or lost its
login is moved to another machine and that agent is skipped until the limit resets (`scaleout status` shows it). Claude
sessions collect with `scaleout wait <id> -m 0` in the background, so every handed-off job shows in Claude Code's task list
and notifies when it ends.

**Logs that clean themselves.** The daemon samples every machine every 5 minutes and writes one line per finished job
(`~/.local/state/scaleout/log/jobs.jsonl`). Every 6 hours it drops finished jobs older than `keep_job_days` (3) with their
answers and artifacts, trims the job log to `log_days` (90) and the samples to `history_days` (30), and caps its own log;
the orchestrator's idle work trees go sooner when its disk runs low. `scaleout gc` does it now.
`top` reads only what the daemon already collected (no SSH of its own) and sleeps between refreshes, so it costs almost no
CPU. Tokens of this machine come from `~/.claude/projects/*/*.jsonl`, read incrementally (only new lines). Work done by a
node comes from each finished job's own report (tokens, cost, turns, busy time).

## Benchmark, load test, memory tuning

How much did that second-hand machine add? Every node gets a score; **100 = one M1 Mac mini with 8 GB running one mobile
job (agent + build + test) at a time.** `scaleout add` benchmarks new nodes automatically.

```bash
scaleout add m1-b alice@192.168.1.31 --price 200000   # what you paid (any currency)
#   m1-b added 100 points for 200,000 -> 5.0 points per 10k
#   pool score 300  (was 200, +100, 1.50x)
scaleout bench            # re-score all nodes: CPU (1 core / all cores), memory, disk -> job slots and score
scaleout bench --load     # load test: synthetic build jobs through the real scheduler, timed end to end
scaleout bench --history  # how the pool grew
scaleout stats            # real jobs per node: done, failed, run and wait times, memory per job
scaleout tune [--apply]   # max_jobs from the measured CPU slots (the daemon does this daily)
```

- **Score** = job slots × speed. Slots = min(memory slots, CPU slots): one mobile job needs ~3.5 GB on top of ~3 GB for the OS;
  CPU slots grow with all-core speed. Speed counts only the CPU part of a job (~40 %) — the rest is waiting for the model.
- **Load test** jobs hold ~2.5 GB, alternate waits with 4-core build bursts and write 512 MB, so slots, memory guard, dispatch
  latency and CPU contention all show up. Load score 100 = one M1 8 GB working through the same jobs one at a time.
  The synthetic jobs use no agent account.
- **Tuning.** `tune` sets `max_jobs` to the CPU slots `scaleout bench` measured. Memory is not part of it: every job is
  checked against the node's free memory when it is handed out (learned per node and job kind from the peak memory the
  runner records), so a few heavy simulator jobs do not stop small jobs from running side by side. A node bench has not
  measured falls back to `(memory - idle use - 1 GB) / p90(memory per job)` once it has 5 finished jobs. Nodes added with
  an explicit `--max-jobs` are never changed.

## Machine specs

Free % says where there is room, not how fast a job runs there: a busy graphics card can still beat an idle built-in one, and
16 threads at full load leave a new job less than 8 idle ones. So placing also weighs what each machine is built from:

```bash
scaleout spec                       # CPU 1-core / all cores, graphics TFLOPS and memory, RAM kind · speed · GB/s, disk MB/s
scaleout spec --refresh             # read the parts from the machines again (the daemon does this once a day)
scaleout spec --for "Blender render of the hero shot"   # what kind of job that is, its speed on each machine now, where it goes
```

```
Ryzen 7 5700X PC     CPU 1-core 1.00x · all 2.24x (16 threads) · GPU GTX 1070 Ti 8.2 TF 8 GB · RAM 31 GB DDR4-3200 x2 51.2 GB/s · disk 1236 MB/s
MacBook Pro M1 2020  CPU 1-core 1.00x · all 1.25x (8 threads) · GPU Apple M1 8-core 2.6 TF · RAM 16 GB LPDDR4 68 GB/s · disk 444 MB/s
```

- **Where the numbers come from.** CPU and disk are measured (`scaleout bench`). Memory kind, speed and modules and the
  graphics card are read from the machine (`ctl spec`: `udevadm` / `nvidia-smi` on Linux, `system_profiler` on macOS, no root),
  then looked up: a card's TFLOPS by its name, Apple silicon by chip and GPU cores, memory GB/s = speed × 8 bytes × channels
  (two modules side by side on a desktop board). A part the tables do not know: `scaleout config gpu_tflops 12 --node NAME`
  (also `mem_gbps`, `mem_channels`).
- **What a job leans on**, read from its tags and task (sentences that say not to do something do not count):
  graphics work (renders, captures, `xvfb`, Blender, tag `gpu`) — graphics 60 %, all cores 25 %, memory 15 %;
  builds and tests — all cores 65 %, one core 10 %, memory 15 %, disk 10 %; light work (research, writing) — mostly one core.
- **Speed now** = for each part, what the machine has × the share left beside the work already there (CPU and memory: its
  threads against load plus the new job's threads; graphics: how busy the card is), against the pool's best. It adds up to
  60 points for graphics work, 45 for builds, 15 for light work, against the strain score above. A graphics job whose card is
  full (95 % busy or 90 % of its memory) waits or goes elsewhere. Each job's history says why it went where it went (`placed`).
- `scaleout status` keeps showing free % and adds one spec line per machine.

## Machine guides
Some things are done differently on one machine: which binary uses its graphics card, how many captures fit at once, a flag
an emulator needs. Write that down once, on the orchestrator:

```bash
scaleout guide build-01 -f gpu.md            # save it (`-f -` = stdin, `--off` removes it); kept in ~/.config/scaleout/guides/
scaleout guide build-01 --for "run the E2E"  # what a job with this text would be told right now
scaleout guide                               # the machines that have one
```

````markdown
GTX 1070 Ti, 8 GB. Rendering goes to the card, not the CPU.

## Android emulator
<!-- needs: gpu -->
<!-- when: emulator|apk|e2e -->
Start it with `-gpu host`.
````

When a job is handed over, scaleout looks at the machine as it is at that moment and adds to the task: the text before the
first `##`, and each section whose `when` words are in the task (no `when` = always) and whose `needs` tags the machine has
right now. A section that fits but whose tag is missing (a broken driver) is named as not possible. The rest is named with the
path of the whole guide on the machine, `~/.scaleout/guide.md`. Two more notes decide where a job goes:

- `<!-- here: godot+screenshot|blender -->`: a task with one of these words runs on this machine only, as if it had been sent with `-w` (`-w` and tags of its own come first). `a+b` = both words somewhere in the task (in `when` too): keep it to what really must run there, and let [specs](#machine-specs) place the rest.
- `<!-- wait: 20 -->` with it: it waits up to 20 minutes for room here, then any machine may take it, this one first.

A job that will use the graphics card (`--tags gpu`, graphics work by its words, or a section with `needs: gpu` fits it) is not added to a machine whose card is
full (95% busy, or 90% of its memory) while other jobs run there; `scaleout jobs` shows `waits: … GPU full`.

New Claude Code sessions on the orchestrator get the first
paragraph and the section titles, so they know where to send what. Guides are yours: they are not part of this repository.

## Skills sync

`~/.claude/skills`, `~/.claude/agents` and `~/.claude/commands` on the orchestrator are copied to nodes automatically before a
dispatch whenever they changed (content hash), or on demand with `scaleout sync-skills`. Edit the list in
`~/.config/scaleout/config.json` → `skills.paths`, or turn it off with `"auto": false`.

## Working on orchestrator folders

`--sync DIR` streams `DIR` (minus `node_modules`, `build`, `.gradle`, `.dart_tool`) to a fresh folder on the node, runs the job
there, then streams the folder back into `DIR`. It works for every node OS and survives flaky Wi-Fi.
A live network mount is possible too (share the folder over SMB and mount it on the nodes), but builds over SMB are slow and
break when the link drops, so the pool does not depend on it.

## GitHub Actions runners

Put self-hosted runners on nodes (uses your `gh` login; needs admin on the org/repo):

```bash
scaleout runner add build-01 --org my-org --labels scaleout,linux,x64
scaleout runner ls --org my-org
scaleout runner remove build-01 --org my-org
```
Runners live in `~/.scaleout/gh-runners/` on the node and run as the node user (launchd / systemd --user).
The jobs a runner takes are outside scaleout's queue (any GitHub Actions runner on the machine, not only these):
`scaleout top` shows them (`ci2` on the machine's row), and while one runs scaleout leaves that machine's Xcode build caches, simulators,
emulators and build daemons alone (see [Resource guard](#resource-guard--self-healing)).

## Security

- Orchestrator → node: a dedicated key `~/.ssh/scaleout_ed25519`. Host keys are pinned at enrollment (`HostKeyAlias scaleout-NAME`).
- Node → orchestrator (tunnels only): the node key is added with `restrict,port-forwarding,permitlisten="localhost:PORT",command=…` — it can open its tunnel and nothing else.
- Invite keys: `restrict,command="scaleout _enroll NAME"`, single use, expiring.
- Jobs run with the node user's rights. For Claude Code, `~/.scaleout/settings/claude.json` allows edits, git, package managers and read-only tools, and **denies** force pushes, pushes to `main`/`master`/`dev`/`release*`, `gh pr merge`, workflow runs, releases, `rm -rf`, `sudo` and common deploy commands. Edit it per node; upgrades keep your copy.
- Treat nodes as trusted machines on a trusted network: an agent with shell access can do whatever the node user can.

## Command reference

```
scaleout init [--tunnel-host H] [--tunnel-proxy CMD] [--lan IP] [--user U]
scaleout add NAME user@host | --ssh ALIAS   [--dir D] [--max-jobs N] [--agent A] [--tags a,b] [--no-tunnel] [--no-test]
scaleout invite NAME [--os unix|windows] [--hours 24] [--serve MIN] [--no-prep] [--autologin] [--dir D] [--max-jobs N] [--agent A] [--tags a,b]
scaleout rename NAME [NEW]                     # your own name for a machine (orchestrator and node are roles); commands take either
scaleout remove NAME · nodes · status [NAME…] · doctor NAME · update [NAME…] · local on|off [--max-jobs N]
scaleout submit|run [-f FILE] [-w NODE] [-a AGENT] [-d DIR] [--sync DIR] [--repo DIR [--apply]] [--tags a,b] [--mem GB] [--cpu N] [--timeout MIN]
scaleout wait|result|logs|cancel JOB · jobs [-n N] · gc
scaleout check [JOB real=N false=N missed=N]      # checks the check model ran: were the failures it reported real?
scaleout exec NAME -- CMD · cleanup [NAME…] [--aggressive|--deep] · sync-skills [NAME…]
scaleout config [KEY [VALUE]] [--node NAME] · tick · daemon · install-daemon
scaleout spec [NAME…] [--refresh] [--for TEXT [--tags a,b]]   # what each machine is built from, and where a job like TEXT would go
scaleout runner add|remove|ls [NAME] --org ORG|--repo OWNER/REPO [--labels L] [--runner-name N]
```

## Troubleshooting

| symptom | fix |
|---|---|
| node `offline` | asleep or off. Keep nodes plugged in and awake (macOS: *Battery → Prevent automatic sleeping on power adapter*). |
| node `runner-down` | the orchestrator re-registers it within 10 min, or run `scaleout update NAME`. |
| agent says "not logged in" | sign in to the agent **on the node** (run `claude` there once). |
| job fails at once with rc 28 | node disk almost full → `scaleout cleanup NAME --aggressive`. |
| tunnel never comes up | read `~/.scaleout/tunnel.log` on the node; the LAN route still works when the node is home. |
| pasted commands break | chat apps can turn spaces into non-breaking spaces; invites are one base64 line for that reason. |
| same Wi-Fi, but nodes cannot reach each other (no ping) | the router isolates Wi-Fi clients ("AP / client isolation"). Turn it off, plug the machines into the router or a switch with Ethernet, or use a tunnel / Tailscale (`scaleout add NAME user@100.x.y.z`). |
| a macOS service fails with "Operation not permitted" | launchd services cannot read external USB disks. Keep `--dir`, toolchains and caches on the internal disk. |

## Bonus: relocate heavy folders to another disk

`tools/relocate.sh` moves folders (workspaces, build caches) to another disk and leaves a symlink, so every path keeps working.
It copies first, swaps in seconds, and adds Claude Code project-history aliases for the new real path.

```bash
tools/relocate.sh copy /Volumes/BigSSD ~/workspace ~/.gradle    # 1) copy while you keep working
tools/relocate.sh swap /Volumes/BigSSD ~/workspace ~/.gradle    # 2) quick re-sync, then swap to a symlink
tools/relocate.sh back ~/workspace                              # undo
```
Use `KEEP_OLD=1` when the folder is the current directory of a running program (the old copy is kept aside instead of deleted).

**macOS caveat:** background services (launchd: CI runners, scheduled scripts, this tool's node runner) get
"Operation not permitted" on external USB disks. Only move folders that are used interactively (old projects, archives,
backups). `relocate.sh` skips folders it sees in a LaunchAgent and known toolchains/caches (`FORCE=1` overrides).

## Development

```bash
python3 tests/test_orchestrator.py    # end-to-end with two fake nodes: dispatch, results, failures, stalls, offline retry, disk guard, --sync
```
Contributions welcome — especially Linux and Windows node testing. MIT licensed.

한국어 안내: [README.ko.md](README.ko.md)
