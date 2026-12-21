"""Tests for `aa models refresh` classification, effort inference, and reporting."""
import json
from types import SimpleNamespace
from unittest import mock

from agent_pipeline import models_check
from agent_pipeline.selection import catalogue
from tests.helpers import HermeticTestCase


def _cfg(*executors: str):
    return SimpleNamespace(enabled_executors=list(executors), profiles={})


class ModelsRefreshTests(HermeticTestCase):
    def test_claude_drift_distinguishes_versions_from_aliases(self):
        ids = [m.model_id for m in catalogue.load_catalogue().values() if m.executor == "claude"]
        offered = {"claude-opus-9", "claude-sonnet-9", "claude-fable-6",
                   "claude-haiku-4-5", "claude-opus-5-20261101"}
        new, missing = models_check.compare("claude", ids, offered)
        self.assertEqual(new, ["claude-fable-6", "claude-opus-9", "claude-sonnet-9"])
        self.assertNotIn("opus", missing)
        self.assertNotIn("sonnet", missing)
        self.assertNotIn("fable", missing)
        self.assertNotIn("haiku", missing)
        self.assertNotIn("claude-opus-5", missing)
        self.assertNotIn("claude-haiku-4-5", missing)

    def test_also_known_names_are_not_new(self):
        new, _ = models_check.compare("claude", ["opus"], {"opus", "claude-opus-5-5"}, also_known=["claude-opus-5-5"])
        self.assertEqual(new, [])

    def test_also_known_names_are_not_missing(self):
        _, missing = models_check.compare("claude", ["opus"], {"opus"}, also_known=["claude-opus-5-5"])
        self.assertEqual(missing, [])

    def test_unknown_offered_name_still_new_with_also_known(self):
        new, _ = models_check.compare("claude", ["opus"], {"opus", "claude-opus-5-5", "claude-zeta-1"},
                                      also_known=["claude-opus-5-5"])
        self.assertEqual(new, ["claude-zeta-1"])

    def test_check_treats_reported_as_as_catalogued(self):
        cat = {"opus": SimpleNamespace(executor="claude", model_id="opus", offered=True,
                                       reported_as=("claude-opus-5-5",))}
        with mock.patch.object(models_check, "_check_listing", return_value={"opus", "claude-opus-5-5"}):
            rep = models_check.check(_cfg("claude"), catalogue=cat)
        self.assertEqual(rep.results[0].new, [])
        self.assertEqual(rep.results[0].missing, [])

    def test_lone_new_priced_model_is_not_frontier(self):
        listing = {"gpt-9-lone": {}}
        dev = {"openai": {"models": {"gpt-9-lone": {"cost": {"output": 10.0}}}}}
        with (
            mock.patch.object(models_check, "_probe_codex_details", return_value=listing),
            mock.patch.object(models_check, "fetch_models_dev", return_value=dev),
        ):
            models_check.refresh(_cfg("codex"), catalogue={}, today="2026-12-08")
        model = catalogue.load_catalogue()["gpt-9-lone"]
        self.assertNotIn("frontier", model.tags.get("purpose", ()))

    def test_new_agy_model_infers_efforts_purpose_and_disabled(self):
        offered = {
            "gemini-4-neon-high",
            "gemini-4-argon-high",
            "gemini-4-hydrogen-medium",
            "gemini-3.8-flash-medium",
            "gemini-9-ultra-xhigh",
            "gemini-9-ultra-low",
            "gemini-9-ultra-medium",
            "gemini-9-ultra-high",
            "gemini-9-mid-low",
            "gemini-9-mid-high",
            "gemini-9-nano-minimal",
            "gemini-9-nano-high",
            "gemini-9-plain",
        }
        dev_payload = {
            "google": {
                "models": {
                    "gemini-4-neon": {"cost": {"input": 3.0, "output": 15.0}},
                    "gemini-4-argon": {"cost": {"input": 2.0, "output": 10.0}},
                    "gemini-4-hydrogen": {"cost": {"input": 1.5, "output": 7.5}},
                    "gemini-3.8-flash": {"cost": {"input": 0.75, "output": 3.75}},
                    "gemini-9-ultra": {
                        "cost": {"input": 10.0, "output": 50.0},
                        "limit": {"context": 1_000_000, "output": 64_000},
                        "modalities": {"input": ["text", "image"]},
                        "reasoning": True,
                        "tool_call": True,
                    },
                    "gemini-9-mid": {"cost": {"input": 2.0, "output": 8.0}},
                    "gemini-9-nano": {"cost": {"input": 0.1, "output": 0.4}},
                }
            }
        }
        with (
            mock.patch.object(models_check, "probe_agy", return_value=offered),
            mock.patch.object(models_check, "fetch_models_dev", return_value=dev_payload),
        ):
            res = models_check.refresh(_cfg("agy"), today="2026-12-08")

        self.assertTrue(res.written)
        loaded = catalogue.load_catalogue()

        ultra = loaded["gemini-9-ultra"]
        self.assertFalse(ultra.enabled)
        self.assertEqual(ultra.model_id, "gemini-9-ultra-medium")
        self.assertEqual(ultra.efforts, ("low", "medium", "high", "xhigh"))
        self.assertEqual(ultra.default_effort, "medium")
        self.assertIn("cost-high", ultra.tags["facts"])
        self.assertEqual(ultra.tags["purpose"], ("frontier", "coding"))

        mid = loaded["gemini-9-mid"]
        self.assertFalse(mid.enabled)
        self.assertEqual(mid.model_id, "gemini-9-mid-high")
        self.assertEqual(mid.efforts, ("low", "high"))
        self.assertEqual(mid.default_effort, "high")
        self.assertIn("cost-mid", mid.tags["facts"])
        self.assertEqual(mid.tags["purpose"], ("coding",))

        nano = loaded["gemini-9-nano"]
        self.assertFalse(nano.enabled)
        self.assertEqual(nano.model_id, "gemini-9-nano-high")
        self.assertEqual(nano.efforts, ("minimal", "high"))
        self.assertEqual(nano.default_effort, "high")
        self.assertIn("cost-low", nano.tags["facts"])
        self.assertEqual(nano.tags["purpose"], ("fast", "cheap"))

        plain = loaded["gemini-9-plain"]
        self.assertFalse(plain.enabled)
        self.assertEqual(plain.model_id, "gemini-9-plain")
        self.assertEqual(plain.efforts, ())
        self.assertEqual(plain.default_effort, "default")

    def test_agy_mixed_plain_and_effort_suffix_loads_cleanly(self):
        offered = {"gemini-9-mix", "gemini-9-mix-high"}
        with (
            mock.patch.object(models_check, "probe_agy", return_value=offered),
            mock.patch.object(models_check, "fetch_models_dev", return_value={"google": {"models": {}}}),
        ):
            models_check.refresh(_cfg("agy"), today="2026-12-08")

        loaded = catalogue.load_catalogue()
        mix = loaded["gemini-9-mix"]
        self.assertEqual(mix.efforts, ("high",))
        self.assertEqual(mix.default_effort, "high")

    def test_new_codex_model_infers_efforts_and_purpose(self):
        codex_json = json.dumps({
            "models": [
                {
                    "slug": "gpt-9-dict",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "low", "description": "fast"},
                        {"effort": "medium", "description": "balanced"},
                        {"effort": "high", "description": "deep"},
                    ],
                    "default_reasoning_level": "high",
                },
                {
                    "slug": "gpt-9-str",
                    "visibility": "list",
                    "supported_reasoning_levels": ["low", "high"],
                    "default_reasoning_level": "invalid-level",
                },
                {
                    "slug": "gpt-9-cheap",
                    "visibility": "list",
                    "supported_reasoning_levels": ["minimal", "low", "medium"],
                },
                {
                    "slug": "gpt-9-hidden",
                    "visibility": "hide",
                    "supported_reasoning_levels": ["high"],
                },
            ]
        })
        dev_payload = {
            "openai": {
                "models": {
                    "gpt-9-dict": {"cost": {"input": 10.0, "output": 40.0}},
                    "gpt-9-str": {"cost": {"input": 2.0, "output": 8.0}},
                    "gpt-9-cheap": {"cost": {"input": 0.2, "output": 0.8}},
                }
            }
        }
        with mock.patch.object(models_check, "_run", return_value=codex_json):
            self.assertEqual(
                models_check.probe_codex(5.0),
                {"gpt-9-dict", "gpt-9-str", "gpt-9-cheap"},
            )

        with (
            mock.patch.object(models_check, "_run", return_value=codex_json),
            mock.patch.object(models_check, "fetch_models_dev", return_value=dev_payload),
        ):
            res = models_check.refresh(_cfg("codex"), today="2026-12-08")

        self.assertTrue(res.written)
        loaded = catalogue.load_catalogue()

        m_dict = loaded["gpt-9-dict"]
        self.assertFalse(m_dict.enabled)
        self.assertEqual(m_dict.efforts, ("low", "medium", "high"))
        self.assertEqual(m_dict.default_effort, "high")
        self.assertEqual(m_dict.tags["purpose"], ("frontier", "coding"))

        m_str = loaded["gpt-9-str"]
        self.assertFalse(m_str.enabled)
        self.assertEqual(m_str.efforts, ("low", "high"))
        self.assertEqual(m_str.default_effort, "low")
        self.assertEqual(m_str.tags["purpose"], ("coding",))

        m_cheap = loaded["gpt-9-cheap"]
        self.assertFalse(m_cheap.enabled)
        self.assertEqual(m_cheap.efforts, ("minimal", "low", "medium"))
        self.assertEqual(m_cheap.default_effort, "medium")
        self.assertEqual(m_cheap.tags["purpose"], ("fast", "cheap"))

    def test_existing_catalogued_models_keep_tags_purpose(self):
        before = catalogue.load_catalogue()
        orig_argon_purpose = before["gemini-4-argon"].tags["purpose"]
        orig_hydrogen_purpose = before["gemini-4-hydrogen"].tags["purpose"]
        self.assertEqual(orig_argon_purpose, ("frontier",))
        self.assertEqual(orig_hydrogen_purpose, ("fast", "cheap"))

        offered = {
            "gemini-4-neon-high",
            "gemini-4-argon-high",
            "gemini-4-hydrogen-medium",
            "gemini-3.8-flash-medium",
        }
        # Deliberately invert prices so existing models land in different price bands.
        dev_payload = {
            "google": {
                "models": {
                    "gemini-4-hydrogen": {"cost": {"input": 20.0, "output": 100.0}},
                    "gemini-4-neon": {"cost": {"input": 5.0, "output": 20.0}},
                    "gemini-3.8-flash": {"cost": {"input": 1.0, "output": 5.0}},
                    "gemini-4-argon": {"cost": {"input": 0.05, "output": 0.2}},
                }
            }
        }
        with (
            mock.patch.object(models_check, "probe_agy", return_value=offered),
            mock.patch.object(models_check, "fetch_models_dev", return_value=dev_payload),
        ):
            models_check.refresh(_cfg("agy"), today="2026-12-08")

        after = catalogue.load_catalogue()
        self.assertIn("cost-low", after["gemini-4-argon"].tags["facts"])
        self.assertEqual(after["gemini-4-argon"].tags["purpose"], orig_argon_purpose)
        self.assertIn("cost-high", after["gemini-4-hydrogen"].tags["facts"])
        self.assertEqual(after["gemini-4-hydrogen"].tags["purpose"], orig_hydrogen_purpose)

    def test_refresh_output_message_says_added_disabled(self):
        res = models_check.RefreshResult(new=["agy: gemini-9-ultra-medium"], written=True)
        lines = res.lines()
        self.assertEqual(
            lines[0],
            "new (added disabled; enable in models.toml or .agent-pipeline.toml):",
        )
        self.assertNotIn("now building candidates", "\n".join(lines))

    def test_check_and_refresh_use_agy_probe_timeout(self):
        self.assertEqual(models_check.AGY_PROBE_TIMEOUT_S, 15.0)
        with (
            mock.patch.object(models_check, "probe_agy", return_value={"gemini-4-neon-high"}) as probe_agy,
            mock.patch.object(models_check, "probe_codex", return_value={"gpt-5.4"}) as probe_codex,
        ):
            models_check.check(_cfg("agy", "codex"))
        probe_agy.assert_called_once_with(models_check.AGY_PROBE_TIMEOUT_S)
        probe_codex.assert_called_once_with(models_check.PROBE_TIMEOUT_S)

        with mock.patch.object(models_check, "probe_agy", return_value={"gemini-4-neon-high"}) as probe_agy:
            models_check.check(_cfg("agy"), budget_s=models_check.DOCTOR_BUDGET_S, clock=lambda: 0.0)
        probe_agy.assert_called_once_with(models_check.DOCTOR_BUDGET_S)

        with (
            mock.patch.object(models_check, "probe_agy", return_value={"gemini-4-neon-high"}) as probe_agy,
            mock.patch.object(models_check, "fetch_models_dev", return_value={"google": {"models": {}}}),
        ):
            models_check.refresh(_cfg("agy"), today="2026-12-08")
        probe_agy.assert_called_once_with(models_check.AGY_PROBE_TIMEOUT_S)


# Drift reported by `aa models check` on 2026-12-15 (AP-938). Pinned so the shipped
# catalogue keeps matching the provider listings it was reconciled against.
_DRIFT_NEW = {
    # claude-opus-5-5 and claude-sonnet-5-5 are NOT here: their full-name rows collide with the
    # reported_as of the opus and sonnet aliases (owner decision pending, AP-938 NOTES).
    "claude": ["claude-fable-5-2", "claude-haiku-5-5", "claude-opus-4-5", "claude-opus-4-5-20251101"],
    "codex": ["gpt-6.3-astra"],
    # agy compares by effort-stripped base; one row (gemini-4-carbon-high) covers low/medium/high.
    "agy": ["gemini-4-carbon-high"],
}
_DRIFT_MISSING = {
    "codex": ["gpt-5.6-sol", "gpt-5.6-terra"],
    "agy": ["gemini-3.8-flash-medium", "gemini-4-argon-high"],
}


class ModelsDriftResolvedTests(HermeticTestCase):
    def test_listed_new_models_are_catalogued_and_offered(self):
        by_id = {m.model_id: m for m in catalogue.load_catalogue().values()}
        for ex, ids in _DRIFT_NEW.items():
            for mid in ids:
                self.assertIn(mid, by_id, f"{ex}: {mid} has no catalogue row")
                self.assertTrue(by_id[mid].offered, f"{ex}: {mid} must be offered")
                self.assertEqual(by_id[mid].executor, ex)

    def test_listed_missing_models_are_retired_not_deleted(self):
        by_id = {m.model_id: m for m in catalogue.load_catalogue().values()}
        for ex, ids in _DRIFT_MISSING.items():
            for mid in ids:
                self.assertIn(mid, by_id, f"{ex}: {mid} row was deleted")
                self.assertFalse(by_id[mid].offered, f"{ex}: {mid} must have offered = false")

    def test_check_sees_no_drift_for_listed_models(self):
        cat = catalogue.load_catalogue()
        for ex in ("claude", "codex", "agy"):
            offered = {m.model_id for m in cat.values() if m.executor == ex and m.offered}
            new, missing = models_check.compare(ex, [m.model_id for m in cat.values() if m.executor == ex and m.offered], offered)
            self.assertEqual((new, missing), ([], []), ex)
        # The listing the orchestrator saw: every listed new id is offered, every listed missing id is not.
        for ex, ids in _DRIFT_NEW.items():
            offered = {m.model_id for m in cat.values() if m.executor == ex and m.offered} | set(ids)
            catalogued = [m.model_id for m in cat.values() if m.executor == ex and m.offered]
            self.assertEqual(models_check.compare(ex, catalogued, offered)[0], [], ex)

    def test_claude_5_6_and_helium_known(self):
        by_id = {m.model_id: m for m in catalogue.load_catalogue().values()}
        self.assertIn("claude-opus-5-6", by_id["opus"].reported_as)
        self.assertIn("claude-sonnet-5-6", by_id["sonnet"].reported_as)
        self.assertFalse(by_id["gemini-helium-high"].enabled)
        self.assertEqual(by_id["gemini-helium-high"].efforts, ("low", "medium", "high", "xhigh"))

    def test_switched_on_models_and_claude_alias_rule(self):
        by_id = {m.model_id: m for m in catalogue.load_catalogue().values()}
        self.assertTrue(by_id["gpt-6.3-astra"].enabled)
        self.assertTrue(by_id["gemini-4-carbon-high"].enabled)
        self.assertEqual(by_id["gpt-6.3-astra"].default_effort, "low")
        self.assertEqual(by_id["gemini-4-carbon-high"].default_effort, "high")
        self.assertEqual(by_id["gemini-4-carbon-high"].efforts, ("low", "medium", "high"))
        for mid in ("claude-fable-5-2", "claude-haiku-5-5", "claude-opus-4-5", "claude-opus-4-5-20251101"):
            self.assertFalse(by_id[mid].enabled, mid)
            self.assertIsNone(by_id[mid].price, mid)
