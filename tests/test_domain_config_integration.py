"""7分野ID統一と config/domains.example.json -> アダプタ反映の統合テスト。"""
import json
import unittest
from pathlib import Path

from agent_large.domains import (DOMAIN_IDS, all_adapters, canonical_domain_id,
                                 get_adapter)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = json.loads((ROOT / "config" / "domains.example.json").read_text(encoding="utf-8"))
TS = 1_700_000_000.0


class TestDomainConfigIntegration(unittest.TestCase):
    def setUp(self):
        self.configs = {d["id"]: d["thresholds"] for d in EXAMPLE["domains"]}
        self.adapters = all_adapters(self.configs)

    def test_example_ids_equal_adapter_ids_without_filtering(self):
        self.assertEqual(set(self.configs), set(DOMAIN_IDS))
        self.assertEqual(len(self.configs), 7)
        self.assertIn("dev", DOMAIN_IDS)
        self.assertNotIn("personal" + "_dev", DOMAIN_IDS)

    def test_every_domain_receives_its_thresholds(self):
        for domain_id, thresholds in self.configs.items():
            with self.subTest(domain=domain_id):
                adapter = self.adapters[domain_id]
                self.assertEqual(adapter.domain_id, domain_id)
                for key, value in thresholds.items():
                    self.assertEqual(adapter.cfg(key), value)

    def test_thresholds_are_used_by_adapters(self):
        self.assertEqual(self.adapters["routine"].cfg_number("amount_floor"), 100.0)
        self.assertEqual(self.adapters["schedule"].cfg_number("min_sleep_minutes"), 420.0)
        self.assertEqual(self.adapters["career"].cfg("factors"), {"skill_a": 2.0})
        dev = self.adapters["dev"]
        # dev は閾値を参照しない。旧例の notify_threshold/budget は効果が
        # 無かったため例から外し、ローダーが移行案内付きで拒否する。
        self.assertEqual(self.configs["dev"], {})
        obs = dev.normalize({"ts": TS, "tests_passed": 3, "tests_failed": 0,
                             "backlog": [{"id": "a", "impact": 5, "effort": 1}]})
        self.assertEqual(obs.domain, "dev")
        self.assertTrue(dev.propose(obs))

    def test_legacy_id_is_backward_compatible_alias_only(self):
        legacy = "personal" + "_dev"
        self.assertEqual(canonical_domain_id(legacy), "dev")
        self.assertEqual(get_adapter(legacy).domain_id, "dev")
        self.assertEqual(all_adapters({legacy: {}})["dev"].domain_id, "dev")


if __name__ == "__main__":
    unittest.main()
