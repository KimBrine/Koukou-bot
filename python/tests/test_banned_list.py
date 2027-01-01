import tempfile
import time
import unittest

from koukou.bot import Bot
from koukou.commands import CommandRegistry
from koukou.config import Config
from koukou.memory import Memory
from koukou.messages import Timeline
from koukou.onebot import OneBotError
from koukou.plugins import PluginManager
from koukou.transport_policy import UNAVAILABLE_FEATURES, unsupported_request


FIXED_NOW = 1796980000.0


class BannedListTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(
            self.temp.name,
            environ={
                "BOT_DATA_DIR": self.temp.name,
                "WHITELIST_GROUPS": "200000002",
                "PRIVATE_WHITELIST": "200000011,200000099",
                "ADMIN_USERS": "200000011",
            },
        )
        self.memory = Memory(self.config.data_dir)
        self.plugins = PluginManager(self.temp.name, self.config)
        self.registry = CommandRegistry(self.config, self.plugins)
        self.timeline = Timeline()
        self.timeline.begin()
        self.output = []
        self.calls = []
        self.shut_list = []
        self.shut_error = None
        self.roles = {200000011: "member", 200000012: "owner", 200000013: "admin", 200000099: "member"}

        outer = self

        class Protocol:
            self_id = "200000010"
            timeline = outer.timeline

            async def send(self, key, text):
                outer.output.append((key, text))
                return {"message_id": len(outer.output)}

            async def api(self, action, params):
                outer.calls.append((action, params))
                if action == "get_group_member_info":
                    uid = params["user_id"]
                    return {"user_id": uid, "role": outer.roles.get(uid, "member"), "nickname": f"群友{uid}"}
                if action == "get_group_shut_list":
                    if outer.shut_error is not None:
                        raise outer.shut_error
                    return outer.shut_list
                return {}

        class FailModel:
            async def chat(self, *args, **kwargs):
                raise AssertionError("/shut_list must not call model")

        self.bot = Bot(self.config, Protocol(), self.memory, plugins=self.plugins, model=FailModel(), rand=lambda: 0)
        self.bot.commands = self.registry
        self.bot.banned_list.now = lambda: FIXED_NOW
        self.seq = 0

    async def asyncTearDown(self):
        self.temp.cleanup()

    def group_event(self, text="/shut_list", *, user_id=200000011, group_id=200000002, at=True):
        self.seq += 1
        message = [{"type": "text", "data": {"text": text}}]
        if at:
            message.insert(0, {"type": "at", "data": {"qq": self.bot.onebot.self_id}})
        event = {
            "post_type": "message",
            "message_type": "group",
            "group_id": group_id,
            "user_id": user_id,
            "message_id": self.seq,
            "message": message,
            "time": time.time(),
        }
        self.timeline.receive(event)
        return event

    def private_event(self, text="/shut_list", *, user_id=200000011):
        self.seq += 1
        event = {
            "post_type": "message",
            "message_type": "private",
            "user_id": user_id,
            "message_id": self.seq,
            "message": [{"type": "text", "data": {"text": text}}],
            "time": time.time(),
        }
        self.timeline.receive(event)
        return event

    async def test_empty_list_and_expired_entries_reply(self):
        self.shut_list = [
            {"user_id": 200000101, "nickname": "已到期", "shut_up_time": int(FIXED_NOW) - 5},
        ]
        await self.bot.handle(self.group_event())
        self.assertEqual(self.output, [("g200000002", "当前没有被禁言的成员。")])
        self.assertFalse(any(action == "set_group_ban" for action, _ in self.calls))

    async def test_three_members_sorted_descending_and_formatted(self):
        self.shut_list = [
            {"user_id": 200000101, "nickname": "甲同学", "shut_up_time": int(FIXED_NOW) + 44 * 60 + 5},
            {"user_id": 200000102, "nickname": "乙同学", "shut_up_time": int(FIXED_NOW) + (2 * 24 + 3) * 3600},
            {"user_id": 200000103, "nickname": "丙同学", "shut_up_time": int(FIXED_NOW) + (4 * 60 + 12) * 60},
        ]
        await self.bot.handle(self.group_event("/禁言名单"))
        self.assertEqual(len(self.output), 1)
        expected = "\n".join([
            "禁言名单（3 人）",
            "• 乙同学（200000102）剩余 2天3小时",
            "• 丙同学（200000103）剩余 4小时12分",
            "• 甲同学（200000101）剩余 45分",
        ])
        self.assertEqual(self.output[0], ("g200000002", expected))

    async def test_missing_nickname_falls_back_to_qq(self):
        self.shut_list = [
            {"user_id": 200000104, "nickname": "", "shut_up_time": int(FIXED_NOW) + 1800},
            {"user_id": 200000105, "nickname": None, "shut_up_time": int(FIXED_NOW) + 600},
        ]
        await self.bot.handle(self.group_event())
        expected = "\n".join([
            "禁言名单（2 人）",
            "• 200000104 剩余 30分",
            "• 200000105 剩余 10分",
        ])
        self.assertEqual(self.output, [("g200000002", expected)])

    async def test_api_exception_replies_explicit_error(self):
        self.shut_error = OneBotError("action not found", action="get_group_shut_list")
        await self.bot.handle(self.group_event())
        self.assertEqual(self.output[-1], ("g200000002", "当前协议端不支持查询禁言名单。"))

        self.shut_error = RuntimeError("connection lost")
        await self.bot.handle(self.group_event())
        self.assertEqual(self.output[-1], ("g200000002", "查询禁言名单失败：connection lost"))

    async def test_more_than_ten_members_splits_messages(self):
        self.shut_list = [
            {"user_id": 200000200 + i, "nickname": f"成员{i}", "shut_up_time": int(FIXED_NOW) + (20 - i) * 60}
            for i in range(12)
        ]
        await self.bot.handle(self.group_event())
        self.assertEqual(len(self.output), 2)
        self.assertTrue(self.output[0][1].startswith("禁言名单（12 人，第 1/2 页）\n"))
        self.assertEqual(self.output[0][1].count("\n• "), 10)
        self.assertTrue(self.output[1][1].startswith("禁言名单（12 人，第 2/2 页）\n"))
        self.assertEqual(self.output[1][1].count("\n• "), 2)

    async def test_private_chat_is_rejected_without_api_call(self):
        await self.bot.handle(self.private_event())
        self.assertEqual(self.output, [("p200000011", "请在群里使用本指令。")])
        self.assertEqual(self.calls, [])

    async def test_non_admin_is_rejected_without_calling_shut_list(self):
        await self.bot.handle(self.group_event(user_id=200000099))
        self.assertEqual(self.output, [("g200000002", "禁言名单仅管理员可查。")])
        self.assertEqual(
            self.calls,
            [("get_group_member_info", {"group_id": 200000002, "user_id": 200000099, "no_cache": True})],
        )
        self.assertFalse(any(action == "get_group_shut_list" for action, _ in self.calls))

    async def test_bot_admin_in_admin_users_can_query(self):
        self.shut_list = []
        await self.bot.handle(self.group_event(user_id=200000011))
        self.assertEqual(self.output, [("g200000002", "当前没有被禁言的成员。")])
        self.assertIn(("get_group_shut_list", {"group_id": 200000002}), self.calls)

    async def test_group_owner_and_group_admin_not_in_admin_users_can_query(self):
        self.shut_list = []
        for uid in (200000012, 200000013):
            self.output.clear()
            self.calls.clear()
            await self.bot.handle(self.group_event(user_id=uid))
            self.assertEqual(self.output, [("g200000002", "当前没有被禁言的成员。")])
            self.assertEqual(
                self.calls,
                [
                    ("get_group_member_info", {"group_id": 200000002, "user_id": uid, "no_cache": True}),
                    ("get_group_shut_list", {"group_id": 200000002}),
                ],
            )

    async def test_ignores_user_supplied_group_id_argument(self):
        self.shut_list = []
        await self.bot.handle(self.group_event("/shut_list 999999999", user_id=200000011, group_id=200000002))
        self.assertEqual(self.calls, [("get_group_shut_list", {"group_id": 200000002})])
        self.assertFalse(any(params.get("group_id") == 999999999 for _, params in self.calls))
        self.assertFalse(any(action == "set_group_ban" for action, _ in self.calls))

    async def test_console_can_disable_admin_only_and_official_channel_disables_feature(self):
        self.assertFalse(self.registry.get("banned-list").get("protected"))
        self.assertIsNone(self.registry.detect("/banned_list"))
        group_help = self.registry.help(self.group_event())
        self.assertIn("/shut_list（管理员）", group_help)
        self.assertIn("/禁言名单", group_help)
        self.assertNotIn("/shut_list", self.registry.help(self.private_event()))

        saved = self.registry.save_builtin({"id": "banned-list", "adminOnly": False})
        self.assertFalse(saved["adminOnly"])
        open_help = self.registry.help(self.group_event())
        self.assertIn("/shut_list", open_help)
        self.assertNotIn("/shut_list（管理员）", open_help)
        await self.bot.handle(self.group_event(user_id=200000099))
        self.assertEqual(self.output, [("g200000002", "当前没有被禁言的成员。")])
        self.assertEqual(self.calls, [("get_group_shut_list", {"group_id": 200000002})])

        self.assertIn("banned-list", UNAVAILABLE_FEATURES)
        self.assertTrue(unsupported_request("/shut_list"))
        official_config = Config(self.temp.name, environ={"QQ_TRANSPORT": "qq-official", "BOT_DATA_DIR": self.temp.name})
        official_registry = CommandRegistry(official_config, self.plugins)
        item = official_registry.get("banned-list")
        self.assertFalse(item["enabled"])
        self.assertFalse(item["available"])


if __name__ == "__main__":
    unittest.main()
