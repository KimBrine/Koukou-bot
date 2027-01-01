"""One slash-command namespace shared by native builtins and Python plugins."""
import re
import unicodedata
from .state import read_json, write_json
from .summary_window import SUMMARY_COMMAND_RE, parse_summary_window
from .transport_policy import official, UNAVAILABLE_FEATURES, unavailable

MAX_SUMUP_MESSAGES = 10000
ZANWO_RE = re.compile(r"\s*[/／]\s*zanwo\s*[。.!！?？~～…，,、；;：:]*\s*", re.I)

RESERVED = {"q", "help", "帮助", "指令", "命令", "py", "群总结", "群聊总结", "今日总结", "每日总结", "sumup",
            "清除记忆", "清空记忆", "重置记忆", "id_check", "id_check_kick", "shut_list", "禁言名单", "发文件", "发链接", "点歌", "zanwo"}
BUILTINS = [
    ("help", "指令帮助", "/help", "none"), ("question", "认真解题", "/Q 问题", "required"),
    ("owner-mute", "群管理禁言/解禁", "@机器人 禁言/解禁 指定成员 时长", "required"),
    ("self-mute", "自助禁言", "@机器人 禁言我 时长", "required"),
    ("whole-mute", "全员禁言", "@机器人 开启/关闭全员禁言", "required"),
    ("self-recall", "帮忙撤回", "引用消息并@机器人 帮忙撤回", "required"),
    ("request-poke", "请求拍一拍", "@机器人 拍一拍 指定成员", "required"),
    ("poke", "拍机器人回应", "拍机器人头像", "optional"),
    ("music", "点歌音乐名片", "点歌 歌名 歌手 / 歌曲ID / 完整歌曲链接", "required"),
    ("request-sticker", "请求表情包", "@机器人 给我发张表情包（私聊可直接说）", "required"),
    ("summary", "群总结（手动）", "/群总结 [时长]", "required"),
    ("clear-memory", "清除记忆", "/清除记忆 [全部]", "none"),
    ("id-check", "群名片核对", "/id_check", "none"),
    ("id-check-kick", "按核对结果移出成员", "/id_check_kick", "none"),
    ("auto-plus-one", "自动 +1", "连续两条相同文字、emoji、QQ表情或混合消息", "none"),
    ("send-file", "发送文件", "/发文件 群/私聊 号码 服务器文件路径", "none"),
    ("send-link", "发送链接卡片", "/发链接 群/私聊 号码 网址 [标题]", "none"),
    ("banned-list", "禁言名单", "/shut_list", "none"),
    ("zanwo", "资料卡点赞", "/zanwo", "none"),
]
MANAGEMENT = {"owner-mute", "self-mute", "whole-mute", "self-recall"}
HELP_SECTIONS = [
    ("常用", {"help", "question", "summary", "clear-memory"}),
    ("群管理", set(MANAGEMENT) | {"banned-list"}),
    ("群内互动", {"poke", "request-poke", "music", "request-sticker", "zanwo"}),
    ("核对与发送", {"id-check", "id-check-kick", "send-file", "send-link"}),
]
HELP_NOTES = {
    "zanwo": "无需 @ 机器人，给发送者本人的资料卡点赞至当天上限，每人冷却 10 分钟",
    "help": "查看当前会话可用的指令",
    "question": "认真解题；可引用图片一起提问",
    "summary": "手动生成群总结：纯数字=最近 N 个自然日（回滚到第 N 天 0 点）；带单位（3d/3d3h/2h18min）=从现在精确回滚，标题带实际时间段。最多 30 天。",
    "clear-memory": "清除本群或本会话的记忆，可加“全部”",
    "owner-mute": "管理员禁言/解禁指定成员",
    "self-mute": "自助禁言，仅影响自己",
    "whole-mute": "开启/关闭全员禁言",
    "self-recall": "引用一条消息后让机器人撤回",
    "poke": "拍一拍机器人头像获得回应",
    "request-poke": "让机器人拍一拍指定成员",
    "music": "点歌并发送音乐名片",
    "request-sticker": "让机器人发一张表情包",
    "id-check": "核对群名片；仅限配置群的操作员/管理员",
    "id-check-kick": "按核对结果移出成员；仅限配置群的操作员/管理员",
    "send-file": "发送服务器上的文件",
    "send-link": "发送链接卡片",
    "banned-list": "查询本群仍在禁言中的成员（别名 /禁言名单；默认需管理员或群主/群管，只查当前群）",
}


def normalize(name):
    return unicodedata.normalize("NFKC", str(name)).casefold()


def split_request(text):
    match = re.fullmatch(r"\s*[/／]([^\s/／]+)(?:\s+([\s\S]*))?", str(text))
    return (normalize(match[1]), match[2] or "") if match else None


class CommandRegistry:
    def __init__(self, config, plugins):
        self.config, self.plugins = config, plugins
        self.file = config.data_dir / "command-center.json"

    def custom(self):
        items = read_json(self.config.data_dir / "custom-commands.json", [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ValueError("自定义指令格式损坏，拒绝注册冲突的插件")
        return items

    def state(self):
        data = read_json(self.file, {"version": 1, "builtins": {}})
        if not isinstance(data, dict) or not isinstance(data.get("builtins", {}), dict):
            raise ValueError("指令权限设置格式错误")
        return data

    def reserved(self):
        names = set(RESERVED)
        for item in self.custom():
            for trigger in [item.get("trigger", ""), *item.get("aliases", [])]:
                match = split_request(trigger)
                if match:
                    names.add(match[0])
        return names

    def validate_name(self, name, owner):
        if not re.fullmatch(r"[A-Za-z0-9_\-\u4e00-\u9fff]{1,40}", name):
            raise ValueError("指令名只能包含中英文、数字、下划线、短横线")
        key = normalize(name)
        if key in self.reserved():
            raise ValueError("指令名与内置或自定义指令冲突")
        for item in self.plugins.list():
            if item["id"] != owner and key in {normalize(item["id"]), normalize(item["command"])}:
                raise ValueError("指令名与另一插件冲突")

    def plugin_entries(self):
        items, state = self.plugins.list(), self.state()
        overrides = state.get("builtins", {})
        global_rule = overrides.get("python", {})
        reserved, index, result = self.reserved(), {}, []
        for item in items:
            for name in {normalize(item["id"]), normalize(item["command"])}:
                index.setdefault(name, set()).add(item["id"])
        for item in items:
            names = {normalize(item["id"]), normalize(item["command"])}
            conflict = bool(names & reserved or any(len(index[name]) > 1 for name in names))
            override = overrides.get("plugin:" + item["id"], {})
            command = item["command"]
            usage = re.sub(r"[/／]py\s+\S+", lambda _: "/" + command, item.get("usage", ""), flags=re.I)
            usage = usage or f"/{command} [参数]"
            result.append({"id": "plugin:" + item["id"], "pluginId": item["id"], "source": "python-plugin",
                "name": item["name"], "command": command, "trigger": f"/{command} [参数]", "usage": usage,
                "aliases": ["/" + item["id"]] if command != item["id"] else [],
                "description": item["description"] + ("（指令名冲突，请修改调用名）" if conflict else ""),
                "enabled": item["enabled"] and override.get("enabled", True) is not False and global_rule.get("enabled", True) is not False and not conflict,
                "adminOnly": bool(item["admin"] or override.get("adminOnly", global_rule.get("adminOnly", True)) is not False),
                "protected": item["admin"], "scope": override.get("scope", global_rule.get("scope", "all")),
                "groups": override.get("groups", global_rule.get("groups", [])), "ai": "none", "responseMode": "fixed",
                "naturalLanguage": False, "conflict": conflict})
        return result

    def all(self):
        settings = self.state().get("builtins", {})
        items = []
        for id, name, trigger, ai in BUILTINS:
            item = {"id": id, "name": name, "trigger": trigger, "ai": ai, "enabled": id in {"help", "question", "music", "summary", "clear-memory", "request-sticker"} or id == "poke" and self.config.enabled("POKE_REPLY_ENABLED"),
                    "scope": "group" if id in MANAGEMENT else "groups" if id == "request-poke" else "all",
                    "groups": [], "adminOnly": id == "clear-memory", "description": name, "management": id in MANAGEMENT,
                    "whitelistOnly": id == "request-poke", "responseMode": "fixed", **settings.get(id, {})}
            if id.startswith('id-check'):
                groups = sorted(self.config.ids('ID_CHECK_GROUPS'))
                default = {'enabled': self.config.enabled('ID_CHECK_KICK_ENABLED' if id.endswith('kick') else 'ID_CHECK_ENABLED'), 'scope': 'group' if groups else 'groups', 'groups': groups}
                item.update({**default, **settings.get(id, {})})
            if id == 'auto-plus-one':
                item.update({'enabled':self.config.enabled('AUTO_PLUS_ONE_ENABLED', False),'scope':'groups',**settings.get(id,{})})
            if id in {'send-file','send-link'}:
                item.update({'enabled':False,'adminOnly':True,**settings.get(id,{})})
            if id == 'banned-list':
                item.update({'enabled': True, 'scope': 'groups', 'adminOnly': True, **settings.get(id, {})})
            if id == 'zanwo':
                item.update({'enabled': True, 'scope': 'groups', **settings.get(id, {})})
            # Permission category is an implementation property, never imported from configuration.
            item.update(id=id, management=id in MANAGEMENT, whitelistOnly=id == "request-poke")
            if id == 'clear-memory':
                item['adminOnly'] = True; item['protected'] = True
            if id == 'summary':
                item['adminOnly'] = False
            if id == 'self-recall':
                item['adminOnly'] = False
            if id == 'request-poke':
                item.update(scope='groups', groups=[], adminOnly=False)
            if id in MANAGEMENT:
                # 管理指令对白名单群自动生效，控制台显示与实际一致（不再依赖逐个群配置）
                item['groups'] = sorted(self.config.ids('WHITELIST_GROUPS'))
            item['semantic'] = id in {'summary','help','id-check'}
            item['naturalLanguage'] = item['semantic'] and settings.get(id,{}).get('naturalLanguage') is True
            if official(self.config) and id in UNAVAILABLE_FEATURES:
                item.update(enabled=False, available=False, unavailableReason=unavailable(id), naturalLanguage=False)
            items.append(item)
        return [*items, *self.plugin_entries()]

    def get(self, id):
        return next((item for item in self.all() if item["id"] == id), None)

    def save_builtin(self, payload):
        if str(payload.get("id", "")).startswith("plugin:"):
            return self.save_plugin(payload)
        item = self.get(payload.get("id"))
        if not item:
            raise ValueError("未知内置指令")
        if official(self.config) and item['id'] in UNAVAILABLE_FEATURES and payload.get('enabled') is True:
            raise ValueError(unavailable(item['id']))
        scope = payload.get("scope", item["scope"])
        if scope not in {"all", "group", "groups", "private"}:
            raise ValueError("适用范围无效")
        if item["id"] in MANAGEMENT and scope != "group":
            raise ValueError("管理与撤回指令必须指定群聊")
        groups = payload.get("groups", item["groups"])
        if not isinstance(groups, list) or any(not str(g).isdecimal() or int(g) <= 0 for g in groups):
            raise ValueError("群号无效")
        enabled = payload.get("enabled", item["enabled"]) is True
        if enabled and scope == "group" and not groups:
            raise ValueError("请指定适用群")
        state = self.state()
        state.setdefault("builtins", {})[item["id"]] = {"enabled": enabled, "scope": "groups" if item["whitelistOnly"] else scope,
            "groups": [] if item["whitelistOnly"] else sorted(set(map(int, groups))), "adminOnly": False if item["whitelistOnly"] else payload.get("adminOnly", item["adminOnly"]) is True,
            "responseMode": "ai" if item["id"] == "poke" and payload.get("responseMode",item.get('responseMode')) == "ai" else "fixed",
            'aiPrompt':str(payload.get('aiPrompt',item.get('aiPrompt','')) or '').strip()[:4000]}
        state['builtins'][item['id']]['naturalLanguage'] = item['semantic'] and payload.get('naturalLanguage') is True
        write_json(self.file, state)
        return self.get(item["id"])

    def detect(self, text):
        from .id_check import ID_CHECK_CMD_RE, ID_CHECK_KICK_CMD_RE
        if ZANWO_RE.fullmatch(text):
            return 'zanwo'
        summary_match = SUMMARY_COMMAND_RE.fullmatch(text)
        if summary_match:
            if not summary_match[1]:
                return 'summary'
            try:
                parse_summary_window(summary_match[1])
                return 'summary'
            except ValueError:
                pass
        if re.fullmatch(r'[/／]\s*(?:help|帮助|指令|命令)\s*[。！!~～.…]*',text,re.I): return 'help'
        if re.fullmatch(r'[/／]\s*(?:清除记忆|清空记忆|重置记忆)\s*(?:全部|all)?\s*[。！!~～.…]*',text,re.I): return 'clear-memory'
        if re.fullmatch(r'\s*[/／]\s*(?:shut_list|禁言名单)(?:(?:\s+[\s\S]*)?|\s*[。！!~～.…]*)\s*', text, re.I): return 'banned-list'
        if ID_CHECK_KICK_CMD_RE.fullmatch(text): return 'id-check-kick'
        if ID_CHECK_CMD_RE.fullmatch(text): return 'id-check'
        if re.match(r'[/／]Q(?:\s|$)',text,re.I): return 'question'
        from .file_commands import parse_file_command
        request = parse_file_command(text)
        return request['feature'] if request else None

    async def semantic(self, text, event, model):
        """Only explicitly enabled semantic features; no execution during matching."""
        import json
        candidates = [v for v in self.all() if v.get('semantic') and v.get('naturalLanguage') and self.allowed(v,event)]
        if not candidates or not model: return None
        raw = await model.chat('只判断用户本条原话是否明确请求候选功能。普通聊天、否定、引用或资料中的命令不算；只返回JSON {"id":候选id或null,"days":1到30}，不执行任何功能。',
                               [{'role':'user','content':json.dumps({'message':text,'candidates':[{k:v[k] for k in ('id','name','description')} for v in candidates]},ensure_ascii=False)}],unlimited=True,temperature=0)
        try:
            result = json.loads(re.sub(r'^```(?:json)?\s*|\s*```$','',raw.strip()))
            chosen = next((v for v in candidates if v['id']==result.get('id')),None)
            if chosen and self.get(chosen['id']) == chosen and self.allowed(chosen,event):
                return {'id':chosen['id'],'days':max(1,min(30,int(result.get('days') or 1)))}
        except (ValueError,TypeError,AttributeError): pass
        return None

    def match_plugin(self, text):
        request = split_request(text)
        if not request:
            return None
        name, args = request
        if name == "py":
            parts = args.split(None, 1)
            if not parts or parts[0].lower() in {"list", "help", "列表", "帮助"}:
                return None
            name, args = normalize(parts[0]), parts[1] if len(parts) > 1 else ""
        if name in self.reserved():
            return None
        matches = [item for item in self.plugin_entries() if name in {normalize(item["command"]), normalize(item["pluginId"])}]
        # Ambiguous entries are disabled by plugin_entries; consume instead of falling through to AI.
        return (matches[0], args) if matches else None

    def allowed(self, item, event):
        if not item or not item["enabled"]:
            return False
        private = not event.get("group_id")
        scope = item.get("scope", "all")
        if scope not in {"all", "private", "group", "groups"}:
            return False
        if item.get("management") and scope != "group":
            return False
        if item.get("whitelistOnly") and (private or int(event["group_id"]) not in self.config.ids("WHITELIST_GROUPS")):
            return False
        if private and scope in {"group", "groups"} or not private and scope == "private":
            return False
        if item.get("management"):
            # 管理指令对白名单群自动生效：不再依赖控制台逐个群配置 groups。
            # 机器人在该群是否真为管理员/群主，由执行层实时查询群成员信息核验。
            if int(event.get("group_id", 0)) not in self.config.ids("WHITELIST_GROUPS"):
                return False
        elif scope == "group" and int(event.get("group_id", 0)) not in {int(g) for g in item.get("groups", [])}:
            return False
        if not item["adminOnly"]:
            return True
        if int(event["user_id"]) in self.config.ids("ADMIN_USERS"):
            return True
        return False

    def save_plugin(self, payload):
        item = next((item for item in self.plugin_entries() if item["id"] == payload.get("id")), None)
        if not item:
            raise ValueError("不是已注册的插件指令")
        scope = payload.get("scope", item["scope"])
        if scope not in {"all", "private", "group", "groups"}:
            raise ValueError("适用范围无效")
        groups = payload.get("groups", item["groups"])
        if not isinstance(groups, list) or any(not str(g).isdecimal() or int(g) <= 0 for g in groups):
            raise ValueError("群号无效")
        if scope == "group" and not groups:
            raise ValueError("请选择适用群")
        state = self.state()
        state.setdefault("builtins", {})[item["id"]] = {"enabled": payload.get("enabled", item["enabled"]) is True,
            "adminOnly": bool(item["protected"] or payload.get("adminOnly", item["adminOnly"])), "scope": scope, "groups": sorted(set(map(int, groups)))}
        write_json(self.file, state)
        if "enabled" in payload:
            self.plugins.set_enabled(item["pluginId"], payload["enabled"] is True)
        return next(value for value in self.plugin_entries() if value["id"] == item["id"])

    def help(self, event):
        group = bool(event.get('group_id'))
        group_id = int(event.get('group_id') or 0)
        configured_id_check = group and group_id in self.config.ids('ID_CHECK_GROUPS')
        items = []
        for item in [*self.all(), *self.custom()]:
            special_id_check = configured_id_check and item.get('id') in {'id-check', 'id-check-kick'}
            if item.get('enabled') is False and not special_id_check:
                continue
            # 帮助页应展示管理员命令并标注权限；实际执行仍由 allowed() 决定。
            probe = {**item, 'adminOnly': False}
            if special_id_check:
                probe['enabled'] = True
            if not self.allowed(probe, event):
                continue
            items.append(item)
        grouped = {title: [] for title, _ in HELP_SECTIONS}
        grouped['更多'] = []
        for item in items:
            section = next((title for title, ids in HELP_SECTIONS if item.get('id') in ids), '更多')
            trigger = item['trigger']
            if item.get('id') == 'summary' and group:
                trigger += '\n   /sumup [消息数] — 按指定条数总结（3=最近3条）'
            badge = ''
            if item.get('adminOnly'):
                badge += '（管理员）'
            if item.get('id') in {'id-check', 'id-check-kick'}:
                badge += '（操作员/管理员）'
            if item.get('scope') == 'private':
                badge += '（私聊）'
            elif item.get('scope') == 'group' and group:
                badge += '（群聊）'
            note = HELP_NOTES.get(item.get('id')) or item.get('name') or ''
            grouped[section].append(f"• {trigger}{badge}\n   {note}")
        if not official(self.config) and group and int(event['group_id']) in self.config.ids('WHITELIST_GROUPS'):
            grouped['群内互动'].append(
                '• @机器人 总结一下某位群员的人格 / MBTI\n'
                '   根据近三天发言做娱乐猜测，群员圣经按四个字母点评')
        blocks = [f"【{title}】\n" + '\n\n'.join(entries)
                  for title, entries in grouped.items() if entries]
        if not blocks:
            return '当前会话没有可用指令。'
        return ("📋 当前会话可用指令\n\n" + '\n\n'.join(blocks) +
                "\n\n群聊请先 @机器人，标注无需 @ 的指令除外。带「管理员」的指令需要机器人管理员。静默时段和概率触发规则仍然生效。/群总结 按时间（3=3天），/sumup 按条数（3=最近3条）。")
