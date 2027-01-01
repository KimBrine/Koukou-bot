"""Per-report preparation deadlines and conservative outgoing receipt classification."""
import asyncio
from datetime import datetime
import re
import time
from .forward_records import CHINA


class SummarySendUncertain(RuntimeError):
    code = 'SUMMARY_SEND_UNCERTAIN'
    outcome_unknown = True


class SummaryMuted(RuntimeError):
    code = 'SUMMARY_MUTED'


class SummaryDeadlineExceeded(TimeoutError):
    code = 'SUMMARY_DEADLINE'


def ambiguous_send(error):
    return isinstance(error, (asyncio.CancelledError, TimeoutError)) or getattr(error, 'outcome_unknown', False) or getattr(error, 'code', '') == 'SUMMARY_SEND_UNCERTAIN' or bool(re.search(
        r'超时|timeout|连接.*(?:中断|断开)|WebSocket|socket|ECONNRESET|'
        r'send (?:group|private) message (?:rejected|failed)|'
        r'group message delivery was not confirmed|failed to decode SendMessageResponse',
        str(error), re.I,
    ))


def receipt_id(result):
    value = str(result.get('message_id', '')) if isinstance(result, dict) else ''
    if not re.fullmatch(r'-?\d+', value) or int(value) == 0:
        raise SummarySendUncertain('QQ 未返回有效的报告消息编号，发送结果待历史核验')
    return value


async def group_mute_state(onebot, group, account, *, now):
    """Return ('self', until) or ('all', 0) when the bot cannot send here."""
    try:
        info = await onebot.api('get_group_member_info', {'group_id': int(group), 'user_id': int(account), 'no_cache': True})
    except Exception:
        info = None
    if isinstance(info, dict) and (info.get('user_id') is None or str(info.get('user_id')) == str(account)):
        until = info.get('shut_up_timestamp')
        if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
            return 'self', int(until)
    try:
        info = await onebot.api('get_group_info', {'group_id': int(group), 'no_cache': True})
    except Exception:
        info = None
    if isinstance(info, dict) and info.get('group_all_shut'):
        return 'all', 0
    return None, 0


def mute_message(kind, until):
    if kind == 'all':
        return '本群当前处于全员禁言状态，本次未发送。'
    when = datetime.fromtimestamp(until, CHINA).strftime('%m-%d %H:%M')
    return f'机器人在本群被禁言至 {when}，本次未发送。'


class SummaryDeadline:
    def __init__(self, config):
        self.minutes = max(2, min(30, config.number('SUMMARY_TASK_TIMEOUT_MINUTES', 6)))
        self.deadline = None if config.enabled('SUMMARY_UNRESTRICTED', True) else time.monotonic()+self.minutes*60

    async def wait(self, awaitable):
        if self.deadline is None:
            return await awaitable
        timer = asyncio.timeout(max(.001, self.deadline-time.monotonic()))
        try:
            async with timer:
                return await awaitable
        except TimeoutError as error:
            if not timer.expired():
                raise
            raise SummaryDeadlineExceeded(f'群总结准备超过 {self.minutes:g} 分钟，已取消本群任务') from error
