#!/usr/bin/env python3
"""Fake executor. Emits the output shape of the executor named by FAKE_EXECUTOR
(qwen default, agy, claude, codex) and behaves as FAKE_MODE says (noop default).

Modes:
  write   write FAKE_FILE (relative to cwd), emit a result, then sleep forever (C3)
  noop    emit a success result, change nothing, exit 0
  quota   print the real quota message of the executor (executors.md samples), exit 1
  hang    emit only an init line, never a result, sleep forever
  linger  emit a result, then sleep forever
  escape  write into the path in FAKE_ESCAPE, emit a result, exit 0

Arguments are ignored, with one exception: an `agy` call whose argv holds `/usage` is the
window probe (executors.md section 3). It prints one `/usage` JSON object whose buckets
carry the next `remaining_fraction` popped from the JSON list in the file FAKE_USAGE_STATE
(the file is rewritten without it), then exits 0. An exhausted or missing list exits 3.

FAKE_NO_TURNS=1 (qwen, claude) drops the assistant event and `num_turns`, so the stream
carries no request count.

FAKE_UTILIZATION="0.10,0.15" (claude) emits one `rate_limit_event` per value, each with a
`unifiedWindows.seven_day.utilization`, instead of the bare status-only event.
"""
import json
import os
import sys
import time

EXEC = os.environ.get("FAKE_EXECUTOR", "qwen")
MODE = os.environ.get("FAKE_MODE", "noop")
USAGE = {"input_tokens": 100, "output_tokens": 5, "cache_read_input_tokens": 0,
         "total_tokens": 105}


def usage_probe():
    path = os.environ.get("FAKE_USAGE_STATE", "")
    try:
        with open(path) as fh:
            left = json.load(fh)
        frac = left.pop(0)
        with open(path, "w") as fh:
            json.dump(left, fh)
    except (OSError, ValueError, IndexError):
        sys.exit(3)
    buckets = [{"id": "gemini-5h", "window": "5h", "remaining_fraction": frac,
                "reset_time": "2026-11-18T09:00:00Z"},
               {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": frac,
                "reset_time": "2026-11-21T22:11:49Z"},
               {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.5,
                "reset_time": "2026-11-23T01:42:52Z"}]
    emit({"conversation_id": "probe", "status": "SUCCESS", "response": "usage", "num_turns": 0,
          "usage": {"total_tokens": 0},
          "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": buckets[:2]},
                                          {"name": "Claude and GPT models",
                                           "buckets": buckets[2:]}]}}})
    sys.exit(0)


def emit(obj):
    print(json.dumps(obj), flush=True)


def init():
    if EXEC == "codex":
        emit({"type": "thread.started", "thread_id": "fake-session"})
    elif EXEC != "agy":
        emit({"type": "system", "subtype": "init", "session_id": "fake-session",
              "model": "fake"})


def assistant():
    if EXEC not in ("agy", "codex") and not os.environ.get("FAKE_NO_TURNS"):
        emit({"type": "assistant", "session_id": "fake-session",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}]}})


def result():
    if EXEC == "codex":
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
        emit({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}})
        return
    if EXEC == "agy":
        emit({"conversation_id": "fake-session", "status": "SUCCESS", "response": "done",
              "duration_seconds": 1, "num_turns": 1, "usage": USAGE, "denied_actions": []})
        return
    if EXEC == "claude":
        resets_at = int(time.time()) + 7 * 86400
        utils = [u for u in os.environ.get("FAKE_UTILIZATION", "").split(",") if u]
        for u in utils:
            emit({"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed", "resetsAt": resets_at, "rateLimitType": "seven_day",
                "unifiedWindows": {"seven_day": {"utilization": float(u),
                                                 "resetsAt": resets_at, "status": "allowed"}}}})
        if not utils:
            emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})
    res = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10,
           "num_turns": 1, "result": "done", "session_id": "fake-session", "usage": USAGE}
    if os.environ.get("FAKE_NO_TURNS"):      # no request count of any kind in the stream
        del res["num_turns"]
    emit(res)


def sleep_forever():
    while True:
        time.sleep(3600)


def quota():
    msgs = {
        "qwen": "You've used up your weekly credits. Your credits are expected to reset "
                "in 1 hour. Please try again after the reset.",
        "agy": "agent executor error: RESOURCE_EXHAUSTED (code 429): Individual quota "
               "reached. Contact your administrator to enable overages. Resets in 1h0m0s.",
        "claude": "You've hit your limit \u00b7 resets 11pm (America/Anchorage)",
    }
    print(msgs.get(EXEC, msgs["qwen"]), flush=True)
    sys.exit(1)


def main():
    if EXEC == "agy" and "/usage" in sys.argv:
        usage_probe()
    if MODE == "quota":
        quota()
    init()
    assistant()
    if MODE == "hang":
        sleep_forever()
    if MODE == "write":
        with open(os.environ["FAKE_FILE"], "w") as fh:
            fh.write("fake work\n")
    elif MODE == "escape":
        with open(os.environ["FAKE_ESCAPE"], "w") as fh:
            fh.write("escaped\n")
    elif MODE not in ("noop", "linger"):
        print(f"unknown FAKE_MODE {MODE}", file=sys.stderr)
        sys.exit(2)
    result()
    if MODE in ("write", "linger"):
        sleep_forever()


main()
