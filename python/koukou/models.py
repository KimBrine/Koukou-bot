"""OpenAI-compatible async model transport, preserving max reasoning on every retry."""
import asyncio
from contextlib import asynccontextmanager
import re
import json
import time


class ModelError(RuntimeError):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


class ModelQueueTimeout(TimeoutError):
    """An interactive request could not acquire a model slot."""


_LEAKED_REASONING_RE = re.compile(
    r"(?:"
    r"\bwait\s*(?:—|–|--|\s-\s)"
    r"|\blet\s+me\b[^.\n]{0,40}\b(?:revise|rewrite|rephrase|fix|adjust|try\s+again|reword)\b"
    r"|\bno\s+(?:emoji|kaomoji|emoticon)"
    r"|\bemoji\s*/\s*kaomoji\b"
    r"|\bkaomoji\b"
    r"|\bjust\s+pure\s+text\b"
    r"|\bself[- ]?correct"
    r"|\ballowed\s+this\s+turn\b"
    r"|\bpure\s+text\s+only\b"
    r")",
    re.I,
)
_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"))


def _latin_cjk_counts(text):
    return len(re.findall(r"[A-Za-z]", text)), len(re.findall(r"[\u4e00-\u9fff]", text))


def _is_leaked_chunk(chunk):
    if not _LEAKED_REASONING_RE.search(chunk):
        return False
    latin, cjk = _latin_cjk_counts(chunk)
    return latin >= 12 and latin >= cjk * 0.5


def _norm_for_dup(text):
    return re.sub(r'[\s"\'“”‘’「」]+', '', text)


def _is_near_dup(prev, curr):
    a, b = _norm_for_dup(prev), _norm_for_dup(curr)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    prefix = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        prefix += 1
    return prefix >= 6


def _strip_outer_quotes(text):
    s = text.strip()
    changed = True
    while changed and len(s) >= 2:
        changed = False
        for left, right in _QUOTE_PAIRS:
            if s.startswith(left) and s.endswith(right):
                inner = s[len(left):-len(right)].strip()
                if inner and left not in inner and right not in inner:
                    s = inner
                    changed = True
                    break
    return s


def _dedup_tail(text):
    s = text.strip()
    m = re.fullmatch(r'["\'“”‘’「」]\s*(.+?)\s*["\'“”‘’「」]\s*\1\s*', s, re.S)
    if m:
        return m.group(1).strip()
    m = re.search(r'(["\'“”‘’「」]?)([^\n"\'“”‘’「」]{4,}?)\s*["\'“”‘’「」]\s*\2\s*$', s)
    if m:
        return (s[:m.start()] + m.group(2)).strip()
    m = re.fullmatch(r'(.{6,}?)\s*\1', s, re.S)
    if m:
        return m.group(1).strip()
    return s


def _strip_leaked_reasoning(text):
    if not _LEAKED_REASONING_RE.search(text):
        return text
    paragraphs = [p.strip() for p in re.split(r"\r?\n\s*\r?\n+", text) if p.strip()]
    leaked_any = False
    kept = []
    for para in paragraphs:
        para_leaked = _is_leaked_chunk(para)
        sentences = [s.strip() for s in re.split(r"(?<=[。！？!?.])\s*|\r?\n+", para) if s.strip()]
        sent_leaked = any(_is_leaked_chunk(s) for s in sentences)
        if not para_leaked and not sent_leaked:
            kept.append(para)
            continue
        leaked_any = True
        clean_sents = []
        for s in sentences:
            if _is_leaked_chunk(s) or _LEAKED_REASONING_RE.search(s):
                continue
            latin, cjk = _latin_cjk_counts(s)
            if cjk == 0 and latin > 0:
                continue
            clean_sents.append(s)
        if clean_sents:
            kept.append("".join(clean_sents) if len(clean_sents) > 1 and all(_latin_cjk_counts(x)[1] > 0 for x in clean_sents) else "\n".join(clean_sents))
    if not leaked_any:
        return text
    if not kept:
        return ""
    deduped = []
    for para in kept:
        cleaned = _strip_outer_quotes(_dedup_tail(para))
        if not cleaned:
            continue
        while deduped and _is_near_dup(deduped[-1], cleaned):
            deduped.pop()
        deduped.append(cleaned)
    result = "\n\n".join(deduped).strip()
    return _strip_outer_quotes(_dedup_tail(result)) if result else ""


def clean_reply(text):
    text = str(text or "").strip()
    # Never forward leaked tool protocols or private reasoning as a chat message.
    if re.search(r"DSML|<\|.*?(?:tool|analysis)|<tool_call|<think>", text, re.I):
        return ""
    return _strip_leaked_reasoning(text)


class ModelClient:
    def __init__(self, session, *, api_key, base_url, model="deepseek-flash", timeout=180,
                 max_tokens=None, concurrency=2, retries=2, thinking=None):
        self.session, self.api_key, self.base_url, self.model = session, api_key, base_url.rstrip("/"), model
        self.timeout, self.max_tokens, self.retries, self.thinking = timeout, max_tokens, retries, thinking
        self.semaphore = asyncio.Semaphore(max(1, concurrency))

    def payload(self, system, messages, *, unlimited=False, tools=None, temperature=0.7, stream=False,
                reasoning_effort=None):
        body = {"model": self.model, "messages": [{"role": "system", "content": system}, *messages],
                "stream": stream, "temperature": temperature}
        if self.model.lower().startswith("deepseek"):
            body["reasoning_effort"] = reasoning_effort or "max"
        elif self.model.lower().startswith("qwen") and self.thinking is not None:
            body["enable_thinking"] = bool(self.thinking)
        if self.max_tokens and not unlimited:
            body["max_tokens"] = self.max_tokens
        if tools:
            body["tools"] = tools
        return body

    @asynccontextmanager
    async def _slot(self, timeout, timing):
        started = time.monotonic()
        acquired = False
        try:
            try:
                async with asyncio.timeout(timeout):
                    await self.semaphore.acquire()
                acquired = True
            except TimeoutError as error:
                raise ModelQueueTimeout() from error
            finally:
                if timing:
                    timing('排队', time.monotonic() - started, 0)
            yield
        finally:
            if acquired:
                self.semaphore.release()

    async def raw(self, system, messages, *, queue_timeout=None, request_budget=None, timing=None, **options):
        """The optional request budget starts once a slot is acquired and includes retries."""
        import aiohttp
        body = self.payload(system, messages, **options)
        if not self.api_key:
            raise ModelError("模型API Key未配置")
        async with self._slot(queue_timeout, timing), asyncio.timeout(request_budget):
            for attempt in range(self.retries + 1):
                started = time.monotonic()
                try:
                    async with self.session.post(self.base_url + "/chat/completions", json=body,
                            headers={"Authorization": f"Bearer {self.api_key}"},
                            timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=self.timeout or None) if body['stream'] else aiohttp.ClientTimeout(total=self.timeout or None)) as response:
                        if body['stream'] and response.status < 400 and response.content_type == 'text/event-stream':
                            chunks, finished = [], False
                            async for raw in response.content:
                                line = raw.decode('utf-8').strip()
                                if not line.startswith('data:'):
                                    continue
                                value = line[5:].strip()
                                if value == '[DONE]':
                                    break
                                try:
                                    data = json.loads(value)
                                except ValueError as exc:
                                    raise ModelError('模型流返回无效JSON，未发送半篇回答', 502) from exc
                                if not isinstance(data,dict):
                                    raise ModelError('模型流返回格式无效，未发送半篇回答',502)
                                if data.get('error'):
                                    raise ModelError('模型流错误 content_filter' if re.search('inspection|content|safety',str(data['error']),re.I) else '模型流错误',400)
                                choices=data.get('choices',[])
                                if not isinstance(choices,list):raise ModelError('模型流选择格式无效',502)
                                choice=choices[0] if choices else {}
                                if not isinstance(choice,dict) or not isinstance(choice.get('delta',{}),dict):
                                    raise ModelError('模型流选择格式无效，未发送半篇回答',502)
                                delta = choice.get('delta', {})
                                if delta.get('tool_calls'):
                                    raise ModelError('本轮总结不允许工具调用')
                                content = delta.get('content')
                                if isinstance(content, str):
                                    chunks.append(content)
                                reason = choice.get('finish_reason')
                                if reason == 'length':
                                    raise ModelError('模型输出被服务商截断，不发送半篇回答')
                                if reason in {'content_filter', 'safety'}:
                                    raise ModelError('模型内容检查未通过 content_filter', 400)
                                if reason:
                                    finished = True; break
                            if not finished:
                                raise ModelError('模型流提前中断，未发送半篇回答', 502)
                            return {'content': ''.join(chunks)}
                        try:data = await response.json(content_type=None)
                        except ValueError as error:
                            raise ModelError('模型返回无效JSON',response.status if response.status>=400 else 502) from error
                        if not isinstance(data,dict):raise ModelError('模型响应格式无效',502)
                        if response.status >= 400 or data.get('error'):
                            error=data.get('error') or {}
                            code=re.sub(r'[^A-Za-z0-9_.-]','',str(error.get('code','') if isinstance(error,dict) else ''))[:100]
                            # Do not expose API credentials or a provider's echoed request body.
                            raise ModelError(f"模型请求失败 HTTP {response.status} {code}", response.status if response.status>=400 else 400)
                        choices=data.get('choices')
                        if not isinstance(choices,list) or not choices or not isinstance(choices[0],dict):
                            raise ModelError('模型响应缺少完整回答',502)
                        choice=choices[0]
                        if choice.get("finish_reason") == "length":
                            raise ModelError("模型输出被服务商截断，不发送半篇回答")
                        if choice.get('finish_reason') in {'content_filter','safety'}:
                            raise ModelError('模型内容检查未通过 content_filter',400)
                        message=choice.get('message')
                        if not isinstance(message,dict) or message.get('content') is not None and not isinstance(message['content'],str):
                            raise ModelError('模型回答格式无效',502)
                        return message
                except (aiohttp.ClientError, TimeoutError, ModelError) as exc:
                    retryable = not isinstance(exc, ModelError) or exc.status == 429 or exc.status >= 500
                    if not retryable or attempt == self.retries:
                        raise
                finally:
                    if timing:
                        timing('请求', time.monotonic() - started, attempt+1)
                started = time.monotonic()
                try:
                    await asyncio.sleep(min(2 ** attempt, 16))
                finally:
                    if timing:
                        timing('重试间隔', time.monotonic() - started, attempt+1)

    async def chat(self, system, messages, **options):
        message = await self.raw(system, messages, **options)
        return clean_reply(message.get("content", ""))

    async def describe(self, system, text, images, **options):
        return await self.chat(system, [{"role": "user", "content": [{"type": "text", "text": text},
            *({"type": "image_url", "image_url": {"url": image}} for image in images)]}], **options)
