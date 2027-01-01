import io
import tempfile
import unittest
from pathlib import Path

from koukou.music_card import compose_song_card


class MusicCardTests(unittest.TestCase):
    def test_card_uses_song_metadata_and_fits_footer(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow not installed')
        source = Image.new('RGB', (300, 300), '#88CCAA')
        raw = io.BytesIO()
        source.save(raw, 'JPEG')
        with tempfile.TemporaryDirectory() as directory:
            path = compose_song_card({
                'name': '少女A', 'artist': '椎名もた/鏡音リン', 'album': '生きる',
                'duration_ms': 221500, 'url': 'https://music.163.com/song?id=33516239',
            }, raw.getvalue(), directory)
            self.assertIsNotNone(path)
            with Image.open(path) as card:
                self.assertEqual(card.size, (707, 940))
            self.assertTrue(Path(path).is_file())


if __name__ == '__main__':
    unittest.main()
