"""Sender-only OneBot profile likes. Never retry an ambiguous write."""
import asyncio
from datetime import datetime
import re
import time

from .forward_records import CHINA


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


def _svip(info, bot_id):
    if not isinstance(info, dict):
        return None
    identities = {str(info[k]) for k in ('target_uin', 'user_id', 'uin') if k in info}
    if identities != {str(bot_id)}:
        return None
    # QQ level and group level are not subscription tiers.
    for key in ('is_svip', 'isSvip', 'isSVIP', 'is_super_vip'):
        value = str(info.get(key, '')).lower()
        if value in ('true', '1'):
            return True
        if value in ('false', '0'):
            return False
    if str(info.get('vip_type', '')).upper() in ('SVIP', 'SSVIP'):
        return True
    return None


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
        self.day = None
        self.send_lock = asyncio.Lock()
        self.last_send = None

    async def _limit(self, event, bot_id):
        # 额度取决于点赞的机器人账号。SVIP 无法判定时按普通上限。
        params = {'user_id': bot_id}
        if self.config.get('ONEBOT_IMPLEMENTATION', '').lower() == 'snowluma':
            action = '_get_friend_dress'
        elif event.get('group_id'):
            action = 'get_group_member_info'
            params['group_id'] = int(event['group_id'])
        else:
            action = 'get_stranger_info'
        try:
            member = await self.onebot.api(action, params)
        except Exception:
            member = None
        if action == '_get_friend_dress' and isinstance(member, dict) and 'target_uin' not in member:
            member = None
        key, cap = ('ZANWO_SVIP_LIMIT', 20) if _svip(member, bot_id) else ('ZANWO_LIMIT', 10)
        limit = str(self.config.get(key, cap)).strip()
        return min(int(limit), cap) if re.fullmatch(r'[1-9][0-9]{0,3}', limit) else cap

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

    async def _verify(self, user_id, profile, day, before, requested, current):
        # An empty send_like ACK means the request was accepted. Only retry reads.
        observed = before
        for delay in (0, 1, 2):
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
            observed = max(observed, count)
            if observed >= before + requested:
                break
        if self.day == day:
            self.confirmed[user_id] = observed
        return min(requested, observed - before)

    async def _top_up(self, event, user_id, bot_id, current):
        day = datetime.now(CHINA).date()
        if day != self.day:
            self.day = day
            self.confirmed.clear()
        try:
            profile, count = await self._read_votes(user_id, day)
        except ValueError:
            return '无法核对今天给你点了几个赞，未点赞。'
        except Exception as exc:
            return f'查询今日点赞数失败，未点赞。{_failure(exc)}。'
        if not current():
            return
        limit = await self._limit(event, bot_id)
        if not current():
            return
        # A delayed counter must not cause another batch after cooldown.
        count = max(count, self.confirmed.get(user_id, 0))
        remaining = limit - count
        if remaining <= 0:
            return '今天已经赞满啦'
        failure = None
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
                    result = await self.onebot.api('send_like', {'user_id': user_id, 'times': 1})
                    if result is False or isinstance(result, dict) and (
                        result.get('success') is False or result.get('retcode', 0) != 0
                        or result.get('status') in ('failed', 'error')
                    ):
                        raise ValueError(result.get('message', '') if result else '')
                    requested += 1
                except Exception as exc:
                    failure = _failure(exc)
                    if getattr(exc, 'outcome_unknown', False) or isinstance(exc, TimeoutError):
                        requested += 1
                    break
                finally:
                    self.last_send = self.clock()
        confirmed = await self._verify(user_id, profile, day, count, requested, current) if requested else 0
        if failure:
            return f'点赞失败，{failure}。本次已确认 {confirmed} 个赞，已停止。'
        if confirmed != requested:
            return (f'本次只确认了 {confirmed} 个赞，其余未确认。' if confirmed
                    else '未确认点赞生效，先不重复点啦。')
        return confirmed
