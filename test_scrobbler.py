import unittest
from unittest.mock import Mock, patch

import scrobbler as s


def item(name):
    return {"videoId": name, "title": name, "artists": [{"name": "Artist"}]}


class ScrobblerTests(unittest.TestCase):
    def setUp(self):
        with patch.object(s, "DB_PATH", ":memory:"):
            self.db = s.init_db()
        self.addCleanup(self.db.close)
        self.old = [item("a"), item("b")]
        s.enqueue_history(self.db, self.old)

    def pending(self):
        return self.db.execute("SELECT title FROM pending ORDER BY id").fetchall()

    def test_start_and_unrelated_history_only_set_anchor(self):
        self.assertEqual(self.pending(), [])
        s.enqueue_history(self.db, [item("c"), item("d")])
        self.assertEqual(self.pending(), [])
        self.assertEqual(s.load_history_anchor(self.db), ["c", "d"])

    def test_atomic_cursor(self):
        with patch.object(s, "save_history_anchor", side_effect=ValueError):
            with self.assertRaises(ValueError):
                s.enqueue_history(self.db, [item("c")] + self.old)
        self.assertEqual(self.pending(), [])
        self.assertEqual(s.load_history_anchor(self.db), ["a", "b"])

    @patch.object(s, "submit_scrobble")
    def test_retry_only_failed_plays(self, send):
        history = [item("d"), item("c")] + self.old
        s.enqueue_history(self.db, history)
        send.side_effect = [None, RuntimeError(), None]
        with self.assertRaises(RuntimeError):
            s.flush_pending(self.db, Mock())
        s.enqueue_history(self.db, history)
        self.assertEqual(self.pending(), [("d",)])
        s.flush_pending(self.db, Mock())
        self.assertEqual(self.pending(), [])
        self.assertEqual([c.args[1] for c in send.call_args_list], ["c", "d", "d"])

    @patch.dict(s.os.environ, LASTFM_API_KEY="key", LASTFM_API_SECRET="secret",
                LASTFM_SESSION_KEY="session")
    @patch.object(s.httpx, "post")
    def test_optional_album(self, post):
        post.return_value.json.return_value = {"scrobbles": {"@attr": {"accepted": 1}}}
        s.submit_scrobble("artist", "title", 1, "N/a")
        self.assertNotIn("album", post.call_args.kwargs["data"])
        s.submit_scrobble("artist", "title", 1, "Album")
        self.assertEqual(post.call_args.kwargs["data"]["album"], "Album")

    @patch.dict(s.os.environ, LASTFM_API_KEY="key", LASTFM_API_SECRET="secret",
                LASTFM_SESSION_KEY="session")
    @patch.object(s.httpx, "post")
    def test_submission_status(self, post):
        post.return_value.json.side_effect = [
            {"error": 9},
            {"scrobbles": {"@attr": {"accepted": 0},
                           "scrobble": {"ignoredMessage": {"code": "3"}}}},
            {"scrobbles": {"@attr": {"accepted": "1"}}},
        ]
        with self.assertRaisesRegex(RuntimeError, "error 9"):
            s.submit_scrobble("a", "b", 1)
        with self.assertRaisesRegex(s.IgnoredScrobble, "code 3"):
            s.submit_scrobble("a", "b", 1)
        s.submit_scrobble("a", "b", 1)
        self.assertEqual(post.call_args.kwargs["data"]["method"], "track.scrobble")
