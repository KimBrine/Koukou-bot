"""Read-only /banned_list query backed by OneBot get_group_shut_list."""
from datetime import datetime
import math
import re
import unicodedata

from .forward_records import CHINA

PAGE_SIZE = 10
MAX_NAME_LEN = 40
UNSUPPORTED_RE = re.compile(r"unsupported|not[\s_-]?found|unknown|not[\s_-]?implemented|1404|不支持|未实现", re.I)


def _positive_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if text.isascii() and text.isdecimal():
        number = int(text)
        return number if number > 0 else None
    return None


def _clean_name(value):
    if value is None:
        return ""
    text = "".join(ch for ch in str(value) if unicodedata.category(ch) not in {"Cc", "Zl", "Zp"})
    return text.strip()[:MAX_NAME_LEN].strip()


def format_remaining(seconds):
    total_minutes = max(1, math.ceil(seconds / 60))
    if total_minutes >= 24 * 60:
        days, hours = divmod(total_minutes // 60, 24)
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if total_minutes >= 60:
        hours, mins = divmod(total_minutes, 60)
        return f"{hours}小时{mins}分" if mins else f"{hours}小时"
    return f"{total_minutes}分"


def _format_api_error(exc):
    detail = re.sub(r"\s+", " ", str(exc or "")).strip()
    if UNSUPPORTED_RE.search(detail):
        return "当前协议端不支持查询禁言名单。"
    if detail:
        return f"查询禁言名单失败：{detail[:120]}"
    return "查询禁言名单失败，请稍后重试。"


class BannedList:
    """Query active group mutes for the current chat without mutating state."""

    def __init__(self, config, onebot, *, now=None):
        self.config = config
        self.onebot = onebot
        self.now = now or (lambda: datetime.now(CHINA).timestamp())

    async def _is_authorized(self, group_id, raw_user, *, current):
        if not current():
            return None
        user_id = _positive_int(raw_user)
        if user_id is None:
            return False
        if user_id in self.config.ids("ADMIN_USERS"):
            return True
        try:
            info = await self.onebot.api(
                "get_group_member_info",
                {"group_id": group_id, "user_id": user_id, "no_cache": True},
            )
        except Exception:
            return False
        if not current():
            return None
        if not isinstance(info, dict):
            return False
        if info.get("user_id") is not None and str(info.get("user_id")) != str(user_id):
            return False
        return str(info.get("role") or "").strip().lower() in {"owner", "admin"}

    async def run(self, event, *, current=lambda: True, policy=None):
        if isinstance(policy, dict) and policy.get("enabled") is False:
            return []
        group_id = _positive_int(event.get("group_id"))
        if group_id is None:
            return "请在群里使用本指令。"
        if isinstance(policy, dict):
            scope = policy.get("scope", "groups")
            if scope == "private":
                return []
            if scope == "group" and group_id not in {int(g) for g in policy.get("groups", [])}:
                return []
        admin_only = policy.get("adminOnly", True) if isinstance(policy, dict) else True
        if admin_only:
            authorized = await self._is_authorized(group_id, event.get("user_id"), current=current)
            if authorized is None:
                return []
            if not authorized:
                return "禁言名单仅管理员可查。"
        if not current():
            return []
        try:
            raw = await self.onebot.api("get_group_shut_list", {"group_id": group_id})
        except Exception as exc:
            return [] if not current() else _format_api_error(exc)
        if not current():
            return []
        if not isinstance(raw, list):
            return "查询禁言名单失败：协议端返回格式无效。"

        now_ts = float(self.now())
        entries_by_uid = {}
        for row in raw:
            if not isinstance(row, dict):
                continue
            uid_int = _positive_int(row.get("user_id"))
            if uid_int is None:
                continue
            raw_until = row.get("shut_up_time")
            if isinstance(raw_until, bool) or raw_until is None:
                continue
            try:
                until = float(raw_until)
            except (ValueError, TypeError, OverflowError):
                continue
            if not math.isfinite(until):
                continue
            if until > 1e12:
                until /= 1000.0
            remaining = until - now_ts
            if remaining <= 0 or not math.isfinite(remaining):
                continue
            uid = str(uid_int)
            name = _clean_name(row.get("nickname") or row.get("card"))
            prev = entries_by_uid.get(uid)
            if prev is None or remaining > prev[0]:
                entries_by_uid[uid] = (remaining, uid_int, name or (prev[2] if prev else ""))

        if not entries_by_uid:
            return "当前没有被禁言的成员。"

        ordered = sorted(entries_by_uid.values(), key=lambda item: (-item[0], item[1]))
        total = len(ordered)
        page_count = math.ceil(total / PAGE_SIZE)
        messages = []
        for page_index in range(page_count):
            chunk = ordered[page_index * PAGE_SIZE:(page_index + 1) * PAGE_SIZE]
            header = f"禁言名单（{total} 人）" if page_count == 1 else f"禁言名单（{total} 人，第 {page_index + 1}/{page_count} 页）"
            lines = [header]
            for remaining, uid_int, name in chunk:
                uid = str(uid_int)
                if name and name != uid:
                    lines.append(f"• {name}（{uid}）剩余 {format_remaining(remaining)}")
                else:
                    lines.append(f"• {uid} 剩余 {format_remaining(remaining)}")
            messages.append("\n".join(lines))
        return messages[0] if len(messages) == 1 else messages
