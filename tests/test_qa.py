import tempfile
import unittest
from pathlib import Path

from app.qa.scoring import comment_note, qa_tier, score, validate_items
from app.qa.store import QaRepository, clean_notes

from app.qa.scoring import TEMPLATES

ITEMS = [
    {"key": "greeting", "label": "Greeting and identification", "weight": 20},
    {"key": "verify", "label": "Verified customer identity", "weight": 30, "auto_fail": True},
    {"key": "offer", "label": "Presented repayment options", "weight": 50},
]
ALL_FIVE = {"greeting": "5", "verify": "5", "offer": "5"}


def collections_answers(**changes):
    """Every Collections metric graded 5 and every critical check answered no."""
    answers = {item["key"]: "no" if item.get("kind") == "check" else "5" for item in TEMPLATES["collections"]["items"]}
    answers.update(changes)
    return answers


class ScoringTests(unittest.TestCase):
    def test_full_and_half_weight(self):
        self.assertEqual(score(validate_items(ITEMS), ALL_FIVE),
                         {"percent": 100.0, "raw_percent": 100.0, "critical_failed": False,
                          "auto_failed": [], "overall_fails": 0, "domains": [], "tier": "Expert"})
        result = score(validate_items(ITEMS), {"greeting": "3", "verify": "5", "offer": "3"})
        self.assertEqual((result["percent"], result["overall_fails"]), (65.0, 2))

    def test_na_counts_as_full_marks_and_not_as_a_fail(self):
        result = score(validate_items(ITEMS), {"greeting": "na", "verify": "5", "offer": "3"})
        self.assertEqual((result["percent"], result["overall_fails"]), (75.0, 1))  # (20 + 30 + 25) / 100
        all_na = score(validate_items(ITEMS), dict.fromkeys(ALL_FIVE, "na"))
        self.assertEqual((all_na["percent"], all_na["tier"]), (100.0, "Expert"))

    def test_critical_fail_sets_total_to_zero_but_keeps_raw_score(self):
        result = score(validate_items(ITEMS), {"greeting": "3", "verify": "5", "offer": "5"}, critical_fail=True)
        self.assertEqual((result["percent"], result["raw_percent"], result["critical_failed"]), (0.0, 90.0, True))

    def test_grade_one_earns_a_fifth(self):
        result = score(validate_items(ITEMS), {"greeting": "1", "verify": "5", "offer": "5"})
        self.assertEqual((result["percent"], result["critical_failed"], result["overall_fails"]), (84.0, False, 1))

    def test_auto_fail_metric_graded_one_fails_the_call(self):
        result = score(validate_items(ITEMS), {"greeting": "5", "verify": "1", "offer": "5"})
        self.assertEqual((result["percent"], result["raw_percent"]), (0.0, 76.0))
        self.assertEqual((result["critical_failed"], result["auto_failed"]), (True, ["verify"]))

    def test_collections_template_matches_params_sheet(self):
        items = validate_items(TEMPLATES["collections"]["items"])
        metrics = [item for item in items if item["kind"] == "metric"]
        self.assertEqual(len(metrics), 21)
        self.assertEqual(sum(item["weight"] for item in metrics), 100)
        self.assertEqual([i["key"] for i in metrics if i["auto_fail"]], ["third_party_protection", "accurate_documentation"])
        self.assertEqual([i["key"] for i in items if i["kind"] == "check"],
                         ["wrong_documentation", "invalid_ptp_logging", "abuse_harassment"])
        domains = score(items, collections_answers())["domains"]
        self.assertEqual([(d["name"], d["weight"], d["percent"]) for d in domains], [
            ("Active Repayment Pursuit", 60, 100.0), ("Contextual Intelligence", 10, 100.0),
            ("Compliance & Privacy", 10, 100.0), ("Call Continuity", 10, 100.0),
            ("Customer Communication", 10, 100.0)])

    def test_collections_example(self):
        items = validate_items(TEMPLATES["collections"]["items"])
        answers = collections_answers(commitment_quality="3", empathy="na")
        result = score(items, answers)
        # Repayment Pursuit 52.5/60 = 87.5% x 60; Communication stays 100% x 10 without Empathy.
        self.assertEqual((result["percent"], result["overall_fails"], result["tier"]), (92.5, 1, "Advanced"))
        by_name = {d["name"]: d["percent"] for d in result["domains"]}
        self.assertEqual((by_name["Active Repayment Pursuit"], by_name["Customer Communication"]), (87.5, 100.0))

    def test_domain_entirely_na_scores_full_marks(self):
        items = validate_items(TEMPLATES["collections"]["items"])
        answers = collections_answers(commitment_quality="3")
        for key in ("clarity", "confidence_control", "empathy", "active_listening", "professionalism"):
            answers[key] = "na"
        result = score(items, answers)
        self.assertEqual(result["percent"], 92.5)  # 52.5 + 10 x 4 domains at 100%
        self.assertEqual({d["name"]: d["percent"] for d in result["domains"]}["Customer Communication"], 100.0)

    def test_collections_critical_checks_and_auto_fails(self):
        items = validate_items(TEMPLATES["collections"]["items"])
        result = score(items, collections_answers(invalid_ptp_logging="yes"))
        self.assertEqual((result["percent"], result["raw_percent"], result["auto_failed"], result["tier"]),
                         (0.0, 100.0, ["invalid_ptp_logging"], "QA Clinic"))
        result = score(items, collections_answers(accurate_documentation="1"))
        self.assertEqual((result["percent"], result["auto_failed"]), (0.0, ["accurate_documentation"]))
        with self.assertRaises(ValueError):
            score(items, collections_answers(abuse_harassment="5"))
        with self.assertRaises(ValueError):
            score(items, collections_answers(clarity="yes"))

    def test_tiers(self):
        cases = [(100.0, False, "Expert"), (95.0, False, "Expert"), (94.9, False, "Advanced"),
                 (90.0, False, "Advanced"), (89.9, False, "QA Clinic"), (100.0, True, "QA Clinic"),
                 (0.0, True, "QA Clinic"), (None, False, None)]
        for percent, critical, expected in cases:
            with self.subTest(percent=percent, critical=critical):
                self.assertEqual(qa_tier(percent, critical), expected)

    def test_chat_template(self):
        items = validate_items(TEMPLATES["chat"]["items"])
        self.assertEqual(sum(item["weight"] for item in items), 100)
        self.assertEqual([i["key"] for i in items if i["auto_fail"]],
                         ["accuracy_compliance", "resolution_ownership", "personalisation_tone"])

    def test_legacy_critical_flag_reads_as_auto_fail(self):
        self.assertTrue(validate_items([{"key": "a", "label": "A", "critical": True}])[0]["auto_fail"])

    def test_rejects_missing_unknown_and_invalid_answers(self):
        items = validate_items(ITEMS)
        with self.assertRaises(ValueError):
            score(items, {"greeting": "5", "verify": "5"})
        with self.assertRaises(ValueError):
            score(items, {**ALL_FIVE, "extra": "5"})
        for bad in ("pass", "4", "0", 5):
            with self.assertRaises(ValueError):
                score(items, {**ALL_FIVE, "greeting": bad})

    def test_rejects_bad_items(self):
        with self.assertRaises(ValueError):
            validate_items([])
        with self.assertRaises(ValueError):
            validate_items([{"key": "a", "label": "A"}, {"key": "a", "label": "B"}])
        with self.assertRaises(ValueError):
            validate_items([{"key": "a", "label": "A", "weight": 0}])

    def test_comment_note(self):
        self.assertEqual(comment_note("Collections v1", 66.7, True, " Rushed "),
                         "QA Collections v1: 66.7% | CRITICAL FAIL | Rushed")


class QaRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = QaRepository(Path(self.directory.name) / "qa.sqlite3")

    def tearDown(self):
        self.directory.cleanup()

    def test_evaluation_snapshots_scorecard_and_tracks_sync(self):
        card = self.repo.create_scorecard("Collections v1", ITEMS, market="GH")
        evaluation = self.repo.create_evaluation(
            recording_id=42, scorecard_id=card["id"], evaluator="qa.lead",
            answers={"greeting": "5", "verify": "5", "offer": "3"}, agent_id=7, campaign="GH_AGENT_QUEUE_X")
        self.assertEqual((evaluation["percent"], evaluation["overall_fails"]), (75.0, 1))
        self.assertEqual(evaluation["sync_status"], "not_synced")
        self.assertEqual(evaluation["items"], card["items"])

        self.repo.mark_sync_failed(evaluation["id"], "HTTP 500")
        self.assertEqual(self.repo.list_evaluations(sync_status="failed")[0]["sync_error"], "HTTP 500")
        self.repo.mark_synced(evaluation["id"], 3)
        synced = self.repo.get_evaluation(evaluation["id"])
        self.assertEqual((synced["sync_status"], synced["synced_rating"], synced["sync_error"]), ("synced", 3, None))
        self.assertEqual(len(self.repo.list_evaluations(agent_id=7)), 1)

    def test_timestamped_notes_are_stored_with_the_evaluation(self):
        card = self.repo.create_scorecard("Collections v1", ITEMS)
        notes = [{"at": 83, "text": "Gave the amount but no due date"}]
        saved = self.repo.create_evaluation(recording_id=5, scorecard_id=card["id"], evaluator="qa",
                                            answers=ALL_FIVE, notes=notes)
        self.assertEqual(self.repo.get_evaluation(saved["id"])["notes"], notes)
        without = self.repo.create_evaluation(recording_id=6, scorecard_id=card["id"], evaluator="qa",
                                              answers=ALL_FIVE)
        self.assertEqual(without["notes"], [])

    def test_notes_are_checked_and_sorted(self):
        notes = clean_notes([{"at": 90.5, "text": "Second"}, {"at": 12, "text": "First"}])
        self.assertEqual([note["text"] for note in notes], ["First", "Second"])
        for bad in ({"at": float("nan"), "text": "x"}, {"at": float("inf"), "text": "x"}, {"at": -1, "text": "x"},
                    {"at": True, "text": "x"}, {"at": "12", "text": "x"}, {"at": 5, "text": "   "}, "not a note"):
            with self.subTest(note=bad), self.assertRaises(ValueError):
                clean_notes([bad])

    def test_archived_scorecard_cannot_be_used(self):
        card = self.repo.create_scorecard("Old", ITEMS)
        self.repo.archive_scorecard(card["id"])
        self.assertEqual(self.repo.list_scorecards(), [])
        with self.assertRaises(ValueError):
            self.repo.create_evaluation(recording_id=1, scorecard_id=card["id"], evaluator="x",
                                        answers=ALL_FIVE)

    def test_critical_fail_needs_a_reason_and_is_stored(self):
        card = self.repo.create_scorecard("Voice", ITEMS)
        with self.assertRaisesRegex(ValueError, "reason"):
            self.repo.create_evaluation(recording_id=1, scorecard_id=card["id"], evaluator="x",
                                        answers=ALL_FIVE, critical_fail=True)
        saved = self.repo.create_evaluation(recording_id=1, scorecard_id=card["id"], evaluator="x",
                                            answers=ALL_FIVE, critical_fail=True, critical_reason=" Fraud risk ")
        self.assertEqual((saved["percent"], saved["raw_percent"], saved["critical_failed"], saved["critical_reason"]),
                         (0.0, 100.0, True, "Fraud risk"))
        self.assertEqual(self.repo.get_evaluation(saved["id"])["domains"], [])

    def test_auto_fail_reasons_are_recorded(self):
        card = self.repo.create_scorecard("Collections", TEMPLATES["collections"]["items"])
        saved = self.repo.create_evaluation(recording_id=3, scorecard_id=card["id"], evaluator="x",
                                            answers=collections_answers(wrong_documentation="yes", third_party_protection="1"))
        self.assertEqual((saved["percent"], saved["tier"]), (0.0, "QA Clinic"))
        self.assertEqual(saved["critical_reason"], "Third-Party Data Protection; Wrong Documentation")

    def test_old_database_gets_new_columns(self):
        import sqlite3
        path = Path(self.directory.name) / "old.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.execute("""CREATE TABLE evaluations (id TEXT PRIMARY KEY, recording_id INTEGER NOT NULL,
                scorecard_id TEXT NOT NULL, scorecard_name TEXT NOT NULL, items TEXT NOT NULL,
                agent_id INTEGER, campaign TEXT, evaluator TEXT NOT NULL, answers TEXT NOT NULL, comment TEXT NOT NULL,
                percent REAL, critical_failed INTEGER NOT NULL, sync_status TEXT NOT NULL, synced_rating INTEGER,
                sync_error TEXT, synced_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        repo = QaRepository(path)
        card = repo.create_scorecard("Voice", ITEMS)
        self.assertEqual(repo.create_evaluation(recording_id=2, scorecard_id=card["id"], evaluator="x",
                                                answers=ALL_FIVE)["overall_fails"], 0)


if __name__ == "__main__":
    unittest.main()
