"""The release gate understands the documented Markdown ATX heading forms."""
import unittest

from scripts.release_metadata import _changelog_version_errors


class ChangelogATXHeadingTests(unittest.TestCase):
    def test_indented_headings_with_optional_markers(self):
        for heading in (
            "## [1.2.3] - 2026-10-25",
            "   ## [1.2.3] - 2026-10-25 ### ",
            "  ## [1.2.3] - 2026-10-25\t#",
        ):
            with self.subTest(heading=heading):
                self.assertEqual(
                    _changelog_version_errors(heading + "\n", "1.2.3", require_dated_release=True), []
                )

    def test_indented_duplicate_is_not_silently_ignored(self):
        changelog = "## [1.2.3] - 2026-10-25\n\n   ## [1.2.3] - 2026-10-23 ##\n"
        errors = _changelog_version_errors(changelog, "1.2.3", require_dated_release=True)
        self.assertTrue(any("duplicate release section" in error for error in errors))

    def test_code_block_and_unseparated_hash_are_not_accepted(self):
        changelog = "    ## [1.2.3] - 2026-10-25\n\n## [1.2.3] - 2026-10-25###\n"
        errors = _changelog_version_errors(changelog, "1.2.3", require_dated_release=True)
        self.assertTrue(any("invalid release heading" in error for error in errors))
