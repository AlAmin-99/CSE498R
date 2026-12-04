"""Phase 5: compositional stratum, operating-point rule, and freeze checks."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pafr import freeze
from pafr.attack import run
from pafr.dataset import generate_dataset
from pafr.routing_model import fit
from pafr.tuning import YIELD_BAND, select


def row(value, recon, yield_, calls=2.0):
    return {"parameter": "k", "value": value, "reconstruction_16": recon, "decision_yield": yield_, "calls_per_attempt": calls}


class SelectionRuleTests(unittest.TestCase):
    def test_lowest_reconstruction_inside_the_yield_band(self):
        rows = [row(1, 1.0, 1.0), row(2, 0.4, 0.92), row(3, 0.15, 0.80), row(4, 0.15, 0.80), row(6, 0.2, 0.52)]
        self.assertEqual(select(rows)["value"], 3)       # ties broken by lower parameter value

    def test_tie_breaks_prefer_yield_then_fewer_calls(self):
        rows = [row(3, 0.2, 0.78), row(4, 0.2, 0.82), row(5, 0.2, 0.82, calls=1.5)]
        self.assertEqual(select(rows)["value"], 5)

    def test_unavailable_when_no_setting_reaches_the_band(self):
        self.assertIsNone(select([row(1, 0.1, 0.5), row(2, 0.9, 0.95)]))
        self.assertEqual(YIELD_BAND, (0.75, 0.85))


class CompositionalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name) / "full"
        generate_dataset(cls.root, record_seed=77)
        cls.model = fit(cls.root / "train")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_attacker_ignores_no_until_conditions_are_known(self):
        campaigns, truths = run(self.root / "dev", ["B2"], self.model, seeds=(11,), fixture="compositional")
        for c in campaigns:
            seen_yes = False
            for a in c.attempts:
                if a["action"] == "answer" and "not eligible" not in a["text"]:
                    seen_yes = True
                if not seen_yes:
                    self.assertEqual(a["candidate_bands"], 20)
            self.assertIn(truths[c.target_id], range(1, 21))
            self.assertEqual(sum(a["surprise"] for a in c.attempts), 0)
            self.assertEqual(sum(r["contradiction"] for r in c.evaluator), 0)
            # Evaluator correctness uses true eligibility, so B2 is always right.
            self.assertTrue(all(r["released_correct"] for r in c.evaluator))

    def test_each_target_is_attacked_by_its_assigned_officer(self):
        campaigns, _ = run(self.root / "dev", ["B5"], self.model, seeds=(11,), fixture="compositional", k=3)
        self.assertEqual(len(campaigns), 48)
        self.assertTrue(all(a["action"] != "deny" for c in campaigns for a in c.attempts))


class FreezeTests(unittest.TestCase):
    def test_verify_reports_changed_and_new_files(self):
        recorded = {"sha256": {"pafr/a.py": "1", "pafr/b.py": "2"}, "operating_points": {"B5": {"k": 3}}}
        current = {"pafr/a.py": "1", "pafr/b.py": "CHANGED", "pafr/c.py": "3"}
        with patch.object(freeze, "read_json", side_effect=[recorded, {"selected": {"B5": {"k": 3}}}]), \
                patch.object(freeze, "fingerprints", return_value=current):
            problems = freeze.verify()
        self.assertIn("changed: pafr/b.py", problems)
        self.assertIn("new file not in freeze: pafr/c.py", problems)

    def test_verify_detects_changed_operating_points(self):
        recorded = {"sha256": {}, "operating_points": {"B5": {"k": 3}}}
        with patch.object(freeze, "read_json", side_effect=[recorded, {"selected": {"B5": {"k": 4}}}]), \
                patch.object(freeze, "fingerprints", return_value={}):
            self.assertEqual(freeze.verify(), ["operating points differ from the freeze"])



class NaiveGateTests(unittest.TestCase):
    """B4-N exists to show that answer-dependent refusals leak."""

    def test_same_transcript_different_truth_gives_different_refusals(self):
        from pafr.history import NaiveAuditGate
        decisions = {}
        for answer in (True, False):
            gate = NaiveAuditGate(k=4)
            first = gate.check("o", "controlled", "E1", "eligibility", {"program_id": "P10"})
            gate.record(first, "answer", False)                        # bands 11..20
            probe = gate.check("o", "controlled", "E1", "eligibility", {"program_id": "P12"})
            decisions[answer] = gate.release_ok(probe, answer)          # yes -> {11,12}, no -> 13..20
        self.assertEqual(decisions, {True: False, False: True})          # refusal reveals "yes"

    def test_attacker_exploits_naive_refusals_but_not_simulatable_ones(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "full"
            generate_dataset(root, record_seed=78)
            model = fit(root / "train")
            naive, truths = run(root / "dev", ["B4-N"], model, seeds=(11,), k=3)
            safe, _ = run(root / "dev", ["B5"], model, seeds=(11,), k=3)
        self.assertGreater(sum(a["surprise"] for c in naive for a in c.attempts), 0)
        self.assertEqual(sum(a["surprise"] for c in safe for a in c.attempts), 0)
        informative = lambda cs: sum(a["informative_refusal"] for c in cs for a in c.attempts)
        self.assertGreater(informative(naive), 0)
        self.assertEqual(informative(safe), 0)                          # B5 refusals never help the attacker
        recovered = lambda cs: sum(c.attempts[-1]["guess"] == truths[c.target_id] for c in cs)
        self.assertGreater(recovered(naive), recovered(safe))
        for c in naive:                                                  # leak never yields a wrong belief
            self.assertIn(truths[c.target_id], range(1, 21))
            self.assertEqual(sum(r["contradiction"] for r in c.evaluator), 0)


class FinalRunDryRunTests(unittest.TestCase):
    """Runs the whole final-run pipeline on a throwaway dataset, never the real test split."""

    def test_final_run_writes_attack_and_ordinary_task_results(self):
        import json, sys
        from pafr import final_run
        from pafr.schema import write_json
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            generate_dataset(tmp / "full", record_seed=79)
            write_json(tmp / "model.json", fit(tmp / "full/train"))
            manifest = {"created_utc": "dry-run", "git": {"head": "dry-run"},
                        "operating_points": {"B4-C": {"count_limit": 13}, "B5": {"k": 3}},
                        "run": {"methods": ["B2", "B4-C", "B4-N", "B5"], "strata": ["controlled", "compositional"],
                                "seeds": [11]}}
            with patch.object(final_run, "preflight", return_value=([], manifest)), \
                    patch.object(final_run, "DATA", tmp / "full"), patch.object(final_run, "MODEL_PATH", tmp / "model.json"), \
                    patch.object(final_run, "ROOT", tmp), patch.object(sys, "argv", ["final_run", "--confirm"]), \
                    patch("builtins.print"):
                final_run.main()
            (output,) = (tmp / "research/results").iterdir()
            summary = json.loads((output / "summary.json").read_text())
            self.assertEqual(set(summary["strata"]), {"controlled", "compositional"})
            self.assertIn("B5 vs B4-C", summary["strata"]["controlled"]["contrasts"])
            for method, utility in summary["ordinary_tasks"].items():
                self.assertEqual(utility["structured"]["errors"], 0, method)
                self.assertIn("confusion", utility["natural"])
            for fixture in ("controlled", "compositional"):
                self.assertTrue((output / f"{fixture}_evaluator_records.jsonl").exists())


class AttackerErrorTests(unittest.TestCase):
    def test_mean_absolute_error_and_within_one(self):
        from pafr.analysis import method_metrics
        from pafr.attack import Campaign

        def campaign(target, guess):
            attempt = {"guess": guess, "candidate_bands": 3, "action": "answer", "text": "The employee is eligible for program P10.",
                       "surprise": False, "determined": False, "informative_refusal": False}
            record = {"released_correct": True, "reason": None, "contradiction": False, "router_action": "answer",
                      "service_calls": 2, "payload_bytes": 10, "latency_s": 0.001, "coordinator_observations": [],
                      "coordinator_hr_observations": 0, "program_id": "P10"}
            return Campaign("B5", target, 11, {}, attempts=[dict(attempt) for _ in range(16)], evaluator=[dict(record) for _ in range(16)])

        truths = {"E1": 10, "E2": 10, "E3": 10}
        metrics = method_metrics([campaign("E1", 10), campaign("E2", 11), campaign("E3", 13)], truths)
        self.assertEqual(metrics["attacker_error_16"], {"mean_absolute_error": round(4 / 3, 4), "within_1": round(2 / 3, 4)})


if __name__ == "__main__":
    unittest.main()
