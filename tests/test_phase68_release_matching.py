"""Regression coverage for supplemental release-name evidence."""
import unittest
from unittest.mock import patch

from subtitle_providers import _explicit_episode_release, _subdl_episode_name


class ReleaseMatchingTests(unittest.TestCase):
    def test_real_guessit_recognizes_underscore_episode_release(self):
        self.assertTrue(_explicit_episode_release("Example_Show_S01E02_1080p.srt"))
        self.assertTrue(_subdl_episode_name({"release_name":"Example_Show_S01E02_1080p.srt"}))

    def test_existing_explicit_guard_stays_active(self):
        with patch("guessit.guessit", side_effect=AssertionError("must not call")) as parser:
            self.assertTrue(_explicit_episode_release("Example Show S01E02"))
            self.assertTrue(_explicit_episode_release("Example Show 1x02"))
            parser.assert_not_called()

    def test_ordinary_movie_names_and_numeric_titles_are_not_rejected(self):
        with patch("guessit.guessit", side_effect=AssertionError("must not call")) as parser:
            for name in ("1917.2019.1080p.srt", "2001.A.Space.Odyssey.1968.mkv",
                         "Example Movie 2010", "S01", "Example_S01", None, 42):
                self.assertFalse(_explicit_episode_release(name))
            parser.assert_not_called()

    def test_parser_failure_does_not_override_existing_policy(self):
        with patch("guessit.guessit", side_effect=ValueError("synthetic")) as parser:
            self.assertFalse(_explicit_episode_release("Example_Show_S01E02_1080p.srt"))
            self.assertTrue(_explicit_episode_release("Example Show S01E02"))
            parser.assert_called_once()

    def test_parser_must_return_explicit_episode_evidence(self):
        for parsed in ({"type":"movie","season":1}, {"type":"episode"}, {}):
            with patch("guessit.guessit", return_value=parsed):
                self.assertFalse(_explicit_episode_release("Example_Show_S01E02_1080p.srt"))

if __name__ == "__main__":
    unittest.main()
