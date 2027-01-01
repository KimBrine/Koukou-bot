import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from koukou.bot import Bot
from koukou.config import Config
from koukou.memory import Memory
from koukou.messages import Timeline, strip_wake_word


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(self.temp.name, environ={"WHITELIST_GROUPS": "200000002", "PRIVATE_WHITELIST": "200000011", "ADMIN_USERS": "200000011", "PROACTIVE_RATE": "1", "PROACTIVE_COOLDOWN_MS": "0"})
        self.memory = Memory(self.config.data_dir)
        self.output, self.calls = [], []
        self.timeline = Timeline(); self.timeline.begin()
        outer = self
        class Protocol:
            self_id = "200000010"
            timeline = outer.timeline
            async def send(self, key, text):
                outer.output.append(text)
                return {"message_id": len(outer.output)}
            async def api(self, action, params):
                outer.calls.append((action, params))
                return {"message_id": 9}
        class Model:
            async def chat(self, *args, **kwargs):
                return "这是一段完整回答，不能因为字数目标而被截断。"
        self.bot = Bot(self.config, Protocol(), self.memory, model=Model(), rand=lambda: 0)

    async def asyncTearDown(self):
        self.temp.cleanup()

    def event(self, text="你好", id=1, private=False):
        value = {"post_type": "message", "message_type": "private" if private else "group", "user_id": 200000011,
                 "time": time.time(), "message_id": id, "message": [{"type": "text", "data": {"text": text}}]}
        if not private:
            value["group_id"] = 200000002
        self.timeline.receive(value)
        return value

    def notice_event(self, notice_type, sub_type, *, group_id=200000002, user_id=200000011, operator_id=200000010, event_time=None):
        value = {
            "post_type": "notice",
            "notice_type": notice_type,
            "sub_type": sub_type,
            "group_id": group_id,
            "user_id": user_id,
            "operator_id": operator_id,
            "time": time.time() if event_time is None else event_time,
        }
        self.timeline.receive(value)
        return value

    async def test_complete_reply_and_duplicate_event(self):
        event = self.event()
        await self.bot.handle(event); await self.bot.handle(event)
        self.assertEqual(len(self.output), 1)
        self.assertTrue(self.output[0].endswith("被截断。"))
        self.assertEqual(len(self.memory.get("g200000002")), 2)

    async def test_disabled_long_memory_is_not_enqueued_or_saved(self):
        from koukou.memory import LongMemory
        self.config.values['LONG_MEMORY_ENABLED'] = '0'
        long_memory = LongMemory(self.config.data_dir)
        self.bot.long_memory = long_memory
        writes = []
        original = long_memory.save
        def counting():
            writes.append(1)
            original()
        long_memory.save = counting
        self.memory.limit = 2
        for i in range(2):
            self.memory.push('g200000002', 'user', f'旧消息{i}', time=time.time())
        await self.bot.handle(self.event())
        self.assertEqual(writes, [])
        self.assertEqual(long_memory.chats, {})

    async def test_quoted_reference_mbti_targets_quote_author(self):
        from types import SimpleNamespace
        target = 200000099
        async def api(action, params):
            self.assertEqual(action, 'get_group_member_info')
            self.assertEqual(params, {'group_id': 200000002, 'user_id': target})
            return {'user_id': target, 'group_id': 200000002, 'card': '甲同学'}
        self.bot.onebot.api = api
        event = self.event(id=1)
        quote = {'user_id': target, 'group_id': 200000002, 'sender': {'card': '甲同学'}}
        for label in ('引用消息人', '引用的人'):
            member = await self.bot.resolve_mbti_member(event, SimpleNamespace(mentions=[]), label, quote)
            self.assertEqual(member, (str(target), '甲同学'))

    async def test_question_quoted_image_is_sent_to_vision(self):
        quote_id, image_url = '951361819', 'https://multimedia.example/image.jpg'
        seen, prompts = [], []
        async def api(action, params):
            if action == 'get_msg':
                self.assertEqual(params, {'message_id': quote_id})
                return {'message_id': quote_id, 'group_id': 200000002, 'user_id': 200000099,
                        'message': [{'type': 'image', 'data': {'url': image_url, 'file': 'quoted.jpg'}}],
                        'sender': {'card': '乙同学'}}
            raise AssertionError(action)
        class Vision:
            async def describe(self, system, ask, images, **kwargs):
                seen.append((ask, images))
                return '图中文字是测试内容'
        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append(prompt)
                return '图中写的是测试内容。'
        self.bot.onebot.api = api
        self.bot.vision = Vision()
        self.bot.model = Model()
        async def load_image(image):
            self.assertEqual(image.get('url'), image_url)
            return {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,AA=='}}
        self.bot.load_image = load_image
        event = self.event(id=100)
        event['message'] = [
            {'type': 'reply', 'data': {'id': quote_id}},
            {'type': 'at', 'data': {'qq': self.bot.onebot.self_id}},
            {'type': 'text', 'data': {'text': '/Q 翻译这张图的拼音'}},
        ]
        await self.bot.handle(event)
        self.assertEqual(seen[0][0], '/Q 翻译这张图的拼音')
        self.assertEqual(seen[0][1], ['data:image/jpeg;base64,AA=='])
        self.assertIn('图中文字是测试内容', prompts[0])
        self.assertEqual(self.output, ['图中写的是测试内容。'])

    async def test_group_addressed_mbti_uses_verified_target(self):
        from types import SimpleNamespace
        caller, target = 200000011, 200000099
        queried = []
        async def api(action, params, timeout=None):
            if action == 'get_group_member_list':
                self.assertEqual(params, {'group_id':200000002})
                return [{'user_id':target, 'group_id':200000002, 'card':'甲同学'}]
            self.assertEqual(action, 'get_group_member_info')
            self.assertEqual(params, {'group_id':200000002, 'user_id':target})
            return {'user_id':target, 'group_id':200000002, 'card':'甲同学'}
        async def infer(group, user, **kwargs):
            queried.append((group, user))
            self.assertTrue(kwargs['current']())
            return '我会猜 INTP。（娱乐猜测）'
        self.bot.onebot.api = api
        self.bot.member_mbti = SimpleNamespace(infer=infer)
        for message_id, (verb, subject) in enumerate([
            ('帮我猜下', '的 MBTI'), ('总结一下', '的人格'), ('总结一下', '的MBTI'), ('推算', '的MBTI')
        ], 1):
            event = self.event(id=message_id)
            event['message'] = [
                {'type':'at', 'data':{'qq':self.bot.onebot.self_id}},
                {'type':'text', 'data':{'text':verb}},
                {'type':'at', 'data':{'qq':str(target)}},
                {'type':'text', 'data':{'text':subject}},
            ]
            self.assertEqual(event['user_id'], caller)
            await self.bot.handle(event)
        event = self.event(id=5)
        event['message'] = [
            {'type':'at', 'data':{'qq':self.bot.onebot.self_id}},
            {'type':'text', 'data':{'text':'甲同学的MBTI'}},
        ]
        await self.bot.handle(event)
        self.assertEqual(queried, [(200000002, str(target))] * 5)
        self.assertEqual(self.output, ['甲同学：我会猜 INTP。（娱乐猜测）'] * 5)

        event = self.event(id=6)
        event['message'] = [
            {'type':'at', 'data':{'qq':self.bot.onebot.self_id}},
            {'type':'text', 'data':{'text':'生成我的MBTI报告'}},
        ]
        await self.bot.handle(event)
        self.assertEqual(queried[-1], (200000002, str(caller)))
        self.assertEqual(self.output[-1], '你：我会猜 INTP。（娱乐猜测）')

    async def test_group_mbti_without_member_asks_instead_of_guessing(self):
        event = self.event()
        event['message'] = [
            {'type':'at', 'data':{'qq':self.bot.onebot.self_id}},
            {'type':'text', 'data':{'text':'总结人格'}},
        ]
        await self.bot.handle(event)
        self.assertFalse(self.calls)
        self.assertEqual(len(self.output), 1)
        self.assertIn('没法确定是哪位群员', self.output[0])

    async def test_group_mbti_intent_model_handles_fuzzy_wording_and_shorthand_residue(self):
        from types import SimpleNamespace
        member_id = 200000099
        routed, classified = [], []
        async def find_member(action, params, timeout=None):
            self.assertEqual(action, 'get_group_member_info')
            self.assertEqual(params, {'group_id':200000002, 'user_id':member_id})
            return {'group_id':200000002, 'user_id':member_id, 'card':'甲同学'}
        async def infer(group, member, **options):
            routed.append((group, member))
            return '已读取该群员的发言。'
        async def classify(system, messages, **options):
            classified.append(messages)
            return '{"intent":"member-mbti","target":"[@200000099]"}'
        self.bot.onebot.api = find_member
        self.bot.member_mbti = SimpleNamespace(infer=infer)
        self.bot.mbti_intent_model = SimpleNamespace(chat=classify)
        for index, (prefix, suffix) in enumerate([
            ('从', '平时聊天看，十六型里会是哪一型？'),
            ('可不可以麻烦你瞅瞅', '的 MBTI'),
        ], 1):
            event = self.event(id=index)
            event['message'] = [
                {'type':'at', 'data':{'qq':self.bot.onebot.self_id}},
                {'type':'text', 'data':{'text':prefix}},
                {'type':'at', 'data':{'qq':str(member_id)}},
                {'type':'text', 'data':{'text':suffix}},
            ]
            await self.bot.handle(event)
        self.assertEqual(len(classified), 2)
        self.assertEqual(routed, [(200000002, str(member_id))] * 2)
        self.assertEqual(self.output, ['甲同学：已读取该群员的发言。'] * 2)
        await self.bot.handle(self.event('十六型里更像哪一型？', id=3))
        self.assertEqual(len(classified), 2)

    async def test_group_mbti_sends_single_paragraph_plain_and_report_as_forward(self):
        from types import SimpleNamespace
        member_id = 200000099
        forwarded = []
        async def api(action, params, timeout=None):
            if action == 'get_group_member_info':
                return {'group_id': 200000002, 'user_id': member_id, 'card': '甲同学'}
            if action == 'send_group_forward_msg':
                forwarded.append(params['messages'])
                return {'message_id': 999}
            raise AssertionError(f'unexpected action: {action}')
        replies = iter([
            '暂时没能读到足够的群历史来判断，等会儿再试吧。',
            '从近三天能查到的发言看，我会猜 INTP。整体偏理性克制。（娱乐猜测，引用依据见下）\n\n💬 群员圣经\n1. I（内向）· 引用依据 1 条支持 / 0 条相反\n“先想清楚再说” （发送于12月08日 10:00）\n先独立整理想法。',
        ])
        async def infer(group, user, **kwargs):
            return next(replies)
        self.bot.onebot.api = api
        self.bot.member_mbti = SimpleNamespace(infer=infer)
        for index in (1, 2):
            event = self.event(id=index)
            event['message'] = [
                {'type': 'at', 'data': {'qq': self.bot.onebot.self_id}},
                {'type': 'text', 'data': {'text': '猜猜'}},
                {'type': 'at', 'data': {'qq': str(member_id)}},
                {'type': 'text', 'data': {'text': '的MBTI'}},
            ]
            await self.bot.handle(event)
        self.assertEqual(self.output, ['甲同学：暂时没能读到足够的群历史来判断，等会儿再试吧。'])
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(len(forwarded[0]), 2)

    async def test_busy_group_context_does_not_force_three_bubbles(self):
        previous = "之前的讨论用于理解背景。"
        for index in range(28):
            self.memory.push("g200000002", "user", previous, time=(time.time()-5)*1000,
                             messageId=100+index, userId=str(200000020+index%3))
        output = "这一点确实得问店员。\n要是赶时间，可以先看门口公告。"
        prompts = self.calls

        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append((prompt, messages))
                return output

        self.bot.model = Model()
        self.bot.settings["g200000002"] = {"replyMaxLines": 5, "lineMaxChars": 40}
        await self.bot.handle(self.event("还分两种"))
        self.assertEqual(self.output, [output])
        (prompt, messages), = prompts
        self.assertIn("主动接话时，只挑", prompt)
        self.assertIn("13 字以内作为参考，没有最低字数", prompt)
        self.assertNotIn("请写满一些", prompt)
        self.assertTrue(any(previous in item["content"] for item in messages))

    async def test_quiet_records_without_replies_or_plus_one(self):
        self.config.values.update(QUIET_HOURS="00:00-24:00", AUTO_PLUS_ONE_ENABLED="1")
        await self.bot.handle(self.event(id=1)); await self.bot.handle(self.event(id=2))
        self.assertEqual(len(self.memory.get("g200000002")), 2)
        self.assertFalse(self.output); self.assertFalse(self.calls)

    async def test_reply_started_before_quiet_finishes_but_unknown_private_is_not_sent(self):
        started, release = asyncio.Event(), asyncio.Event()
        class Slow:
            async def chat(self, *args, **kwargs):
                started.set(); await release.wait(); return "迟到回复"
        self.bot.model = Slow()
        task = asyncio.create_task(self.bot.handle(self.event()))
        await started.wait(); self.config.values["QUIET_HOURS"] = "00:00-24:00"; release.set()
        await task; self.assertEqual(self.output, ["迟到回复"])
        self.output.clear()
        self.config.values["QUIET_HOURS"] = ""
        event = self.event(private=True); event["user_id"] = 200000099
        await self.bot.handle(event); self.assertFalse(self.output)

    async def test_successful_paragraph_cooldown_only_after_confirmed_send(self):
        self.bot.onebot.send = self.unconfirmed
        await self.bot.handle(self.event())
        self.assertFalse(self.bot.last_proactive)
        self.assertEqual(len(self.memory.get("g200000002")), 1)

    async def test_plus_one_independent_of_ordinary_mute_and_own_echo(self):
        self.config.values.update(AUTO_PLUS_ONE_ENABLED="1", MUTED_GROUPS="200000002")
        await self.bot.handle(self.event(id=1)); await self.bot.handle(self.event(id=2))
        self.assertEqual(len(self.calls), 1)
        own = self.event(id=3); own["user_id"] = 200000010; own["post_type"] = "message_sent"
        await self.bot.handle(own)
        await self.bot.handle(self.event(id=4)); await self.bot.handle(self.event(id=5))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.output)

    async def test_bot_own_text_blocks_same_run_plus_one(self):
        self.config.values.update(AUTO_PLUS_ONE_ENABLED="1", PROACTIVE_RATE="0")
        own = self.event("同文", id=1); own["user_id"] = 200000010; own["post_type"] = "message_sent"
        await self.bot.handle(own)
        await self.bot.handle(self.event("同文", id=2))
        await self.bot.handle(self.event("同文", id=3))
        self.assertFalse(any(call[0] == "forward_group_single_msg" for call in self.calls))
        await self.bot.handle(self.event("换一句", id=4))
        await self.bot.handle(self.event("换一句", id=5))
        plus_calls = [call for call in self.calls if call[0] == "forward_group_single_msg"]
        self.assertEqual(len(plus_calls), 1)
        self.assertEqual(plus_calls[0][1], {"group_id": 200000002, "message_id": 5})

    def test_wake_word_separators_commands_and_longest_match(self):
        words = '口导,小口,小口口,小口口子,口的三阶导'
        for text, expected in (
            ('口导，/Q', '/Q'),
            ('口导/shut_list', '/shut_list'),
            ('口导 群总结', '群总结'),
            ('小口，你好', '你好'),
            ('小口口，你好', '你好'),
            ('小口口子，你好', '你好'),
            ('口的三阶导！！你好', '你好'),
        ):
            with self.subTest(text=text):
                self.assertEqual(strip_wake_word(text, words), expected)
        self.assertIsNone(strip_wake_word('请口导你好', words))
        self.assertIsNone(strip_wake_word('你好，口导', words))

    async def test_wake_words_act_like_at_bot_in_group(self):
        self.config.values.update(WAKE_WORDS='口导,小口,小口口,小口口子,口的三阶导', PROACTIVE_RATE='0')
        cases = ('口导，你好', '口导你好', '小口，你好', '小口口，你好', '小口口子，你好', '口的三阶导，你好')
        for index, text in enumerate(cases, 1):
            with self.subTest(text=text):
                self.output.clear()
                await self.bot.handle(self.event(text, id=index))
                self.assertEqual(len(self.output), 1, text)

    def test_wake_word_contains_mode_matches_anywhere_and_strips_words(self):
        words = '口导,小口,小口口,小口口子,口的三阶导'
        for text, expected in (
            ('今天天气不错，口导，你好', '今天天气不错，你好'),
            ('帮我问问小口口子在吗', '帮我问问在吗'),
            ('口的三阶导 你在吗', '你在吗'),
            ('你好，口导', '你好'),
            ('口导，/Q', '/Q'),
            ('小口口子', ''),
            ('口导你好小口在吗', '你好在吗'),
        ):
            with self.subTest(text=text):
                self.assertEqual(strip_wake_word(text, words, 'contains'), expected)
        self.assertIsNone(strip_wake_word('你好', words, 'contains'))
        self.assertEqual(strip_wake_word('口导，/Q', words, 'prefix'), '/Q')
        self.assertIsNone(strip_wake_word('请口导你好', words))

    async def test_wake_word_contains_mode_triggers_anywhere_and_strips_words(self):
        self.config.values.update(
            WAKE_WORDS='口导,小口,小口口,小口口子,口的三阶导',
            WAKE_MATCH_MODE='contains', PROACTIVE_RATE='0')
        cases = (
            ('口导，你好', '你好'),
            ('今天天气不错，口导，你好', '今天天气不错，你好'),
            ('帮我问问小口口子在吗', '帮我问问在吗'),
            ('你好，口导', '你好'),
        )
        for index, (text, expected) in enumerate(cases, 1):
            with self.subTest(text=text):
                self.output.clear()
                await self.bot.handle(self.event(text, id=index))
                self.assertEqual(len(self.output), 1, text)
                users = [item for item in self.memory.get('g200000002') if item.get('role') == 'user']
                self.assertEqual(users[-1]['content'], expected, text)

    async def test_wake_word_prefix_mode_ignores_middle_word_until_contains_enabled(self):
        self.config.values.update(WAKE_WORDS='口导', WAKE_MATCH_MODE='prefix', PROACTIVE_RATE='0')
        self.output.clear()
        await self.bot.handle(self.event('请问口导在吗', id=1))
        self.assertEqual(self.output, [])
        users = [item for item in self.memory.get('g200000002') if item.get('role') == 'user']
        self.assertEqual(users[-1]['content'], '请问口导在吗')
        self.config.values['WAKE_MATCH_MODE'] = 'contains'
        await self.bot.handle(self.event('请问口导在吗', id=2))
        self.assertEqual(len(self.output), 1)
        users = [item for item in self.memory.get('g200000002') if item.get('role') == 'user']
        self.assertEqual(users[-1]['content'], '请问在吗')

    async def test_wake_word_contains_mode_keeps_question_command_working(self):
        self.config.values.update(WAKE_WORDS='口导', WAKE_MATCH_MODE='contains', PROACTIVE_RATE='0')
        self.output.clear()
        await self.bot.handle(self.event('/Q 1+1 口导', id=1))
        self.assertEqual(len(self.output), 1)
        users = [item for item in self.memory.get('g200000002') if item.get('role') == 'user']
        self.assertEqual(users[-1]['content'], '/Q 1+1')

    async def test_question_mode_uses_web_search_when_available(self):
        from unittest.mock import AsyncMock, patch

        self.bot.web_search = object()
        with patch('koukou.web_search.generate_with_search', new=AsyncMock(return_value='搜索解题回答')) as search:
            await self.bot.handle(self.event('/Q 1+1', private=True))
        search.assert_awaited_once()
        self.assertEqual(self.output, ['搜索解题回答'])

    async def test_question_mode_falls_back_to_direct_answer_after_search_failure(self):
        from unittest.mock import AsyncMock, patch

        prompts = []

        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append(prompt)
                return '降级直答'

        self.bot.model = Model()
        self.bot.web_search = object()
        with patch('koukou.web_search.generate_with_search', new=AsyncMock(side_effect=TimeoutError())):
            await self.bot.handle(self.event('/Q 1+1', private=True))
        self.assertEqual(self.output, ['降级直答'])
        self.assertIn('本轮没有可用搜索工具', prompts[0])
        self.assertNotIn('你有web_search搜索工具', prompts[0])

    async def test_normal_chat_still_uses_web_search_when_available(self):
        from unittest.mock import AsyncMock, patch

        self.bot.web_search = object()
        with patch('koukou.web_search.generate_with_search', new=AsyncMock(return_value='搜索回答')) as search:
            await self.bot.handle(self.event('今天天气', private=True))
        search.assert_awaited_once()
        self.assertEqual(self.output, ['搜索回答'])

    async def test_normal_chat_falls_back_to_direct_answer_after_search_failure(self):
        from unittest.mock import AsyncMock, patch

        prompts = []

        class Model:
            async def chat(self, prompt, messages, **kwargs):
                prompts.append(prompt)
                return '普通降级回答'

        self.bot.model = Model()
        self.bot.web_search = object()
        with patch('koukou.web_search.generate_with_search', new=AsyncMock(side_effect=ValueError('搜索结果回答连续输出工具协议或没有正文，已拦截'))):
            await self.bot.handle(self.event('今天天气', private=True))
        self.assertEqual(self.output, ['普通降级回答'])
        self.assertIn('本轮没有可用搜索工具', prompts[0])

    async def test_failed_search_and_failed_fallback_sends_retry_notice(self):
        from unittest.mock import AsyncMock, patch

        class Model:
            async def chat(self, *args, **kwargs):
                raise TimeoutError()

        self.bot.model = Model()
        self.bot.web_search = object()
        with patch('koukou.web_search.generate_with_search', new=AsyncMock(side_effect=TimeoutError())):
            await self.bot.handle(self.event('今天天气', private=True))
        self.assertEqual(self.output, ['这次没有取得可发送的完整回答，请稍后再试。'])

    async def test_group_notice_decrease_leave_and_kick(self):
        class FailModel:
            async def chat(self, *args, **kwargs):
                raise AssertionError("group_notice must not call model")

        self.bot.model = FailModel()
        self.config.values["GROUP_NOTICE_ENABLED"] = "1"
        base = time.time()
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_decrease", "leave", event_time=base))
            await self.bot.handle(self.notice_event("group_decrease", "kick", event_time=base + 1))
        self.assertEqual(self.output, ["呜，‘200000011’退群了~", "呜，‘200000011’退群了~"])
        self.assertEqual(self.memory.get("g200000002"), [])
        self.assertEqual(self.bot.poke_diagnostics["count"], 0)
        self.assertTrue(any("已发送" in entry for entry in logs.output))

    async def test_group_notice_increase_approve_and_invite(self):
        class FailModel:
            async def chat(self, *args, **kwargs):
                raise AssertionError("group_notice must not call model")

        self.bot.model = FailModel()
        self.config.values["GROUP_NOTICE_ENABLED"] = "true"
        base = time.time()
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_increase", "approve", event_time=base))
            await self.bot.handle(self.notice_event("group_increase", "invite", event_time=base + 1))
        self.assertEqual(self.output, ["呜哇，‘200000011’进群啦~ 欢迎欢迎！", "呜哇，‘200000011’进群啦~ 欢迎欢迎！"])
        self.assertEqual(self.memory.get("g200000002"), [])
        self.assertTrue(any("已发送" in entry for entry in logs.output))

    async def test_group_notice_disabled_when_not_enabled(self):
        base = time.time()
        for offset, value in enumerate((None, "0", "false", "")):
            if value is None:
                self.config.values.pop("GROUP_NOTICE_ENABLED", None)
            else:
                self.config.values["GROUP_NOTICE_ENABLED"] = value
            with self.assertLogs("koukou.group_notice", level="INFO") as logs:
                await self.bot.handle(self.notice_event("group_increase", "approve", event_time=base + offset))
            self.assertTrue(any("未启用" in entry for entry in logs.output))
        self.assertFalse(self.output)

    async def test_group_notice_group_scope_muted_and_disabled_chat(self):
        self.config.values.update(GROUP_NOTICE_ENABLED="1", GROUP_NOTICE_GROUPS="200000099")
        base = time.time()
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_increase", "approve", group_id=200000002, event_time=base))
            await self.bot.handle(self.notice_event("group_increase", "approve", group_id=200000099, event_time=base + 1))
        self.assertEqual(self.output, ["呜哇，‘200000011’进群啦~ 欢迎欢迎！"])
        self.assertTrue(any("不在通知范围" in entry for entry in logs.output))

        self.config.values["GROUP_NOTICE_GROUPS"] = ""
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_increase", "approve", group_id=200000099, event_time=base + 2))
        self.assertEqual(len(self.output), 1)
        self.assertTrue(any("不在通知范围" in entry for entry in logs.output))

        self.config.values["MUTED_GROUPS"] = "200000002"
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_decrease", "leave", group_id=200000002, event_time=base + 3))
        self.assertEqual(len(self.output), 1)
        self.assertTrue(any("静音" in entry for entry in logs.output))

        self.config.values["MUTED_GROUPS"] = ""
        self.bot.settings["g200000002"] = {"enabled": False}
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_decrease", "leave", group_id=200000002, event_time=base + 4))
        self.assertEqual(len(self.output), 1)
        self.assertTrue(any("群开关已关闭" in entry for entry in logs.output))

    async def test_group_notice_skips_self_invalid_user_kick_me_and_disband(self):
        self.config.values["GROUP_NOTICE_ENABLED"] = "1"
        base = time.time()
        cases = [
            ("group_increase", "approve", 200000010),
            ("group_decrease", "leave", "200000010"),
            ("group_increase", "invite", 0),
            ("group_increase", "invite", -1),
            ("group_increase", "invite", None),
            ("group_increase", "invite", "abc"),
            ("group_increase", "invite", True),
            ("group_decrease", "kick_me", 200000011),
            ("group_decrease", "disband", 200000011),
        ]
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            for idx, (notice_type, sub_type, uid) in enumerate(cases):
                await self.bot.handle(self.notice_event(notice_type, sub_type, user_id=uid, event_time=base + idx * 0.1))
        self.assertFalse(self.output)
        self.assertEqual(len(logs.output), len(cases))

    async def test_group_notice_deduplicates_duplicate_events_and_cleans_expired(self):
        self.config.values["GROUP_NOTICE_ENABLED"] = "1"
        t1 = time.time()
        event = self.notice_event("group_decrease", "leave", event_time=t1)
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(event)
            await self.bot.handle(event)
            await self.bot.handle(self.notice_event("group_decrease", "leave", event_time=t1))
        self.assertEqual(self.output, ["呜，‘200000011’退群了~"])
        self.assertEqual(sum("5分钟内重复事件" in entry for entry in logs.output), 2)

        await self.bot.handle(self.notice_event("group_increase", "approve", event_time=t1))
        self.assertEqual(self.output, ["呜，‘200000011’退群了~", "呜哇，‘200000011’进群啦~ 欢迎欢迎！"])

        expired_key = ("group_decrease", 200000002, 200000099, t1)
        self.bot.group_notice_seen[expired_key] = time.monotonic() - 301
        await self.bot.handle(self.notice_event("group_decrease", "leave", user_id=200000099, event_time=t1 + 1))
        self.assertNotIn(expired_key, self.bot.group_notice_seen)
        self.assertEqual(len(self.output), 3)

    async def test_group_notice_custom_leave_and_join_templates(self):
        self.config.values.update(
            GROUP_NOTICE_ENABLED="1",
            GROUP_NOTICE_LEAVE_TEXT="再见 {qq}（保留{other}）",
            GROUP_NOTICE_JOIN_TEXT="欢迎 {qq} 来玩",
        )
        base = time.time()
        await self.bot.handle(self.notice_event("group_decrease", "leave", event_time=base))
        await self.bot.handle(self.notice_event("group_increase", "invite", event_time=base + 1))
        self.assertEqual(self.output, ["再见 200000011（保留{other}）", "欢迎 200000011 来玩"])

    async def test_group_notice_respects_quiet_hours(self):
        self.config.values.update(GROUP_NOTICE_ENABLED="1", QUIET_HOURS="00:00-24:00")
        base = time.time()
        with self.assertLogs("koukou.group_notice", level="INFO") as logs:
            await self.bot.handle(self.notice_event("group_decrease", "leave", event_time=base))
            await self.bot.handle(self.notice_event("group_increase", "approve", event_time=base + 1))
        self.assertFalse(self.output)
        self.assertTrue(all("静默时段" in entry for entry in logs.output))

    async def test_reply_started_before_quiet_can_finish_and_tracks_inflight(self):
        from unittest.mock import patch
        self.config.values['QUIET_HOURS_BLOCK_ALL'] = '1'
        state = {'quiet': False}
        with patch('koukou.bot.quiet_hour', side_effect=lambda spec: state['quiet']):
            seen = []
            async def fake_message(event):
                seen.append((state['quiet'], self.bot.onebot.reply_inflight.get('200000002')))
                state['quiet'] = True
                seen.append((self.bot.quiet('g200000002'), self.bot.onebot.reply_inflight.get('200000002')))
                return True
            self.bot._message = fake_message
            self.assertTrue(await self.bot.message(self.event()))
            self.assertEqual(seen, [(False, 1), (False, 1)])
            self.assertEqual(self.bot.onebot.reply_inflight, {})

            seen.clear()
            state['quiet'] = True
            async def quiet_message(event):
                seen.append(self.bot.quiet('g200000002'))
                return True
            self.bot._message = quiet_message
            self.assertTrue(await self.bot.message(self.event()))
            self.assertEqual(seen, [True])
            self.assertEqual(self.bot.onebot.reply_inflight, {})

    async def test_group_notice_leave_uses_archive_name_and_fallback_when_missing(self):
        from datetime import datetime, timedelta
        import json
        from types import SimpleNamespace
        from koukou.forward_records import CHINA
        from koukou.summary_history import DailyArchive

        self.config.values.update(GROUP_NOTICE_ENABLED="1", SUMMARY_ENABLED="1")
        async def fail_api(action, params):
            raise RuntimeError("member left")
        self.bot.onebot.api = fail_api

        archive = DailyArchive(self.config, self.bot.onebot)
        today = datetime.now(CHINA).date()
        older_day = (today - timedelta(days=2)).strftime("%Y-%m-%d")
        today_day = today.strftime("%Y-%m-%d")
        older_file = archive.file(200000002, older_day)
        older_file.parent.mkdir(parents=True, exist_ok=True)
        older_file.write_text(
            json.dumps({"id": "1", "time": time.time() - 172800, "userId": "2082695746", "name": "旧昵称", "text": "hi"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        today_file = archive.file(200000002, today_day)
        today_file.write_text(
            "\n".join([
                json.dumps({"id": "2", "time": time.time() - 60, "userId": "2082695746", "name": "沐影\n\x00", "text": "hello"}, ensure_ascii=False),
                json.dumps({"id": "3", "time": time.time() - 30, "userId": "200000099", "name": "路人", "text": "hey"}, ensure_ascii=False),
            ]) + "\n",
            encoding="utf-8",
        )
        self.bot.summaries = SimpleNamespace(archive=archive)

        base = time.time()
        await self.bot.handle(self.notice_event("group_decrease", "leave", user_id=2082695746, event_time=base))
        self.assertEqual(self.output, ["呜，‘沐影’（2082695746）退群了~"])

        self.bot.summaries = None
        await self.bot.handle(self.notice_event("group_decrease", "leave", user_id=2082695746, event_time=base + 1))
        self.assertEqual(self.output[-1], "呜，‘2082695746’退群了~")

    async def test_group_notice_join_uses_member_info_card(self):
        self.config.values["GROUP_NOTICE_ENABLED"] = "1"
        async def api(action, params):
            self.assertEqual(action, "get_group_member_info")
            self.assertEqual(params, {"group_id": 200000002, "user_id": 2082695746, "no_cache": True})
            return {"user_id": 2082695746, "card": "沐影", "nickname": "原昵称"}
        self.bot.onebot.api = api
        await self.bot.handle(self.notice_event("group_increase", "approve", user_id=2082695746))
        self.assertEqual(self.output, ["呜哇，‘沐影’（2082695746）进群啦~ 欢迎欢迎！"])

    async def test_group_notice_join_member_info_timeout_or_error_falls_back_to_qq(self):
        from unittest.mock import patch

        self.config.values["GROUP_NOTICE_ENABLED"] = "1"
        base = time.time()
        async def slow_api(action, params):
            await asyncio.sleep(0.5)
            return {"card": "不应超时返回"}
        self.bot.onebot.api = slow_api
        with patch("koukou.bot.GROUP_NOTICE_NAME_TIMEOUT", 0.05):
            await self.bot.handle(self.notice_event("group_increase", "approve", user_id=2082695746, event_time=base))
        self.assertEqual(self.output, ["呜哇，‘2082695746’进群啦~ 欢迎欢迎！"])

        async def broken_api(action, params):
            raise RuntimeError("onebot error")
        self.bot.onebot.api = broken_api
        await self.bot.handle(self.notice_event("group_increase", "invite", user_id=2082695746, event_time=base + 1))
        self.assertEqual(self.output, ["呜哇，‘2082695746’进群啦~ 欢迎欢迎！", "呜哇，‘2082695746’进群啦~ 欢迎欢迎！"])

    async def test_group_notice_custom_leave_template_with_name(self):
        self.config.values.update(
            GROUP_NOTICE_ENABLED="1",
            GROUP_NOTICE_LEAVE_TEXT="呜，‘{name}’（{qq}）走了~",
        )
        base = time.time()
        async def api_with_card(action, params):
            return {"card": "沐影"}
        self.bot.onebot.api = api_with_card
        await self.bot.handle(self.notice_event("group_decrease", "leave", user_id=2082695746, event_time=base))
        self.assertEqual(self.output, ["呜，‘沐影’（2082695746）走了~"])

        async def api_empty(action, params):
            return {}
        self.bot.onebot.api = api_empty
        await self.bot.handle(self.notice_event("group_decrease", "leave", user_id=2082695746, event_time=base + 1))
        self.assertEqual(self.output[-1], "呜，‘2082695746’走了~")

    async def test_group_snowluma_status_command_is_ignored_and_not_repeated(self):
        self.config.values["AUTO_PLUS_ONE_ENABLED"] = "1"
        await self.bot.handle(self.event("#sl", id=1))
        await self.bot.handle(self.event("#sl", id=2))
        await self.bot.handle(self.event("#SL", id=3))
        await self.bot.handle(self.event("#SL", id=4))
        await self.bot.handle(self.event("#sl 看状态", id=5))
        await self.bot.handle(self.event("#sl 看状态", id=6))
        await self.bot.handle(self.event("  #sl  ", id=7))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.output, [])
        self.assertEqual(self.memory.get("g200000002"), [])

    async def test_snowluma_status_clears_repeat_state_without_breaking_normal_plus_one(self):
        self.config.values.update(AUTO_PLUS_ONE_ENABLED="1", PROACTIVE_RATE="0")
        await self.bot.handle(self.event("你好", id=1))
        await self.bot.handle(self.event("#sl", id=2))
        await self.bot.handle(self.event("你好", id=3))
        plus_calls = [call for call in self.calls if call[0] == "forward_group_single_msg"]
        self.assertEqual(plus_calls, [])
        self.assertEqual([item["content"] for item in self.memory.get("g200000002")], ["你好", "你好"])
        await self.bot.handle(self.event("你好", id=4))
        plus_calls = [call for call in self.calls if call[0] == "forward_group_single_msg"]
        self.assertEqual(len(plus_calls), 1)
        self.assertEqual(plus_calls[0][1], {"group_id": 200000002, "message_id": 4})

    async def test_normal_group_repeat_still_triggers_plus_one(self):
        self.config.values["AUTO_PLUS_ONE_ENABLED"] = "1"
        await self.bot.handle(self.event("你好", id=1))
        await self.bot.handle(self.event("你好", id=2))
        plus_calls = [call for call in self.calls if call[0] == "forward_group_single_msg"]
        self.assertEqual(len(plus_calls), 1)
        self.assertEqual(plus_calls[0][1], {"group_id": 200000002, "message_id": 2})

    async def test_private_snowluma_status_command_uses_normal_private_flow(self):
        self.config.values["AUTO_PLUS_ONE_ENABLED"] = "1"
        await self.bot.handle(self.event("#sl", id=10, private=True))
        self.assertEqual(len(self.output), 1)
        self.assertFalse(any(call[0] == "forward_group_single_msg" for call in self.calls))
        self.assertEqual(self.memory.get("p200000011")[0]["content"], "#sl")

    async def unconfirmed(self, *_):
        return {}


if __name__ == "__main__":
    unittest.main()
