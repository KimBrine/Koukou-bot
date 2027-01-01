from itertools import product
import json
import random
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import ServerDisconnectedError

from koukou.bot import Bot
from koukou.config import Config
from koukou.member_mbti import (
    AXES, HISTORY_TIMEOUT, Evidence, MemberMbti, _quotes, _render, _sample, evidence_rows,
    read_guess, request_target, semantic_target,
)
from koukou.memory import Memory
from koukou.messages import Timeline
from koukou.models import ModelError, ModelQueueTimeout


BEFORE = 1767283200
MESSAGES = [
    '我习惯先自己梳理一遍，想清楚了再找大家讨论。',
    '需求文档再不更新，它都快变成文物了！',
    '我通常会先拿最小的例子验证，再决定要不要动整套。',
    '我先留两条备选路线，看看实际反馈再定。',
    '今天的进度像下棋，走一步要想三步。',
    '能画张图说清的问题，我就先不写五页文档。',
]
COMMENTS = [
    '先自己消化再表达，开口时草稿已经打好了',
    '一个比喻就把写文档的人送进了博物馆',
    '先拿小样试试，能不能复现才是关键',
    '给备选方案多留一个座，没准还能上场',
]


def records(messages=MESSAGES):
    return [{'id': str(i), 'time': BEFORE-500+i, 'userId': '7', 'text': text}
            for i, text in enumerate(messages, 1)]


def guess_payload(kind='INTP'):
    result = {'title': '带着草稿看文物', 'reason': '别人还在等文档，这位已经准备替它写展签了'}
    for index, (axis, choice) in enumerate(zip(AXES, kind), 1):
        result[axis] = {choice: [index], axis.replace(choice, ''): [],
                        'choice': choice, 'comment': COMMENTS[index-1]}
    return result


async def infer(rows, chat, *, current=lambda: True, seed=17, onebot=None):
    archive = SimpleNamespace(read=lambda *_: rows)
    history = SimpleNamespace(backfill=AsyncMock(side_effect=AssertionError('Unexpected history request')))
    checker = MemberMbti(None, onebot, history=history, archive=archive, rng=random.Random(seed))
    return await checker.infer(100, '7', before_id='command', before_time=BEFORE, current=current,
                               model=SimpleNamespace(chat=chat))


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
        self.assertIn('INTP', value)
        self.assertIn('娱乐猜测', value)
        self.assertIn('💬 群员圣经', value)
        self.assertEqual(len(value.split('\n\n')), 5)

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

    async def test_one_pass_with_anonymous_peers_and_real_conversation_links(self):
        target = records()
        target[1]['replyId'] = 'a'
        peers = [
            {'id': 'a', 'time': BEFORE-500, 'userId': '42', 'name': '路人姓名', 'text': '文档更新了吗'},
            {'id': 'b', 'time': BEFORE-490, 'userId': '43', 'text': '这段真该写进展签', 'replyId': '2'},
            {'id': 'c', 'time': BEFORE-4500, 'userId': '44', 'text': '上个话题已经过去很久了'},
            {'id': 'd', 'time': BEFORE-495, 'userId': '45', 'text': '机器人自己的消息'},
        ]
        chat = AsyncMock(return_value=json.dumps(guess_payload()))
        answer = await infer(target + peers, chat, onebot=SimpleNamespace(self_id='45'))
        chat.assert_awaited_once()
        prompt, messages = chat.await_args.args
        self.assertFalse(any(''.join(chars) in prompt for chars in product(*AXES)))
        self.assertGreater(chat.await_args.kwargs['temperature'], .2)
        self.assertEqual([r['text'] for r in json.loads(messages[0]['content'])], MESSAGES)
        context = json.loads(messages[1]['content'])
        self.assertEqual(context['匿名对照']['目标']['有效发言'], len(target))
        self.assertIn(['群友A', '被目标引用', 2, '文档更新了吗'], context['对话片段（编号指目标发言）'])
        self.assertIn(['群友B', '引用目标', 2, '这段真该写进展签'], context['对话片段（编号指目标发言）'])
        self.assertNotIn('上个话题', str(context['对话片段（编号指目标发言）']))
        for forbidden in ('路人姓名', '机器人自己的消息', 'userId', 'replyId'):
            self.assertNotIn(forbidden, str(messages))
        self.assertNotIn('文档更新了吗', answer)
        self.assertIn('我会猜 INTP', answer)

    def test_chronological_sampling_spans_the_window_and_varies_with_the_seed(self):
        items = [Evidence(str(i), '', i) for i in range(900)]
        a = _sample(items, 96, random.Random(1))
        b = _sample(items, 96, random.Random(2))
        self.assertNotEqual(a, b)
        self.assertEqual(a, _sample(items, 96, random.Random(1)))
        self.assertEqual(_sample(a, 96, random.Random(2)), a)
        for sample in (a, b):
            self.assertEqual(len(set(sample)), 96)
            self.assertEqual((sample[0], sample[-1]), (items[0], items[-1]))
            self.assertTrue(all(0 < y.sent_at - x.sent_at <= 20 for x, y in zip(sample, sample[1:])))

    async def test_question_order_varies_but_the_report_follows_the_model_choices(self):
        orders = set()
        for seed in (4, 7, 12):
            chat = AsyncMock(return_value=json.dumps(guess_payload('ISFJ')))
            answer = await infer(records(), chat, seed=seed)
            shape = json.loads(chat.await_args.args[0].splitlines()[-1])
            order = tuple(k for k in shape if k in AXES)
            self.assertCountEqual(order, AXES)
            orders.add(order)
            for axis in AXES:
                self.assertEqual(shape[axis], {axis[0]: [], axis[1]: [], 'choice': '', 'comment': ''})
            self.assertIn('我会猜 ISFJ', answer)
            self.assertEqual([card.splitlines()[-1] for card in answer.split('\n\n')[1:]],
                             [comment + '。' for comment in COMMENTS])
        self.assertGreater(len(orders), 1)

    async def test_three_brief_captions_can_support_four_different_observations(self):
        rows = records(['https://example.invalid/1（我先自己捋捋）',
                        'www.example.invalid/2：这个像旧文物',
                        'b23.tv/demo，先验证再看情况'])
        payload = guess_payload()
        payload['JP']['P'] = [3]
        chat = AsyncMock(return_value=json.dumps(payload))
        answer = await infer(rows, chat)
        samples = json.loads(chat.await_args.args[1][0]['content'])
        self.assertEqual(len(samples), 3)
        self.assertNotIn('example.invalid', str(samples))
        self.assertNotIn('发送于', answer)
        for comment in COMMENTS:
            self.assertIn(comment, answer)

    async def test_an_entire_window_of_short_link_captions_still_gets_four_comments(self):
        rows = records([
            'https://example.invalid/watch?a=1，我先自己捋一下',
            '拿这个想象一下 www.example.invalid/2',
            'b23.tv/demo。先比一下两个组的成本',
            '咱们明天再看 t.cn/link',
            'https://example.invalid/only',
            '[@123456789][图片]',
        ])
        chat = AsyncMock(return_value=json.dumps(guess_payload()))
        answer = await infer(rows, chat)
        samples = json.loads(chat.await_args.args[1][0]['content'])
        self.assertEqual(len(samples), 4)
        self.assertIn('我先自己捋一下', samples[0]['text'])
        self.assertTrue(all(not r['quote'] for r in samples))
        for bad in ('http', 'example.invalid', 'b23.tv', 't.cn/', '123456789'):
            self.assertNotIn(bad, str(samples) + answer)
        self.assertNotIn('发送于', answer)
        self.assertEqual(len(answer.split('\n\n')), 5)
        self.assertEqual(answer.count(' · 01月01日'), 4)
        for comment in COMMENTS:
            self.assertIn(comment, answer)

    async def test_only_links_and_attachments_are_not_evidence(self):
        chat = AsyncMock()
        archive = SimpleNamespace(read=lambda *_: records(['https://example.invalid/abc', '[图片]'] * 10))
        history = SimpleNamespace(backfill=AsyncMock(return_value={'records': [], 'reason': 'done'}))
        checker = MemberMbti(None, None, history=history, archive=archive)
        reply = await checker.infer(1, '7', before_id=1, before_time=BEFORE, current=lambda: True,
                                    model=SimpleNamespace(chat=chat))
        self.assertIn('发言太少', reply)
        chat.assert_not_awaited()

    async def test_quote_and_comment_use_only_exact_eligible_sample_records(self):
        rows = records()
        for row, offset in zip(rows, (86460, 86400, 60, 59, 58, 57)):
            row['time'] = BEFORE-offset
        rows.extend([
            {'id': 'url', 'time': BEFORE-11, 'userId': '7', 'text': '有链接 https://example.invalid/secret 给你看'},
            {'id': 'private', 'time': BEFORE-10, 'userId': '7', 'text': '我刚才的验证码是八个九'},
            {'id': 'forward', 'time': BEFORE-9, 'userId': '7', 'text': '别人的话不能当证据', 'forwards': [{}]},
            {'id': 'secret', 'time': BEFORE-6, 'userId': '9', 'text': '这是我的银行卡'},
        ])
        chat = AsyncMock(return_value=json.dumps(guess_payload()))
        answer = await infer(rows, chat)
        samples = json.loads(chat.await_args.args[1][0]['content'])
        self.assertEqual([r['quote'] for r in samples], [True]*6 + [False])
        self.assertEqual([r['index'] for r in samples], list(range(1, 8)))
        self.assertIn('💬 群员圣经', answer)
        self.assertEqual(len(answer.split('\n\n')), 5)
        times = ('12月31日 23:59', '01月01日 00:00', '01月01日 23:59', '01月01日 23:59')
        for text, sent, comment in zip(MESSAGES, times, COMMENTS):
            self.assertIn(f'“{text}” （发送于{sent}）\n{comment}。', answer)
        for forbidden in ('example.invalid', '验证码', '银行卡', '别人的话不能当证据'):
            self.assertNotIn(forbidden, answer + str(chat.await_args))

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
        items = evidence_rows(records(), '7', BEFORE-600, BEFORE, 'command')
        for letters in product(*AXES):
            kind = ''.join(letters)
            with self.subTest(kind=kind):
                payload = dict(reversed(list(guess_payload(kind).items())))
                parts = read_guess(json.dumps(payload), items)
                self.assertEqual(''.join(parts[axis].letter for axis in AXES), kind)
                answer = _render(parts)
                self.assertIn(f'我会猜 {kind}', answer)
                self.assertEqual(answer.count('发送于'), 4)
                self.assertNotIn('证据不足', answer)

    def test_invalid_or_unsafe_fields_do_not_discard_other_dimensions(self):
        items = evidence_rows(records(), '7', BEFORE-600, BEFORE, 'command')
        for field, bad in [
            ('choice', None), ('choice', 'J'), ('choice', '?'), ('choice', 'EI'), ('choice', ['I']),
            ('I', []), ('I', 1), ('I', [True]), ('I', [0]), ('I', [1.0]), ('I', ['1']), ('I', [7]),
            ('E', [1]), ('comment', '包含某个验证码信息'), ('comment', '联系我 123456789'),
            ('comment', '<think>秘密</think>正常介绍不提供'),
            ('comment', 'https://example.invalid'), ('comment', '实在没法判断这个维度'),
            ('comment', '暂无可公开引用的原话'), ('comment', '本轮无可公开的支持原话'), ('comment', ''),
        ]:
            with self.subTest(field=field, bad=bad):
                payload = guess_payload()
                payload['EI'][field] = bad
                parts = read_guess(json.dumps(payload), items)
                self.assertNotIn('EI', parts)
                self.assertTrue({'SN', 'TF', 'JP'} <= parts.keys())
        for value in ('', 'null', '[1]', '{"type":"INTP","reason":"无效"}', '{"EI":', '非结构化结果'):
            self.assertFalse(set(AXES) & read_guess(value, items).keys())

    def test_quotes_are_distinct_and_only_from_the_selected_side(self):
        items = evidence_rows(records(), '7', BEFORE-600, BEFORE, 'command')
        payload = guess_payload()
        payload['EI']['I'] = [2, 1, 1, 3, 4]
        payload['EI']['E'] = [3]
        payload['EI']['quote'] = '模型自己编造的原话'
        payload['SN']['N'] = [2]
        parts = read_guess('\x60\x60\x60json\n' + json.dumps(payload) + '\n\x60\x60\x60', items)
        self.assertEqual(_quotes(parts), tuple(items[:4]))
        answer = _render(parts)
        self.assertNotIn('模型自己编造的原话', answer)
        self.assertEqual(answer.count('发送于'), 4)
        payload['EI']['I'] = [2]
        answer = _render(read_guess(json.dumps(payload), items))
        self.assertEqual(answer.count('发送于'), 3)
        self.assertEqual(answer.count(MESSAGES[1]), 1)
        self.assertNotIn(MESSAGES[0], answer)
        for text in COMMENTS:
            self.assertIn(text, answer)

    async def test_repair_only_missing_axes_and_keep_original_evidence_indices(self):
        initial = guess_payload()
        initial['SN']['N'] = [999]
        initial.pop('JP')
        fixed = guess_payload('ESTP')
        fixed['title'] = '不该替换之前的称号'
        fixed['EI']['comment'] = '这个点评也不应该替换之前的'
        chat = AsyncMock(side_effect=[json.dumps(initial), json.dumps(fixed)])
        rows = records() + [{'id': 'peer', 'userId': '8', 'time': BEFORE-492, 'text': '其他群员的独立发言'}]
        answer = await infer(rows, chat)
        first, second = chat.await_args_list
        self.assertEqual(first.args[1][:1], second.args[1])
        self.assertEqual(len(first.args[1]), 2)
        self.assertTrue(second.args[0].endswith('SN、JP'))
        self.assertNotIn('不该替换', answer)
        self.assertIn(initial['title'], answer)
        self.assertIn('我会猜 ISTP', answer)
        self.assertEqual(len(answer.split('\n\n')), 5)
        for comment in COMMENTS:
            self.assertIn(comment, answer)

    async def test_duplicate_comment_and_placeholder_get_targeted_repair(self):
        initial = guess_payload()
        initial['SN']['comment'] = initial['EI']['comment']
        initial['TF']['comment'] = '本轮没有可公开引用的原话'
        fixed = {'SN': {'choice': 'n', 'index': 2, 'comment': COMMENTS[1]},
                 'TF': {'choice': 'T', 'index': 3, 'comment': COMMENTS[2]}}
        chat = AsyncMock(side_effect=[json.dumps(initial), json.dumps(fixed)])
        answer = await infer(records(), chat)
        self.assertTrue(chat.await_args.args[0].endswith('SN、TF'))
        self.assertEqual(answer.count('发送于'), 4)
        for comment in COMMENTS:
            self.assertEqual(answer.count(comment), 1)

    async def test_flat_initial_response_and_repair_with_multiple_indices(self):
        # A flat response can repeat "choice" and "comment" at the same level.
        # Never guess their association with a dimension from the JSON key order.
        flat = '{"E":[],"I":[1],"choice":"I","comment":"第一段","S":[],"N":[2],"choice":"N","comment":"第二段"}'
        repair = {axis: {'choice': letter, 'index': [i, i, 0, i + 2], 'comment': COMMENTS[i-1]}
                  for i, (axis, letter) in enumerate(zip(AXES, 'INTP'), 1)}
        chat = AsyncMock(side_effect=[flat, json.dumps(repair)])
        answer = await infer(records(), chat)
        self.assertEqual(chat.await_count, 2)
        self.assertIn('我会猜 INTP', answer)
        self.assertEqual(answer.count('发送于'), 4)
        for comment, original in zip(COMMENTS, MESSAGES):
            self.assertIn(comment, answer)
            self.assertIn(original, answer)

    def test_repair_indices_must_still_support_the_chosen_side(self):
        items = evidence_rows(records(), '7', BEFORE-600, BEFORE, 'command')
        entry = {'choice': 'I', 'comment': COMMENTS[0], 'E': [1]}
        for index in (True, '1', [True, 2.0, -1, 0, 7, '2', [2]], [1], None):
            with self.subTest(index=index):
                parts = read_guess(json.dumps({'EI': {**entry, 'index': index}}), items)
                self.assertNotIn('EI', parts)
        parts = read_guess(json.dumps({'EI': {**entry, 'index': [1, 3, 2, 3]}}), items)
        self.assertEqual(parts['EI'].examples, (items[2], items[1]))

    async def test_group_request_delivers_five_nodes_with_four_complete_comments(self):
        with tempfile.TemporaryDirectory() as path:
            config = Config(path, environ={'WHITELIST_GROUPS': '200000002'})
            protocol = SimpleNamespace(self_id='200000010', timeline=Timeline(now=lambda: BEFORE),
                                       api=AsyncMock(return_value={'message_id': 9}), send=AsyncMock())
            protocol.timeline.begin()
            chat = AsyncMock(return_value=json.dumps(guess_payload()))
            ordinary = AsyncMock(side_effect=AssertionError('Must not fall through to ordinary chat'))
            bot = Bot(config, protocol, Memory(config.data_dir), model=SimpleNamespace(chat=ordinary),
                      mbti_model=SimpleNamespace(chat=chat))
            rows = records([text + ' https://example.invalid/x' if i < 2 else text
                            for i, text in enumerate(MESSAGES)])
            bot.member_mbti.archive = SimpleNamespace(read=lambda *_: rows)
            event = {'post_type': 'message', 'message_type': 'group', 'group_id': 200000002,
                     'user_id': 7, 'message_id': 99, 'time': BEFORE, 'message': [
                         {'type': 'at', 'data': {'qq': protocol.self_id}},
                         {'type': 'text', 'data': {'text': '帮我猜一下我的 MBTI'}},
                     ]}
            protocol.timeline.receive(event)
            await bot.handle(event)
            chat.assert_awaited_once()
            ordinary.assert_not_awaited()
            protocol.api.assert_awaited_once()
            protocol.send.assert_not_awaited()
            action, params = protocol.api.await_args.args
            self.assertEqual(action, 'send_group_forward_msg')
            self.assertEqual(params['group_id'], event['group_id'])
            texts = [node['data']['content'][0]['data']['text'] for node in params['messages']]
            self.assertEqual(len(texts), 5)
            self.assertIn('我会猜 INTP', texts[0])
            self.assertIn('带着草稿看文物', texts[0])
            self.assertNotIn('example.invalid', str(texts))
            self.assertEqual(str(texts).count('发送于'), 2)
            for line, comment in zip(texts[1:], COMMENTS):
                self.assertIn(comment, line)

    async def test_retry_malformed_json_without_replaying_model_output(self):
        chat = AsyncMock(side_effect=['非结构化且不可信的回答', json.dumps(guess_payload())])
        answer = await infer(records(), chat)
        self.assertEqual(chat.await_count, 2)
        self.assertIn('我会猜 INTP', answer)
        self.assertNotIn('非结构化', str(chat.await_args) + answer)

    async def test_one_broken_json_field_preserves_the_other_verified_sections(self):
        original = json.dumps(guess_payload(), ensure_ascii=False)
        # A missing opening quote on a key was observed in an otherwise complete response.
        broken = original.replace('"choice": "N"', 'choice": "N"')
        fix = {'SN': {'choice': 'N', 'index': 2, 'comment': COMMENTS[1]}}
        chat = AsyncMock(side_effect=[broken, json.dumps(fix)])
        answer = await infer(records(), chat)
        self.assertTrue(chat.await_args.args[0].endswith('SN'))
        self.assertEqual(answer.count('发送于'), 4)
        self.assertIn('我会猜 INTP · 带着草稿看文物', answer)
        for comment in COMMENTS:
            self.assertIn(comment, answer)
        items = evidence_rows(records(), '7', BEFORE-600, BEFORE, 'command')
        truncated = original[:original.index(COMMENTS[3]) + 8]
        parts = read_guess(truncated, items)
        self.assertEqual(set(parts) & set(AXES), {'EI', 'SN', 'TF'})

    async def test_provider_rejection_is_not_confused_with_missing_evidence(self):
        for code, status, expected in [('DataInspectionFailed', 400, '内容检查'),
                                       ('content_filter', 400, '内容检查'),
                                       ('bad_request', 400, '没有接受'),
                                       ('rate_limit', 429, '限流')]:
            with self.subTest(code=code):
                chat = AsyncMock(side_effect=ModelError(code + ' private detail', status))
                answer = await infer(records(), chat)
                chat.assert_awaited_once()
                self.assertIn(expected, answer)
                self.assertNotIn('private detail', answer)
                self.assertNotIn('发言太少', answer)
                self.assertNotIn('群员圣经', answer)

    async def test_failed_repair_never_sends_half_a_report(self):
        partial = guess_payload()
        partial.pop('JP')
        partial.pop('SN')
        chat = AsyncMock(return_value=json.dumps(partial))
        answer = await infer(records(), chat)
        self.assertEqual(chat.await_count, 2)
        self.assertNotIn('群员圣经', answer)
        self.assertNotIn('INTP', answer)
        self.assertNotIn('\n\n', answer)
        self.assertNotIn(MESSAGES[0], answer)

    async def test_cancelled_request_does_not_trigger_a_repair(self):
        chat = AsyncMock(return_value='{}')
        answer = await infer(records(), chat, current=lambda: not chat.await_count)
        self.assertEqual(answer, '')
        chat.assert_awaited_once()

    def test_meta_and_pasted_reports_are_not_personality_evidence(self):
        rows = records([
            '我不是e吗，大家觉得呢',
            '好了现在是E了哈哈',
            '我是E人还是I人呢',
            '💬 群员圣经\n1. E（外向）· 引用依据 3 条支持 / 0 条相反',
            '• 示例群友 - 称号 (ISTJ) 发言45条，平均13.6字',
            '@所有人 周五团建活动通知，无论你性格外向还是慢热都可以参加',
            '我会猜 ISTP · 草稿回收员',
            '我会猜 I N F P · 称号在这里',
            '3. F（情感） · 01月01日 23:59\n上一轮的点评',
            '我先把明天的实验记录核对一遍再决定要不要改方案',
        ])
        items = evidence_rows(rows, '7', BEFORE-600, BEFORE, 'command')
        self.assertEqual([it.text for it in items], [rows[-1]['text']])
