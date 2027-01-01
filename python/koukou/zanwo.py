"""Sender-only OneBot profile likes. Never retry an ambiguous write."""
import asyncio
from datetime import datetime
import re
import time

from .forward_records import CHINA


DEFAULT_MAX_LIKES = 50
HARD_MAX_LIKES = 50
# The smallest daily per-friend allowance QQ has shown us is ten.  A batch
# larger than the remaining allowance may be rejected as a whole, so send at
# most this many in one request; a limit error with no increase falls back to
# single writes to top up a partial batch without guessing the allowance.
MAX_BATCH_LIKES = 10

DEFAULT_REPLIES = (
    '给你点了 {count} 个赞，收好啦！',
    '叮！你的资料卡多了 {count} 个赞～',
    '刚去你主页逛了一圈，留下了 {count} 个赞。',
    '点好啦，这 {count} 个赞都是给你的！',
)


def success_lines(data_dir):
    """Keep instance-specific lines outside the public package, just like poke replies."""
    path = data_dir / 'zanwo-replies.txt'
    try:
        lines = path.read_text(encoding='utf-8-sig').splitlines()
    except (OSError, UnicodeError):
        return DEFAULT_REPLIES
    return [s.strip() for s in lines if s.strip() and not s.lstrip().startswith('#')] or DEFAULT_REPLIES


def _vote_rows(profile, user_id):
    if not isinstance(profile, dict) or any(
        str(profile[key]) != str(user_id) for key in ('user_id', 'target_uin', 'uin') if key in profile
    ):
        raise ValueError('invalid profile')
    # favoriteInfo.today_count covers the whole card. Only voteInfo identifies the voter.
    info = profile.get('voteInfo')
    rows = info.get('userInfos') if isinstance(info, dict) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not re.fullmatch(r'0|[1-9][0-9]{0,14}', str(row.get('uin', 0)))
        for row in rows
    ):
        raise ValueError('missing vote details')
    return rows


def _today_count(rows, self_id, self_uid, day):
    count = 0
    for row in rows:
        uin = str(row.get('uin') or 0)
        if uin == '0':
            if not self_uid or not row.get('uid'):
                raise ValueError('unresolved voter')
            if row['uid'] != self_uid:
                continue
        elif uin != str(self_id):
            continue
        timestamp = str(row.get('latestTime', ''))
        if not re.fullmatch(r'[1-9][0-9]{8,9}|[1-9][0-9]{11,12}', timestamp):
            raise ValueError('invalid vote time')
        seconds = int(timestamp) // (1000 if len(timestamp) > 10 else 1)
        vote_day = datetime.fromtimestamp(seconds, CHINA).date()
        if vote_day < day:
            continue
        votes = str(row.get('count', ''))
        if vote_day != day or not re.fullmatch(r'[0-9]{1,10}', votes):
            raise ValueError('invalid vote count')
        count = max(count, int(votes))
    return count


def _is_limit_reached(error):
    if isinstance(error, TimeoutError) or getattr(error, 'outcome_unknown', False):
        return False
    detail = str(error)
    if re.search(r'风控|频繁|risk|frequent|rate[\s_-]*limit', detail, re.I):
        return False
    return bool(re.search(
        r'\b20003\b|上限|赞满|点满|只能点\s*\d+\s*个?赞|(?:daily|like|vote)\s*limit|limit\s*(?:reached|exceeded)',
        detail,
        re.I,
    ))


def _failure(error):
    # Do not forward raw protocol errors (they may include identifiers or credentials).
    if isinstance(error, TimeoutError) or getattr(error, 'outcome_unknown', False):
        return '未收到确认，结果未知'
    detail = str(error)
    if re.search(r'风控|频繁|限制|上限|risk|limit|frequent', detail, re.I):
        return 'QQ 限制了请求或已达上限'
    if re.search(r'好友|权限|拒绝|forbidden', detail, re.I):
        return '好友关系或权限受限'
    if re.search(r'(?:target|user|uid).*not found|用户不存在', detail, re.I):
        return '未找到发送者的资料卡'
    if re.search(r'1404|未实现|不支持|action not found|unsupported', detail, re.I):
        return '当前协议端不支持此操作'
    return 'QQ 接口请求失败'


class Zanwo:
    def __init__(self, config, onebot, *, pause=asyncio.sleep, clock=time.monotonic):
        self.config, self.onebot = config, onebot
        self.pause, self.clock = pause, clock
        self.cooldowns = {}
        self.confirmed = {}
        self.capped = set()
        self.day = None
        self.account_id = None
        self.send_lock = asyncio.Lock()
        self.last_send = None

    def _ceiling(self):
        raw = str(self.config.get('ZANWO_MAX_LIMIT', '')).strip()
        if re.fullmatch(r'[1-9][0-9]{0,3}', raw):
            return min(int(raw), HARD_MAX_LIKES)
        legacy = [
            int(v)
            for key in ('ZANWO_SVIP_LIMIT', 'ZANWO_LIMIT')
            for v in (str(self.config.get(key, '')).strip(),)
            if re.fullmatch(r'[1-9][0-9]{0,3}', v)
        ]
        if legacy:
            return min(max(legacy), HARD_MAX_LIKES)
        return DEFAULT_MAX_LIKES

    async def run(self, event, *, current=lambda: True):
        """Return a positive count on success, a notice on refusal/failure, or None if cancelled."""
        raw = str(event.get('user_id', ''))
        bot = str(self.onebot.self_id)
        if not re.fullmatch(r'[1-9][0-9]{0,14}', bot):
            return '无法确认机器人账号，未点赞。'
        if not re.fullmatch(r'[1-9][0-9]{0,14}', raw) or raw == bot:
            return '无法确认发送者，未点赞。'
        user_id = int(raw)

        def active():
            return str(self.onebot.self_id) == bot and current()

        if not active():
            return
        # Reserve before the first await, across groups and private chats.
        now = self.clock()
        self.cooldowns = {u: t for u, t in self.cooldowns.items() if t > now}
        if user_id in self.cooldowns:
            return '等会儿再赞'
        self.cooldowns[user_id] = float('inf')
        try:
            return await self._top_up(event, user_id, int(bot), active)
        finally:
            self.cooldowns[user_id] = self.clock() + 600

    async def _read_votes(self, user_id, day, expected_uid=None):
        profile = await self.onebot.api('get_profile_like', {'user_id': user_id})
        rows = _vote_rows(profile, user_id)
        if expected_uid and expected_uid != profile.get('uid'):
            raise ValueError('profile changed')
        # SnowLuma may return 0 when it has not mapped an internal UID to a QQ number.
        self_uid = None
        if any(str(row.get('uin', 0)) == '0' for row in rows):
            own = await self.onebot.api('get_profile_like', {'user_id': 0})
            self_uid = own.get('uid') if isinstance(own, dict) else None
        return profile, _today_count(rows, self.onebot.self_id, self_uid, day)

    async def _verify(self, user_id, bot_id, profile, day, before, requested, current, *, delays=(0, 1, 2)):
        # An empty send_like ACK means the request was accepted. Only retry reads.
        observed = before
        readable = False
        for delay in delays:
            if delay:
                await self.pause(delay)
            if not current() or datetime.now(CHINA).date() != day:
                break
            try:
                _, count = await self._read_votes(user_id, day, profile.get('uid'))
            except Exception:
                break
            if not current():
                break
            readable = True
            observed = max(observed, count)
            if observed >= before + requested:
                break
        if readable and self.day == day and self.account_id == bot_id:
            self.confirmed[user_id] = observed
        return min(requested, observed - before), readable

    async def _send_like(self, user_id, times):
        """Send one write; a limit error on a batch may still have applied part."""
        try:
            result = await self.onebot.api('send_like', {'user_id': user_id, 'times': times})
            if result is False or isinstance(result, dict) and (
                result.get('success') is False or result.get('retcode', 0) != 0
                or result.get('status') in ('failed', 'error')
            ):
                detail = (result.get('message') or result.get('wording') or '') if isinstance(result, dict) else ''
                raise ValueError(detail)
            return times, False, None
        except Exception as exc:
            if _is_limit_reached(exc):
                # A single write is atomic, so a limit error there means zero.
                return (0 if times == 1 else times), True, None
            failure = _failure(exc)
            if getattr(exc, 'outcome_unknown', False) or isinstance(exc, TimeoutError):
                return times, False, failure
            return 0, False, failure

    async def _top_up(self, event, user_id, bot_id, current):
        day = datetime.now(CHINA).date()
        if day != self.day or bot_id != self.account_id:
            self.day = day
            self.account_id = bot_id
            self.confirmed.clear()
            self.capped.clear()
        if user_id in self.capped:
            return '今天已经赞满啦'
        try:
            profile, count = await self._read_votes(user_id, day)
        except ValueError:
            return '无法核对今天给你点了几个赞，未点赞。'
        except Exception as exc:
            return f'查询今日点赞数失败，未点赞。{_failure(exc)}。'
        if not current():
            return
        ceiling = self._ceiling()
        # A delayed counter must not cause another batch after cooldown.
        count = max(count, self.confirmed.get(user_id, 0))
        remaining = ceiling - count
        if remaining <= 0:
            return '今天已经赞满啦'
        before = count
        total = 0
        failure = None
        hit_limit = False
        short = False
        fallback_single = False
        while remaining > 0:
            times = min(MAX_BATCH_LIKES, remaining)
            async with self.send_lock:
                if self.last_send is not None:
                    elapsed = self.clock() - self.last_send
                    if elapsed < 0.5:
                        await self.pause(max(0.5, 0.75 - elapsed))
                if not current():
                    return
                if datetime.now(CHINA).date() != day:
                    return '已跨日，已停止点赞，未确认本次点赞数。'
                try:
                    asked, batch_limit, failure = await self._send_like(user_id, times)
                finally:
                    self.last_send = self.clock()
            if asked:
                # A batch limit error may have applied part of the request, so
                # read back before deciding whether a smaller batch is safe.
                confirmed, readable = await self._verify(
                    user_id, bot_id, profile, day, before, asked, current,
                    delays=(0, 1) if batch_limit else (0, 1, 2),
                )
                if not current():
                    return
            else:
                confirmed, readable = 0, False
            if confirmed:
                total += confirmed
                before += confirmed
                remaining = ceiling - before
            if failure:
                break
            if batch_limit:
                hit_limit = True
                if confirmed:
                    break
                if times == 1 and asked == 0:
                    break
                if not readable:
                    short = True
                    break
                # QQ refused the whole batch and readback proved no increase:
                # top up with single writes, which give exact limit feedback.
                fallback_single = True
                break
            if confirmed < asked:
                short = True
                break
        if fallback_single:
            requested = 0
            for _ in range(remaining):
                async with self.send_lock:
                    if self.last_send is not None:
                        elapsed = self.clock() - self.last_send
                        if elapsed < 0.5:
                            await self.pause(max(0.5, 0.75 - elapsed))
                    if not current():
                        return
                    if datetime.now(CHINA).date() != day:
                        return '已跨日，已停止点赞，未确认本次点赞数。'
                    try:
                        asked, batch_limit, failure = await self._send_like(user_id, 1)
                    finally:
                        self.last_send = self.clock()
                if asked:
                    requested += 1
                if failure:
                    break
                if batch_limit:
                    hit_limit = True
                    break
            if requested:
                confirmed, _ = await self._verify(user_id, bot_id, profile, day, before, requested, current)
                if not current():
                    return
                total += confirmed
                before += confirmed
                if confirmed < requested:
                    short = True
        if not current():
            return
        if hit_limit and self.day == day and self.account_id == bot_id and before > 0:
            self.capped.add(user_id)
            self.confirmed[user_id] = max(self.confirmed.get(user_id, 0), before)
        if failure:
            return f'点赞失败，{failure}。本次已确认 {total} 个赞，已停止。'
        if short:
            return (f'本次只确认了 {total} 个赞，其余未确认。' if total
                    else '未确认点赞生效，先不重复点啦。')
        if total == 0:
            if hit_limit:
                return '今天已经赞满啦' if before > 0 else '今天点赞已达上限，暂时点不了啦。'
            return '未确认点赞生效，先不重复点啦。'
        return total
