from unittest import IsolatedAsyncioTestCase

from koukou.messages import Timeline
from koukou.summary_history import SummaryHistory


def message(sequence, *, ident=None, timestamp=100, author=11):
    return {
        'group_id': 100, 'message_id': ident if ident is not None else -sequence,
        'message_seq': sequence, 'time': timestamp, 'user_id': author,
        'sender': {'nickname': '群成员'}, 'message': f'消息 {sequence}',
    }


class HistoryProtocol:
    self_id = '10'

    def __init__(self, pages):
        self.timeline = Timeline()
        self.pages = iter(pages)
        self.calls = []

    async def api(self, action, params, **options):
        if action != 'get_group_msg_history':
            raise AssertionError(action)
        self.calls.append(params)
        page = next(self.pages)
        if isinstance(page, Exception):
            raise page
        if page is None:
            self.timeline.end()
            return {'messages': []}
        return {'messages': page}


class LatestCountTests(IsolatedAsyncioTestCase):
    async def test_snowluma_keeps_older_same_second_and_skips_command_and_self(self):
        api = HistoryProtocol([
            [message(10), message(13), message(11), message(12, author=10)],
            [message(8), message(9), message(10)],
        ])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-12, before_time=100)
        self.assertTrue(report['complete'])
        self.assertEqual([r['id'] for r in report['records']], ['-10', '-11'])
        self.assertEqual(api.calls, [{'group_id': 100, 'count': 20, 'message_id': -12, 'reverse_order': True}])

    async def test_counting_across_pages_keeps_boundary_overlap_once(self):
        api = HistoryProtocol([
            [message(13), message(11), message(12, author=10)],
            [message(9), message(10), message(11), message(11)],
        ])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 3, before_id=-13, before_time=100)
        self.assertTrue(report['complete'])
        self.assertEqual([r['id'] for r in report['records']], ['-9', '-10', '-11'])
        self.assertEqual([c.get('message_id') for c in api.calls], [-13, -11])

    async def test_snowluma_retries_unseen_command_from_latest_head(self):
        api = HistoryProtocol([
            [], [message(19), message(20), message(21), message(22)],
        ])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-21, before_time=100)
        self.assertTrue(report['complete'])
        self.assertEqual([r['id'] for r in report['records']], ['-19', '-20'])
        self.assertEqual([c.get('message_id') for c in api.calls], [-21, None])

    async def test_generic_onebot_finds_command_then_pages_using_sequence(self):
        api = HistoryProtocol([
            [message(9), message(10), message(11)],
            [message(7), message(8), message(9)],
        ])
        report = await SummaryHistory(api).latest_count(100, 2, before_id=-10, before_time=100)
        self.assertTrue(report['complete'])
        self.assertEqual([r['id'] for r in report['records']], ['-8', '-9'])
        self.assertEqual(api.calls[1]['message_seq'], 9)
        self.assertTrue(api.calls[1]['reverseOrder'])

    async def test_gap_and_missing_anchor_are_distinct_from_verified_shortfall(self):
        # SnowLuma drops QQ null-roam rows, so a missing sequence is unavailable
        # history rather than evidence that the cached page is stale. Walk past
        # the hole and keep filling the requested readable count.
        api = HistoryProtocol([[message(10), message(8)], [message(7), message(6)]])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-10, before_time=100)
        self.assertTrue(report['complete'])
        self.assertEqual(report['missing'], 1)
        self.assertEqual([r['id'] for r in report['records']], ['-7', '-8'])
        api = HistoryProtocol([[message(9)], [message(7, timestamp=99), message(8, timestamp=99)]])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-10, before_time=100)
        self.assertEqual(report['reason'], 'anchor_missing')
        self.assertEqual(report['records'], [])
        api = HistoryProtocol([[message(1), message(2), message(3)]])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 3, before_id=-3, before_time=100)
        self.assertFalse(report['complete'])
        self.assertEqual(report['reason'], 'history_exhausted')
        self.assertEqual([r['id'] for r in report['records']], ['-1', '-2'])

    async def test_failure_and_reconnect_do_not_verify_history(self):
        api = HistoryProtocol([[message(10), message(9)], RuntimeError('历史暂不可读')])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-10, before_time=100)
        self.assertFalse(report['complete'])
        self.assertEqual(report['reason'], 'api_failed')
        api = HistoryProtocol([[message(10), message(9)], None])
        report = await SummaryHistory(api, snowluma=True).latest_count(100, 2, before_id=-10, before_time=100)
        self.assertFalse(report['complete'])
        self.assertEqual(report['reason'], 'connection_changed')
        self.assertEqual(report['records'], [])
