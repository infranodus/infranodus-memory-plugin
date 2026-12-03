"""Tests for hooks/chats.py: the digests of a project's chats and the check
of the statements written from them (stdlib unittest, no network).

    python3 -m unittest discover -s tests
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "hooks", "memory.py")
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import chats  # noqa: E402
import memory  # noqa: E402

LINK = "https://claude.ai/code/session_01ABC"


def user(text, **extra):
    return dict({"type": "user", "timestamp": "2026-11-03T10:00:00.000Z",
                 "message": {"role": "user", "content": text}}, **extra)


def agent(text, stamp="2026-11-03T10:05:00.000Z"):
    return {"type": "assistant", "timestamp": stamp,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


class ChatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=os.path.expanduser("~"), prefix=".imtest-")
        self.home = os.path.join(self.tmp, "state")
        self.repo = os.path.join(self.tmp, "work", "demo")
        os.makedirs(os.path.join(self.repo, ".git"))
        self.env = dict(os.environ, INFRANODUS_HOME=self.home,
                        INFRANODUS_TRANSCRIPTS=os.path.join(self.tmp, "projects"),
                        CODEX_HOME=os.path.join(self.tmp, "codex-home"))
        os.environ["INFRANODUS_TRANSCRIPTS"] = self.env["INFRANODUS_TRANSCRIPTS"]
        self.folder = memory.transcripts_dir(self.repo)
        os.makedirs(self.folder)
        self.run_dir = chats.chats_dir(self.home, "demo")

    def tearDown(self):
        os.environ.pop("INFRANODUS_TRANSCRIPTS", None)
        subprocess.run(["rm", "-rf", self.tmp])

    def transcript(self, session, records):
        path = os.path.join(self.folder, session + ".jsonl")
        with open(path, "w") as f:
            for record in records:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
        return path

    def chat(self, session="s1", prompt="Why does the coupon not apply at checkout?"):
        return self.transcript(session, [
            user(prompt),
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "TOOL OUTPUT"}]}},
            agent("The coupon is tied to the annual plan."),
            {"type": "ai-title", "aiTitle": "Coupon at checkout"},
            {"type": "bridge-session", "bridgeSessionId": "cse_01ABC"},
        ])

    def command(self, *args):
        result = subprocess.run([sys.executable, SCRIPT, "chats", *args], capture_output=True, text=True,
                                env=self.env, cwd=self.repo, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def digests(self):
        with open(os.path.join(self.run_dir, "digests.json")) as f:
            return json.load(f)["chats"]

    def write(self, statements, skipped=()):
        with open(os.path.join(self.run_dir, "statements.json"), "w") as f:
            json.dump({"statements": statements, "skipped": list(skipped)}, f)

    def statement(self, session="s1", text=None, tags=("billing",)):
        text = text or "Coupon at checkout. The [[coupons]] apply to the annual [[subscriptions]] only. Chat from 2026-11-03: " + LINK
        return {"sessions": [session], "statement": text, "tags": list(tags)}

    def test_a_digest_has_the_title_the_link_and_what_was_said_without_tool_output(self):
        self.chat()
        out = self.command()
        self.assertIn("Chats graph: chats-demo", out)
        self.assertIn("1 new, 0 continued", out)
        (entry,) = self.digests()
        self.assertEqual((entry["title"], entry["wayBack"], entry["status"]), ("Coupon at checkout", LINK, "new"))
        self.assertEqual((entry["started"], entry["ended"]), ("2026-11-03T10:00:00.000Z", "2026-11-03T10:05:00.000Z"))
        self.assertIn("USER: Why does the coupon", entry["body"])
        self.assertIn("AGENT: The coupon is tied", entry["body"])
        self.assertNotIn("TOOL OUTPUT", entry["body"])

    def test_without_a_web_session_the_way_back_is_the_resume_command(self):
        self.transcript("s2", [user("How do I run the tests?"), agent("npm test")])
        self.command()
        self.assertEqual(self.digests()[0]["wayBack"], "claude --resume s2")

    def test_summaries_meta_lines_and_harness_text_are_not_prompts(self):
        self.transcript("s3", [
            user("This session is being continued…", isCompactSummary=True),
            user("<command-name>/clear</command-name>"),
            user("injected", isMeta=True),
        ])
        self.assertIn("Without any prompt, left out: 1", self.command())
        self.assertEqual(self.digests(), [])

    def test_a_chat_of_slash_commands_is_trivial_and_secrets_are_redacted(self):
        self.transcript("s4", [user("/status"), agent("on")])
        self.transcript("s5", [user("use the key sk-" + "a" * 30 + " for the call"), agent("ok")])
        self.command()
        by_id = {d["session"]: d for d in self.digests()}
        self.assertTrue(by_id["s4"]["trivial"])
        self.assertFalse(by_id["s5"]["trivial"])
        self.assertNotIn("sk-aaaa", by_id["s5"]["body"])

    def test_a_long_chat_keeps_prompts_from_its_whole_length(self):
        self.transcript("s6", [r for i in range(200) for r in (user("prompt %03d " % i + "x" * 300), agent("answer"))])
        self.command()
        body = self.digests()[0]["body"]
        self.assertLessEqual(len(body), chats.DIGEST_CHARS + 100)
        for marker in ("prompt 000", "prompt 199"):
            self.assertIn(marker, body)
        self.assertTrue(any("prompt %03d" % i in body for i in range(80, 120)), "the middle is sampled too")

    def test_codex_rollouts_of_this_folder_are_chats_too(self):
        folder = os.path.join(self.env["CODEX_HOME"], "sessions", "2026", "11", "03")
        os.makedirs(folder)
        for name, cwd in (("rollout-a.jsonl", self.repo), ("rollout-b.jsonl", "/elsewhere")):
            with open(os.path.join(folder, name), "w") as f:
                f.write(json.dumps({"timestamp": "2026-11-03T09:00:00Z", "type": "session_meta",
                                    "payload": {"id": name[8:9], "cwd": cwd}}) + "\n")
                f.write(json.dumps({"timestamp": "2026-11-03T09:01:00Z", "type": "response_item",
                                    "payload": {"type": "message", "role": "user",
                                                "content": [{"type": "input_text", "text": "Fix the parser"}]}}) + "\n")
        self.command()
        (entry,) = self.digests()
        self.assertEqual((entry["session"], entry["client"], entry["wayBack"]), ("a", "codex", "Codex session a"))

    def test_check_refuses_what_the_api_would_split_or_what_is_incomplete(self):
        self.chat()
        self.chat("s7", "Second chat")
        self.command()
        self.write([self.statement(text="Too long. [[a]] [[b]] " + "x" * 1000 + " " + LINK)])
        out = self.command("check")
        self.assertIn("Not ready", out)
        self.assertIn("the limit is 1000", out)
        self.assertIn("Not in any statement and not under \"skipped\": s7", out)
        self.write([self.statement(text="Two\nlines [[a]] [[b]] " + LINK, tags=())], skipped=["s7"])
        out = self.command("check")
        self.assertIn("has a line break", out)
        self.assertIn("needs one or two tags", out)
        self.assertIn("Nothing recorded", self.command("done"))
        self.write([self.statement(tags=["t%d" % i for i in range(2)])] +
                   [self.statement("s7", tags=["u%d" % i, "v%d" % i]) for i in range(6)])
        self.assertIn("at most 12", self.command("check"))

    def test_done_records_the_run_and_the_next_one_covers_only_what_changed(self):
        path = self.chat()
        self.chat("s7", "/status")
        self.command()
        self.write([self.statement()], skipped=["s7"])
        self.assertIn("Ready to upload to chats-demo: 1 statements", self.command("check"))
        self.assertIn("now covers 1 chats", self.command("done"))
        out = self.command()
        self.assertIn("0 new, 0 continued", out)
        self.assertIn("unchanged: 2", out)
        self.assertIn("up to date", out)
        with open(path, "a") as f:
            f.write(json.dumps(user("And for the monthly plan?")) + "\n")
        out = self.command()
        self.assertIn("0 new, 1 continued", out)
        self.assertIn("Tags in use (1 of at most 12): billing", out)
        self.assertIn("coupons", out)
        (entry,) = self.digests()
        self.assertEqual(entry["status"], "continued")
        self.assertEqual(entry["previousStatement"], self.statement()["statement"])
        self.assertEqual(entry["previousTags"], ["billing"])

    def test_no_transcripts_says_only_this_chat_can_be_added(self):
        self.assertIn("no past chats to graph", self.command())

    def test_the_graph_name_fits_the_limit(self):
        self.assertEqual(chats.graph_name("InfraNodus App"), "chats-infranodus-app")
        self.assertLessEqual(len(chats.graph_name("a-very-long-project-name-that-goes-on-and-on")), 28)

    def test_the_command_is_wired_into_the_hook_and_has_a_skill(self):
        self.assertIn("chats", memory.COMMANDS)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "skills", "chats", "SKILL.md")))


if __name__ == "__main__":
    unittest.main()
