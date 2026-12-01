import json
import unittest
from koukou.music import parse_music_request, resolve_music_request, search_song
from koukou.bot import Bot
from koukou.plugins import PluginManager
import test_native_bot as fixtures


class MusicTests(unittest.IsolatedAsyncioTestCase):
    async def test_artist_filter_avoids_wrong_cover_and_id_is_verified(self):
        async def search(url, body=None):
            return {'result': {'songs': [{'id': 1, 'name': '浮光', 'artists': [{'name': '其他歌手'}]}, {'id': 2, 'name': '浮光', 'artists': [{'name': '周深'}]}]}}
        song = await search_song(parse_music_request('点歌 浮光 周深'), search)
        self.assertEqual(song['id'], '2')
        async def wrong_id(url, body=None): return {'songs': [{'id': 3, 'name': '错误歌曲', 'artists': []}]}
        self.assertIsNone(await search_song(parse_music_request('点歌 123'), wrong_id))

    async def test_netease_cloudsearch_is_preferred_with_metadata(self):
        calls = []
        async def search(url, body=None):
            calls.append(url)
            if 'music.163.com' in url:
                return {'result': {'songs': [{
                    'id': 33516239, 'name': '少女A',
                    'artists': [{'name': '椎名もた'}, {'name': '鏡音リン'}],
                    'album': {'name': '生きる', 'picUrl': 'http://p2.music.126.net/cover.jpg'},
                    'duration': 221500,
                }]}}
            return {'data': {'song': {'list': [{'songid': 1, 'songname': '少女A', 'singer': [{'name': 'QQ歌手'}]}]}}}
        song = await search_song(parse_music_request('点歌 少女A'), search)
        self.assertEqual((song['platform'], song['id'], song['album'], song['duration_ms']),
                         ('163', '33516239', '生きる', 221500))
        self.assertEqual(song['cover'], 'https://p2.music.126.net/cover.jpg')
        self.assertIn('music.163.com', calls[0])

    async def test_encrypted_163_search_falls_back_to_qq(self):
        async def search(url, body=None):
            if 'music.163.com' in url:
                return {'result': 'encrypted-placeholder'}
            return {'data': {'song': {'list': [
                {'songid': 743238957, 'songmid': '001nx0l533b1J5', 'songname': '未来人',
                 'singer': [{'name': 'ZIP发射乐团'}]},
            ]}}}
        song = await search_song(parse_music_request('点歌 未来人'), search)
        self.assertEqual((song['name'], song['artist'], song['platform']),
                         ('未来人', 'ZIP发射乐团', 'qq'))

    async def test_qq_mid_lookup_checks_response_identity(self):
        calls = []
        async def detail(url, body=None):
            calls.append((url, body))
            return {'req': {'data': {'track_info': {'id': 123, 'mid': '003AAAAAAA', 'name': '歌曲', 'singer': [{'name': '歌手'}]}}}}
        song = await search_song(parse_music_request('点歌 QQ音乐 mid 003AAAAAAA'), detail)
        self.assertEqual(song['id'], '123')
        self.assertEqual(calls[0][1]['req']['param'], {'song_mid': '003AAAAAAA'})

    async def test_model_cannot_invent_song_or_artist(self):
        class Model:
            async def chat(self, *args, **kwargs): return json.dumps({'title': '不存在的歌名', 'artist': '凭空编造'})
        result = await resolve_music_request('点歌 Never Gonna Give You Up', model=Model())
        self.assertIn('error', result)

    def test_multi_link_without_intent_returns_none(self):
        self.assertIsNone(parse_music_request('[图片](https://a.example/x.png) | [活动](https://b.example/y)'))

    def test_multi_link_with_intent_returns_error(self):
        result = parse_music_request('点歌 https://music.163.com/song?id=123 https://music.163.com/song?id=456')
        self.assertEqual(result['error'], '一次请给一个歌曲链接。')

    def test_single_netease_link_without_intent_parses_song(self):
        result = parse_music_request('https://music.163.com/#/song?id=33516239')
        self.assertEqual((result['platform'], result['id']), ('163', '33516239'))
        self.assertNotIn('error', result)

    def test_single_non_music_link_without_intent_returns_none(self):
        self.assertIsNone(parse_music_request('https://example.com/article/1'))

    def test_pig_card_markdown_with_two_links_returns_none(self):
        card = '今日猪猪\n![今日猪猪](https://qqbot.ugcimg.cn/example/pig_card.png)\n[查看我的猪圈](https://web.qun.qq.com/example/pigpen?from=card)'
        self.assertIsNone(parse_music_request(card))


class MusicBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.BotTests.asyncSetUp(self)
        protocol = self.bot.onebot
        async def send(key, text, **kwargs): self.output.append(text); return {'message_id': len(self.output)}
        protocol.send = send
        async def search(request):
            self.assertEqual(request['id'], '123')
            return {'platform': '163', 'id': '123', 'name': '歌曲', 'artist': '歌手'}
        self.plugins = PluginManager(self.temp.name, self.config)
        self.bot = Bot(self.config, protocol, self.memory, plugins=self.plugins, music_search=search)

    event = fixtures.BotTests.event
    asyncTearDown = fixtures.BotTests.asyncTearDown

    async def test_card_receipt_precedes_success_reply(self):
        await self.bot.handle(self.event('点歌 123', private=True))
        self.assertEqual(self.output[0], [{'type': 'music', 'data': {'type': '163', 'id': '123'}}])
        self.assertIn('音乐名片', self.output[1])

    async def test_unknown_card_receipt_does_not_claim_success(self):
        async def send(key, text, **kwargs):
            self.output.append(text)
            return {} if isinstance(text, list) else {'message_id': 1}
        self.bot.onebot.send = send
        await self.bot.handle(self.event('点歌 123', private=True))
        self.assertIn('未确认', self.output[-1])
        self.assertEqual(len(self.memory.get('p200000011')), 1)

    async def test_snowluma_music_sends_rendered_card(self):
        from pathlib import Path
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'
        card = Path(self.temp.name) / 'card.jpg'
        card.write_bytes(b'jpeg')
        async def render(song, directory):
            return card
        with patch('koukou.music_card.render_song_card', new=render):
            await self.bot.handle(self.event('点歌 123', private=True))
        self.assertEqual(len(self.output), 1)
        self.assertIsInstance(self.output[0], list)
        self.assertEqual(self.output[0][0]['type'], 'image')
        self.assertFalse(card.exists())

    async def test_snowluma_music_falls_back_to_single_text_link(self):
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'
        async def render(song, directory):
            return None
        with patch('koukou.music_card.render_song_card', new=render):
            await self.bot.handle(self.event('点歌 123', private=True))
        self.assertEqual(len(self.output), 1)
        self.assertIsInstance(self.output[0], str)
        self.assertIn('《歌曲》—歌手', self.output[0])
        self.assertIn('https://music.163.com/song?id=123', self.output[0])

    async def test_policy_change_while_searching_stops_send(self):
        async def search(request):
            self.bot.commands.save_builtin({'id': 'music', 'enabled': False})
            return {'platform': '163', 'id': '123', 'name': '歌曲', 'artist': '歌手'}
        self.bot.music_search = search
        await self.bot.handle(self.event('点歌 123', private=True))
        self.assertFalse(self.output)


if __name__ == '__main__': unittest.main()
