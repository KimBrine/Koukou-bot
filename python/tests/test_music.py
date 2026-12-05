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

    async def test_download_cover_referer_and_magic_extensions(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from koukou.music_card import _cover_referer, download_cover

        self.assertEqual(_cover_referer('https://music.163.com/cover.jpg'), 'https://music.163.com/')
        self.assertEqual(_cover_referer('https://p2.music.126.net/cover.jpg'), 'https://music.163.com/')
        self.assertEqual(_cover_referer('https://y.qq.com/music/photo_new/cover.jpg'), 'https://y.qq.com/')
        self.assertEqual(_cover_referer('https://img.qq.com/cover.jpg'), 'https://y.qq.com/')

        samples = [
            ('https://p2.music.126.net/a.jpg', b'\xff\xd8\xff\xe0jpeg', '.jpg'),
            ('https://p2.music.126.net/b.png', b'\x89PNG\r\n\x1a\npng', '.png'),
            ('https://y.qq.com/c.webp', b'RIFF\x00\x00\x00\x00WEBPvp8', '.webp'),
            ('https://y.qq.com/d.bin', b'unknown-magic-bytes', '.jpg'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'nested-covers'
            for url, payload, expected_ext in samples:
                async def fake_bytes(_url, data=payload):
                    return data
                with patch('koukou.music_card._cover_bytes', new=fake_bytes):
                    path = await download_cover({'cover': url}, target)
                self.assertIsNotNone(path)
                self.assertTrue(path.is_file())
                self.assertEqual(path.parent, target)
                self.assertEqual(path.suffix, expected_ext)
                self.assertEqual(path.read_bytes(), payload)

            async def empty_bytes(_url):
                return b''
            with patch('koukou.music_card._cover_bytes', new=empty_bytes):
                self.assertIsNone(await download_cover({'cover': 'https://music.163.com/empty.jpg'}, target))

            async def oversize_bytes(_url):
                return b'\xff\xd8\xff' + b'x' * (6 * 1024 * 1024)
            with patch('koukou.music_card._cover_bytes', new=oversize_bytes):
                self.assertIsNone(await download_cover({'cover': 'https://music.163.com/big.jpg'}, target))

            self.assertIsNone(await download_cover({'name': '无封面'}, target))

    async def test_song_record_popularity_and_fetch_song_stats(self):
        from koukou.music import fetch_song_stats, song_record

        netease = song_record({
            'id': 33516239, 'name': '少女A', 'artists': [{'name': '椎名もた'}],
            'album': {'name': '生きる'}, 'duration': 245000, 'pop': 30.0,
        }, '163')
        self.assertEqual(netease['popularity'], 30)
        self.assertEqual(
            song_record({'id': 1, 'name': '零', 'artists': [{'name': '甲'}], 'popularity': 0}, '163')['popularity'],
            0,
        )
        self.assertIsNone(song_record({'id': 2, 'name': '坏', 'artists': [{'name': '甲'}], 'popularity': 'bad'}, '163')['popularity'])
        self.assertIsNone(song_record({'songid': 3, 'songname': 'QQ', 'singer': [{'name': '乙'}], 'popularity': 88}, 'qq')['popularity'])

        calls = []
        async def fake_fetch(url):
            calls.append(url)
            return {'total': 139}
        self.assertEqual(await fetch_song_stats(netease, fetch=fake_fetch), {'comments': 139})
        self.assertEqual(calls, ['https://music.163.com/api/v1/resource/comments/R_SO_4_33516239?limit=1&offset=0'])

        async def zero_fetch(url):
            return {'total': 0}
        self.assertEqual(await fetch_song_stats(netease, fetch=zero_fetch), {'comments': 0})

        qq_calls = []
        async def fail_if_called(url):
            qq_calls.append(url)
            return {'total': 999}
        self.assertEqual(await fetch_song_stats({'platform': 'qq', 'id': '743238957'}, fetch=fail_if_called), {'comments': None})
        self.assertEqual(qq_calls, [])

        async def timeout_fetch(url):
            raise TimeoutError('timed out')
        self.assertEqual(await fetch_song_stats(netease, fetch=timeout_fetch), {'comments': None})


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

    async def test_snowluma_music_sends_single_mixed_message_with_cover_and_stats(self):
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'
        covers_dir = self.config.data_dir / 'music-covers'
        covers_dir.mkdir(parents=True, exist_ok=True)
        cover = covers_dir / 'cover.jpg'
        cover.write_bytes(b'\xff\xd8\xff\xe0jpeg')

        async def search(request):
            return {
                'platform': '163', 'id': '33516239', 'name': '少女A', 'artist': '椎名もた',
                'album': '生きる', 'duration_ms': 245000, 'popularity': 30,
                'cover': 'https://p2.music.126.net/cover.jpg',
                'url': 'https://music.163.com/song?id=33516239',
            }

        async def fake_download(song, directory):
            return cover

        async def fake_stats(song):
            return {'comments': 139}

        send_calls = []
        orig_onebot_send = self.bot.onebot.send

        async def tracked_onebot_send(key, payload, **kwargs):
            send_calls.append((key, payload))
            return await orig_onebot_send(key, payload, **kwargs)

        self.bot.onebot.send = tracked_onebot_send
        self.bot.music_search = search
        with patch('koukou.music_card.download_cover', new=fake_download), \
             patch('koukou.music.fetch_song_stats', new=fake_stats):
            await self.bot.handle(self.event('点歌 33516239', private=True))

        self.assertEqual(len(send_calls), 1)
        self.assertEqual(len(self.output), 1)
        self.assertIsInstance(self.output[0], list)
        self.assertEqual([seg['type'] for seg in self.output[0]], ['image', 'text'])
        expected = (
            '来啦！《少女A》— 椎名もた\n'
            '💿 专辑：生きる\n'
            '⏱️ 时长：4:05\n'
            '🔥 热度：30\n'
            '💬 评论数：139\n'
            '🔗 链接：https://music.163.com/song?id=33516239'
        )
        self.assertEqual(self.output[0][1]['data']['text'], expected)
        self.assertFalse(cover.exists())
        self.assertFalse((self.config.data_dir / 'music-cards').exists())

    async def test_snowluma_music_sends_single_text_when_no_cover(self):
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'

        async def search(request):
            return {
                'platform': '163', 'id': '33516239', 'name': '少女A', 'artist': '椎名もた',
                'album': '生きる', 'duration_ms': 245000, 'popularity': 30,
                'url': 'https://music.163.com/song?id=33516239',
            }

        async def no_cover(song, directory):
            return None

        async def fake_stats(song):
            return {'comments': 139}

        self.bot.music_search = search
        with patch('koukou.music_card.download_cover', new=no_cover), \
             patch('koukou.music.fetch_song_stats', new=fake_stats):
            await self.bot.handle(self.event('点歌 33516239', private=True))

        self.assertEqual(len(self.output), 1)
        self.assertIsInstance(self.output[0], str)
        self.assertIn('💿 专辑：生きる', self.output[0])
        self.assertIn('⏱️ 时长：4:05', self.output[0])
        self.assertIn('🔥 热度：30', self.output[0])
        self.assertIn('💬 评论数：139', self.output[0])
        self.assertIn('🔗 链接：https://music.163.com/song?id=33516239', self.output[0])

    async def test_snowluma_music_unknown_stats_on_qq_and_stats_error(self):
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'

        async def qq_search(request):
            return {
                'platform': 'qq', 'id': '743238957', 'mid': '001nx0l533b1J5',
                'name': '未来人', 'artist': 'ZIP发射乐团', 'album': '',
                'duration_ms': 600000, 'popularity': None,
            }

        async def no_cover(song, directory):
            return None

        self.bot.music_search = qq_search
        with patch('koukou.music_card.download_cover', new=no_cover):
            await self.bot.handle(self.event('点歌 未来人', id=1, private=True))

        self.assertEqual(len(self.output), 1)
        self.assertEqual(
            self.output[0],
            '来啦！《未来人》— ZIP发射乐团\n'
            '💿 专辑：未知\n'
            '⏱️ 时长：10:00\n'
            '🔥 热度：未知\n'
            '💬 评论数：未知\n'
            '🔗 链接：https://y.qq.com/n/ryqq/songDetail/001nx0l533b1J5',
        )

        async def failing_stats(song):
            raise RuntimeError('stats error')

        async def netease_no_pop(request):
            return {'platform': '163', 'id': '123', 'name': '歌曲', 'artist': '歌手', 'duration_ms': 65000, 'popularity': None}

        self.bot.music_search = netease_no_pop
        with patch('koukou.music_card.download_cover', new=no_cover), \
             patch('koukou.music.fetch_song_stats', new=failing_stats):
            await self.bot.handle(self.event('点歌 123', id=2, private=True))

        self.assertEqual(len(self.output), 2)
        self.assertIn('🔥 热度：未知', self.output[1])
        self.assertIn('💬 评论数：未知', self.output[1])

    async def test_snowluma_music_duration_zero_padding_and_mixed_validation(self):
        from unittest.mock import patch
        self.config.values['ONEBOT_IMPLEMENTATION'] = 'snowluma'

        async def no_cover(song, directory):
            return None

        for idx, (ms, expected_duration) in enumerate([(245000, '4:05'), (600000, '10:00')], 1):
            async def search(request, duration=ms):
                return {'platform': 'qq', 'id': str(idx), 'name': '歌', 'artist': '手', 'duration_ms': duration, 'popularity': None}
            self.bot.music_search = search
            with patch('koukou.music_card.download_cover', new=no_cover):
                await self.bot.handle(self.event(f'点歌 歌曲{idx}', id=idx, private=True))
            self.assertIn(f'⏱️ 时长：{expected_duration}', self.output[-1])

        event = self.event('测试', id=99, private=True)
        for bad in ['not-dict', {'images': 'not-list', 'text': 'a'}, {'images': [], 'text': 123}, {'images': [], 'text': ''}, {'images': ['missing-file.jpg'], 'text': 'hi'}]:
            with self.assertRaises(ValueError):
                await self.bot.media.deliver(event, {'mixed': bad})

    async def test_policy_change_while_searching_stops_send(self):
        async def search(request):
            self.bot.commands.save_builtin({'id': 'music', 'enabled': False})
            return {'platform': '163', 'id': '123', 'name': '歌曲', 'artist': '歌手'}
        self.bot.music_search = search
        await self.bot.handle(self.event('点歌 123', private=True))
        self.assertFalse(self.output)


if __name__ == '__main__': unittest.main()
