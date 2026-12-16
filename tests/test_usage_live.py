"""Opt-in checks that enabled providers still expose live usage readings."""
import os
import time
import unittest
from pathlib import Path


@unittest.skipUnless(os.environ.get("AP_LIVE_USAGE") == "1", "set AP_LIVE_USAGE=1 to run live usage probes")
class LiveUsageTests(unittest.TestCase):
    def test_enabled_provider_readers_return_a_live_reading(self):
        from agent_pipeline.config import load_config
        from agent_pipeline.usage import BUILTIN_READERS, load_builtin, read_with_status

        config = load_config(Path.cwd())
        load_builtin()
        enabled = set(config.enabled_executors)
        targets = [(kind, kind) for kind in BUILTIN_READERS if kind in enabled]
        targets.extend((profile.account, "kimi") for profile in config.profiles.values()
                       if profile.executor in enabled and profile.reader == "kimi")

        for account, provider in targets:
            with self.subTest(provider=provider, account=account):
                context = {"config": config, "now": time.time()}
                readings, raised = read_with_status(account, provider, context=context)
                cause = "reader raised an exception" if raised else "reader returned no readings"
                self.assertTrue(readings, f"{provider}: {cause}")
                valid = [r for r in readings if r.window and (
                    r.estimate if provider == "qwen" else
                    r.used is not None and 0 <= r.used <= 1)]
                self.assertTrue(valid, f"{provider}: no named window with a valid usage value")
                if provider != "qwen":
                    self.assertTrue(any(r.resets_at is not None for r in valid),
                                    f"{provider}: readings had no reset time")


if __name__ == "__main__":
    unittest.main()
