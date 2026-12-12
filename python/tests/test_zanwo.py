import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from koukou.onebot import OneBotError
from koukou.zanwo import Zanwo


class ZanwoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = 200000011
        self.event = {'user_id': str(self.user), 'group_id': 200000002}
        self.config = {'ONEBOT_IMPLEMENTATION': 'snowluma'}
        self.count = 7
        self.member = {'target_uin': str(self.user), 'is_svip': False}
        self.now = 0
        self.pause = AsyncMock()
        self.api = AsyncMock(side_effect=self.dispatch)
        protocol = SimpleNamespace(self_id='200000010', api=self.api)
        self.likes = Zanwo(self.config, protocol, pause=self.pause, clock=lambda: self.now)

    def dispatch(self, action, params):
        if action == 'get_profile_like':
            return {'favoriteInfo': {'today_count': self.count, 'total_count': 987}}
        if action in ('_get_friend_dress', 'get_group_member_info'):
            return self.member
        if action == 'send_like':
            return None  # SnowLuma success
        raise AssertionError(action)

    def writes(self):
        return [c for c in self.api.await_args_list if c.args[0] == 'send_like']

    async def test_only_remaining_individual_likes_and_spacing(self):
        self.count = '7'
        self.assertEqual(await self.likes.run(self.event), 3)
        self.assertEqual(self.api.await_args_list, [
            call('get_profile_like', {'user_id': self.user}),
            call('_get_friend_dress', {'user_id': self.user}),
            *[call('send_like', {'user_id': self.user, 'times': 1})] * 3,
        ])
        self.assertEqual(self.pause.await_count, 2)
        for delay in self.pause.await_args_list:
            self.assertTrue(0.5 <= delay.args[0] <= 1)

    async def test_svip_and_configurable_limits(self):
        self.member['is_svip'] = True
        self.count = 18
        self.assertEqual(await self.likes.run(self.event), 2)
        self.config.update(ZANWO_LIMIT='5', ZANWO_SVIP_LIMIT='13')
        self.count = 4
        for i, (svip, cap) in enumerate([(False, 5), (True, 13)], start=1):
            event = dict(self.event, user_id=self.user+i, sender={'is_svip': svip})
            self.assertEqual(await self.likes.run(event), cap-4)

    async def test_member_lookup_and_per_command_ceiling(self):
        self.config.update(ONEBOT_IMPLEMENTATION='auto', ZANWO_SVIP_LIMIT='35')
        self.member = {'user_id': self.user, 'isSvip': True}
        self.count = 0
        await self.likes.run(self.event)
        self.api.assert_any_await('get_group_member_info', {'user_id': self.user, 'group_id': 200000002})
        self.assertEqual(len(self.writes()), 20)

    async def test_unknown_svip_uses_ordinary_limit_and_full_stops(self):
        self.config['ZANWO_LIMIT'] = 'invalid'
        self.api.side_effect = [{'favoriteInfo': {'todayCount': 10}}, OneBotError('1404')]
        event = dict(self.event, sender={'level': '80', 'role': 'owner', 'vip_level': 9})
        self.assertEqual(await self.likes.run(event), '今天已经赞满啦')
        self.api.side_effect = self.dispatch
        self.member = {'target_uin': str(self.user), 'is_svip': True}
        self.count = 12
        self.assertEqual(await self.likes.run(dict(event, user_id=self.user+1)), '今天已经赞满啦')
        self.assertFalse(self.writes())

    async def test_no_blind_likes_for_unknown_count_or_wrong_account(self):
        invalid = [None, {}, {'favoriteInfo': {'total_count': 0}}, OneBotError('查询失败'),
                   {'user_id': 200000099, 'today_count': 0}]
        invalid.extend({'favoriteInfo': {'today_count': v}} for v in (False, -2, 'oops', 0.5, None))
        for i, profile in enumerate(invalid):
            with self.subTest(profile=profile):
                self.api.side_effect = [profile]
                message = await self.likes.run(dict(self.event, user_id=self.user+i))
                self.assertIn('未点赞', message)
        self.assertFalse(self.writes())

    async def test_partial_failure_and_uncertain_outcome_do_not_retry(self):
        for i, (failure, reason) in enumerate([
                (OneBotError('风控'), '限制'),
                (OneBotError('timeout', outcome_unknown=True), '结果未知'),
                ({'success': False}, '失败'), (False, '失败')]):
            with self.subTest(reason=reason):
                self.api.reset_mock()
                self.api.side_effect = [{'favoriteInfo': {'today_count': 7}}, None, failure]
                event = dict(self.event, user_id=self.user+i, sender={'is_svip': False})
                result = await self.likes.run(event)
                self.assertIn(reason, result)
                self.assertIn('已确认 1 个', result)
                self.assertNotIn('已给发送者', result)
                self.assertEqual(len(self.writes()), 2)
                self.assertEqual(await self.likes.run(event), '等会儿再赞')

    async def test_concurrent_requests_and_stale_today_counter(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(action, params):
            started.set()
            await release.wait()
            return self.dispatch(action, params)

        self.api.side_effect = delayed
        first = asyncio.create_task(self.likes.run(self.event))
        await asyncio.wait_for(started.wait(), 2)
        try:
            self.assertEqual(await self.likes.run(dict(self.event, group_id=200000003)), '等会儿再赞')
        finally:
            release.set()
        await first
        self.now = 599
        self.assertEqual(await self.likes.run(self.event), '等会儿再赞')
        self.now = 600
        self.assertEqual(await self.likes.run(self.event), '今天已经赞满啦')
        self.assertEqual(len(self.writes()), 3)

    async def test_disable_midway_stops_next_like(self):
        active = True

        async def disable(_):
            nonlocal active
            active = False

        self.pause.side_effect = disable
        self.assertIsNone(await self.likes.run(self.event, current=lambda: active))
        self.assertEqual(len(self.writes()), 1)
