from types import SimpleNamespace
import unittest

from koukou.commands import CommandRegistry
from koukou.plugins import PluginManager
import test_native_bot as fixtures


class CountSummaryCommandTests(unittest.IsolatedAsyncioTestCase):
    event = fixtures.BotTests.event

    async def asyncSetUp(self):
        await fixtures.BotTests.asyncSetUp(self)
        self.addCleanup(self.temp.cleanup)
        plugins = PluginManager(self.temp.name, self.config)
        self.bot.commands = CommandRegistry(self.config, plugins)
        self.summary_jobs = []
        self.busy = []

        def trigger(groups, **kwargs):
            self.summary_jobs.append((groups, kwargs))
            return {'busy': self.busy}

        self.bot.summaries = SimpleNamespace(
            archive=SimpleNamespace(capture=lambda *_: None), trigger=trigger
        )

    def addressed(self, text, id=1):
        event = self.event(text, id=id)
        event['message'].insert(0, {'type': 'at', 'data': {'qq': self.bot.onebot.self_id}})
        return event

    async def test_passes_count_and_original_message_anchor(self):
        event = self.addressed('/sumup 200')
        await self.bot.handle(event)
        self.assertEqual(self.summary_jobs, [
            ([event['group_id']], {'message_count': 200, 'anchor_message_id': event['message_id'],
                                   'anchor_time': event['time']}),
        ])
        self.assertIn('最近 200 条消息', self.output[-1])

    async def test_must_be_group_command_with_explicit_at(self):
        await self.bot.handle(self.event('/sumup 200'))
        await self.bot.handle(self.event('/sumup 200', private=True))
        self.assertEqual(self.summary_jobs, [])
        self.assertEqual(self.output, [])
        self.assertIn('/sumup [消息数]', self.bot.commands.help(self.event()))
        self.assertNotIn('/sumup [消息数]', self.bot.commands.help(self.event(private=True)))

    async def test_group_admin_can_submit_sumup(self):
        event = self.addressed('/sumup 50')
        event['user_id'] = 200000099
        event['sender'] = {'role': 'admin'}
        await self.bot.handle(event)
        self.assertEqual(len(self.summary_jobs), 1)
        self.assertIn('最近 50 条消息', self.output[-1])

    async def test_group_admin_can_submit_full_summary(self):
        event = self.addressed('/群总结')
        event['user_id'] = 200000099
        event['sender'] = {'role': 'owner'}
        await self.bot.handle(event)
        self.assertEqual(self.summary_jobs, [([event['group_id']], {'days': 1})])
        self.assertIn('已提交最近 1 天的群总结任务', self.output[-1])

    async def test_ordinary_member_can_submit_sumup(self):
        for msg_id, extra_sender in [(1, {'role': 'member'}), (2, None)]:
            event = self.addressed('/sumup 50', id=msg_id)
            event['user_id'] = 200000099
            if extra_sender is not None:
                event['sender'] = extra_sender
            await self.bot.handle(event)
            self.assertIn('已提交最近 50 条消息的群总结任务', self.output[-1])
            self.assertNotIn('需要管理员权限', self.output[-1])
        self.assertEqual(len(self.summary_jobs), 2)
        self.assertEqual(self.calls, [])

    async def test_ordinary_member_can_submit_full_summary(self):
        event = self.addressed('/群总结')
        event['user_id'] = 200000099
        event['sender'] = {'role': 'member'}
        await self.bot.handle(event)
        self.assertEqual(self.summary_jobs, [([event['group_id']], {'days': 1})])
        self.assertIn('已提交最近 1 天的群总结任务', self.output[-1])
        self.assertNotIn('需要管理员权限', self.output[-1])

    async def test_summary_command_parses_day_hour_minute_windows_and_keeps_sumup_count(self):
        calendar_event = self.addressed('/群总结 3', id=9)
        await self.bot.handle(calendar_event)
        self.assertEqual(self.summary_jobs[-1], ([calendar_event['group_id']], {'days': 3}))
        self.assertIsNone(self.summary_jobs[-1][1].get('window_minutes'))
        self.assertIn('已提交最近 3 天的群总结任务', self.output[-1])

        cases = [
            ('/群总结 3d', 4320, '最近 3 天'),
            ('/群总结 2h 18min', 138, '2 小时 18 分钟'),
            ('/群总结 3d3h', 4500, '3 天 3 小时'),
            ('/群总结 2d28h', 4560, '3 天 4 小时'),
        ]
        for idx, (cmd, expected_minutes, expected_text) in enumerate(cases, 10):
            event = self.addressed(cmd, id=idx)
            await self.bot.handle(event)
            self.assertEqual(self.summary_jobs[-1], ([event['group_id']], {'window_minutes': expected_minutes}))
            self.assertIn(expected_text, self.output[-1])

        before = len(self.summary_jobs)
        await self.bot.handle(self.addressed('/群总结 3x', id=20))
        self.assertEqual(len(self.summary_jobs), before)
        self.assertIn('时间格式应为 3、3d、3d3h、2h18min 这样的写法，最多 30 天', self.output[-1])

        count_event = self.addressed('/sumup 3', id=21)
        await self.bot.handle(count_event)
        self.assertEqual(
            self.summary_jobs[-1],
            ([count_event['group_id']], {'message_count': 3, 'anchor_message_id': 21, 'anchor_time': count_event['time']}),
        )
        self.assertIn('最近 3 条消息', self.output[-1])

        group_help = self.bot.commands.help(self.event())
        self.assertIn('/群总结 [时长]', group_help)
        self.assertIn('3=3天', group_help)
        self.assertIn('3=最近3条', group_help)

    async def test_checks_permission_before_parse_and_reports_invalid_count(self):
        self.bot.commands.save_builtin({'id': 'summary', 'enabled': False})
        disabled_sumup = self.addressed('/sumup 0', id=1)
        disabled_sumup['user_id'] = 200000099
        await self.bot.handle(disabled_sumup)
        self.assertEqual(self.output[-1], '此指令未在当前会话启用。')
        self.assertNotIn('需要管理员权限', self.output[-1])

        disabled_full = self.addressed('/群总结', id=2)
        disabled_full['user_id'] = 200000099
        await self.bot.handle(disabled_full)
        self.assertEqual(self.output[-1], '此指令未在当前会话启用。')
        self.assertNotIn('需要管理员权限', self.output[-1])

        self.bot.commands.save_builtin({'id': 'summary', 'enabled': True})
        for id, invalid in enumerate(['/sumup 0', '/sumup', '/sumup -2', '/sumup 2.5', '/sumup 10001'], 3):
            event = self.addressed(invalid, id=id)
            event['user_id'] = 200000099
            event['sender'] = {'role': 'member'}
            await self.bot.handle(event)
            self.assertIn('1～10000 的整数', self.output[-1])

        clear_event = self.addressed('/清除记忆', id=8)
        clear_event['user_id'] = 200000099
        clear_event['sender'] = {'role': 'member'}
        await self.bot.handle(clear_event)
        self.assertIn('需要管理员权限', self.output[-1])
        self.assertEqual(self.summary_jobs, [])

    async def test_notes_existing_task_and_stays_separate_from_question_mode(self):
        self.busy = [200000002]
        await self.bot.handle(self.addressed('/sumup 1'))
        self.assertIn('本群已有群总结任务', self.output[-1])
        await self.bot.handle(self.addressed('/Q 请解释 /sumup 1', id=2))
        self.assertEqual(len(self.summary_jobs), 1)
