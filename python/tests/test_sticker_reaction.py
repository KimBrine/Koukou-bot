from types import SimpleNamespace
import unittest

from koukou.sticker_policy import StickerPolicy


class StickerReactionTests(unittest.TestCase):
    def test_fallback_requires_game_lottery_and_matching_lighthearted_scene(self):
        joy = {'id': 'j', 'scenes': ['happy']}
        store = SimpleNamespace(items=[joy, {'id': 's', 'scenes': ['sad']}], choose=lambda *args, **kwargs: [])
        config = SimpleNamespace(enabled=lambda *_: True, get=lambda _, fallback: fallback,
                                 number=lambda _, fallback: fallback)
        library = SimpleNamespace(scope=lambda _: {'key':'persona'})
        event = {'group_id': 42}
        policy = StickerPolicy(config, library, rand=lambda: 0)
        self.assertEqual(policy.select(event, text='好耶，可以开玩了', store=store)['items'], [joy])
        self.assertFalse(policy.select(event, text='好耶，可以开玩了', context='只用文字', store=store)['items'])
        self.assertFalse(policy.select(event, text='好耶，可以开玩了', context='对方刚受伤', store=store)['items'])
        self.assertFalse(policy.select(event, text='原来如此', store=store)['items'])
        policy.rand = lambda: .99
        self.assertFalse(policy.select(event, text='好耶，可以开玩了', store=store)['items'])
