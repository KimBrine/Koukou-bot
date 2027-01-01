import asyncio
from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest
from koukou.config import Config
from koukou.memory import Memory
from koukou.messages import Timeline, parse_message
from koukou.models import ModelError
from koukou.summary_basics import SummaryProgress, analyze_text, summary_stats, parse_summary_format, content_profile, quote_policy
from koukou.summary_content import format_content_guide
from koukou.summary_history import SummaryHistory, merge_records
from koukou.summary_quality import UNVERIFIED_QUOTE, generate_checked, inspect_quality, inspect_quotes
from koukou.summary_service import SummaryService, build_prompt, report_blocks


async def no_pause(seconds): pass


def message(id, at, seq=None, author=11):
    return {'message_id': id, 'time': at, 'message_seq': seq if seq is not None else id, 'real_seq': id,
            'user_id': author, 'sender': {'nickname': '甲'}, 'message': '讨论内容'+str(id)}


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_snowluma_signed_history_cursor_and_fixed_head_including_same_second(self):
        calls = []
        def row(id, at, seq):
            return {**message(id, at, seq), 'real_seq': seq}
        initial = [row(-63, 130, 63), row(-52, 128, 52), row(-34, 128, 34)]
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                calls.append(params)
                cursor = params.get('message_id')
                if cursor is None:
                    return {'messages': initial}
                if cursor == -63:
                    # A later result exposes one backfilled row and a newer row.
                    return {'messages': [row(-64, 130, 64), *initial, row(-41, 128, 41)]}
                if cursor == -34:
                    return {'messages': [row(-34, 128, 34), row(-22, 110, 22), row(-11, 100, 11)]}
                self_outer.assertEqual(cursor, -11)
                return {'messages': [row(-11, 100, 11), row(-10, 100, 10), row(-9, 99, 9)]}
        self_outer = self
        result = await SummaryHistory(Protocol(), pause=no_pause, snowluma=True).backfill(100, 100, 130, include_self=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['rounds'], 3)
        self.assertEqual({r['id'] for r in result['records'] if r['time'] >= 100}, {'-52', '-41', '-34', '-22', '-11', '-10'})
        self.assertNotIn(-64, {r['message_id'] for r in result['rawMessages']})
        self.assertEqual([call.get('message_id') for call in calls], [None, -34, -11, -63, -34, -11, -63, -34, -11])
        self.assertTrue(all(call.get('reverse_order') is True and 'message_seq' not in call for call in calls[1:]))

    async def test_start_boundary_requires_second_stable_scan(self):
        calls = []
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                calls.append(params)
                return {'messages': [message(3, 120), message(2, 110), message(1, 80)]}
        result = await SummaryHistory(Protocol(), pause=no_pause).backfill(100, 100, 130)
        self.assertTrue(result['complete']); self.assertEqual(result['rounds'], 2)
        self.assertEqual(len(calls), 4)

    async def test_visible_boundary_and_api_failure_never_claim_complete(self):
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                return {'messages': [message(3, 120), message(2, 110)]}
        result = await SummaryHistory(Protocol(), pause=no_pause).backfill(100, 100, 130)
        self.assertFalse(result['complete']); self.assertEqual(result['reason'], 'start_not_reached')
        self.assertLessEqual(result['rounds'], 3)
        async def failed(*args, **kwargs): raise RuntimeError('history unsupported')
        protocol = Protocol(); protocol.api = failed
        result = await SummaryHistory(protocol, pause=no_pause).backfill(100, 100, 130)
        self.assertFalse(result['complete']); self.assertEqual(result['reason'], 'api_failed')

    async def test_interactive_timeout_preserves_fetched_pages(self):
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                if 'message_id' in params:
                    await asyncio.Event().wait()
                return {'messages': [message(3, 120), message(2, 110)]}
        history = SummaryHistory(Protocol(), pause=no_pause, snowluma=True)
        result = await asyncio.wait_for(history.backfill(100, 100, 130, interactive_timeout=.03), .5)
        self.assertEqual((result['reason'], result['pages'], result['rounds']), ('deadline', 1, 1))
        self.assertEqual({row['id'] for row in result['records']}, {'2', '3'})
        self.assertFalse(result['complete'])

    async def test_current_page_read_timeout_recovers_without_duplication(self):
        attempts = [0]
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                attempts[0] += 1
                if attempts[0] == 2: raise TimeoutError('timeout')
                return {'messages': [message(2, 110), message(1, 80)]}
        result = await SummaryHistory(Protocol(), pause=no_pause).backfill(100, 100, 130)
        self.assertTrue(result['complete']); self.assertEqual(len(result['records']), 2)

    async def test_deleted_cursor_uses_only_actual_neighbor_from_same_page(self):
        seen = []
        class Protocol:
            self_id = '10'; timeline = Timeline()
            async def api(self, action, params, **options):
                seq = params.get('message_seq'); seen.append(seq)
                if seq == 8: raise RuntimeError('message not found')
                if seq == 9: return {'messages': [message(9, 115, 9), message(7, 80, 7)]}
                return {'messages': [message(10, 120, 10), message(9, 115, 9), message(8, 110, 8)]}
        result = await SummaryHistory(Protocol(), pause=no_pause).backfill(100, 100, 130)
        self.assertTrue(result['complete']); self.assertIn(8, seen); self.assertIn(9, seen)

    async def test_merge_exclusive_end_and_preserve_reply_metadata(self):
        history = [{'id': '1', 'time': 100, 'text': '旧', 'replyId': 'q'}, {'id': '2', 'time': 130, 'text': '截止'}]
        captured = [{'id': '1', 'time': 100, 'text': '新'}]
        self.assertEqual(merge_records(history, captured, 100, 130), [{'id': '1', 'time': 100, 'text': '新', 'replyId': 'q'}])


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.config = Config(self.temp.name, environ={})
        self.records = [{'id': '1', 'time': time.time()-5, 'userId': '11', 'name': '甲', 'text': '明天测试记得准备演示'}, {'id': '2', 'time': time.time()-4, 'userId': '12', 'name': '乙', 'text': '我会带上演示设备'}]
        self.text = '💬 热门话题\n1. 演示准备\n参与者: 甲、乙\n甲提醒明天测试需要准备演示，乙表示会带设备。\n\n🏆 群友称号\n• 甲 - 提醒员 (INTP)\n发言1条，提醒准备。\n\n• 乙 - 准备员 (INTP)\n发言1条，提供设备。\n\n💬 群圣经\n1. "明天测试记得准备演示" —— 甲\n提醒同伴准备工作。'
        self.sent, self.calls = [], []
        outer = self
        class Protocol:
            self_id = '10'; timeline = Timeline()
            def status(self): return {'online': True}
            async def api(self, action, params, **kwargs): outer.sent.append((action, params)); return {'message_id': len(outer.sent)}
            async def send(self, key, text): outer.sent.append(('text', text)); return {'message_id': len(outer.sent)}
        class Model:
            async def chat(self, *args, **kwargs): outer.calls.append(kwargs); return outer.text
        self.protocol = Protocol()
        self.service = SummaryService(self.config, self.protocol, Model(), Memory(self.config.data_dir), {}, pause=no_pause)
        async def backfill(*args, **kwargs): return {'complete': True, 'records': outer.records}
        self.service.history.backfill = backfill

    async def asyncTearDown(self):
        await self.service.close(); self.temp.cleanup()

    async def test_success_only_after_forward_receipt_and_ack_is_job_specific(self):
        result = self.service.trigger([100]); self.assertEqual(self.service.progress.get(100)['status'], 'generating')
        self.assertEqual(self.service.trigger([100])['busy'], [100])
        await self.service.wait()
        progress = self.service.progress.get(100)
        self.assertEqual(progress['status'], 'success'); self.assertEqual(self.sent[0][0], 'send_group_forward_msg')
        self.assertTrue(self.calls[0]['unlimited'])
        self.assertFalse(self.service.progress.acknowledge(100, 'old'))
        self.assertTrue(self.service.progress.acknowledge(100, progress['jobId']))

    async def test_history_incomplete_does_not_call_model_or_publish(self):
        async def incomplete(*args, **kwargs): return {'complete': False, 'records': self.records}
        self.service.history.backfill = incomplete
        self.service.trigger([100]); await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'failed')
        self.assertFalse(self.calls); self.assertFalse(self.sent)

    async def test_count_report_uses_fixed_window_and_standard_forward_format(self):
        # 2026-01-02 00:00 in China falls between these two records.
        self.records[0]['time'], self.records[1]['time'] = 1767283199, 1767283200
        requests = []
        async def latest_count(group, count, **kwargs):
            requests.append((group, count, kwargs))
            return {'complete': True, 'reason': '', 'records': self.records}
        self.service.history.latest_count = latest_count
        prompts = []
        outer = self
        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append((prompt, messages[0]['content']))
                return outer.text
        self.service.model = Model()
        def daily_receipt(_):
            self.fail('A count report must not mark the scheduled day as delivered')
        self.service.schedule.before_send = daily_receipt
        options = dict(message_count=2, anchor_message_id=-123, anchor_time=1767283201)
        self.service.trigger([100], **options)
        self.assertEqual(self.service.trigger([100], **options)['busy'], [100])
        await self.service.wait()
        self.assertEqual(requests, [(100, 2, {'before_id': '-123', 'before_time': 1767283201.0})])
        self.assertEqual(self.service.progress.get(100)['status'], 'success')
        self.assertEqual(self.sent[0][0], 'send_group_forward_msg')
        blocks = [node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages']]
        self.assertIn('2026年01月01日 ~ 2026年01月02日', blocks[0])
        self.assertIn('消息总数: 2', blocks[1])
        for heading in ('💬 热门话题', '🏆 群友称号', '💬 群圣经'):
            self.assertTrue(any(heading in block for block in blocks))
        self.assertIn('请求之前最近 2 条消息', prompts[0][0])
        self.assertIn('[01-01 23:59]', prompts[0][1])
        self.assertIn('[01-02 00:00]', prompts[0][1])

    async def test_window_minutes_trigger_persists_progress_and_reads_exact_window(self):
        # Fixed China time 2026-12-12 01:00:00+08:00; 138 min window starts 2026-12-11 22:42:00+08:00.
        fixed_now = datetime.fromisoformat('2026-12-12T01:00:00+08:00').timestamp()
        self.service.now = lambda: fixed_now
        end = int(fixed_now)
        start = end - 138 * 60
        in_window = [
            {'id': '1', 'time': start, 'userId': '11', 'name': '甲', 'text': '窗口起点内第一条消息'},
            {'id': '2', 'time': start + 1800, 'userId': '12', 'name': '乙', 'text': '跨日窗口中间一条消息'},
            {'id': '3', 'time': end - 1, 'userId': '11', 'name': '甲', 'text': '窗口结束前最后一条'},
        ]
        out_of_window = [
            {'id': '0', 'time': start - 1, 'userId': '11', 'name': '甲', 'text': '早于窗口起点的消息'},
            {'id': '4', 'time': end, 'userId': '12', 'name': '乙', 'text': '等于截止秒的消息不应包含'},
        ]
        archive_calls, backfill_calls = [], []
        self.service.archive = type('Archive', (), {
            'read': staticmethod(lambda group, days_list: (archive_calls.append((group, days_list)), [in_window[0], out_of_window[0]])[1])
        })()
        async def backfill(group, req_start, req_end, count=0):
            backfill_calls.append((group, req_start, req_end, count))
            return {'complete': True, 'records': [in_window[1], in_window[2], out_of_window[1]]}
        self.service.history.backfill = backfill

        from koukou.summary_jobs import SummaryDeadline
        records, start_key, end_key, partial, window_range = await self.service.read_window_records(100, 138, SummaryDeadline(self.config), lambda: True)
        self.assertEqual([r['id'] for r in records], ['1', '2', '3'])
        self.assertEqual((start_key, end_key, partial, window_range), ('2026-12-11', '2026-12-12', False, '2026年12月11日 22:42 ~ 2026年12月12日 01:00'))
        self.assertEqual(archive_calls, [(100, ['2026-12-11', '2026-12-12'])])
        self.assertEqual(backfill_calls, [(100, start, end, 300)])

        prompts = []
        outer = self
        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append(prompt)
                return outer.text
        self.service.model = Model()
        self.records = in_window
        self.text = (
            '💬 热门话题\n1. 跨日窗口测试\n参与者: 甲、乙\n甲和乙在窗口内讨论。\n\n'
            '🏆 群友称号\n• 甲 - 测试员 (INTP)\n发言2条。\n\n• 乙 - 配合员 (INTP)\n发言1条。\n\n'
            '💬 群圣经\n1. "窗口起点内第一条消息" —— 甲\n第一条。'
        )
        result = self.service.trigger([100], window_minutes=138)
        job = result['progress'][0]
        self.assertEqual(job['window_minutes'], 138)
        self.assertEqual(job['days'], 1)
        await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'success')
        self.assertIn('最近 2 小时 18 分钟的群聊', prompts[0])
        title_2h = self.sent[0][1]['messages'][0]['data']['content'][0]['data']['text']
        self.assertIn('📅 2026年12月11日 22:42 ~ 2026年12月12日 01:00', title_2h)

        # Full-day rolling window (3d = 4320 minutes) must also include exact time range in title.
        self.sent.clear(); prompts.clear()
        self.service.trigger([100], window_minutes=4320)
        await self.service.wait()
        title_3d = self.sent[0][1]['messages'][0]['data']['content'][0]['data']['text']
        self.assertIn('📅 2026年12月9日 01:00 ~ 2026年12月12日 01:00', title_3d)
        self.assertIn('最近 3 天的群聊', prompts[0])

        # Calendar-day trigger (days=3, no window_minutes) uses read_day_records and keeps plain date title.
        self.sent.clear(); prompts.clear()
        day_records, d_start, d_end, d_partial, d_range = await self.service.read_day_records(100, 3, SummaryDeadline(self.config), lambda: True)
        self.assertEqual((d_start, d_end, d_partial, d_range), ('2026-12-10', '2026-12-12', False, None))
        self.assertEqual([r['id'] for r in day_records], ['0', '1', '2', '3'])
        day_result = self.service.trigger([100], days=3)
        self.assertNotIn('window_minutes', day_result['progress'][0])
        await self.service.wait()
        title_cal = self.sent[0][1]['messages'][0]['data']['content'][0]['data']['text']
        self.assertIn('📅 2026年12月10日 ~ 2026年12月12日', title_cal)
        self.assertNotIn('01:00', title_cal)

        with self.assertRaises(ValueError):
            self.service.trigger([100], window_minutes=0)
        with self.assertRaises(ValueError):
            self.service.trigger([100], window_minutes=30 * 24 * 60 + 1)

    def test_report_blocks_uses_window_range_only_when_provided(self):
        stats = summary_stats(self.records)
        with_range = report_blocks('2026-12-11', '2026-12-12', stats, self.text, self.records,
                                   window_range='2026年12月11日 22:42 ~ 2026年12月12日 01:00')
        self.assertIn('📅 2026年12月11日 22:42 ~ 2026年12月12日 01:00', with_range[0])
        without_range = report_blocks('2026-12-11', '2026-12-12', stats, self.text, self.records)
        self.assertIn('📅 2026年12月11日 ~ 2026年12月12日', without_range[0])
        self.assertNotIn(':', without_range[0])

    async def test_unverified_count_is_not_replaced_by_a_daily_report(self):
        async def latest_count(*args, **kwargs):
            return {'complete': False, 'reason': 'history_unverified', 'records': self.records}
        self.service.history.latest_count = latest_count
        self.service.trigger([100], message_count=100, anchor_message_id=123)
        await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'failed')
        self.assertFalse(self.calls)
        self.assertFalse(self.sent)

    async def test_count_report_discloses_snowluma_history_gaps(self):
        async def latest_count(*args, **kwargs):
            return {'complete': True, 'reason': '', 'records': self.records, 'missing': 3}
        self.service.history.latest_count = latest_count
        self.service.trigger([100], message_count=2, anchor_message_id=123)
        await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'success')
        blocks = [node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages']]
        self.assertIn('消息总数: 2', blocks[1])
        self.assertIn('3 条无法读取的记录', blocks[2])
        self.assertIn('已跳过', blocks[2])

    async def test_confirmed_count_shortfall_is_labeled(self):
        async def latest_count(*args, **kwargs):
            return {'complete': False, 'reason': 'history_exhausted', 'records': self.records}
        self.service.history.latest_count = latest_count
        self.service.trigger([100], message_count=100, anchor_message_id=123)
        await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'success')
        blocks = [node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages']]
        self.assertIn('消息总数: 2', blocks[1])
        self.assertIn('请求最近 100 条消息，可读取的历史只有 2 条', blocks[2])

    async def test_snowluma_partial_history_retries_and_only_publishes_verified_statistics(self):
        self.service.snowluma = True
        base_api = self.protocol.api
        async def api(action, params, **kwargs):
            if action == 'get_group_member_info':
                return {'user_id': 10, 'shut_up_timestamp': 0}
            if action == 'get_group_info':
                return {'group_id': 100, 'group_all_shut': 0}
            return await base_api(action, params, **kwargs)
        self.protocol.api = api
        self.text = self.text.replace('明天测试记得准备演示" —— 甲', '这句话并不存在" —— 甲')
        backfills = []
        async def incomplete(*args, **kwargs):
            backfills.append(args)
            return {'complete': False, 'records': self.records}
        self.service.history.backfill = incomplete
        self.service.trigger([100]); await self.service.wait()
        progress = self.service.progress.get(100)
        self.assertEqual(len(backfills), 3)
        self.assertEqual(progress['status'], 'success')
        self.assertTrue(progress['historyPartial'])
        self.assertEqual(progress['resultKind'], 'statistics')
        blocks = [node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages']]
        self.assertIn('部分历史', blocks[0])
        self.assertIn('统计版', blocks[0])
        self.assertTrue(any('未覆盖完整时段' in block for block in blocks))
        self.assertFalse(any('这句话并不存在' in block for block in blocks))

    async def test_uncertain_send_blocks_blind_new_generation(self):
        async def unknown(*args, **kwargs): self.sent.append('unknown'); return {}
        self.protocol.api = unknown
        self.service.trigger([100]); await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'failed')
        count = len(self.calls)
        self.service.trigger([100]); await self.service.wait()
        self.assertEqual(len(self.sent), 1); self.assertEqual(len(self.calls), count)

    async def test_dry_run_never_sends_and_failure_has_no_false_success(self):
        self.service.trigger([100], dry_run=True); await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'success'); self.assertFalse(self.sent)
        self.text = '缺少必要小节'
        self.service.trigger([100]); await self.service.wait()
        self.assertEqual(self.service.progress.get(100)['status'], 'failed'); self.assertFalse(self.sent)

    async def test_content_refusal_statistics_only_without_reposting_rejected_input(self):
        outer = self
        class Refused:
            async def chat(self, *args, **kwargs): outer.calls.append('refused'); raise ModelError('content_filter', 400)
        self.service.model = Refused()
        self.service.trigger([100]); await self.service.wait()
        self.assertEqual(self.calls, ['refused'])
        self.assertEqual(self.service.progress.get(100)['resultKind'], 'statistics')
        self.assertIn('统计版', self.sent[0][1]['messages'][0]['data']['content'][0]['data']['text'])

    async def test_solo_bot_topic_and_invented_quote_are_rejected(self):
        records = [{'userId': str(i%3+11), 'name': ['甲', '乙', '丙'][i%3], 'text': '实际多人讨论内容'+str(i), 'time': i+1} for i in range(60)]
        text = self.text.replace('参与者: 甲、乙', '参与者: 甲').replace('明天测试记得准备演示', '这句并没说过')
        quality = inspect_quality(text, records, summary_stats(records))
        self.assertTrue(any('单人' in issue for issue in quality['fatalIssues']))
        self.assertTrue(any('原话' in issue for issue in quality['fatalIssues']))

    async def test_complete_report_keeps_only_verified_quotes_after_failed_repair(self):
        self.config.values['SUMMARY_QUOTE_NOTE'] = '1'
        before_quotes, valid = self.text.split('💬 群圣经\n')
        self.text = (before_quotes + '💬 群圣经\n'
                     '1. "我会带上演示设备" —— 甲\n错误署名。\n\n'
                     + valid.replace('1.', '2.', 1) + '\n\n3. "缺少说话人的引文"')
        self.service.trigger([100])
        await self.service.wait()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.service.progress.get(100)['status'], 'success')
        self.assertEqual(self.service.progress.get(100)['resultKind'], 'full')
        nodes = self.sent[0][1]['messages']
        report = '\n'.join(node['data']['content'][0]['data']['text'] for node in nodes)
        self.assertIn('1. "明天测试记得准备演示" —— 甲', report)
        self.assertIn('未能核验的条目已省略', report)
        self.assertIn('演示准备', report)
        self.assertIn('准备员', report)
        self.assertNotIn('错误署名', report)
        self.assertNotIn('缺少说话人的引文', report)

    async def test_quote_only_fallback_cannot_recover_missing_sections(self):
        self.text = self.text.replace('明天测试记得准备演示" —— 甲', '虚构引文" —— 甲')
        stats = summary_stats(self.records)
        class Model:
            def __init__(self, text):
                self.text = text
            async def chat(self, *args, **kwargs):
                return self.text
        checked = await generate_checked(Model(self.text), 'prompt', [], self.records, stats, pause=no_pause, note_omissions=True)
        self.assertIn('本次选出的引文未通过核验', checked)
        self.assertNotIn('虚构引文', checked)
        incomplete = self.text.replace('🏆 群友称号', '没有群友称号')
        with self.assertRaisesRegex(ValueError, '总结修正后仍不完整'):
            await generate_checked(Model(incomplete), 'prompt', [], self.records, stats, pause=no_pause, note_omissions=True)

    async def test_interrupted_progress_is_explicit_on_restart(self):
        job = self.service.progress.start(100)
        restored = SummaryProgress(self.service.progress.file)
        self.assertEqual(restored.get(100)['status'], 'failed')
        self.assertEqual(restored.get(100)['stage'], 'interrupted')

    def _sample_records(self, count=32):
        users = [('11', '甲'), ('12', '乙'), ('13', '丙')]
        base = time.time() - 3600
        return [
            {
                'id': str(i + 1),
                'time': base + i * 10,
                'userId': users[i % 3][0],
                'name': users[i % 3][1],
                'text': f'第{i + 1}条群内讨论内容，关于演示安排和设备确认',
            }
            for i in range(count)
        ]

    def _sample_report(self, quotes_body):
        return (
            '💬 热门话题\n'
            '1. 演示安排\n'
            '参与者: 甲、乙、丙\n'
            '大家在群里逐条确认了演示安排、分工节奏以及需要提前准备的测试设备细节。\n\n'
            '🏆 群友称号\n'
            '• 甲 - 统筹官 (INTJ)\n'
            '发言11条，推进节奏。\n\n'
            '• 乙 - 落实员 (INTP)\n'
            '发言11条，跟进设备。\n\n'
            '• 丙 - 补位员 (ENFP)\n'
            '发言10条，补充提醒。\n\n'
            '💬 群圣经\n' + quotes_body
        )

    async def test_two_verified_quotes_with_large_sample_pass_without_retry_or_omission_note(self):
        records = self._sample_records(32)
        quotes = (
            f'1. "{records[0]["text"]}" —— 甲\n开场定调。\n\n'
            f'2. "{records[1]["text"]}" —— 乙\n及时接力。'
        )
        text = self._sample_report(quotes)
        kept, rejected = inspect_quotes(parse_summary_format(text)['blocks'], records, False, 3)
        self.assertEqual((len(kept), rejected), (2, 0))
        quality = inspect_quality(text, records, summary_stats(records))
        self.assertEqual(quality['min']['quotes'], 3)
        self.assertEqual(quality['quoteIssues'], [])
        self.assertTrue(quality['ok'])

        calls = []
        class Model:
            async def chat(self, *args, **kwargs):
                calls.append(1)
                return text
        checked = await generate_checked(Model(), 'prompt', [], records, summary_stats(records), pause=no_pause)
        self.assertEqual(len(calls), 1)
        self.assertIn(records[0]['text'], checked)
        self.assertIn(records[1]['text'], checked)
        self.assertNotIn('仅展示已核验', checked)

    def test_quote_policy_tiers(self):
        cases = [
            (0, False, (0, 0, 0)),
            (19, False, (1, 1, 2)),
            (20, False, (3, 3, 4)),
            (199, False, (3, 3, 4)),
            (200, False, (3, 4, 5)),
            (799, False, (3, 4, 5)),
            (800, False, (3, 5, 6)),
            (1999, False, (3, 5, 6)),
            (2000, False, (3, 6, 7)),
            (2500, True, (0, 0, 0)),
        ]
        for n, forward_only, expected in cases:
            got = quote_policy({'ordinaryCount': n, 'forwardOnly': forward_only, 'unrestricted': True})
            self.assertEqual((got['min'], got['target'], got['max']), expected, f'n={n}, forwardOnly={forward_only}')

    async def test_quotes_keep_three_to_seven_and_cap_eight_at_seven(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        names = ['甲', '乙', '丙']
        five_quotes = '\n\n'.join(
            f'{i + 1}. "{records[i]["text"]}" —— {names[i % 3]}\n点评{i + 1}。'
            for i in range(5)
        )
        five_text = self._sample_report(five_quotes)
        five_quality = inspect_quality(five_text, records, stats)
        self.assertEqual(five_quality['quotePolicy'], {'meaningful': 32, 'min': 3, 'target': 3, 'max': 4})
        self.assertEqual(five_quality['quoteIssues'], [])
        self.assertEqual(len(five_quality['verifiedQuotes']), 4)

        eight_quotes = '\n\n'.join(
            f'{i + 1}. "{records[i]["text"]}" —— {names[i % 3]}\n点评{i + 1}。'
            for i in range(8)
        )
        eight_text = self._sample_report(eight_quotes)
        kept, rejected = inspect_quotes(parse_summary_format(eight_text)['blocks'], records, False, 3, 4)
        self.assertEqual((len(kept), rejected), (4, 0))
        eight_quality = inspect_quality(eight_text, records, stats)
        self.assertEqual(eight_quality['quoteIssues'], [])
        self.assertEqual(eight_quality['rejectedQuotes'], 0)
        self.assertEqual(len(eight_quality['verifiedQuotes']), 4)

        calls = []
        class Model:
            async def chat(self, *args, **kwargs):
                calls.append(1)
                return eight_text
        checked = await generate_checked(Model(), 'prompt', [], records, stats, pause=no_pause)
        self.assertEqual(len(calls), 1)
        for i in range(4):
            self.assertIn(records[i]['text'], checked)
        for i in range(4, 8):
            self.assertNotIn(records[i]['text'], checked)
        self.assertNotIn('仅展示已核验', checked)

        large_records = self._sample_records(2000)
        large_stats = summary_stats(large_records)
        topic_body = '大家在群里围绕当前议题展开了充分讨论并依次核对了实施方案、排期节点、验证方式以及责任分工细节。' * 7
        large_topics = '\n\n'.join(
            f'{i + 1}. 议题{i + 1}\n参与者: 甲、乙、丙\n{topic_body}'
            for i in range(6)
        )
        large_quotes = '\n\n'.join(
            f'{i + 1}. "{large_records[i]["text"]}" —— {names[i % 3]}\n点评{i + 1}。'
            for i in range(8)
        )
        large_text = (
            f'💬 热门话题\n{large_topics}\n\n'
            '🏆 群友称号\n• 甲 - 统筹官 (INTJ)\n发言667条，推进节奏。\n\n'
            '• 乙 - 落实员 (INTP)\n发言667条，跟进设备。\n\n'
            '• 丙 - 补位员 (ENFP)\n发言666条，补充提醒。\n\n'
            f'💬 群圣经\n{large_quotes}'
        )
        large_quality = inspect_quality(large_text, large_records, large_stats)
        self.assertEqual(large_quality['quotePolicy'], {'meaningful': 2000, 'min': 3, 'target': 6, 'max': 7})
        self.assertEqual(large_quality['quoteIssues'], [])
        self.assertEqual(large_quality['rejectedQuotes'], 0)
        self.assertEqual(len(large_quality['verifiedQuotes']), 7)
        self.assertTrue(large_quality['ok'])

        large_calls = []
        class LargeModel:
            async def chat(self, *args, **kwargs):
                large_calls.append(1)
                return large_text
        large_checked = await generate_checked(LargeModel(), 'prompt', [], large_records, large_stats, pause=no_pause)
        self.assertEqual(len(large_calls), 1)
        for i in range(7):
            self.assertIn(large_records[i]['text'], large_checked)
        self.assertNotIn(large_records[7]['text'], large_checked)
        self.assertNotIn('仅展示已核验', large_checked)

    async def test_quote_cap_respects_tier(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        names = ['甲', '乙', '丙']
        six_quotes = '\n\n'.join(
            f'{i + 1}. "{records[i]["text"]}" —— {names[i % 3]}\n点评{i + 1}。'
            for i in range(6)
        )
        text = self._sample_report(six_quotes)
        quality = inspect_quality(text, records, stats)
        self.assertEqual(len(quality['verifiedQuotes']), 4)
        self.assertEqual(quality['quoteIssues'], [])
        self.assertEqual(quality['rejectedQuotes'], 0)

        class Model:
            async def chat(self, *args, **kwargs):
                return text
        checked = await generate_checked(Model(), 'prompt', [], records, stats, pause=no_pause)
        for i in range(4):
            self.assertIn(records[i]['text'], checked)
        for i in range(4, 6):
            self.assertNotIn(records[i]['text'], checked)
        self.assertNotIn('仅展示已核验', checked)

    def test_content_guide_and_prompt_include_tiered_quote_guidance(self):
        records_300 = self._sample_records(300)
        stats_300 = summary_stats(records_300)
        profile_300 = content_profile(records_300)
        guide_300 = format_content_guide(profile_300)
        self.assertIn('目标 4 条', guide_300)
        self.assertIn('3～5 条', guide_300)
        prompt_300 = build_prompt(self.config, 1, '2026-12-01', stats_300, profile_300)
        self.assertIn('目标 4 条', prompt_300)
        self.assertIn('3～5 条', prompt_300)
        self.assertNotIn('尽量列 3～7 条', prompt_300)

        forward_records = [{'id': '1', 'time': 100, 'userId': '11', 'name': '甲', 'text': '转发分享', 'forwards': [{'id': 'f1'}]}]
        forward_profile = content_profile(forward_records)
        self.assertTrue(forward_profile['forwardOnly'])
        forward_guide = format_content_guide(forward_profile)
        self.assertIn('群圣经留空', forward_guide)

    def test_quote_normalization_punctuation_spaces_fullwidth_and_ellipsis(self):
        records = [
            {'id': '1', 'time': 100, 'userId': '11', 'name': '甲', 'text': '今天下班一起去吃火锅吗！？真   的　好香'},
            {'id': '2', 'time': 101, 'userId': '12', 'name': '乙', 'text': '好呀，我带可乐。'},
            {'id': '3', 'time': 102, 'userId': '13', 'name': '丙', 'text': '明天下午两点在学校北门集合带好演示设备'},
        ]
        blocks = [
            '💬 群圣经',
            '1. "今天下班一起去吃火锅吗!\u200b？\u3000真的 好香！" —— 甲',
            '2. "好呀, 我带可乐!" —— 乙',
            '3. "明天下午两点……带好演示设备" —— 丙',
            '4. "明天下午两点...带好演示设备" —— 丙',
            '5. "明天……演示设备" —— 丙',
        ]
        kept, rejected = inspect_quotes(blocks, records, False, 3)
        self.assertEqual(len(kept), 4)
        self.assertEqual(rejected, 1)
        self.assertNotIn('明天……演示设备', '\n'.join(kept))

    def test_quote_author_allows_emoji_and_short_name_without_wrong_attribution(self):
        records = [
            {'id': '1', 'time': 100, 'userId': '21', 'name': '星河🍥', 'text': '今晚代码必须一次通过测试'},
            {'id': '2', 'time': 101, 'userId': '22', 'name': '阿伟（摸鱼中）', 'text': '需求又改了三遍救命'},
        ]
        blocks = [
            '💬 群圣经',
            '1. "今晚代码必须一次通过测试" —— 星河',
            '2. "今晚代码必须一次通过测试" —— 星河✨',
            '3. "需求又改了三遍救命" —— 阿伟',
            '4. "需求又改了三遍救命" —— 星河',
        ]
        kept, rejected = inspect_quotes(blocks, records, False, 3)
        self.assertEqual(len(kept), 3)
        self.assertEqual(rejected, 1)
        self.assertEqual(kept[0], '1. "今晚代码必须一次通过测试" —— 星河')
        self.assertEqual(kept[1], '2. "今晚代码必须一次通过测试" —— 星河✨')
        self.assertEqual(kept[2], '3. "需求又改了三遍救命" —— 阿伟')

    async def test_fabricated_quote_rejected_and_triggers_omission_note(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        quotes = (
            f'1. "{records[0]["text"]}" —— 甲\n第一句。\n\n'
            f'2. "{records[1]["text"]}" —— 乙\n第二句。\n\n'
            '3. "这句完全不存在于记录中" —— 甲\n编造句。'
        )
        text = self._sample_report(quotes)
        quality = inspect_quality(text, records, stats)
        self.assertEqual(quality['rejectedQuotes'], 1)
        self.assertEqual(len(quality['verifiedQuotes']), 2)
        self.assertIn(UNVERIFIED_QUOTE, quality['quoteIssues'])

        calls = []
        class Model:
            async def chat(self, *args, **kwargs):
                calls.append(1)
                return text
        checked = await generate_checked(Model(), 'prompt', [], records, stats, pause=no_pause, note_omissions=True)
        self.assertEqual(len(calls), 2)
        self.assertIn(records[0]['text'], checked)
        self.assertIn(records[1]['text'], checked)
        self.assertNotIn('这句完全不存在于记录中', checked)
        self.assertIn('仅展示已核验的原话，未能核验的条目已省略。', checked)

    async def test_plain_note_block_in_quotes_section_not_counted_as_rejected(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        quotes = (
            '以下为本期精选原话：\n\n'
            f'1. "{records[0]["text"]}" —— 甲\n第一句。\n\n'
            f'2. "{records[1]["text"]}" —— 乙\n第二句。'
        )
        text = self._sample_report(quotes)
        kept, rejected = inspect_quotes(parse_summary_format(text)['blocks'], records, False, 3)
        self.assertEqual((len(kept), rejected), (2, 0))
        kept2, rejected2 = inspect_quotes(['💬 群圣经', '普通说明文字不计入拒绝', *kept], records, False, 3)
        self.assertEqual((len(kept2), rejected2), (2, 0))

        quality = inspect_quality(text, records, stats)
        self.assertEqual(quality['quoteIssues'], [])
        self.assertEqual(quality['rejectedQuotes'], 0)

        calls = []
        class Model:
            async def chat(self, *args, **kwargs):
                calls.append(1)
                return text
        checked = await generate_checked(Model(), 'prompt', [], records, stats, pause=no_pause)
        self.assertEqual(len(calls), 1)
        self.assertNotIn('仅展示已核验', checked)

    async def test_rejected_quote_silently_omitted_by_default(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        partial_text = self._sample_report(
            f'1. "{records[0]["text"]}" —— 甲\n第一句。\n\n'
            '2. "这句完全不存在于记录中" —— 甲\n编造句。'
        )
        all_rejected_text = self._sample_report('1. "这句完全不存在于记录中" —— 甲\n编造句。')
        class Model:
            def __init__(self, output):
                self.output = output
            async def chat(self, *args, **kwargs):
                return self.output
        checked = await generate_checked(Model(partial_text), 'prompt', [], records, stats, pause=no_pause)
        self.assertIn(records[0]['text'], checked)
        self.assertNotIn('这句完全不存在于记录中', checked)
        self.assertNotIn('仅展示已核验', checked)
        self.assertNotIn('本次选出的引文未通过核验', checked)

        checked_none = await generate_checked(Model(all_rejected_text), 'prompt', [], records, stats, pause=no_pause)
        self.assertNotIn('这句完全不存在于记录中', checked_none)
        self.assertNotIn('仅展示已核验', checked_none)
        self.assertNotIn('本次选出的引文未通过核验', checked_none)

        before_quotes, valid = self.text.split('💬 群圣经\n')
        self.text = before_quotes + '💬 群圣经\n1. "虚构引文" —— 甲\n编造。\n\n' + valid.replace('1.', '2.', 1)
        self.service.trigger([100])
        await self.service.wait()
        report = '\n'.join(node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages'])
        self.assertIn('1. "明天测试记得准备演示" —— 甲', report)
        self.assertNotIn('虚构引文', report)
        self.assertNotIn('未能核验的条目已省略', report)
        self.assertNotIn('仅展示已核验', report)

    async def test_note_omissions_true_restores_omission_note(self):
        records = self._sample_records(32)
        stats = summary_stats(records)
        partial_text = self._sample_report(
            f'1. "{records[0]["text"]}" —— 甲\n第一句。\n\n'
            '2. "这句完全不存在于记录中" —— 甲\n编造句。'
        )
        all_rejected_text = self._sample_report('1. "这句完全不存在于记录中" —— 甲\n编造句。')
        class Model:
            def __init__(self, output):
                self.output = output
            async def chat(self, *args, **kwargs):
                return self.output
        checked = await generate_checked(Model(partial_text), 'prompt', [], records, stats, pause=no_pause, note_omissions=True)
        self.assertIn('仅展示已核验的原话，未能核验的条目已省略。', checked)

        checked_none = await generate_checked(Model(all_rejected_text), 'prompt', [], records, stats, pause=no_pause, note_omissions=True)
        self.assertIn('本次选出的引文未通过核验，已省略。', checked_none)

        self.config.values['SUMMARY_QUOTE_NOTE'] = 'true'
        before_quotes, valid = self.text.split('💬 群圣经\n')
        self.text = before_quotes + '💬 群圣经\n1. "虚构引文" —— 甲\n编造。\n\n' + valid.replace('1.', '2.', 1)
        self.service.trigger([100])
        await self.service.wait()
        report = '\n'.join(node['data']['content'][0]['data']['text'] for node in self.sent[0][1]['messages'])
        self.assertIn('仅展示已核验的原话，未能核验的条目已省略。', report)

    def test_quote_matching_ignores_media_placeholders_and_markdown_links(self):
        records = [
            {'id': '1', 'time': 100, 'userId': '11', 'name': '甲', 'text': '今晚发布准备好了 [表情:doge] [图片] [语音]'},
            {'id': '2', 'time': 101, 'userId': '12', 'name': '乙', 'text': '先看下这个文档吧'},
            {'id': '3', 'time': 102, 'userId': '13', 'name': '丙', 'text': '细节在 [项目文档](https://example.com/doc) 里写清楚了'},
            {'id': '4', 'time': 103, 'userId': '14', 'name': '丁', 'text': '[图片] 记得提前测试一下'},
        ]
        blocks = [
            '💬 群圣经',
            '1. "今晚发布准备好了" —— 甲\n原记录带占位符。',
            '2. "先看下这个文档吧 [表情:微笑] [图片]" —— 乙\n引文带占位符。',
            '3. "细节在 [项目文档](https://example.com/doc) 里写清楚了" —— 丙\n包含链接语法。',
            '4. "记得提前测试一下 [链接](https://example.com/x)" —— 丁\n引文带链接。',
            '5. "细节在里写清楚了" —— 丙\n跳过记录中的链接也匹配。',
            '6. "[图片]" —— 丁\n纯图片占位符不通过。',
            '7. "[合并聊天记录]" —— 甲\n禁止占位符不通过。',
        ]
        kept, rejected = inspect_quotes(blocks, records, False, 1, 7)
        self.assertEqual((len(kept), rejected), (5, 2))
        self.assertIn('[表情:微笑] [图片]', kept[1])
        self.assertIn('[项目文档](https://example.com/doc)', kept[2])
        self.assertIn('[链接](https://example.com/x)', kept[3])

    def test_rejected_quotes_logged_as_warnings(self):
        long_quote = '甲' * 120 + '乙' * 120
        records = [{'id': '1', 'time': 100, 'userId': '11', 'name': '甲', 'text': '今天正常讨论项目安排'}]
        blocks = [
            '💬 群圣经',
            f'1. "{long_quote}" —— 甲',
            '2. "今天正常讨论项目安排" —— 不存在的人',
            '3. "[合并聊天记录]" —— 甲',
            '4. "[图片]" —— 甲',
            '5. "缺少说话人的引文"',
        ]
        with self.assertLogs('koukou.summary.quotes', level='WARNING') as captured:
            kept, rejected = inspect_quotes(blocks, records, False, 1, 7)
        self.assertEqual((len(kept), rejected), (0, 5))
        self.assertEqual(len(captured.output), 5)
        self.assertIn('未匹配到原话', captured.output[0])
        self.assertIn('署名：甲', captured.output[0])
        self.assertIn('甲' * 120 + '乙' * 80, captured.output[0])
        self.assertNotIn('乙' * 81, captured.output[0])
        self.assertIn('署名未知', captured.output[1])
        self.assertIn('署名：不存在的人', captured.output[1])
        self.assertIn('含占位符', captured.output[2])
        self.assertIn('含占位符', captured.output[3])
        self.assertIn('格式不匹配', captured.output[4])


if __name__ == '__main__': unittest.main()
