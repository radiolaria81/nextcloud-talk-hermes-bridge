"""Each Talk user runs in the mapped Hermes profile, everybody else in HERMES_PROFILE."""
import unittest
from unittest import mock

from nextcloud_talk_hermes_bridge import bridge


def payload(actor_id):
    return {"type": "Create", "actor": {"id": actor_id, "name": "X", "type": "Person"},
            "object": {"id": "5", "type": "Note", "content": '{"message":"hallo","parameters":[]}'},
            "target": {"id": "room1"}}


class ProfileUsersTests(unittest.TestCase):
    def setUp(self):
        for name, value in {"PROFILE_USERS": {"anton": "anton", "m.p": "michel"}, "HERMES_PROFILE": "default",
                            "RESUME_SESSION": "sess", "APPROVAL_PROMPTS": False}.items():
            p = mock.patch.object(bridge, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_handle(self, actor_id):
        proc = mock.Mock(returncode=0, pid=1)
        proc.communicate.return_value = ("ok", "")
        with mock.patch.multiple(bridge, log=mock.DEFAULT, post=mock.DEFAULT, append_turn=mock.DEFAULT,
                                 acknowledge_received=mock.DEFAULT, build_context_packet=mock.DEFAULT,
                                 sync_local_memory_message=mock.DEFAULT, build_nextcloud_ai_context=mock.DEFAULT) as m, \
             mock.patch.dict(bridge.os.environ, {"TALK_MEMORY_NAMESPACE": "assistant"}), \
             mock.patch.object(bridge.subprocess, "Popen", return_value=proc) as popen:
            m["build_context_packet"].return_value = "ctx"
            m["build_nextcloud_ai_context"].return_value = ""
            bridge.handle(bridge.extract(payload(actor_id)))
        cmd, env = popen.call_args.args[0], popen.call_args.kwargs["env"]
        spaces = {c.kwargs["namespace"] for c in m["sync_local_memory_message"].call_args_list}
        spaces.add(m["build_context_packet"].call_args.kwargs["namespace"])
        return cmd, env, spaces

    def test_mapped_users(self):
        for actor, profile in (("users/anton", "anton"), ("users/m.p", "michel")):
            cmd, env, spaces = self.run_handle(actor)
            self.assertEqual(cmd[1:3], ["--profile", profile])
            self.assertEqual(spaces, {profile})
            self.assertNotIn("--resume", cmd)
            self.assertIn(f"Hermes profile: {profile}.", env["HERMES_EPHEMERAL_SYSTEM_PROMPT"])

    def test_others_stay_in_default(self):
        for actor in ("users/marco", "guests/anton"):
            cmd, _, spaces = self.run_handle(actor)
            self.assertEqual(cmd[1:3], ["--profile", "default"])
            self.assertEqual(spaces, {"assistant"})
            self.assertIn("--resume", cmd)

    def test_status(self):
        reply = bridge.handle_slash_command({"message": "/status", "token": "t", "actor_user_id": "anton"}, "anton")
        self.assertIn("Talk user: anton", reply)
        self.assertIn("Hermes profile: anton", reply)

    def test_parse(self):
        parse = bridge._parse_profile_users
        self.assertEqual(parse(" anton:anton, a@b.de:tinka ,"), {"anton": "anton", "a@b.de": "tinka"})
        self.assertEqual(parse(""), {})
        for bad in ("anton", "anton:", ":anton", "a:b c", "a:../x", "a:x,a:y"):
            with self.assertRaises(ValueError):
                parse(bad)
