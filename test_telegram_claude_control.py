"""Tests for telegram-claude-control.py: reply splitting, agent card, agent inbox, dispatch and
access control, job reconciliation at startup, and the polling loop."""
import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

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


    def test_reply_past_max_parts_sends_preview_and_file(self):
        sent, files = [], []
        text = "y\n" * 100000
        with mock.patch.object(controller, "api", lambda method, payload=None: sent.append(payload)), \
             mock.patch.object(controller, "api_with_file",
                               lambda method, payload, field, name, content: files.append((method, payload, name, content))):
            controller.reply(1, text, thread_id=7, buttons=[("ok", "/ok")])
        self.assertEqual(len(sent), 1)
        self.assertLessEqual(len(sent[0]["text"]), self.LIMIT)
        self.assertIn("full reply in reply.txt", sent[0]["text"])
        self.assertNotIn("reply_markup", sent[0])
        [(method, payload, name, content)] = files
        self.assertEqual((method, name, content), ("sendDocument", "reply.txt", text.strip().encode()))
        self.assertEqual(payload["message_thread_id"], 7)
        self.assertIn("reply_markup", payload)

    def test_failed_upload_says_what_is_missing(self):
        sent = []

        def fail(*args):
            raise RuntimeError("Request Entity Too Large")
        with mock.patch.object(controller, "api", lambda method, payload=None: sent.append(payload)), \
             mock.patch.object(controller, "api_with_file", fail):
            controller.reply(1, "y\n" * 100000, buttons=[("ok", "/ok")])
        self.assertEqual(len(sent), 2)
        self.assertIn("upload failed (Request Entity Too Large)", sent[1]["text"])
        self.assertIn("reply_markup", sent[1])

    def test_multipart_body(self):
        api_client = controller.TelegramApi()
        with mock.patch.object(api_client, "_post", lambda method, data, ctype: (data, ctype)):
            data, ctype = api_client.call_with_file("sendDocument", {"chat_id": 1}, "document", "reply.txt", "é".encode())
        boundary = ctype.split("boundary=")[1]
        self.assertTrue(ctype.startswith("multipart/form-data"))
        self.assertIn(b'name="chat_id"\r\n\r\n1\r\n', data)
        self.assertIn(b'filename="reply.txt"', data)
        self.assertIn("é".encode() + b"\r\n--" + boundary.encode() + b"--", data)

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


OWNER = 5196806573
STRANGER = 777


def message(text, chat=OWNER, kind="private", **extra):
    return {"chat": {"id": chat, "type": kind}, "message_id": 1, "text": text, **extra}


class DispatchTests(unittest.TestCase):
    """handle(): pairing, the chat gate, and which handler a message reaches. Every handler
    with a side effect is replaced by a recorder, so nothing reaches Telegram, tmux or claude."""

    def setUp(self):
        self.calls = []
        record = lambda name: (lambda *a, **k: self.calls.append((name, *a)))  # noqa: E731
        for name in ("reply", "start_ask", "start_sh", "start_task", "restart_controller"):
            patcher = mock.patch.object(controller, name, record(name))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(controller.BOT_IDENTITY, username="ops_bot", id=42, first_name="Claude")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(controller, "ADDRESS_NAME", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def names(self):
        return [c[0] for c in self.calls]

    def test_unpaired_bot_pairs_only_with_the_right_code(self):
        state = {}
        controller.handle(message("/pair wrong"), state)
        controller.handle(message("hello"), state)
        self.assertNotIn("chat_id", state)
        self.assertEqual(self.names(), ["reply", "reply"])
        self.assertTrue(all("needs pairing" in c[2] for c in self.calls))
        controller.handle(message("/pair y"), state)  # PAIR_CODE=y in the test config
        self.assertEqual(state["chat_id"], OWNER)
        self.assertIn("Paired", self.calls[-1][2])

    def test_a_paired_bot_ignores_every_other_chat_silently(self):
        state = {"chat_id": OWNER}
        for text in ("hello", "/sh id", "x id", "/pair y", "/restart"):
            controller.handle(message(text, chat=STRANGER), state)
        controller.handle_callback({"id": "q", "data": "/sh id", "message": {"chat": {"id": STRANGER}}}, state)
        self.assertEqual(self.calls, [])
        self.assertEqual(state["chat_id"], OWNER)  # a second /pair cannot steal the bot

    def test_owner_private_text_is_a_prompt_and_shortcuts_expand(self):
        state = {"chat_id": OWNER}
        controller.handle(message("so what now"), state)  # starts with a shortcut letter, still a prompt
        controller.handle(message("x ls -la"), state)
        controller.handle(message("t refactor it"), state)
        self.assertEqual(self.calls, [("start_ask", OWNER, 1, None, "so what now"),
                                      ("start_sh", OWNER, 1, None, "ls -la"),
                                      ("start_task", OWNER, 1, None, "refactor it")])

    def test_expand_shortcut(self):
        for typed, expected in (("s", "/status"), ("t", "/tasks"), ("t do it", "/task do it"),
                                ("x", "x"), ("xy z", "xy z"), ("/sh ls", "/sh ls")):
            self.assertEqual(controller.expand_shortcut(typed), expected, typed)

    def test_restart_flushes_the_offset_before_the_service_is_killed(self):
        state = {"chat_id": OWNER, "offset": 99}
        seen = []
        with mock.patch.object(controller, "restart_controller",
                               lambda: seen.append(controller.read_state()["offset"])):
            controller.handle(message("/restart"), state)
        self.assertEqual(seen, [99])  # else the /restart update is replayed on every boot

    def test_group_text_runs_only_when_addressed(self):
        state = {"chat_id": OWNER}
        group = lambda text, **extra: message(text, kind="supergroup", **extra)  # noqa: E731
        for text in ("ask claude about it later", "lunch?"):
            controller.handle(group(text), state)
        self.assertEqual(self.calls, [])
        controller.handle(group("hey Claude -- status?"), state)
        controller.handle(group("ping @Ops_Bot please"), state)
        controller.handle(group("and this", reply_to_message={"from": {"id": 42}}), state)
        controller.handle(group("/status"), state)  # a /command is always for the bot
        self.assertEqual([c[-1] for c in self.calls[:3]], ["status?", "ping  please", "and this"])
        self.assertEqual(self.names()[3], "reply")

    def test_group_chatter_that_looks_like_a_shortcut_runs_nothing(self):
        for text in ("x ls", "c you later", "t is fine", "s"):
            controller.handle(message(text, kind="supergroup"), {"chat_id": OWNER})
        self.assertEqual(self.calls, [])

    def test_an_addressed_group_shortcut_still_expands(self):
        controller.handle(message("Claude, x uptime", kind="supergroup"), {"chat_id": OWNER})
        controller.handle(message("@ops_bot t refactor", kind="supergroup"), {"chat_id": OWNER})
        self.assertEqual(self.calls, [("start_sh", OWNER, 1, None, "uptime"),
                                      ("start_task", OWNER, 1, None, "refactor")])

    def test_empty_address_name_answers_every_group_message(self):
        with mock.patch.object(controller, "ADDRESS_NAME", ""):
            self.assertEqual(controller.addressed(message("lunch?"), "lunch?"), (True, "lunch?"))


class ReconcileJobsTests(unittest.TestCase):
    """reconcile_jobs(): at startup every job still marked running is re-adopted, closed or flagged lost."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.jobs = controller.JobStore(f"{self.dir.name}/jobs.db")
        patcher = mock.patch.object(controller, "JOBS", self.jobs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_running_job_never_asks_claude(self):
        with mock.patch.object(controller, "agents_state", side_effect=AssertionError("called")):
            self.assertEqual(controller.reconcile_jobs(), [])

    def test_each_agent_state_settles_its_job(self):
        for job, agent in (("liv", "a1"), ("blk", "a2"), ("don", "a3"), ("fai", "a4"), ("gon", "a5")):
            self.jobs.start(job, OWNER, None if job != "don" else 9, f"prompt {job}", agent)
        agents = {"a1": {"state": "working"}, "a2": {"state": "blocked"}, "a3": {"state": "done"},
                  "a4": {"state": "failed"}}  # a5 unknown to claude
        with mock.patch.object(controller, "agents_state", return_value=agents):
            messages = controller.reconcile_jobs()
        status = {job: self.jobs.get(job)[4] for job in ("liv", "blk", "don", "fai", "gon")}
        self.assertEqual(status, {"liv": "running", "blk": "running", "don": "completed",
                                  "fai": "failed", "gon": "interrupted"})
        self.assertEqual([(c, t) for c, t, _ in messages], [("5196806573", 9), ("5196806573", None),
                                                           ("5196806573", None)])
        self.assertIn("don done while the controller was restarting", messages[0][2])
        self.assertIn("gon was lost", messages[2][2])


class MainLoopTests(unittest.TestCase):
    """main()'s polling loop: the offset it persists decides which updates are replayed after a crash."""

    def test_a_crashing_update_is_skipped_and_the_rest_still_run(self):
        controller.write_state({"chat_id": OWNER, "offset": 0})
        batches = [[{"update_id": 1, "message": {"n": 1}}, {"update_id": 2, "message": {"n": 2}}],
                   [{"update_id": 2, "message": {"n": 2}}]]
        offsets, handled = [], []

        def api(method, payload=None):
            if method != "getUpdates":
                return {}
            offsets.append(payload["offset"])
            if not batches:
                raise KeyboardInterrupt
            return batches.pop(0)

        def handle(msg, state):
            handled.append(msg["n"])
            if msg["n"] == 1:
                raise RuntimeError("boom")

        quiet = {name: mock.DEFAULT for name in ("register_bot_commands", "write_hook_settings",
                                                 "start_hook_server", "write_agent_card")}
        with mock.patch.multiple(controller, api=api, handle=handle, reconcile_jobs=lambda: [], **quiet), \
                mock.patch.object(controller.time, "sleep"), mock.patch("sys.stderr"):
            controller.main()
        self.assertEqual(handled, [1, 2])
        self.assertEqual(offsets, [0, 2, 3])
        self.assertEqual(controller.read_state()["offset"], 3)


if __name__ == "__main__":
    unittest.main()
