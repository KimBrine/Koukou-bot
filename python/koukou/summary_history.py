"""History completeness requires reaching the boundary and a second stable scan."""
import asyncio
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import time
from .messages import parse_message
from .forward_records import CHINA


def merge_records(history, captured, start, end=float('inf')):
    items = {}
    for record in history:
        if start <= record['time'] < end and str(record['id']) not in items:
            items[str(record['id'])] = record
    for record in captured:
        if not start <= record['time'] < end:
            continue
        previous = items.get(str(record['id']), {})
        item = {**record}
        if previous.get('replyId') and not item.get('replyId'):
            item['replyId'] = previous['replyId']
        if previous.get('forwards') and not item.get('forwards'):
            item['forwards'] = previous['forwards']
        elif item.get('forwards'):
            forwards = []
            for segment in item['forwards']:
                data = segment.get('data', {})
                old = next((s for s in previous.get('forwards', []) if s.get('data', {}).get('id') == data.get('id') and data.get('id')), None)
                forwards.append({**segment, 'data': {**data, 'preview': old['data']['preview']}} if not data.get('preview') and old and old['data'].get('preview') else segment)
            item['forwards'] = forwards
        items[str(record['id'])] = item
    return sorted(items.values(), key=lambda r: r['time'])


def record_message(message, self_id=''):
    if not isinstance(message, dict) or message.get('message_id') is None or not message.get('user_id'):
        raise ValueError('历史消息缺少实际身份或编号')
    parsed = parse_message(message.get('message', message.get('raw_message', '')))
    sender = message.get('sender', {})
    at = float(message.get('time') or 0)
    return {'id': str(message['message_id']), 'time': at, 'userId': str(message['user_id']),
            'name': sender.get('card') or sender.get('nickname') or str(message['user_id']), 'text': parsed.text,
            'replyId': parsed.reply_id, **({'forwards': parsed.forwards} if parsed.forwards else {})}


class SummaryHistory:
    def __init__(self, onebot, *, unrestricted=True, pause=asyncio.sleep, snowluma=False):
        self.onebot, self.unrestricted, self.pause = onebot, unrestricted, pause
        self.snowluma = snowluma

    async def latest_count(self, group, count, *, before_id, before_time=None):
        """Return the latest verified member messages before the command itself."""
        if type(count) is not int or count < 1:
            raise ValueError('群总结的消息条数必须是正整数')
        command_id = int(before_id)
        if not command_id:
            raise ValueError('无法确认群总结指令的消息编号')
        cutoff = float(before_time or 0)
        if not math.isfinite(cutoff) or cutoff < 0:
            raise ValueError('无法确认群总结指令的时间')
        account = str(self.onebot.self_id)
        identity = (account, self.onebot.timeline.session)
        cursor_key = 'message_id' if self.snowluma else 'message_seq'
        reverse_key = 'reverse_order' if self.snowluma else 'reverseOrder'
        page_size = min(200, max(20, count+1))
        records, seen_ids = [], {str(command_id)}
        pages = 0
        holes = 0

        def same_session():
            return identity == (str(self.onebot.self_id), self.onebot.timeline.session)

        def result(reason):
            return {'records': list(reversed(records)), 'complete': not reason, 'reason': reason,
                    'pages': pages, 'requestedCount': count, 'missing': holes}

        async def read(cursor):
            nonlocal pages
            if not same_session():
                raise RuntimeError('历史读取期间账号或连接变化')
            params = {'group_id': int(group), 'count': page_size}
            if cursor is not None:
                params.update({cursor_key: cursor, reverse_key: True})
            try:
                data = await self.onebot.api('get_group_msg_history', params, timeout=60)
            except TimeoutError:
                await self.pause(.7)
                if not same_session():
                    raise RuntimeError('历史读取期间账号或连接变化')
                data = await self.onebot.api('get_group_msg_history', params, timeout=60)
            if not same_session():
                raise RuntimeError('历史读取期间账号或连接变化')
            pages += 1
            if not isinstance(data, dict) or not isinstance(data.get('messages'), list):
                raise ValueError('QQ历史接口返回格式无效')
            rows = {}
            for message in data['messages']:
                record = record_message(message)
                sequence = int(message.get('real_seq') or message.get('message_seq') or 0)
                if (sequence < 1 or not math.isfinite(record['time']) or record['time'] <= 0
                        or message.get('group_id', group) not in (group, str(group), int(group))):
                    raise ValueError('群历史缺少有效的序号、时间或群号')
                previous = rows.get(sequence)
                if previous and previous[1]['id'] != record['id']:
                    raise ValueError('群历史同一序号返回了不同消息')
                rows[sequence] = (int(message.get(cursor_key) or 0), record)
            return sorted(rows.items(), reverse=True)

        def command_sequence(rows):
            return next((sequence for sequence, (_, record) in rows if record['id'] == str(command_id)), None)

        try:
            first = []
            if self.snowluma:
                try:
                    first = await read(command_id)
                except Exception as error:
                    if not re.search(r'消息.*不存在|message.*(?:not found|does not exist)', str(error), re.I):
                        raise
            anchored = command_sequence(first)
            page = first if anchored is not None else await read(None)
            expected = None
            used_cursors = set()
            for _ in range(64):
                if not page:
                    return result('history_unverified' if expected is not None else 'anchor_missing')
                if expected is None:
                    anchored = command_sequence(page)
                    if anchored is not None:
                        expected = anchored - 1
                    elif cutoff and min(row['time'] for _, (_, row) in page) < cutoff:
                        return result('anchor_missing')
                if expected is not None:
                    for seq, (_, record) in page:
                        if seq > expected:
                            continue
                        # SnowLuma drops QQ null-roam records (msgId=0) and a
                        # deleted/recalled message leaves a legitimate hole.
                        # A lower seq therefore means "unavailable", not "stale":
                        # skip the hole and keep walking back for readable rows.
                        # Out-of-order/duplicate rows still fail closed.
                        if seq < expected:
                            if not self.snowluma:
                                return result('history_unverified')
                            holes += expected-seq
                            expected = seq
                        if record['id'] in seen_ids or cutoff and record['time'] > cutoff:
                            return result('history_unverified')
                        expected -= 1
                        seen_ids.add(record['id'])
                        if record['userId'] != account:
                            records.append(record)
                            if len(records) == count:
                                return result('')
                    if expected == 0:
                        return result('history_exhausted')
                cursor = page[-1][1][0]
                if not cursor or cursor in used_cursors:
                    return result('history_unverified' if expected is not None else 'anchor_missing')
                used_cursors.add(cursor)
                page = await read(cursor)
            return result('history_unverified')
        except Exception:
            if not same_session():
                records.clear()
                return result('connection_changed')
            return result('api_failed')

    async def backfill(self, group, start, end, count=300, include_self=False, *, max_pages=None,
                       interactive_timeout=None):
        """Use a single bounded sweep for interactive callers and retain readable pages on expiry."""
        items, pages, reached, failed, complete = {}, 0, False, False, False
        retries, recoveries, restarts, stable, rounds = 0, 0, 0, 0, 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + interactive_timeout if interactive_timeout is not None else None
        last_round = 1 if deadline is not None else 5
        cursor_key = 'message_id' if self.snowluma else 'message_seq'
        reverse_key = 'reverse_order' if self.snowluma else 'reverseOrder'
        head, head_page = None, None
        identity = (self.onebot.self_id, self.onebot.timeline.session)
        def active():
            if identity != (self.onebot.self_id, self.onebot.timeline.session):
                raise RuntimeError('历史读取期间账号或连接变化，未确认完整')
        def order(message):
            return (float(message.get('time') or 0), int(message.get('real_seq', message.get('message_seq', 0)) or 0))
        def crossed_start(message):
            at = float(message.get('time') or 0)
            # An inclusive start can contain several messages in one second.
            return at > 0 and (at < start if self.snowluma else at <= start)
        def missing(error):
            return bool(re.search(r'消息.*不存在|message.*(?:not found|does not exist)', str(error), re.I))
        async def read(seq, reverse):
            nonlocal retries
            active()
            params = {'group_id': int(group), 'count': min(500, max(200, count))}
            if seq is not None:
                params[cursor_key] = int(seq)
            if reverse:
                params[reverse_key] = True
            async with asyncio.timeout_at(deadline):
                try:
                    data = await self.onebot.api('get_group_msg_history', params, timeout=60)
                except Exception as error:
                    transient = isinstance(error, TimeoutError) or bool(re.search('timeout|超时|ECONNRESET|temporary', str(error), re.I))
                    if not transient or retries >= 3:
                        raise
                    retries += 1; await self.pause(.7); active()
                    data = await self.onebot.api('get_group_msg_history', params, timeout=60)
            active()
            if not isinstance(data, dict) or not isinstance(data.get('messages'), list):
                raise ValueError('QQ历史接口返回格式无效')
            for message in data['messages']:
                record_message(message)
            return data['messages']
        async def page(seq, anchor_page):
            nonlocal recoveries
            try:
                return await read(seq, True)
            except Exception as error:
                if not missing(error):
                    raise
                anchor = next((m for m in anchor_page if str(m.get(cursor_key)) == str(seq)), None)
                candidates = sorted([m for m in anchor_page if m.get(cursor_key) and str(m[cursor_key]) != str(seq) and anchor and order(m) > order(anchor)], key=order)
                used = {str(seq)}
                for candidate in candidates:
                    if recoveries >= 6 or len(used) >= 4:
                        break
                    candidate_seq = str(candidate[cursor_key])
                    if candidate_seq in used:
                        continue
                    used.add(candidate_seq); recoveries += 1
                    try:
                        return await read(candidate[cursor_key], True)
                    except Exception as alternate:
                        if not missing(alternate):
                            raise
                raise error
        def add(messages):
            new = 0
            for message in messages:
                if head is not None and order(message) > order(head):
                    continue
                id = str(message['message_id'])
                if id not in items:
                    items[id] = message
                    new += start <= float(message.get('time') or 0) < end
            return new
        for round in range(1, last_round+1):
            if max_pages is not None and pages >= max_pages:
                break
            rounds = round
            try:
                # SnowLuma cursors are signed message IDs. Re-read from the
                # same head so late backfill is visible without following new chat.
                first = await page(head[cursor_key], head_page) if head is not None else await read(None, False)
            except Exception:
                failed = True; break
            if not first:
                failed = True; break
            if self.snowluma and head is None:
                head, head_page = max(first, key=order), first
                if not int(head.get(cursor_key) or 0):
                    failed = True; break
            pages += 1; new = add(first)
            seq = (min if self.snowluma else max)(first, key=order).get(cursor_key)
            if seq is None or self.snowluma and not int(seq):
                failed = True; break
            anchor_page, seen, covered, cursor_failed = first, set(), False, False
            if self.snowluma:
                covered = crossed_start(min(first, key=order))
            index = 0
            while not covered and (self.unrestricted or index < 60) and (max_pages is None or pages < max_pages):
                index += 1
                try:
                    messages = await page(seq, anchor_page)
                except Exception as error:
                    failed, cursor_failed = True, missing(error); break
                if not messages:
                    break
                pages += 1; new += add(messages)
                fresh = sum(str(m['message_id']) not in seen for m in messages)
                seen.update(str(m['message_id']) for m in messages)
                oldest = min(messages, key=order)
                if crossed_start(oldest):
                    covered = True; break
                next_seq = oldest.get(cursor_key)
                if next_seq is None or self.snowluma and not int(next_seq) or str(next_seq) == str(seq) or fresh == 0:
                    break
                seq, anchor_page = next_seq, messages
            if failed and cursor_failed and restarts < 2 and round < last_round:
                restarts += 1; failed = False; await self.pause(.7); continue
            if failed:
                break
            reached |= covered
            if covered and new == 0 and round > 1:
                complete = True; break
            stable = stable+1 if not covered and new == 0 else 0
            if stable >= 2:
                break
            if round < last_round:
                await self.pause(.7)
        records = [record_message(m) for m in items.values() if float(m.get('time') or 0) < end and str(m['user_id']) != self.onebot.self_id]
        times = [r['time'] for r in records if r['time'] > 0]
        timed_out = deadline is not None and failed and loop.time() >= deadline
        reason = ('' if complete else 'deadline' if timed_out else 'api_failed' if failed
                  else 'history_not_stable' if reached else 'start_not_reached')
        return {'records': records, 'complete': complete, 'reason': reason,
                'earliestSec': min(times) if times else 0, 'pages': pages, 'rounds': rounds,
                **({'rawMessages': list(items.values())} if include_self else {})}


class DailyArchive:
    def __init__(self, config, onebot):
        self.config, self.onebot = config, onebot
        self.root = config.data_dir / 'daily'

    def file(self, group, day):
        if not re.fullmatch(r'\d{1,15}', str(group)) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
            raise ValueError('归档目录无效')
        path = self.root / str(group) / (day+'.jsonl')
        if self.root.is_symlink() or path.parent.is_symlink() or path.is_symlink():
            raise ValueError('归档不支持符号链接')
        return path

    def capture(self, event, parsed):
        if not event.get('group_id') or not self.config.enabled('SUMMARY_ENABLED') or int(event['group_id']) not in self.config.ids('WHITELIST_GROUPS') | self.config.ids('SUMMARY_GROUPS') or str(event['user_id']) == self.onebot.self_id:
            return
        record = record_message(event)
        record.update(text=parsed.text, atBot=parsed.at_bot)
        day = datetime.fromtimestamp(record['time'] or time.time(), CHINA).strftime('%Y-%m-%d')
        file = self.file(event['group_id'], day)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open('a', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(record, ensure_ascii=False, separators=(',', ':'))+'\n')
            stream.flush(); os.fsync(stream.fileno())

    def read(self, group, days):
        result = []
        for day in days:
            file = self.file(group, day)
            if not file.exists():
                continue
            for line in file.read_text(encoding='utf-8-sig').splitlines():
                if not line.strip():
                    continue
                # A corrupt line is not silently counted as a complete local archive.
                value = json.loads(line)
                if not isinstance(value, dict) or not all(k in value for k in ['id', 'time', 'userId', 'text']):
                    raise ValueError('群消息归档损坏，请检查原文件')
                result.append(value)
        return result
