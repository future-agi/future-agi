"""Run from agentcc-gateway/: python3 -m unittest discover -s scripts"""
import json
import os
import re
import unittest

import merge_pricing as mp


def models_dev(provider_id, models):
    return {provider_id: {"models": models}}


class ConvertTest(unittest.TestCase):
    def test_provider_prefix_and_unit_conversion(self):
        api = models_dev("perplexity-agent", {
            "google/gemini-4-argon": {
                "cost": {"input": 2, "output": 10, "cache_read": 0.1},
                "limit": {"context": 1048576, "output": 65536},
                "tool_call": True,
            },
        })
        entries, skipped = mp.convert(api)
        entry = entries["perplexity/google/gemini-4-argon"]
        self.assertEqual(skipped, 0)
        self.assertEqual(entry["litellm_provider"], "perplexity")
        self.assertEqual(entry["mode"], "responses")
        self.assertAlmostEqual(entry["input_cost_per_token"], 2e-6)
        self.assertAlmostEqual(entry["output_cost_per_token"], 1e-5)
        self.assertAlmostEqual(entry["cache_read_input_token_cost"], 1e-7)
        self.assertEqual(entry["max_input_tokens"], 1048576)
        self.assertEqual(entry["source"], "models.dev")

    def test_provider_table(self):
        model = {"cost": {"input": 1, "output": 2}}
        for provider_id, key, provider in [
            ("google", "gemini/m", "gemini"),
            ("google-vertex", "vertex_ai/m", "vertex_ai"),
        ]:
            entries, _ = mp.convert(models_dev(provider_id, {"m": model}))
            self.assertEqual(entries[key]["litellm_provider"], provider)
            self.assertEqual(entries[key]["mode"], "chat")

    def test_unmapped_provider_is_ignored(self):
        entries, skipped = mp.convert(models_dev("some-reseller", {"m": {"cost": {"input": 1}}}))
        self.assertEqual((entries, skipped), ({}, 0))

    def test_unexpressible_price_is_skipped_and_counted(self):
        api = models_dev("google", {
            "tiered": {"cost": {"input": 2, "output": 12, "tiers": [{"input": 4}]}},
            "cache-write": {"cost": {"input": 2, "output": 12, "cache_write": 3}},
            "free": {"cost": {"input": 0, "output": 0}},
            "ok": {"cost": {"input": 2, "output": 12}},
        })
        entries, skipped = mp.convert(api)
        self.assertEqual(list(entries), ["gemini/ok"])
        self.assertEqual(skipped, 3)

    def test_embedding_mode(self):
        api = models_dev("google-vertex", {
            "emb": {"type": "embedding", "cost": {"input": 0.15, "output": 0}, "limit": {"context": 2048, "output": 1}},
        })
        entry = mp.convert(api)[0]["vertex_ai/emb"]
        self.assertEqual(entry["mode"], "embedding")
        self.assertNotIn("max_output_tokens", entry)


class MergeTest(unittest.TestCase):
    API = models_dev("google", {
        "shared": {"cost": {"input": 9, "output": 9}},
        "new": {"cost": {"input": 1, "output": 2}},
    })

    def test_upstream_wins_over_models_dev(self):
        upstream = {"gemini/shared": {"input_cost_per_token": 1e-6}}
        merged, counts = mp.merge(upstream, {}, self.API)
        self.assertEqual(merged["gemini/shared"], {"input_cost_per_token": 1e-6})
        self.assertEqual(merged["gemini/new"]["source"], "models.dev")
        self.assertEqual(counts["models.dev"], 1)

    def test_models_dev_entry_is_derived_again(self):
        stale = {"source": "models.dev", "input_cost_per_token": 1.0}
        merged, _ = mp.merge({}, {"gemini/new": stale}, self.API)
        self.assertAlmostEqual(merged["gemini/new"]["input_cost_per_token"], 1e-6)

    def test_entry_models_dev_dropped_is_kept(self):
        gone = {"source": "models.dev", "input_cost_per_token": 2e-6}
        merged, counts = mp.merge({}, {"gemini/gone": gone}, self.API)
        self.assertEqual(merged["gemini/gone"], gone)
        self.assertEqual(counts["kept"], 1)

    def test_upstream_taking_over_replaces_models_dev_entry(self):
        current = {"gemini/new": {"source": "models.dev", "input_cost_per_token": 1e-6}}
        upstream = {"gemini/new": {"input_cost_per_token": 5e-6}}
        merged, _ = mp.merge(upstream, current, self.API)
        self.assertEqual(merged["gemini/new"], {"input_cost_per_token": 5e-6})

    def test_entry_upstream_dropped_is_kept(self):
        current = {"old": {"input_cost_per_token": 3e-6}}
        merged, counts = mp.merge({}, current, {})
        self.assertEqual(merged["old"], {"input_cost_per_token": 3e-6})
        self.assertEqual(counts["kept"], 1)

    def test_true_capability_flag_is_carried_forward(self):
        current = {"m": {"supports_vision": True}}
        merged, counts = mp.merge({"m": {"input_cost_per_token": 1e-6}}, current, {})
        self.assertTrue(merged["m"]["supports_vision"])
        self.assertEqual(counts["flags carried"], 1)

    def test_mode_upstream_dropped_is_carried_forward(self):
        current = {"tts": {"mode": "audio_speech", "input_cost_per_character": 1e-5}}
        merged, _ = mp.merge({"tts": {"input_cost_per_character": 1e-5}}, current, {})
        self.assertEqual(merged["tts"]["mode"], "audio_speech")

    def test_alias_takes_the_entry_it_names(self):
        upstream = {"v/latest": {"alias_of": "v/m-2"}, "v/m-2": {"input_cost_per_token": 3e-6, "mode": "chat"}}
        merged, _ = mp.merge(upstream, {"v/latest": {"input_cost_per_token": 2e-6}}, {})
        self.assertEqual(merged["v/latest"], upstream["v/m-2"])

    def test_first_tier_gives_the_base_rates(self):
        tiers = [
            {"range": [0, 32000], "input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7},
            {"range": [32000, 1000000], "input_cost_per_token": 2e-7, "output_cost_per_token": 8e-7},
        ]
        merged, _ = mp.merge({"q": {"tiered_pricing": tiers}, "flat": {"tiered_pricing": tiers, "input_cost_per_token": 5e-7}}, {}, {})
        self.assertEqual(merged["q"]["input_cost_per_token"], 1e-7)
        self.assertEqual(merged["q"]["output_cost_per_token"], 4e-7)
        self.assertEqual(merged["q"]["tiered_pricing"], tiers)
        self.assertEqual(merged["flat"]["input_cost_per_token"], 5e-7)
        self.assertNotIn("output_cost_per_token", merged["flat"])


    def test_a_refresh_keeps_the_order(self):
        current = {"b": {"mode": "chat", "source": "s"}, "a": {"source": "s"}}
        merged = {"new": {"source": "n"}, "a": {"source": "t"}, "b": {"source": "s", "max_tokens": 5, "mode": "chat"}}
        out = mp.in_order_of(current, merged)
        self.assertEqual(out, merged)
        self.assertEqual(list(out), ["b", "a", "new"])
        self.assertEqual(list(out["b"]), ["mode", "source", "max_tokens"])

    def test_only_what_is_read_is_written(self):
        entry = {
            "input_cost_per_token": 0,
            "tiered_pricing": [{"range": [0, 1], "input_cost_per_token": 0}],
            "search_context_cost_per_query": {"search_context_size_low": 0.01},
            "vendor_config": {"output_cost_per_image": 0.1},
            "other_config": {"uses_x": True},
            "supported_endpoints": ["/v1/x"],
        }
        out = mp.in_order_of({}, {"m": entry})["m"]
        self.assertEqual(set(entry) - set(out), {"other_config", "supported_endpoints"})

    def test_every_field_the_gateway_reads_is_written(self):
        with open(os.path.join(os.path.dirname(mp.CORRECTIONS), "../internal/modeldb/litellm.go")) as f:
            code = f.read().split("type liteLLMEntry struct {")[1].split("\n}\n")[0]
        read = set(re.findall(r'json:"([a-z0-9_]+)"', code))
        self.assertGreater(len(read), 50)
        self.assertEqual({f for f in read if not mp.is_read(f, [{"input_cost_per_token": 0}] if f == "tiered_pricing" else 0)}, set())


class CorrectionsTest(unittest.TestCase):
    def test_correction_wins_over_upstream_and_adds_a_model(self):
        upstream = {"m": {"input_cost_per_token": 1e-6, "supports_response_schema": False, "supports_vision": False, "source": "litellm"}}
        corrections = {
            "m": {"supports_response_schema": True, "supports_vision": None, "source": "https://vendor.test/m"},
            "new": {"input_cost_per_token": 2e-6, "source": "https://vendor.test/new"},
        }
        merged, counts = mp.merge(upstream, {}, {}, corrections)
        self.assertEqual(merged["m"], {"input_cost_per_token": 1e-6, "supports_response_schema": True, "source": "litellm"})
        self.assertEqual(merged["new"], corrections["new"])
        self.assertEqual(counts["corrected"], 2)
        self.assertFalse(upstream["m"]["supports_response_schema"], "the input was changed")

    def test_correction_without_a_source_is_refused(self):
        with self.assertRaises(ValueError):
            mp.merge({}, {}, {}, {"m": {"input_cost_per_token": 1e-6}})

    def test_the_bundled_catalogue_carries_every_correction(self):
        with open(mp.CORRECTIONS) as f:
            corrections = json.load(f)["entries"]
        with open(os.path.join(os.path.dirname(mp.CORRECTIONS), "../internal/modeldb/litellm.json")) as f:
            bundled = json.load(f)
        for key, fields in corrections.items():
            for field, value in fields.items():
                if field != "source" and mp.is_read(field, value):
                    self.assertEqual(bundled.get(key, {}).get(field), value, f"{key} {field}")


if __name__ == "__main__":
    unittest.main()
