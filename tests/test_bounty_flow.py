"""Отбор настоящих баунти и очередь агента: python -m unittest discover tests"""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import main
from agent import prompts
from agent.__main__ import App
from agent.gemini import GeminiError
from agent.state import AWAITING_POST, DRAFTING, DROPPED, POSTED, Task

NOW = datetime.now(timezone.utc)


def stamp(**ago):
    return (NOW - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def signal(title, association="NONE", labels=(), bots=(), body=""):
    return main.has_bounty_signal(main.Candidate(
        key="K", number=1, title=title, body=body, url="u", repo="o/r", author="a", labels=list(labels),
        comments_count=0, created_at=NOW, association=association, bot_comments=list(bots)))


class RealOffer(unittest.TestCase):
    def test_strangers_asking_for_money(self):
        # Заголовки настоящих issues из очереди за декабрь 2026.
        for title in ("[BOUNTY][Docs] Traditional Chinese (zh-TW) quickstart vertical — US$150 proposal",
                      "[BOUNTY CLAIM] Fix stale key cache in CryptoService.initialize ($50)",
                      "Global non-interference travel option [$300 Bounty]"):
            self.assertFalse(signal(title), title)
        self.assertFalse(signal("Add docs for $100", body="pay me via algora or opire"))
        self.assertFalse(signal("[Bounty Proposal] README — $50", labels=["bounty"]))
        self.assertFalse(signal("Would you open a $50 bounty for V100?", labels=["bounty"]))

    def test_offers(self):
        self.assertTrue(signal("[Bounty $750] Fix sharded softmax", "CONTRIBUTOR", ["bounty"]))
        self.assertTrue(signal("[Bounty $200] Add request timeout", labels=["bounty"]))
        self.assertTrue(signal("Fix crash, $100 bounty", "OWNER"))
        self.assertTrue(signal("Fix crash", bots=["## 💎 $500 bounty\n/claim #1 on algora.io"]))

    def test_role_comes_from_search(self):
        item = {"node_id": "K", "number": 1, "html_url": "u", "created_at": stamp(hours=1),
                "repository_url": "https://api.github.com/repos/o/r", "author_association": "OWNER"}
        self.assertEqual(main.Candidate.from_search_item(item).association, "OWNER")


def issue(**over):
    return {"repo": "o/r", "number": 1, "title": "t", "body": "", "url": "u", "state": "OPEN", "author": "boss",
            "assignees": [], "labels": [], "open_prs": [], "comments": [], **over}


def make_app(tasks=(), entries=None, live=None, draft="i'd add a bounds check in `next()`"):
    app = App.__new__(App)
    app.cfg = SimpleNamespace(auto_mode=True, scan_repo="o/scan", auto_max_offers_per_day=3, auto_max_active=5,
                              github_user="me", style_file=mock.Mock(read_text=lambda **_: ""), clean_workdirs=False)
    store = {t.key: t for t in tasks}
    app.store = mock.Mock(stats={}, auto_cursor=stamp(days=30), get=store.get,
                          put=lambda t: store.__setitem__(t.key, t),
                          by_stage=lambda *s: [t for t in store.values() if t.stage in s])
    app.gh = mock.Mock()
    app.gh.seen_entries.return_value = entries or {}
    app.gh.issue.side_effect = lambda key: live or issue()
    app.gh.ai_policy.return_value = ""
    app.gh.approved_applications.return_value = []
    app.gh.post_comment.return_value = {"id": 1, "url": "c"}
    app.gemini = mock.Mock(last_author="")
    if isinstance(draft, Exception):
        app.gemini.text.side_effect = draft
    else:
        app.gemini.text.return_value = draft
    app.bot = mock.Mock()
    return app, store


def task(key, stage, **kw):
    return Task(key=key, repo="o/r", number=1, title="t", url="u", stage=stage, **kw)


class Queue(unittest.TestCase):
    OFFER = {"N": {"at": stamp(hours=1), "status": "offer"}}

    def test_december_deadlock(self):
        # Состояние агента на 01.01.2027: 3 молчащих отклика + 2 сорванных черновика = 5 мест из 5.
        app, store = make_app([task(f"P{i}", POSTED, posted_at=stamp(days=8)) for i in range(3)]
                              + [task(f"D{i}", DRAFTING) for i in range(2)], self.OFFER)
        self.assertEqual(app.auto_pick(NOW), 1)
        self.assertEqual(store["N"].stage, POSTED)

    def test_limit_still_works(self):
        app, _ = make_app([task(f"P{i}", POSTED, posted_at=stamp(hours=5)) for i in range(5)], self.OFFER)
        self.assertEqual(app.auto_pick(NOW), 0)

    def test_old_backlog_ignored(self):
        app, _ = make_app(entries={"A": {"at": stamp(hours=1), "status": "queued"},
                                   "B": {"at": stamp(days=3), "status": "offer"}})
        self.assertEqual(app.auto_pick(NOW), 0)
        app.gh.post_comment.assert_not_called()

    def test_taken_issue_skipped(self):
        for over in ({"open_prs": ["pr"]}, {"assignees": ["x"]}, {"state": "CLOSED"},
                     {"comments": [{"login": "x", "body": "Claiming US$50", "association": "NONE"}]}):
            app, _ = make_app(entries=self.OFFER, live=issue(**over))
            self.assertEqual(app.auto_pick(NOW), 0, over)

    def test_skip_is_not_posted(self):
        app, store = make_app(entries=self.OFFER, draft="SKIP")
        app.auto_pick(NOW)
        self.assertEqual(store["N"].stage, DROPPED)
        app.gh.post_comment.assert_not_called()

    def test_failed_draft_retried_then_dropped(self):
        app, store = make_app([task("D", DRAFTING, updated_at=stamp(hours=2))])
        app.retry_drafts(NOW)
        self.assertEqual(store["D"].stage, POSTED)

        app, store = make_app([task("D", DRAFTING, updated_at=stamp(hours=2), draft_failures=2)],
                              draft=GeminiError("x"))
        app.retry_drafts(NOW)
        self.assertEqual(store["D"].stage, DROPPED)

    def test_stuck_post_is_not_repeated(self):
        app, store = make_app([task("A", AWAITING_POST, draft="x", updated_at=stamp(hours=2))])
        app.retry_drafts(NOW)
        self.assertEqual(store["A"].stage, DROPPED)
        app.gh.post_comment.assert_not_called()


class Prompt(unittest.TestCase):
    def test_no_invented_hardware(self):
        self.assertIn("never claim hardware", prompts.comment_system(""))


if __name__ == "__main__":
    unittest.main()
