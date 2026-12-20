"""python -m unittest discover tests"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent import superteam_agent as st
from agent.superteam_agent import SuperteamAgentError

DETAIL = {
    "id": "L1", "slug": "build-bot", "title": "Build a Telegram bot", "type": "project",
    "compensationType": "range", "minRewardAsk": 100, "maxRewardAsk": 300, "token": "USDC",
    "eligibility": [{"question": "Github?", "isLink": True}, {"question": "Anything else?", "optional": True}],
    "skills": [{"skills": "Backend", "subskills": ["Python"]}],
}


class BuildSubmission(unittest.TestCase):
    def test_full(self):
        body, reason = st.build_submission(DETAIL, "i'll build it in python", ["https://github.com/x", ""], "t.me/me")
        self.assertEqual(reason, "")
        self.assertEqual(body["listingId"], "L1")
        self.assertEqual(body["ask"], 200.0)
        self.assertEqual(body["eligibilityAnswers"][0], {"question": "Github?", "answer": "https://github.com/x"})

    def test_blocks(self):
        cases = [
            ("pitch with [link to portfolio]", ["https://github.com/x", ""]),
            ("ok", ["not a link", ""]),
            ("ok", ["", ""]),
            ("ok", ["https://github.com/x"]),
            ("", ["https://github.com/x", ""]),
        ]
        for pitch, answers in cases:
            body, reason = st.build_submission(DETAIL, pitch, answers, "t.me/me")
            self.assertIsNone(body, (pitch, answers))
            self.assertTrue(reason)

    def test_price(self):
        self.assertIsNone(st.pick_ask({"compensationType": "fixed"}))
        with self.assertRaises(ValueError):
            st.pick_ask({"compensationType": "variable"})


class FakeApi:
    def __init__(self, submit_error=None):
        self.submitted = []
        self.submit_error = submit_error

    def live_projects(self):
        return [{"id": "L1", "slug": "build-bot", "title": "Build a Telegram bot", "skills": []}]

    def details(self, slug):
        return DETAIL

    def submit(self, body):
        if self.submit_error:
            raise self.submit_error
        self.submitted.append(body)
        return {"id": "S1"}


def make_app(api, pitch="i'll build it", answers=("https://github.com/x", "")):
    from agent.__main__ import App
    app = App.__new__(App)
    app.cfg = SimpleNamespace(superteam_max_per_day=2, superteam_telegram="t.me/me", style_file=Path("x"), gig_profile_file=Path("x"))
    app.superteam = api
    app.gemini = mock.Mock()
    app.gemini.json.return_value = {"pitch": pitch, "answers": list(answers)}
    app.bot = mock.Mock()
    tasks = {}
    app.store = mock.Mock(stats={}, get=tasks.get, put=lambda t: tasks.__setitem__(t.key, t))
    app._count_text = lambda: None
    return app, tasks


class AutoLoop(unittest.TestCase):
    def test_sends_once(self):
        api = FakeApi()
        app, tasks = make_app(api)
        self.assertEqual(app.superteam_auto(), 1)
        self.assertEqual(app.superteam_auto(), 0)  # уже отправлено — повторно не шлём
        self.assertEqual(len(api.submitted), 1)
        self.assertTrue(tasks["st:L1"].posted_at)

    def test_placeholder_not_sent(self):
        api = FakeApi()
        app, tasks = make_app(api, pitch="see [portfolio link]")
        self.assertEqual(app.superteam_auto(), 0)
        self.assertEqual(api.submitted, [])
        self.assertIn("st:L1", tasks)  # отказ запомнен, Gemini второй раз не дёргаем
        self.assertIn("не отправил", app.bot.send.call_args[0][0])

    def test_rate_limit_retries_later(self):
        app, tasks = make_app(FakeApi(SuperteamAgentError("429", 429)))
        self.assertEqual(app.superteam_auto(), 0)
        self.assertNotIn("st:L1", tasks)

    def test_disabled_without_key(self):
        app, _ = make_app(None)
        self.assertEqual(app.superteam_auto(), 0)


if __name__ == "__main__":
    unittest.main()
