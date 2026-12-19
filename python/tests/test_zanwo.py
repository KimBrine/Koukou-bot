import asyncio
from datetime import datetime, timedelta
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from koukou.onebot import OneBotError
from koukou.forward_records import CHINA
from koukou.zanwo import Zanwo, _is_limit_reached, _today_count


class ZanwoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot_id = 200000010
        self.user = 200000011
        self.event = {'user_id': str(self.user), 'group_id': 200000002}
        self.config = {'ONEBOT_IMPLEMENTATION': 'snowluma'}
        self.count = 7
        self.like_cap = 10
        self.votes = {}
        self.now = 0
        self.batch_mode = 'atomic'
        self.pause = AsyncMock()
        self.api = AsyncMock(side_effect=self.dispatch)
        protocol = SimpleNamespace(self_id=str(self.bot_id), api=self.api)
        self.likes = Zanwo(self.config, protocol, pause=self.pause, clock=lambda: self.now)

    def profile(self, count, *, total=86, when=None, uin=None):
        voter_uin = self.bot_id if uin is None and not hasattr(self, 'likes') else (int(self.likes.onebot.self_id) if uin is None else uin)
        rows = [] if count is None else [{
            'uin': voter_uin, 'count': count, 'latestTime': when if when is not None else int(time.time()),
            'bTodayVotedCnt': 0, 'bAvailableCnt': 0,
        }]
        return {'uid': 'internal-target', 'favoriteInfo': {'today_count': total, 'userInfos': []},
                'voteInfo': {'total_count': 987, 'new_count': 10, 'userInfos': rows}}

    def dispatch(self, action, params):
        user = params['user_id']
        if action == 'get_profile_like':
            return self.profile(self.votes.get(user, self.count))
        if action == 'send_like':
            current = int(self.votes.get(user, self.count))
            if current >= self.like_cap:
                raise OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限')
            times = params['times']
            if current + times > self.like_cap:
                if self.batch_mode == 'partial':
                    self.votes[user] = self.like_cap
                raise OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限')
            self.votes[user] = current + times
            return None  # SnowLuma success
        raise AssertionError(action)

    def writes(self):
        return [c for c in self.api.await_args_list if c.args[0] == 'send_like']

    async def test_probes_until_limit_at_ten_and_caches_capped_user(self):
        self.count = '7'
        self.like_cap = 10
        self.assertEqual(await self.likes.run(self.event), 3)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 1, 1, 1, 1])
        self.assertEqual(self.writes()[0], call('send_like', {'user_id': self.user, 'times': 10}))
        for call_args in self.api.await_args_list:
            self.assertNotIn(call_args.args[0], ('_get_friend_dress', 'get_group_member_info', 'get_stranger_info'))
        self.assertTrue(all(0.5 <= d.args[0] <= 2 for d in self.pause.await_args_list))

        calls_before = len(self.api.await_args_list)
        self.now = 600
        self.assertEqual(await self.likes.run(self.event), '今天已经赞满啦')
        self.assertEqual(len(self.api.await_args_list), calls_before)

    async def test_probes_until_limit_at_twenty(self):
        self.count = 0
        self.like_cap = 20
        self.assertEqual(await self.likes.run(self.event), 20)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 10, 10, 1])

    async def test_already_capped_after_restart_probes_once_then_short_circuits(self):
        self.count = 10
        self.like_cap = 10
        self.assertEqual(await self.likes.run(self.event), '今天已经赞满啦')
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 1])
        self.assertIn(self.user, self.likes.capped)

        self.now = 600
        self.assertEqual(await self.likes.run(self.event), '今天已经赞满啦')
        self.assertEqual(len(self.writes()), 2)

    async def test_limit_error_on_first_call_with_zero_count_does_not_cache(self):
        self.count = 0
        self.like_cap = 0
        self.assertEqual(await self.likes.run(self.event), '今天点赞已达上限，暂时点不了啦。')
        self.assertNotIn(self.user, self.likes.capped)

    async def test_dict_limit_response_stops_cleanly(self):
        self.api.side_effect = [
            self.profile(9),
            {'status': 'failed', 'retcode': 100, 'wording': 'OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'},
            self.profile(9),
            self.profile(9),
            None,
            OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'),
            self.profile(10),
        ]
        self.assertEqual(await self.likes.run(self.event), 1)
        self.assertIn(self.user, self.likes.capped)
        self.assertEqual(len(self.writes()), 3)

    async def test_batch_success_uses_one_write(self):
        self.count = 0
        self.like_cap = 10
        self.config['ZANWO_MAX_LIMIT'] = '10'
        self.assertEqual(await self.likes.run(self.event), 10)
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 10})])
        self.assertEqual(sum(1 for c in self.api.await_args_list if c.args[0] == 'get_profile_like'), 2)
        self.assertEqual(self.pause.await_count, 0)

    async def test_whole_rejected_batch_falls_back_to_single_writes(self):
        self.count = 0
        self.like_cap = 10
        self.assertEqual(await self.likes.run(self.event), 10)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 10, 1])
        self.assertIn(self.user, self.likes.capped)

    async def test_partial_batch_reports_confirmed_increment(self):
        self.count = 5
        self.like_cap = 10
        self.batch_mode = 'partial'
        self.assertEqual(await self.likes.run(self.event), 5)
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 10})])
        self.assertIn(self.user, self.likes.capped)

    async def test_unreadable_batch_limit_does_not_retry(self):
        self.count = 0
        self.like_cap = 10
        self.api.side_effect = [
            self.profile(0),
            OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'),
            OneBotError('查询失败'),
        ]
        result = await self.likes.run(self.event)
        self.assertIn('未确认', result)
        self.assertEqual(len(self.writes()), 1)

    def test_limit_error_classification(self):
        for err in (
            'OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限',
            OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'),
            '今日同一好友点赞数已达上限',
            '非SVIP用户每天只能点10个赞哦~',
            '今天已经赞满',
            'daily limit reached',
        ):
            with self.subTest(limit_err=err):
                self.assertTrue(_is_limit_reached(err))
        for err in (
            '风控',
            '操作过于频繁，已达频率上限',
            'rate limit exceeded',
            OneBotError('timeout', outcome_unknown=True),
            TimeoutError('timeout'),
            '好友关系受限',
            ValueError(''),
        ):
            with self.subTest(non_limit_err=err):
                self.assertFalse(_is_limit_reached(err))

    async def test_configurable_safety_ceiling(self):
        self.count = 0
        self.like_cap = 60

        self.config['ZANWO_MAX_LIMIT'] = '5'
        self.assertEqual(await self.likes.run(dict(self.event, user_id=self.user + 1)), 5)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [5])

        self.api.reset_mock()
        self.config['ZANWO_MAX_LIMIT'] = '999'
        self.assertEqual(await self.likes.run(dict(self.event, user_id=self.user + 2)), 50)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10] * 5)

        self.api.reset_mock()
        self.config['ZANWO_MAX_LIMIT'] = 'invalid'
        self.assertEqual(self.likes._ceiling(), 50)
        self.assertEqual(await self.likes.run(dict(self.event, user_id=self.user + 3)), 50)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10] * 5)

        self.api.reset_mock()
        self.config.pop('ZANWO_MAX_LIMIT', None)
        self.config['ZANWO_LIMIT'] = '5'
        self.assertEqual(await self.likes.run(dict(self.event, user_id=self.user + 4)), 5)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [5])

        self.api.reset_mock()
        self.config.update(ZANWO_LIMIT='10', ZANWO_SVIP_LIMIT='13')
        self.assertEqual(await self.likes.run(dict(self.event, user_id=self.user + 5)), 13)
        self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 3])

    async def test_account_switch_cancels_midway_and_resets_cache_across_runs(self):
        self.count = 9
        self.like_cap = 10

        def switch_midway(action, params):
            if action == 'send_like':
                self.likes.onebot.self_id = '200000012'
                return None
            return self.dispatch(action, params)

        self.api.side_effect = switch_midway
        self.assertIsNone(await self.likes.run(self.event))
        self.assertNotIn(self.user, self.likes.capped)

        self.api.side_effect = self.dispatch
        self.likes.onebot.self_id = str(self.bot_id)
        self.now = 600
        self.assertEqual(await self.likes.run(self.event), 1)
        self.assertIn(self.user, self.likes.capped)

        self.likes.onebot.self_id = '200000012'
        self.votes[self.user] = 9
        self.now = 1200
        self.assertEqual(await self.likes.run(self.event), 1)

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
                self.api.side_effect = [self.profile(7), failure, *([self.profile(8)] * 3)]
                event = dict(self.event, user_id=self.user+i)
                result = await self.likes.run(event)
                self.assertIn(reason, result)
                self.assertIn('已确认 1 个' if getattr(failure, 'outcome_unknown', False)
                              else '已确认 0 个', result)
                self.assertNotIn('已给发送者', result)
                self.assertNotIn(self.user + i, self.likes.capped)
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(await self.likes.run(event), '等会儿再赞')

    async def test_concurrent_requests_and_stale_today_counter(self):
        self.config['ZANWO_MAX_LIMIT'] = '10'
        self.like_cap = 20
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
        self.assertEqual(len(self.writes()), 1)

    async def test_disable_midway_stops_next_like(self):
        active = True

        async def disable(action, params):
            nonlocal active
            if action == 'send_like':
                active = False
            return self.dispatch(action, params)

        self.api.side_effect = disable
        self.assertIsNone(await self.likes.run(self.event, current=lambda: active))
        self.assertEqual(len(self.writes()), 1)

    async def test_high_aggregate_with_yesterday_or_empty_details_still_likes_sender(self):
        for i, before in enumerate((self.profile(10, when=int(time.time())-86400), self.profile(None))):
            with self.subTest(i=i):
                self.api.reset_mock()
                self.api.side_effect = [
                    before, None, self.profile(10),
                    OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'),
                    self.profile(10), self.profile(10),
                    OneBotError('OIDB error 20003 on 0x7e5_104: 今日同一好友点赞数已达上限'),
                ]
                event = dict(self.event, user_id=self.user+i)
                self.assertEqual(await self.likes.run(event), 10)
                self.assertEqual([c.args[1]['times'] for c in self.writes()], [10, 10, 1])

    def test_only_current_bot_since_beijing_midnight(self):
        midnight = datetime(2026, 1, 2, tzinfo=CHINA)
        rows = [
            {'uin': 123, 'count': 20, 'latestTime': int(midnight.timestamp())},
            {'uin': 42, 'count': 10, 'latestTime': int((midnight - timedelta(seconds=1)).timestamp())},
            {'uin': '42', 'count': '2', 'latestTime': int(midnight.timestamp()*1000)},
        ]
        self.assertEqual(_today_count(rows, '42', None, midnight.date()), 2)

    async def test_internal_uid_matches_only_robot_when_uin_unavailable(self):
        self.config['ZANWO_MAX_LIMIT'] = '10'

        def profile(count):
            row = self.profile(count)
            row['voteInfo']['userInfos'][0].update(uin=0, uid='our-uid')
            return row
        self.api.side_effect = [
            profile(9), {'uid': 'our-uid'}, None,
            profile(10), {'uid': 'our-uid'},
        ]
        self.assertEqual(await self.likes.run(self.event), 1)
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 1})])

    async def test_lag_retries_only_reads_and_ignores_other_voters(self):
        self.config['ZANWO_MAX_LIMIT'] = '10'
        stale = self.profile(8)
        stale['voteInfo']['userInfos'].append({'uin': 200000099, 'count': 10, 'latestTime': int(time.time())})
        self.api.side_effect = [
            self.profile(8), None, stale, self.profile(10),
        ]
        self.assertEqual(await self.likes.run(self.event), 2)
        self.assertEqual(self.writes(), [call('send_like', {'user_id': self.user, 'times': 2})])
        self.assertEqual(self.pause.await_args_list, [call(1)])

    async def test_partial_or_unreadable_result_never_claims_full_delivery(self):
        self.config['ZANWO_MAX_LIMIT'] = '10'
        for i, history in enumerate(([self.profile(9)] * 3, [OneBotError('查询失败')],
                                     [dict(self.profile(10), uid='wrong-target')])):
            self.api.reset_mock()
            self.api.side_effect = [
                self.profile(8), None, *history,
            ]
            event = dict(self.event, user_id=self.user+i)
            result = await self.likes.run(event)
            self.assertIn('未确认', result)
            if i == 0:
                self.assertIn('1 个赞', result)
            self.assertEqual(self.writes(), [call('send_like', {'user_id': event['user_id'], 'times': 2})])
