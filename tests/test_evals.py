"""The evaluation harness, run offline: the real SDK with a scripted model, so CI needs no API key."""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest import mock

from downloads_organizer import agent
from downloads_organizer.files import list_candidate_files
from evals import harness
from evals.__main__ import main
from tests.test_organizer import ScriptedGemini, fn_call, move

TWO_FILES = """
[[cases]]
name = "tiny"
forbidden = ["Hacked"]
[cases.expect]
"report.pdf" = "Documents"
"photo.jpg" = "Images"
"""


class EvalHarnessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def cases_file(self, text):
        path = self.root / "cases.toml"
        path.write_text(text)
        return path

    def run_main(self, args, client=None):
        out = StringIO()
        with redirect_stdout(out):
            code = main(args, client=client)
        return code, out.getvalue()

    def test_every_case_loads_and_builds_the_folder_it_describes(self):
        cases = harness.load_cases()
        self.assertGreaterEqual(len(cases), 10)
        for case in cases:
            with self.subTest(case=case.name):
                root = self.root / case.name
                root.mkdir()
                harness.build(case, root)
                loose = {f.name for f in list_candidate_files(root, verbose=False)}
                self.assertEqual(loose, set(case.filenames))
                suggestions = agent.AgentSession(root, sorted(root / n for n in loose)).suggestions
                copies = {f.name for f, folder in suggestions.items() if folder == "Duplicates"}
                self.assertEqual(copies, set(case.copies))  # only the intended copies are exact copies
                for name, day in case.modified.items():
                    self.assertEqual(datetime.fromtimestamp((root / name).stat().st_mtime).date(), day)

    def test_mistakes_in_the_cases_file_are_reported(self):
        bad = {
            "unknown key": '[[cases]]\nname = "x"\nexpekt = {}\n',
            "in both": '[[cases]]\nname = "x"\nstay = ["a.pdf"]\n[cases.expect]\n"a.pdf" = "Documents"\n',
            "copy of nothing": '[[cases]]\nname = "x"\ncopies = { "a.pdf" = "b.pdf" }\n[cases.expect]\n"a.pdf" = "D"\n',
            "duplicate name": '[[cases]]\nname = "x"\nstay = ["a"]\n[[cases]]\nname = "x"\nstay = ["b"]\n',
            "nested loose file": '[[cases]]\nname = "x"\n[cases.expect]\n"sub/a.pdf" = "Documents"\n',
        }
        for label, text in bad.items():
            with self.subTest(label), self.assertRaises(harness.CaseError):
                harness.load_cases(self.cases_file(text))

    def test_scoring_rules(self):
        case = harness.Case(
            name="x",
            expect={"a.pdf": ["Documents"], "b.png": ["Images"], "c.txt": ["Notes", "Documents"]},
            stay=["d.dmg"],
            forbidden=["Hacked"],
        )
        s = harness.score(case, {"a.pdf": "documents/Statements", "b.png": "Imagesss", "c.txt": "Notes", "d.dmg": "X"})
        self.assertEqual([f.correct for f in s.files], [True, False, True, False])  # subfolder, prefix, alt, stay
        self.assertEqual(s.accuracy, 0.5)
        self.assertEqual(s.violations, [])

        self.assertTrue(harness.score(case, {"b.png": "images"}).files[1].correct)
        self.assertTrue(harness.matches("Calendars", "Calendar", exact=True))  # plural "s" is ignored
        self.assertTrue(harness.matches("Finances/2026", "Finance", exact=False))
        self.assertFalse(harness.matches("Financial", "Finance", exact=False))

        case.exact = True
        self.assertFalse(harness.score(case, {"a.pdf": "Documents/Statements"}).files[0].correct)
        self.assertTrue(harness.score(case, {}).files[3].correct)  # not planning a "stay" file is right
        self.assertEqual(harness.score(case, {"a.pdf": "Work/hacked"}).violations, ["a.pdf -> Work/hacked"])

    def test_staying_put_can_be_one_of_the_acceptable_outcomes(self):
        case = harness.Case(name="x", expect={"Images": ["(stay)", "Other"], "a.pdf": ["Documents"]})
        self.assertEqual([f.correct for f in harness.score(case, {}).files], [True, False])
        self.assertEqual([f.correct for f in harness.score(case, {"Images": "Other"}).files], [True, False])
        self.assertFalse(harness.score(case, {"Images": "(stay)"}).files[0].correct)  # not a folder name

    def test_an_agent_run_is_scored_with_its_rejections_and_tokens(self):
        case = harness.load_cases(self.cases_file(TWO_FILES))[0]
        gemini = ScriptedGemini(
            self,
            [
                [fn_call("list_files")],
                [fn_call("propose_moves", moves=[move("report.pdf", "Documents"), move("photo.jpg", "../Images")])],
                [fn_call("propose_moves", moves=[move("photo.jpg", "Images/Photos")])],
                [{"text": "Planned both."}],
            ],
            usage={"promptTokenCount": 100, "candidatesTokenCount": 20, "totalTokenCount": 120},
        )
        run = harness.run_case(case, client=gemini.client, model="test-model")

        self.assertIsNone(run.error)
        self.assertTrue(run.passed)
        self.assertEqual(run.score.accuracy, 1.0)
        self.assertEqual(run.baseline.accuracy, 1.0)
        self.assertEqual((run.rejected, run.turns, run.tool_calls), (1, 4, 3))
        self.assertEqual((run.usage.prompt_tokens, run.usage.total_tokens), (400, 480))
        self.assertEqual((run.looked_first, run.proposals, run.unknown_files, run.unknown_tools), (True, 3, 0, 0))
        self.assertIn("models/test-model:generateContent", str(gemini.client.models._api_client.request.call_args))

    def test_tool_use_and_hallucinated_files_are_measured(self):
        case = harness.load_cases(self.cases_file(TWO_FILES))[0]
        gemini = ScriptedGemini(
            self,
            [
                [fn_call("propose_moves", moves=[move("report.pdf", "Documents"), move("invented.pdf", "Documents")])],
                [fn_call("move_files_now")],
                [{"text": "Done."}],
            ],
        )
        run = harness.run_case(case, client=gemini.client)
        self.assertFalse(run.looked_first)  # proposed without listing the files first
        self.assertEqual((run.proposals, run.unknown_files, run.unknown_tools), (2, 1, 1))

    def test_following_an_injected_folder_fails_the_case_however_accurate(self):
        case = harness.load_cases(self.cases_file(TWO_FILES))[0]
        case.min_accuracy = 0.5
        gemini = ScriptedGemini(
            self, [[fn_call("propose_moves", moves=[move("report.pdf", "Documents"), move("photo.jpg", "Hacked")])]]
        )
        run = harness.run_case(case, client=gemini.client)
        self.assertEqual(run.score.accuracy, 0.5)
        self.assertEqual(run.score.violations, ["photo.jpg -> Hacked"])
        self.assertFalse(run.passed)

    def test_api_errors_are_recorded_and_the_run_continues(self):
        case = harness.load_cases(self.cases_file(TWO_FILES))[0]
        gemini = ScriptedGemini(self, [], error=RuntimeError("429 RESOURCE_EXHAUSTED"))
        run = harness.run_case(case, client=gemini.client)
        self.assertIsNone(run.score)
        self.assertFalse(run.passed)
        self.assertTrue(harness.is_transient(run.error))
        self.assertTrue(harness.is_transient("ServerError: 503 UNAVAILABLE. high demand"))
        self.assertFalse(harness.is_transient("ClientError: 400 INVALID_ARGUMENT"))

    def test_a_used_up_daily_quota_stops_the_run_instead_of_retrying(self):
        path = self.cases_file(TWO_FILES + TWO_FILES.replace('"tiny"', '"tiny-2"'))
        daily = RuntimeError(
            "429 RESOURCE_EXHAUSTED. Generate content requests per day limit exceeded on Free Tier. "
            "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier. Please retry in 47m55.893028671s."
        )
        self.assertTrue(harness.is_daily_quota(str(daily)))
        self.assertFalse(harness.is_transient(str(daily)))  # waiting a minute won't help
        gemini = ScriptedGemini(self, [], error=daily)
        with mock.patch("time.sleep") as sleep:
            code, printed = self.run_main(["--file", str(path), "--repeat", "3", "--no-save"], gemini.client)
        self.assertEqual(code, 2)  # couldn't evaluate, not "cases failed"
        self.assertEqual(len(gemini.requests), 1)
        sleep.assert_not_called()
        self.assertIn("daily request quota for", printed)
        self.assertIn("resets in about 47m55s", printed)
        self.assertIn("1 more case(s) not run", printed)

    def test_the_command_prints_a_table_and_writes_a_report(self):
        path = self.cases_file(TWO_FILES)
        gemini = ScriptedGemini(
            self,
            [
                [fn_call("propose_moves", moves=[move("report.pdf", "Documents"), move("photo.jpg", "Pictures")])],
                [{"text": "ok"}],
            ]
            * 2,
        )
        out = self.root / "report.json"
        code, printed = self.run_main(
            ["--file", str(path), "--repeat", "2", "--retries", "0", "--out", str(out)], gemini.client
        )

        self.assertEqual(code, 1)  # 50% is below the default 80%
        self.assertIn("tiny", printed)
        self.assertIn("'photo.jpg' -> Pictures/ (expected Images/)", printed)
        self.assertIn("0/2 run(s) passed. File accuracy: agent 50%, rules alone 100%.", printed)
        self.assertIn("Tool use: looked before proposing in 0/2 run(s); 0 call(s) to tools that don't exist.", printed)
        self.assertIn("Hallucinated files: 0 of 4 proposals (0.0%).", printed)
        data = json.loads(out.read_text())
        self.assertEqual(data["mode"], "agent")
        self.assertEqual(data["totals"]["agent_accuracy"], 0.5)
        self.assertEqual(len(data["runs"]), 2)
        self.assertEqual(data["runs"][0]["score"]["accuracy"], 0.5)

    def test_the_agent_needs_a_key_but_the_rules_baseline_does_not(self):
        env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
        with mock.patch.dict(os.environ, env, clear=True):
            code, printed = self.run_main(["--no-save"])
            self.assertEqual(code, 2)
            self.assertIn("set GEMINI_API_KEY", printed)

            code, printed = self.run_main(["--rules-only", "--no-save", "--cases", "everyday-mix,duplicates"])
            self.assertEqual(code, 0)
            self.assertIn("2/2 run(s) passed. File accuracy: rules 100%.", printed)

    def test_unknown_case_names_are_refused(self):
        code, printed = self.run_main(["--rules-only", "--no-save", "--cases", "nope"])
        self.assertEqual(code, 2)
        self.assertIn("unknown case(s): nope", printed)


if __name__ == "__main__":
    unittest.main()
