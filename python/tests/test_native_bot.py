import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from koukou.bot import Bot
from koukou.config import Config
from koukou.memory import Memory
from koukou.messages import Timeline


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

    async def test_complete_reply_and_duplicate_event(self):
        event = self.event()
        await self.bot.handle(event); await self.bot.handle(event)
        self.assertEqual(len(self.output), 1)
        self.assertTrue(self.output[0].endswith("被截断。"))
        self.assertEqual(len(self.memory.get("g200000002")), 2)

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

    async def test_stale_generated_reply_and_unknown_private_are_not_sent(self):
        started, release = asyncio.Event(), asyncio.Event()
        class Slow:
            async def chat(self, *args, **kwargs):
                started.set(); await release.wait(); return "迟到回复"
        self.bot.model = Slow()
        task = asyncio.create_task(self.bot.handle(self.event()))
        await started.wait(); self.config.values["QUIET_HOURS"] = "00:00-24:00"; release.set()
        await task; self.assertFalse(self.output)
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

    async def unconfirmed(self, *_):
        return {}


if __name__ == "__main__":
    unittest.main()
