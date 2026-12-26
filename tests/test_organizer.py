import json
import os
import shutil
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
                "Videos/Recordings/clip.webm",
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
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        self.assertEqual(len(organizer.read_log(log_file)), 3)

        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["a.pdf", "b.png", "c.zip"])

    def test_undo_still_reads_old_json_array_logs(self):
        make_files(self.target, ["Documents/a.pdf"])
        old_log = self.root / "old.json"
        old_log.write_text(json.dumps([{"from": str(self.target / "a.pdf"),
                                        "to": str(self.target / "Documents/a.pdf")}]))
        run(["--undo", str(old_log)])
        self.assertEqual(self.files(), ["a.pdf"])

    # --- crash safety ---

    def test_failed_move_is_reported_and_the_rest_continue(self):
        make_files(self.target, ["a.pdf", "b.png", "c.zip"])
        real_move = shutil.move

        def flaky_move(src, dest):
            if src.endswith("b.png"):
                raise PermissionError("Operation not permitted")
            return real_move(src, dest)

        with mock.patch("organizer.shutil.move", side_effect=flaky_move):
            output = run([str(self.target), "--no-ai", "--apply"])

        self.assertIn("[ERROR] 'b.png': Operation not permitted", output)
        self.assertIn("Failed         1", output)
        self.assertEqual(self.files(), ["Archives/c.zip", "Documents/a.pdf", "b.png"])

    def test_undo_log_survives_a_crash_mid_run(self):
        make_files(self.target, ["a.pdf", "b.png", "c.zip"])
        real_move = shutil.move
        calls = []

        def crash_on_second(src, dest):
            calls.append(src)
            if len(calls) == 2:
                raise KeyboardInterrupt  # e.g. Ctrl+C, or the laptop sleeping
            return real_move(src, dest)

        with mock.patch("organizer.shutil.move", side_effect=crash_on_second):
            with self.assertRaises(KeyboardInterrupt):
                run([str(self.target), "--no-ai", "--apply"])

        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        self.assertEqual(len(organizer.read_log(log_file)), 1)
        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["a.pdf", "b.png", "c.zip"])

    def test_undo_skips_a_truncated_last_line(self):
        make_files(self.target, ["Documents/a.pdf"])
        log_file = self.root / "crash.jsonl"
        good = json.dumps({"from": str(self.target / "a.pdf"), "to": str(self.target / "Documents/a.pdf")})
        log_file.write_text(good + '\n{"from": "/half-writ')
        output = run(["--undo", str(log_file)])
        self.assertIn("[WARN]", output)
        self.assertEqual(self.files(), ["a.pdf"])

    def test_file_named_like_a_category_folder_does_not_crash(self):
        make_files(self.target, ["Other", "Makefile", "a.pdf"])  # both "Other" and "Makefile" belong in Other/
        output = run([str(self.target), "--no-ai", "--apply"])
        self.assertIn("is in the way of the 'Other' folder", output)
        self.assertIn("Failed         2", output)
        self.assertEqual(self.files(), ["Documents/a.pdf", "Makefile", "Other"])

    # --- duplicates ---

    def write(self, name, content):
        path = self.target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def test_exact_copies_go_to_duplicates_and_the_original_is_kept(self):
        self.write("report (1).pdf", b"same bytes")
        self.write("report.pdf", b"same bytes")
        self.write("other.pdf", b"different")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Documents/other.pdf", "Documents/report.pdf", "Duplicates/report (1).pdf"])

    def test_copy_of_a_sorted_file_with_a_different_name_is_a_duplicate(self):
        self.write("Images/Photos/IMG_0001.jpg", b"photo bytes")
        self.write("holiday.jpg", b"photo bytes")  # same photo, renamed, downloaded again
        output = run([str(self.target), "--no-ai", "--apply"])
        self.assertIn("'holiday.jpg' -> 'Duplicates/holiday.jpg'", output)
        self.assertEqual(self.files(), ["Duplicates/holiday.jpg", "Images/Photos/IMG_0001.jpg"])

    def test_files_already_in_duplicates_do_not_count_as_originals(self):
        self.write("Duplicates/a.pdf", b"same")
        self.write("a.pdf", b"same")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Documents/a.pdf", "Duplicates/a.pdf"])

    def test_copy_of_an_already_organized_file_is_a_duplicate(self):
        self.write("Documents/a.pdf", b"same bytes")
        self.write("a.pdf", b"same bytes")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Documents/a.pdf", "Duplicates/a.pdf"])

    def test_same_name_different_content_is_not_a_duplicate(self):
        self.write("Documents/a.pdf", b"old version")
        self.write("a.pdf", b"new version")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Documents/a (1).pdf", "Documents/a.pdf"])

    def test_empty_files_are_not_treated_as_duplicates(self):
        self.write("a.txt", b"")
        self.write("b.txt", b"")
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Documents/a.txt", "Documents/b.txt"])

    def test_keep_duplicates_flag_sorts_them_normally(self):
        self.write("a.pdf", b"same")
        self.write("a copy.pdf", b"same")
        run([str(self.target), "--no-ai", "--apply", "--keep-duplicates"])
        self.assertEqual(self.files(), ["Documents/a copy.pdf", "Documents/a.pdf"])

    def test_duplicates_are_not_sent_to_ai(self):
        self.write("notes", b"same")
        self.write("notes (1)", b"same")
        with mock.patch.object(organizer, "classify_with_ai", return_value={}) as ai:
            run([str(self.target), "--apply"])
        ai.assert_called_once_with(["notes"])
        self.assertEqual(self.files(), ["Duplicates/notes (1)", "Other/notes"])

    # --- report ---

    def test_report_shows_space_and_duplicates_and_moves_nothing(self):
        self.write("big.mp4", b"x" * 5000)
        self.write("small.pdf", b"x" * 10)
        self.write("photo.jpg", b"pic" * 100)
        self.write("photo (1).jpg", b"pic" * 100)
        old = self.target / "small.pdf"
        os.utime(old, (0, 0))  # pretend it was downloaded long ago

        output = run([str(self.target), "--report", "2"])

        self.assertIn("4 files", output)
        self.assertIn("Videos", output)
        largest = output.split("largest files ---")[1].split("---")[0]
        self.assertIn("big.mp4", largest.splitlines()[1])
        oldest = output.split("oldest files ---")[1].split("---")[0]
        self.assertIn("small.pdf", oldest.splitlines()[1])
        self.assertIn("1 duplicate files, 300 B reclaimable", output)
        self.assertIn("photo (1).jpg  (same as photo.jpg)", output)
        self.assertEqual(self.files(), ["big.mp4", "photo (1).jpg", "photo.jpg", "small.pdf"])

    def test_report_includes_files_inside_folders(self):
        self.write("Videos/Recordings/demo.webm", b"v" * 4000)
        self.write("Tax 2026/return.pdf", b"t" * 50)
        self.write("Images/a.png", b"same")
        self.write("Documents/old/a.png", b"same")
        self.write(".hidden/secret.txt", b"skip me")
        self.write("loose.txt", b"l")

        output = run([str(self.target), "--report"])

        self.assertIn("5 files", output)
        self.assertIn("1 loose file(s) not sorted yet", output)
        by_folder = output.split("Space by folder ---")[1].split("---")[0]
        self.assertIn("Videos", by_folder.splitlines()[1])  # biggest folder first
        self.assertIn("Tax 2026", by_folder)
        self.assertIn("(top level)", by_folder)
        largest = output.split("largest files ---")[1].split("---")[0]
        self.assertIn("Videos/Recordings/demo.webm", largest)
        duplicates = output.split("Duplicates ---")[1]
        self.assertIn("1 duplicate files", duplicates)
        self.assertIn("Images/a.png", duplicates)
        self.assertIn("Documents/old/a.png", duplicates)
        self.assertNotIn("secret.txt", output)

    # --- subfolders ---

    def test_smart_subfolders(self):
        make_files(self.target, [
            "Screenshot 2026-12-26 at 10.00.00.png",
            "IMG_1234.HEIC",
            "logo.png",
            "Screen Recording 2026-12-26.mov",
            "meeting.webm",
            "trailer.mp4",
            "Invoice_March.pdf",
            "bank-statement-nov.pdf",
            "notes.pdf",
        ])
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), [
            "Documents/Invoices & Receipts/Invoice_March.pdf",
            "Documents/Statements/bank-statement-nov.pdf",
            "Documents/notes.pdf",
            "Images/Photos/IMG_1234.HEIC",
            "Images/Screenshots/Screenshot 2026-12-26 at 10.00.00.png",
            "Images/logo.png",
            "Videos/Recordings/Screen Recording 2026-12-26.mov",
            "Videos/Recordings/meeting.webm",
            "Videos/trailer.mp4",
        ])

    def test_flat_flag_skips_subfolders(self):
        make_files(self.target, ["Screenshot 1.png", "invoice.pdf"])
        run([str(self.target), "--no-ai", "--apply", "--flat"])
        self.assertEqual(self.files(), ["Documents/invoice.pdf", "Images/Screenshot 1.png"])

    def test_file_blocking_a_subfolder_is_reported(self):
        make_files(self.target, ["Images/Screenshots", "Screenshot 1.png"])  # a *file* called Screenshots
        output = run([str(self.target), "--no-ai", "--apply"])
        self.assertIn("a file named 'Screenshots' is in the way of the 'Images/Screenshots' folder", output)
        self.assertEqual(self.files(), ["Images/Screenshots", "Screenshot 1.png"])

    # --- undo cleanup ---

    def test_undo_removes_folders_it_emptied(self):
        make_files(self.target, ["Screenshot 1.png", "a.pdf"])
        run([str(self.target), "--no-ai", "--apply"])
        (self.target / "Images/Screenshots/.DS_Store").write_text("finder")  # Finder adds these
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")

        output = run(["--undo", str(log_file)])

        self.assertIn("[CLEANED]", output)
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ["Screenshot 1.png", "a.pdf"])

    def test_undo_keeps_folders_that_still_have_files(self):
        make_files(self.target, ["Documents/keep-me.pdf", "a.pdf"])
        run([str(self.target), "--no-ai", "--apply"])
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["Documents/keep-me.pdf", "a.pdf"])

    def test_repeated_collisions_keep_counting(self):
        make_files(self.target, ["Documents/a.pdf", "Documents/a (1).pdf", "a.pdf"])
        run([str(self.target), "--no-ai", "--apply"])
        self.assertTrue((self.target / "Documents/a (2).pdf").exists())

    def test_undo_skips_missing_files_and_never_overwrites(self):
        make_files(self.target, ["a.pdf", "b.png"])
        run([str(self.target), "--no-ai", "--apply"])
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")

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
