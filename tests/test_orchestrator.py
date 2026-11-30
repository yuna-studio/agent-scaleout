#!/usr/bin/env python3
"""End-to-end tests without SSH or real agents.

Two fake nodes are real node/unix scripts living in temp HOME folders; the orchestrator's Node.ctl/route are
patched to call those scripts locally. A stub `claude` echoes the prompt (or sleeps, to simulate a hang).
Run: python3 tests/test_orchestrator.py
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="scaleout-test-"))
os.environ["SCALEOUT_CONF"] = str(TMP / "conf")
os.environ["SCALEOUT_STATE"] = str(TMP / "state")
os.environ["SCALEOUT_KEY"] = str(TMP / "key")
# CI jobs and build daemons really running on this machine must not decide these tests (nor be stopped by them): the scripts
# look for these names instead of Runner.Worker and GradleDaemon|KotlinCompileDaemon
os.environ["SCALEOUT_CI_PROC"] = "ScaleoutFakeCI"
os.environ["SCALEOUT_DAEMON_RE"] = "ScaleoutFakeDaemon"
spec = importlib.util.spec_from_file_location("scaleout", ROOT / "orchestrator" / "scaleout.py")
so = importlib.util.module_from_spec(spec)
spec.loader.exec_module(so)  # type: ignore[union-attr]
so.SSH_CONFIG = TMP / "ssh_config"
so.AUTH_KEYS = TMP / "authorized_keys"
so.KNOWN_HOSTS = TMP / "known_hosts"

STUB = """#!/bin/bash
p="$(head -n1)"; cat >/dev/null
case "$p" in *HANG*) sleep 600;; *FAIL*) echo "boom" >&2; exit 3;; esac
printf '{"result":"done: %s on %s","is_error":false}' "$p" "$(basename "$HOME")"
"""


def make_node(name: str) -> Path:
    h = TMP / name
    b = h / ".scaleout"
    (b / "bin").mkdir(parents=True)
    for d in ("queue", "jobs", "work", "settings"):
        (b / d).mkdir()
    shutil.copy(ROOT / "node/unix/ctl.sh", b / "bin/ctl")
    shutil.copy(ROOT / "node/unix/runner.sh", b / "bin/runner.sh")
    shutil.copy(ROOT / "node/unix/usage.py", b / "bin/usage.py")
    (b / "node.conf").write_text(f"NAME={name}\nWORK_ROOT=~/work\nMAX_JOBS=1\nAGENT=claude\nMIN_FREE_GB=0\nMIN_FREE_MEM_PCT=0\nRUNNER=manual\nDEVICE_SCAN=off\nLINGER_S=0\nKEEP_DEVICES=1\n")
    (b / "devices.cache").write_text('{"android":0,"ios":0}')
    (h / ".local/bin").mkdir(parents=True)
    (h / ".local/bin/claude").write_text(STUB)
    for f in (b / "bin/ctl", b / "bin/runner.sh", h / ".local/bin/claude"):
        f.chmod(0o755)
    return h


HOMES = {}
OFFLINE = set()
RUNNERS = []


ORIG_CTL = so.Node.ctl


def fake_ctl(self, verb, *args, input=None, timeout=60):
    if self.local:   # the orchestrator's own executor runs for real (in the test state folder)
        return ORIG_CTL(self, verb, *args, input=input, timeout=timeout)
    if self.name in OFFLINE:
        return subprocess.CompletedProcess([], 255, b"", b"unreachable")
    h = HOMES[self.name]
    env = dict(os.environ, HOME=str(h), PATH=f"{h}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    r = subprocess.run(["bash", str(h / ".scaleout/bin/ctl"), verb, *args], input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    if verb == "submit":  # the node's service manager would start the runner now
        RUNNERS.append(subprocess.Popen(["bash", str(h / ".scaleout/bin/runner.sh")], env=env, start_new_session=True))
    return r


so.Node.ctl = fake_ctl
so.Node.route = lambda self, fresh=False: None if self.name in OFFLINE else "local"


def fake_ci(runner: str = "fake-runner", bin_dir: str = "bin"):
    """A process that looks like a CI runner's job: <runner>/<bin>/<its name>, as a GitHub Actions runner starts one
    Runner.Worker per job. A link to sleep: the process takes the link's name (a copy of a system program is killed on macOS)."""
    d = TMP / "ci" / runner / bin_dir
    d.mkdir(parents=True, exist_ok=True)
    exe = d / os.environ["SCALEOUT_CI_PROC"]
    if not exe.exists():
        os.symlink(shutil.which("sleep"), exe)
    p = subprocess.Popen([str(exe), "300"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.4)
    if p.poll() is not None:
        raise unittest.SkipTest("this machine's sleep does not run under another name")
    return p


def stop(*procs):
    for p in procs:
        p.kill()
        p.wait()
    time.sleep(0.2)


def settle(seconds=8):
    end = time.time() + seconds
    while time.time() < end and any(p.poll() is None for p in RUNNERS):
        time.sleep(0.3)


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = so.load_cfg()
        cfg["orchestrator"] = {"user": "me", "lan": "127.0.0.1", "tunnel": {}}
        cfg["defaults"].update({"metrics_ttl_s": 0, "min_free_disk_gb": 0, "min_free_mem_pct": 0, "cleanup_below_disk_gb": 0, "stall_min": 1, "offline_grace_min": 0, "auto_tune": False,
                                "mem_reserve_gb": -1000, "reap_idle_min": 0, "max_load_per_cpu": 1000})
        # reap 0: never touch this host's real simulators; reserve and load: this host's real memory and CPU must not decide these tests (test_97 checks them)
        cfg["skills"]["auto"] = False
        for n in ("n1", "n2"):
            HOMES[n] = make_node(n)
            cfg["nodes"][n] = {"os": "Darwin", "user": "me", "lan": "x", "max_jobs": 1, "agent": "claude", "tags": [n]}
        so.save_cfg(cfg)

    def test_1_metrics(self):
        m = so.refresh_metrics(so.load_cfg(), max_age=0)
        for n in ("n1", "n2"):
            self.assertTrue(m[n]["online"], m[n])
            self.assertIn("claude", m[n]["agents"])
            self.assertGreaterEqual(m[n]["disk_free_gb"], 1)

    def test_2_spread_and_collect(self):
        cfg = so.load_cfg()
        ids = [so.submit_job(cfg, f"task-{i}") for i in range(3)]
        so.tick()
        nodes = {so.load_job(i)["node"] for i in ids if so.load_job(i)["status"] == "dispatched"}
        self.assertEqual(nodes, {"n1", "n2"}, "two nodes with max_jobs=1 should each get one job")
        for _ in range(6):
            settle()
            so.tick()
            if all(so.load_job(i)["status"] == "done" for i in ids):
                break
        for i in ids:
            rc, text = so.job_output(so.load_job(i))
            self.assertEqual(rc, 0, text)
            self.assertTrue(text.startswith("done: task-"), text)
        # finished job folders are removed from the nodes (disk recovery)
        for h in HOMES.values():
            self.assertEqual([p.name for p in (h / ".scaleout/jobs").iterdir()], [])

    def test_3_failure_reported(self):
        cfg = so.load_cfg()
        jid = so.submit_job(cfg, "please FAIL", node="n1")
        for _ in range(5):
            so.tick(); settle()
            if so.load_job(jid)["status"] in ("done", "failed"):
                break
        so.tick()
        j = so.load_job(jid)
        self.assertEqual(j["status"], "failed")
        rc, text = so.job_output(j)
        self.assertEqual(rc, 1)
        self.assertIn("boom", text)

    def test_4_stall_is_retried_elsewhere(self):
        cfg = so.load_cfg()
        jid = so.submit_job(cfg, "HANG forever", tags=["n1"])
        so.tick()
        self.assertEqual(so.load_job(jid)["node"], "n1")
        time.sleep(2)
        # simulate a crashed runner: kill everything, age the heartbeat
        for p in RUNNERS:
            try:
                os.killpg(p.pid, 9)
            except ProcessLookupError:
                pass
        hb = HOMES["n1"] / ".scaleout/jobs" / jid / "heartbeat"
        old = time.time() - 600
        os.utime(hb, (old, old))
        cfg = so.load_cfg(); cfg["nodes"]["n2"]["tags"] = ["n1", "n2"]; so.save_cfg(cfg)   # let n2 take it
        (HOMES["n2"] / ".local/bin/claude").write_text(STUB.replace("*HANG*) sleep 600;;", "*HANG*) ;;"))
        so.tick()
        j = so.load_job(jid)
        self.assertEqual(j["attempts"], 1)
        self.assertTrue(any(h["event"] == "retry" and "stalled" in h.get("why", "") for h in j["history"]), j["history"])
        for _ in range(5):
            settle(); so.tick()
            if so.load_job(jid)["status"] == "done":
                break
        j = so.load_job(jid)
        self.assertEqual((j["status"], j["node"]), ("done", "n2"), j)
        so.tick()  # orphan on n1 cleaned
        self.assertFalse((HOMES["n1"] / ".scaleout/jobs" / jid).exists())

    def test_5_offline_node_jobs_move(self):
        cfg = so.load_cfg()
        cfg["nodes"]["n2"]["tags"] = ["n2"]; so.save_cfg(cfg)
        (HOMES["n1"] / ".local/bin/claude").write_text(STUB.replace("*HANG*) sleep 600;;", "*HANG*) sleep 30;;"))
        jid = so.submit_job(cfg, "HANG a bit", node="n1")
        so.tick()
        self.assertEqual(so.load_job(jid)["status"], "dispatched")
        OFFLINE.add("n1")
        j = so.load_job(jid); j["last_seen"] -= 3600; so.save_job(j)
        so.tick()
        j = so.load_job(jid)
        self.assertEqual(j["status"], "queued", j)
        self.assertIn("offline", j["history"][-1]["why"])
        OFFLINE.discard("n1")
        so.load_cfg()
        for p in RUNNERS:
            try:
                os.killpg(p.pid, 9)
            except ProcessLookupError:
                pass
        so.cmd_cancel(type("A", (), {"job": jid})())

    def test_6_full_disk_node_is_skipped(self):
        cfg = so.load_cfg()
        cfg["defaults"]["min_free_disk_gb"] = 10 ** 6
        so.save_cfg(cfg)
        jid = so.submit_job(cfg, "anything")
        so.tick()
        self.assertEqual(so.load_job(jid)["status"], "queued")
        st = json.loads((TMP / "state/nodes/n1.json").read_text())
        self.assertEqual(so.node_health(cfg, "n1", st), "disk-full")
        cfg["defaults"]["min_free_disk_gb"] = 0
        so.save_cfg(cfg)
        so.cmd_cancel(type("A", (), {"job": jid})())

    def test_7_sync_folder_round_trip(self):
        src = TMP / "project"
        src.mkdir()
        (src / "input.txt").write_text("hello")
        (HOMES["n2"] / ".local/bin/claude").write_text('#!/bin/bash\ncat > /dev/null; cp input.txt output.txt; echo \'{"result":"copied"}\'\n')
        cfg = so.load_cfg()
        jid = so.submit_job(cfg, "copy", node="n2", sync=str(src))
        for _ in range(6):
            so.tick(); settle()
            if so.load_job(jid)["status"] == "done":
                break
        so.tick()
        self.assertEqual(so.load_job(jid)["status"], "done")
        self.assertEqual((src / "output.txt").read_text(), "hello")

    def test_8_job_held_by_busy_node_moves(self):
        settle(30)   # runners left by earlier tests must be gone, or two runners can take the same job on n2
        conf = HOMES["n1"] / ".scaleout/node.conf"
        orig = conf.read_text()
        conf.write_text(orig.replace("MIN_FREE_MEM_PCT=0", "MIN_FREE_MEM_PCT=101"))   # n1 "never has enough memory"
        for h in HOMES.values():
            (h / ".local/bin/claude").write_text(STUB)
        cfg = so.load_cfg()
        cfg["nodes"]["n2"]["tags"] = ["n1", "n2"]; so.save_cfg(cfg)
        jid = so.submit_job(cfg, "held", tags=["n1"])
        cfg["nodes"]["n2"]["tags"] = ["n2"]; so.save_cfg(cfg)   # first dispatch can only go to n1
        so.tick()
        self.assertEqual(so.load_job(jid)["node"], "n1")
        time.sleep(3)
        self.assertEqual(json.loads(fake_ctl(so.Node("n1", so.load_cfg()), "state", jid).stdout)["state"], "queued")
        j = so.load_job(jid); j["dispatched_at"] -= 3600; so.save_job(j)
        cfg = so.load_cfg(); cfg["nodes"]["n2"]["tags"] = ["n1", "n2"]; so.save_cfg(cfg)
        so.tick()
        j = so.load_job(jid)
        self.assertTrue(any(h["event"] == "moved" for h in j["history"]), j["history"])
        self.assertEqual(j["attempts"], 0, "a job that never started is moved, not counted as a failure")
        for _ in range(5):
            so.tick(); settle()
            if so.load_job(jid)["status"] == "done":
                break
        self.assertEqual((so.load_job(jid)["status"], so.load_job(jid)["node"]), ("done", "n2"))
        conf.write_text(orig)
        cfg = so.load_cfg(); cfg["nodes"]["n2"]["tags"] = ["n2"]; so.save_cfg(cfg)

    def test_9_real_device_jobs(self):
        settle()   # runners left by earlier tests must be gone, or n2 still looks busy
        (HOMES["n2"] / ".scaleout/devices.cache").write_text('{"android":1,"ios":0}')
        (HOMES["n2"] / ".local/bin/claude").write_text(STUB.replace("*HANG*) sleep 600;;", "*HANG*) sleep 4;;"))
        cfg = so.load_cfg()
        a = so.submit_job(cfg, "HANG on phone", tags=["android-device"])
        b = so.submit_job(cfg, "second phone job", tags=["android-device"])
        c = so.submit_job(cfg, "needs an iPhone", tags=["ios-device"])
        for _ in range(5):
            so.tick()
            if so.load_job(a)["status"] in ("dispatched", "running"):
                break
            time.sleep(1)
        if so.load_job(a)["status"] not in ("dispatched", "running"):   # debug aid
            cfg2 = so.load_cfg(); st = json.loads((TMP / "state/nodes/n2.json").read_text())
            print("\nDEBUG n2", so.node_health(cfg2, "n2", st), {k: st.get(k) for k in ("devices", "running", "queued", "os", "agents")}, cfg2["nodes"]["n2"])
            print("DEBUG jobs", [(x["id"][-4:], x["status"], x.get("node"), x.get("tags")) for x in so.all_jobs() if x["status"] in ("queued", "dispatched", "running")])
        self.assertIn(so.load_job(a)["status"], ("dispatched", "running"))
        self.assertEqual(so.load_job(a)["node"], "n2")
        self.assertEqual(so.load_job(b)["status"], "queued", "one job per attached phone")
        self.assertEqual(so.load_job(c)["status"], "queued", "no node has an iPhone")
        self.assertIn("lacks ios-device", so.load_job(c).get("wait", ""), "a waiting job says why")
        for _ in range(8):
            settle(); so.tick()
            if so.load_job(b)["status"] == "done":
                break
        self.assertEqual((so.load_job(a)["status"], so.load_job(b)["status"], so.load_job(b)["node"]), ("done", "done", "n2"))
        so.cmd_cancel(type("A", (), {"job": c})())
        self.assertEqual(so.fmt_devices({"devices": {"android": 1, "ios": 2}}), "A1 I2")

    def test_95_bench_and_tune(self):
        self.assertEqual(so.bench_score({"single_mbps": 55, "multi_mbps": 230, "mem_total_gb": 8})["score"], 100)
        self.assertEqual(so.bench_score({"single_mbps": 55, "multi_mbps": 230, "mem_total_gb": 16})["score"], 200)
        self.assertEqual(so.bench_score({"single_mbps": 55, "multi_mbps": 230, "mem_total_gb": 4})["slots"], 0)
        so.run_bench(["n1", "n2"])
        h = so.bench_history()[-1]
        self.assertEqual(set(h["nodes"]), {"n1", "n2"})
        self.assertGreater(h["total"], 0)
        # five finished jobs that each added 4 GB -> a 16 GB node with 3 GB idle fits 3 of them
        cfg = so.load_cfg()
        st = json.loads((TMP / "state/nodes/n1.json").read_text()); st.update({"mem_total_gb": 16, "idle_used_gb": 3}); so.write_json(TMP / "state/nodes/n1.json", st)
        for i in range(5):
            jid = so.submit_job(cfg, f"m{i}", node="n1")
            j = so.load_job(jid); j.update({"status": "done", "node": "n1", "mem_mb": 4096, "finished_at": so.now()}); so.save_job(j)
        h["nodes"]["n1"]["cpu_slots"] = 99; so.write_json(TMP / "state/bench.json", [h])
        so.tune(so.load_cfg(), apply=True, quiet=True)
        self.assertEqual(so.load_cfg()["nodes"]["n1"]["max_jobs"], 3)
        self.assertIn("MAX_JOBS=3", (HOMES["n1"] / ".scaleout/node.conf").read_text())
        # measured CPU slots set the ceiling: heavy jobs (7 GB p90) must not pin a 16 GB, 2-slot node to one job,
        # since every job's memory is checked when it is handed out
        for i in range(5):
            jid = so.submit_job(cfg, f"h{i}", node="n1")
            j = so.load_job(jid); j.update({"status": "done", "node": "n1", "mem_mb": 7 * 1024, "finished_at": so.now()}); so.save_job(j)
        h["nodes"]["n1"]["cpu_slots"] = 2; so.write_json(TMP / "state/bench.json", [h])
        so.tune(so.load_cfg(), apply=True, quiet=True)
        self.assertEqual(so.load_cfg()["nodes"]["n1"]["max_jobs"], 2)
        cfg = so.load_cfg(); cfg["nodes"]["n1"]["max_jobs"] = 1; cfg["nodes"]["n1"]["max_jobs_fixed"] = True; so.save_cfg(cfg)
        so.tune(so.load_cfg(), apply=True, quiet=True)
        self.assertEqual(so.load_cfg()["nodes"]["n1"]["max_jobs"], 1, "hand-set max_jobs is never changed")

    def test_96_repo_mode(self):
        repo = TMP / "repo"
        repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        (repo / "a.txt").write_text("one\n"); g("add", "a.txt"); g("commit", "-qm", "init")
        (repo / "b.txt").write_text("uncommitted, untracked\n")          # must reach the node and must not come back as a change
        (HOMES["n2"] / ".local/bin/claude").write_text('#!/bin/bash\ncat >/dev/null; test -f b.txt || exit 7; echo two >> a.txt; echo new > c.txt; echo \'{"result":"edited"}\'\n')
        cfg = so.load_cfg()
        jid = so.submit_job(cfg, "edit files", node="n2", repo=str(repo), apply=True)
        self.assertEqual(g("status", "--porcelain").stdout.decode().strip(), "?? b.txt", "snapshot must not touch the user's index or files")
        for _ in range(8):
            so.tick(); settle()
            if so.load_job(jid)["status"] in ("done", "failed"):
                break
        so.tick()
        j = so.load_job(jid)
        self.assertEqual(j["status"], "done", j)
        self.assertEqual(j.get("repo_branch"), f"scaleout/{jid}", j)
        self.assertTrue(j.get("repo_applied"), j)
        self.assertEqual((repo / "a.txt").read_text(), "one\ntwo\n")
        self.assertEqual((repo / "c.txt").read_text(), "new\n")
        changed = g("diff", "--name-only", j["repo_base"], j["repo_branch"]).stdout.decode().split()
        self.assertEqual(sorted(changed), ["a.txt", "c.txt"])
        self.assertIn("[repo] result branch", so.repo_text(j))
        # the work tree on the node is unlocked and keeps ignored files between jobs
        self.assertEqual(list((HOMES["n2"] / ".scaleout/repos").glob("*.lock")), [])

    def test_96b_orchestrator_runs_jobs_itself(self):
        """`scaleout local on`: this machine runs jobs itself from a local copy on its own disk (no SSH, no node install)."""
        repo = TMP / "repo-local"
        repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        (repo / "a.txt").write_text("one\n"); g("add", "a.txt"); g("commit", "-qm", "init")
        (repo / "b.txt").write_text("uncommitted\n")
        agent = TMP / "local-agent.sh"
        agent.write_text('#!/bin/bash\ncat >/dev/null; test -f b.txt || exit 7; test -n "$SCALEOUT_JOB_ID" || exit 8; echo two >> a.txt; echo \'{"result":"edited here"}\'\n')
        so.cmd_local(argparse.Namespace(action="on", max_jobs=1))
        lh = so.local_home()
        (lh / "node.conf").write_text(f"NAME=orchestrator\nRUNNER=manual\nKEEP_DEVICES=1\nMAX_JOBS=1\nAGENT=custom\nAGENT_CMD='bash {agent}'\n"
                                      "MIN_FREE_GB=0\nMIN_FREE_MEM_PCT=0\nMAX_LOAD_PER_CPU=1000\nDEVICE_SCAN=off\nLINGER_S=0\n")
        (lh / "devices.cache").write_text('{"android":0,"ios":0}')
        cfg = so.load_cfg()
        try:
            self.assertTrue(json.loads((lh / "settings/claude.json").read_text())["permissions"]["deny"][-1].startswith("Edit("))
            jid = so.submit_job(cfg, "edit here", node=so.LOCAL, repo=str(repo))
            for _ in range(30):
                so.tick(); time.sleep(1)
                if so.load_job(jid)["status"] in ("done", "failed"):
                    break
            so.tick()
            j = so.load_job(jid)
            self.assertEqual(j["status"], "done", j)
            self.assertEqual(j.get("repo_branch"), f"scaleout/{jid}", j)
            self.assertEqual(g("diff", "--name-only", j["repo_base"], j["repo_branch"]).stdout.decode().split(), ["a.txt"])
            self.assertEqual((repo / "a.txt").read_text(), "one\n", "without --apply the user's files stay as they were")
            self.assertTrue(list(lh.glob("repos/*.git")), "a copy on this machine's disk, reached by path")
            self.assertEqual(list(lh.glob("repos/*.lock")), [])
            self.assertEqual(g("worktree", "list").stdout.decode().count("\n"), 1, "the user's repository gets no work trees")
            # off: it takes no more jobs
            so.cmd_local(argparse.Namespace(action="off", dir=None, max_jobs=0))
            self.assertNotIn(so.LOCAL, so.load_cfg()["nodes"])
        finally:
            cfg = so.load_cfg()
            cfg["nodes"].pop(so.LOCAL, None)
            so.save_cfg(cfg)

    def test_97_memory_admission(self):
        cfg = so.load_cfg()
        cfg["nodes"] = {"big": {"max_jobs": 8, "tags": ["emulator"], "agent": "claude"}}
        cfg["defaults"]["mem_reserve_gb"] = 1.5
        st = {"online": True, "mem_total_gb": 16, "mem_free_pct": 30, "disk_free_gb": 50, "runner": True,
              "agents": ["claude"], "os": "Darwin", "cpus": 8, "load": 0}
        emu, plain = {"tags": ["emulator"], "agent": "default"}, {"tags": [], "agent": "default"}
        self.assertEqual(so.job_mem_gb(emu, "big"), 7.5)
        # busy node with 4.8 GB free: a 3 GB job fits, a 7.5 GB emulator job does not
        self.assertEqual(so.pick_node(cfg, plain, {"big": st}, {"big": 1}), "big")
        self.assertIsNone(so.pick_node(cfg, emu, {"big": st}, {"big": 1}))
        # an idle node always takes one job (its own memory guard still protects it)
        self.assertEqual(so.pick_node(cfg, emu, {"big": st}, {"big": 0}), "big")
        # plenty free: several emulators fit, until the jobs just handed out use it up
        st2 = dict(st, mem_free_pct=80)   # 12.8 GB free
        self.assertEqual(so.pick_node(cfg, emu, {"big": st2}, {"big": 1}), "big")
        self.assertIsNone(so.pick_node(cfg, emu, {"big": st2}, {"big": 1}, planned_gb={"big": 7.5}))
        # CPU: a node with load above 2 × cores gets nothing more, idle or not (the load may be other work, e.g. CI)
        cfg["defaults"].pop("max_load_per_cpu", None)   # the shipped default (2)
        hot = dict(st2, load=17)   # above 2 × 8
        self.assertIsNone(so.pick_node(cfg, plain, {"big": hot}, {"big": 1}))
        self.assertIsNone(so.pick_node(cfg, plain, {"big": hot}, {"big": 0}))
        cfg["defaults"]["max_load_per_cpu"] = "2.5"   # a value saved as text still works
        self.assertEqual(so.pick_node(cfg, plain, {"big": hot}, {"big": 0}), "big")
        cfg["defaults"]["max_load_per_cpu"] = 1000
        # CPU units: a heavy job fills a 2-unit node alone, two light jobs share it
        cfg["nodes"]["big"]["cpu_slots"] = 2
        heavy = {"id": "x-heavy", "tags": ["emulator"], "agent": "default"}
        light = {"id": "x-light", "tags": [], "agent": "default"}
        self.assertEqual((so.job_cpu(heavy), so.job_cpu(light)), (2, 1))
        busy_cpu = dict(st2, load=9)   # cores really busy
        self.assertIsNone(so.pick_node(cfg, light, {"big": busy_cpu}, {"big": 1}, cpu_used={"big": 2}))
        self.assertEqual(so.pick_node(cfg, light, {"big": st2}, {"big": 1}, cpu_used={"big": 2}), "big")   # quiet phase: room
        self.assertEqual(so.pick_node(cfg, light, {"big": st2}, {"big": 1}, cpu_used={"big": 1}), "big")
        self.assertEqual(so.job_cpu({"id": "x", "tags": [], "cpu": 1}), 1)
        # an explicit --mem wins
        self.assertEqual(so.job_mem_gb({"tags": ["emulator"], "mem_gb": 2}, "big"), 2.0)

    def test_98_usage(self):
        self.assertEqual((so.fmt_tok(950), so.fmt_tok(33_000), so.fmt_tok(2_500_000), so.fmt_tok(6.7e9)), ("950", "33k", "2.5M", "6.7B"))
        cfg = so.load_cfg()
        jid = so.submit_job(cfg, "usage", node="n1")
        j = so.load_job(jid)
        j.update({"status": "done", "node": "n1", "dispatched_at": so.now() - 120, "finished_at": so.now(),
                  "usage": {"in": 10, "out": 20, "cache_read": 300, "cache_write": 4000}, "cost_usd": 0.25})
        so.save_job(j)
        per = so.job_usage(3600)["n1"]
        self.assertGreaterEqual(per["tokens"], 4330)
        self.assertGreaterEqual(per["cost"], 0.25)
        self.assertGreaterEqual(per["busy_s"], 119)
        lines = "\n".join(so.top_lines(so.load_cfg(), type("U", (), {"window": lambda self, s: {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "msgs": 0}})(), 5))
        self.assertIn("SCALEOUT JOBS BY MACHINE", lines)
        self.assertIn("MACHINES", lines)
        self.assertIn("macOS", lines)   # every machine's OS is on the dashboard
        self.assertIn("orchestrator", lines)

    def test_98a_tokens_per_machine(self):
        """Every session's tokens on a node, per day: a message written twice counts once; the numbers reach the orchestrator."""
        proj = HOMES["n1"] / ".claude/projects/p"
        (proj / "s1/subagents").mkdir(parents=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        row = lambda mid, out: json.dumps({"timestamp": ts, "message": {"id": mid, "usage": {
            "input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10}}})
        (proj / "s1.jsonl").write_text(row("m1", 5) + "\n" + row("m1", 5) + "\n" + row("m2", 7) + "\nnot json\n")
        (proj / "s1/subagents/a.jsonl").write_text(row("m3", 9) + "\n")
        so.write_json(so.USAGE_DAYS, {"machines": {so.LOCAL: {"days": {}, "tried": so.now()}}})   # this host's real transcripts stay out
        cfg = so.load_cfg()
        today = time.strftime("%Y-%m-%d")
        d = so.collect_usage(cfg, max_age=600)["machines"]["n1"]["days"][today]
        self.assertEqual((d["out"], d["msgs"], d["cache_read"]), (21, 3, 300))
        with open(proj / "s1.jsonl", "a") as f:
            f.write(row("m2", 7) + "\n" + row("m4", 1) + "\n")   # m2 again (another content block), then a new message
        self.assertEqual(so.collect_usage(cfg, max_age=600)["machines"]["n1"]["days"][today]["out"], 21)   # asked a moment ago: kept
        d = so.collect_usage(cfg, max_age=0)["machines"]["n1"]["days"][today]
        self.assertEqual((d["out"], d["msgs"]), (22, 4))
        text = "\n".join(so.tokens_lines(cfg, None, weeks=4))
        self.assertIn("n1", text)
        self.assertIn("Mon", text)
        self.assertEqual(so.day_tokens({"days": {today: d}}, today), 4 + 22 + 400 + 40)

    def test_98c_names_and_os(self):
        """A machine's own name works wherever its id does; its OS counts as a tag and shows in words."""
        cfg = so.load_cfg()
        cfg["nodes"]["n1"]["label"] = "studio"
        self.assertEqual((so.node_id(cfg, "studio"), so.node_id(cfg, "n1"), so.node_id(cfg, "nobody")), ("n1", "n1", "nobody"))
        self.assertEqual((so.label_of(cfg, "n1"), so.label_of(cfg, "n2"), so.role_of(cfg, "n1"), so.role_of(cfg, so.LOCAL)),
                         ("studio", "n2", "node", "orchestrator"))
        self.assertEqual(so.fmt_os({"os": "Linux", "arch": "x86_64"}), "Linux x64")
        self.assertEqual(so.fmt_os({"os": "Darwin", "arch": "arm64"}), "macOS arm64")
        self.assertEqual(so.fmt_os({}, {"os": "windows"}), "Windows")
        self.assertIn("mac", so.OS_TAGS["darwin"])
        self.assertEqual((so.vlen("미니"), so.vlen(so.pad("미니", 6)), so.vlen(so.clip("abcdefgh", 5))), (4, 6, 5))

    def test_98d_session_runs(self):
        """A heavy command a session runs here (not through scaleout) is remembered by the hooks and shown with the jobs."""
        hooks = ROOT / "agents/claude"
        (TMP / "hookhome/.config/scaleout").mkdir(parents=True, exist_ok=True)
        (TMP / "hookhome/.config/scaleout/hook.conf").write_text("OFFLOAD=off\n")   # runs here whatever this machine's load is
        env = dict(os.environ, SCALEOUT_STATE=str(so.STATE_DIR), SCALEOUT_CONF=str(so.CONF_DIR), HOME=str(TMP / "hookhome"))
        hook = lambda script, data: subprocess.run(["bash", str(hooks / script)], input=json.dumps(data).encode(), env=env,
                                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode
        pre = lambda tid, cmd, bg=False: hook("offload-hook.sh", {"session_id": "sess1", "cwd": "/p/app", "tool_use_id": tid,
                                                                   "tool_input": {"command": cmd, "run_in_background": bg}})
        self.assertEqual(pre("toolu_t1", "cd app && flutter test"), 0)
        self.assertEqual(pre("toolu_t2", "ls -la"), 0)                              # light: not remembered
        self.assertEqual(pre("toolu_t3", "SCALEOUT_LOCAL=1 xcodebuild test"), 0)
        self.assertEqual(pre("toolu_t4", "npm run build", bg=True), 0)
        self.assertEqual(sorted(p.stem for p in so.DIRECT_DIR.glob("*.json")), ["toolu_t1", "toolu_t3", "toolu_t4"])
        self.assertEqual(hook("post-hook.sh", {"hook_event_name": "PostToolUse", "tool_use_id": "toolu_t1", "duration_ms": 5000}), 0)
        hook("post-hook.sh", {"hook_event_name": "PostToolUseFailure", "tool_use_id": "toolu_t3", "is_interrupt": True})
        hook("post-hook.sh", {"hook_event_name": "PostToolUse", "tool_use_id": "toolu_t4", "tool_response": {"backgroundTaskId": "bgt4"}})
        hook("post-hook.sh", {"hook_event_name": "PostToolUse", "tool_use_id": "toolu_t2"})
        runs = {j["id"][-2:]: j for j in so.direct_runs()}
        self.assertEqual({k: v["status"] for k, v in runs.items()}, {"t1": "done", "t3": "cancelled", "t4": "running"})
        self.assertEqual(runs["t1"]["what"], "flutter test")
        self.assertAlmostEqual(runs["t1"]["finished_at"] - runs["t1"]["created"], 5, delta=0.5)
        out = Path(f"/tmp/claude-{os.getuid()}/scaleout-test/sess1/tasks/bgt4.output")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("ok\n[exited with code 2]\n")
        try:
            self.assertEqual({j["id"][-2:]: j["status"] for j in so.direct_runs()}["t4"], "failed")
        finally:
            shutil.rmtree(out.parent.parent.parent, ignore_errors=True)
        text = "\n".join(so.top_lines(so.load_cfg(), type("U", (), {"window": lambda self, s: {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "msgs": 0}})(), 5))
        self.assertIn("flutter test", text)
        self.assertIn("in a session", text)

    def test_98e_tunnel_prefers_lan(self):
        """The reverse tunnel goes straight to the orchestrator whenever its LAN address answers, else through the tunnel host."""
        cfg = so.load_cfg()
        cfg["orchestrator"].update({"lan": "127.0.0.1", "ssh_port": 22, "tunnel": {"host": "orch.example.com", "proxy": "cloudflared access ssh --hostname %h"}})
        args = so.tunnel_args(cfg, 2299)
        self.assertEqual(args[args.index("--tunnel-lan") + 1], "127.0.0.1:22")
        f = TMP / "tunnel-ssh-config"
        for lan, want in (("127.0.0.1:1", "orch.example.com"), ("", "orch.example.com")):
            env = dict(os.environ, OS=os.uname().sysname, TH="orch.example.com", TU="me", TP="2299", TSP="22",
                       TPROXY="/bin/false access ssh --hostname %h", TLAN=lan)
            text = subprocess.run(["bash", "-c", 'eval "$(sed -n "/^tunnel_block()/,/^}/p" "$1")"; tunnel_block', "_", str(ROOT / "node/unix/setup.sh")],
                                  env=env, stdout=subprocess.PIPE, check=True).stdout.decode()
            f.write_text(text)
            self.assertIn("RemoteForward 2299 localhost:22", text)
            self.assertEqual("Match originalhost" in text, bool(lan))
            got = subprocess.run(["ssh", "-G", "-F", str(f), "scaleout-orchestrator"], stdout=subprocess.PIPE).stdout.decode()
            self.assertIn(f"hostname {want}\n", got)   # port 1 on this host does not answer: the tunnel host
        cfg["orchestrator"]["tunnel"] = {}
        so.save_cfg(cfg)

    def test_98f_invite_short_line(self):
        """`scaleout invite` serves its script on the LAN for a short line to type; Linux basics are in it; using the invite stops it."""
        import contextlib, io, re, urllib.request
        cfg = so.load_cfg()
        cfg["orchestrator"].update({"lan": "127.0.0.1", "user": "me", "tunnel": {}})
        so.save_cfg(cfg)
        args = so.main.__globals__["argparse"].Namespace(name="newpc", os="unix", hours=1, no_brew=True, no_claude=True, no_prep=False,
                                                          autologin=True, serve=1, dir="~/w", max_jobs=None, price=None, agent="claude", tags=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            so.cmd_invite(args)
        text = out.getvalue()
        url = re.search(r"curl -fsSL (http://127\.0\.0\.1:\d+/\S+) ", text).group(1)
        self.assertIn("Not on the same network? Paste this instead:", text)
        body = ""
        for _ in range(50):   # the server starts in the background
            try:
                body = urllib.request.urlopen(url, timeout=2).read().decode()
                break
            except OSError:
                time.sleep(0.1)
        self.assertIn("[0/5] Linux node basics", body)
        self.assertIn("SO_PREP=1; SO_AUTOLOGIN=1", body)
        self.assertIn("loginctl enable-linger", body)
        with self.assertRaises(OSError):
            urllib.request.urlopen(url.rsplit("/", 1)[0] + "/wrong", timeout=2)
        shutil.rmtree(so.CONF_DIR / "invites" / "newpc", ignore_errors=True)   # what enrolling does: the server stops
        time.sleep(6)
        with self.assertRaises(OSError):
            urllib.request.urlopen(url, timeout=2)
        cfg = so.load_cfg(); cfg["nodes"].pop("newpc", None); so.save_cfg(cfg)

    def test_98h_extra_tokens(self):
        """A job's starting context (first request's whole input) is counted as tokens spent only because it ran apart."""
        sid = "11111111-2222-3333-4444-555555555555"
        proj = HOMES["n2"] / ".claude/projects/q"
        proj.mkdir(parents=True, exist_ok=True)
        row = lambda mid, i, cw, cr: json.dumps({"type": "assistant", "message": {"id": mid, "usage": {
            "input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr, "output_tokens": 5}}})
        (proj / f"{sid}.jsonl").write_text("\n".join([row("a", 3, 20000, 0), row("a", 3, 20000, 0), row("b", 2, 500, 20003)]) + "\n")
        out = json.loads(fake_ctl(so.Node("n2", so.load_cfg()), "job-tokens", sid).stdout.decode().strip())
        self.assertEqual(out, {"start": 20003, "requests": 2})
        j = so.load_job(so.submit_job(so.load_cfg(), "measured"))
        j.update({"status": "done", "node": "n2", "dispatched_at": so.now() - 60, "finished_at": so.now(),
                  "usage": {"in": 5, "out": 10, "cache_read": 20003, "cache_write": 20500}, "start_tokens": 20003, "requests": 2})
        so.save_job(j)
        per = so.job_usage(3600)["n2"]
        self.assertGreaterEqual(per["extra"], 20003)
        self.assertGreaterEqual(per["measured"], 1)
        self.assertIn("wasted 7d", "\n".join(so.tokens_lines(so.load_cfg(), None, weeks=2, grass=False)))

    def test_98i_offload_always(self):
        """By default a heavy command is sent to the pool whenever a node has room, naming the free machines."""
        home = TMP / "hookhome2"; home.mkdir(exist_ok=True)
        env = dict(os.environ, SCALEOUT_STATE=str(so.STATE_DIR), SCALEOUT_CONF=str(so.CONF_DIR), HOME=str(home))
        for n in ("n1", "n2"):   # healthy and fresh
            st = so.read_json(so.node_state_path(n), {}); st.update(online=True, ts=so.now(), mem_free_pct=80, disk_free_gb=50, runner=True, load=0.1, cpus=8)
            so.write_json(so.node_state_path(n), st)
        cmd = "cd app && " + "flutter" + " test"
        r = subprocess.run(["bash", str(ROOT / "agents/claude/offload-hook.sh")], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           input=json.dumps({"session_id": "s", "tool_use_id": "toolu_off1", "tool_input": {"command": cmd}}).encode())
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("scaleout submit", r.stderr.decode())
        self.assertIn("free now:", r.stderr.decode())
        (home / ".config/scaleout").mkdir(parents=True, exist_ok=True)
        (home / ".config/scaleout/hook.conf").write_text("OFFLOAD=off\n")
        r = subprocess.run(["bash", str(ROOT / "agents/claude/offload-hook.sh")], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           input=json.dumps({"session_id": "s", "tool_use_id": "toolu_off2", "tool_input": {"command": cmd}}).encode())
        self.assertEqual(r.returncode, 0)

    def test_98j_even_by_capacity(self):
        """Jobs go to the machine least full for its size: a node allowed 4 jobs takes about four for each one a 1-job node takes."""
        cfg = so.load_cfg()
        cfg["nodes"]["n1"]["max_jobs"], cfg["nodes"]["n2"]["max_jobs"] = 4, 1
        m = {n: {"online": True, "ts": so.now(), "mem_free_pct": 80, "mem_total_gb": 64, "disk_free_gb": 50, "load": 0.1, "cpus": 16,
                 "agents": ["claude"], "runner": True} for n in ("n1", "n2")}
        load, picks = {}, []
        for k in range(5):
            j = {"tags": [], "agent": "default", "id": f"e{k}"}
            n = so.pick_node(cfg, j, m, load, {}, {}, {}, {})
            picks.append(n); load[n] = load.get(n, 0) + 1
        self.assertEqual(picks.count("n1"), 4)
        self.assertEqual(picks.count("n2"), 1)
        cfg["nodes"]["n1"]["max_jobs"] = cfg["nodes"]["n2"]["max_jobs"] = 1

    def test_98k_cap_is_threads_load_decides(self):
        """A node takes jobs up to its thread count (load and memory decide), and stops at 2x load; a fixed max_jobs stays the cap."""
        cfg = so.load_cfg()
        cfg["nodes"]["n1"]["max_jobs"] = 2; cfg["nodes"]["n1"].pop("max_jobs_fixed", None)
        st = {"online": True, "ts": so.now(), "mem_free_pct": 90, "mem_total_gb": 128, "disk_free_gb": 50, "load": 1.0, "cpus": 8,
              "agents": ["claude"], "runner": True}
        self.assertEqual(so.job_cap("n1", cfg["nodes"]["n1"], st), 8)
        m = {"n1": dict(st)}
        load, n = {}, 0
        while so.pick_node(cfg, {"tags": ["n1"], "agent": "default", "id": f"c{n}"}, m, load, {}, {}, {}, {}) == "n1" and n < 20:
            load["n1"] = load.get("n1", 0) + 1; n += 1
        self.assertEqual(n, 8)
        why = {}
        m["n1"]["load"] = 17.0
        keep = cfg["defaults"]["max_load_per_cpu"]; cfg["defaults"]["max_load_per_cpu"] = 2   # the tests run with it off
        self.assertIsNone(so.pick_node(cfg, {"tags": ["n1"], "agent": "default", "id": "c99"}, m, {}, {}, {}, {}, why))
        cfg["defaults"]["max_load_per_cpu"] = keep
        self.assertIn("load 17.0 > 16", why["n1"])
        cfg["nodes"]["n1"]["max_jobs_fixed"] = True
        self.assertEqual(so.job_cap("n1", cfg["nodes"]["n1"], st), 2)
        cfg["nodes"]["n1"]["max_jobs"] = 1; cfg["nodes"]["n1"].pop("max_jobs_fixed", None)

    def test_98p_platform_speed_and_disk(self):
        """Android and any-machine work goes to a non-Mac first and iOS work to a Mac; the faster machine wins a tie; a busy
        node whose disk the job would push under its floor is skipped."""
        cfg = so.load_cfg()
        cfg["nodes"] = {"mac": {"max_jobs": 2, "agent": "claude"}, "pc": {"max_jobs": 2, "agent": "claude"}}
        base = {"online": True, "ts": so.now(), "mem_free_pct": 80, "mem_total_gb": 32, "disk_free_gb": 500, "load": 0.1, "cpus": 8,
                "agents": ["claude"], "runner": True}
        m = {"mac": dict(base, os="Darwin", caps=["emulator", "simulator", "ios-simulator"]), "pc": dict(base, os="Linux", caps=["emulator"])}
        pick = lambda j, load=None, why=None, disk=None: so.pick_node(cfg, j, m, load or {}, {}, {}, {}, why if why is not None else {}, disk)
        self.assertEqual(pick({"tags": ["emulator"], "agent": "default", "id": "p1"}), "pc")
        self.assertEqual(pick({"tags": [], "agent": "default", "id": "p2"}), "pc", "any machine: keep the Mac free")
        (so.STATE_DIR / "prompts").mkdir(parents=True, exist_ok=True)
        (so.STATE_DIR / "prompts" / "p3.md").write_text("iOS 시뮬레이터에서 xcodebuild test")
        (so.STATE_DIR / "prompts" / "p4.md").write_text("flutter E2E on the Android emulator and the iOS simulator")
        (so.STATE_DIR / "prompts" / "p5.md").write_text("안드로이드 에뮬레이터로 maestro")
        self.assertEqual([so.job_platform({"tags": [], "id": f"p{k}"}) for k in (3, 4, 5)], ["ios", "", "android"])
        self.assertEqual(so.job_platform({"tags": ["mac"], "id": "p5"}), "ios", "tags win over the prompt")
        self.assertEqual(pick({"tags": [], "agent": "default", "id": "p3"}), "mac", "untagged iOS work leans to the Mac")
        self.assertEqual(pick({"tags": [], "agent": "default", "id": "p6"}, load={"pc": 2}), "mac", "the Mac takes overflow")
        # the faster machine (bench, or its thread count) wins when both are equally free
        m2 = {"slow": dict(base, os="Linux"), "fast": dict(base, os="Linux", cpus=16)}
        cfg["nodes"] = {"slow": {"max_jobs": 2, "agent": "claude"}, "fast": {"max_jobs": 2, "agent": "claude"}}
        self.assertEqual(so.pick_node(cfg, {"tags": [], "agent": "default", "id": "p7"}, m2, {}), "fast")
        # disk: a heavy job needs ~8 GB on top of the 5 GB floor
        cfg["nodes"] = {"mac": {"max_jobs": 2, "agent": "claude"}, "pc": {"max_jobs": 8, "agent": "claude"}}
        cfg["defaults"]["min_free_disk_gb"] = 5   # the shipped floor
        heavy = {"tags": [], "agent": "default", "id": "p8", "cpu": 2}
        self.assertEqual(so.job_disk_gb(heavy), 4.0)
        m["pc"]["disk_free_gb"] = 8
        why = {}
        self.assertEqual(pick(heavy, load={"pc": 1}, why=why), "mac")
        self.assertIn("disk 8 GB free, job needs 4", why["pc"])
        m["pc"]["disk_free_gb"] = 500
        self.assertEqual(pick(heavy, load={"pc": 1}, disk={"pc": 492}), "mac", "disk of jobs just handed out counts")
        # a 22 GB laptop running one emulator job still takes a second one
        emu = {"tags": ["emulator"], "agent": "default", "id": "p9"}
        m["pc"]["disk_free_gb"] = 22
        self.assertEqual(so.pick_node(cfg, emu, m, {"pc": 1}, {}, {}, {}, {}, {"pc": so.job_disk_gb(emu)}), "pc")
        m["pc"]["disk_free_gb"] = 500
        self.assertEqual(pick(heavy, load={"pc": 1}), "pc")

    def test_98l_plugin_version_follows(self):
        """The plugin's version is the scaleout version (it is read in place from the installed package)."""
        self.assertEqual(json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text())["version"], so.VERSION)

    def test_98m_agent_limit_moves_job(self):
        """A job that failed on a node's usage limit or lost login is not a failure: that agent is skipped and the job goes on."""
        t = so.agent_trouble('"api_error":"usage_limit_reached","result":"You\'ve hit your weekly limit · resets Nov 23 at 12pm"')
        self.assertEqual(t[0], "usage limit")
        self.assertEqual(so.agent_trouble("refresh token has expired. Please log out and sign in again.")[0], "signed out")
        self.assertIsNone(so.agent_trouble("3 tests failed"))
        so.block_agent("n1", "claude", "usage limit", so.now() + 600)
        why = {}
        m = {n: {"online": True, "ts": so.now(), "mem_free_pct": 80, "mem_total_gb": 64, "disk_free_gb": 50, "load": 0.1, "cpus": 8,
                 "agents": ["claude"], "runner": True} for n in ("n1", "n2")}
        self.assertEqual(so.pick_node(so.load_cfg(), {"tags": [], "agent": "default", "id": "lim"}, m, {}, {}, {}, {}, why), "n2")
        self.assertIn("usage limit", why["n1"])
        so.write_json(so.AGENT_BLOCKS, {})
        text = "\n".join(so.top_lines(so.load_cfg(), type("U", (), {"window": lambda self, s: {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "msgs": 0}})(), 5))
        self.assertIn("EFFICIENCY", text)
        self.assertIn("BOTTLENECK", text)

    def test_98n_log_insights_housekeep(self):
        """A finished job leaves a line in the job log; housekeeping drops old jobs with their results and keeps the log;
        insights reads the log back."""
        t0 = so.now() - 10 * 86400
        j = {"id": "j20200101-000000-aaaa", "status": "done", "rc": 0, "created": t0, "dispatched_at": t0 + 30, "finished_at": t0 + 330,
             "node": "n1", "tags": ["emulator"], "agent": "default", "history": [{"t": t0, "event": "moved", "why": "claude on n2: usage limit until x", "node": "n2"}],
             "mem_mb": 3000}
        so.save_job(j)
        rows = so.read_jsonl(so.JOB_LOG)
        mine = [r for r in rows if r["id"] == j["id"]]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["wait_s"], mine[0]["run_s"]), (30, 300))
        so.save_job(so.load_job(j["id"]))
        self.assertEqual(len([r for r in so.read_jsonl(so.JOB_LOG) if r["id"] == j["id"]]), 1)   # logged once
        res = so.STATE_DIR / "results" / j["id"]
        res.mkdir(parents=True, exist_ok=True); (res / "shot.png").write_bytes(b"x" * 1000)
        rec = so.housekeep(so.load_cfg())
        self.assertGreaterEqual(rec["jobs"], 1)
        self.assertFalse(so.job_path(j["id"]).exists())
        self.assertFalse(res.exists())
        old_row = {"id": "j-old", "t": int(so.now() - 200 * 86400)}
        with open(so.JOB_LOG, "a") as f:
            f.write(json.dumps(old_row) + "\n")
        so.trim_jsonl(so.JOB_LOG, 90)
        ids = [r["id"] for r in so.read_jsonl(so.JOB_LOG)]
        self.assertNotIn("j-old", ids)
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            so.cmd_insights(argparse.Namespace(days=30, json=False))
        self.assertIn("SUGGESTIONS", buf.getvalue())

    def test_98b_claude_now(self):
        """Sessions working now, their running subagents (finished or stale ones left out), names from /rename."""
        home = TMP / "claude-home"
        proj = home / ".claude" / "projects" / "-repo"
        (proj / "s1" / "subagents").mkdir(parents=True)
        (proj / "s1.jsonl").write_text('{"type":"user"}\n{"type":"custom-title","customTitle":"아이디어"}\n')
        (proj / "s2.jsonl").write_text('{"type":"user"}\n')
        old = time.time() - 4000
        os.utime(proj / "s2.jsonl", (old, old))                      # idle an hour, no subagents: not listed
        sub = proj / "s1" / "subagents"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))   # usage is kept for 7 days
        for aid, finished, age in (("a1", False, 0), ("a2", True, 0), ("a3", False, 1200)):
            (sub / f"agent-{aid}.meta.json").write_text(json.dumps({"agentType": "general-purpose", "description": f"job {aid}", "finished": finished}))
            (sub / f"agent-{aid}.jsonl").write_text('{"message":{"id":"m-' + aid + '","usage":{"input_tokens":5,"output_tokens":7}},"timestamp":"' + stamp + '"}\n')
            if age:
                os.utime(sub / f"agent-{aid}.jsonl", (time.time() - age, time.time() - age))
        saved = so.HOME
        so.HOME = home
        try:
            cn = so.claude_now()
            self.assertEqual([x["name"] for x in cn["sessions"]], ["아이디어"])
            self.assertEqual([s["desc"] for s in cn["sessions"][0]["subs"]], ["job a1"], "finished and stale subagents are not running")
            self.assertIn("1 subagent(s): job a1", "\n".join(so.claude_now_lines(cn)))
            self.assertEqual((so.cols("아이디어"), so.fit("아이디어", 10), so.fit("아이디어", 5)), (8, "아이디어  ", "아이 "), "Korean takes two columns")
            cn["nodes"] = {"m1": {"running": 1, "claude": {"subagents": 2, "descs": ["build", "test"]}}, "m2": {"running": 0, "claude": {"subagents": 0}}}
            text = "\n".join(so.claude_now_lines(cn))
            self.assertIn("m1 (node)", text)
            self.assertIn("2 subagent(s): build · test", text)
            self.assertNotIn("m2 (node)", text, "an idle node is not listed")
            # node jobs: the whole run counts (modelUsage), not the last turn (usage)
            rep = {"usage": {"output_tokens": 9}, "modelUsage": {"a": {"outputTokens": 50, "inputTokens": 1}, "b": {"outputTokens": 2}},
                   "total_cost_usd": 1.5, "num_turns": 3, "subagent_stats": {"spawned": 4}}
            self.assertEqual(so.report_usage(rep)["usage"]["out"], 52)
            self.assertEqual((so.report_usage(rep)["subagents"], so.report_usage({"usage": {"output_tokens": 9}})["usage"]["out"]), (4, 9))
            lu = so.LocalUsage()
            lu.CACHE = TMP / "usage-cache-test.json"
            lu.offsets, lu.hours = {}, {}
            lu.refresh()
            self.assertEqual(lu.window(10 ** 9)["out"], 21, "subagent transcripts count toward tokens")
        finally:
            so.HOME = saved

    def test_98o_job_sent_back_to_the_same_node_is_not_deleted(self):
        # a job taken from a node (offline) and handed back to it must not be cancelled by the orphan clean-up of that tick
        cfg = so.load_cfg()
        for n in ("n1", "n2"):
            (HOMES[n] / ".local/bin/claude").write_text(STUB)
        jid = so.submit_job(cfg, "comes back", node="n1")
        OFFLINE.add("n1")
        so.tick()
        j = so.load_job(jid); j.update({"status": "dispatched", "node": "n1", "last_seen": so.now() - 3600}); so.save_job(j)
        so.tick()   # n1 offline: requeued, the old copy noted as an orphan
        self.assertIn(["n1", jid], so.read_json(so.STATE_DIR / "orphans.json", []))
        OFFLINE.discard("n1")
        so.tick()   # back online: handed to n1 again, the clean-up at the end of the tick must leave it alone
        self.assertEqual(so.load_job(jid)["status"], "dispatched")
        self.assertTrue((HOMES["n1"] / ".scaleout/jobs" / jid).exists())
        for _ in range(6):
            settle(); so.tick()
            if so.load_job(jid)["status"] == "done":
                break
        j = so.load_job(jid)
        self.assertEqual(j["status"], "done", j["history"])
        self.assertFalse(any("vanished" in h.get("why", "") for h in j["history"]), j["history"])
        # a node that lost a job is tried last for a while
        k = {"id": "jx", "node": "n2", "history": [], "attempts": 0}
        so.requeue(so.load_cfg(), k, "job vanished on n2")
        self.assertGreater(k["avoid"]["n2"], so.now())
        so.write_json(so.STATE_DIR / "orphans.json", [])

    def test_99e_linux_node_state_and_runner(self):
        # GNU stat: -f is "file system". The heartbeat age of a running job must still be a number on Linux.
        h = TMP / "linuxnode"; b = h / ".scaleout"; fb = TMP / "linuxbin"
        for d in (b / "bin", b / "jobs/jl", b / "queue", fb):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "node/unix/ctl.sh", b / "bin/ctl")
        shutil.copy(ROOT / "node/unix/runner.sh", b / "bin/runner.sh")
        (b / "node.conf").write_text("RUNNER=manual\nDEVICE_SCAN=off\nLINGER_S=0\nKEEP_DEVICES=1\n")
        (fb / "uname").write_text('#!/bin/bash\ncase "$1" in -m) echo x86_64 ;; -r) echo 6.8 ;; *) echo Linux ;; esac\n')
        (fb / "stat").write_text('#!/bin/bash\nif [ "$1" = -f ]; then printf \'  File: "%s"\\n    ID: 1 Namelen: 255\\n\' "$3"; exit 1; fi\n'
                                 'python3 -c \'import os,sys; print(int(os.path.getmtime(sys.argv[1])))\' "$3"\n')
        for f in (fb / "uname", fb / "stat"):
            f.chmod(0o755)
        (b / "jobs/jl/started").write_text("1"); (b / "jobs/jl/heartbeat").write_text("")
        env = dict(os.environ, HOME=str(h), PATH=f"{fb}:/usr/bin:/bin:/usr/sbin:/sbin")
        r = subprocess.run(["bash", str(b / "bin/ctl"), "state", "jl"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(s["state"], "running")
        self.assertLess(s["heartbeat_age"], 60)
        # a runner started by systemd while another one holds the lock waits for it instead of quitting at once
        # the holder is a grandchild that init reaps: a child of this test would stay a zombie that `kill -0` still finds
        holder = subprocess.run(["bash", "-c", "sleep 3 >/dev/null 2>&1 & echo $!"], stdout=subprocess.PIPE).stdout.decode().strip()
        (b / "runner.lock").mkdir(); (b / "runner.lock/pid").write_text(holder)
        env2 = dict(os.environ, HOME=str(h))
        t0 = time.time()
        subprocess.run(["bash", str(b / "bin/runner.sh")], env=env2, timeout=30)
        self.assertLess(time.time() - t0, 2)   # outside systemd: quits at once, as before
        t0 = time.time()
        subprocess.run(["bash", str(b / "bin/runner.sh")], env=dict(env2, INVOCATION_ID="x"), timeout=30)
        self.assertGreaterEqual(time.time() - t0, 2)   # under systemd: waits for the holder, then runs and exits
        self.assertFalse((b / "runner.lock").exists())

    def test_99_helpers(self):
        self.assertEqual(so.parse_setup("x\nSCALEOUT_USER bob\nSCALEOUT_AGENTS [\"claude\"]\n")["user"], "bob")
        so.ssh_block_put("scaleout t", "Host scaleout-t\n  Port 1")
        so.ssh_block_put("scaleout t", "Host scaleout-t\n  Port 2")
        txt = so.SSH_CONFIG.read_text()
        self.assertEqual(txt.count("Host scaleout-t\n"), 1)
        self.assertIn("Port 2", txt)
        import tarfile, io
        names = tarfile.open(fileobj=io.BytesIO(so.node_package("unix"))).getnames()
        self.assertTrue({"ctl.sh", "runner.sh", "setup.sh", "claude-settings.json"} <= set(names), names)
        names = tarfile.open(fileobj=io.BytesIO(so.node_package("windows"))).getnames()
        self.assertTrue({"ctl.ps1", "runner.ps1", "setup.ps1"} <= set(names), names)

    def test_99i_gpu_and_swap(self):
        """The GPU column: a card with its own memory, one that shares it, none; what `ctl metrics` reports."""
        nv = {"gpu": {"util": 45, "mem_used_mb": 300, "mem_total_mb": 8192, "temp": 50, "name": "GTX"}}
        self.assertEqual((so.gpu_of(nv), so.fmt_gpu(nv), so.fmt_vram(nv)), (45, "45%", "0.3/8G"))
        self.assertEqual((so.fmt_gpu({"gpu": {"util": 3}}), so.fmt_vram({"gpu": {"util": 3}})), ("3%", ""))
        for none in ({}, {"gpu": None}, {"gpu": {}}, {"gpu": {"util": "x"}}, {"gpu": "x"}):
            self.assertEqual(so.fmt_gpu(none), "-")
        ctl = str(Path(so.__file__).resolve().parents[1] / "node" / "unix" / "ctl.sh")
        out = subprocess.run(["bash", ctl, "metrics"], capture_output=True, text=True, timeout=60).stdout
        m = json.loads(out)
        self.assertIn("gpu", m)
        self.assertGreaterEqual(float(m["swap_gb"]), 0)

    def test_99j_machine_guide(self):
        """A machine's guide: what a job is told depends on the task and on what the machine has at that moment."""
        cfg = so.load_cfg()
        text = ("# title\n\nA card.\n\n## Emulator\n<!-- needs: gpu -->\n<!-- when: emulator|apk -->\nUse -gpu host.\n\n"
                "## Blender\n<!-- when: blender -->\nUse CUDA.\n\n## Always\nBe kind.\n")
        up, down = {"os": "Linux", "caps": ["gpu"]}, {"os": "Linux", "caps": []}
        so.GUIDES.mkdir(parents=True, exist_ok=True)
        f = so.GUIDES / "n1.md"
        try:
            self.assertEqual(so.guide_for(cfg, "n1", "x", up), ("", []))
            f.write_text(text)
            about, titles = so.guide_for(cfg, "n1", "Build the APK.", up, "~/g.md")
            self.assertEqual(titles, ["Emulator", "Always"])
            self.assertIn("A card.", about); self.assertIn("Use -gpu host.", about); self.assertNotIn("<!--", about); self.assertNotIn("# title", about)
            self.assertNotIn("CUDA", about); self.assertIn("~/g.md, read it before you do one of these: Blender", about)
            for other in ("Run the tests. Do not start an emulator.", "에뮬레이터 없이 돌린다. Start no emulator: 쓰지 않는다.", "Read the capkapk file."):
                self.assertEqual(so.guide_for(cfg, "n1", other, up, "~/g.md")[1], ["Always"], other)
            about, titles = so.guide_for(cfg, "n1", "Build the APK.", down, "~/g.md")
            self.assertEqual(titles, ["Always"])
            self.assertIn("Emulator (no gpu)", about); self.assertNotIn("-gpu host", about)
            self.assertEqual(so.guide_for(cfg, "n1", "Run the unit tests.", up)[1], ["Emulator", "Blender", "Always"], "no copy on the machine: all of it")
            f.write_text("<!-- needs: gpu -->\nA card.\n")
            self.assertEqual(so.guide_for(cfg, "n1", "x", down)[0], "")
            self.assertIn("A card.", so.guide_for(cfg, "n1", "x", up)[0])
            f.write_text(text)
            rules = so.guide_rules(cfg)
            self.assertIn("(`n1`): A card. Sections: Emulator (needs gpu", rules); self.assertNotIn("CUDA", rules)
            # a real job: its task carries what fits, the whole guide is on the node, the text scaleout adds does not count as the task
            f.write_text(text.replace("needs: gpu", "needs: n1"))
            for task, want in (("Build the apk.", True), ("Say hello.", False)):
                jid = so.submit_job(cfg, task, node="n1", pin=True)
                so.tick(); settle(); so.tick()
                j = so.load_job(jid)
                told = (HOMES["n1"] / ".scaleout/jobs" / jid / "prompt.md").read_text()
                self.assertEqual(("Use -gpu host." in told, "Be kind." in told), (want, True))
                self.assertEqual(j["guide"], ["Emulator", "Always"] if want else ["Always"])
            self.assertIn("Use CUDA.", (HOMES["n1"] / ".scaleout/guide.md").read_text())
            so.cmd_guide(argparse.Namespace(node="n1", file=None, task=None, off=True))
            self.assertFalse(f.exists()); self.assertFalse((HOMES["n1"] / ".scaleout/guide.md").exists())
        finally:
            if f.exists():
                f.unlink()

    def test_99k_guide_routing(self):
        """A guide can say which work goes to its machine; a full graphics card takes no more of it."""
        cfg = {"nodes": {"pc": {"os": "Linux", "user": "u", "max_jobs": 8, "cpu_slots": 8}, "mac": {"os": "Darwin", "user": "u", "max_jobs": 8, "cpu_slots": 8}},
               "defaults": {**so.load_cfg()["defaults"]}}
        st = lambda **k: {"online": True, "os": "Linux", "cpus": 16, "mem_total_gb": 64, "mem_free_pct": 90, "disk_free_gb": 500, "load": 1, "agents": ["claude"], "paused": False,
                          "agent_ok": True, "ts": so.now(), "caps": ["gpu"], "gpu": {"util": 10, "mem_used_mb": 500, "mem_total_mb": 8192}, **k}
        m = {"pc": st(), "mac": st(os="Darwin", caps=[], gpu=None, load=0)}
        f = so.GUIDES / "pc.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        ids = []

        def job(text, ago=0, **kw):
            jid = so.submit_job(so.load_cfg(), text); ids.append(jid)
            return {**so.load_job(jid), "created": so.now() - ago * 60, **kw}

        def pick(j, load=None, why=None):
            return so.pick_node(cfg, j, m, load or {}, {}, {}, {}, why if why is not None else {})
        try:
            godot, plain = job("Run the Godot captures."), job("Run the unit tests. Do not start Godot.")
            f.write_text("x\n\n## Godot\n<!-- needs: gpu -->\n<!-- here: godot -->\nUse it.\n")
            self.assertEqual(pick(godot), "pc")
            self.assertEqual(pick(godot, {"pc": 4}), "pc", "also when the other one is empty")
            why = {}
            m["pc"]["load"] = 100000
            self.assertIsNone(pick(godot, {"pc": 4}, why)); self.assertIn("goes to pc", why["mac"])
            self.assertIsNone(pick({**godot, "created": so.now() - 86400}), "no wait given: only there")
            self.assertEqual(pick(plain), "mac")
            self.assertEqual(pick({**godot, "want_node": "mac"}), "mac"); self.assertEqual(pick({**godot, "only": ["mac"]}), "mac"); self.assertEqual(pick({**godot, "tags": ["mac"]}), "mac")
            f.write_text("x\n\n## Godot\n<!-- needs: gpu -->\n<!-- here: godot -->\n<!-- wait: 20 -->\nUse it.\n")
            self.assertIsNone(pick({**godot, "created": so.now() - 600})); self.assertEqual(pick({**godot, "created": so.now() - 1500}), "mac")
            m["pc"]["load"] = 1
            self.assertEqual(pick({**godot, "created": so.now() - 1500}, {"pc": 2}), "pc", "still first")
            # a full card
            for g in ({"util": 99, "mem_used_mb": 500, "mem_total_mb": 8192}, {"util": 5, "mem_used_mb": 7900, "mem_total_mb": 8192}):
                m["pc"]["gpu"] = g
                why = {}
                self.assertIsNone(pick(godot, {"pc": 1}, why)); self.assertIn("GPU full", why["pc"])
                self.assertEqual(pick(godot), "pc", "an idle machine takes one")
                self.assertEqual(pick({**plain, "only": ["pc"]}, {"pc": 1}), "pc", "work that does not use the card")
                self.assertIsNone(pick({**plain, "only": ["pc"], "tags": ["gpu"]}, {"pc": 1}))
        finally:
            f.unlink()
            for i in ids:
                so.job_path(i).unlink()

    def test_99c_stale_tunnel_freed(self):
        # a node that slept leaves its reverse tunnel's sshd session holding the port: free it after a minute
        cfg = so.load_cfg()
        cfg["nodes"]["n3"] = {"os": "Darwin", "user": "me", "port": 22999, "max_jobs": 1, "agent": "claude"}
        so.save_cfg(cfg)
        freed = []
        orig = (so.Node.ctl, so.socket_busy, so.free_stale_tunnel)
        so.Node.ctl = lambda self, verb, *a, **k: subprocess.CompletedProcess([], 255, b"", b"Connection timed out during banner exchange")
        so.socket_busy = lambda port: True
        so.free_stale_tunnel = lambda port: freed.append(port) or [4242]
        try:
            st = so.refresh_metrics(so.load_cfg(), names=["n3"], max_age=0)["n3"]
            self.assertFalse(st["online"])
            self.assertEqual(freed, [], "not on the first miss: a busy node can be slow")
            self.assertIn("stale_tunnel_since", st)
            st["stale_tunnel_since"] = so.now() - 61
            so.write_json(so.node_state_path("n3"), st)
            st = so.refresh_metrics(so.load_cfg(), names=["n3"], max_age=0)["n3"]
            self.assertEqual(freed, [22999])
            self.assertNotIn("stale_tunnel_since", st)
            # no route works at all (ctl answers "unreachable" without trying ssh): the same stale tunnel
            so.Node.ctl = lambda self, verb, *a, **k: subprocess.CompletedProcess([], 255, b"", b"unreachable")
            so.refresh_metrics(so.load_cfg(), names=["n3"], max_age=0)
            st = so.read_json(so.node_state_path("n3"), {})
            st["stale_tunnel_since"] = so.now() - 61
            so.write_json(so.node_state_path("n3"), st)
            so.refresh_metrics(so.load_cfg(), names=["n3"], max_age=0)
            self.assertEqual(freed, [22999, 22999])
            # an unreachable node with no tunnel listener is just offline: nothing to free
            so.Node.ctl = lambda self, verb, *a, **k: subprocess.CompletedProcess([], 255, b"", b"Connection refused")
            st = so.refresh_metrics(so.load_cfg(), names=["n3"], max_age=0)["n3"]
            self.assertNotIn("stale_tunnel_since", st)
        finally:
            so.Node.ctl, so.socket_busy, so.free_stale_tunnel = orig
            cfg = so.load_cfg()
            cfg["nodes"].pop("n3", None)
            so.save_cfg(cfg)
        # the real helper never kills a program that is not an sshd session
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            self.assertEqual(so.free_stale_tunnel(srv.getsockname()[1]), [])
        finally:
            srv.close()

    def test_99d_idle_work_trees_reclaimed(self):
        # repo work trees keep build caches between jobs; idle ones go (least recently used first), busy ones stay
        home = TMP / "reclaim-home"
        (home / ".scaleout/bin").mkdir(parents=True)
        ctl = home / ".scaleout/bin/ctl"
        shutil.copy(ROOT / "node/unix/ctl.sh", ctl)
        ctl.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "SCALEOUT_NODE_HOME"}
        env["HOME"] = str(home)   # cleanup empties caches under $HOME: only the temp one
        c = lambda *a: subprocess.run([str(ctl), *a], env=env, check=True, stdout=subprocess.PIPE).stdout.decode().strip()
        src = TMP / "reclaim-src"
        src.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(src), *a], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        (src / "a.txt").write_text("one\n"); g("add", "a.txt"); g("commit", "-qm", "init")
        bare = c("repo-init", "r")
        g("push", "-q", bare, "HEAD:refs/scaleout/base")
        sha = g("rev-parse", "HEAD")
        w1, w2, w3 = (c("repo-checkout", "r", sha) for _ in range(3))
        self.assertEqual([Path(w).name for w in (w1, w2, w3)], ["r-wt1", "r-wt2", "r-wt3"])
        c("repo-unlock", w1); c("repo-unlock", w2)          # w3: a job still works in it
        old = time.time() - 5 * 86400
        os.utime(w1, (old, old))
        self.assertIn("work trees 1", c("gc", "3"))          # idle 5 days: gone; idle today: kept for its build cache
        self.assertFalse(Path(w1).exists())
        self.assertTrue(Path(w2).exists() and Path(w3).exists())
        self.assertIn("work trees dropped 1", c("cleanup", "", "999999"))   # short of disk: every idle one goes
        self.assertFalse(Path(w2).exists())
        self.assertTrue(Path(w3).exists(), "never the work tree of a running job")
        stale = time.time() - 13 * 3600                       # a crashed job's lock is stale after 12 hours
        os.utime(w3 + ".lock", (stale, stale))
        self.assertIn("work trees dropped 1", c("cleanup", "", "999999"))
        self.assertEqual(list((home / ".scaleout/repos").iterdir()), [Path(bare)])
        wl = subprocess.run(["git", "-C", bare, "worktree", "list"], check=True, stdout=subprocess.PIPE).stdout.decode()
        self.assertEqual(wl.count("\n"), 1, wl)
        self.assertEqual(Path(c("repo-checkout", "r", sha)).name, "r-wt1", "the next job makes its work tree again")

    def test_99h_slow_metrics_is_busy(self):
        """A machine that answered a moment ago but is too loaded to finish `ctl metrics` in time is busy, not offline: it
        takes no new job and keeps its running ones; a node that stays silent past the grace goes offline as before."""
        cfg = so.load_cfg()
        cfg["defaults"]["offline_grace_min"] = 10   # the shipped grace (the tests run with a shorter one)
        name = next(n for n in cfg["nodes"] if n in HOMES)
        so.refresh_metrics(cfg, [name], max_age=0)
        keep = so.Node.ctl
        so.Node.ctl = lambda self, verb, *a, **k: subprocess.CompletedProcess([], 124, b"", b"timeout") if verb == "metrics" else keep(self, verb, *a, **k)
        try:
            st = so.refresh_metrics(cfg, [name], max_age=0)[name]
            self.assertTrue(st["online"], st)
            self.assertEqual(so.node_health(cfg, name, st), "busy")
            st["last_ok"] = so.now() - 3600
            so.write_json(so.node_state_path(name), st)
            self.assertFalse(so.refresh_metrics(cfg, [name], max_age=0)[name]["online"], "silent past the grace: offline")
        finally:
            so.Node.ctl = keep
        st = so.refresh_metrics(cfg, [name], max_age=0)[name]
        self.assertEqual(so.node_health(cfg, name, st), "ok", "answers in time again: back to ok")

    def test_99d_check_model(self):
        """Jobs that only check and report go to check_model; what makes or judges stays. Their failures get counted, real or not."""
        yes = ("앱 E2E(Maestro)를 iOS 시뮬레이터에서 dev 로 돌리고 결과만 보고해 주세요. 앱 코드 · 흐름은 고치지 마세요(실패하면 원인과 스크린샷만).",
               "안드로이드 에뮬레이터 E2E 를 돌려 줘. 앱 코드는 고치지 말고, 실패하면 원인(앱 · 시험 · 환경)을 갈라 보고만 해.",
               "Run the full test suite in web/. Do not change code, report only.", "# 전체 테스트 · arm64 APK\n코드는 고치지 않는다.",
               "# 통합 E2E — iOS 전체 시나리오\n흐름(yaml)은 고쳐도 된다. 앱 코드(app/lib) · 서버는 고치지 않는다.",
               "에뮬레이터 E2E 를 돌려 줘. 앱 코드는 고치지 말고 보고만 해. 작업 사본은 브랜치 fix/notify 다.")
        no = ("게임별 주간 순위를 만들어 주세요. 서버 코드는 고치지 마세요. 테스트도 돌립니다.", "# AI 플레이테스트\n에뮬레이터에서 해 보고 평가한다. 코드는 고치지 않는다.",
              "폰에 새 게임이 있다. 아무 설명도 듣지 못했다. 에뮬레이터에서 해 보고 솔직한 소감. 코드는 고치지 않는다.",
              "E2E 를 돌리고 실패한 것은 고쳐 주세요.", "Review the tests in api/. Do not change code.", "에뮬레이터에서 돌려 본 뒤 남은 것을 고치는 일입니다. 서버 코드는 고치지 마세요.",
              "# E2E 도구 마무리 · 충돌 풀기\n앱 코드는 고치지 않는다.", "E2E 시나리오를 돌려 통과시켜 주세요.")
        for x in yes:
            self.assertTrue(so.is_check(x), x)
        for x in no:
            self.assertFalse(so.is_check(x), x)
        cfg = so.load_cfg()
        self.assertEqual(so.pick_model(cfg, yes[0], "default", "", "auto", False), ("", ""), "off until check_model is set")
        cfg["defaults"]["check_model"] = "claude-sonnet-5-5"
        pick = lambda p, agent="default", resume="", model="auto", check=False: so.pick_model(cfg, p, agent, resume, model, check)
        self.assertEqual(pick(yes[0]), ("claude-sonnet-5-5", "check"))
        self.assertEqual(pick(no[0]), ("", ""))
        self.assertEqual(pick(no[3], check=True), ("claude-sonnet-5-5", "check"))
        self.assertEqual(pick(yes[0], model="default"), ("", ""))
        self.assertEqual(pick(no[0], model="opus; ls"), ("opusls", "asked"))
        self.assertEqual(pick(yes[0], resume="abc"), ("", ""))
        self.assertEqual(pick(yes[0], agent="codex"), ("", ""))
        self.assertEqual(so.CHECK_LINE.findall("끝\n`SCALEOUT-CHECK: pass=12 fail=1 blocked=0`"), [("12", "1", "0")])
        jid = so.submit_job(so.load_cfg(), yes[0], node="n1", agent="default", model="auto")
        j = so.load_job(jid)
        self.assertNotIn("model", j)
        j.update({"model": "claude-sonnet-5-5", "model_why": "check", "status": "done", "finished_at": so.now(), "cost_usd": 0.5,
                  "check": {"pass": 3, "fail": 2, "blocked": 0}, "node": None})
        so.save_job(j)
        self.assertIn(f"scaleout check {jid} real=<n> false=<n>", so.check_text(j))
        so.cmd_check(argparse.Namespace(job=jid, counts=["real=1", "false=1"], days=14))
        r = so.check_rows(14)["claude-sonnet-5-5"]
        self.assertEqual((r["jobs"], r["fail"], r["real"], r["false"], r["open"]), (1, 2, 1, 1, 0))
        self.assertIn("real=1 false=1", so.check_text(so.load_job(jid)))
        with self.assertRaises(SystemExit):
            so.cmd_check(argparse.Namespace(job=jid, counts=["maybe=1"], days=14))
        self.assertEqual(so.job_answer(b'{"result":"x\\nSCALEOUT-CHECK: pass=1 fail=0 blocked=2"}').splitlines()[-1], "SCALEOUT-CHECK: pass=1 fail=0 blocked=2")
        self.assertEqual((so.pick_effort(cfg), so.pick_effort(cfg, "xhigh")), ("high", "xhigh"))
        with self.assertRaises(SystemExit):
            so.pick_effort(cfg, "huge")
        self.assertEqual(so.check_name({"model": "m", "effort": "high"}), "m (high)")
        ej = so.load_job(so.submit_job(cfg, yes[0], node="n1"))
        self.assertEqual((ej["model"], ej["model_why"], ej["effort"]), ("claude-sonnet-5-5", "check", "high"), "never without an effort")
        so.cmd_cancel(argparse.Namespace(job=ej["id"]))
        pj = so.load_job(so.submit_job(cfg, no[0], node="n1"))
        self.assertEqual((pj.get("model"), pj.get("effort")), (None, None), "the node's own model keeps its own effort")
        so.cmd_cancel(argparse.Namespace(job=pj["id"]))
        self.assertIn('--effort $effort', (ROOT / "node/unix/runner.sh").read_text())
        self.assertIn('--model $model', (ROOT / "node/unix/runner.sh").read_text())
        self.assertIn("MODEL=%s\\nEFFORT=%s", (ROOT / "node/unix/ctl.sh").read_text())

    def test_99h_unpin_and_hold(self):
        """A -w job that waited long enough and names nothing of its machine may go elsewhere; a machine on hold takes nothing."""
        cfg = so.load_cfg()
        keep = cfg["defaults"].get("unpin_min")
        cfg["defaults"]["unpin_min"] = 10
        ids = []
        def job(text, ago=15, **kw):
            jid = so.submit_job(cfg, text, node="n1", **kw)
            j = so.load_job(jid); j["created"] = so.now() - ago * 60
            j["repo"] = j.get("repo") or "/r"; so.save_job(j); ids.append(jid)
            return j
        try:
            self.assertTrue(so.may_move(cfg, job("Run the unit tests of app/ and report.")))
            self.assertTrue(so.may_move(cfg, job("전체 시험을 돌린다. 에뮬레이터 · 시뮬레이터 · apk 빌드는 하지 않는다(위젯 시험만). 커밋 금지.")))
            self.assertFalse(so.may_move(cfg, job("Run the unit tests.", ago=5)), "not yet")
            self.assertFalse(so.may_move(cfg, job("에뮬레이터를 띄워 화면을 찍는다.")))
            self.assertFalse(so.may_move(cfg, job("이 기계에서 걸리는 시간을 잰다.")))
            self.assertFalse(so.may_move(cfg, job("Files are in /home/me/out.")))
            self.assertFalse(so.may_move(cfg, job("Compare n1 with the rest of the macbook runs.")))
            self.assertFalse(so.may_move(cfg, job("Run the unit tests.", pin=True)), "--pin")
            self.assertFalse(so.may_move(cfg, job("Run the unit tests.", workdir="/w")), "a folder on that machine")
            j = job("Run the unit tests."); j["want_node"] = None
            self.assertFalse(so.may_move(cfg, j), "no pin, nothing to undo")
            j = job("Run the unit tests."); j["repo"] = ""
            self.assertFalse(so.may_move(cfg, j), "it works on what that machine has")
            cfg["defaults"]["unpin_min"] = 0
            self.assertFalse(so.may_move(cfg, job("Run the unit tests.")), "off")
            cfg["defaults"]["unpin_min"] = 10
            m = {n: {"online": True, "ts": so.now(), "mem_free_pct": 80, "mem_total_gb": 64, "disk_free_gb": 50, "load": 0.1, "cpus": 16,
                     "agents": ["claude"], "runner": True} for n in ("n1", "n2")}
            j = {"tags": [], "agent": "default", "id": "h1", "want_node": "n1"}
            self.assertEqual(so.pick_node(cfg, j, m, {}, {}, {}, {}, {}), "n1")
            cfg["nodes"]["n1"].update(hold_from=so.now() - 5, hold_until=so.now() + 600)
            why = {}
            self.assertIsNone(so.pick_node(cfg, j, m, {}, {}, {}, {}, why))
            self.assertIn("on hold until", why["n1"])
            self.assertEqual(so.pick_node(cfg, {**j, "want_node": None, "only": ["n1", "n2"]}, m, {}, {}, {}, {}, {}), "n2")
            cfg["nodes"]["n1"]["hold_from"] = so.now() + 300
            self.assertEqual(so.pick_node(cfg, j, m, {}, {}, {}, {}, {}), "n1", "the hold has not begun")
            lt = __import__("time").localtime(so.clock_time("07:30"))
            self.assertEqual((lt.tm_hour, lt.tm_min), (7, 30))
            self.assertGreater(so.clock_time("07:30"), so.now())
            lt = __import__("time").localtime(so.clock_time("11-25 09:00"))
            self.assertEqual((lt.tm_mon, lt.tm_mday, lt.tm_hour), (11, 25, 9))
        finally:
            for i in ids:
                (so.STATE_DIR / "jobs" / f"{i}.json").unlink()
            cfg["defaults"]["unpin_min"] = keep

    def test_99g_own_memory(self):
        """Once a node measures a job's own processes, what the whole machine grew by no longer decides what a job is reserved."""
        cfg = so.load_cfg()
        ids = []
        def done(mb, own):
            j = so.load_job(so.submit_job(cfg, "memory sample", node="n2"))
            j.update({"status": "done", "node": "n2", "mem_mb": mb, "finished_at": so.now(), **({"mem_own": True} if own else {})})
            so.save_job(j); ids.append(j["id"])
        try:
            for _ in range(4):
                done(14 * 1024, False)
            so._LEARNED["t"] = 0
            self.assertGreaterEqual(so.learned_mem("n2", "default"), 14)
            for _ in range(2):
                done(1500, True)
            so._LEARNED["t"] = 0
            self.assertIsNone(so.learned_mem("n2", "default"), "too few of the right kind: the default, not the old samples")
            done(2048, True)
            so._LEARNED["t"] = 0
            self.assertEqual(so.learned_mem("n2", "default"), 2.0)
        finally:
            for i in ids:
                (so.STATE_DIR / "jobs" / f"{i}.json").unlink()
            so._LEARNED["t"] = 0
        ids.clear()
        cfg = so.load_cfg(); was = cfg["nodes"]["n2"].get("os"); cfg["nodes"]["n2"]["os"] = "Linux"; so.save_cfg(cfg)
        try:
            for _ in range(4):
                done(14 * 1024, False)
            so._LEARNED["t"] = 0
            self.assertIsNone(so.learned_mem("n2", "default"), "a Linux node drops the old samples at once")
            self.assertEqual(so.job_mem_gb({"id": "x", "tags": []}, "n2"), so.DEFAULT_GB + 3)
            for _ in range(3):
                done(700, True)
            so._LEARNED["t"] = 0
            self.assertEqual(so.job_mem_gb({"id": "x", "tags": []}, "n2"), so.DEFAULT_GB, "never below the default")
        finally:
            for i in ids:
                (so.STATE_DIR / "jobs" / f"{i}.json").unlink()
            cfg = so.load_cfg(); cfg["nodes"]["n2"]["os"] = was; so.save_cfg(cfg); so._LEARNED["t"] = 0
        ctl = (ROOT / "node/unix/ctl.sh").read_text()
        self.assertIn('own_peak "$1"; printf', ctl)
        d = so.DEFAULTS if hasattr(so, "DEFAULTS") else None
        if d:
            self.assertGreater(d["cleanup_below_disk_gb"], d["min_free_disk_gb"] + 4)

    def test_99e_whatif_compactions(self):
        """A session that compacted at its own window is not free at a larger one: it goes on and compacts there later."""
        run = lambda n, start, step: [start + i * step for i in range(n)]
        ctx = run(27, 60000, 10000) + run(27, 60000, 10000) + run(27, 60000, 10000)     # compacted twice, at 320k
        reqs = {"s": [(str(i), c) for i, c in enumerate(ctx)]}
        small, big = so.whatif(reqs, 250000, 60000), so.whatif(reqs, 400000, 60000)
        self.assertGreaterEqual(big[1], 2, "the 780k it grew do not fit in one 400k window")
        self.assertGreater(small[1], big[1])
        self.assertGreater(big[0], small[0], "a larger window reads more on every step")

    def test_99f_job_skills(self):
        """With token saving on, a job loads no skill list unless its task names a skill or is about documents or charts."""
        src = (ROOT / "node/unix/runner.sh").read_text()
        fn = src[src.index("skills_off() {"):src.index("run_job() {")]
        home = TMP / "skills-home"
        (home / ".claude/skills/code-gen").mkdir(parents=True, exist_ok=True)
        (home / ".claude/skills/synced").mkdir(exist_ok=True)
        prompt = TMP / "skills-prompt.md"

        def off(text, **env):
            prompt.write_text(text)
            r = subprocess.run(["bash", "-c", fn + f'\nskills_off "{prompt}"'], env={"PATH": os.environ["PATH"], "HOME": str(home), "TOKEN_SAVING": "1", **env})
            return r.returncode == 0

        self.assertTrue(off("앱 화면을 고치고 테스트를 돌려 보고해 주세요."))
        self.assertTrue(off("Fix the login test. Files are synced already."))   # `synced` is a folder of skills, not a skill
        for text in ("code-gen 으로 화면을 만들어 주세요", "e2e 스킬대로", "use the review Skill", "지표 차트를 그려", "report.pdf 로 저장"):
            self.assertFalse(off(text), text)
        self.assertFalse(off("앱 화면을 고쳐 주세요.", TOKEN_SAVING="0"))
        self.assertFalse(off("앱 화면을 고쳐 주세요.", JOB_SKILLS="on"))
        self.assertIn('skills_off "$d/prompt.md" && cmd="$cmd --disable-slash-commands"', src)

    def test_99g_token_saving(self):
        """scaleout tokens: the window goes into Claude's settings here and on the nodes (node.conf too, so jobs get the
        rules); before a compaction a ledger is taken from the transcript, after it the notes and ledger come back word for
        word; near the window the agent is told once to write its notes; a fork from a large session is refused; off undoes it."""
        so.CLAUDE_SETTINGS = TMP / "claude-home/settings.json"
        so.CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        so.CLAUDE_SETTINGS.write_text(json.dumps({"model": "opus", "env": {"KEEP": "1"}}))
        nodes = [n for n in so.load_cfg()["nodes"] if n in HOMES]
        so.cmd_tokens(argparse.Namespace(action="on", window="250k", auto=None, fork_max=None))
        s = json.loads(so.CLAUDE_SETTINGS.read_text())
        self.assertEqual((s["model"], s["env"]), ("opus", {"KEEP": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "250000"}))
        for name in nodes:
            self.assertIn("TOKEN_SAVING=1\nCOMPACT_WINDOW=250000", (HOMES[name] / ".scaleout/node.conf").read_text())
            self.assertEqual(json.loads((HOMES[name] / ".claude/settings.json").read_text())["env"][so.WINDOW_ENV], "250000")
        # a session transcript at 150k
        proj = TMP / "tok-proj"
        (proj / ".git/info").mkdir(parents=True)
        tr = TMP / "tok-transcript.jsonl"
        rows = [{"type": "user", "timestamp": "2026-11-23T01:00:00Z", "message": {"role": "user", "content": "앱 화면 고쳐줘, 버튼은 노랑으로"}},
                {"type": "assistant", "timestamp": "2026-11-23T01:01:00Z", "message": {"id": "m1", "usage": {"input_tokens": 10, "cache_read_input_tokens": 150000},
                 "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/p/a.dart"}},
                             {"type": "tool_use", "name": "Bash", "input": {"command": "scaleout wait j20261123-010203-abcd -m 0"}},
                             {"type": "tool_use", "name": "TaskCreate", "input": {"subject": "버튼 색 바꾸기"}}]}},
                {"type": "user", "isCompactSummary": True, "timestamp": "2026-11-23T01:02:00Z", "message": {"role": "user", "content": "1. Primary Request and Intent"}},
                {"type": "user", "timestamp": "2026-11-23T01:02:00Z", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}]
        tr.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n")
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(proj))
        hook = lambda ev, payload: subprocess.run([sys.executable, str(ROOT / "orchestrator/scaleout.py"), "hook", ev], env=env,
                                                  input=json.dumps(payload).encode(), stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertEqual(so.transcript_context(str(tr)), 150010)
        ses = {"transcript_path": str(tr), "session_id": "s1s1s1s1-0000"}
        ctx_of = lambda out: json.loads(out)["hookSpecificOutput"]["additionalContext"]
        hook("precompact", dict(ses, trigger="auto"))
        ledger = (proj / ".scaleout/ledger-s1s1s1s1.md").read_text()
        for x in ("버튼은 노랑으로", "/p/a.dart", "j20261123-010203-abcd", "[pending] 버튼 색 바꾸기", "context 150k"):
            self.assertIn(x, ledger)
        self.assertNotIn("tool_result", ledger)
        self.assertNotIn("Primary Request", ledger, "a compaction's summary is not the user's words")
        self.assertIn(".scaleout/", (proj / ".git/info/exclude").read_text(), "kept out of git without touching .gitignore")
        notes = proj / ".scaleout/notes-s1s1s1s1.md"
        notes.write_text("결정: 노랑 버튼 (사용자)\n")
        # after a compaction each part comes back through a hook of its own, none longer than Claude Code takes from one hook
        rules = ctx_of(hook("session", dict(ses, source="compact")))
        for x in (f"{(250000 - so.RESERVE) // 1000}k tokens", str(notes), str(proj / ".scaleout/ledger-s1s1s1s1.md")):
            self.assertIn(x, rules)
        self.assertNotIn("결정: 노랑 버튼", rules)
        self.assertIn(f"read them now: {notes}, {proj / '.scaleout/ledger-s1s1s1s1.md'}", rules, "a session without the new hooks reads them itself")
        self.assertNotIn("read them now", ctx_of(hook("session", dict(ses, source="startup"))))
        self.assertLess(len(rules), so.HOOK_MAX)
        self.assertIn("결정: 노랑 버튼", ctx_of(hook("notes", dict(ses, source="compact"))))
        self.assertIn("버튼은 노랑으로", ctx_of(hook("ledger", dict(ses, source="compact"))))
        notes.write_text("# 긴 노트\n" + "가나다라 " * 4000)
        big = ctx_of(hook("notes", dict(ses, source="compact")))
        for x in (rules, big):
            self.assertLess(len(x), 10000)
        self.assertIn(f"the rest is in {notes}", big)
        notes.write_text("결정: 노랑 버튼 (사용자)\n")
        self.assertEqual(hook("notes", dict(ses, source="resume")).strip(), "", "a resumed conversation still has them")
        self.assertEqual(hook("ledger", dict(ses, source="resume")).strip(), "")
        # another session in the same folder: told where they are, never given them, and its own files stay apart
        other = ctx_of(hook("notes", {"source": "startup", "session_id": "zzzzzzzz-1"}))
        self.assertIn(str(notes), other)
        self.assertEqual(other.count("결정: 노랑 버튼"), 1, "its first line only, to recognize it")
        self.assertEqual(hook("ledger", {"source": "startup", "session_id": "zzzzzzzz-1"}).strip(), "")
        self.assertEqual(hook("notes", {"source": "compact", "session_id": "zzzzzzzz-1", "transcript_path": str(tr)}).strip(), "")
        # a session older than the PreCompact hook: its ledger is taken right after the compaction
        self.assertIn("ledger-oldsess1.md", ctx_of(hook("session", {"source": "compact", "session_id": "oldsess1-1", "transcript_path": str(tr)})))
        self.assertIn("버튼은 노랑으로", (proj / ".scaleout/ledger-oldsess1.md").read_text())
        n = len((so.TOKENS_DIR / "compactions.jsonl").read_text().splitlines())
        self.assertIn("버튼은 노랑으로", ctx_of(hook("ledger", {"source": "compact", "session_id": "oldsess1-1", "transcript_path": str(tr)})))
        self.assertEqual(len((so.TOKENS_DIR / "compactions.jsonl").read_text().splitlines()), n, "taken once")
        # notes.md of earlier versions: only for the session that wrote it
        legacy = proj / ".scaleout/notes.md"
        legacy.write_text("예전 노트\n")
        tr2 = TMP / "tok-transcript2.jsonl"
        tr2.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write", "input": {"file_path": str(legacy)}}]}}) + "\n")
        self.assertIn("예전 노트", ctx_of(hook("notes", {"source": "compact", "session_id": "legacy01", "transcript_path": str(tr2)})))
        self.assertEqual(hook("notes", {"source": "compact", "session_id": "legacy02", "transcript_path": str(tr)}).strip(), "")
        # in a worktree: its own folder (a session there may not write outside it)
        wt = proj / ".claude/worktrees/w1/lib"
        self.assertIn(str(proj / ".claude/worktrees/w1/.scaleout/notes-s1s1s1s1.md"), ctx_of(hook("session", dict(ses, source="startup", cwd=str(wt)))))
        # a long session: every part has its share and the whole fits
        tr3 = TMP / "tok-transcript3.jsonl"
        use = lambda name, inp: {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}
        tr3.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in
                                 [{"type": "user", "timestamp": "2026-11-23T01:00:00Z", "message": {"role": "user", "content": f"말 {i} " + "하" * 900}} for i in range(40)]
                                 + [use("TaskCreate", {"subject": f"할 일 {i} " + "나" * 200}) for i in range(40)]
                                 + [use("Edit", {"file_path": str(proj) + f"/lib/{'d' * 80}{i}.dart"}) for i in range(60)]
                                 + [use("Bash", {"command": f"echo {i} " + "x" * 400}) for i in range(40)]) + "\n")
        text = so.build_ledger(str(tr3), 0, str(proj))
        self.assertLessEqual(len(text), so.LEDGER_MAX)
        for x in ("## Task list", "할 일 39", "말 39", "## Files changed", "d59.dart", "## Recent commands", "echo 39"):
            self.assertIn(x, text)
        self.assertNotIn(str(proj) + "/lib", text, "paths in the project are short")
        # near the point where Claude Code compacts (250k - 35k): told once (notes older than 10 minutes), also by the Bash hook
        rows[1]["message"]["usage"]["cache_read_input_tokens"] = 200000
        tr.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n")
        old = time.time() - 3600
        os.utime(notes, (old, old))
        self.assertIn(str(notes), hook("ctx", ses))
        self.assertEqual(hook("ctx", ses).strip(), "")
        for f in (so.TOKENS_DIR / "nudge").glob("*.json"):
            f.unlink()
        self.assertIn(str(notes), hook("post", dict(ses, hook_event_name="PostToolUse", tool_use_id="t1")), "a session that has only the Bash hook")
        self.assertEqual(hook("post", dict(ses, tool_use_id="t2")).strip(), "")
        # forks: refused from a 150k session, other subagents pass
        deny = json.loads(hook("agent", {"transcript_path": str(tr), "tool_input": {"subagent_type": "fork"}}))
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(hook("agent", {"transcript_path": str(tr), "tool_input": {"subagent_type": "general-purpose"}}).strip(), "")
        # replay: compacting at 250k reads less than the real 50k → 850k session, and costs compactions
        reqs = {"s": [(f"t{i:02d}", 50000 * (i + 1)) for i in range(17)]}
        real = sum(c for _, c in reqs["s"])
        tot, comps = so.whatif(reqs, 250000, 92000)
        self.assertLess(tot, real)
        self.assertGreaterEqual(comps, 2)
        self.assertGreater(so.whatif(reqs, 150000, 92000)[1], comps)
        # steps of 2k from a 92k start, as sessions really grow: a window that leaves no room costs more than one that does
        steps = {"s": [(f"t{i:04d}", 92000 + 2000 * i) for i in range(400)]}
        cc = so.compaction_cost([], 250000)
        cost = lambda w: (lambda r: r[0] + r[1] * cc["cost"])(so.whatif(steps, w, cc["post"]))
        self.assertGreater(cost(150000), cost(250000))
        keep = so._today_requests, so.compaction_stats
        so._today_requests = lambda days=1.0: steps
        ev = lambda n: {"t": 1, "session": "s", "window": 250000, "ctx": 215000, "post": 92000, "write": 58000, "requests": n, "open": False, "reread": 0}
        try:
            for small in (120000, 150000):   # what an earlier version tuned itself down to: straight back to the floor
                cfg = so.load_cfg()
                cfg["tokens"]["window"] = small
                so.compaction_stats = lambda days=7: []
                self.assertGreaterEqual(so.tokens_autotune(cfg, apply=False)["to"], 200000)
            cfg = so.load_cfg()
            so.compaction_stats = lambda days=7: [ev(60)] * 4
            calm = so.tokens_autotune(cfg, apply=False)["to"]
            self.assertTrue(200000 <= calm <= 300000, calm)
            so.compaction_stats = lambda days=7: [ev(8)] * 4
            self.assertEqual(so.tokens_autotune(cfg, apply=False)["to"], 300000, "compacting every few steps: up")
            so.compaction_stats = lambda days=7: [dict(ev(60), post=160000)] * 4
            self.assertGreaterEqual(so.tokens_autotune(cfg, apply=False)["to"], 270000, "never under what a compaction leaves + room")
        finally:
            so._today_requests, so.compaction_stats = keep
        # what followed a compaction, measured from the transcript's own boundaries: a hook called ahead of time or twice does not count
        tr4 = TMP / "tok-transcript4.jsonl"
        iso = lambda sec: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sec))
        t0 = int(time.time()) - 5000
        req = lambda t, n, rid, path=None: {"type": "assistant", "timestamp": iso(t), "message": {"id": rid, "usage": {"cache_read_input_tokens": n - 50000, "cache_creation_input_tokens": 50000},
                                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": path}}] if path else []}}
        bound = lambda t, pre: {"type": "system", "subtype": "compact_boundary", "timestamp": iso(t), "compactMetadata": {"trigger": "auto", "preTokens": pre}}
        tr4.write_text("\n".join(json.dumps(x) for x in [req(t0, 192000, "a", "/p/x"), req(t0 + 60, 215000, "a2"), bound(t0 + 99, 218000), req(t0 + 100, 90000, "b"),
                                                          req(t0 + 110, 92000, "c", "/p/x"), req(t0 + 110, 92000, "c"), bound(t0 + 205, 216000), req(t0 + 210, 88000, "d")]) + "\n")
        log = so.TOKENS_DIR / "compactions.jsonl"
        kept = log.read_text()
        log.write_text("".join(json.dumps({"t": t, "session": "q", "transcript": str(tr4), "ctx": c, "window": 250000}) + "\n"
                               for t, c in ((t0 + 49, 215000), (t0 + 50, 215000), (t0 + 200, 214000))))
        st = so.compaction_stats()
        log.write_text(kept)
        self.assertEqual([(e["ctx"], e["post"], e["write"], e["requests"], e["reread"], e["open"]) for e in st],
                         [(218000, 90000, 50000, 2, 92000, False), (216000, 88000, 50000, 1, 0, True)])
        self.assertEqual(so.compaction_cost([dict(ev(60), window=150000)] * 4, 250000)["measured"], 0, "what a far smaller window left says nothing about this one")
        # the working folder changed since: the notes of the worktree are still found
        self.assertIn("결정: 노랑 버튼", ctx_of(hook("notes", dict(ses, source="compact", cwd=str(TMP)))))
        # off: everything undone, other settings kept
        so.cmd_tokens(argparse.Namespace(action="off", window=None, auto=None, fork_max=None))
        self.assertEqual(json.loads(so.CLAUDE_SETTINGS.read_text())["env"], {"KEEP": "1"})
        for name in nodes:
            self.assertNotIn("TOKEN_SAVING", (HOMES[name] / ".scaleout/node.conf").read_text())
        self.assertEqual(hook("agent", {"transcript_path": str(tr), "tool_input": {"subagent_type": "fork"}}).strip(), "")
        self.assertNotIn("token saving", hook("session", {"source": "startup"}).lower())

    @unittest.skipUnless(sys.platform == "darwin", "Xcode build caches live on macOS (plutil)")
    def test_99f_gc_drops_xcode_caches_and_dead_jobs(self):
        """Every work tree that built for iOS leaves a 4-8 GB Xcode cache: it goes with the work tree, and caches of
        workspaces that are gone go in gc. A job folder left running by a dead runner goes too, and a killed load job."""
        home = TMP / "dd-home"
        b = home / ".scaleout"
        for d in ("bin", "jobs", "work", "repos"):
            (b / d).mkdir(parents=True)
        ctl = b / "bin/ctl"
        shutil.copy(ROOT / "node/unix/ctl.sh", ctl)
        ctl.chmod(0o755)
        dd = home / "Library/Developer/Xcode/DerivedData"
        env = {k: v for k, v in os.environ.items() if k not in ("SCALEOUT_NODE_HOME", "DERIVED_DATA")}
        env["HOME"] = str(home)
        c = lambda *a: subprocess.run([str(ctl), *a], env=env, check=True, stdout=subprocess.PIPE).stdout.decode().strip()

        def cache(name: str, ws: str) -> None:
            (dd / name).mkdir(parents=True)
            plist = str(dd / name / "info.plist")
            subprocess.run(["plutil", "-create", "xml1", plist], check=True)
            subprocess.run(["plutil", "-insert", "WorkspacePath", "-string", ws, plist], check=True)
        live = home / "proj/ios/Runner.xcworkspace"
        live.mkdir(parents=True)
        wt = b / "repos/r-wt1"            # an idle repo work tree, five days old
        (wt / "ios").mkdir(parents=True)
        (wt / ".git").write_text("gitdir: nowhere\n")
        cache("Live", str(live))
        cache("Gone", str(home / "deleted/ios/Runner.xcworkspace"))
        cache("Unmounted", "/Volumes/no-such-disk-xyz/app/ios/Runner.xcworkspace")
        cache("WorkTree", str(wt / "ios/Runner.xcworkspace"))
        old = time.time() - 5 * 86400
        os.utime(wt, (old, old))
        dead, alive = b / "jobs/j-dead", b / "jobs/j-alive"
        for d, pid in ((dead, "99999999"), (alive, str(os.getpid()))):
            d.mkdir()
            (d / "started").write_text("1")
            (d / "pid").write_text(pid)
            for p in (d / "started", d / "pid", d):
                os.utime(p, (old, old))
        load = b / "work/load.123"
        load.mkdir()
        (load / "hold").write_text("")
        os.utime(load, (time.time() - 3 * 3600,) * 2)
        out = c("gc", "3")
        self.assertIn("removed 1, work trees 1, xcode caches 1", out)
        self.assertEqual(sorted(p.name for p in dd.iterdir()), ["Live", "Unmounted"], "the work tree's cache went with it")
        self.assertFalse(dead.exists())
        self.assertTrue(alive.exists(), "never a job whose process still runs")
        self.assertFalse(load.exists())



class DispatchFailure(unittest.TestCase):
    """A node has room but the hand-over fails: the job must say why instead of waiting with nothing shown."""

    def test_99h_spec_placing(self):
        # parts: graphics by name, cores and memory; memory by kind, speed and modules
        self.assertEqual(so.gpu_power("NVIDIA GeForce GTX 1070 Ti", 8192), (8.2, "card"))
        self.assertEqual(so.gpu_power("NVIDIA GeForce GTX 1070", 8192), (6.5, "card"))
        self.assertEqual(so.gpu_power("Apple M1", 0, 8), (2.6, "built-in"))
        self.assertEqual(so.gpu_power("Apple M2", 0, 10), (3.6, "built-in"))
        self.assertEqual(so.gpu_power("NVIDIA RTX A9999", 24576), (28.8, "card"))   # unknown card: by its memory
        self.assertEqual(so.gpu_power("Intel Corporation UHD Graphics 630"), (0.5, "built-in"))
        self.assertEqual(so.gpu_power(""), (0.0, ""))
        ddr4 = {"mem_type": "DDR4", "mem_mts": 3200, "mem_modules": 2}
        self.assertEqual(so.mem_speed(ddr4, {}), (51.2, "DDR4-3200 x2"))
        self.assertEqual(so.mem_speed({**ddr4, "mem_mts": 2400}, {}), (38.4, "DDR4-2400 x2"))       # slower modules, less
        self.assertEqual(so.mem_speed({**ddr4, "mem_modules": 4}, {}), (51.2, "DDR4-3200 x4"))     # still two channels
        self.assertEqual(so.mem_speed(ddr4, {"mem_channels": 4})[0], 102.4)
        self.assertEqual(so.mem_speed({"gpu_name": "Apple M2", "mem_type": "LPDDR5"}, {}), (100.0, "LPDDR5"))
        self.assertEqual(so.mem_speed({"mem_type": "DDR5"}, {}), (76.8, "DDR5-4800"))
        self.assertEqual(so.mem_speed(ddr4, {"mem_gbps": 45})[0], 45.0)
        # kinds of work, from the task; "do not" sentences do not count
        need = lambda text, tags=(): so.job_needs({"text": text, "tags": list(tags)})
        self.assertEqual(need("Blender Cycles 로 렌더해서 PNG 저장"), "gpu")
        self.assertEqual(need("xvfb-run 으로 Godot 화면 캡처 31장"), "gpu")
        self.assertEqual(need("anything", ["gpu"]), "gpu")
        self.assertEqual(need("Godot --headless 로 C# 시험을 돌린다. 스크린샷은 찍지 않는다."), "build")
        self.assertEqual(need("dotnet test 전부 돌리고 보고만"), "build")
        self.assertEqual(need("이 함수가 어디서 불리는지 찾아 정리해줘"), "light")
        # guide words: "a+b" = both somewhere in the task
        self.assertTrue(so.asks("Godot 으로 띄워 스크린샷 31장", ["godot+스크린샷"]))
        self.assertFalse(so.asks("Godot --headless 로 C# 시험", ["godot+스크린샷"]))
        self.assertFalse(so.asks("Flutter E2E 마다 스크린샷", ["godot+스크린샷"]))
        self.assertTrue(so.asks("blender 렌더", ["godot+스크린샷", "blender"]))
        # placing: a graphics job goes to the card even when it is busier; a build goes where CPU is left
        cfg = so.load_cfg()
        cfg["nodes"] = {"card": {"max_jobs": 4, "agent": "claude"}, "mac": {"max_jobs": 2, "agent": "claude"}}
        cfg["defaults"]["max_load_per_cpu"] = 2
        base = {"online": True, "runner": True, "agents": ["claude"], "disk_free_gb": 200, "mem_free_pct": 60}
        card = {**base, "os": "Linux", "cpus": 16, "mem_total_gb": 32, "load": 8, "gpu": {"util": 30, "mem_used_mb": 900, "mem_total_mb": 8192},
                "spec": {"cpu": "AMD Ryzen 7 5700X", "gpu_name": "NVIDIA GeForce GTX 1070 Ti", "gpu_vram_mb": 8192, **ddr4}}
        mac = {**base, "os": "Linux", "cpus": 8, "mem_total_gb": 16, "load": 0, "gpu": {"util": 0},
               "spec": {"cpu": "Apple M1", "gpu_name": "Apple M1", "gpu_cores": 8, "mem_type": "LPDDR4"}}
        s = so.node_spec(cfg, "card", card)
        self.assertEqual((s["gpu"], s["gpu_tflops"], s["vram_gb"], s["mem"], s["mem_gbps"]), ("GTX 1070 Ti", 8.2, 8, "DDR4-3200 x2", 51.2))
        self.assertEqual(so.node_spec(cfg, "mac", mac)["gpu"], "Apple M1 8-core")
        self.assertIn("GTX 1070 Ti 8.2 TF 8 GB", so.spec_line(cfg, "card", card))
        render = {"id": "", "text": "Blender 렌더", "tags": [], "agent": "default"}
        build = {"id": "", "text": "dotnet test 전부", "tags": [], "agent": "default"}
        why: dict = {}
        self.assertEqual(so.pick_node(cfg, render, {"card": card, "mac": mac}, {"card": 1, "mac": 0}, why=why), "card")
        self.assertTrue(why["*"].startswith("gpu job"), why)
        self.assertEqual(so.pick_node(cfg, build, {"card": dict(card, load=0), "mac": mac}, {"card": 0, "mac": 0}), "card")   # idle: more cores
        self.assertEqual(so.pick_node(cfg, build, {"card": dict(card, load=30), "mac": mac}, {"card": 3, "mac": 0}), "mac")  # its CPU is taken
        # a full card takes no more graphics work while another machine can draw
        full = dict(card, gpu={"util": 99, "mem_used_mb": 900, "mem_total_mb": 8192})
        self.assertEqual(so.pick_node(cfg, render, {"card": full, "mac": mac}, {"card": 1, "mac": 0}), "mac")
        # a part the tables do not know is set by hand
        cfg["nodes"]["mac"]["gpu_tflops"] = 50
        self.assertEqual(so.node_spec(cfg, "mac", mac)["gpu_tflops"], 50.0)

    def test_99i_work_tree_locks_and_cancel(self):
        h = make_node("locks")
        b = h / ".scaleout"
        env = dict(os.environ, HOME=str(h), PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin")
        ctl = lambda *a: subprocess.run(["bash", str(b / "bin/ctl"), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
        (b / "repos").mkdir()
        lock = lambda i, jid, age_min=0: (
            (b / f"repos/r-wt{i}.lock").mkdir(),
            (b / f"repos/r-wt{i}.lock/job").write_text(jid + "\n" if jid else ""),
            os.utime(b / f"repos/r-wt{i}.lock", (time.time() - age_min * 60,) * 2))
        # cancel frees the work tree of that job once its agent has stopped
        sleeper = subprocess.Popen(["sleep", "60"])
        (b / "jobs/jA").mkdir()
        (b / "jobs/jA/started").write_text("")
        (b / "jobs/jA/pid").write_text(str(sleeper.pid))
        lock(1, "jA")
        lock(2, "jB")
        (b / "jobs/jB").mkdir()
        rows = ctl("repo-locks").stdout.decode().split("\n")
        self.assertIn(f"{b}/repos/r-wt1 jA 0", rows)
        self.assertEqual(ctl("cancel", "jA").stdout.decode().strip(), "cancelled")
        sleeper.wait(10)
        self.assertFalse((b / "repos/r-wt1.lock").exists(), "the cancelled job gave its work tree back")
        self.assertTrue((b / "repos/r-wt2.lock").exists(), "another job's lock stays")
        # a lock from an older version keeps no id: the orchestrator names the work tree
        lock(3, "")
        (b / "jobs/jC").mkdir()
        ctl("cancel", "jC", str(b / "repos/r-wt3"))
        self.assertFalse((b / "repos/r-wt3.lock").exists())
        # checkout: locks of jobs that are gone (an hour on) or cancelled come back; a live job's lock is passed over
        src = TMP / "lock-src"
        subprocess.run(["git", "init", "-q", str(src)], check=True)
        (src / "a.txt").write_text("a")
        subprocess.run(["git", "-C", str(src), "add", "."], check=True)
        subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a"], check=True)
        sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], stdout=subprocess.PIPE).stdout.decode().strip()
        bare = ctl("repo-init", "r").stdout.decode().strip()
        subprocess.run(["git", "-C", str(src), "push", "-q", bare, "HEAD:refs/heads/x"], check=True)
        shutil.rmtree(b / "repos/r-wt2.lock")
        for i in range(1, 9):
            lock(i, "gone", age_min=90) if i == 4 else lock(i, "jB")   # jB's folder exists: it is being handed over or runs
        out = ctl("repo-checkout", "r", sha, "jNew")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.decode().strip(), f"{b}/repos/r-wt4")
        self.assertEqual((b / "repos/r-wt4.lock/job").read_text().strip(), "jNew")
        # all held: no free work tree, past 8 when the node may run more jobs
        self.assertIn(b"no free work tree", ctl("repo-checkout", "r", sha, "jX").stderr)
        conf = (b / "node.conf").read_text()
        (b / "node.conf").write_text(conf.replace("MAX_JOBS=1", "MAX_JOBS=10"))
        out = ctl("repo-checkout", "r", sha, "jY")
        self.assertEqual(out.stdout.decode().strip(), f"{b}/repos/r-wt9", out.stderr)
        # the orchestrator's sweep: locks whose job is over, elsewhere, back in the queue or gone
        jobs = {"done1": {"status": "done"}, "run1": {"status": "running", "node": "locks", "repo_wt": "/w/r-wt2"},
                "else1": {"status": "running", "node": "other"}, "q1": {"status": "queued"}, "fresh": {"status": "dispatched", "node": "locks"}}
        lines = "/w/r-wt1 done1 3\n/w/r-wt2 run1 300\n/w/r-wt3 else1 5\n/w/r-wt4 q1 45\n/w/r-wt5 fresh 1\n/w/r-wt6 - 900\n/w/r-wt7 nojob 70\n/w/r-wt8 nojob2 5\n"
        self.assertEqual(so.stale_locks(lines, "locks", jobs.get), ["/w/r-wt1", "/w/r-wt3", "/w/r-wt4", "/w/r-wt7"])
        # a cancel written while a tick held an older copy stays; a node it was handed to meanwhile gets it stopped
        jid = "j-sticky"
        so.write_json(so.job_path(jid), {"id": jid, "status": "cancelled", "history": []})
        so.save_job({"id": jid, "status": "queued", "wait": "x: busy", "history": []})
        self.assertEqual(so.load_job(jid)["status"], "cancelled")
        so.save_job({"id": jid, "status": "dispatched", "node": "n9", "history": []})
        self.assertEqual(so.load_job(jid)["status"], "cancelled")
        self.assertIn(["n9", jid], so.read_json(so.STATE_DIR / "orphans.json", []))
        so.write_json(so.STATE_DIR / "orphans.json", [o for o in so.read_json(so.STATE_DIR / "orphans.json", []) if o[1] != jid])

    def test_99j_orchestrator_passes_over_tools_its_agent_cannot_run(self):
        lh = so.local_home()
        lh.mkdir(parents=True, exist_ok=True)
        conf = lh / "node.conf"
        keep = conf.read_text() if conf.exists() else None
        local, node = {"local": True}, {"host": "n"}
        job = lambda text, **k: dict({"id": "", "text": text}, **k)
        try:
            conf.write_text("NAME=orchestrator\nMAX_JOBS=2\n")
            for text in ("Godot 화면 고치기", "dotnet test 돌리기", "Blender 로 렌더", "에뮬레이터에서 E2E"):
                self.assertTrue(so.local_asks(local, job(text)), text)
            self.assertTrue(so.local_asks(local, job("앱 시험", tags=["emulator"])))
            self.assertEqual(so.local_asks(local, job("flutter test 돌리고 보고")), "")
            self.assertEqual(so.local_asks(local, job("코드 읽고 고치기. 에뮬레이터는 띄우지 않는다.")), "", "a sentence saying not to")
            self.assertEqual(so.local_asks(local, job("Godot 화면 고치기", want_node=so.LOCAL)), "", "-w sends it there anyway")
            self.assertEqual(so.local_asks(node, job("Godot 화면 고치기")), "", "nodes run in bypass mode")
            conf.write_text("NAME=orchestrator\nPERMISSION_MODE=bypass\n")
            self.assertEqual(so.local_asks(local, job("Godot 화면 고치기")), "")
        finally:
            conf.unlink() if keep is None else conf.write_text(keep)

    def test_99k_processes_a_job_left_behind(self):
        h = make_node("stray")
        b = h / ".scaleout"
        env = dict(os.environ, HOME=str(h), PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        ctl = lambda *a: subprocess.run(["bash", str(b / "bin/ctl"), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
        for w in ("r-wt1", "r-wt10", "r-wt2"):
            (b / "repos" / w / "sub").mkdir(parents=True)
        left = subprocess.Popen(["sleep", "300"], cwd=b / "repos/r-wt1/sub", start_new_session=True)
        other = subprocess.Popen(["sleep", "301"], cwd=b / "repos/r-wt10", start_new_session=True)
        held = subprocess.Popen(["sleep", "302"], cwd=b / "repos/r-wt2", start_new_session=True)
        try:
            time.sleep(0.5)
            rows = ctl("stray", str(b / "repos/r-wt1")).stdout.decode().splitlines()
            self.assertEqual([r.split()[0] for r in rows], [str(left.pid)], "only that folder, not r-wt10")
            self.assertEqual(rows[0].split(None, 2)[1:], ["0", "sleep 300"])
            self.assertEqual(ctl("stray", str(h)).stdout, b"", "never outside scaleout's job folders")
            # a lock given back stops what is left in its work tree
            (b / "repos/r-wt1.lock").mkdir()
            ctl("repo-unlock", str(b / "repos/r-wt1"))
            self.assertIsNotNone(left.wait(10), "stopped")
            self.assertIsNone(other.poll())
            # the runner looking after a job in that folder is never stopped
            fake = b / "bin/runner.sh"
            keep_runner = fake.read_text()
            fake.write_text("sleep 303\n")
            runner = subprocess.Popen(["/bin/bash", str(fake)], cwd=b / "repos/r-wt10", start_new_session=True)
            time.sleep(0.5)
            self.assertNotIn(str(runner.pid), ctl("stray", str(b / "repos/r-wt10")).stdout.decode())
            runner.kill(); runner.wait(); fake.write_text(keep_runner)
            # a job whose process is gone is not running, even without rc; cancelling it marks it over
            (b / "jobs/jDead").mkdir()
            (b / "jobs/jDead/started").write_text("")
            gone = subprocess.Popen(["true"]); gone.wait()
            (b / "jobs/jDead/pid").write_text(str(gone.pid))
            self.assertEqual(json.loads(ctl("metrics").stdout)["running"], 0)
            ctl("cancel", "jDead")
            self.assertEqual((b / "jobs/jDead/rc").read_text().strip(), "130")
            # cancelling a job whose lock names it does the same
            (b / "repos/r-wt2.lock").mkdir()
            (b / "repos/r-wt2.lock/job").write_text("jS\n")
            (b / "jobs/jS").mkdir()
            ctl("cancel", "jS")
            self.assertIsNotNone(held.wait(10))
            self.assertFalse((b / "repos/r-wt2.lock").exists())
        finally:
            for p in (left, other, held):
                p.kill()
                p.wait()

    def test_error_line_picks_the_git_reason(self):
        text = "To ssh://node/repo.git\n ! [remote rejected]   abc -> refs/scaleout/base/j1 (shallow update not allowed)\nerror: failed to push some refs to 'ssh://node/repo.git'"
        self.assertIn("failed to push", so.dispatch_error_line(text))
        self.assertEqual(so.dispatch_error_line(""), "")
        self.assertLessEqual(len(so.dispatch_error_line("fatal: " + "x" * 500)), 160)

    def test_tick_records_why_the_hand_over_failed(self):
        job = {"id": "j-test", "status": "queued", "history": []}
        saved = []
        real = (so.TickLock, so.load_cfg, so.refresh_metrics, so.all_jobs, so.pick_node, so.dispatch, so.save_job, so.maintain)

        class Lock:
            def __enter__(self): return True
            def __exit__(self, *a): return False

        def failing(cfg, j, name):
            j["dispatch_error"] = "could not send the repository: shallow update not allowed"
            return False

        so.TickLock, so.load_cfg, so.refresh_metrics = Lock, (lambda: {"nodes": {}}), (lambda cfg: {})
        so.all_jobs, so.pick_node, so.dispatch = (lambda: [job]), (lambda *a, **k: "n1"), failing
        so.save_job, so.maintain = (lambda j: saved.append(dict(j))), (lambda cfg, metrics: None)
        try:
            so.tick()
        finally:
            (so.TickLock, so.load_cfg, so.refresh_metrics, so.all_jobs, so.pick_node, so.dispatch, so.save_job, so.maintain) = real
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["wait"], "n1: could not send the repository: shallow update not allowed")
        self.assertNotIn("dispatch_error", job)
        self.assertTrue(saved)

class OutsideTheQueue(unittest.TestCase):
    """CI runner jobs on a machine: seen by scaleout, never stopped by it, and a reason to send tests to the pool."""

    @staticmethod
    def home(name: str) -> Path:
        """A node's home with its scripts, and stand-ins for xcrun, adb and osascript that answer from files and write down
        what they were asked to stop (never this machine's real simulators)."""
        h = TMP / name
        b = h / ".scaleout"
        for d in ("bin", "jobs", "work", "repos", "queue"):
            (b / d).mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "node/unix/ctl.sh", b / "bin/ctl")
        (b / "bin/ctl").chmod(0o755)
        (b / "node.conf").write_text("RUNNER=manual\nDEVICE_SCAN=off\n")
        (h / ".local/bin").mkdir(parents=True, exist_ok=True)
        stubs = {"xcrun": 'if [ "$2" = list ]; then cat "$HOME/sims" 2>/dev/null; else echo "xcrun $*" >> "$HOME/calls"; fi\n',
                 "adb": 'if [ "$1" = devices ]; then cat "$HOME/emus" 2>/dev/null; else echo "adb $*" >> "$HOME/calls"; fi\n',
                 "osascript": 'echo "osascript $*" >> "$HOME/calls"\n'}
        for tool, body in stubs.items():
            (h / ".local/bin" / tool).write_text("#!/bin/bash\n" + body)
            (h / ".local/bin" / tool).chmod(0o755)
        (h / "sims").write_text("    iPhone A (AAAAAAAA-0000-0000-0000-000000000001) (Booted)\n")
        (h / "emus").write_text("List of devices attached\nemulator-5554\tdevice\n")
        return h

    @staticmethod
    def env(h: Path) -> dict:
        keep = {k: v for k, v in os.environ.items() if k not in ("SCALEOUT_NODE_HOME", "SCALEOUT_JOB_ID", "SCALEOUT_ARTIFACTS", "DERIVED_DATA")}
        return dict(keep, HOME=str(h), PATH=f"{h}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin")

    def test_ci_jobs_are_measured(self):
        """`ctl metrics` counts the CI jobs running on the machine by their process, names their runners from the path and
        adds up the CPU of everything under them. A node that reports nothing reads as none."""
        h = self.home("ci-node")
        ctl = lambda *a, **k: subprocess.run(["bash", str(h / ".scaleout/bin/ctl"), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             env=k.get("env") or self.env(h), timeout=60).stdout.decode()
        self.assertEqual(json.loads(ctl("ci")), {"jobs": 0, "cpu": 0, "runners": []})
        self.assertEqual(json.loads(ctl("metrics"))["ci"]["jobs"], 0)
        a, b = fake_ci("mac-runner-1", "bin.2.338.2"), fake_ci("linux-runner-2")
        try:
            ci = json.loads(ctl("metrics"))["ci"]
            self.assertEqual((ci["jobs"], sorted(ci["runners"])), (2, ["linux-runner-2", "mac-runner-1"]))
            self.assertGreaterEqual(ci["cpu"], 0)
            self.assertEqual(so.ci_of({"ci": ci})[0], 2)
            # the CPU of a job is its worker's and everything under it: a stand-in ps gives the table
            (h / ".local/bin/ps").write_text('#!/bin/bash\ncase " $* " in *" -A "*) cat "$HOME/ps-table" ;; *) exec /bin/ps "$@" ;; esac\n')
            (h / ".local/bin/ps").chmod(0o755)
            (h / "ps-table").write_text(f"{a.pid} 1 10.0\n7000001 {a.pid} 150.5\n7000002 7000001 99.5\n7000003 1 500.0\n{b.pid} 1 0.0\n1 0 3.0\n")
            self.assertEqual(json.loads(ctl("ci"))["cpu"], 260)
            (h / ".local/bin/ps").unlink()
        finally:
            stop(a, b)
        self.assertEqual(json.loads(ctl("ci"))["jobs"], 0)
        # what the orchestrator reads from it
        self.assertEqual(so.ci_of({"ci": {"jobs": 2, "cpu": 310, "runners": ["a", "b"]}}), (2, 3.1, ["a", "b"]))
        self.assertEqual(so.ci_text({"ci": {"jobs": 1, "cpu": 283, "runners": ["mac-runner-1"]}}), "1 CI job (mac-runner-1, 2.8 cores)")
        self.assertEqual(so.ci_text({"ci": {"jobs": 2}}), "2 CI jobs")
        for none in ({}, {"ci": None}, {"ci": "x"}, {"ci": {}}, {"ci": {"jobs": "x"}}, {"ci": {"jobs": 0, "runners": ["a"]}}):   # an older node, a Windows node
            self.assertEqual(so.ci_of(none)[0], 0)
            self.assertEqual(so.ci_text(none), "")

    def test_top_status_and_waits_show_ci(self):
        """`scaleout top` and `status` show the CI jobs on a machine apart from the queue's jobs; with none they look as before.
        A job that waits for a machine whose load is its CI runner's says so."""
        import contextlib, io
        cfg = so.load_cfg()
        cfg["nodes"] = {"orchestrator": {"local": True, "label": "Mini", "os": "Darwin", "max_jobs": 2}, "pc": {"label": "PC", "os": "Linux", "max_jobs": 8}}
        base = {"online": True, "ts": so.now(), "mem_free_pct": 60, "mem_total_gb": 16, "disk_free_gb": 100, "load": 43.0, "cpus": 8,
                "running": 0, "queued": 0, "runner": True, "agents": ["claude"], "os": "Darwin"}
        lu = type("U", (), {"window": lambda self, s: {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "msgs": 0}})()

        def top(mini, pc):   # the MACHINES, EFFICIENCY and WORK panels (the others show this machine's own sessions)
            so.write_json(so.node_state_path("orchestrator"), dict(base, **mini))
            so.write_json(so.node_state_path("pc"), dict(base, load=1.0, cpus=16, os="Linux", **pc))
            out, on = [], False
            for line in so.top_lines(cfg, lu, 5, 110):
                if line.startswith("╭─ "):
                    on = line.split()[1] in ("MACHINES", "EFFICIENCY", "WORK")
                if on:
                    out.append(line)
            return "\n".join(out)

        t_now, real_now = so.now(), so.now
        so.now = lambda: t_now   # "3m ago" must not tick over between two screens
        self.addCleanup(lambda: setattr(so, "now", real_now))
        plain = top({}, {})
        for word in ("ci1", "GitHub Actions", "CI jobs", "CI runner"):
            self.assertNotIn(word, plain)
        self.assertEqual(top({"ci": {"jobs": 0, "cpu": 0, "runners": []}}, {"ci": {"jobs": 0}}), plain, "no CI job: the same screen as before")
        busy = top({"ci": {"jobs": 1, "cpu": 283, "runners": ["mac-runner-1"]}}, {"ci": {"jobs": 3, "cpu": 90, "runners": ["a", "b", "c"]}})
        row = [x for x in busy.splitlines() if "Mini" in x and "orchestrator" in x][0]
        self.assertIn("ok ci1", row)
        self.assertEqual(so.vlen(row), so.vlen([x for x in plain.splitlines() if "Mini" in x and "orchestrator" in x][0]), "the row keeps its width")
        work = [x for x in busy.splitlines() if "GitHub Actions" in x]
        self.assertEqual(len(work), 2, "one line per machine")
        self.assertIn("1 CI job outside the queue · 2.8 cores · mac-runner-1", work[0])
        self.assertIn("Mini", work[0])
        self.assertIn("3 CI jobs outside the queue", work[1])
        self.assertIn("CI jobs 4", busy)
        self.assertTrue(all(so.vlen(x) <= 110 for x in busy.splitlines()), "nothing wider than the screen")
        stale = top({"ci": {"jobs": 1}, "ts": so.now() - 600}, {})
        self.assertNotIn("GitHub Actions", stale, "what an old measurement said is not shown as running now")
        # status: a ci column and a line below the queue, only while some machine runs CI jobs
        keep = so.refresh_metrics, so.load_cfg

        def status(mini):
            so.refresh_metrics = lambda cfg, names=None, max_age=None: {"orchestrator": dict(base, **mini), "pc": dict(base, load=1.0, cpus=16, os="Linux")}
            so.load_cfg = lambda: cfg
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    so.cmd_status(argparse.Namespace(names=[]))
            finally:
                so.refresh_metrics, so.load_cfg = keep
            return buf.getvalue()

        quiet, loud = status({}), status({"ci": {"jobs": 2, "cpu": 310, "runners": ["mac-runner-1", "mac-runner-2"]}})
        self.assertNotIn("outside the queue", quiet)
        self.assertEqual(status({"ci": {"jobs": 0}}), quiet)
        self.assertIn("outside the queue: Mini 2 CI jobs (mac-runner-1, mac-runner-2, 3.1 cores)", loud)
        head, mini_row, pc_row = loud.splitlines()[1:4]
        self.assertIn("jobs  ci  devices", head)
        self.assertRegex(mini_row, r"0\+0   2  ")
        self.assertRegex(pc_row, r"0\+0   -  ")
        self.assertEqual(len(loud.splitlines()[1]) - len(quiet.splitlines()[1]), 4)
        # why a job waits: the load is the CI runner's
        cfg["defaults"]["max_load_per_cpu"] = 2
        m = {"orchestrator": dict(base, ci={"jobs": 1, "cpu": 283, "runners": ["mac-runner-1"]})}
        why = {}
        self.assertIsNone(so.pick_node(cfg, {"tags": [], "agent": "default", "id": "w1", "want_node": "orchestrator"}, m, {}, {}, {}, {}, why))
        self.assertEqual(why["orchestrator"], "load 43.0 > 16, 1 CI job (mac-runner-1, 2.8 cores) running there")
        self.assertEqual(so.wait_reasons("orchestrator: " + why["orchestrator"]), ["CI jobs", "cpu load"])
        m["orchestrator"].pop("ci")
        self.assertIsNone(so.pick_node(cfg, {"tags": [], "agent": "default", "id": "w2", "want_node": "orchestrator"}, m, {}, {}, {}, {}, why))
        self.assertEqual(why["orchestrator"], "load 43.0 > 16")
        for n in ("orchestrator", "pc"):
            so.node_state_path(n).unlink()

    def test_insights_adds_up_work_outside_the_queue(self):
        """The 5-minute samples carry the CI jobs of each machine; insights adds them up with the heavy commands sessions ran here."""
        import contextlib, io
        keep = so.HISTORY, so.DIRECT_DIR, so.load_cfg, so.JOB_LOG
        d = TMP / "outside"
        (d / "direct").mkdir(parents=True, exist_ok=True)
        so.HISTORY, so.DIRECT_DIR, so.JOB_LOG = d / "history.jsonl", d / "direct", d / "jobs.jsonl"
        cfg = so.load_cfg()
        cfg["nodes"] = {"pc": {"label": "PC", "os": "Linux", "max_jobs": 8}}   # the orchestrator is not a node here
        so.load_cfg = lambda: cfg
        st = {"online": True, "ts": so.now(), "mem_free_pct": 60, "mem_total_gb": 32, "disk_free_gb": 100, "load": 3.0, "cpus": 16, "running": 0}
        job = fake_ci("mac-runner-1")
        try:
            so.sample_history({"pc": dict(st, ci={"jobs": 3, "cpu": 290, "runners": ["a", "b", "c"]})}, cfg)
            row = so.read_jsonl(so.HISTORY)[-1]
            self.assertEqual((row["nodes"]["pc"]["ci"], row["nodes"]["pc"]["ci_cores"]), (3, 2.9))
            self.assertEqual(row["orch"]["ci"], 1, "an orchestrator that is not a node counts its own")
        finally:
            stop(job)
        try:
            t = so.now()
            with open(so.HISTORY, "a") as f:
                for k in range(1, 12):   # 11 more samples: CI ran on the PC in 5 of them (6 with the first), never here again
                    x = dict(st, strain=0.2, neck="cpu", gates={}, cap=8, busy=0, **({"ci": 2, "ci_cores": 4.0} if k <= 5 else {}))
                    f.write(json.dumps({"t": t - k * 300, "orch": {"load": 2.0, "cpus": 8}, "nodes": {"pc": x}, "waiting": 0, "reasons": {}}) + "\n")
            for i, (cmd, busy) in enumerate((("flutter" + " test test/a_test.dart", "1 CI job(s) running here, load 43 on 8 cores"),
                                             ("flutter" + " test test/b_test.dart", "1 CI job(s) running here, load 40 on 8 cores"),
                                             ("xcodebuild" + " -workspace A archive", "load 30 on 8 cores"), ("npm" + " run build", ""))):
                so.write_json(so.DIRECT_DIR / f"toolu_o{i}.json", {"id": f"toolu_o{i}", "session": "s", "cwd": "/p", "cmd": cmd, "what": cmd, "started": t - 100,
                                                                    "finished": t - 100 + 20 * (i + 1), "status": "done", **({"busy": busy} if busy else {})})
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                so.cmd_insights(argparse.Namespace(days=7, json=False))
            out = buf.getvalue()
            self.assertIn("OUTSIDE THE QUEUE", out)
            self.assertIn("PC about 30m00s (50% of its samples, up to 3 at once, 3.8 cores)", out)
            self.assertIn(f"{so.label_of(cfg, so.LOCAL)} about 5m00s (8% of its samples, up to 1 at once", out)
            self.assertIn("heavy commands sessions ran on this machine: 4, 3m20s in all, longest 1m20s, 3 while it was busy (CI job or full load)", out)
            self.assertIn("flutter test 2 · xcodebuild 1 · npm run 1", out)
            self.assertIn("PC ran CI jobs in 50% of the samples", out)
            self.assertIn("3 heavy command(s) ran in sessions on this machine while it was busy", out)
            # nothing outside the queue: one line saying so
            so.HISTORY.write_text(json.dumps({"t": t, "orch": {"load": 1.0, "cpus": 8}, "nodes": {"pc": dict(st, strain=0.1, neck="cpu")}}) + "\n")
            shutil.rmtree(so.DIRECT_DIR)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                so.cmd_insights(argparse.Namespace(days=7, json=False))
            self.assertIn("OUTSIDE THE QUEUE  no CI runner job in the samples", buf.getvalue())
        finally:
            so.HISTORY, so.DIRECT_DIR, so.load_cfg, so.JOB_LOG = keep
        self.assertEqual(so.direct_kind("dart test/a_test.dart"), "dart test")
        self.assertEqual(so.direct_kind("emulator -avd Pixel"), "emulator")
        self.assertEqual(so.direct_kind(""), "-")

    def hook(self, cmd, conf="", ci=False, nodes=None, env=None, raw=None):
        """Run the offload hook on one command: this machine's load decided by hook.conf (MAX_LOAD_PER_CPU 100000 = never
        overloaded, 0 = always), a CI job by a stand-in process, the pool by node state files."""
        root = TMP / "busy"
        home, state, conf_dir = root / "home", root / "state", root / "conf"
        (home / ".config/scaleout").mkdir(parents=True, exist_ok=True)
        (home / ".config/scaleout/hook.conf").write_text("MAX_LOAD_PER_CPU=100000\n" + conf)
        shutil.rmtree(state / "nodes", ignore_errors=True)
        ok = {"online": True, "ts": so.now(), "mem_free_pct": 80, "disk_free_gb": 50, "runner": True, "load": 0.5, "cpus": 8, "running": 0}
        for name, st in ({"n9": {}} if nodes is None else nodes).items():
            so.write_json(state / "nodes" / f"{name}.json", dict(ok, **st))
        so.write_json(state / "nodes" / "orchestrator.json", ok)   # this machine itself is never "a node with room"
        so.write_json(conf_dir / "config.json", {"nodes": {"n9": {"label": "Pool Node"}, "orchestrator": {"local": True}}, "defaults": {"max_load_per_cpu": 2}})
        e = {k: v for k, v in os.environ.items() if k not in ("SCALEOUT_JOB_ID", "SCALEOUT_ARTIFACTS")}
        e.update({"HOME": str(home), "SCALEOUT_STATE": str(state), "SCALEOUT_CONF": str(conf_dir)}, **(env or {}))
        job = getattr(self, "_job", None)
        if ci and not job:
            self._job = fake_ci()
            self.addCleanup(lambda: self._job and stop(self._job))
        elif job and not ci:
            stop(job)
            self._job = None
        self._n = getattr(self, "_n", 0) + 1
        data = raw if raw is not None else json.dumps({"session_id": "s", "cwd": "/p", "tool_use_id": f"toolu_b{self._n}", "tool_input": {"command": cmd}}).encode()
        t0 = time.time()
        r = subprocess.run(["bash", str(ROOT / "agents/claude/offload-hook.sh")], input=data, env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertLess(time.time() - t0, 10, "the hook's own time limit")
        self.assertIn(r.returncode, (0, 2), r.stderr)
        return r.returncode, r.stderr.decode()

    LIGHT = ["ls -la", "git status", "git commit -m 'run pytest and go test before the release'", "grep -rn pytest .", "cat jest.config.js",
             "dart analyze test", "flutter analyze test/a_test.dart", "dart format lib test", "sed -n 1,5p tests/test_a.py", "npm install --save-dev jest vitest",
             "pip install pytest", "which pytest", 'echo "pytest tests -q"', "cat > notes.md <<'EOF'\npytest tests -q\ngo test ./...\nEOF",
             "python3 tests/test_orchestrator.py", "go vet ./...", "dotnet build", "npm run lint -- test", "rg 'go test' docs", "pytest --version",
             "vim vitest.config.ts", "python3 -m pip install -U pytest", "yarn add jest", "cd web && ls test", 'pytest "tests', "git log --grep 'bun test'"]
    TESTS = ["pytest tests/test_a.py -q", "cd web && npx vitest run a.test.ts", "FOO=1 timeout 600 python3 -m pytest -q", "go test ./pkg/...",
             "dotnet test Game.Tests", "yarn jest a.test.js", "bun test", "~/fvm/versions/3.35.6/bin/dart  test test/a_test.dart", "cd api; uv run pytest -x",
             "pnpm exec vitest run", "(cd web && jest a.test.js) 2>&1 | tail -5", "npx --yes vitest@1.6 run a.test.ts", "flutter --no-pub test test/a_test.dart",
             "sed -i '' 's/a/b/' x.py\npytest x.py"]

    def test_hook_sends_tests_to_the_pool_while_this_machine_is_busy(self):
        """A quick test stays here while this machine has room, as before. While a CI job runs here, or its load is full, it is
        refused with a short message, if a node has room. Reading, editing, git and analysis are never refused."""
        for cmd in self.LIGHT + self.TESTS:   # this machine has room: nothing changes
            self.assertEqual(self.hook(cmd)[0], 0, cmd)
        heavy = "cd app && " + "flutter" + " test test/a_test.dart"
        rc, msg = self.hook(heavy)
        self.assertEqual(rc, 2)
        self.assertIn("heavy work runs in the pool", msg)
        self.assertIn("free now: Pool Node", msg)
        # a CI job runs here
        for cmd in self.LIGHT:
            self.assertEqual(self.hook(cmd, ci=True)[0], 0, cmd)
        for cmd in self.TESTS:
            rc, msg = self.hook(cmd, ci=True)
            self.assertEqual(rc, 2, cmd)
            for word in ("this machine is busy now (1 CI job(s) running here, load ", "tests go to the pool too (free now: Pool Node)",
                         '| scaleout run --repo <git repo> [--subdir <path>] --check', "SCALEOUT_LOCAL=1"):
                self.assertIn(word, msg, cmd)
            self.assertLessEqual(len(msg.strip().splitlines()), 3, "a short message")
        rc, msg = self.hook(heavy, ci=True)
        self.assertEqual(rc, 2)
        self.assertIn("this machine is busy now (1 CI job(s) running here", msg)
        self.assertIn("scaleout submit", msg)
        # this machine's load is full
        rc, msg = self.hook(self.TESTS[0], conf="MAX_LOAD_PER_CPU=0\n")
        self.assertEqual(rc, 2)
        self.assertRegex(msg, r"this machine is busy now \(load \d+ on \d+ cores\)")
        self.assertNotIn("CI job", msg)
        self.assertEqual(self.hook("git status", conf="MAX_LOAD_PER_CPU=0\n")[0], 0)
        self.assertEqual(self.hook(self.TESTS[0], conf="MAX_LOAD_PER_CPU=1.5\n")[0] in (0, 2), True, "a fraction is a number here")
        # ways out, and settings
        self.assertEqual(self.hook("SCALEOUT_LOCAL=1 " + self.TESTS[0], ci=True)[0], 0, "must run here: a device attached")
        self.assertEqual(self.hook(self.TESTS[0], ci=True, env={"SCALEOUT_JOB_ID": "j1"})[0], 0, "already a scaleout job")
        self.assertEqual(self.hook(self.TESTS[0], ci=True, conf="BUSY_TESTS=off\n")[0], 0)
        self.assertEqual(self.hook(self.TESTS[0], ci=True, conf="OFFLOAD=off\n")[0], 0)
        self.assertEqual(self.hook(heavy, ci=True, conf="BUSY_TESTS=off\n")[0], 2, "heavy work goes as before")
        # sent only while a node has room
        self.assertEqual(self.hook(self.TESTS[0], ci=True, nodes={})[0], 0, "no node")
        self.assertEqual(self.hook(self.TESTS[0], ci=True, nodes={"n9": {"ts": so.now() - 600}})[0], 0, "not seen for 10 minutes")
        self.assertEqual(self.hook(self.TESTS[0], ci=True, nodes={"n9": {"online": False}})[0], 0)
        self.assertEqual(self.hook(self.TESTS[0], ci=True, nodes={"n9": {"mem_free_pct": 5}})[0], 0)
        self.assertEqual(self.hook(self.TESTS[0], ci=True, nodes={"n9": {"load": 40}})[0], 0, "a node over its load limit would only queue it")
        self.assertEqual(self.hook(heavy, ci=True, nodes={"n9": {"load": 40}})[0], 2, "heavy work waits for it, as before")
        # OFFLOAD=pressure: a CI job running here is pressure too
        self.assertEqual(self.hook(heavy, conf="OFFLOAD=pressure\nMIN_FREE=0\n")[0], 0)
        rc, msg = self.hook(heavy, ci=True, conf="OFFLOAD=pressure\nMIN_FREE=0\n")
        self.assertEqual(rc, 2)
        self.assertIn("1 CI job(s) running here", msg)
        rc, msg = self.hook(heavy, conf="OFFLOAD=pressure\nMIN_FREE=0\nMAX_LOAD_PER_CPU=0\n")
        self.assertIn("this machine is overloaded (load ", msg)
        # whatever comes in, an error never refuses a command
        for raw in (b"", b"not json", b'{"tool_input": {}}', b'{"tool_input": {"command": 5}}', json.dumps({"tool_input": {"command": "pytest 'a"}}).encode()):
            self.assertEqual(self.hook("", ci=True, raw=raw)[0], 0, raw)
        self.assertIn("free now: n9", self.hook(self.TESTS[0], ci=True, env={"SCALEOUT_CONF": "/nonexistent"})[1], "no config: the node's id")
        # a heavy command let through while this machine was busy is remembered as such (insights counts them)
        self.assertEqual(self.hook("SCALEOUT_LOCAL=1 " + heavy, ci=True)[0], 0)
        rec = so.read_json(TMP / "busy/state/direct" / f"toolu_b{self._n}.json", {})
        self.assertIn("1 CI job(s) running here", rec.get("busy", ""))
        self.assertEqual(self.hook("SCALEOUT_LOCAL=1 " + heavy)[0], 0)
        self.assertNotIn("busy", so.read_json(TMP / "busy/state/direct" / f"toolu_b{self._n}.json", {"busy": 1}))

    def test_cleanup_keeps_xcode_caches_while_a_ci_job_runs(self):
        """A CI job building for iOS keeps its build in DerivedData: the node's cleanup leaves it alone while one runs (the other
        caches go as before) and says so; it goes at the next cleanup."""
        h = self.home("ci-cleanup")
        dd, pip = h / "Library/Developer/Xcode/DerivedData", h / ".cache/pip"
        (dd / "Runner-abc/Build").mkdir(parents=True)
        pip.mkdir(parents=True)
        c = lambda *a: subprocess.run([str(h / ".scaleout/bin/ctl"), *a], env=self.env(h), check=True, stdout=subprocess.PIPE, timeout=120).stdout.decode().strip()
        job = fake_ci()
        try:
            out = c("cleanup", "", "0")
        finally:
            stop(job)
        self.assertIn("kept Xcode build caches (DerivedData): 1 CI job(s) running here", out.splitlines()[0])
        self.assertRegex(out.splitlines()[-1], r"^disk_free_gb \d+ -> \d+, work trees dropped 0$")
        self.assertTrue((dd / "Runner-abc/Build").is_dir())
        self.assertFalse(pip.exists(), "the other caches go as before")
        out = c("cleanup", "", "0")
        self.assertNotIn("kept", out)
        self.assertFalse(dd.exists())

    def test_idle_stops_only_what_jobs_started(self):
        """When a node goes idle its runner stops the simulators, emulators and build daemons its jobs started. Not the ones a
        CI runner on the same machine started: nothing at all while a CI job runs, and never a daemon that does not carry a
        scaleout job's id (one started by CI, by a person, or whose environment cannot be read)."""
        h = self.home("ci-release")
        b = h / ".scaleout"
        text = (ROOT / "node/unix/runner.sh").read_text()
        block = text[text.index("# ── simulators / emulators / build daemons"):text.index("agent_cmd() {")]
        (b / "release.sh").write_text('set -u\nB="$HOME/.scaleout"\n' + block + '\n"$@"\n')
        env = self.env(h)
        sh = lambda *a, **k: subprocess.run(["bash", str(b / "release.sh"), *a], env=dict(env, **k), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        calls = lambda: (h / "calls").read_text() if (h / "calls").exists() else ""
        runner_dir = "/home/ci/.scaleout/gh-runners/android-runner-1/_work"

        def daemon(**marks):   # a program whose environment can be read (python: not a system program on macOS), named like a build daemon
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "ScaleoutFakeDaemon"],
                                 env=dict({"PATH": "/usr/bin:/bin", "HOME": str(h)}, **marks), cwd=str(h))
            return p
        before = daemon(SCALEOUT_JOB_ID="j-earlier")                              # ran before the node got busy
        procs = [before]
        try:
            time.sleep(0.5)
            sh("baseline")
            self.assertIn(f"pid {before.pid}", (b / "devices.baseline").read_text())
            self.assertIn("sim AAAAAAAA-0000-0000-0000-000000000001", (b / "devices.baseline").read_text())
            ours = daemon(SCALEOUT_JOB_ID="j20261130-131335-cbe1", SCALEOUT_ARTIFACTS="/x/artifacts")
            by_ci = daemon(GITHUB_ACTIONS="true", RUNNER_WORKSPACE=runner_dir + "/app", GRADLE_USER_HOME=runner_dir + "/_temp/gradle-home")
            both = daemon(SCALEOUT_JOB_ID="j1", GITHUB_ACTIONS="true")              # a scaleout job id, and CI's mark: left alone
            in_runner = daemon(SCALEOUT_JOB_ID="j1", GRADLE_USER_HOME=runner_dir + "/_temp/gradle-home")
            person = daemon()                                                       # no mark at all: somebody's own build
            procs += [ours, by_ci, both, in_runner, person]
            (h / "sims").write_text((h / "sims").read_text() + "    iPhone B (BBBBBBBB-0000-0000-0000-000000000002) (Booted)\n")
            (h / "emus").write_text((h / "emus").read_text() + "emulator-5556\tdevice\n")
            time.sleep(0.5)
            self.assertEqual([sh("ours", str(p.pid)).returncode for p in (ours, by_ci, both, in_runner, person)], [0, 1, 1, 1, 1])
            self.assertEqual(sh("ours", "99999999").returncode, 1, "a process that cannot be read is not ours")
            # a CI job runs on this machine: nothing is stopped, and the baseline stays for the next look
            job = fake_ci("android-runner-1")
            try:
                sh("release")
            finally:
                stop(job)
            self.assertEqual(calls(), "")
            self.assertTrue(all(p.poll() is None for p in procs))
            self.assertTrue((b / "devices.baseline").exists())
            # KEEP_DEVICES=1 still means: stop nothing, ever
            keep_base = (b / "devices.baseline").read_text()
            sh("release", KEEP_DEVICES="1")
            self.assertEqual(calls(), "")
            (b / "devices.baseline").write_text(keep_base)
            # no CI job any more: what the jobs started goes, and only that
            sh("release")
            self.assertIsNotNone(ours.wait(10), "the daemon a scaleout job started is stopped")
            time.sleep(0.3)
            self.assertEqual([p.poll() for p in (before, by_ci, both, in_runner, person)], [None] * 5)
            stopped = calls()
            self.assertIn("xcrun simctl shutdown BBBBBBBB-0000-0000-0000-000000000002", stopped)
            self.assertIn("adb -s emulator-5556 emu kill", stopped)
            self.assertNotIn("AAAAAAAA", stopped)
            self.assertNotIn("emulator-5554", stopped)
            self.assertNotIn("osascript", stopped, "a simulator is still booted: the Simulator app stays")
            self.assertFalse((b / "devices.baseline").exists())
            self.assertIn("idle: stopped 3 simulator/emulator/daemon(s) started by jobs", (b / "runner.log").read_text())
        finally:
            stop(*procs)

    def test_idle_reaper_passes_over_a_machine_running_ci(self):
        """Simulators with no test running for reap_idle_min are shut down, on nodes and here. Not while a CI job runs on
        that machine: a simulator it booted and uses between its steps looks idle."""
        h = self.home("ci-reap")
        ctl = lambda *a: subprocess.run(["bash", str(h / ".scaleout/bin/ctl"), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(h), timeout=60).stdout.decode().strip()
        marker = h / ".scaleout/reap.active"
        marker.write_text("")
        old = time.time() - 3600
        os.utime(marker, (old, old))
        job = fake_ci()
        try:
            self.assertEqual(ctl("reap", "20"), "in use (CI job running)")
        finally:
            stop(job)
        self.assertFalse((h / "calls").exists(), "nothing was stopped")
        self.assertGreater(marker.stat().st_mtime, old + 3000, "the idle clock starts again after the CI job")
        # the orchestrator's own machine
        keep = so.run, so.shutil.which, so._REAP["t"]
        asked, ci_on = [], [True]

        def fake_run(cmd, input=None, timeout=None, check=False):
            asked.append(cmd)
            out = b""
            if cmd[:3] == ["xcrun", "simctl", "list"]:
                out = b"    iPhone A (AAAAAAAA-0000-0000-0000-000000000001) (Booted)\n"
            rc = 1 if cmd[0] == "pgrep" and not (cmd[1:] == ["-x", so.CI_PROC] and ci_on[0]) else 0
            return subprocess.CompletedProcess(cmd, rc, out, b"")
        so.run, so.shutil.which = fake_run, (lambda x: "/usr/bin/" + x if x == "xcrun" else None)
        mark = so.STATE_DIR / "reap.active"
        mark.parent.mkdir(parents=True, exist_ok=True)
        try:
            for on, stops in ((True, 0), (False, 1)):
                ci_on[0], so._REAP["t"] = on, 0.0
                mark.write_text("")
                os.utime(mark, (old, old))
                del asked[:]
                note = so.local_reap(20)
                self.assertEqual(sum(1 for x in asked if x[:3] == ["xcrun", "simctl", "shutdown"]), stops)
                self.assertEqual(bool(note), not on)
        finally:
            so.run, so.shutil.which, so._REAP["t"] = keep
            mark.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        for p in RUNNERS:
            try:
                os.killpg(p.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        shutil.rmtree(TMP, ignore_errors=True)
