#!/usr/bin/env python3
"""Run the test suite in parallel worker processes, stdlib only.

Each discovered module runs in its own subprocess. A module that times out
has its process group killed. After the pool drains, each failure is re-run
once on its own and reported as flaky if it passes or failed if it fails again.
Both outcomes make the runner exit nonzero.

    python3 tools/run_tests.py [-j N] [--timeout SECONDS] [-s TESTS_DIR]
                               [--budget SECONDS]
"""
import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

UNIT_WARNING_SECONDS = 120.0

_RAN = re.compile(r"^Ran (\d+) tests?", re.M)
_LEAKED = set()


def discover_modules(tests_dir: Path):
    """(cwd, [dotted module names]) for every importable test*.py under tests_dir.

    The glob matches unittest discover's default pattern. cwd is the first
    ancestor without an __init__.py, so `python3 -m unittest <module>` run from
    there imports the module exactly as discover would.
    """
    cwd = tests_dir
    while (cwd / "__init__.py").exists():
        cwd = cwd.parent
    modules = []
    for path in sorted(tests_dir.rglob("test*.py")):
        parts = path.relative_to(cwd).with_suffix("").parts
        if all((cwd.joinpath(*parts[:i]) / "__init__.py").exists()
               for i in range(1, len(parts))):
            modules.append(".".join(parts))
    return cwd, modules


def _kill_group(proc):
    """SIGKILL the child's whole process group (start_new_session made it one)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _group_pids(pgid):
    """Return live pids in a process group, excluding the already exited leader."""
    try:
        proc = subprocess.run(["ps", "-o", "pid=", "-g", str(pgid)],
                              capture_output=True, text=True)
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    return [pid for line in proc.stdout.splitlines()
            if (pid := int(line.strip())) != pgid]


def run_module(module: str, cwd: Path, timeout: float):
    """Run one module; return (module, passed, test_count, seconds, output).

    Never raises: a runner-side crash counts the module as failed, with the
    traceback as its output. The child runs in a new session so the timeout kill
    reaches its grandchildren too; its output is decoded defensively.
    """
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "unittest", module], cwd=str(cwd),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True)
        output = bytearray()
        reader = threading.Thread(target=lambda: output.extend(proc.stdout.read()),
                                  daemon=True)
        reader.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.wait()
            reader.join(timeout=5)
            output.extend(f"\n{module}: timed out after {timeout:g}s; killed\n".encode())
        else:
            leaked = _group_pids(proc.pid)
            if leaked:
                _LEAKED.add(module)
                for pid in leaked:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            reader.join(timeout=5)
            if leaked or reader.is_alive():
                _LEAKED.add(module)
                output.extend(f"\nleak: {module}\n".encode())
        if not reader.is_alive():
            proc.stdout.close()
        raw = bytes(output)
        out = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")
        count = int(m.group(1)) if (m := _RAN.search(out)) else 0
        return module, proc.returncode == 0 and module not in _LEAKED, count, time.monotonic() - start, out
    except Exception:
        return module, False, 0, time.monotonic() - start, traceback.format_exc()


def main(argv=None) -> int:
    _LEAKED.clear()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-j", "--jobs", type=int, default=None,
                    help="worker processes (default: CPU count, at most 8)")
    ap.add_argument("--timeout", type=float, default=600.0,
                    help="seconds a module may run before it is killed and "
                         "counted as failed (default: 600)")
    ap.add_argument("-s", "--start-dir", default=None,
                    help=f"tests directory (default: {REPO / 'tests'})")
    ap.add_argument("--budget", type=int, default=None,
                    help="report whether the suite wall time exceeds this many seconds")
    args = ap.parse_args(argv)

    tests_dir = Path(args.start_dir).resolve() if args.start_dir else REPO / "tests"
    if not tests_dir.is_dir():
        print(f"run_tests: no such tests directory: {tests_dir}", file=sys.stderr)
        return 2
    cwd, modules = discover_modules(tests_dir)
    if not modules:
        print(f"run_tests: no test modules under {tests_dir}", file=sys.stderr)
        return 2
    jobs_default = min(os.cpu_count() or 1, 8)
    jobs = max(1, min(args.jobs or jobs_default, len(modules)))

    results = {}
    unit_seconds = {}
    slow_units = set()
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_module, name, cwd, args.timeout)
                   for name in modules]
        for future in as_completed(futures):
            module, passed, count, secs, out = future.result()
            if secs > UNIT_WARNING_SECONDS:
                slow_units.add(module)
            results[module] = (passed, count, out)
            unit_seconds[module] = secs
            print(f"{'ok  ' if passed else 'FAIL'} {module} "
                  f"({count} tests, {secs:.1f}s)", flush=True)
    # Re-run each failure once on its own, after the pool has drained.
    flaky, pool_out = [], {}
    for module in sorted(m for m, r in results.items() if not r[0]):
        pool_out[module] = results[module][2]
        module, passed, count, secs, out = run_module(module, cwd, args.timeout)
        if secs > UNIT_WARNING_SECONDS:
            slow_units.add(module)
        results[module] = (passed, count, out)
        unit_seconds[module] = secs
        if passed:
            flaky.append(module)
        print(f"{'ok  ' if passed else 'FAIL'} {module} "
              f"({count} tests, {secs:.1f}s, re-run alone)", flush=True)
    elapsed = time.monotonic() - start

    failed = sorted(m for m, r in results.items() if not r[0])
    for module in failed:
        print(f"\n{'=' * 70}\nFAIL: {module}\n{'=' * 70}")
        print(results[module][2])
    for module in sorted(flaky):
        print(f"\n{'=' * 70}\nFLAKY (failed first, passed alone): {module}"
              f"\n{'=' * 70}")
        print(pool_out[module])
    total = sum(r[1] for r in results.values())
    print(f"\nRan {total} tests in {elapsed:.3f}s "
          f"({len(results)} units, {jobs} workers)\n")
    if args.budget is not None:
        if elapsed > args.budget:
            print(f"OVER BUDGET (wall {elapsed:.0f}s, budget {args.budget}s)")
            print("slowest:")
            for module, secs in sorted(unit_seconds.items(), key=lambda item: (-item[1], item[0]))[:5]:
                print(f"  {module} {secs:.1f}s")
        else:
            print(f"budget ok (wall {elapsed:.0f}s, budget {args.budget}s)")
    else:
        print("slowest:")
        for module, secs in sorted(unit_seconds.items(), key=lambda item: (-item[1], item[0]))[:5]:
            print(f"  {module} {secs:.1f}s")
    if flaky:
        print(f"FLAKY ({len(flaky)} of {len(results)} units: "
              + ", ".join(sorted(flaky)) + ")")
    if _LEAKED:
        print(f"LEAKED ({len(_LEAKED)} of {len(results)} units: "
              + ", ".join(sorted(_LEAKED)) + ")")
    for module in sorted(slow_units):
        print(f"WARNING: {module} exceeded {UNIT_WARNING_SECONDS:g}s")
    if failed:
        print(f"FAILED ({len(failed)} of {len(results)} units: "
              + ", ".join(failed) + ")")
        return 1
    if flaky:
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
