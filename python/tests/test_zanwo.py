import asyncio
from datetime import datetime, timedelta
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from koukou.onebot import OneBotError
from koukou.forward_records import CHINA
from koukou.zanwo import Zanwo, _today_count


class ZanwoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot_id = 200000010
        self.user = 200000011
        self.event = {'user_id': str(self.user), 'group_id': 200000002}
        self.config = {'ONEBOT_IMPLEMENTATION': 'snowluma'}
        self.count = 7
        self.votes = {}
        self.member = {'target_uin': str(self.bot_id), 'is_svip': False}
        self.now = 0
        self.pause = AsyncMock()
        self.api = AsyncMock(side_effect=self.dispatch)
        protocol = SimpleNamespace(self_id=str(self.bot_id), api=self.api)
        self.likes = Zanwo(self.config, protocol, pause=self.pause, clock=lambda: self.now)

    def profile(self, count, *, total=86, when=None):
        rows = [] if count is None else [{
            'uin': self.bot_id, 'count': count, 'latestTime': when if when is not None else int(time.time()),
            'bTodayVotedCnt': 0, 'bAvailableCnt': 0,
        }]
        return {'uid': 'internal-target', 'favoriteInfo': {'today_count': total, 'userInfos': []},
                'voteInfo': {'total_count': 987, 'new_count': 10, 'userInfos': rows}}

    def dispatch(self, action, params):
        user = params['user_id']
        if action == 'get_profile_like':
            return self.profile(self.votes.get(user, self.count))
        if action in ('_get_friend_dress', 'get_group_member_info', 'get_stranger_info'):
            return self.member
        if action == 'send_like':
            self.votes[user] = int(self.votes.get(user, self.count)) + params['times']
            return None  # SnowLuma success
        raise AssertionError(action)

    def writes(self):
        return [c for c in self.api.await_args_list if c.args[0] == 'send_like']

    async def test_only_remaining_individual_likes_and_spacing(self):
        self.count = '7'
        self.assertEqual(await self.likes.run(self.event), 3)
        self.assertEqual(self.api.await_args_list, [
            call('get_profile_like', {'user_id': self.user}),
            call('_get_friend_dress', {'user_id': self.bot_id}),
            *[call('send_like', {'user_id': self.user, 'times': 1})] * 3,
            call('get_profile_like', {'user_id': self.user}),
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
            self.member['is_svip'] = svip
            event = dict(self.event, user_id=self.user+i, sender={'is_svip': not svip})
            self.assertEqual(await self.likes.run(event), cap-4)

    async def test_svip_recipient_cannot_raise_ordinary_bot_cap(self):
        self.config['ZANWO_LIMIT'] = '35'
        before = dict(self.profile(None), is_svip=True, vip_type='SVIP')
        self.api.side_effect = [before, self.member, *([None] * 10), self.profile(10)]
        event = dict(self.event, sender={'user_id': self.user, 'is_svip': True})
        self.assertEqual(await self.likes.run(event), 10)
        self.api.assert_any_await('_get_friend_dress', {'user_id': self.bot_id})
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 1})] * 10)

    async def test_snowluma_unverified_membership_never_raises_cap(self):
        for i, member in enumerate(({'is_svip': True}, {'target_uin': str(self.user), 'is_svip': True},
                                    OneBotError('lookup failed'))):
            with self.subTest(member=member):
                self.api.side_effect = [self.profile(10), member]
                event = dict(self.event, user_id=self.user+i, sender={'is_svip': True})
                self.assertEqual(await self.likes.run(event), '今天已经赞满啦')
        self.assertFalse(self.writes())

    async def test_private_member_lookup_uses_bot_id_only(self):
        self.config['ONEBOT_IMPLEMENTATION'] = 'auto'
        self.member = {'user_id': self.bot_id, 'isSvip': True}
        self.count = 19
        event = {'user_id': self.user, 'sender': {'is_svip': False}}
        self.assertEqual(await self.likes.run(event), 1)
        self.api.assert_any_await('get_stranger_info', {'user_id': self.bot_id})
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 1})])

    async def test_account_switch_during_membership_check_cancels_batch(self):
        def switch_account(action, params):
            if action == '_get_friend_dress':
                self.likes.onebot.self_id = '200000012'
                return {'target_uin': str(self.bot_id), 'is_svip': True}
            return self.dispatch(action, params)

        self.api.side_effect = switch_account
        self.assertIsNone(await self.likes.run(self.event))
        self.assertFalse(self.writes())

    async def test_member_lookup_and_per_command_ceiling(self):
        self.config.update(ONEBOT_IMPLEMENTATION='auto', ZANWO_SVIP_LIMIT='35')
        self.member = {'user_id': self.bot_id, 'isSvip': True}
        self.count = 0
        self.assertEqual(await self.likes.run(self.event), 20)
        self.api.assert_any_await('get_group_member_info', {'user_id': self.bot_id, 'group_id': 200000002})
        self.now = 600
        self.assertEqual(await self.likes.run(self.event), '今天已经赞满啦')
        self.assertEqual(len(self.writes()), 20)

    async def test_unknown_svip_uses_ordinary_limit_and_full_stops(self):
        self.config['ZANWO_LIMIT'] = 'invalid'
        self.api.side_effect = [self.profile(10, total=0), OneBotError('1404')]
        event = dict(self.event, sender={'level': '80', 'role': 'owner', 'vip_level': 9})
        self.assertEqual(await self.likes.run(event), '今天已经赞满啦')
        self.api.side_effect = self.dispatch
        self.member = {'target_uin': str(self.user), 'is_svip': True}
        self.count = 12
        self.assertEqual(await self.likes.run(dict(event, user_id=self.user+1)), '今天已经赞满啦')
        self.assertFalse(self.writes())

    async def test_no_blind_likes_for_unknown_count_or_wrong_account(self):
        invalid = [None, {}, {'favoriteInfo': {'today_count': 0}}, OneBotError('查询失败'),
                   dict(self.profile(0), user_id=200000099), self.profile(1, when=0),
                   {'voteInfo': {'userInfos': None}}, {'voteInfo': {'userInfos': [{}]}}]
        invalid.extend(self.profile(v) for v in (False, -2, 'oops', 0.5))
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
                self.api.side_effect = [self.profile(7), self.member, None, failure, self.profile(8),
                                        self.profile(8), self.profile(8)]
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
        self.votes.clear()  # simulate delayed/stale detail after the previously verified increase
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

    async def test_high_aggregate_with_yesterday_or_empty_details_still_likes_sender(self):
        for i, before in enumerate((self.profile(10, when=int(time.time())-86400), self.profile(None))):
            with self.subTest(i=i):
                self.api.reset_mock()
                self.api.side_effect = [before, self.member, *([None] * 10), self.profile(10)]
                event = dict(self.event, user_id=self.user+i, sender={'is_svip': False})
                self.assertEqual(await self.likes.run(event), 10)
                self.assertEqual(len(self.writes()), 10)

    def test_only_current_bot_since_beijing_midnight(self):
        midnight = datetime(2026, 1, 2, tzinfo=CHINA)
        rows = [
            {'uin': 123, 'count': 20, 'latestTime': int(midnight.timestamp())},
            {'uin': 42, 'count': 10, 'latestTime': int((midnight - timedelta(seconds=1)).timestamp())},
            {'uin': '42', 'count': '2', 'latestTime': int(midnight.timestamp()*1000)},
        ]
        self.assertEqual(_today_count(rows, '42', None, midnight.date()), 2)

    async def test_internal_uid_matches_only_robot_when_uin_unavailable(self):
        def profile(count):
            row = self.profile(count)
            row['voteInfo']['userInfos'][0].update(uin=0, uid='our-uid')
            return row
        self.api.side_effect = [profile(9), {'uid': 'our-uid'}, self.member, None,
                                profile(10), {'uid': 'our-uid'}]
        self.assertEqual(await self.likes.run(self.event), 1)
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 1})])

    async def test_lag_retries_only_reads_and_ignores_other_voters(self):
        stale = self.profile(8)
        stale['voteInfo']['userInfos'].append({'uin': 200000099, 'count': 10, 'latestTime': int(time.time())})
        self.api.side_effect = [self.profile(8), self.member, None, None, stale, self.profile(10)]
        self.assertEqual(await self.likes.run(self.event), 2)
        self.assertEqual(len(self.writes()), 2)

    async def test_partial_or_unreadable_result_never_claims_full_delivery(self):
        for i, history in enumerate(([self.profile(9)] * 3, [OneBotError('查询失败')],
                                     [dict(self.profile(10), uid='wrong-target')])):
            self.api.reset_mock()
            self.api.side_effect = [self.profile(8), self.member, None, None, *history]
            event = dict(self.event, user_id=self.user+i, sender={'is_svip': False})
            result = await self.likes.run(event)
            self.assertIn('未确认', result)
            if i == 0:
                self.assertIn('1 个赞', result)
            self.assertEqual(len(self.writes()), 2)
