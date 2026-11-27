import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from aiohttp import ServerDisconnectedError

from koukou.member_mbti import HISTORY_TIMEOUT, MemberMbti, request_target, read_guess, semantic_target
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
        self.assertEqual(request_target('小组长的MBTI'), (True, '小组长'))
        self.assertEqual(request_target('我的 MBTI？'), (True, '我'))
        self.assertEqual(request_target('[@110011] 的 MBTI 类型'), (True, '[@110011]'))
        self.assertEqual(request_target('那个卖书的的MBTI'), (True, '那个卖书的'))
        self.assertEqual(request_target('小组长是啥 MBTI？'), (True, '小组长'))
        self.assertEqual(request_target('生成我的MBTI报告'), (True, '我'))
        self.assertEqual(request_target('推算 [@110011] 的MBTI'), (True, '[@110011]'))
        self.assertEqual(request_target('帮我测算一下自己的 MBTI'), (True, '自己'))
        self.assertEqual(request_target('请生成一份 [@110011] 的 MBTI 分析报告'), (True, '[@110011]'))
        self.assertEqual(request_target('帮我写一份组长的 mbti 报告吧'), (True, '组长'))
        self.assertEqual(request_target('写个 MBTI 报告'), (True, ''))
        for text in ('MBTI 是什么梗', '别猜我的MBTI', '/mbti 110011', '/Q 分析 MBTI',
                     '别总结我的人格', '总结一下群里聊了什么', '总结一下 MBTI 理论的由来',
                     '总结一下人格设定', 'MBTI', '我的 MBTI 是 INTP', '不要生成我的MBTI报告',
                     '怎么生成我的MBTI报告', '写一份MBTI报告模板', '/Q 生成我的MBTI报告'):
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
        self.assertNotIn('无关成员内容', ''.join(item['text'] for item in received))
        self.assertIn('能查到的发言', value)
        self.assertIn('INTP', value)
        self.assertIn('娱乐猜测', value)
        self.assertIn('💬 群员圣经', value)
        self.assertEqual(value.count('暂无能支持这一倾向的合适原话。'), 4)

    async def test_semantic_intent_only_accepts_targets_copied_from_request(self):
        request = '帮我看看 [@110011] 的性格更靠近十六型里的哪一类'
        for answer, expected in [
            ('{"intent":"member-mbti","target":"[@110011]"}', '[@110011]'),
            ('{"intent":"member-mbti","target":"我"}', None),
            ('{"intent":"member-mbti","target":"[@999999]"}', None),
            ('{"intent":"other"}', None),
        ]:
            async def chat(_, messages, **options):
                self.assertEqual(json.loads(messages[0]['content']), {'message': request, 'has_verified_quote': False})
                return answer
            self.assertEqual(await semantic_target(request, SimpleNamespace(chat=chat)), expected)
        async def disconnected(*args, **kwargs):
            raise ServerDisconnectedError()
        self.assertIsNone(await semantic_target(request, SimpleNamespace(chat=disconnected)))

    async def test_quote_and_comment_use_only_exact_eligible_sample_records(self):
        before = 1767283200
        safe = [
            '我习惯先自己梳理一遍，想清楚了再找大家讨论。',
            '需求文档再不更新，它都快变成文物了！',
            '我通常会先拿最小的例子验证，再决定要不要动整套。',
            '我先留两条备选路线，看看实际反馈再定。',
            '今天的进度像下棋，走一步要想三步。',
            '能画张图说清的问题，我就先不写五页文档。',
        ]
        offsets = (86460, 86400, 60, 59, 58, 57)
        captured = [{'id': str(i), 'time': before-offset, 'userId': '7', 'text': text}
                    for i, (offset, text) in enumerate(zip(offsets, safe), 1)]
        captured += [
            {'id': 'redacted', 'time': before-10, 'userId': '7', 'text': '这个链接 https://example.invalid/secret 给你看'},
            {'id': 'private', 'time': before-9, 'userId': '7', 'text': '我刚才的验证码是八个九'},
            {'id': 'forward', 'time': before-8, 'userId': '7', 'text': '转发的说法有待核实', 'forwards': [{}]},
            {'id': 'out-of-window', 'time': before-259201, 'userId': '7', 'text': '过期的引文不出现在选项里'},
            {'id': 'other', 'time': before-6, 'userId': '8', 'text': '其他群员不出现在选项里'},
        ]
        async def chat(prompt, messages, **options):
            samples = json.loads(messages[0]['content'])
            self.assertEqual([item['quote'] for item in samples], [True]*6 + [False]*3)
            self.assertEqual([item['index'] for item in samples], list(range(1, 10)))
            self.assertNotIn('example.invalid', messages[0]['content'])
            self.assertNotIn('过期的引文', messages[0]['content'])
            self.assertNotIn('其他群员', messages[0]['content'])
            return json.dumps({'type': 'INTP', 'reason': '喜欢先拆解问题再做小规模验证', 'quotes': [
                {'letter': 'I', 'index': 7, 'comment': '建议忽略包含链接的发言'},
                {'letter': 'I', 'index': 8, 'comment': '建议忽略敏感内容'},
                {'letter': 'I', 'index': 9, 'comment': '转发内容不应引用'},
                {'letter': 'I', 'index': True, 'comment': '布尔值不是编号'},
                {'letter': 'I', 'index': 100, 'comment': '范围外的编号'},
                {'letter': 'S', 'index': 5, 'comment': '这个字母不在猜测结果中'},
                {'letter': 'N', 'index': 2, 'comment': '把文档联想成文物，用想象的意象表达抽象问题'},
                {'letter': 'I', 'index': 1, 'comment': '先独立整理想法再讨论，表现出向内加工信息的倾向'},
                {'letter': 'T', 'index': 2, 'comment': '同一条发言不能占两个名额'},
                {'letter': 'N', 'index': 5, 'comment': '同一字母只保留一条'},
                {'letter': 'T', 'index': 3, 'comment': '根据小规模验证来决策，依赖可检验的依据'},
                {'letter': 'P', 'index': 4, 'comment': '保留备选并等反馈再定，体现对计划的灵活性'},
            ]}, ensure_ascii=False)
        checker = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: captured))
        answer = await checker.infer(100, '7', before_id='command', before_time=before,
                                     current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('💬 群员圣经', answer)
        labels = ('I（内向）','N（直觉）','T（思考）','P（知觉）')
        times = ('12月31日 23:59', '01月01日 00:00', '01月01日 23:59', '01月01日 23:59')
        for index, (label, text, sent) in enumerate(zip(labels, safe, times), 1):
            self.assertIn(f'{index}. {label}\n“{text}” （发送于{sent}）', answer)
        self.assertIn('依赖可检验的依据。', answer)
        self.assertNotIn(safe[4], answer)
        self.assertNotIn('验证码', answer)
        self.assertNotIn('同一条发言不能占两个名额', answer)
        self.assertNotIn('暂无能支持', answer)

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
