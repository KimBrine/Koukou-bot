import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from koukou.commands import CommandRegistry
from koukou.plugins import PluginManager
from koukou.state import write_json
import test_native_bot as fixtures


class UnifiedCommandsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.BotTests.asyncSetUp(self)
        self.plugins = PluginManager(self.temp.name, self.config)
        self.plugins.create("hello", "打招呼")
        self.registry = CommandRegistry(self.config, self.plugins)
        self.bot.plugins, self.bot.commands = self.plugins, self.registry

    event = fixtures.BotTests.event

    async def asyncTearDown(self):
        await fixtures.BotTests.asyncTearDown(self)

    async def test_direct_slash_chinese_alias_fullwidth_and_legacy(self):
        await self.bot.handle(self.event('/hello "中文 参数"', id=11, private=True))
        self.assertEqual(self.output[-1], "收到：中文 参数")
        self.plugins.set_command("hello", "问候")
        await self.bot.handle(self.event('／问候 第二次', id=12, private=True))
        self.assertEqual(self.output[-1], "收到：第二次")
        await self.bot.handle(self.event('/py hello 旧入口', id=13, private=True))
        self.assertEqual(self.output[-1], "收到：旧入口")
        entry = self.registry.plugin_entries()[0]
        self.assertEqual(entry["trigger"], "/问候 [参数]")
        self.assertTrue(entry["usage"].startswith("/问候"))

    async def test_group_requires_direct_address_and_help_flattens_plugins(self):
        calls, original = [], self.plugins.run
        async def run(*args, **kwargs):
            calls.append(args)
            return await original(*args, **kwargs)
        self.plugins.run = run
        await self.bot.handle(self.event('/hello 没有艾特', id=21))
        self.assertFalse(calls)
        event = self.event('/hello 有艾特', id=22)
        event["message"].insert(0, {"type": "at", "data": {"qq": self.bot.onebot.self_id}})
        await self.bot.handle(event)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.output[-1], "收到：有艾特")
        await self.bot.handle(self.event('/help', id=23, private=True))
        self.assertIn('/hello [参数]', self.output[-1])
        self.assertNotIn('/py', self.output[-1])
        self.assertIn('/Q', self.output[-1])
        self.assertIn('【常用】', self.output[-1])
        self.assertIn('（管理员）', self.output[-1])
        self.assertNotIn('/发文件', self.output[-1])

    async def test_help_lists_admin_commands_with_permission_label(self):
        group_help = self.registry.help(self.event())
        self.assertNotIn('（机器人管理员/群主/群管理员）', group_help)
        self.assertNotIn('群总结和 /sumup 另允许群主/群管理员', group_help)
        self.assertNotIn('/群总结 [天数]', group_help)
        self.assertIn('/群总结 [时长]', group_help)
        self.assertIn('纯数字=最近 N 个自然日', group_help)
        self.assertIn('精确回滚，标题带实际时间段', group_help)
        self.assertIn('3=3天', group_help)
        self.assertIn('3=最近3条', group_help)
        self.assertIn('/sumup [消息数] — 按指定条数总结（3=最近3条）', group_help)
        self.assertIn('/清除记忆 [全部]（管理员）', group_help)

    def test_detect_summary_window_syntax(self):
        self.assertEqual(self.registry.detect('/群总结'), 'summary')
        self.assertEqual(self.registry.detect('/群总结 3d3h'), 'summary')
        self.assertEqual(self.registry.detect('/群总结 2h 18min'), 'summary')
        self.assertEqual(self.registry.detect('今日总结 30分钟！'), 'summary')
        self.assertIsNone(self.registry.detect('/群总结 3x'))
        self.assertIsNone(self.registry.detect('/群总结 3 4h'))

    async def test_ordinary_member_can_run_summary_while_other_admin_commands_stay_restricted(self):
        write_json(self.config.data_dir / 'command-center.json', {
            'version': 1, 'builtins': {'summary': {'enabled': True, 'adminOnly': True}}
        })
        member_event = self.event()
        member_event['user_id'] = 200000099
        member_event['sender'] = {'role': 'member'}
        summary = self.registry.get('summary')
        self.assertFalse(summary['adminOnly'])
        self.assertTrue(self.registry.allowed(summary, member_event))
        self.assertFalse(self.registry.allowed(self.registry.get('clear-memory'), member_event))
        self.assertFalse(self.registry.allowed({'enabled': True, 'scope': 'all', 'groups': [],
                                                'adminOnly': True, 'id': 'plugin:jm'}, member_event))

        admin_event = self.event()
        admin_event['user_id'] = 200000099
        admin_event['sender'] = {'role': 'admin'}
        self.assertTrue(self.registry.allowed(summary, admin_event))
        self.assertFalse(self.registry.allowed(self.registry.get('clear-memory'), admin_event))
        self.assertFalse(self.registry.allowed({'enabled': True, 'scope': 'all', 'groups': [],
                                                'adminOnly': True, 'id': 'plugin:jm'}, admin_event))

    async def test_help_keeps_id_check_commands_for_configured_group(self):
        self.config.values.update(ID_CHECK_GROUPS='200000002', ID_CHECK_ENABLED='0', ID_CHECK_KICK_ENABLED='0')
        group_help = self.registry.help(self.event())
        self.assertIn('/id_check', group_help)
        self.assertIn('/id_check_kick', group_help)
        self.assertIn('（操作员/管理员）', group_help)
        self.assertNotIn('/id_check', self.registry.help(self.event(private=True)))

    async def test_default_permissions_stay_admin_only_and_scope_applies(self):
        event = self.event('/hello', id=31, private=True)
        event["user_id"] = 200000099
        self.config.values["PRIVATE_WHITELIST"] += ',200000099'
        await self.bot.handle(event)
        self.assertFalse(self.output)
        self.registry.save_plugin({"id": "plugin:hello", "adminOnly": False, "scope": "private"})
        event["message_id"] = 32
        await self.bot.handle(event)
        self.assertIn('你好', self.output[-1])
        self.assertNotIn('/hello', self.registry.help({"group_id": 200000002, "user_id": 200000011}))

    async def test_disable_while_plugin_running_suppresses_late_output(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def run(*_):
            started.set(); await release.wait(); return {"ok": True, "stdout": "迟到结果"}
        self.plugins.run = run
        task = asyncio.create_task(self.bot.handle(self.event('/hello', id=41, private=True)))
        await started.wait()
        self.registry.save_plugin({"id": "plugin:hello", "enabled": False})
        release.set(); await task
        self.assertFalse(self.output)
        self.assertFalse(self.plugins.enabled("hello"))

    async def test_namespace_collisions_and_protected_metadata(self):
        for name in ['help', 'Q', 'py', '群总结']:
            with self.assertRaises(ValueError):
                self.plugins.set_command("hello", name)
        self.plugins.create("other")
        with self.assertRaises(ValueError):
            self.plugins.set_command("other", "HELLO")
        write_json(self.config.data_dir / 'custom-commands.json', [{"id": "c1", "trigger": "/自定义"}])
        with self.assertRaises(ValueError):
            self.plugins.set_command("hello", "自定义")
        self.plugins.import_script('secure.py', '# admin: true\nprint("管理员功能")')
        item = self.registry.save_plugin({"id": "plugin:secure", "adminOnly": False})
        self.assertTrue(item["adminOnly"])
        with self.assertRaises(ValueError):
            self.plugins.create('help')

    async def test_poke_ai_instructions_survive_partial_settings_edit_and_reach_model(self):
        self.registry.save_builtin({'id':'poke','enabled':True,'responseMode':'ai','aiPrompt':'以一句诗回应'})
        self.registry.save_builtin({'id':'poke','enabled':True})
        self.assertEqual(self.registry.get('poke')['aiPrompt'],'以一句诗回应')
        self.assertEqual(self.registry.get('poke')['ai'],'optional')
        prompts=[]
        class Model:
            async def chat(self,system,*args,**kwargs):prompts.append(system);return '听见轻轻的问候了。'
        self.bot.model=Model()
        event={'post_type':'notice','notice_type':'notify','sub_type':'poke','group_id':200000002,
               'target_id':200000010,'user_id':200000011,'sender':{'nickname':'测试成员'},'time':time.time()}
        self.timeline.receive(event)
        await self.bot.handle(event)
        self.assertIn('以一句诗回应',prompts[0])
        self.assertEqual(self.output[-1],'听见轻轻的问候了。')


if __name__ == '__main__':
    unittest.main()
