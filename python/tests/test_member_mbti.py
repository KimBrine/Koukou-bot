import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from aiohttp import ServerDisconnectedError

from koukou.member_mbti import HISTORY_TIMEOUT, MemberMbti, request_target, read_guess
from koukou.models import ModelQueueTimeout


class MemberMbtiTests(unittest.IsolatedAsyncioTestCase):
    def test_natural_language_parsing(self):
        self.assertEqual(request_target('帮我猜下 [@110011] 的 MBTI'), (True, '[@110011]'))
        self.assertEqual(request_target('你觉得小洁的MBTI是什么？'), (True, '小洁'))
        self.assertEqual(request_target('帮我推测一下我的MBTI'), (True, '我'))
        self.assertEqual(request_target('总结一下 [@110011] 的人格'), (True, '[@110011]'))
        self.assertEqual(request_target('总结 MBTI'), (True, ''))
        self.assertEqual(request_target('能不能总结一下别离的性格特点？'), (True, '别离'))
        self.assertEqual(request_target('帮我概括下本人的 MBTI 类型'), (True, '本人'))
        self.assertEqual(request_target('帮我分析一下我自己的人格'), (True, '我自己'))
        for text in ('MBTI 是什么梗', '别猜我的MBTI', '/mbti 110011', '/Q 分析 MBTI',
                     '别总结我的人格', '总结一下群里聊了什么', '总结一下 MBTI 理论的由来',
                     '总结一下人格设定'):
            self.assertFalse(request_target(text)[0])

    async def test_recency_author_filter_dedup_and_redaction(self):
        received = []
        before = 1767283200
        base = [{'id': str(i), 'time': before-i, 'userId': '7',
                 'text': f'我愿意先比较不同的方案，再选更合适的路线{i}'} for i in range(1, 8)]
        extras = [
            {'id':'outside', 'time':before-259201, 'userId':'7', 'text':'过期内容'},
            {'id':'future', 'time':before+1, 'userId':'7', 'text':'未来内容'},
            {'id':'other', 'time':before-1, 'userId':'8', 'text':'无关成员内容'},
            {'id':'command', 'time':before-1, 'userId':'7', 'text':'这条请求不能作为发言证据'},
            {'id':'image', 'time':before-1, 'userId':'7', 'text':'[图片][合并聊天记录]'},
            {'id':'alias', 'time':before-1, 'userId':'7', 'text':'总结一下 [@25] 的人格'},
        ]
        async def backfill(group, start, end, **limits):
            self.assertEqual((group, start, end), (100, before-259200, before))
            self.assertEqual(limits['interactive_timeout'], HISTORY_TIMEOUT)
            return {'records': base + extras, 'complete':False, 'reason':'deadline'}
        async def chat(prompt, messages, **options):
            received.extend(json.loads(messages[0]['content']))
            return '{"type":"INTP","reason":"经常先比较方案，再说明自己的选择"}'
        checker = MemberMbti(None, None, history=SimpleNamespace(backfill=backfill),
                             archive=SimpleNamespace(read=lambda *_: base[:1]))
        value = await checker.infer(100, '7', before_id='command', before_time=before,
                                    current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertEqual(len(received), 7)
        self.assertNotIn('无关成员内容', ''.join(received))
        self.assertIn('能查到的发言', value)
        self.assertIn('INTP', value)
        self.assertIn('娱乐猜测', value)

    async def test_sufficient_archive_skips_qq_and_reports_model_disconnect(self):
        before = 1767283200
        captured = [{'id': str(i), 'time': before-i, 'userId': '7',
                     'text': f'我会先比较这几种不同的方案，然后解释原因{i}'} for i in range(1, 7)]
        async def backfill(*args, **kwargs):
            self.fail('Sufficient local evidence should bypass QQ history')
        async def chat(prompt, messages, **options):
            self.assertEqual(len(json.loads(messages[0]['content'])), 6)
            raise ServerDisconnectedError()
        checker = MemberMbti(None, None, history=SimpleNamespace(backfill=backfill),
                             archive=SimpleNamespace(read=lambda *_: captured))
        result = await checker.infer(100, '7', before_id='command', before_time=before,
                                     current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('模型连接异常', result)

    async def test_pins_configured_timeout_and_distinguishes_queue_from_generation(self):
        before = 1767283200
        captured = [{'id': str(i), 'time': before-i, 'userId': '7',
                     'text': f'我整理了几套不同的备选方案并对比了利弊{i}'} for i in range(1, 7)]
        logger = Mock()
        service = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: captured), logger=logger)
        for error, expected in [(ModelQueueTimeout('private error'), '排队超时'),
                                (TimeoutError('private error'), '模型生成超时')]:
            async def chat(prompt, messages, **options):
                self.assertEqual(options['request_budget'], 120)
                self.assertEqual(options['queue_timeout'], 15)
                options['timing']('排队', .5, 0)
                raise error
            proxy = SimpleNamespace(snapshot=Mock(return_value=SimpleNamespace(timeout=120, chat=chat)))
            result = await service.infer(100, '7', before_id='command', before_time=before,
                                         current=lambda: True, model=proxy)
            self.assertIn(expected, result)
            proxy.snapshot.assert_called_once_with()
        self.assertEqual(logger.warning.call_count, 2)
        self.assertNotIn('private error', repr(logger.mock_calls))

    async def test_insufficient_evidence_never_calls_the_model(self):
        async def backfill(*args, **kwargs):
            return {'records': [], 'complete':True}
        async def chat(*args, **kwargs):
            self.fail('Insufficient history must not reach model')
        checker = MemberMbti(None, None, history=SimpleNamespace(backfill=backfill),
                             archive=SimpleNamespace(read=lambda *_: []))
        result = await checker.infer(100, '7', before_id=1, before_time=1767283200,
                                     current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('发言太少', result)

    def test_never_forwards_unvalidated_type_or_private_quote(self):
        self.assertIsNone(read_guess('{"type":"XXXX","reason":"测试数据"}'))
        self.assertIsNone(read_guess('{"type":"INTP","reason":"他说「具体原话」"}'))
        self.assertIsNone(read_guess('{"type":null,"reason":""}'))
