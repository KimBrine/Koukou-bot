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
        self.assertEqual(len(self.summary_jobs), 1)
        self.assertIn('已提交群总结任务', self.output[-1])

    async def test_group_admin_role_is_fetched_when_event_has_none(self):
        async def api(action, params):
            self.assertEqual(action, 'get_group_member_info')
            self.assertTrue(params.get('no_cache'))
            return {'role': 'admin'}
        self.bot.onebot.api = api
        event = self.addressed('/sumup 50')
        event['user_id'] = 200000099
        await self.bot.handle(event)
        self.assertEqual(len(self.summary_jobs), 1)

    async def test_checks_permission_before_parse_and_reports_invalid_count(self):
        unauthorised = self.addressed('/sumup 0')
        unauthorised['user_id'] = 200000099
        await self.bot.handle(unauthorised)
        self.assertIn('需要管理员权限', self.output[-1])
        for id, invalid in enumerate(['/sumup', '/sumup -2', '/sumup 2.5', '/sumup 10001'], 2):
            await self.bot.handle(self.addressed(invalid, id=id))
            self.assertIn('1～10000 的整数', self.output[-1])
        self.assertEqual(self.summary_jobs, [])

    async def test_notes_existing_task_and_stays_separate_from_question_mode(self):
        self.busy = [200000002]
        await self.bot.handle(self.addressed('/sumup 1'))
        self.assertIn('本群已有群总结任务', self.output[-1])
        await self.bot.handle(self.addressed('/Q 请解释 /sumup 1', id=2))
        self.assertEqual(len(self.summary_jobs), 1)
