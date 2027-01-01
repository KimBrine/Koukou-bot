import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from koukou.bot import Bot
from koukou.config import Config
from koukou.memory import Memory
from koukou.messages import Timeline
from koukou.onebot import OneBotError
from koukou.plugins import PluginManager
from koukou.zanwo import DEFAULT_REPLIES


class ZanwoCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = Config(temp.name, environ={
            'WHITELIST_GROUPS': '200000002,200000003', 'PRIVATE_WHITELIST': '200000011',
            'PROACTIVE_RATE': '1', 'AUTO_PLUS_ONE_ENABLED': '1',
        })
        self.protocol = SimpleNamespace(
            self_id='200000010', timeline=Timeline(), api=AsyncMock(side_effect=self.api),
            send=AsyncMock(return_value={'message_id': 42}),
        )
        self.protocol.timeline.begin()
        model = SimpleNamespace(chat=AsyncMock(side_effect=AssertionError('unexpected model call')))
        self.bot = Bot(config, self.protocol, Memory(config.data_dir), model=model,
                       plugins=PluginManager(temp.name, config), rand=lambda: 0)
        self.bot.zanwo.pause = AsyncMock()
        self.votes = {}
        self.like_cap = 10
        self.apply_likes = True
        self.registry = self.bot.commands
        self.addCleanup(model.chat.assert_not_awaited)

    def api(self, action, params, **kwargs):
        if action == 'get_profile_like':
            return {
                'uid': 'internal-target',
                'favoriteInfo': {'today_count': 100, 'userInfos': []},
                'voteInfo': {'userInfos': [{
                    'uin': int(self.protocol.self_id), 'count': self.votes.get(params['user_id'], 9),
                    'latestTime': int(time.time()), 'bTodayVotedCnt': 0,
                }]},
            }
        if action == 'get_msg':
            return {'user_id': 200000099, 'group_id': 200000002, 'message_id': params['message_id']}
        if action == 'send_like':
            user = params['user_id']
            current = self.votes.get(user, 9)
            times = params['times']
            if current >= self.like_cap:
                raise OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限')
            if current + times > self.like_cap:
                raise OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限')
            if self.apply_likes:
                self.votes[user] = current + times
            return None
        raise AssertionError(action)

    def event(self, text='/zanwo', *, mid=1, group=200000002):
        event = {
            'post_type': 'message', 'message_type': 'group' if group else 'private',
            'user_id': 200000011, 'message_id': mid, 'time': time.time(),
            'message': [{'type': 'text', 'data': {'text': text}}],
        }
        if group:
            event['group_id'] = group
        self.protocol.timeline.receive(event)
        return event

    def params_for(self, action):
        return [call.args[1] for call in self.protocol.api.await_args_list if call.args[0] == action]

    def group_reply(self, user_id, text):
        return [{'type': 'at', 'data': {'qq': str(user_id)}}, {'type': 'text', 'data': {'text': f' {text}'}}]

    async def test_plain_group_command_without_mention_never_repeats_or_chats(self):
        for mid in (1, 2):
            await self.bot.handle(self.event('/ZaNwO！', mid=mid))
        await self.bot.handle(self.event(mid=3, group=200000003))
        self.assertEqual(self.params_for('get_profile_like'), [{'user_id': 200000011}] * 4)
        self.assertEqual(self.params_for('send_like'), [
            {'user_id': 200000011, 'times': 10},
            {'user_id': 200000011, 'times': 1},
            {'user_id': 200000011, 'times': 1},
        ])
        self.assertFalse(self.params_for('forward_group_single_msg'))
        self.assertEqual([call.args[1] for call in self.protocol.send.await_args_list], [
            self.group_reply(200000011, DEFAULT_REPLIES[0].replace('{count}', '1')),
            self.group_reply(200000011, '等会儿再赞'),
            self.group_reply(200000011, '等会儿再赞'),
        ])

    async def test_empty_ack_without_vote_increase_never_uses_success_reply(self):
        self.bot.config.values['ZANWO_MAX_LIMIT'] = '10'
        self.apply_likes = False
        await self.bot.handle(self.event())
        self.assertEqual(self.params_for('send_like'), [{'user_id': 200000011, 'times': 1}])
        self.assertGreaterEqual(len(self.params_for('get_profile_like')), 2)
        self.protocol.send.assert_awaited_once()
        sent = self.protocol.send.await_args.args[1]
        self.assertEqual(sent[0], {'type': 'at', 'data': {'qq': '200000011'}})
        self.assertIn('未确认', sent[1]['data']['text'])
        self.assertIsNone(self.bot.last_zanwo_line)

    async def test_probe_reaches_server_cap_and_caches_same_day_limit(self):
        self.like_cap = 20
        self.votes[200000011] = 10
        await self.bot.handle(self.event())
        self.assertFalse(self.params_for('get_group_member_info'))
        self.assertFalse(self.params_for('_get_friend_dress'))
        self.assertFalse(self.params_for('get_stranger_info'))
        self.assertEqual([p['times'] for p in self.params_for('send_like')], [10, 10, 1])
        sent = self.protocol.send.await_args.args[1]
        self.assertEqual(sent[0], {'type': 'at', 'data': {'qq': '200000011'}})
        self.assertIn('10', sent[1]['data']['text'])

        self.protocol.api.reset_mock()
        self.protocol.send.reset_mock()
        self.like_cap = 10
        self.votes[200000012] = 10
        await self.bot.handle(dict(self.event(mid=2), user_id=200000012))
        self.assertEqual(self.params_for('send_like'), [
            {'user_id': 200000012, 'times': 10},
            {'user_id': 200000012, 'times': 1},
        ])
        self.assertEqual(self.protocol.send.await_args.args[1], self.group_reply(200000012, '今天已经赞满啦'))

        self.protocol.api.reset_mock()
        self.protocol.send.reset_mock()
        self.bot.zanwo.cooldowns.clear()
        await self.bot.handle(dict(self.event(mid=3), user_id=200000012))
        self.assertFalse(self.params_for('send_like'))
        self.assertEqual(self.protocol.send.await_args.args[1], self.group_reply(200000012, '今天已经赞满啦'))

    async def test_success_draws_from_instance_lines_without_repeating(self):
        path = self.bot.config.data_dir / 'zanwo-replies.txt'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# 注释\n\n送你{count}个赞！\n给你点了{count}个赞～\n', encoding='utf-8')
        self.bot.rand = lambda: .9
        for mid in (1, 2):
            await self.bot.handle(dict(self.event(mid=mid), user_id=200000010 + mid))
        self.assertEqual([c.args[1] for c in self.protocol.send.await_args_list], [
            self.group_reply(200000011, '给你点了1个赞～'),
            self.group_reply(200000012, '送你1个赞！'),
        ])

    async def test_fixed_history_tracks_templates_only_for_success(self):
        self.bot.config.values['FIXED_REPLY_VARIATION_ENABLED'] = '1'
        await self.bot.handle(self.event())
        await self.bot.handle(self.event(mid=2))
        await self.bot.handle(dict(self.event(mid=3), user_id=200000012))
        self.assertEqual([c.args[1] for c in self.protocol.send.await_args_list], [
            self.group_reply(200000011, DEFAULT_REPLIES[0].replace('{count}', '1')),
            self.group_reply(200000011, '等会儿再赞'),
            self.group_reply(200000012, DEFAULT_REPLIES[1].replace('{count}', '1')),
        ])
        self.assertEqual([len(rows) for rows in self.bot.behavior.fixed.scopes.values()], [2])

    async def test_reply_with_bot_mention_never_targets_quoted_author(self):
        event = self.event()
        event['message'][:0] = [
            {'type': 'reply', 'data': {'id': '98'}},
            {'type': 'at', 'data': {'qq': self.protocol.self_id}},
        ]
        await self.bot.handle(event)
        self.assertEqual(self.params_for('send_like'), [
            {'user_id': event['user_id'], 'times': 10},
            {'user_id': event['user_id'], 'times': 1},
            {'user_id': event['user_id'], 'times': 1},
        ])
        sent = self.protocol.send.await_args.args[1]
        self.assertEqual(sent[0], {'type': 'at', 'data': {'qq': str(event['user_id'])}})
        self.assertNotEqual(sent[0]['data']['qq'], '200000099')

    async def test_group_reply_preserves_face_segments_after_at(self):
        path = self.bot.config.data_dir / 'zanwo-replies.txt'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('赞满啦[表情:微笑]\n', encoding='utf-8')
        await self.bot.handle(self.event())
        self.assertEqual(self.protocol.send.await_args.args[1], [
            {'type': 'at', 'data': {'qq': '200000011'}},
            {'type': 'text', 'data': {'text': ' 赞满啦'}},
            {'type': 'face', 'data': {'id': '14'}},
        ])

    async def test_disabled_command_and_muted_chat_do_not_dispatch(self):
        self.registry.save_builtin({'id': 'zanwo', 'enabled': False})
        await self.bot.handle(self.event())
        self.registry.save_builtin({'id': 'zanwo', 'enabled': True})
        self.bot.settings['g200000002'] = {'enabled': False}
        await self.bot.handle(self.event(mid=2))
        self.bot.config.values['MUTED_GROUPS'] = '200000003'
        await self.bot.handle(self.event(mid=3, group=200000003))
        self.protocol.api.assert_not_awaited()
        self.protocol.send.assert_not_awaited()

    async def test_official_channel_never_sends_likes(self):
        self.bot.config.values['QQ_TRANSPORT'] = 'qq-official'
        await self.bot.handle(self.event())
        self.protocol.api.assert_not_awaited()
        self.protocol.send.assert_not_awaited()
        self.assertNotIn('/zanwo', self.registry.help(self.event()))

    async def test_private_requires_scope_change(self):
        await self.bot.handle(self.event(group=None))
        self.protocol.api.assert_not_awaited()
        self.registry.save_builtin({'id': 'zanwo', 'scope': 'all'})
        await self.bot.handle(self.event(mid=2, group=None))
        self.assertEqual(self.params_for('send_like'), [
            {'user_id': 200000011, 'times': 10},
            {'user_id': 200000011, 'times': 1},
            {'user_id': 200000011, 'times': 1},
        ])
        self.assertEqual(self.protocol.send.await_args.args[1], DEFAULT_REPLIES[0].replace('{count}', '1'))

    def test_registry_and_help(self):
        self.assertIn('zanwo', self.registry.reserved())
        self.assertFalse(self.registry.get('zanwo')['adminOnly'])
        self.assertEqual(self.registry.detect('/ZANWO!'), 'zanwo')
        for text in ('/zanwox', '请解释 /zanwo', '/zanwo [@200000099]'):
            self.assertIsNone(self.registry.detect(text))
        self.assertIn('/zanwo', self.registry.help(self.event()))
        self.assertNotIn('/zanwo', self.registry.help(self.event(group=None)))
