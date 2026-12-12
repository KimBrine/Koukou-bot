"""Parse and format manual summary time windows in minutes."""
import re

MAX_SUMMARY_MINUTES = 30 * 24 * 60

UNIT_MINUTES = {
    'd': 1440,
    'day': 1440,
    'days': 1440,
    '天': 1440,
    '日': 1440,
    'h': 60,
    'hr': 60,
    'hrs': 60,
    'hour': 60,
    'hours': 60,
    '小时': 60,
    '时': 60,
    'm': 1,
    'min': 1,
    'mins': 1,
    'minute': 1,
    'minutes': 1,
    '分钟': 1,
    '分': 1,
}

SUMMARY_COMMAND_RE = re.compile(
    r'\s*[/／]?\s*(?:群总结|群聊总结|今日总结|每日总结)\s*(.*?)\s*[。！!~～]?\s*',
    re.I,
)
_SEGMENT_RE = re.compile(r'\s*([0-9]+)\s*([A-Za-z]+|[\u4e00-\u9fff]+)?')
_TRAILING_PUNCT_RE = re.compile(r'[\s。！!~～，,]+$')


def parse_summary_window(text):
    """Parse a day/hour/minute summary window string into total minutes, or None when blank."""
    if text is None:
        return None
    if isinstance(text, bool):
        raise ValueError('总结时长格式无效')
    cleaned = _TRAILING_PUNCT_RE.sub('', str(text).strip())
    if not cleaned:
        return None
    pos = 0
    segments = []
    while pos < len(cleaned):
        match = _SEGMENT_RE.match(cleaned, pos)
        if not match:
            raise ValueError('总结时长格式无效')
        segments.append((int(match[1]), match[2]))
        pos = match.end()
    if len(segments) == 1 and segments[0][1] is None:
        total = segments[0][0] * 1440
    else:
        total = 0
        for amount, unit in segments:
            if unit is None:
                raise ValueError('混合写法不能包含无单位数字')
            multiplier = UNIT_MINUTES.get(unit.lower())
            if multiplier is None:
                raise ValueError(f'无法识别的时间单位：{unit}')
            total += amount * multiplier
    if not 1 <= total <= MAX_SUMMARY_MINUTES:
        raise ValueError('总结时长必须在 1 分钟到 30 天之间')
    return total


def format_summary_window(minutes):
    """Format a positive minute count into non-zero day/hour/minute segments."""
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        raise ValueError('总结时长必须是正整数分钟')
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f'{days} 天')
    if hours:
        parts.append(f'{hours} 小时')
    if mins:
        parts.append(f'{mins} 分钟')
    return ' '.join(parts)
