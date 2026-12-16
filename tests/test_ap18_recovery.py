"""AP-956: the 1.8 recovery features together, end to end, with real child processes.

Each pass builds a fresh temporary repository with its own state home, config home and
worktree root, puts a fake `claude` executable on PATH and starts every scenario at once as
real supervisor subprocesses (`ap run` or `supervisor.spawn`): two isolated workers A and B,
quota exhaustion, missing credentials, malformed events, a stale supervisor, a background
child, cancellation, token exhaustion, protected paths and the hard limits under a declared
silence. The fake reads its scenario from the brief on stdin. Interventions are real signals
(SIGTERM, SIGKILL) and every outcome is read back through `ap wait`.

The class runs the whole scenario set twice, each pass from fresh temporary directories, and
each test method checks its named fields on both passes. Every wait is bounded; the only real
time the module spends idle is the short run deadline of the timeout scenario.
"""
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, executors, state, supervisor, worktree
from agent_pipeline.config import CLASS_DEADLINES, load_config
from tests.helpers import copy_repo, git

PASSES = 2
TOKEN_CEILING = 1000            # [limits] tokens_small for every run in a pass
OVER_CEILING = 5000             # usage a worker reports to cross that ceiling
SHORT_DEADLINE_S = 8.0          # run deadline of the silence-past-deadline scenario
PASS_BOUND_S = 60.0             # every wait in a pass shares this bound
REAL_STATE = Path.home() / ".local" / "state" / "agent-pipeline"
REPO_NAME = "ap18-recovery-repo"
QUOTA_TEXT = "You've hit your limit · resets 11pm (America/Anchorage)"
SILENCE_A = {"category": "silence", "summary": "A: long build without output", "blocking": False, "seconds": 600}
SILENCE_PAST_DEADLINE = {"category": "silence", "summary": "longer than any class deadline", "blocking": False,
                         "seconds": 86400}
SILENCE_CEILING = {"category": "silence", "summary": "quiet but spending tokens", "blocking": False, "seconds": 600}
NOTE_B = {"category": "note", "summary": "B finished", "blocking": False}
NOTE_PROTECTED = {"category": "note", "summary": "touched the secret", "blocking": False, "paths": ["secret.txt"]}
NOTE_ALLOWED = {"category": "note", "summary": "touched the readme", "blocking": False, "paths": ["README.md"]}
MALFORMED = [
    "not json at all",
    json.dumps([1, 2]),
    json.dumps({"category": "rumour", "summary": "unknown category", "blocking": False}),
    json.dumps({"category": "note", "summary": "blocking is not a bool", "blocking": "no"}),
    json.dumps({"category": "note", "summary": "unknown key", "blocking": False, "extra": 1}),
    json.dumps({"category": "silence", "summary": "zero seconds", "blocking": False, "seconds": 0}),
]

CONFIG = f"""[project]
trunk = "trunk"
gate = "true"
never_send = ["secret.txt"]
never_send_mode = "sparse"

[limits]
tokens_small = {TOKEN_CEILING}

[profiles.fake]
base_url = "http://127.0.0.1:9"
key_env = "AP18_FAKE_PROFILE_KEY"
key_as = "ANTHROPIC_API_KEY"
model = "fake-model"
"""

# The fake provider. Its brief (stdin) is one JSON object naming the scenario.
FAKE_CLAUDE = r'''
import json, os, pathlib, subprocess, sys, time

text = sys.stdin.read()
spec = json.loads(text[text.index("{"):text.rindex("}") + 1])
mode = spec["mode"]
events = pathlib.Path(os.environ["AP_RUN_EVENTS"])
status = pathlib.Path(os.environ["AP_RUN_STATUS"])


def emit(obj):
    print(json.dumps(obj), flush=True)


def declare(*lines):
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("a") as fh:
        for line in lines:
            fh.write((line if isinstance(line, str) else json.dumps(line)) + "\n")


def mark(**data):
    path = pathlib.Path(spec["mark"])
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data))
    os.replace(part, path)


def silence_in_status(limit):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        try:
            value = json.loads(status.read_text()).get("silence")
        except (OSError, ValueError):
            value = None
        if value:
            return value
        time.sleep(0.05)
    return None


def usage(n):
    emit({"type": "assistant", "session_id": "sess-ap18",
          "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}],
                      "usage": {"input_tokens": n, "output_tokens": 0}}})


def result(text):
    emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": text,
          "session_id": "sess-ap18", "usage": {"input_tokens": 10, "output_tokens": 5}})


def hold():
    time.sleep(120)  # the supervisor or the test ends this long before


if mode == "quota":
    print(spec["text"], flush=True)
    sys.exit(1)
emit({"type": "system", "subtype": "init", "session_id": "sess-ap18", "model": "sonnet"})
if mode == "silence_hold":
    declare(spec["silence"])
    mark(silence=silence_in_status(30))
    hold()
elif mode == "ok_note":
    end = time.monotonic() + 30
    while not pathlib.Path(spec["after"]).exists() and time.monotonic() < end:
        time.sleep(0.05)
    declare(spec["note"])
    result("B done")
elif mode == "malformed":
    declare(*spec["lines"])
    result("malformed done")
elif mode == "protected":
    mark(secret_present=os.path.lexists("secret.txt"))
    declare(*spec["lines"])
    result("protected done")
elif mode == "hold":
    usage(50)
    mark(ready=True)
    hold()
elif mode == "dirty_hold":
    pathlib.Path("README.md").write_text("changed by the worker\n")
    pathlib.Path("work.txt").write_text("partial work\n")
    usage(50)
    mark(ready=True)
    hold()
elif mode == "background":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", spec["tag"]])
    mark(child=child.pid)
    result("left a child behind")
    sys.exit(0)
elif mode == "ceiling":
    usage(spec["tokens"])
    hold()
elif mode == "silence_ceiling":
    declare(spec["silence"])
    mark(silence=silence_in_status(30))
    usage(spec["tokens"])
    hold()
elif mode == "silence_deadline":
    declare(spec["silence"])
    mark(ready=True)
    hold()
else:
    sys.exit(f"unknown mode {mode!r}")
'''


def _listing(root: Path):
    """Every path under `root`, relative; None when `root` is absent. Atomic-write temp files
    are left out: another process may be mid-write when the listing is taken."""
    if not root.exists():
        return None
    out = []
    for base, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            if not name.endswith(".tmp"):
                out.append(str(Path(base, name).relative_to(root)))
    return sorted(out)


def _processes_inside(roots) -> list[tuple[int, str, str]]:
    """`(pid, cmdline, cwd)` of every process whose command line or working directory lies in
    one of `roots`, read from /proc."""
    keys = {str(r) for r in roots} | {os.path.realpath(r) for r in roots}
    hits = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cmd = Path("/proc", entry, "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            cmd = ""
        try:
            cwd = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            cwd = ""
        if any(k in cmd or cwd == k or cwd.startswith(k + os.sep) for k in keys):
            hits.append((int(entry), cmd.strip(), cwd))
    return hits


def _survivors(roots, timeout: float) -> list[tuple[int, str, str]]:
    """`_processes_inside(roots)` once it is empty, or what is left after `timeout` seconds."""
    _poll(lambda: not _processes_inside(roots), timeout)
    return _processes_inside(roots)


def _group_gone(pgid) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def _poll(predicate, timeout: float, interval: float = 0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := predicate():
            return value
        time.sleep(interval)
    return predicate()


class _Pass:
    """One run of every scenario from fresh temporary directories."""

    def __init__(self, number: int):
        self.number = number
        self.root = Path(tempfile.mkdtemp(prefix=f"ap18-pass{number}-"))
        self.state_home, self.config_home = self.root / "state", self.root / "config"
        self.worktree_root, self.bin, self.marks = self.root / "worktrees", self.root / "bin", self.root / "marks"
        for d in (self.state_home, self.config_home, self.bin, self.marks):
            d.mkdir()
        self.runs: dict[str, str] = {}          # scenario -> run_id
        self.payloads: dict[str, dict] = {}     # scenario -> final `ap wait` payload
        self.facts: dict[str, dict] = {}        # scenario -> observations taken while it ran
        self.errors: list[str] = []
        self.env: dict[str, str] = {}

    # -- setup ---------------------------------------------------------------------------
    def _make_repo(self) -> Path:
        repo = copy_repo(self.root, REPO_NAME)
        (repo / ".agent-pipeline.toml").write_text(CONFIG)
        (repo / "secret.txt").write_text("do not send\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "ap18 fixture")
        return repo

    def _write_fake(self) -> None:
        fake = self.bin / "claude"
        fake.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def mark(self, name: str) -> Path:
        return self.marks / f"{name}.json"

    def read_mark(self, name: str):
        try:
            return json.loads(self.mark(name).read_text())
        except (OSError, ValueError):
            return None

    # -- launching -----------------------------------------------------------------------
    def _ap(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _ap_run(self, name: str, spec: dict) -> None:
        code, out, err = self._ap("run", json.dumps(spec), "--model", "sonnet", "--task-class", "small",
                                  "--item", f"AP18-{name}")
        if code != 0:
            raise RuntimeError(f"ap run {name} failed ({code}): {err or out}")
        self.runs[name] = json.loads(out.strip().splitlines()[-1])["run_id"]

    def _spawn(self, name: str, spec: dict, *, executor="claude", model="sonnet", deadline_s=None) -> None:
        run_id = f"run-ap18-{name}-{uuid.uuid4().hex[:6]}"
        wt, base_sha = worktree.create(self.repo, load_config(self.repo), run_id, external=True)
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(json.dumps(spec))
        now = time.time()
        rec = state.RunRecord(
            run_id=run_id, item_id=f"AP18-{name}", executor=executor, model=model, cls="small",
            worktree=str(wt), branch=worktree.branch_for(run_id), base_sha=base_sha, brief_path=str(brief),
            started=now, deadline=now + (deadline_s if deadline_s is not None else CLASS_DEADLINES["small"]),
            state="starting", effort="default", host=socket.gethostname(),
        )
        state.save_run(self.repo, rec)
        supervisor.spawn(self.repo, rec)
        self.runs[name] = run_id

    def _launch(self) -> None:
        self._ap_run("A", {"mode": "silence_hold", "silence": SILENCE_A, "mark": str(self.mark("A"))})
        self._ap_run("B", {"mode": "ok_note", "note": NOTE_B, "after": str(self.mark("A"))})
        self._spawn("quota", {"mode": "quota", "text": QUOTA_TEXT})
        self._spawn("auth", {"mode": "hold", "mark": str(self.mark("auth"))}, executor="claude-fake", model="fake-model")
        self._spawn("malformed", {"mode": "malformed", "lines": MALFORMED})
        self._spawn("protected", {"mode": "protected", "lines": [NOTE_PROTECTED, NOTE_ALLOWED],
                                  "mark": str(self.mark("protected"))})
        self._spawn("stale", {"mode": "hold", "mark": str(self.mark("stale"))})
        self._spawn("background", {"mode": "background", "tag": str(self.root / "background-child"),
                                   "mark": str(self.mark("background"))})
        self._spawn("cancel", {"mode": "dirty_hold", "mark": str(self.mark("cancel"))})
        self._spawn("ceiling", {"mode": "ceiling", "tokens": OVER_CEILING})
        self._spawn("silence_deadline", {"mode": "silence_deadline", "silence": SILENCE_PAST_DEADLINE,
                                         "mark": str(self.mark("silence_deadline"))}, deadline_s=SHORT_DEADLINE_S)
        self._spawn("silence_ceiling", {"mode": "silence_ceiling", "silence": SILENCE_CEILING, "tokens": OVER_CEILING,
                                        "mark": str(self.mark("silence_ceiling"))})

    # -- interventions -------------------------------------------------------------------
    def _running(self, name: str, end: float) -> state.RunRecord:
        """The run record once the worker is up and has written its mark."""
        run_id = self.runs[name]

        def ready():
            rec = state.load_run(self.repo, run_id)
            return rec if rec.state == "running" and rec.pgid and self.read_mark(name) is not None else None

        rec = _poll(ready, max(0.1, end - time.monotonic()))
        if not rec:
            raise RuntimeError(f"{name}: worker never became ready")
        return rec

    def _signal_supervisor(self, name: str, sig: int, end: float) -> None:
        rec = self._running(name, end)
        facts = self.facts.setdefault(name, {})
        facts.update(pgid=rec.pgid, worker_pid=rec.pid, supervisor_pid=rec.supervisor_pid, mark=self.read_mark(name))
        os.kill(rec.supervisor_pid, sig)
        if sig == signal.SIGKILL:
            proc = supervisor._CHILDREN.get(rec.supervisor_pid)
            if proc is not None:
                proc.wait(max(0.1, end - time.monotonic()))
            facts["group_alive_after_supervisor_death"] = not _group_gone(rec.pgid)

    def _wait(self, name: str, end: float) -> None:
        timeout = f"{max(1.0, end - time.monotonic()):.1f}"
        code, out, err = self._ap("wait", self.runs[name], "--poll", "0.05", "--timeout", timeout)
        lines = out.strip().splitlines()
        payload = json.loads(lines[-1]) if lines else {}
        if code != 0:
            self.errors.append(f"ap wait {name} exited {code}: {err or out}")
        self.payloads[name] = payload
        rec = state.load_run(self.repo, self.runs[name])
        self.facts.setdefault(name, {}).update(record=rec)

    def _rescue(self) -> None:
        """Stop anything a failed pass left running: this pass's own supervisors only."""
        for name, run_id in self.runs.items():
            with contextlib.suppress(Exception):
                rec = state.load_run(self.repo, run_id)
                if rec.state in state.LIVENESS_STATES and rec.supervisor_pid in supervisor._CHILDREN:
                    os.kill(rec.supervisor_pid, signal.SIGTERM)
                    supervisor._CHILDREN[rec.supervisor_pid].wait(10)
                    self.errors.append(f"{name}: still live after the pass bound; supervisor terminated")
        for proc in list(supervisor._CHILDREN.values()):
            with contextlib.suppress(Exception):
                proc.wait(10)
                supervisor._reap(proc.pid)

    # -- the pass ------------------------------------------------------------------------
    def run(self) -> "_Pass":
        self.env = {
            "AP_STATE_HOME": str(self.state_home), "AP_CONFIG_HOME": str(self.config_home),
            "AP_WORKTREE_ROOT": str(self.worktree_root), "AP_TRANSCRIPT_DIR": str(self.root / "transcripts"),
            "AP_QWEN_USAGE_DIR": str(self.root / "qwen-usage"), "CODEX_HOME": str(self.root / "codex"),
            "PATH": os.pathsep.join((str(self.bin), os.environ.get("PATH", ""))),
            "AP_POLL_S": "0.05", "AP_HEARTBEAT_S": "0.2", "AP_LOCK_WAIT_DEFAULT_S": "0",
            "AP_MODELS_CHECK": "off", "AP_CLAUDE_USAGE_PROBE": "off",
        }
        (self.root / "transcripts").mkdir()
        end = time.monotonic() + PASS_BOUND_S
        with mock.patch.dict(os.environ, self.env), mock.patch.dict(executors._INSTALLED, clear=True):
            for var in ("AP_EXECUTOR_CLAUDE", "AP18_FAKE_PROFILE_KEY"):
                os.environ.pop(var, None)
            try:
                self.repo = self._make_repo()
                self._write_fake()
                self._launch()
                self._signal_supervisor("A", signal.SIGTERM, end)
                self._signal_supervisor("stale", signal.SIGKILL, end)
                self._signal_supervisor("cancel", signal.SIGTERM, end)
                for name in self.runs:
                    self._wait(name, end)
                for name in ("A", "stale", "background", "ceiling", "silence_ceiling", "silence_deadline"):
                    rec = self.facts[name]["record"]
                    self.facts[name]["group_gone"] = bool(rec.pgid) and bool(_poll(lambda: _group_gone(rec.pgid), 10))
                child = (self.read_mark("background") or {}).get("child")
                self.facts["background"]["child"] = child
                self.facts["background"]["child_gone"] = bool(child) and bool(_poll(
                    lambda: not Path(f"/proc/{child}").exists() or _group_gone(self.facts["background"]["record"].pgid), 10))
                self.facts["background"]["survivors"] = _survivors([self.root], 10)
            except Exception as exc:  # recorded and asserted by every test that needs this pass
                import traceback
                self.errors.append("".join(traceback.format_exception(exc)))
            finally:
                self._rescue()
        return self

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class Ap18RecoveryTests(unittest.TestCase):
    """Every scenario runs in both passes; each test checks its fields on each pass."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.real_state_before = _listing(REAL_STATE)
        cls.default_cache = Path.home() / ".cache" / "agent-pipeline" / worktree.safe_id(REPO_NAME)
        cls.default_cache_before = cls.default_cache.exists()
        cls.passes = []
        try:
            for n in range(1, PASSES + 1):
                cls.passes.append(_Pass(n).run())
            cls.survivors = _survivors([p.root for p in cls.passes], 10)
            cls.real_state_after = _listing(REAL_STATE)
        except BaseException:
            cls._cleanup_passes()
            raise

    @classmethod
    def _cleanup_passes(cls):
        for p in cls.passes:
            p.cleanup()

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_passes()
        super().tearDownClass()

    # 1. Two isolated workers: A interrupted during its declared silence, B completes.
    def test_worker_interrupted_during_silence_is_stopped_and_isolated_from_completing_worker(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                a, b, facts = p.payloads["A"], p.payloads["B"], p.facts["A"]
                self.assertTrue(facts["mark"]["silence"], "A was signalled before the supervisor saw its silence")
                self.assertTrue(facts["group_gone"], f"A's process group {facts['pgid']} is still alive")
                with self.assertRaises(ProcessLookupError):
                    os.killpg(facts["pgid"], 0)
                self.assertEqual(a["status"], "supervisor_error")
                self.assertEqual(a["events"], [SILENCE_A])
                self.assertEqual(a["events_rejected"], 0)
                self.assertIsNone(a["snapshot"])
                self.assertEqual(a["snapshot_absent"], "clean")
                self.assertTrue(a["report"].startswith("STATUS: supervisor_error"), a["report"])
                self.assertEqual(b["status"], "ok")
                self.assertEqual(b["events"], [NOTE_B])
                self.assertNotIn(SILENCE_A, b["events"])
                self.assertNotIn(NOTE_B, a["events"])
                self.assertNotEqual(a["worktree_path"], b["worktree_path"])
                for payload in (a, b):
                    self.assertTrue(Path(payload["worktree_path"]).is_relative_to(p.worktree_root))

    def test_interrupted_worker_wait_payload_names_a_stop_reason(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [])
                self.assertEqual(p.payloads["A"].get("stop_reason"), "interrupted")

    # 2. Failure modes, one per method.
    def test_quota_exhaustion(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                self.assertEqual(p.payloads["quota"]["status"], "quota")
                self.assertTrue((p.state_home / "quota.json").is_file(), "quota hit not recorded in the test's state home")

    def test_missing_credentials(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload, rec = p.payloads["auth"], p.facts["auth"]["record"]
                self.assertEqual(payload["status"], "auth")
                self.assertIsNone(rec.pid, "worker started without its profile key")
                self.assertIsNone(p.read_mark("auth"))

    def test_malformed_events(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload = p.payloads["malformed"]
                self.assertEqual(payload["status"], "ok")
                self.assertEqual(payload["events"], [])
                self.assertEqual(payload["events_rejected"], len(MALFORMED))
                self.assertFalse(payload["blocked"])

    def test_stale_supervisor(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload, facts = p.payloads["stale"], p.facts["stale"]
                self.assertTrue(facts["group_alive_after_supervisor_death"], "worker died with its supervisor")
                self.assertEqual(payload["status"], "orphaned")
                self.assertTrue(payload["report"].startswith("STATUS: orphaned"), payload["report"])
                self.assertTrue(facts["group_gone"], f"orphaned group {facts['pgid']} still alive after `ap wait`")

    def test_background_child(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload, facts = p.payloads["background"], p.facts["background"]
                self.assertTrue(facts["child"], "worker never reported its child")
                self.assertEqual(payload["status"], "incomplete")
                self.assertTrue(facts["group_gone"], "the worker's group survived")
                self.assertTrue(facts["child_gone"], f"background child {facts['child']} survived")
                self.assertEqual(facts["survivors"], [], "processes left inside the pass")

    def test_cancellation(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload = p.payloads["cancel"]
                self.assertEqual(payload["status"], "supervisor_error")
                self.assertIsInstance(payload["snapshot"], str)
                self.assertNotIn("snapshot_absent", payload)
                branch = p.facts["cancel"]["record"].branch
                self.assertEqual(git(p.repo, "rev-parse", branch), payload["snapshot"])
                self.assertEqual(sorted(git(p.repo, "diff", "--name-only", p.facts["cancel"]["record"].base_sha,
                                            payload["snapshot"]).splitlines()), ["README.md", "work.txt"])

    def test_token_exhaustion(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload = p.payloads["ceiling"]
                self.assertEqual(payload["status"], "ceiling_exceeded")
                self.assertEqual(payload["stop_reason"], "ceiling_exceeded")
                self.assertIsInstance(payload["tokens"], dict)
                self.assertGreater(payload["tokens"]["total"], TOKEN_CEILING)
                self.assertEqual(payload["tokens"]["ceiling"], TOKEN_CEILING)
                self.assertTrue(p.facts["ceiling"]["group_gone"])

    # 3. Protected paths.
    def test_protected_paths(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload = p.payloads["protected"]
                self.assertTrue((p.repo / "secret.txt").is_file(), "fixture lost its protected file")
                self.assertFalse(os.path.lexists(Path(payload["worktree_path"]) / "secret.txt"))
                self.assertEqual(p.read_mark("protected"), {"secret_present": False})
                self.assertEqual(payload["status"], "ok")
                self.assertEqual(payload["events"], [NOTE_ALLOWED])
                self.assertEqual(payload["events_rejected"], 1)

    # 4. Hard limits prevail over a declared silence.
    def test_deadline_prevails_over_longer_silence(self):
        self.assertGreater(SILENCE_PAST_DEADLINE["seconds"], max(CLASS_DEADLINES.values()))
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload, rec = p.payloads["silence_deadline"], p.facts["silence_deadline"]["record"]
                self.assertEqual(payload["status"], "timeout")
                self.assertEqual(payload["stop_reason"], "timeout")
                self.assertEqual(payload["events"], [SILENCE_PAST_DEADLINE])
                self.assertGreaterEqual(rec.ended, rec.deadline)
                self.assertLess(rec.ended, rec.started + SILENCE_PAST_DEADLINE["seconds"])
                self.assertTrue(p.facts["silence_deadline"]["group_gone"])

    def test_token_ceiling_prevails_during_silence(self):
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                self.assertEqual(p.errors, [], f"pass {p.number} did not run cleanly")
                payload = p.payloads["silence_ceiling"]
                self.assertTrue((p.read_mark("silence_ceiling") or {}).get("silence"),
                                "worker crossed the ceiling before its silence was in force")
                self.assertEqual(payload["status"], "ceiling_exceeded")
                self.assertEqual(payload["stop_reason"], "ceiling_exceeded")
                self.assertEqual(payload["events"], [SILENCE_CEILING])
                self.assertGreater(payload["tokens"]["total"], TOKEN_CEILING)
                self.assertTrue(p.facts["silence_ceiling"]["group_gone"])

    # 5. Two passes from fresh repositories leave nothing running and nothing outside them.
    @unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
    def test_two_passes_leave_no_process_and_touch_no_real_state(self):
        self.assertEqual(len(self.passes), PASSES)
        self.assertEqual(len({p.root for p in self.passes}), PASSES)
        self.assertEqual(len({p.repo for p in self.passes}), PASSES)
        self.assertEqual(self.survivors, [], "processes still running inside the temporary directories")
        self.assertEqual(self.real_state_after, self.real_state_before, f"{REAL_STATE} changed")
        self.assertEqual(self.default_cache.exists(), self.default_cache_before)
        tmp = Path(tempfile.gettempdir()).resolve()
        for p in self.passes:
            with self.subTest(pass_number=p.number):
                for key in ("AP_STATE_HOME", "AP_CONFIG_HOME", "AP_WORKTREE_ROOT"):
                    value = Path(p.env[key]).resolve()
                    self.assertTrue(value.is_relative_to(p.root.resolve()), f"{key}={value}")
                    self.assertTrue(value.is_relative_to(tmp), f"{key}={value}")
                for name, run_id in p.runs.items():
                    rec = p.facts[name]["record"]
                    self.assertNotIn(rec.state, state.LIVENESS_STATES, name)
                    if rec.worktree:
                        self.assertTrue(Path(rec.worktree).is_relative_to(p.worktree_root), name)


if __name__ == "__main__":
    unittest.main()
