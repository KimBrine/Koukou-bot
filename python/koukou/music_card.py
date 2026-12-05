"""Render a NetEase-style song card image without changing the song itself."""
import asyncio
import io
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# Windows ships Microsoft YaHei; Debian/Ubuntu need a CJK font package.
# KOUKOU_FONT / KOUKOU_FONT_BOLD override the probe for other installations.
FONT_CANDIDATES = {
    False: (
        r'C:\Windows\Fonts\msyh.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/opentype/source-han-sans/SourceHanSansSC-Regular.otf',
    ),
    True: (
        r'C:\Windows\Fonts\msyhbd.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/opentype/source-han-sans/SourceHanSansSC-Bold.otf',
    ),
}


def _font_file(bold=False):
    """Return the first existing CJK font; never assume the host OS."""
    override = os.environ.get('KOUKOU_FONT_BOLD' if bold else 'KOUKOU_FONT')
    candidates = ([override] if override else []) + list(FONT_CANDIDATES[bold])
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _cover_referer(url):
    host = (urlsplit(str(url or '')).hostname or '').lower()
    if host == 'y.qq.com' or host == 'qq.com' or host.endswith('.qq.com'):
        return 'https://y.qq.com/'
    if host == 'music.163.com' or host.endswith('.music.163.com') or host == 'music.126.net' or host.endswith('.music.126.net'):
        return 'https://music.163.com/'
    return 'https://music.163.com/'


def _image_ext(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return '.webp'
    return '.jpg'


async def _cover_bytes(url):
    if not url:
        return None
    try:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            headers = {'User-Agent': 'Mozilla/5.0', 'Referer': _cover_referer(url)}
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    return None
                data = await response.read()
                return data if 0 < len(data) <= 6 * 1024 * 1024 else None
    except Exception:
        return None


async def download_cover(song, directory):
    if not song:
        return None
    url = song.get('cover')
    if not url:
        return None
    data = await _cover_bytes(url)
    if not data or len(data) > 6 * 1024 * 1024:
        return None
    ext = _image_ext(data)

    def _save():
        target_dir = Path(directory)
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f'cover-{uuid.uuid4().hex}{ext}'
        path.write_bytes(data)
        return path

    try:
        return await asyncio.to_thread(_save)
    except Exception:
        return None


def _fit(draw, text, font, width):
    text = str(text or '')
    while text and draw.textlength(text, font=font) > width:
        text = text[:-2] + '…' if len(text) > 2 else ''
    return text


def _cover_image(raw, size):
    from PIL import Image
    if raw:
        try:
            with Image.open(io.BytesIO(raw)) as source:
                image = source.convert('RGB')
                side = min(image.width, image.height)
                left, top = (image.width - side) // 2, (image.height - side) // 2
                image = image.crop((left, top, left + side, top + side)).resize((size, size), Image.Resampling.LANCZOS)
                return image
        except Exception:
            pass
    image = Image.new('RGB', (size, size), '#E8D6B6')
    from PIL import ImageDraw
    draw = ImageDraw.Draw(image)
    draw.ellipse((size * .34, size * .22, size * .66, size * .54), fill='#C69D68')
    draw.rectangle((size * .46, size * .48, size * .54, size * .77), fill='#C69D68')
    draw.ellipse((size * .34, size * .68, size * .54, size * .85), fill='#C69D68')
    return image


def compose_song_card(song, cover_raw, directory):
    """Draw the card synchronously so callers can run it in an executor."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    width, height = 707, 940
    cover_size = 631
    card = Image.new('RGB', (width, height), '#FBF1D7')
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=26, outline='#E8C98F', width=3)
    draw.rounded_rectangle((17, 17, width - 18, height - 18), radius=20, outline='#F0DDAF', width=1)

    cover = _cover_image(cover_raw, cover_size)
    mask = Image.new('L', (cover_size, cover_size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, cover_size - 1, cover_size - 1), radius=14, fill=255)
    card.paste(cover, (38, 36), mask)
    draw.rounded_rectangle((38, 36, 38 + cover_size, 36 + cover_size), radius=14, outline='#FFFFFF', width=4)

    regular_file = _font_file()
    bold_file = _font_file(bold=True)
    if regular_file is None or bold_file is None:
        return None
    regular = ImageFont.truetype(regular_file, 25)
    small = ImageFont.truetype(regular_file, 20)
    title_font = ImageFont.truetype(bold_file, 43)
    kicker_font = ImageFont.truetype(regular_file, 25)

    draw.text((40, 684), '来啦！', font=kicker_font, fill='#B15C3D')
    title = _fit(draw, song.get('name'), title_font, 620)
    draw.text((40, 716), title, font=title_font, fill='#B34C3C')

    def info_line(y, label, value, color='#342A22'):
        draw.text((40, y), label, font=small, fill='#A5764C')
        draw.text((114, y), _fit(draw, value, regular, 548), font=regular, fill=color)

    info_line(785, '歌手', song.get('artist') or '未知')
    info_line(824, '专辑', song.get('album') or '未知')
    duration = max(0, int(song.get('duration_ms') or 0)) // 1000
    info_line(863, '时长', f'{duration // 60}:{duration % 60:02d}')
    link = str(song.get('url') or '')
    draw.text((40, 899), '链接：' + _fit(draw, link, small, 615), font=small, fill='#7A5A3A')

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'music-{uuid.uuid4().hex}.jpg'
    card.save(path, 'JPEG', quality=92, optimize=True)
    return path


async def render_song_card(song, directory):
    if not song:
        return None
    cover = await _cover_bytes(song.get('cover'))
    return await asyncio.to_thread(compose_song_card, song, cover, directory)
