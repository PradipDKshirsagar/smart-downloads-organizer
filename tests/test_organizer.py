import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import organizer


def make_files(root: Path, names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def run(args):
    """Run organizer.main quietly and return what it printed."""
    out = StringIO()
    with redirect_stdout(out):
        organizer.main(args)
    return out.getvalue()


class OrganizerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.target = self.root / "downloads"
        self.target.mkdir()
        log_patch = mock.patch.object(organizer, "LOG_DIR", self.root / "logs")
        log_patch.start()
        self.addCleanup(log_patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def files(self):
        return sorted(str(p.relative_to(self.target)) for p in self.target.rglob("*") if p.is_file())

    def test_dry_run_moves_nothing(self):
        make_files(self.target, ["a.pdf", "b.png"])
        output = run([str(self.target), "--no-ai"])
        self.assertIn("Dry run only", output)
        self.assertEqual(self.files(), ["a.pdf", "b.png"])

    def test_apply_sorts_by_extension_case_insensitively(self):
        make_files(self.target, ["report.pdf", "photo.JPEG", "clip.webm", "data.csv", "backup.tar.gz"])
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(
            self.files(),
            [
                "Archives/backup.tar.gz",
                "Documents/report.pdf",
                "Images/photo.JPEG",
                "Spreadsheets/data.csv",
                "Videos/clip.webm",
            ],
        )

    def test_skips_hidden_files_and_partial_downloads(self):
        make_files(self.target, [".DS_Store", "movie.mp4.crdownload", "big.part"])
        output = run([str(self.target), "--no-ai", "--apply"])
        self.assertIn("Nothing to organize", output)
        self.assertEqual(self.files(), [".DS_Store", "big.part", "movie.mp4.crdownload"])

    def test_never_overwrites_existing_files(self):
        make_files(self.target, ["Documents/a.pdf", "a.pdf"])
        (self.target / "Documents/a.pdf").write_text("original")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual((self.target / "Documents/a.pdf").read_text(), "original")
        self.assertTrue((self.target / "Documents/a (1).pdf").exists())

    def test_unknown_files_go_to_other_without_ai(self):
        make_files(self.target, ["Makefile", "thing.xyz"])
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Other/Makefile", "Other/thing.xyz"])

    def test_ai_choices_used_and_unanswered_files_go_to_other(self):
        make_files(self.target, ["itinerary", "mystery.xyz", "evil"])
        fake = {"itinerary": "Documents", "mystery.xyz": "Other"}  # "evil" unanswered
        with mock.patch.object(organizer, "classify_with_ai", return_value=fake):
            run([str(self.target), "--apply"])
        self.assertEqual(self.files(), ["Documents/itinerary", "Other/evil", "Other/mystery.xyz"])

    def test_ai_failure_falls_back_to_other(self):
        make_files(self.target, ["mystery.xyz"])
        with mock.patch.object(organizer, "classify_with_ai", side_effect=RuntimeError("no key")):
            output = run([str(self.target), "--apply"])
        self.assertIn("[AI ERROR] no key", output)
        self.assertEqual(self.files(), ["Other/mystery.xyz"])

    def test_undo_restores_original_layout(self):
        make_files(self.target, ["a.pdf", "b.png", "c.zip"])
        run([str(self.target), "--no-ai", "--apply"])
        (log_file,) = (self.root / "logs").glob("moves-*.json")
        self.assertEqual(len(json.loads(log_file.read_text())), 3)

        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["a.pdf", "b.png", "c.zip"])

    def test_repeated_collisions_keep_counting(self):
        make_files(self.target, ["Documents/a.pdf", "Documents/a (1).pdf", "a.pdf"])
        run([str(self.target), "--no-ai", "--apply"])
        self.assertTrue((self.target / "Documents/a (2).pdf").exists())

    def test_undo_skips_missing_files_and_never_overwrites(self):
        make_files(self.target, ["a.pdf", "b.png"])
        run([str(self.target), "--no-ai", "--apply"])
        (log_file,) = (self.root / "logs").glob("moves-*.json")

        (self.target / "Documents/a.pdf").unlink()      # moved file deleted by the user
        (self.target / "b.png").write_text("new file")  # new file in the original spot

        output = run(["--undo", str(log_file)])
        self.assertIn("[MISSING]", output)
        self.assertIn("[CONFLICT]", output)
        self.assertEqual((self.target / "b.png").read_text(), "new file")
        self.assertTrue((self.target / "Images/b.png").exists())

    def test_subfolders_and_symlinks_are_left_alone(self):
        make_files(self.target, ["Projects/plan.pdf", "real.pdf"])
        (self.target / "link.pdf").symlink_to(self.target / "real.pdf")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertTrue((self.target / "Projects/plan.pdf").exists())
        self.assertTrue((self.target / "link.pdf").is_symlink())
        self.assertTrue((self.target / "Documents/real.pdf").exists())

    def test_missing_target_exits_with_message(self):
        with self.assertRaises(SystemExit) as ctx:
            run([str(self.root / "nope")])
        self.assertIn("Not a directory", str(ctx.exception.code))


class ClassifyWithAiTest(unittest.TestCase):
    """Exercises the real classify_with_ai with a fake Gemini client."""

    def fake_client(self, answers_per_call):
        client = mock.MagicMock()
        client.models.generate_content.side_effect = [
            mock.Mock(parsed=[organizer.FileCategory(filename=f, category=c) for f, c in answers])
            for answers in answers_per_call
        ]
        return client

    def test_rejects_unknown_filenames_and_folders(self):
        client = self.fake_client([[
            ("itinerary", "Documents"),          # valid
            ("notes", "../../etc"),              # path-like folder -> rejected
            ("notes2", "SecretStuff"),           # folder not in the allowed list -> rejected
            ("invented.txt", "Documents"),       # filename it was never given -> rejected
        ]])
        with mock.patch("google.genai.Client", return_value=client):
            result = organizer.classify_with_ai(["itinerary", "notes", "notes2"])
        self.assertEqual(result, {"itinerary": "Documents"})

    def test_sends_files_in_batches(self):
        names = [f"file{i}" for i in range(250)]
        client = self.fake_client([[], [], []])
        with mock.patch("google.genai.Client", return_value=client):
            organizer.classify_with_ai(names)
        calls = client.models.generate_content.call_args_list
        self.assertEqual(len(calls), 3)  # 100 + 100 + 50
        self.assertIn("file249", calls[2].kwargs["contents"])
        self.assertNotIn("file99\n", calls[1].kwargs["contents"])

    def test_handles_empty_response(self):
        client = mock.MagicMock()
        client.models.generate_content.return_value = mock.Mock(parsed=None)
        with mock.patch("google.genai.Client", return_value=client):
            self.assertEqual(organizer.classify_with_ai(["x"]), {})


if __name__ == "__main__":
    unittest.main()
