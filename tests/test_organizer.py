import importlib.util
import json
import os
import plistlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from downloads_organizer import agent, ai, cli, duplicates, launchagent, mover, paths, rules, ui, watcher


def has_module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:  # the parent package isn't installed
        return False


def make_files(root: Path, names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def run(args):
    """Run cli.main quietly and return what it printed."""
    out = StringIO()
    with redirect_stdout(out):
        cli.main(args)
    return out.getvalue()


class TempFolderTest(unittest.TestCase):
    """Each test gets its own folder; logs and config never touch the real home folder."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.target = self.root / "downloads"
        self.target.mkdir()
        for name, value in [
            ("LOG_DIR", self.root / "logs"),
            ("CONFIG_FILE", self.root / "no-config.toml"),
            ("WATCH_LOG", self.root / "watcher.log"),
            ("LAUNCH_AGENTS_DIR", self.root / "LaunchAgents"),
        ]:
            patch = mock.patch.object(paths, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def files(self):
        return sorted(str(p.relative_to(self.target)) for p in self.target.rglob("*") if p.is_file())

    def write(self, name, content):
        path = self.target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


class OrganizerTest(TempFolderTest):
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
        with mock.patch.object(ai, "classify_with_ai", return_value=fake):
            run([str(self.target), "--apply"])
        self.assertEqual(self.files(), ["Documents/itinerary", "Other/evil", "Other/mystery.xyz"])

    def test_ai_failure_falls_back_to_other(self):
        make_files(self.target, ["mystery.xyz"])
        with mock.patch.object(ai, "classify_with_ai", side_effect=RuntimeError("no key")):
            output = run([str(self.target), "--apply"])
        self.assertIn("[AI ERROR] no key", output)
        self.assertEqual(self.files(), ["Other/mystery.xyz"])

    def test_undo_restores_original_layout(self):
        make_files(self.target, ["a.pdf", "b.png", "c.zip"])
        run([str(self.target), "--no-ai", "--apply"])
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        self.assertEqual(len(mover.read_log(log_file)), 3)

        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["a.pdf", "b.png", "c.zip"])

    def test_undo_still_reads_old_json_array_logs(self):
        make_files(self.target, ["Documents/a.pdf"])
        old_log = self.root / "old.json"
        old_log.write_text(
            json.dumps([{"from": str(self.target / "a.pdf"), "to": str(self.target / "Documents/a.pdf")}])
        )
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

        with mock.patch("downloads_organizer.mover.shutil.move", side_effect=flaky_move):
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

        with mock.patch("downloads_organizer.mover.shutil.move", side_effect=crash_on_second):
            with self.assertRaises(KeyboardInterrupt):
                run([str(self.target), "--no-ai", "--apply"])

        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        self.assertEqual(len(mover.read_log(log_file)), 1)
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
        with mock.patch.object(ai, "classify_with_ai", return_value={}) as fake_ai:
            run([str(self.target), "--apply"])
        fake_ai.assert_called_once()
        self.assertEqual(fake_ai.call_args.args[0], ["notes"])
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
        make_files(
            self.target,
            [
                "Screenshot 2026-12-26 at 10.00.00.png",
                "IMG_1234.HEIC",
                "logo.png",
                "Screen Recording 2026-12-26.mov",
                "meeting.webm",
                "trailer.mp4",
                "Invoice_March.pdf",
                "bank-statement-nov.pdf",
                "notes.pdf",
            ],
        )
        run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(
            self.files(),
            [
                "Documents/Invoices & Receipts/Invoice_March.pdf",
                "Documents/Statements/bank-statement-nov.pdf",
                "Documents/notes.pdf",
                "Images/Photos/IMG_1234.HEIC",
                "Images/Screenshots/Screenshot 2026-12-26 at 10.00.00.png",
                "Images/logo.png",
                "Videos/Recordings/Screen Recording 2026-12-26.mov",
                "Videos/Recordings/meeting.webm",
                "Videos/trailer.mp4",
            ],
        )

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

        (self.target / "Documents/a.pdf").unlink()  # moved file deleted by the user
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
            mock.Mock(parsed=[ai.FileCategory(filename=f, category=c) for f, c in answers])
            for answers in answers_per_call
        ]
        return client

    def test_rejects_unknown_filenames_and_folders(self):
        client = self.fake_client(
            [
                [
                    ("itinerary", "Documents"),  # valid
                    ("notes", "../../etc"),  # path-like folder -> rejected
                    ("notes2", "SecretStuff"),  # folder not in the allowed list -> rejected
                    ("invented.txt", "Documents"),  # filename it was never given -> rejected
                ]
            ]
        )
        with mock.patch("google.genai.Client", return_value=client):
            result = ai.classify_with_ai(["itinerary", "notes", "notes2"])
        self.assertEqual(result, {"itinerary": "Documents"})

    def test_sends_files_in_batches(self):
        names = [f"file{i}" for i in range(250)]
        client = self.fake_client([[], [], []])
        with mock.patch("google.genai.Client", return_value=client):
            ai.classify_with_ai(names)
        calls = client.models.generate_content.call_args_list
        self.assertEqual(len(calls), 3)  # 100 + 100 + 50
        self.assertIn("file249", calls[2].kwargs["contents"])
        self.assertNotIn("file99\n", calls[1].kwargs["contents"])

    def test_handles_empty_response(self):
        client = mock.MagicMock()
        client.models.generate_content.return_value = mock.Mock(parsed=None)
        with mock.patch("google.genai.Client", return_value=client):
            self.assertEqual(ai.classify_with_ai(["x"]), {})

    def test_custom_folders_are_offered_and_enforced(self):
        client = self.fake_client([[("song", "Music"), ("clip", "Documents")]])
        with mock.patch("google.genai.Client", return_value=client):
            result = ai.classify_with_ai(["song", "clip"], ["Music", "Other"])
        self.assertEqual(result, {"song": "Music"})
        self.assertIn("Music, Other", client.models.generate_content.call_args.kwargs["contents"])


class TrashDuplicatesTest(TempFolderTest):
    def setUp(self):
        super().setUp()
        trash_patch = mock.patch("send2trash.send2trash", side_effect=lambda p: os.remove(p))
        self.trash = trash_patch.start()
        self.addCleanup(trash_patch.stop)

    def trashed(self):
        target = self.target.resolve()  # macOS: /var -> /private/var
        return sorted(str(Path(c.args[0]).relative_to(target)) for c in self.trash.call_args_list)

    def test_asks_first_and_does_nothing_without_yes(self):
        self.write("a.pdf", b"same")
        self.write("a (1).pdf", b"same")
        with mock.patch("builtins.input", return_value="n") as ask:
            output = run([str(self.target), "--trash-duplicates"])
        ask.assert_called_once()
        self.assertIn("Move 1 file(s), 4 B to the Trash?", ask.call_args.args[0])
        self.assertIn("Nothing moved", output)
        self.trash.assert_not_called()

    def test_trashes_the_copy_and_keeps_the_original(self):
        self.write("a.pdf", b"same")
        self.write("a (1).pdf", b"same")
        with mock.patch("builtins.input", return_value="y"):
            output = run([str(self.target), "--trash-duplicates"])
        self.assertEqual(self.trashed(), ["a (1).pdf"])
        self.assertEqual(self.files(), ["a.pdf"])
        self.assertIn("Put Back", output)

    def test_keeps_the_sorted_copy_over_the_one_in_duplicates(self):
        self.write("Duplicates/invoice.pdf", b"same")  # put there by an earlier run
        self.write("Documents/invoice (1).pdf", b"same")  # worse name, but it's the filed one
        run([str(self.target), "--trash-duplicates", "--yes"])
        self.assertEqual(self.trashed(), ["Duplicates/invoice.pdf"])

    def test_keeps_one_of_three_copies(self):
        for name in ["x.png", "x (1).png", "x copy.png"]:
            self.write(name, b"pixels")
        run([str(self.target), "--trash-duplicates", "--yes"])
        self.assertEqual(self.files(), ["x.png"])

    def test_skips_a_copy_whose_original_changed_after_listing(self):
        self.write("a.pdf", b"same")
        self.write("a (1).pdf", b"same")

        def edit_original(prompt):
            (self.target / "a.pdf").write_bytes(b"edited!")
            duplicates._hash_cache.clear()
            return "y"

        with mock.patch("builtins.input", side_effect=edit_original):
            output = run([str(self.target), "--trash-duplicates"])
        self.assertIn("its original changed, keeping it", output)
        self.trash.assert_not_called()

    def test_no_duplicates(self):
        self.write("a.pdf", b"one")
        self.write("b.pdf", b"two")
        output = run([str(self.target), "--trash-duplicates", "--yes"])
        self.assertIn("No duplicates found", output)

    def test_trash_error_is_reported_and_others_continue(self):
        for name in ["a.pdf", "a (1).pdf", "b.png", "b (1).png"]:
            self.write(name, name[0].encode() * 3)

        def flaky_trash(path):
            if "a (1)" in path:
                raise OSError("locked")
            os.remove(path)

        self.trash.side_effect = flaky_trash
        output = run([str(self.target), "--trash-duplicates", "--yes"])
        self.assertIn("[ERROR] a (1).pdf: locked", output)
        self.assertIn("Moved 1 file(s) to the Trash. 1 skipped.", output)


class ConfigTest(TempFolderTest):
    def config(self, text):
        path = self.root / "rules.toml"
        path.write_text(text)
        return path

    def test_adds_a_category_and_takes_its_extensions_from_the_defaults(self):
        cfg = self.config('[categories]\nData = ["csv", "parquet"]\n')
        make_files(self.target, ["sales.csv", "big.parquet", "budget.xlsx"])
        run([str(self.target), "--no-ai", "--apply", "--config", str(cfg)])
        self.assertEqual(self.files(), ["Data/big.parquet", "Data/sales.csv", "Spreadsheets/budget.xlsx"])

    def test_replaces_subfolder_rules(self):
        cfg = self.config('[[subfolders]]\ncategory = "Documents"\npattern = "^cv|resume"\nfolder = "Career"\n')
        make_files(self.target, ["Resume_2026.pdf", "invoice.pdf", "Screenshot 1.png"])
        run([str(self.target), "--no-ai", "--apply", "--config", str(cfg)])
        self.assertEqual(
            self.files(),
            ["Documents/Career/Resume_2026.pdf", "Documents/invoice.pdf", "Images/Screenshot 1.png"],
        )

    def test_default_config_file_is_used_when_present(self):
        default = self.root / "home-config.toml"
        default.write_text('[categories]\nBooks = ["epub"]\n')
        make_files(self.target, ["novel.epub"])
        with mock.patch.object(paths, "CONFIG_FILE", default):
            run([str(self.target), "--no-ai", "--apply"])
        self.assertEqual(self.files(), ["Books/novel.epub"])

    def test_custom_categories_are_offered_to_ai(self):
        cfg = self.config('[categories]\nBooks = ["epub"]\n')
        make_files(self.target, ["mystery"])
        with mock.patch.object(ai, "classify_with_ai", return_value={"mystery": "Books"}) as fake_ai:
            run([str(self.target), "--apply", "--config", str(cfg)])
        self.assertIn("Books", fake_ai.call_args.args[1])
        self.assertEqual(self.files(), ["Books/mystery"])

    def test_report_uses_custom_categories(self):
        cfg = self.config('[categories]\nBooks = ["epub"]\n')
        self.write("novel.epub", b"book")
        output = run([str(self.target), "--report", "--config", str(cfg)])
        self.assertIn("Books", output.split("Space by file type ---")[1])

    def test_invalid_configs_exit_with_a_clear_message(self):
        cases = {
            "not toml at all [": "can't read",
            "[folders]\n": "unknown section",
            '[categories]\n"../escape" = ["pdf"]\n': "not a valid folder name",
            '[categories]\nDuplicates = ["pdf"]\n': "not a valid folder name",
            '[categories]\nDocs = "pdf"\n': "must be a list of extensions",
            '[[subfolders]]\ncategory = "Images"\npattern = "["\nfolder = "X"\n': "bad pattern",
            '[[subfolders]]\ncategory = "Nope"\npattern = "x"\nfolder = "X"\n': "unknown category",
            '[[subfolders]]\ncategory = "Images"\npattern = "x"\nfolder = "a/b"\n': "not a valid folder name",
            '[[subfolders]]\ncategory = "Images"\npattern = "x"\n': "needs exactly",
        }
        make_files(self.target, ["a.pdf"])
        for text, message in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(SystemExit) as ctx:
                    run([str(self.target), "--no-ai", "--config", str(self.config(text))])
                self.assertIn(message, str(ctx.exception.code))
        self.assertEqual(self.files(), ["a.pdf"])

    def test_missing_explicit_config_is_an_error(self):
        with self.assertRaises(SystemExit) as ctx:
            run([str(self.target), "--config", str(self.root / "missing.toml")])
        self.assertIn("can't read", str(ctx.exception.code))

    def test_example_config_in_repo_is_valid(self):
        example = Path(__file__).resolve().parent.parent / "config.example.toml"
        loaded = rules.load_config(example)
        self.assertIn("Images", loaded.categories)
        self.assertIn("Books", loaded.categories)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class WatcherTimingTest(TempFolderTest):
    """The rules for when a new file is ready, tested with a fake clock (no real waiting)."""

    def setUp(self):
        super().setUp()
        self.target = self.target.resolve()
        self.clock = FakeClock()
        self.batches = []
        self.w = watcher.Watcher(self.target, self.batches.append, settle=5, clock=self.clock)

    def new_file(self, name, content=b"x"):
        path = self.target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.w.notify(path)
        return path

    def test_file_is_sorted_only_after_it_has_been_quiet(self):
        self.new_file("a.pdf")
        self.clock.now += 4.9
        self.w.tick()
        self.assertEqual(self.batches, [])
        self.clock.now += 0.2
        self.w.tick()
        self.assertEqual(self.batches, [[self.target / "a.pdf"]])

    def test_every_write_restarts_the_wait(self):
        self.new_file("big.mov")
        for _ in range(3):  # still downloading: a write every 3 seconds
            self.clock.now += 3
            self.new_file("big.mov")
            self.w.tick()
        self.assertEqual(self.batches, [])
        self.clock.now += 5
        self.w.tick()
        self.assertEqual(self.batches, [[self.target / "big.mov"]])

    def test_files_that_finish_together_are_one_batch(self):
        self.new_file("a.pdf")
        self.new_file("b.png")
        self.clock.now += 5
        self.w.tick()
        self.assertEqual(self.batches, [[self.target / "a.pdf", self.target / "b.png"]])

    def test_partial_downloads_hidden_files_and_subfolders_are_ignored(self):
        for name in ["movie.mp4.crdownload", "song.mp3.part", ".DS_Store", "Documents/sorted.pdf"]:
            self.new_file(name)
        self.clock.now += 60
        self.w.tick()
        self.assertEqual(self.batches, [])
        self.assertEqual(self.w.waiting, 0)

    def test_a_file_removed_before_it_settles_is_skipped(self):
        path = self.new_file("temp.pdf")
        path.unlink()
        self.clock.now += 5
        self.w.tick()
        self.assertEqual(self.batches, [])

    def test_files_that_were_already_there_are_never_touched(self):
        old = self.target / "old.pdf"
        old.write_bytes(b"old")
        self.w = watcher.Watcher(self.target, self.batches.append, settle=5, clock=self.clock, existing={old})
        self.w.notify(old)  # a late or unrelated event for a file that was already there
        self.clock.now += 60
        self.w.tick()
        self.assertEqual(self.batches, [])

    def test_a_new_file_reusing_an_old_name_is_sorted(self):
        old = self.target / "report.pdf"
        old.write_bytes(b"old")
        self.w = watcher.Watcher(self.target, self.batches.append, settle=5, clock=self.clock, existing={old})
        old.unlink()
        self.w.forget(old)
        self.new_file("report.pdf", b"downloaded again")
        self.clock.now += 5
        self.w.tick()
        self.assertEqual(self.batches, [[old]])

    def test_a_file_is_only_handed_over_once(self):
        self.new_file("a.pdf")
        self.clock.now += 5
        self.w.tick()
        self.w.tick()
        self.assertEqual(len(self.batches), 1)


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "file events are tested on macOS and Linux")
class WatchEndToEndTest(TempFolderTest):
    """The real watcher, with real file events, on a temporary folder."""

    def start(self, apply=True):
        self.target = self.target.resolve()
        self.stop = threading.Event()

        def sort_files(files):
            plan = cli.plan_moves(files, use_ai=False, target=self.target)
            cli.execute(self.target, plan, apply=apply)

        self.output = StringIO()

        def run_watch():
            with redirect_stdout(self.output):
                watcher.watch(self.target, sort_files, settle=0.3, stop=self.stop, poll=0.05)

        self.thread = threading.Thread(target=run_watch, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.stop.set)
        time.sleep(0.5)  # let the observer start

    def wait_for(self, condition, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_a_finished_download_is_sorted_and_existing_files_are_left_alone(self):
        self.write("already-here.pdf", b"old")
        self.start()
        partial = self.target / "report.pdf.crdownload"
        partial.write_bytes(b"downloading")
        time.sleep(0.8)
        self.assertTrue(partial.exists(), "a download in progress must not be touched")

        partial.rename(self.target / "report.pdf")
        self.assertTrue(self.wait_for(lambda: (self.target / "Documents/report.pdf").exists()))
        self.assertTrue((self.target / "already-here.pdf").exists())
        self.assertEqual(len(list((self.root / "logs").glob("moves-*.jsonl"))), 1)

    def test_preview_mode_moves_nothing(self):
        self.start(apply=False)
        (self.target / "notes.txt").write_bytes(b"hi")
        self.assertTrue(self.wait_for(lambda: "[DRY RUN] 'notes.txt'" in self.output.getvalue()))
        self.assertTrue((self.target / "notes.txt").exists())

    def test_stop_ends_the_watcher(self):
        self.start()
        self.stop.set()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.assertIn("Stopped watching.", self.output.getvalue())


class WatchCliTest(TempFolderTest):
    def test_watch_uses_your_options_and_sorts_only_the_new_files(self):
        self.write("old.pdf", b"already here")
        self.write("new.png", b"new download")
        with mock.patch.object(watcher, "watch") as fake_watch:
            output = run([str(self.target), "--watch", "--apply", "--no-ai", "--settle", "2"])
        target, sort_files = fake_watch.call_args.args
        self.assertEqual(fake_watch.call_args.kwargs["settle"], 2.0)
        self.assertNotIn("Preview mode", output)

        with redirect_stdout(StringIO()):
            sort_files([target / "new.png"])  # what the watcher calls when a download finishes
        self.assertEqual(self.files(), ["Images/new.png", "old.pdf"])

    def test_watch_without_apply_says_it_is_a_preview(self):
        with mock.patch.object(watcher, "watch"):
            output = run([str(self.target), "--watch"])
        self.assertIn("Preview mode", output)

    def test_watch_cannot_be_combined_with_other_modes(self):
        for other in (["--report"], ["--trash-duplicates"], ["--install-watcher"], ["--undo", "x.jsonl"]):
            with self.subTest(other=other), redirect_stdout(StringIO()), mock.patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main([str(self.target), "--watch", *other])

    def test_settle_must_be_positive(self):
        with mock.patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
            cli.main([str(self.target), "--watch", "--settle", "0"])


@mock.patch.object(launchagent.sys, "platform", "darwin")
class LaunchAgentTest(TempFolderTest):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(
            launchagent.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
        )
        self.launchctl = patch.start()
        self.addCleanup(patch.stop)

    def plist(self):
        with launchagent.plist_path().open("rb") as f:
            return plistlib.load(f)

    def launchctl_calls(self):
        return [c.args[0][1] for c in self.launchctl.call_args_list]

    def test_install_writes_a_login_item_that_watches_this_folder(self):
        with mock.patch("builtins.input", return_value="y"):
            output = run([str(self.target), "--install-watcher"])
        data = self.plist()
        args = data["ProgramArguments"]
        self.assertEqual(args[:3], [sys.executable, "-m", "downloads_organizer"])
        self.assertIn(str(self.target.resolve()), args)
        for flag in ("--watch", "--apply", "--no-ai"):
            self.assertIn(flag, args)
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["KeepAlive"])
        self.assertEqual(data["StandardOutPath"], str(paths.WATCH_LOG))
        self.assertEqual(data["EnvironmentVariables"], {"PYTHONUNBUFFERED": "1"})  # no API key in the file
        self.assertEqual(self.launchctl_calls(), ["bootout", "bootstrap"])
        self.assertIn("Installed and running", output)

    def test_install_passes_your_config_file(self):
        cfg = self.root / "rules.toml"
        cfg.write_text('[categories]\nBooks = ["epub"]\n')
        run([str(self.target), "--install-watcher", "--yes", "--config", str(cfg)])
        args = self.plist()["ProgramArguments"]
        self.assertEqual(args[args.index("--config") + 1], str(cfg.resolve()))

    def test_install_asks_first(self):
        with mock.patch("builtins.input", return_value="n"):
            output = run([str(self.target), "--install-watcher"])
        self.assertIn("Nothing installed", output)
        self.assertFalse(launchagent.plist_path().exists())
        self.launchctl.assert_not_called()

    def test_install_reports_a_launchctl_failure(self):
        self.launchctl.return_value = mock.Mock(returncode=5, stdout="", stderr="Bootstrap failed: 5")
        with self.assertRaises(SystemExit) as ctx:
            run([str(self.target), "--install-watcher", "--yes"])
        self.assertIn("Bootstrap failed", str(ctx.exception.code))

    def test_uninstall_stops_and_removes_it(self):
        run([str(self.target), "--install-watcher", "--yes"])
        self.launchctl.reset_mock()
        output = run(["--uninstall-watcher"])
        self.assertFalse(launchagent.plist_path().exists())
        self.assertEqual(self.launchctl_calls(), ["bootout"])
        self.assertIn("stopped and removed", output)

    def test_uninstall_when_nothing_is_installed(self):
        output = run(["--uninstall-watcher"])
        self.assertIn("No watcher was installed", output)

    def test_other_systems_get_a_clear_message(self):
        with mock.patch.object(launchagent.sys, "platform", "linux"), self.assertRaises(SystemExit) as ctx:
            run([str(self.target), "--install-watcher", "--yes"])
        self.assertIn("only work on macOS", str(ctx.exception.code))


def fn_call(name, **args):
    return {"functionCall": {"name": name, "args": args}}


def move(filename, folder, reason="because"):
    return {"filename": filename, "folder": folder, "reason": reason}


class ScriptedGemini:
    """The real Gemini SDK with only the network call replaced by a scripted conversation.

    Each turn is a list of parts the model "replies" with: function calls, or {"text": ...} to finish.
    Every request the SDK would have sent is kept in `requests` for inspection.
    """

    def __init__(self, test, turns, error=None, usage=None):
        from google import genai
        from google.genai import types

        self.types = types
        self.turns = list(turns)
        self.requests = []
        self.error = error
        self.usage = usage  # usageMetadata to report on every reply, like the real API
        self.client = genai.Client(api_key="offline-test-key")
        patch = mock.patch.object(self.client.models._api_client, "request", side_effect=self._reply)
        patch.start()
        test.addCleanup(patch.stop)
        client_patch = mock.patch("google.genai.Client", return_value=self.client)
        client_patch.start()
        test.addCleanup(client_patch.stop)

    def _reply(self, http_method, path, request_dict, http_options=None):
        self.requests.append(request_dict)
        if self.error:
            raise self.error
        parts = self.turns.pop(0) if self.turns else [{"text": "Done."}]
        body = {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}
        if self.usage:
            body["usageMetadata"] = self.usage
        return self.types.HttpResponse(headers={}, body=json.dumps(body))

    def tool_results(self, request_index):
        """The tool results the model received at the start of request #request_index."""
        last = self.requests[request_index]["contents"][-1]
        responses = [p.get("functionResponse") or p["function_response"] for p in last["parts"]]
        return {r["name"]: r["response"] for r in responses}


class AgentModeTest(TempFolderTest):
    def setUp(self):
        super().setUp()
        self.target = self.target.resolve()

    def test_the_summary_is_only_the_reply_text_without_thoughts(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(
            self,
            [
                [
                    {"text": "thinking about folders", "thought": True},
                    {"text": "Planned nothing.", "thoughtSignature": "c2lnbmF0dXJl"},
                ]
            ],
        )
        result = agent.run_agent(self.target, [self.target / "a.pdf"])
        self.assertEqual(result.summary, "Planned nothing.")

    def test_agent_looks_plans_and_the_plan_is_only_previewed(self):
        make_files(self.target, ["IMG_0042.HEIC", "q4-numbers.xlsx", "Documents/old.pdf"])
        gemini = ScriptedGemini(
            self,
            [
                [fn_call("list_files"), fn_call("list_folders")],
                [
                    fn_call(
                        "propose_moves",
                        moves=[
                            move("IMG_0042.HEIC", "Images/Photos", "camera photo"),
                            move("q4-numbers.xlsx", "Finance/2026", "quarterly numbers"),
                        ],
                    )
                ],
                [{"text": "Photos to Images/Photos, the spreadsheet to Finance/2026."}],
            ],
        )
        output = run([str(self.target), "--agent"])

        self.assertIn("sending the names, sizes and dates of 2 file(s)", output)
        self.assertIn("'q4-numbers.xlsx' -> 'Finance/2026/'  quarterly numbers", output)
        self.assertIn("[DRY RUN] 'IMG_0042.HEIC' -> 'Images/Photos/IMG_0042.HEIC'", output)
        self.assertIn("Agent's summary: Photos to Images/Photos", output)
        self.assertIn("(3 model turn(s), 3 tool call(s))", output)
        self.assertEqual(self.files(), ["Documents/old.pdf", "IMG_0042.HEIC", "q4-numbers.xlsx"])

        first = gemini.requests[0]
        self.assertIn("organize the loose files", json.dumps(first).lower())  # system prompt sent
        declared = {d["name"] for d in first["tools"][0]["functionDeclarations"]}
        self.assertEqual(declared, {"list_files", "list_folders", "propose_moves"})

        seen = gemini.tool_results(1)
        listed = {f["name"]: f["rule_suggestion"] for f in seen["list_files"]["files"]}
        self.assertEqual(listed, {"IMG_0042.HEIC": "Images/Photos", "q4-numbers.xlsx": "Spreadsheets"})
        self.assertEqual(seen["list_folders"]["folders"], ["Documents"])
        self.assertEqual(gemini.tool_results(2)["propose_moves"]["accepted"], ["IMG_0042.HEIC", "q4-numbers.xlsx"])

    def test_every_turn_and_tool_call_is_traced_without_file_names(self):
        make_files(self.target, ["secret-plans.pdf", "IMG_0042.HEIC"])
        ScriptedGemini(
            self,
            [
                [fn_call("list_files"), fn_call("list_folders")],
                [
                    fn_call(
                        "propose_moves", moves=[move("secret-plans.pdf", "Documents"), move("ghost.pdf", "Documents")]
                    )
                ],
                [fn_call("delete_everything")],
                [{"text": "Done."}],
            ],
            usage={
                "promptTokenCount": 100,
                "candidatesTokenCount": 10,
                "thoughtsTokenCount": 5,
                "totalTokenCount": 115,
            },
        )
        result = agent.run_agent(self.target, sorted(self.target.iterdir()), instruction="keep it private")
        trace = result.trace

        self.assertEqual([s.kind for s in trace.spans].count("model"), 4)
        self.assertEqual(
            [s.name for s in trace.of("tool")], ["list_files", "list_folders", "propose_moves", "delete_everything"]
        )
        model = trace.of("model")
        self.assertEqual((model[0].attrs["function_calls"], model[0].attrs["prompt_tokens"]), (2, 100))
        self.assertEqual(trace.of("tool")[0].attrs, {"turn": 1, "count": 2})
        self.assertEqual(
            trace.of("tool")[2].attrs, {"turn": 2, "proposed": 2, "accepted": 1, "rejected": 1, "unknown_files": 1}
        )
        self.assertEqual(trace.of("tool")[3].attrs["error"], "unknown tool")
        summary = trace.summary()
        self.assertEqual((summary["turns"], summary["tool_calls"], summary["total_tokens"]), (4, 4, 460))
        self.assertEqual((summary["files"], summary["finished"]), (2, True))

        saved = trace.save(self.root / "traces").read_text()
        for private in ("secret-plans", "IMG_0042", "ghost", "keep it private", "Documents"):
            self.assertNotIn(private, saved)

    def test_the_cli_saves_a_trace_and_trace_report_shows_the_breakdown(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(
            self,
            [[fn_call("list_files")], [fn_call("propose_moves", moves=[move("a.pdf", "Documents")])]],
            usage={"promptTokenCount": 1000, "candidatesTokenCount": 20, "totalTokenCount": 1020},
        )
        output = run([str(self.target), "--agent"])
        self.assertIn("(3 model turn(s), 2 tool call(s)) · 3,060 tokens · ", output)
        traces = list((self.root / "logs" / "traces").glob("agent-*.jsonl"))
        self.assertEqual(len(traces), 1)
        self.assertIn(f"Trace: {traces[0]}", output)

        report = run(["--trace-report"])
        self.assertIn(" 1  model -> 1 tool call(s)", report)
        self.assertIn("list_files", report)
        self.assertIn("1 proposed: 1 accepted, 0 rejected", report)
        self.assertIn(" 3  model -> final answer", report)
        self.assertIn("Tokens 3,060 (prompt 3,000, output 60, thinking 0)", report)
        self.assertEqual(run(["--trace-report", str(traces[0])]), report)

    def test_trace_report_before_any_agent_run(self):
        with self.assertRaises(SystemExit) as e:
            run(["--trace-report"])
        self.assertIn("No agent trace yet", str(e.exception))

    @unittest.skipUnless(has_module("opentelemetry.sdk"), "opentelemetry-sdk not installed")
    def test_spans_go_to_opentelemetry_when_it_is_installed(self):
        from opentelemetry import trace as otel
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        otel.set_tracer_provider(provider)
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(self, [[fn_call("list_files")]])
        agent.run_agent(self.target, [self.target / "a.pdf"])

        names = [s.name for s in exporter.get_finished_spans()]
        self.assertEqual(names, ["model.generate_content", "tool.list_files", "model.generate_content", "run.agent"])
        run_span = exporter.get_finished_spans()[-1]
        self.assertEqual(run_span.attributes["organizer.files"], 1)
        self.assertEqual(exporter.get_finished_spans()[0].parent.span_id, run_span.context.span_id)

    def test_apply_moves_through_the_normal_mover_with_undo(self):
        make_files(self.target, ["tax_2026.pdf", "Finance/2026/tax_2026.pdf"])  # same name, different file
        ScriptedGemini(self, [[fn_call("propose_moves", moves=[move("tax_2026.pdf", "Finance/2026")])]])
        run([str(self.target), "--agent", "--apply"])
        self.assertEqual(self.files(), ["Finance/2026/tax_2026 (1).pdf", "Finance/2026/tax_2026.pdf"])  # no overwrite
        (log_file,) = (self.root / "logs").glob("moves-*.jsonl")
        run(["--undo", str(log_file)])
        self.assertEqual(self.files(), ["Finance/2026/tax_2026.pdf", "tax_2026.pdf"])

    def test_unsafe_proposals_are_rejected_and_explained_so_the_agent_can_fix_them(self):
        make_files(self.target, ["a.pdf", "Notes"])  # a *file* called Notes
        bad = [
            move("a.pdf", "../outside"),
            move("a.pdf", ".hidden"),
            move("a.pdf", "/etc"),
            move("a.pdf", "Duplicates/x"),
            move("a.pdf", "Notes/2026"),
            move("missing.pdf", "Documents"),
            {"filename": "a.pdf"},
        ]
        gemini = ScriptedGemini(
            self,
            [[fn_call("propose_moves", moves=bad)], [fn_call("propose_moves", moves=[move("a.pdf", "Documents")])]],
        )
        output = run([str(self.target), "--agent", "--apply"])

        rejected = gemini.tool_results(1)["propose_moves"]["rejected"]
        errors = " | ".join(r["error"] for r in rejected)
        self.assertEqual(len(rejected), len(bad))
        self.assertIn("unsafe or invalid folder name '../outside'", errors)
        self.assertIn("'Notes' is in the way", errors)
        self.assertIn("no such file", errors)
        self.assertIn("needs a filename and a folder", errors)
        self.assertEqual(gemini.tool_results(2)["propose_moves"]["accepted"], ["a.pdf"])
        self.assertIn("[MOVED] 'a.pdf' -> 'Documents/a.pdf'", output)
        self.assertEqual(self.files(), ["Documents/a.pdf", "Notes"])

    def test_exact_copies_can_go_to_duplicates_but_nothing_else_can(self):
        self.write("a.pdf", b"same bytes")
        self.write("a copy.pdf", b"same bytes")
        self.write("b.pdf", b"different")
        gemini = ScriptedGemini(
            self,
            [[fn_call("propose_moves", moves=[move("a copy.pdf", "Duplicates"), move("b.pdf", "Duplicates")])]],
        )
        run([str(self.target), "--agent", "--apply"])
        result = gemini.tool_results(1)["propose_moves"]
        self.assertEqual(result["accepted"], ["a copy.pdf"])
        self.assertIn("only exact copies", result["rejected"][0]["error"])
        self.assertEqual(self.files(), ["Duplicates/a copy.pdf", "a.pdf", "b.pdf"])

    def test_files_the_agent_does_not_plan_stay_where_they_are(self):
        make_files(self.target, ["a.pdf", "b.png"])
        ScriptedGemini(self, [[fn_call("propose_moves", moves=[move("a.pdf", "Documents")])]])
        output = run([str(self.target), "--agent", "--apply"])
        self.assertIn("Not planned, will stay where they are: b.png", output)
        self.assertEqual(self.files(), ["Documents/a.pdf", "b.png"])

    def test_a_later_proposal_replaces_an_earlier_one(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(
            self,
            [
                [fn_call("propose_moves", moves=[move("a.pdf", "Documents")])],
                [fn_call("propose_moves", moves=[move("a.pdf", "Finance", "better")])],
            ],
        )
        run([str(self.target), "--agent", "--apply"])
        self.assertEqual(self.files(), ["Finance/a.pdf"])

    def test_the_turn_limit_stops_a_runaway_agent(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(self, [[fn_call("list_files")]] * 50)
        result = agent.run_agent(self.target, [self.target / "a.pdf"], max_turns=3)
        self.assertFalse(result.finished)
        self.assertEqual(result.turns, 3)
        self.assertIn("hit the 3-turn limit", agent.describe(result, self.target))
        self.assertEqual(self.files(), ["a.pdf"])

    def test_the_tool_call_limit_stops_an_agent_that_loops_on_tools(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(self, [[fn_call("list_files"), fn_call("list_folders")]] * 20)
        result = agent.run_agent(self.target, [self.target / "a.pdf"], max_tool_calls=5)
        self.assertFalse(result.finished)
        self.assertEqual(result.session.tool_calls, 4)  # the 3rd pair would have exceeded 5, so it never ran
        self.assertEqual(result.stop_reason, "the 5-tool-call limit")
        self.assertIn("hit the 5-tool-call limit", agent.describe(result, self.target))
        self.assertEqual(result.trace.summary()["stop_reason"], "the 5-tool-call limit")
        self.assertEqual(self.files(), ["a.pdf"])

    def test_unknown_tools_get_an_error_instead_of_a_crash(self):
        make_files(self.target, ["a.pdf"])
        gemini = ScriptedGemini(self, [[fn_call("delete_everything")], [{"text": "ok"}]])
        run([str(self.target), "--agent"])
        self.assertIn("unknown tool", gemini.tool_results(1)["delete_everything"]["error"])
        self.assertEqual(self.files(), ["a.pdf"])

    def test_api_errors_stop_cleanly_and_move_nothing(self):
        make_files(self.target, ["a.pdf"])
        ScriptedGemini(self, [], error=RuntimeError("429 quota exceeded"))
        with self.assertRaises(SystemExit) as ctx:
            run([str(self.target), "--agent", "--apply"])
        self.assertIn("429 quota exceeded", str(ctx.exception.code))
        self.assertIn("Nothing was moved", str(ctx.exception.code))
        self.assertEqual(self.files(), ["a.pdf"])

    def test_your_instruction_is_passed_to_the_agent(self):
        make_files(self.target, ["a.pdf"])
        gemini = ScriptedGemini(self, [[{"text": "nothing to do"}]])
        run([str(self.target), "--agent", "tax and invoices go to Finance/2026"])
        self.assertIn("tax and invoices go to Finance/2026", json.dumps(gemini.requests[0]["contents"]))

    def test_clients_pin_the_api_version(self):
        with mock.patch("google.genai.Client") as client_class:
            ai.make_client()
        self.assertEqual(client_class.call_args.kwargs["http_options"].api_version, "v1beta")

    def test_file_contents_are_never_sent(self):
        self.write("notes.txt", b"my bank PIN is 4821")
        gemini = ScriptedGemini(self, [[fn_call("list_files")], [{"text": "done"}]])
        run([str(self.target), "--agent"])
        sent = json.dumps(gemini.requests)
        self.assertIn("notes.txt", sent)
        self.assertNotIn("4821", sent)

    def test_agent_cannot_be_combined_with_other_modes(self):
        for other in (["--watch"], ["--report"], ["--no-ai"], ["--trash-duplicates"]):
            with self.subTest(other=other), mock.patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
                cli.main([str(self.target), "--agent", *other])

    def test_nothing_to_organize(self):
        output = run([str(self.target), "--agent"])
        self.assertIn("Nothing to organize", output)


class UiServerTest(TempFolderTest):
    """The --ui server over real HTTP on a random local port."""

    def setUp(self):
        super().setUp()
        self.target = self.target.resolve()
        self.gemini = None

    def start(self):
        factory = (lambda: self.gemini.client) if self.gemini else None
        self.app = ui.App(self.target, rules.DEFAULT_RULES, client_factory=factory)
        self.server = ui.UIServer(self.app)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, path, body=None, token=None, host=None, raw=False):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method="GET" if body is None else "POST")
        req.add_header(ui.TOKEN_HEADER, self.server.token if token is None else token)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                payload = r.read()
                return r.status, payload if raw else json.loads(payload)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def plan(self, mode="rules", instruction=""):
        with redirect_stdout(StringIO()):
            status, job = self.call("/api/plan", {"mode": mode, "instruction": instruction})
            self.assertEqual(status, 200, job)
            for _ in range(200):
                if job["status"] != "running":
                    return job
                time.sleep(0.02)
                _, job = self.call(f"/api/jobs/{job['id']}")
        self.fail("plan never finished")

    def quiet(self, path, body):
        with redirect_stdout(StringIO()):
            return self.call(path, body)

    def test_page_is_served_and_the_api_needs_the_token_and_host(self):
        self.start()
        status, html = self.call("/", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"Organization Plan", html)
        self.assertEqual(self.call("/api/state", token="wrong")[0], 403)
        self.assertEqual(self.call("/api/state", token="")[0], 403)
        self.assertEqual(self.call("/api/state", host="evil.example:80")[0], 403)  # DNS rebinding
        self.assertEqual(self.call("/api/state")[0], 200)

    def test_server_only_listens_on_localhost(self):
        self.start()
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertIn("#token=", self.server.url)

    def test_state_lists_loose_files_and_folders(self):
        make_files(self.target, ["a.pdf", "Images/old.png", ".hidden", "b.crdownload"])
        self.start()
        _, state = self.call("/api/state")
        self.assertEqual([f["name"] for f in state["files"]], ["a.pdf"])
        self.assertEqual(state["files"][0]["ext"], "PDF")
        self.assertEqual(state["folders"], [{"name": "Images", "files": 1}])
        self.assertFalse(state["can_undo"])

    def test_rules_plan_is_a_preview_then_apply_moves_only_selected_and_undo_restores(self):
        make_files(self.target, ["a.pdf", "b.png", "mystery.xyz"])
        self.start()
        job = self.plan()
        self.assertEqual(job["status"], "done")
        moves = {m["file"]: m for m in job["result"]["moves"]}
        self.assertEqual(moves["a.pdf"]["folder"], "Documents")
        self.assertEqual(moves["a.pdf"]["reason"], ".pdf files go to Documents")
        self.assertEqual(moves["mystery.xyz"]["reason"], "no rule matched")
        self.assertEqual(self.files(), ["a.pdf", "b.png", "mystery.xyz"])  # planning moves nothing

        status, res = self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf"]})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["moved"], [{"file": "a.pdf", "to": "Documents/a.pdf"}])
        self.assertEqual(self.files(), ["Documents/a.pdf", "b.png", "mystery.xyz"])
        self.assertTrue(self.call("/api/state")[1]["can_undo"])

        status, res = self.quiet("/api/undo", {})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["restored"], ["a.pdf"])
        self.assertEqual(self.files(), ["a.pdf", "b.png", "mystery.xyz"])
        self.assertEqual(self.quiet("/api/undo", {})[0], 400)  # nothing left to undo

    def test_the_browser_cannot_add_files_or_folders_to_the_plan(self):
        make_files(self.target, ["a.pdf"])
        (self.root / "secret.txt").write_text("outside the target")
        self.start()
        job = self.plan()
        status, res = self.quiet(
            "/api/apply", {"job": job["id"], "selected": ["../secret.txt", "nope.pdf"], "folder": "/etc"}
        )
        self.assertEqual(status, 400)
        self.assertIn("nothing selected", res["error"])
        self.assertEqual(self.files(), ["a.pdf"])
        self.assertTrue((self.root / "secret.txt").exists())

    def test_a_plan_can_only_be_applied_once(self):
        make_files(self.target, ["a.pdf"])
        self.start()
        job = self.plan()
        self.assertEqual(self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf"]})[0], 200)
        status, res = self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf"]})
        self.assertEqual(status, 409)
        self.assertIn("already applied", res["error"])

    def test_files_changed_after_planning_are_skipped(self):
        make_files(self.target, ["a.pdf", "b.png"])
        self.start()
        job = self.plan()
        (self.target / "a.pdf").unlink()
        status, res = self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf", "b.png"]})
        self.assertEqual(status, 200)
        self.assertEqual(res["moved"], [{"file": "b.png", "to": "Images/b.png"}])

    def test_bad_requests_are_rejected(self):
        self.start()
        self.assertEqual(self.call("/api/plan", {"mode": "rm -rf"})[0], 400)
        self.assertEqual(self.call("/api/plan", {"mode": "agent", "instruction": "x" * 5000})[0], 400)
        self.assertEqual(self.call("/api/jobs/nope")[0], 404)
        self.assertEqual(self.call("/api/apply", {"job": "nope", "selected": []})[0], 404)
        self.assertEqual(self.call("/api/nothing")[0], 404)
        req = urllib.request.Request(self.base + "/api/plan", data=b"mode=rules", method="POST")
        req.add_header(ui.TOKEN_HEADER, self.server.token)
        req.add_header("Content-Type", "application/x-www-form-urlencoded")  # what a cross-site form would send
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 415)

    def test_agent_mode_needs_an_api_key(self):
        make_files(self.target, ["a.pdf"])
        env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.start()
            self.assertFalse(self.call("/api/state")[1]["ai_available"])
            status, res = self.call("/api/plan", {"mode": "agent"})
        self.assertEqual(status, 400)
        self.assertIn("GEMINI_API_KEY", res["error"])

    def test_agent_plan_shows_tool_calls_and_rejections_and_moves_nothing(self):
        make_files(self.target, ["a.pdf", "b.png"])
        self.gemini = ScriptedGemini(
            self,
            [
                [fn_call("list_files"), fn_call("list_folders")],
                [fn_call("propose_moves", moves=[move("a.pdf", "Finance/2026", "tax form"), move("b.png", "/etc")])],
                [{"text": "Filed the tax form."}],
            ],
        )
        self.start()
        job = self.plan("agent", "tax goes to Finance/2026")
        self.assertEqual(job["status"], "done", job)
        texts = [e["text"] for e in job["events"]]
        self.assertIn("list_files() → 2 file(s)", texts)
        self.assertIn("propose_moves(2) → 1 accepted, 1 rejected", texts)
        rejected = next(e for e in job["events"] if e["text"].startswith("propose_moves"))
        self.assertFalse(rejected["ok"])
        self.assertIn("b.png: unsafe or invalid folder name", rejected["details"][0])
        self.assertEqual(
            job["result"]["moves"],
            [{"file": "a.pdf", "folder": "Finance/2026", "reason": "tax form", "duplicate": False}],
        )
        self.assertEqual(job["result"]["unplanned"], ["b.png"])
        self.assertEqual(job["result"]["summary"], "Filed the tax form.")
        self.assertIn("tax goes to Finance/2026", json.dumps(self.gemini.requests[0]["contents"]))
        self.assertEqual(self.files(), ["a.pdf", "b.png"])

        self.assertEqual(self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf", "b.png"]})[0], 200)
        self.assertEqual(self.files(), ["Finance/2026/a.pdf", "b.png"])

    def test_agent_error_is_reported_and_nothing_moves(self):
        make_files(self.target, ["a.pdf"])
        self.gemini = ScriptedGemini(self, [], error=RuntimeError("429 quota exceeded"))
        self.start()
        job = self.plan("agent")
        self.assertEqual(job["status"], "error")
        self.assertIn("429 quota exceeded", job["error"])
        self.assertEqual(self.quiet("/api/apply", {"job": job["id"], "selected": ["a.pdf"]})[0], 409)
        self.assertEqual(self.files(), ["a.pdf"])

    def test_cli_starts_the_ui_with_the_target_and_rules(self):
        with mock.patch.object(ui, "serve") as serve:
            run([str(self.target), "--ui", "--port", "8123", "--no-browser"])
        serve.assert_called_once_with(self.target, rules.DEFAULT_RULES, port=8123, open_browser=False)

    def test_cli_rejects_ui_with_other_modes_and_bad_ports(self):
        for args in (["--ui", "--watch"], ["--ui", "--agent"], ["--ui", "--port", "70000"]):
            with self.subTest(args=args), mock.patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
                cli.main([str(self.target), *args])


if __name__ == "__main__":
    unittest.main()
