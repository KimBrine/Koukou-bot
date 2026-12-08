from itertools import product
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from aiohttp import ServerDisconnectedError

from koukou.member_mbti import Evidence, HISTORY_TIMEOUT, MemberMbti, event_context, evidence_rows, peer_context, request_target, read_guess, read_type, read_jp, read_tf, jp_decision, tf_decision, semantic_target
from koukou.models import ModelQueueTimeout


def guess_payload(kind, *, reason='经常先比较方案，再说明自己的选择', quotes=None):
    dimensions = {}
    for index, (axis, choice) in enumerate(zip(('EI', 'SN', 'TF', 'JP'), kind), 1):
        dimensions[axis] = {
            'choice': choice,
            'support': [index],
            'counter': [],
        }
    return {'dimensions': dimensions, 'reason': reason, 'quotes': [] if quotes is None else quotes}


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
        self.assertEqual(request_target('生成 [@110011] 的MBTI'), (True, '[@110011]'))
        self.assertEqual(request_target('做一份 [@110011] 的 MBTI'), (True, '[@110011]'))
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
            return json.dumps(guess_payload('INTP'), ensure_ascii=False)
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
        self.assertEqual(value.count('本轮引用了 1 条支持线索，但没有可公开引用的原话。'), 4)

    async def test_peer_baseline_is_separate_and_type_pass_breaks_default(self):
        before = 1767283200
        target = [{'id': f't{i}', 'time': before-i, 'userId': '7',
                   'text': f'我最近在尝试不同的表达方式，也会主动接住大家的话题{i}'} for i in range(1, 7)]
        peers = [{'id': f'p{i}', 'time': before-20-i, 'userId': str(8 + i),
                  'text': '群友自己的具体聊天内容'} for i in range(1, 5)]
        calls = []
        async def chat(prompt, messages, **options):
            calls.append((prompt, messages))
            if prompt.startswith('你是群聊人格观察者'):
                return 'ENFP，更关注可能性，也比群友更主动表达自己的感受。'
            if prompt.startswith('只判断 JP 一个轴'):
                return '{"j":0,"p":2}'
            return json.dumps(guess_payload('ENFP'), ensure_ascii=False)
        checker = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: target + peers))
        value = await checker.infer(100, '7', before_id='command', before_time=before,
                                    current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('ENFP', value)
        self.assertEqual(len(calls), 4)
        self.assertIn(target[0]['text'], [item['text'] for item in json.loads(calls[3][1][0]['content'])])
        self.assertIn('群友A', calls[3][1][1]['content'])
        self.assertNotIn('群友自己的具体聊天内容', json.dumps(calls[3][1][0], ensure_ascii=False))
        self.assertEqual(read_type('{"type":"ENFP","reason":"更关注群友互动中的可能性"}'),
                         ('ENFP', '更关注群友互动中的可能性'))
        self.assertEqual(read_type('ISTJ，先核对事实再安排下一步')[0], 'ISTJ')
        self.assertEqual(read_type('I N F P。相比群友更关注内心感受')[0], 'INFP')
        self.assertEqual(read_type('I N T P')[0], 'INTP')
        self.assertEqual(read_jp('{"j":2,"p":1}'), (2, 1))
        self.assertIsNone(read_jp('{"j":2}'))
        self.assertEqual(read_tf('{"t":2,"f":1}'), (2, 1))
        self.assertIsNone(read_tf('{"t":2}'))
        self.assertEqual(jp_decision(2, 1), 'J')
        self.assertEqual(jp_decision(0, 2), 'P')
        self.assertEqual(jp_decision(1, 1, fallback='P'), 'P')
        self.assertEqual(jp_decision(0, 0, fallback='J'), 'J')
        self.assertEqual(tf_decision(2, 1), 'T')
        self.assertEqual(tf_decision(0, 2), 'F')
        self.assertEqual(tf_decision(1, 1, fallback='F'), 'F')

    async def test_weak_axis_falls_back_to_type_hint(self):
        before = 1767283200
        target = [{'id': f't{i}', 'time': before-i, 'userId': '7',
                   'text': f'我最近在尝试不同的表达方式，也会主动接住大家的话题{i}'} for i in range(1, 7)]
        peers = [{'id': f'p{i}', 'time': before-20-i, 'userId': str(8 + i),
                  'text': '群友自己的具体聊天内容'} for i in range(1, 5)]
        async def chat(prompt, messages, **options):
            if prompt.startswith('你是群聊人格观察者'):
                return 'ENFP，更关注可能性，也比群友更主动表达自己的感受。'
            if prompt.startswith('只判断 JP 一个轴'):
                return '{"j":0,"p":0}'
            if prompt.startswith('只判断 TF 一个轴'):
                return '{"t":0,"f":0}'
            return json.dumps(guess_payload('ENFP'), ensure_ascii=False)
        checker = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: target + peers))
        value = await checker.infer(100, '7', before_id='command', before_time=before,
                                    current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('ENFP', value)
        self.assertNotIn('?（证据不足）', value)
        self.assertNotIn('ENF?', value)

    def test_event_context_keeps_target_and_neighbour_responses(self):
        before = 1767283200
        rows = [
            {'id': 'a', 'time': before-30, 'userId': '8', 'name': '甲', 'text': '这个方案具体怎么安排？'},
            {'id': 'b', 'time': before-20, 'userId': '7', 'name': '目标', 'text': '我先把时间定下来，再整理名单。'},
            {'id': 'c', 'time': before-10, 'userId': '9', 'name': '乙', 'text': '那就按你说的推进。'},
        ]
        text = event_context(rows, '7', before-100, before, 'command')
        self.assertIn('目标：我先把时间定下来', text)
        self.assertIn('群友：这个方案具体怎么安排', text)
        self.assertIn('群友：那就按你说的推进', text)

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
            result = guess_payload('INTP', reason='喜欢先拆解问题再做小规模验证', quotes=[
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
            ])
            result['dimensions']['EI']['support'] = [1, 7, 8, 9]
            result['dimensions']['SN']['support'] = [2, 5]
            result['dimensions']['TF']['support'] = [2, 3]
            return json.dumps(result, ensure_ascii=False)
        checker = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: captured))
        answer = await checker.infer(100, '7', before_id='command', before_time=before,
                                     current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('💬 群员圣经', answer)
        labels = ('I（内向）· 引用依据 4 条支持 / 0 条相反',
                  'N（直觉）· 引用依据 2 条支持 / 0 条相反',
                  'T（思考）· 引用依据 2 条支持 / 0 条相反',
                  'P（知觉）· 引用依据 1 条支持 / 0 条相反')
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
                self.assertNotIn('request_budget', options)
                self.assertEqual(options['queue_timeout'], 15)
                self.assertEqual(options['reasoning_effort'], 'high')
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

    def test_all_sixteen_types_round_trip_in_axis_order(self):
        evidence = [Evidence(f'合成证据{i}', '', i) for i in range(4)]
        for letters in product('EI', 'SN', 'TF', 'JP'):
            kind = ''.join(letters)
            with self.subTest(kind=kind):
                payload = guess_payload(kind)
                payload['dimensions'] = dict(reversed(list(payload['dimensions'].items())))
                self.assertEqual(read_guess(json.dumps(payload), evidence), (kind, payload['reason'], {}))
                parsed = read_guess(json.dumps(payload), evidence, with_evidence=True)
                self.assertEqual((parsed[0], parsed[1], parsed[2]), (kind, payload['reason'], {}))
                self.assertEqual({letter: value['support'] for letter, value in parsed[3].items()},
                                 {letter: 1 for letter in kind})

    def test_null_choice_or_missing_axis_rejects_the_assessment(self):
        evidence = [Evidence(f'合成证据{i}', '', i) for i in range(4)]
        payload = guess_payload('ESFJ')
        payload['dimensions']['EI']['choice'] = None
        self.assertIsNone(read_guess(json.dumps(payload), evidence))

        payload['dimensions'].pop('EI')
        self.assertIsNone(read_guess(json.dumps(payload), evidence))

    def test_empty_support_keeps_letter_and_drops_its_quote(self):
        evidence = [Evidence(f'合成发言{i}', f'合成发言{i}', i) for i in range(1, 5)]
        payload = guess_payload('ESFJ', quotes=[
            {'letter': 'S', 'index': 2, 'comment': '举出实际例子再交流'},
        ])
        payload['dimensions']['SN']['support'] = []
        self.assertEqual(read_guess(json.dumps(payload), evidence), ('ESFJ', payload['reason'], {}))

    def test_invalid_evidence_indices_reject_the_assessment(self):
        evidence = [Evidence(f'合成证据{i}', '', i) for i in range(4)]
        for field, indices in (
            ('support', [True]), ('support', [0]), ('support', [5]), ('support', [1, 1]),
            ('support', ['1']), ('support', [1.0]), ('support', [1, 2, 3, 4, 5]),
            ('support', 1), ('counter', [5]), ('counter', [1]),
        ):
            with self.subTest(field=field, indices=indices):
                payload = guess_payload('ESFJ')
                payload['dimensions']['EI'][field] = indices
                self.assertIsNone(read_guess(json.dumps(payload), evidence))

    def test_quote_requires_support_for_the_same_dimension(self):
        evidence = [Evidence(f'合成发言{i}', f'合成发言{i}', i) for i in range(1, 5)]
        valid = '举出实际例子再交流'
        payload = guess_payload('ESFJ', quotes=[
            {'letter': 'E', 'index': 2, 'comment': '这条支持其他维度'},
            {'letter': 'E', 'index': 3, 'comment': '这条属于反面证据'},
            {'letter': 'S', 'index': 2, 'comment': valid},
        ])
        payload['dimensions']['EI']['counter'] = [3]
        self.assertEqual(read_guess(json.dumps(payload), evidence),
                         ('ESFJ', payload['reason'], {'S': (evidence[1], valid)}))

    def test_never_forwards_unvalidated_type_or_private_quote(self):
        evidence = [Evidence(f'合成证据{i}', '', i) for i in range(4)]
        self.assertIsNone(read_guess('{"type":"INTP","reason":"旧版格式"}', evidence))
        self.assertIsNone(read_guess(json.dumps(guess_payload('ESTX')), evidence))
        self.assertIsNone(read_guess(json.dumps(guess_payload('ESTJ', reason='他说「具体原话」')), evidence))

    def test_read_type_handles_axis_breakdown_trailing_code_and_quotes(self):
        split_json = json.dumps({'EI': 'i', 'SN': 'n', 'TF': 't', 'JP': 'j', 'reason': '先独自整理后再收束结论'}, ensure_ascii=False)
        self.assertEqual(read_type(split_json), ('INTJ', '先独自整理后再收束结论'))
        breakdown = 'E：主动组织话题。\nN：偏爱抽象类比。\nT：重视一致标准。\nJ：会先定下计划。'
        self.assertEqual(read_type(breakdown), ('ENTJ', ''))
        trailing = 'I：倾向先独自整理。\nS：注重具体步骤。\nT：看重逻辑依据。\nP：随情况灵活调整。\n\nINFP'
        self.assertEqual(read_type(trailing), ('INFP', ''))
        long_reason = '偏好结合具体经历做长线拆解，常借“自嘲式”表达带出想法，在讨论中也更重前后逻辑是否自洽而非一时附和'
        parsed = read_type(json.dumps({'type': 'INTP', 'reason': long_reason}, ensure_ascii=False))
        self.assertEqual(parsed, ('INTP', long_reason.replace('“', '').replace('”', '')))

    def test_single_weak_evidence_does_not_flip_jp_or_tf_and_meta_is_filtered(self):
        self.assertEqual(jp_decision(1, 0, fallback='P'), 'J')
        self.assertEqual(jp_decision(0, 1, fallback='J'), 'P')
        self.assertEqual(jp_decision(1, 0, fallback='P', min_evidence=2), 'P')
        self.assertEqual(tf_decision(1, 0, fallback='F'), 'T')
        self.assertEqual(tf_decision(0, 1, fallback='T'), 'F')
        self.assertEqual(tf_decision(1, 0, fallback='F', min_evidence=2), 'F')
        self.assertEqual(tf_decision(2, 1, fallback='F'), 'T')
        before = 1767283200
        rows = [
            {'id': '1', 'time': before - 50, 'userId': '7', 'text': '我不是e吗，大家觉得呢'},
            {'id': '2', 'time': before - 45, 'userId': '7', 'text': '好了现在是E了哈哈'},
            {'id': '3', 'time': before - 40, 'userId': '7', 'text': '我是E人还是I人呢'},
            {'id': '4', 'time': before - 35, 'userId': '7', 'text': '💬 群员圣经\n1. E（外向）· 引用依据 3 条支持 / 0 条相反'},
            {'id': '5', 'time': before - 30, 'userId': '7', 'text': '• 示例群友 - 称号 (ISTJ) 发言45条，平均13.6字'},
            {'id': '6', 'time': before - 25, 'userId': '7', 'text': '@所有人 周五团建活动通知，无论你性格外向还是慢热都可以参加'},
            {'id': '7', 'time': before - 20, 'userId': '7', 'text': '我先把明天的实验记录核对一遍再决定要不要改方案'},
            {'id': '8', 'time': before - 10, 'userId': '8', 'text': '我也觉得先把数据核对完比较稳妥'},
        ]
        ev = evidence_rows(rows, '7', before - 100, before, 'cmd')
        self.assertEqual([item.text for item in ev], ['我先把明天的实验记录核对一遍再决定要不要改方案'])
        self.assertEqual(peer_context(rows, '7', before - 100, before, 'cmd'), '')

    def test_nonstrict_read_guess_truncates_extra_indices_and_preserves_quote_index(self):
        evidence = [Evidence(f'合成发言{i}', f'合成发言{i}', i) for i in range(1, 8)]
        payload = guess_payload('INTJ', reason='偏好“先独立整理”，再给出明确步骤与执行边界', quotes=[
            {'letter': 'I', 'index': 6, 'comment': '先自己消化再表达'},
        ])
        payload['dimensions']['EI']['support'] = [1, 2, 3, 4, 5, 6]
        payload['dimensions']['EI']['counter'] = [6, 7]
        self.assertIsNone(read_guess(json.dumps(payload), evidence))
        parsed = read_guess(json.dumps(payload), evidence, with_evidence=True, strict=False)
        self.assertIsNotNone(parsed)
        kind, reason, quotes, counts = parsed
        self.assertEqual(kind, 'INTJ')
        self.assertNotIn('“', reason)
        self.assertEqual(counts['I'], {'support': 4, 'counter': 1})
        self.assertEqual(quotes['I'][0].text, '合成发言6')
        broken = json.dumps(guess_payload('INTJ'), ensure_ascii=False).replace('"counter": []', '"counter": [2')
        self.assertIsNone(read_guess(broken, evidence))
        repaired = read_guess(broken, evidence, with_evidence=True, strict=False)
        self.assertIsNotNone(repaired)
        self.assertEqual(repaired[0], 'INTJ')

    async def test_full_span_passed_to_early_passes_and_partial_mismatch_keeps_matching_quotes(self):
        before = 1767283200
        target = [{'id': f't{i}', 'time': before - 250000 + i * 3600, 'userId': '7',
                   'text': f'第{i}条独立发言，讨论不同话题的具体安排和想法'} for i in range(1, 51)]
        peers = [{'id': f'p{i}', 'time': before - 20 - i, 'userId': str(8 + i),
                  'text': '群友自己的普通聊天记录样本'} for i in range(1, 5)]
        seen_type_inputs = []

        async def chat(prompt, messages, **options):
            if prompt.startswith('你是群聊人格观察者'):
                seen_type_inputs.append(messages[0]['content'])
                return json.dumps({'type': 'ENFP', 'reason': '初判偏好探索与交流'}, ensure_ascii=False)
            if prompt.startswith('只判断 JP 一个轴'):
                return '{"j":0,"p":0,"choice":"?"}'
            if prompt.startswith('只判断 TF 一个轴'):
                return '{"t":2,"f":0,"choice":"T"}'
            payload = guess_payload('ENFP', reason='新版四阶段一致理由', quotes=[
                {'letter': 'E', 'index': 1, 'comment': '主动展开交流'},
                {'letter': 'F', 'index': 3, 'comment': '照顾他人感受'},
            ])
            return json.dumps(payload, ensure_ascii=False)

        checker = MemberMbti(None, None, history=SimpleNamespace(),
                             archive=SimpleNamespace(read=lambda *_: target + peers))
        result = await checker.infer(100, '7', before_id='cmd', before_time=before,
                                     current=lambda: True, model=SimpleNamespace(chat=chat))
        self.assertIn('第1条独立发言', seen_type_inputs[0])
        self.assertIn('第50条独立发言', seen_type_inputs[0])
        self.assertIn('我会猜 ENTP', result)
        self.assertNotIn('初判偏好探索与交流', result)
        self.assertIn('主动展开交流', result)
        self.assertNotIn('照顾他人感受', result)
