"""Tests for the agent-inbox consumer of telegram-claude-control.py."""
import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

TMP = tempfile.TemporaryDirectory()
CONFIG = pathlib.Path(TMP.name) / "env"
CONFIG.write_text("BOT_TOKEN=x\nPAIR_CODE=y\n")
os.environ.update(TELEGRAM_CLAUDE_CONFIG=str(CONFIG), TELEGRAM_CLAUDE_JOBS_DB=f"{TMP.name}/jobs.db",
                  TELEGRAM_CLAUDE_STATE=f"{TMP.name}/state.json")
MODULE_PATH = pathlib.Path(__file__).with_name("telegram-claude-control.py")
SPEC = importlib.util.spec_from_file_location("telegram_claude_control", MODULE_PATH)
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)
AGENT_INBOX = pathlib.Path(__file__).resolve().parent.parent / "agent-fleet" / "orchestrator" / "agent_inbox.py"


class SplitMessageTests(unittest.TestCase):
    LIMIT = controller.TELEGRAM_MAX_CHARS

    def test_short_text_is_one_unmarked_message(self):
        self.assertEqual(controller.split_message("  hello \n"), ["hello"])
        self.assertEqual(controller.split_message("a" * self.LIMIT), ["a" * self.LIMIT])

    def test_long_text_keeps_everything_in_marked_parts_within_the_limit(self):
        lines = [f"line {i} " + "x" * 50 for i in range(300)]
        text = "\n".join(lines)
        parts = controller.split_message(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p.strip()) <= self.LIMIT for p in parts))
        self.assertTrue(all(p.endswith(f"({i}/{len(parts)})") for i, p in enumerate(parts, 1)))
        body = "\n".join(p.rsplit("\n", 1)[0] for p in parts)
        self.assertEqual(body, text)  # split at line breaks: nothing lost, nothing cut mid-line

    def test_one_unbroken_line_is_cut_hard(self):
        parts = controller.split_message("a" * (self.LIMIT + 1))
        self.assertEqual(len(parts), 2)
        self.assertEqual(sum(len(p.rsplit("\n", 1)[0]) for p in parts), self.LIMIT + 1)

    def test_emoji_counts_as_one_character(self):
        self.assertEqual(controller.split_message("\U0001f600" * self.LIMIT), ["\U0001f600" * self.LIMIT])
        self.assertEqual(len(controller.split_message("\U0001f600" * (self.LIMIT + 1))), 2)

    def test_too_many_parts_says_how_much_is_left_out(self):
        parts = controller.split_message("a\n" * 100000, max_parts=3)
        self.assertEqual(len(parts), 3)
        self.assertIn("more characters not shown]", parts[-1])
        self.assertTrue(all(len(p) <= self.LIMIT for p in parts))

    def test_reply_sends_every_part_and_buttons_on_the_last(self):
        sent = []
        saved = controller.api
        controller.api = lambda method, payload=None: sent.append(payload)
        try:
            controller.reply(1, "x\n" * 5000, thread_id=7, buttons=[("ok", "/ok")])
        finally:
            controller.api = saved
        self.assertEqual(len(sent), 3)
        self.assertEqual([("reply_markup" in p) for p in sent], [False, False, True])
        self.assertTrue(all(p["message_thread_id"] == 7 for p in sent))


class AgentCardTests(unittest.TestCase):
    def test_card_defaults_and_inbox(self):
        card = controller.agent_card("ops_bot", host="h")
        self.assertEqual(card, {"name": "ops_bot", "telegram": "@ops_bot",
                                "responsibility": "Claude Code on h driven from Telegram (@ops_bot)"})
        self.assertEqual(controller.agent_card("ops_bot", "t", host="h", user="u")["inbox"], "u:t")

    def test_write_replaces_this_bots_dead_cards_and_keeps_other_bots_last_seen_card(self):
        with tempfile.TemporaryDirectory() as d:
            mine = pathlib.Path(d) / "999999999.json"  # a dead process: this bot's previous run
            mine.write_text(json.dumps({"name": "b"}))
            other = pathlib.Path(d) / "999999998.json"  # a dead process of another bot: its last-seen record
            other.write_text(json.dumps({"name": "c"}))
            alive = pathlib.Path(d) / f"{os.getppid()}.json"
            alive.write_text(json.dumps({"name": "b"}))
            path = controller.write_agent_card({"name": "b", "telegram": "@b"}, d, pid=os.getpid())
            self.assertEqual(json.loads(pathlib.Path(path).read_text()), {"name": "b", "telegram": "@b"})
            self.assertFalse(mine.exists())
            self.assertTrue(other.exists())
            self.assertTrue(alive.exists())

    def test_deploy_facts_name_the_unit_and_the_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            cgroup = pathlib.Path(d) / "cgroup"
            cgroup.write_text("0::/user.slice/user-1005.slice/user@1005.service/app.slice/telegram-claude-control.service\n")
            repo = pathlib.Path(d) / "repo"
            subprocess.run(["git", "init", "-q", "-b", "trunk", str(repo)], check=True)
            (repo / "bot.py").write_text("")
            facts = controller.deploy_facts(str(repo / "bot.py"), str(cgroup))
            self.assertEqual(facts, {"backend": "claude", "unit": "telegram-claude-control",
                                     "repo": str(repo.resolve()), "branch": "trunk"})
            (repo / "sub").mkdir()
            (repo / "sub" / "bot.py").write_text("")  # inside a bigger checkout (a host tracking / in git)
            self.assertEqual(controller.deploy_facts(str(repo / "sub" / "bot.py"), "/nonexistent")["repo_kind"], "system")
            self.assertEqual(controller.deploy_facts("/nonexistent/bot.py", "/nonexistent"), {"backend": "claude"})


@unittest.skipUnless(AGENT_INBOX.exists(), "agent-fleet's agent_inbox.py is not checked out beside this repo")
class AgentInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = os.environ.get("AGENT_INBOX_DIR")
        os.environ["AGENT_INBOX_DIR"] = self.tmp.name + "/inbox"
        self.addCleanup(lambda: os.environ.pop("AGENT_INBOX_DIR") if old is None else os.environ.update(AGENT_INBOX_DIR=old))
        self.inbox = controller.load_agent_inbox(str(AGENT_INBOX))
        self.sent, self.runs = [], []
        saved = (controller.INBOX, controller.INBOX_TOPIC, controller.reply, controller.CLAUDE.run)
        self.addCleanup(self._restore, saved)
        controller.INBOX, controller.INBOX_TOPIC = self.inbox, "claude_pellow"
        controller.reply = lambda chat_id, text, thread_id=None, **kw: self.sent.append((chat_id, text))

        def run(prompt, conversation_id=None, notify=None):
            self.runs.append((prompt, conversation_id))
            return "pong"
        controller.CLAUDE.run = run

    def _restore(self, saved):
        controller.INBOX, controller.INBOX_TOPIC, controller.reply, controller.CLAUDE.run = saved

    def test_message_runs_and_its_answer_goes_to_the_reply_topic(self):
        self.inbox.post("claude_pellow", "reply with the word pong", sender="crystal-clear", reply_to="crystal-clear")
        controller.take_inbox({"chat_id": 42})
        self.assertEqual(self.inbox.pending("claude_pellow"), [])
        ((prompt, conversation),) = self.runs
        self.assertIn("Message from agent crystal-clear (Unix user ", prompt)
        self.assertTrue(prompt.endswith("reply with the word pong"))
        self.assertEqual(conversation, "inbox:crystal-clear")  # not the operator's conversation
        self.assertEqual([chat for chat, _ in self.sent], [42, 42])
        self.assertIn("📬 Answer to crystal-clear:\npong", self.sent[1][1])
        (answer,) = [self.inbox.read(p) for p in self.inbox.pending("crystal-clear")]
        self.assertEqual((answer["text"], answer["sender"], answer["kind"]), ("pong", "claude_pellow", "peer"))

    def test_failure_is_answered_and_unpaired_is_silent(self):
        def boom(prompt, conversation_id=None, notify=None):
            raise RuntimeError("quota")
        controller.CLAUDE.run = boom
        self.inbox.post("claude_pellow", "x", sender="a", reply_to="a")
        controller.take_inbox({})
        self.assertEqual(self.sent, [])
        (answer,) = [self.inbox.read(p) for p in self.inbox.pending("a")]
        self.assertTrue(answer["text"].startswith("Request failed:"))

    def test_start_inbox_keeps_the_consumer_lock(self):
        import gc
        from unittest import mock

        with mock.patch.object(controller, "load_agent_inbox", return_value=self.inbox), \
             mock.patch.object(self.inbox, "open_topic", return_value=[]), \
             mock.patch.object(controller.threading, "Thread"):
            controller.start_inbox("claude_pellow", {})
        self.addCleanup(lambda: controller.INBOX_LOCK.release())
        gc.collect()
        self.assertIsNotNone(self.inbox.probe_consumer("claude_pellow"))  # still live


if __name__ == "__main__":
    unittest.main()
