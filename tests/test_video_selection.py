import unittest
from types import SimpleNamespace
from video_duration import require_video_info, VideoDurationError, MAX_VIDEO_SECONDS
from video_selection import (VideoChoices, candidate_from_info, callback_owner,
                             render_choice, MAX_PENDING, TTL)


URL = "https://media.example/video"
INFO = {"id": "video-1", "extractor_key": "Example", "title": "Example film",
        "duration": MAX_VIDEO_SECONDS + 10, "ext": "mp4", "height": 720}


class CandidateTests(unittest.TestCase):
    def test_real_video_details_and_identity(self):
        item = candidate_from_info(INFO, URL)
        self.assertTrue(item.long)
        self.assertEqual(item.seconds, MAX_VIDEO_SECONDS + 10)
        self.assertEqual(item.quality, "mp4 720p")
        self.assertEqual(item.identity, candidate_from_info(dict(INFO, title="changed"), URL).identity)
        self.assertNotEqual(item.identity, candidate_from_info(dict(INFO, id="different"), URL).identity)
        self.assertNotEqual(item.identity, candidate_from_info(INFO, URL + "/different").identity)
        self.assertNotIn(item.identity, render_choice(item))
        self.assertNotIn(URL, render_choice(item))

    def test_unknown_and_valid_boundary(self):
        for seconds in (None, 0, float("nan"), -1, True, "invalid"):
            item = candidate_from_info(dict(INFO, duration=seconds), URL)
            self.assertIsNone(item.seconds)
            self.assertFalse(item.long)
            self.assertIn("المدة غير معروفة", render_choice(item))
        self.assertFalse(candidate_from_info(dict(INFO, duration=MAX_VIDEO_SECONDS), URL).long)
        self.assertEqual(require_video_info(dict(INFO, duration=MAX_VIDEO_SECONDS)), MAX_VIDEO_SECONDS)
        with self.assertRaises(VideoDurationError):
            require_video_info(INFO)

    def test_reject_unverified_or_ineligible_metadata(self):
        for changes in ({"id": None}, {"extractor_key": None}, {"entries": []},
                        {"_type": "playlist"}, {"is_live": True}, {"live_status": "post_live"},
                        {"has_drm": True}, {"availability": "needs_auth"}, {"availability": "private"}):
            self.assertIsNone(candidate_from_info(dict(INFO, **changes), URL))
        self.assertIsNone(candidate_from_info(None, URL))

    def test_confirmation_truthfully_reports_long_processing_gate(self):
        text = render_choice(candidate_from_info(INFO, URL), confirming=True)
        self.assertIn("لن يبدأ التفريغ الآن", text)


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.choices = VideoChoices(clock=lambda: self.now)
        self.owner = (1, 2)
        self.item = candidate_from_info(INFO, URL)

    def offer(self, confirming=False):
        return self.choices.offer(self.owner, URL, self.item, confirming)

    def test_cross_chat_cross_user_and_duplicate(self):
        token = self.offer()
        self.assertRegex(token, r"^[0-9a-f]{24}$")
        self.assertIsNone(self.choices.consume((3, 2), token, "select"))
        self.assertIsNone(self.choices.consume((1, 3), token, "select"))
        self.assertIsNone(self.choices.consume(self.owner, token, "confirm"))
        self.assertEqual(self.choices.consume(self.owner, token, "select").candidate, self.item)
        self.assertIsNone(self.choices.consume(self.owner, token, "select"))

    def test_expiry_replacement_and_cancellation(self):
        first = self.offer()
        second = self.offer()
        self.assertIsNone(self.choices.consume(self.owner, first, "select"))
        self.now = TTL
        self.assertIsNone(self.choices.consume(self.owner, second, "select"))
        token = self.offer()
        self.assertIsNotNone(self.choices.consume(self.owner, token, "cancel"))
        self.assertIsNone(self.choices.consume(self.owner, token, "refresh"))

    def test_confirmation_needs_a_separate_token(self):
        first = self.offer()
        self.assertIsNotNone(self.choices.consume(self.owner, first, "select"))
        confirm = self.offer(confirming=True)
        self.assertNotEqual(first, confirm)
        self.assertIsNone(self.choices.consume(self.owner, confirm, "select"))
        self.assertIsNotNone(self.choices.consume(self.owner, confirm, "confirm"))
        self.assertIsNone(self.choices.consume(self.owner, confirm, "confirm"))

    def test_bounded_pending_and_private_chat(self):
        for i in range(MAX_PENDING):
            self.assertIsNotNone(self.choices.offer((i, i), URL, self.item))
        self.assertIsNone(self.choices.offer((100, 100), URL, self.item))
        self.now = TTL
        self.assertIsNotNone(self.offer())
        chat = SimpleNamespace(id=1, type="private")
        user = SimpleNamespace(id=2)
        self.assertEqual(callback_owner(SimpleNamespace(effective_chat=chat, effective_user=user)), self.owner)
        chat.type = "group"
        self.assertIsNone(callback_owner(SimpleNamespace(effective_chat=chat, effective_user=user)))

    def test_new_runtime_file_in_reviewed_manifests(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(MANAGED.count("video_selection.py"), 1)
        self.assertEqual(FINGERPRINT_FILES.count("video_selection.py"), 1)
        self.assertFalse(set(PRIVATE) & set(MANAGED))


if __name__ == "__main__":
    unittest.main()
