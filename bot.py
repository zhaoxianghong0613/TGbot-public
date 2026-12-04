#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tg-bot —— Telegram 聊天机器人 + OpenAI 兼容 API

设计要点
  * 纯标准库（Python 3.8+），不需要 pip install，任何 Linux/Docker/Android 都能跑
  * 两种接入方式：
      - 长轮询（getUpdates）：无需公网 IP/域名/webhook，适合本地或内网
      - webhook（HTTP 服务）：适合网站/服务器部署，放 nginx/caddy 反代后面即可
  * 配置全部来自环境变量或 .env 文件，代码里不含任何 key
  * 访问控制：CHAT_SCOPE 控制「仅私聊 / 私聊+白名单群」，ALLOWED_GROUP_IDS 指定可用的群
  * 单聊直接回；群聊按 @提及 / 回复机器人 触发
  * 按 chat_id 维护多轮上下文，带轮数与字符上限
  * 网络异常 / 401 / 404 / 429 / 5xx / 超时 都翻译成可读回复 + 日志

用法
  python3 bot.py --check              # 自检：校验配置、Telegram token、AI 接口连通性
  python3 bot.py                      # 长轮询模式启动（本地/内网）
  python3 bot.py --webhook            # webhook 模式启动（网站/服务器，需公网 https）
  python3 bot.py --set-webhook        # 只注册 webhook（配合已有反代/外部服务）
  python3 bot.py --delete-webhook     # 注销 webhook，切回长轮询
  python3 bot.py --ids                # 抓取最近消息里的 chat_id（配白名单用）
  python3 bot.py --config /path/to/.env
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

VERSION = "1.0.0"
LOG = logging.getLogger("tgbot")

TG_API = "https://api.telegram.org/bot{token}/{method}"
TG_FILE_API = "https://api.telegram.org/file/bot{token}/{path}"

# Telegram 单条消息硬上限 4096 字符，留余量
MSG_CHUNK = 3800

# webhook 请求体上限（Telegram update 正常远小于此值）
MAX_UPDATE_BYTES = 1 * 1024 * 1024

# 去重窗口：记住最近多少个 update_id，防重放重复计费
SEEN_MAX = 2048

STOP = threading.Event()
_SSL_CTX: Optional[ssl.SSLContext] = None

# 等待 AI 回复期间，每隔这么多秒发一次「正在思考」提示。
# 推理模型单次可能要几十秒，没有提示的话用户端完全静默，看起来像卡死。
TYPING_HEARTBEAT_SEC = 20


# --------------------------------------------------------------------------- 配置

class ConfigError(Exception):
    pass


DEFAULTS = {
    "AI_SYSTEM_PROMPT": "你是一个乐于助人的中文助理，回答简洁准确。",
    "AI_TEMPERATURE": "0.7",
    "AI_MAX_TOKENS": "0",
    "AI_TIMEOUT": "60",
    "AI_RETRIES": "2",
    "GROUP_TRIGGER": "both",      # mention | reply | both | always
    "MAX_TURNS": "8",
    "MAX_CHARS": "6000",
    "CONTEXT_TTL": "3600",
    "LOG_LEVEL": "INFO",
    "CHAT_SCOPE": "all",          # all | private | private+groups
    "ALLOWED_GROUP_IDS": "-1003834705402",      # 仅群/超级群白名单，逗号或空格分隔
    "WEBHOOK_LISTEN_HOST": "0.0.0.0",
    "WEBHOOK_LISTEN_PORT": "8080",
    "WEBHOOK_PATH": "/hook",
}


def load_env_file(path: str) -> Dict[str, str]:
    """解析 KEY=VALUE 形式的 .env；支持 # 注释、export 前缀、单双引号。"""
    out: Dict[str, str] = {}
    if not path or not os.path.isfile(path):
        return out
    # utf-8-sig：吃掉 Windows 编辑器写入的 BOM，否则第一个键名会变成 \ufeffXXX
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            # 引号优先：被引号完整包裹时原样取值，引号内的 "#" 不算注释
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            else:
                # 只有未被引号包裹才切行尾注释（# 前可以是空格或 tab）
                for i, ch in enumerate(val):
                    if ch == "#" and (i == 0 or val[i - 1] in " \t"):
                        val = val[:i].rstrip()
                        break
            if key:
                out[key] = val
    return out


@dataclass
class Config:
    bot_token: str
    ai_base_url: str
    ai_api_key: str
    ai_model: str
    ai_system_prompt: str = DEFAULTS["AI_SYSTEM_PROMPT"]
    ai_temperature: float = 0.7
    ai_max_tokens: int = 0
    ai_timeout: int = 60
    ai_retries: int = 2
    group_trigger: str = "both"
    max_turns: int = 8
    max_chars: int = 6000
    context_ttl: int = 3600
    allowed_chat_ids: List[int] = field(default_factory=list)
    chat_scope: str = "all"                    # all | private | private+groups
    allowed_group_ids: List[int] = field(default_factory=list)
    webhook_listen_host: str = "0.0.0.0"
    webhook_listen_port: int = 8080
    webhook_path: str = "/hook"
    webhook_base_url: str = ""
    webhook_url_full: str = ""
    webhook_secret: str = ""
    parse_mode: str = ""          # "" | "HTML" | "Markdown"
    log_level: str = "INFO"
    log_file: str = ""
    state_file: str = ""
    ai_extra: Dict[str, Any] = field(default_factory=dict)

    def masked(self) -> Dict[str, str]:
        def mask(v: str) -> str:
            if not v:
                return "(空)"
            if len(v) <= 8:
                return "*" * len(v)
            return v[:4] + "*" * (len(v) - 8) + v[-4:]

        return {
            "bot_token": mask(self.bot_token),
            "ai_base_url": self.ai_base_url,
            "ai_api_key": mask(self.ai_api_key),
            "ai_model": self.ai_model,
            "group_trigger": self.group_trigger,
            "max_turns": str(self.max_turns),
            "max_chars": str(self.max_chars),
            "ai_timeout": str(self.ai_timeout),
            "chat_scope": self.chat_scope,
            "allowed_groups": str(len(self.allowed_group_ids)),
            "allowed_chats": str(len(self.allowed_chat_ids)),
        }

    def webhook_target(self) -> str:
        """解析回调地址：WEBHOOK_URL 若是完整地址直接用；否则用 base + path 拼。"""
        full = (self.webhook_url_full or "").strip()
        base = (self.webhook_base_url or "").strip()
        # WEBHOOK_URL 可能是完整地址（含 path），也可能只是域名
        if full and full.lower().startswith(("http://", "https://")):
            # 若它已经包含非根路径，视为完整地址；否则当作 base
            after = full.split("://", 1)[1]
            has_path = "/" in after and after.split("/", 1)[1] != ""
            if has_path:
                return full.rstrip("/")
            return build_webhook_url(full, self.webhook_path)
        return build_webhook_url(base, self.webhook_path)


def _hf_space_base_url(space_host: str) -> str:
    """Hugging Face Space 注入的是纯主机名（如 user-space.hf.space），补成 https 基址。

    传入空值返回空串，让上层继续走默认的「缺少回调地址」报错分支。
    """
    host = (space_host or "").strip()
    if not host:
        return ""
    if host.lower().startswith(("http://", "https://")):
        return host.rstrip("/")
    return "https://" + host.strip("/")


def build_webhook_url(base_url: str, path: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ConfigError(
            "webhook 模式必须提供公网回调地址：设置 WEBHOOK_URL（完整地址）"
            " 或 WEBHOOK_BASE_URL（如 https://bot.example.com），可配合 WEBHOOK_PATH。")
    if not base.lower().startswith(("http://", "https://")):
        raise ConfigError("回调地址必须以 http:// 或 https:// 开头，当前：%s" % base)
    return base + _norm_path(path)


def _normalize_base_url(url: str) -> str:
    """把用户填的 base_url 归一化成完整的 /chat/completions 端点。"""
    u = (url or "").strip().rstrip("/")
    if not u:
        raise ConfigError("AI_BASE_URL 未填写")
    if not u.lower().startswith(("http://", "https://")):
        raise ConfigError("AI_BASE_URL 必须以 http:// 或 https:// 开头，当前：%s" % u)
    if u.lower().endswith("/chat/completions"):
        return u
    if u.lower().endswith("/v1"):
        return u + "/chat/completions"
    return u + "/v1/chat/completions"


def _int(v: str, name: str) -> int:
    try:
        return int(str(v).strip())
    except Exception:
        raise ConfigError("配置项 %s 必须是整数，当前值：%r" % (name, v))


def _float(v: str, name: str) -> float:
    try:
        return float(str(v).strip())
    except Exception:
        raise ConfigError("配置项 %s 必须是数字，当前值：%r" % (name, v))


def _const_time_eq(a: str, b: str) -> bool:
    if not b:
        return False
    if a is None:
        a = ""
    if len(a) != len(b):
        # 长度不同也要走一遍比较，避免提前返回泄漏长度信息
        a = a + "\x00" * (len(b) - len(a)) if len(a) < len(b) else a[: len(b)]
    diff = 0
    for x, y in zip(a, b):
        diff |= ord(x) ^ ord(y)
    return diff == 0 and len(a) == len(b)


def _norm_path(v: str) -> str:
    """webhook 路径归一化：保证以 / 开头，且不出现重复斜杠。"""
    p = (v or "").strip()
    if not p:
        return "/hook"
    if not p.startswith("/"):
        p = "/" + p
    while "//" in p:
        p = p.replace("//", "/")
    return p


_SEEN_LOCK = threading.Lock()
_SEEN_IDS = set()


def _seen_update(update_id: int) -> bool:
    """webhook 重放保护：首次见到该 update_id 返回 True，重复返回 False。"""
    with _SEEN_LOCK:
        if update_id in _SEEN_IDS:
            return False
        _SEEN_IDS.add(update_id)
        # 超过窗口就整体清掉最旧的一半，避免无限增长
        if len(_SEEN_IDS) > SEEN_MAX:
            drop = sorted(_SEEN_IDS)[: len(_SEEN_IDS) // 2]
            for x in drop:
                _SEEN_IDS.discard(x)
        return True


def load_config(env_path: Optional[str] = None, require_all: bool = True) -> Config:
    """环境变量优先，其次 .env 文件（默认同目录 .env）。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    if env_path:
        candidates.append(env_path)
    else:
        candidates.append(os.path.join(base_dir, ".env"))
        candidates.append(os.path.join(os.getcwd(), ".env"))

    file_env: Dict[str, str] = {}
    used_file = ""
    for cand in candidates:
        if cand and os.path.isfile(cand):
            file_env = load_env_file(cand)
            used_file = cand
            break

    def get(key: str, default: Optional[str] = None) -> str:
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        if key in file_env and file_env[key] != "":
            return file_env[key]
        if default is not None:
            return default
        return ""

    if used_file:
        LOG.debug("配置文件：%s", used_file)
        # 让 .env 里的辅助项（TG_CA_FILE / TEST_CHAT_ID）也能被 os.environ.get 读到，
        # 否则用户按文档写进 .env 却不生效
        for aux in ("TG_CA_FILE", "SSL_CERT_FILE", "TEST_CHAT_ID"):
            if aux in file_env and file_env[aux] and not os.environ.get(aux):
                os.environ[aux] = file_env[aux]

    missing = []
    bot_token = get("TELEGRAM_BOT_TOKEN").strip()
    if not bot_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    ai_base_url = get("AI_BASE_URL").strip()
    if not ai_base_url:
        missing.append("AI_BASE_URL")
    ai_api_key = get("AI_API_KEY").strip()
    if not ai_api_key:
        missing.append("AI_API_KEY")
    ai_model = get("AI_MODEL").strip()
    if not ai_model:
        missing.append("AI_MODEL")

    if missing and require_all:
        raise ConfigError(
            "缺少必填配置：%s\n请在 %s 里填写（可复制 .env.example），或用环境变量导出。"
            % (", ".join(missing), used_file or os.path.join(base_dir, ".env"))
        )

    trigger = get("GROUP_TRIGGER", DEFAULTS["GROUP_TRIGGER"]).strip().lower()
    if trigger not in ("mention", "reply", "both", "always"):
        raise ConfigError("GROUP_TRIGGER 只能是 mention / reply / both / always，当前：%r" % trigger)

    def _parse_ids(raw: str, name: str) -> List[int]:
        out: List[int] = []
        for part in (raw or "").replace(",", " ").split():
            try:
                out.append(int(part))
            except Exception:
                raise ConfigError("%s 里有非数字项：%r" % (name, part))
        return out

    allowed = _parse_ids(get("ALLOWED_CHAT_IDS", ""), "ALLOWED_CHAT_IDS")
    allowed_groups = _parse_ids(get("ALLOWED_GROUP_IDS", ""), "ALLOWED_GROUP_IDS")

    scope = get("CHAT_SCOPE", DEFAULTS["CHAT_SCOPE"]).strip().lower()
    # 兼容几种写法
    scope_alias = {
        "all": "all",
        "private": "private", "only_private": "private", "dm": "private",
        "private+groups": "private+groups", "private_only_groups": "private+groups",
        "whitelist": "private+groups", "groups": "private+groups",
    }
    if scope_alias.get(scope):
        scope = scope_alias[scope]
    else:
        raise ConfigError("CHAT_SCOPE 只能是 all / private / private+groups，当前：%r" % scope)

    if scope == "private+groups" and not allowed_groups:
        # 不直接报错：空名单时行为等同「仅私聊」（所有群都被拒绝），是安全的降级。
        # 但要提醒用户去补 ALLOWED_GROUP_IDS，否则群消息永远不回。
        print("提示：CHAT_SCOPE=private+groups 但 ALLOWED_GROUP_IDS 为空，"
              "群消息将全部被忽略（等同仅私聊）。\n"
              "      要放行群聊：先 python3 bot.py --ids 抓到群 chat_id，再填进 ALLOWED_GROUP_IDS。")

    extra: Dict[str, Any] = {}
    raw_extra = get("AI_EXTRA_JSON", "").strip()
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
            if isinstance(parsed, dict):
                extra = parsed
        except Exception as exc:
            raise ConfigError("AI_EXTRA_JSON 不是合法 JSON：%s" % exc)

    state_file = get("STATE_FILE", os.path.join(base_dir, ".state.json"))

    return Config(
        bot_token=bot_token,
        ai_base_url=_normalize_base_url(ai_base_url) if ai_base_url else ai_base_url,
        ai_api_key=ai_api_key,
        ai_model=ai_model,
        ai_system_prompt=get("AI_SYSTEM_PROMPT", DEFAULTS["AI_SYSTEM_PROMPT"]),
        ai_temperature=_float(get("AI_TEMPERATURE", DEFAULTS["AI_TEMPERATURE"]), "AI_TEMPERATURE"),
        ai_max_tokens=_int(get("AI_MAX_TOKENS", DEFAULTS["AI_MAX_TOKENS"]), "AI_MAX_TOKENS"),
        ai_timeout=_int(get("AI_TIMEOUT", DEFAULTS["AI_TIMEOUT"]), "AI_TIMEOUT"),
        ai_retries=_int(get("AI_RETRIES", DEFAULTS["AI_RETRIES"]), "AI_RETRIES"),
        group_trigger=trigger,
        max_turns=_int(get("MAX_TURNS", DEFAULTS["MAX_TURNS"]), "MAX_TURNS"),
        max_chars=_int(get("MAX_CHARS", DEFAULTS["MAX_CHARS"]), "MAX_CHARS"),
        context_ttl=_int(get("CONTEXT_TTL", DEFAULTS["CONTEXT_TTL"]), "CONTEXT_TTL"),
        allowed_chat_ids=allowed,
        chat_scope=scope,
        allowed_group_ids=allowed_groups,
        webhook_listen_host=get("WEBHOOK_LISTEN_HOST", DEFAULTS["WEBHOOK_LISTEN_HOST"]).strip() or "0.0.0.0",
        # 端口来源优先级：PORT（Render/Railway 注入）> Hugging Face 的 7860
        # > WEBHOOK_LISTEN_PORT > 默认。
        # HF Space 既不注入 PORT，也不允许改端口，固定转发到 7860，所以检测到
        # SPACE_HOST 时必须压过 .env 里的 WEBHOOK_LISTEN_PORT，否则启动后健康检查失败。
        webhook_listen_port=_int(
            get("PORT", "").strip()
            or ("7860" if get("SPACE_HOST", "").strip() else "")
            or get("WEBHOOK_LISTEN_PORT", DEFAULTS["WEBHOOK_LISTEN_PORT"]),
            "PORT 或 WEBHOOK_LISTEN_PORT",
        ),
        webhook_path=_norm_path(get("WEBHOOK_PATH", DEFAULTS["WEBHOOK_PATH"])),
        # 平台会注入自己的公网地址，有就自动用，免得「先填占位域名 → 部署后拿到
        # 真域名再改一轮」这种返工和填错。
        #   Render          → RENDER_EXTERNAL_URL（完整 https 地址）
        #   Hugging Face     → SPACE_HOST（只有主机名，如 user-space.hf.space，需补 https://）
        # 优先级：显式 WEBHOOK_BASE_URL > WEBHOOK_URL > 平台注入
        webhook_base_url=(
            get("WEBHOOK_BASE_URL", "").strip()
            or get("WEBHOOK_URL", "").strip()
            or get("RENDER_EXTERNAL_URL", "").strip()
            or _hf_space_base_url(get("SPACE_HOST", "").strip())
        ),
        webhook_url_full=get("WEBHOOK_URL", "").strip(),
        webhook_secret=get("WEBHOOK_SECRET", "").strip(),
        parse_mode=get("TG_PARSE_MODE", "").strip(),
        log_level=get("LOG_LEVEL", DEFAULTS["LOG_LEVEL"]).strip().upper(),
        log_file=get("LOG_FILE", "").strip(),
        state_file=state_file,
        ai_extra=extra,
    )


# --------------------------------------------------------------------------- HTTP

def ssl_context() -> ssl.SSLContext:
    global _SSL_CTX
    if _SSL_CTX is not None:
        return _SSL_CTX
    ctx: Optional[ssl.SSLContext] = None
    cafile = os.environ.get("TG_CA_FILE") or os.environ.get("SSL_CERT_FILE") or ""
    if cafile and os.path.isfile(cafile):
        try:
            ctx = ssl.create_default_context(cafile=cafile)
        except Exception:
            ctx = None
    if ctx is None:
        try:
            ctx = ssl.create_default_context()
        except Exception:
            ctx = ssl._create_unverified_context()  # 极端兜底（缺 CA 的安卓环境）
    # 安卓 / Pydroid 常见的证书位置，有就补进去
    if not ctx.get_ca_certs():
        for cand in (
            "/data/data/ru.iiec.pydroid3/files/cert.pem",
            "/data/data/com.termux/files/usr/etc/tls/cert.pem",
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
        ):
            if os.path.isfile(cand):
                try:
                    ctx.load_verify_locations(cafile=cand)
                    break
                except Exception:
                    continue
    _SSL_CTX = ctx
    return ctx


def http_json(
    url: str,
    payload: Optional[dict] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 60,
) -> Tuple[int, str, Dict[str, str]]:
    """返回 (status, body_text, headers)。不抛 HTTPError，统一由调用方分类。"""
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("User-Agent", "tg-bot/%s" % VERSION)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    for key, val in (headers or {}).items():
        req.add_header(key, val)

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.getcode() or 200, body, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()} if exc.headers else {}
        return exc.code, body, hdrs


# --------------------------------------------------------------------------- Telegram

class TelegramError(Exception):
    def __init__(self, code: int, desc: str, retry_after: int = 0):
        super().__init__("Telegram %s: %s" % (code, desc))
        self.code = code
        self.desc = desc
        self.retry_after = retry_after


class TelegramClient:
    def __init__(self, token: str, timeout: int = 40):
        self.token = token
        self.timeout = timeout

    def _call(self, method: str, params: Optional[dict] = None, timeout: Optional[int] = None) -> Any:
        url = TG_API.format(token=self.token, method=method)
        status, body, headers = http_json(url, params or {}, timeout=timeout or self.timeout)
        try:
            parsed = json.loads(body) if body else {}
        except Exception:
            parsed = {}
        if status == 200 and isinstance(parsed, dict) and parsed.get("ok"):
            return parsed.get("result")
        desc = ""
        retry_after = 0
        if isinstance(parsed, dict):
            desc = str(parsed.get("description") or "")
            retry_after = int((parsed.get("parameters") or {}).get("retry_after") or 0)
        if not desc:
            desc = (body or "").strip()[:200] or "HTTP %s" % status
        if not retry_after:
            try:
                retry_after = int(headers.get("retry-after") or 0)
            except Exception:
                retry_after = 0
        raise TelegramError(status, desc, retry_after)

    def get_me(self) -> dict:
        return self._call("getMe", {}, timeout=20)

    def set_webhook(self, url: str, secret_token: str = "") -> Any:
        params: Dict[str, Any] = {
            "url": url,
            "allowed_updates": ["message", "edited_message"],
            "drop_pending_updates": True,
        }
        if secret_token:
            params["secret_token"] = secret_token
        return self._call("setWebhook", params, timeout=20)

    def delete_webhook(self, drop_pending: bool = False) -> Any:
        return self._call("deleteWebhook", {"drop_pending_updates": drop_pending}, timeout=20)

    def get_webhook_info(self) -> Any:
        return self._call("getWebhookInfo", {}, timeout=20)

    def get_updates(self, offset: int, timeout: int = 25) -> List[dict]:
        res = self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "edited_message"],
                "limit": 50,
            },
            timeout=timeout + 15,
        )
        return res or []

    def send_message(self, chat_id: int, text: str, reply_to: Optional[int] = None,
                     parse_mode: str = "") -> dict:
        params: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        if parse_mode:
            params["parse_mode"] = parse_mode
        return self._call("sendMessage", params)

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            self._call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=15)
        except Exception:
            pass


# --------------------------------------------------------------------------- AI

class AIError(Exception):
    def __init__(self, user_msg: str, code: int = 0, retryable: bool = False, detail: str = "",
                 retry_after: int = 0):
        super().__init__(user_msg)
        self.user_msg = user_msg
        self.code = code
        self.retryable = retryable
        self.detail = detail
        self.retry_after = retry_after


class AIClient:
    """OpenAI 兼容 /chat/completions 客户端。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def chat(self, messages: List[dict]) -> str:
        payload: Dict[str, Any] = {
            "model": self.cfg.ai_model,
            "messages": messages,
            "stream": False,
        }
        if self.cfg.ai_temperature is not None:
            payload["temperature"] = self.cfg.ai_temperature
        if self.cfg.ai_max_tokens:
            payload["max_tokens"] = self.cfg.ai_max_tokens
        if self.cfg.ai_extra:
            payload.update(self.cfg.ai_extra)

        headers = {
            "Authorization": "Bearer %s" % self.cfg.ai_api_key,
            "Content-Type": "application/json",
        }

        last_err: Optional[AIError] = None
        attempts = max(1, self.cfg.ai_retries + 1)
        for i in range(attempts):
            try:
                return self._once(payload, headers)
            except AIError as exc:
                last_err = exc
                if not exc.retryable or i == attempts - 1:
                    raise
                # 429 按服务端给的 Retry-After 等（上限 30s），其它错误指数退避
                if exc.code == 429 and exc.retry_after:
                    wait = min(max(exc.retry_after, 1), 30)
                else:
                    wait = min(2 ** i, 8)
                LOG.warning("AI 调用失败（%s），%.0fs 后重试 %d/%d", exc.detail or exc.user_msg,
                            wait, i + 1, attempts - 1)
                if STOP.wait(wait):
                    raise
        if last_err:
            raise last_err
        raise AIError("AI 调用异常", detail="unknown")

    def _once(self, payload: dict, headers: Dict[str, str]) -> str:
        try:
            status, body, hdrs = http_json(
                self.cfg.ai_base_url, payload, headers=headers, timeout=self.cfg.ai_timeout
            )
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise AIError(
                "连接 AI 服务失败：%s\n请检查网络，或确认 AI_BASE_URL 是否可从服务器访问。" % reason,
                retryable=True,
                detail="URLError %s" % reason,
            )
        except (TimeoutError, OSError) as exc:
            raise AIError(
                "调用 AI 服务超时（%ss）。可调大 AI_TIMEOUT 或稍后重试。" % self.cfg.ai_timeout,
                retryable=True,
                detail="timeout %s" % exc,
            )
        except Exception as exc:  # socket.timeout 在部分版本里不是 OSError 子类
            raise AIError("调用 AI 服务出错：%s" % exc, retryable=False, detail=repr(exc))

        if status >= 400:
            raise self._classify(status, body, hdrs)

        try:
            data = json.loads(body)
        except Exception:
            raise AIError(
                "AI 返回的不是 JSON（HTTP %s）：%s" % (status, body[:200]),
                code=status,
                retryable=True,
                detail="bad body",
            )

        # 有些站点 200 也返回 error 结构
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise AIError("AI 接口报错：%s" % (msg or "未知错误"), code=status,
                          retryable=False, detail=str(msg)[:300])

        text = self._extract(data)
        if not text:
            raise AIError(
                "AI 返回了空内容，请检查模型名是否正确（当前：%s）。" % self.cfg.ai_model,
                code=status,
                retryable=False,
                detail="empty content",
            )
        return text

    @staticmethod
    def _extract(data: Any) -> str:
        """兼容 OpenAI / 常见中转站的各种返回结构。"""
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0] or {}
            msg = first.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):  # 一些多模态实现返回数组
                parts = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") in ("text", "output_text"):
                        parts.append(str(item.get("text") or ""))
                content = "".join(parts)
            if content:
                return str(content).strip()
            if first.get("text"):
                return str(first["text"]).strip()
        for key in ("content", "response", "answer", "output_text"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                return str(val[0]).strip()
        return ""

    def _classify(self, status: int, body: str, hdrs: Dict[str, str]) -> AIError:
        detail = (body or "").strip()[:300]
        api_msg = ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    api_msg = str(err.get("message") or "")
                elif err:
                    api_msg = str(err)
                if not api_msg:
                    api_msg = str(parsed.get("message") or "")[:300]
        except Exception:
            pass
        hint = ("（接口说明：%s）" % api_msg) if api_msg else ""

        if status in (401, 403):
            return AIError(
                "AI 接口鉴权失败（%s）：API_KEY 无效、余额不足或没有该模型权限。%s" % (status, hint),
                code=status, detail=detail,
            )
        if status == 404:
            return AIError(
                "AI 接口地址不存在（404）：请检查 AI_BASE_URL 写法。\n"
                "当前请求：%s%s" % (self.cfg.ai_base_url, hint),
                code=status, detail=detail,
            )
        if status == 400 or status == 422:
            return AIError("AI 请求参数被拒绝（%s）。%s" % (status, hint), code=status, detail=detail)
        if status == 429:
            retry_after = 0
            try:
                retry_after = int(hdrs.get("retry-after") or 0)
            except Exception:
                retry_after = 0
            return AIError(
                "AI 接口限流（429）%s。稍后再试。" % ("，建议等待 %ds" % retry_after if retry_after else ""),
                code=status, retryable=True, detail=detail, retry_after=retry_after,
            )
        if status >= 500:
            return AIError("AI 服务端错误（%s），通常是临时故障。%s" % (status, hint),
                           code=status, retryable=True, detail=detail)
        return AIError("AI 接口返回异常（%s）。%s" % (status, hint), code=status, detail=detail)


# --------------------------------------------------------------------------- 上下文

@dataclass
class Turn:
    role: str
    content: str


class ConversationStore:
    """按 chat_id 保存多轮上下文；带轮数、字符数与空闲过期上限。"""

    def __init__(self, max_turns: int, max_chars: int, ttl: int):
        self.max_turns = max(1, max_turns)
        self.max_chars = max(200, max_chars)
        self.ttl = max(0, ttl)
        self._data: Dict[int, List[Turn]] = {}
        self._touch: Dict[int, float] = {}
        self._lock = threading.Lock()

    def _expire(self, chat_id: int) -> None:
        last = self._touch.get(chat_id)
        if self.ttl and last is not None and (time.time() - last) > self.ttl:
            self._data.pop(chat_id, None)
            self._touch.pop(chat_id, None)

    def get(self, chat_id: int) -> List[Turn]:
        with self._lock:
            self._expire(chat_id)
            return list(self._data.get(chat_id, []))

    def append(self, chat_id: int, user_text: str, assistant_text: str) -> None:
        with self._lock:
            self._expire(chat_id)
            turns = self._data.setdefault(chat_id, [])
            # 若上一条已经是 user（上轮 AI 失败导致没有配对 assistant），
            # 先用占位 assistant 补全，否则会出现连续两条 user。
            # 很多 OpenAI 兼容中转站会拒绝连续同角色消息（400 invalid_request_error），
            # 而坏结构一旦进内存，该 chat 之后每条消息都会失败，只能 /reset 才好。
            if turns and turns[-1].role == "user":
                turns.append(Turn("assistant", "（上一条未能回复）"))
            turns.append(Turn("user", user_text))
            if assistant_text:
                turns.append(Turn("assistant", assistant_text))
            self._trim(turns)
            self._touch[chat_id] = time.time()

    def _trim(self, turns: List[Turn]) -> None:
        # 1) 轮数上限：一个完整轮 = user+assistant（最多 2 条）
        max_msgs = self.max_turns * 2
        if len(turns) > max_msgs:
            del turns[: len(turns) - max_msgs]
        # 2) 字符上限：从最旧的开始丢
        total = sum(len(t.content) for t in turns)
        while turns and total > self.max_chars:
            total -= len(turns[0].content)
            del turns[0]
        # 3) 保证第一条是 user
        while turns and turns[0].role != "user":
            turns.pop(0)

    def reset(self, chat_id: int) -> bool:
        with self._lock:
            had = chat_id in self._data
            self._data.pop(chat_id, None)
            self._touch.pop(chat_id, None)
            return had

    def stats(self, chat_id: int) -> Tuple[int, int]:
        turns = self.get(chat_id)
        return len(turns), sum(len(t.content) for t in turns)


# --------------------------------------------------------------------------- 机器人

HELP_TEXT = (
    "我接了 OpenAI 兼容的 AI 接口，直接发消息就能聊。\n\n"
    "命令：\n"
    "/reset 清空当前对话上下文\n"
    "/help  显示这段说明\n"
    "/whoami 显示当前 chat_id（配置白名单时用）\n\n"
    "群聊里需要 @我 或者回复我的消息才会应答。"
)


@dataclass
class Incoming:
    chat_id: int
    chat_type: str
    message_id: int
    user_id: int
    text: str
    is_command: str
    reply_to_bot: bool
    mentioned: bool


class BotApp:
    def __init__(self, cfg: Config, tg: Optional[TelegramClient] = None,
                 ai: Optional[AIClient] = None):
        self.cfg = cfg
        self.tg = tg or TelegramClient(cfg.bot_token)
        self.ai = ai or AIClient(cfg)
        self.store = ConversationStore(cfg.max_turns, cfg.max_chars, cfg.context_ttl)
        self.bot_id = 0
        self.bot_username = ""
        self._offset = 0
        self._load_state()

    # -- 状态持久化（offset 记住，重启不重复回复） -------------------------
    def _load_state(self) -> None:
        path = self.cfg.state_file
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._offset = int(data.get("offset") or 0)
        except Exception:
            self._offset = 0

    def _save_state(self) -> None:
        path = self.cfg.state_file
        if not path:
            return
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"offset": self._offset}, fh)
            os.replace(tmp, path)
        except Exception as exc:
            LOG.warning("状态文件写入失败（offset 无法持久化，重启可能重发少量旧消息）：%s", exc)

    # -- 消息解析 ---------------------------------------------------------
    def parse(self, update: dict) -> Optional[Incoming]:
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return None
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return None
        # 必须是明确的已知类型：缺 type 时默认成 private 会让伪造更新绕过
        # 私聊/群白名单判定（fail-open），所以这里严格取值，未知类型直接丢弃
        chat_type = chat.get("type")
        if chat_type not in ("private", "group", "supergroup", "channel"):
            LOG.warning("chat %s 的 type 缺失或未知（%r），丢弃", chat_id, chat_type)
            return None
        text = msg.get("text") or msg.get("caption") or ""
        if not text.strip():
            return None  # 只处理文本

        user = msg.get("from") or {}
        mentioned = False
        for ent in (msg.get("entities") or []):
            etype = ent.get("type")
            if etype == "mention":
                # Telegram 的 offset/length 单位是 UTF-16 code unit，含 emoji 时
                # 必须换算，否则切出来的子串是错的
                raw = _utf16_slice(text, ent.get("offset", 0), ent.get("length", 0))
                if self.bot_username and raw.lstrip("@").lower() == self.bot_username.lower():
                    mentioned = True
            elif etype == "text_mention":
                if self.bot_id and (ent.get("user") or {}).get("id") == self.bot_id:
                    mentioned = True
        # entities 缺失时的兜底：只认完整 @username（前后不能紧跟用户名合法字符），
        # 避免 @ann 把 @anna / @ann_backup 也算成自己
        if not mentioned and self.bot_username:
            mentioned = _has_mention(text, self.bot_username)

        reply = msg.get("reply_to_message") or {}
        reply_from = (reply.get("from") or {}) if isinstance(reply, dict) else {}
        reply_to_bot = bool(self.bot_id) and reply_from.get("id") == self.bot_id

        command = ""
        if text.startswith("/"):
            command = text.split()[0].split("@")[0].lower()

        return Incoming(
            chat_id=int(chat_id),
            chat_type=chat_type,
            message_id=int(msg.get("message_id") or 0),
            user_id=int(user.get("id") or 0),
            text=text,
            is_command=command,
            reply_to_bot=reply_to_bot,
            mentioned=mentioned,
        )

    def access_allowed(self, inc: Incoming) -> bool:
        """会话级准入闸门：判断这个会话有没有资格被机器人处理（先于触发方式判断）。

        优先级（严格）：
          1) 私聊：CHAT_SCOPE 允许 private 才放行
          2) 群/超级群：只放行 CHAT_SCOPE 允许群、且 chat_id 在 ALLOWED_GROUP_IDS 里的
          3) 其它类型（频道等）一律拒绝
        ALLOWED_CHAT_IDS 作为额外的强白名单：填了之后任何会话都必须在其中。
        """
        scope = self.cfg.chat_scope
        # 额外总白名单（向后兼容，留空=不限）
        if self.cfg.allowed_chat_ids and inc.chat_id not in self.cfg.allowed_chat_ids:
            LOG.info("chat %s 不在 ALLOWED_CHAT_IDS，忽略", inc.chat_id)
            return False

        if inc.chat_type == "private":
            if scope == "private":          # 仅私聊，群一律不理
                return True
            if scope == "all":              # 不限制私聊
                return True
            return True                     # private+groups 也允许私聊

        if inc.chat_type in ("group", "supergroup"):
            if scope == "private":          # 只要私聊：任何群都不理
                LOG.info("群 %s 被拒绝（CHAT_SCOPE=private，仅私聊）", inc.chat_id)
                return False
            if scope == "all":
                return True
            # private+groups：必须在群白名单里
            if inc.chat_id in self.cfg.allowed_group_ids:
                return True
            LOG.info("群 %s 不在 ALLOWED_GROUP_IDS，忽略", inc.chat_id)
            return False

        # channel / 其它：一律拒绝
        LOG.info("chat %s 类型 %s 不受支持，忽略", inc.chat_id, inc.chat_type)
        return False

    def should_answer(self, inc: Incoming) -> bool:
        if not self.access_allowed(inc):
            return False
        if inc.chat_type == "private":
            return True
        trigger = self.cfg.group_trigger
        if trigger == "always":
            return True
        if trigger in ("mention", "both") and inc.mentioned:
            return True
        if trigger in ("reply", "both") and inc.reply_to_bot:
            return True
        return False

    def clean_text(self, text: str) -> str:
        if self.bot_username:
            text = text.replace("@" + self.bot_username, " ").replace(
                "@" + self.bot_username.lower(), " ")
        return " ".join(text.split()).strip()

    # -- 主处理 -----------------------------------------------------------
    def handle(self, update: dict) -> None:
        inc = self.parse(update)
        if not inc:
            return
        if not self.should_answer(inc):
            return

        chat_id = inc.chat_id

        if inc.is_command in ("/start", "/help"):
            self._reply(chat_id, HELP_TEXT, inc.message_id)
            return
        if inc.is_command == "/reset":
            self.store.reset(chat_id)
            self._reply(chat_id, "已清空本对话的上下文。", inc.message_id)
            return
        if inc.is_command == "/whoami":
            self._reply(chat_id, "chat_id = %s\ntype = %s" % (chat_id, inc.chat_type), inc.message_id)
            return

        user_text = self.clean_text(inc.text)
        if not user_text:
            return

        LOG.info("chat=%s type=%s len=%d", chat_id, inc.chat_type, len(user_text))
        self.tg.send_chat_action(chat_id, "typing")
        # 始终带一条 system：部分中转站（如 xingyaoai）对缺失 system 的请求
        # 一律返回 400 invalid_request_error（已实测 32/32 失败）
        messages: List[dict] = [
            {"role": "system", "content": self.cfg.ai_system_prompt.strip()
             or DEFAULTS["AI_SYSTEM_PROMPT"]}
        ]
        for turn in self.store.get(chat_id):
            messages.append({"role": turn.role, "content": turn.content})
        messages.append({"role": "user", "content": user_text})

        # 发送前兜底规范化：合并相邻同角色消息。
        # 上游对「连续两条 user」会直接 400，而历史可能因各种原因被弄脏
        # （多实例写入、旧版本留下的坏状态）。这里做最后一道防线，
        # 保证无论历史怎样，发出去的都是一段合法的对话序列。
        normalized: List[dict] = [messages[0]]
        for m in messages[1:]:
            # 实测：content 为空字符串的 user 消息会让上游直接 400
            # （{"error":{"type":"invalid_request_error"}}，与线上日志一致）。
            # 历史里一旦混入空消息，该 chat 之后每次请求都会失败，必须滤掉。
            if not (m.get("content") or "").strip():
                LOG.debug("跳过空 content 的消息 role=%s", m.get("role"))
                continue
            if normalized and normalized[-1]["role"] == m["role"]:
                merged = (normalized[-1]["content"] or "") + "\n\n" + (m["content"] or "")
                normalized[-1] = {"role": m["role"], "content": merged.strip()}
            else:
                normalized.append(m)
        messages = normalized

        try:
            # 推理模型单次可能几十秒，期间不断给用户「正在输入」反馈，
            # 避免看起来像卡死（否则用户只能干等数分钟，不知道在不在跑）。
            done = threading.Event()

            def _heartbeat():
                while not done.wait(TYPING_HEARTBEAT_SEC):
                    if STOP.is_set():
                        return
                    try:
                        self.tg.send_chat_action(chat_id, "typing")
                    except Exception:
                        # 心跳失败不能影响主流程
                        pass

            hb = threading.Thread(target=_heartbeat, daemon=True)
            hb.start()
            try:
                reply = self.ai.chat(messages)
            finally:
                done.set()
        except AIError as exc:
            LOG.error("AI 失败 code=%s detail=%s", exc.code, exc.detail)
            # 400/422 基本是上下文结构或参数问题。清空该 chat 的历史，
            # 否则坏上下文会一直留在内存里，导致之后每条消息都失败
            # （日志里表现为「同一个 chat 连续 400 停不下来」）。
            if exc.code in (400, 422):
                self.store.reset(chat_id)
                LOG.warning("上游返回 %s，已清空 chat=%s 的上下文，可重发", exc.code, chat_id)
                self._reply(chat_id,
                            "⚠️ 上下文已重置，请再发一次。\n（%s）" % exc.user_msg,
                            inc.message_id)
                return
            self._reply(chat_id, "⚠️ %s" % exc.user_msg, inc.message_id)
            return
        except Exception as exc:  # 绝不因单条消息崩掉进程
            LOG.exception("AI 未知异常")
            self._reply(chat_id, "⚠️ 内部错误：%s" % str(exc)[:200], inc.message_id)
            return

        self.store.append(chat_id, user_text, reply)
        self._reply(chat_id, reply, inc.message_id)

    def _reply(self, chat_id: int, text: str, reply_to: Optional[int] = None) -> None:
        for idx, chunk in enumerate(split_message(text)):
            try:
                self.tg.send_message(chat_id, chunk, reply_to if idx == 0 else None,
                                     parse_mode=self.cfg.parse_mode)
            except TelegramError as exc:
                if exc.code == 429:
                    wait = min(max(exc.retry_after or 3, 1), 60)
                    LOG.warning("Telegram 限流，等待 %ss 后重发本条", wait)
                    if STOP.wait(wait):
                        return
                    try:
                        self.tg.send_message(chat_id, chunk, None, parse_mode=self.cfg.parse_mode)
                        continue
                    except Exception as exc2:
                        LOG.error("限流后重发仍失败：%s", exc2)
                        return
                # 只在确实是格式解析失败时才降级，并且只对本次请求生效
                desc = (exc.desc or "").lower()
                if self.cfg.parse_mode and ("parse" in desc or "entit" in desc):
                    LOG.warning("带 parse_mode 发送失败（%s），本条改用纯文本", exc.desc)
                    try:
                        self.tg.send_message(chat_id, chunk)
                        continue
                    except Exception as exc2:
                        LOG.error("发送消息失败：%s", exc2)
                        return
                LOG.error("发送消息失败：%s", exc)
                return
            except Exception as exc:
                # 网络层异常（URLError / 超时 / 连接重置）不属于 TelegramError。
                # 必须在这里吞掉：否则异常会一路抛到 run()，而 run() 原先在
                # 失败时不推进 offset，同一条消息会被反复重取、反复调用 AI，
                # 表现就是「卡在某一行日志不动」。回复失败只放弃这一条即可。
                LOG.error("发送消息异常（网络？）：%s", exc)
                return

    # -- 启动/循环 --------------------------------------------------------
    def bootstrap(self) -> None:
        me = self.tg.get_me()
        self.bot_id = int(me.get("id") or 0)
        self.bot_username = me.get("username") or ""
        LOG.info("已连接机器人 @%s (id=%s)", self.bot_username or "?", self.bot_id)
        LOG.info("AI 端点：%s  模型：%s", self.cfg.ai_base_url, self.cfg.ai_model)
        LOG.info("群聊触发：%s；上下文：%d 轮 / %d 字符", self.cfg.group_trigger,
                 self.cfg.max_turns, self.cfg.max_chars)
        if self.cfg.chat_scope == "private":
            LOG.info("访问范围：仅私聊（所有群消息一律忽略）")
        elif self.cfg.chat_scope == "private+groups":
            LOG.info("访问范围：私聊 + 白名单群 %s", sorted(self.cfg.allowed_group_ids))
        else:
            LOG.info("访问范围：不限制（私聊 + 所有群）")

    def run(self) -> None:
        self.bootstrap()
        backoff = 1.0
        auth_fail = 0
        LOG.info("开始长轮询（Ctrl+C 退出）")
        while not STOP.is_set():
            try:
                updates = self.tg.get_updates(self._offset, timeout=25)
                backoff = 1.0
                auth_fail = 0
                for upd in updates:
                    if STOP.is_set():
                        break
                    upd_id = int(upd.get("update_id") or 0)
                    try:
                        self.handle(upd)
                    except Exception:
                        # 注意：这里仍然推进 offset。否则同一条消息会被反复重取、
                        # 反复触发 AI 调用（每次可能耗时数分钟），表现为「卡死不动」，
                        # 而且 Telegram 保留 24h，可能无限重跑烧额度。
                        # 单条处理失败只记录并丢弃这一条，不影响后续消息。
                        LOG.exception("处理 update %s 失败，跳过该条（不阻塞后续）", upd_id)
                    self._offset = max(self._offset, upd_id + 1)
                    self._save_state()
            except TelegramError as exc:
                if exc.code in (401, 404):
                    auth_fail += 1
                    LOG.error("Telegram 鉴权失败（%s）：%s —— 请检查 TELEGRAM_BOT_TOKEN", exc.code, exc.desc)
                    if auth_fail >= 3:
                        LOG.error("连续鉴权失败，退出。请修正 token 后重启。")
                        return
                    STOP.wait(5)
                elif exc.code == 429:
                    wait = min(max(exc.retry_after or 5, 1), 60)
                    LOG.warning("Telegram 限流，%ss 后继续", wait)
                    STOP.wait(wait)
                elif exc.code == 409:
                    LOG.error("检测到另一个实例在用同一个 bot token（webhook 冲突或重复启动）。")
                    STOP.wait(10)
                else:
                    LOG.warning("Telegram 错误 %s：%s", exc.code, exc.desc)
                    STOP.wait(min(backoff, 15))
                    backoff = min(backoff * 2, 30)
            except Exception as exc:
                LOG.warning("轮询异常：%s", exc)
                STOP.wait(min(backoff, 15))
                backoff = min(backoff * 2, 30)
        LOG.info("已停止")


def _utf16_len(s: str) -> int:
    """字符串在 UTF-16 下的长度（Telegram 的计数单位）。"""
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """按 UTF-16 code unit 索引切片，避免 emoji 前缀导致切错位置。"""
    if offset < 0:
        offset = 0
    raw = text.encode("utf-16-le", "surrogatepass")
    start = offset * 2
    end = start + length * 2
    if start >= len(raw):
        return ""
    return raw[start:end].decode("utf-16-le", "ignore")


_USERNAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def _has_mention(text: str, username: str) -> bool:
    """兜底判断是否完整 @了 username：前后不能紧跟用户名合法字符。"""
    needle = ("@" + username).lower()
    hay = text.lower()
    start = 0
    while True:
        pos = hay.find(needle, start)
        if pos < 0:
            return False
        before = hay[pos - 1] if pos > 0 else ""
        after = hay[pos + len(needle)] if pos + len(needle) < len(hay) else ""
        if before not in _USERNAME_CHARS and after not in _USERNAME_CHARS:
            return True
        start = pos + 1


def split_message(text: str, limit: int = MSG_CHUNK) -> List[str]:
    """把长回复切成 Telegram 能收的段，尽量在换行/空格处断开。

    limit 按 UTF-16 code unit 计（Telegram 的上限口径），emoji 多的回复也不会超长。
    """
    text = (text or "").strip() or "（空回复）"
    if _utf16_len(text) <= limit:
        return [text]
    chunks: List[str] = []
    rest = text
    while rest:
        if _utf16_len(rest) <= limit:
            chunks.append(rest)
            break
        # 按 UTF-16 长度找切点，再回退到换行/空格
        acc = 0
        cut = 0
        for ch in rest:
            w = 2 if ord(ch) > 0xFFFF else 1
            if acc + w > limit:
                break
            acc += w
            cut += 1
        if cut <= 0:
            cut = 1
        window = rest[:cut]
        fallback = int(cut * 0.6)
        pos = window.rfind("\n")
        if pos < fallback:
            pos = window.rfind(" ")
        if pos >= fallback:
            cut = pos
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return [c for c in chunks if c]


# --------------------------------------------------------------------------- 自检

def run_check(cfg: Config) -> int:
    print("=" * 62)
    print("tg-bot %s 自检" % VERSION)
    print("=" * 62)
    for key, val in cfg.masked().items():
        print("  %-16s %s" % (key, val))
    print("-" * 62)

    failures = 0

    tg = TelegramClient(cfg.bot_token)
    try:
        me = tg.get_me()
        print("[PASS] Telegram token 有效：@%s (id=%s)" % (me.get("username"), me.get("id")))
        username = me.get("username") or ""
    except TelegramError as exc:
        failures += 1
        print("[FAIL] Telegram token 校验失败：%s %s" % (exc.code, exc.desc))
        print("       检查：token 是否复制完整；手机/服务器能否访问 api.telegram.org")
        username = ""
    except Exception as exc:
        failures += 1
        print("[FAIL] 无法连接 Telegram：%s" % exc)
        print("       检查网络 / DNS / 代理；容器环境通常可直连。")
        username = ""

    ai = AIClient(cfg)
    t0 = time.time()
    try:
        reply = ai.chat([
            {"role": "system", "content": cfg.ai_system_prompt.strip()
             or DEFAULTS["AI_SYSTEM_PROMPT"]},
            {"role": "user", "content": "回复两个字：在的"},
        ])
        cost = time.time() - t0
        print("[PASS] AI 接口可用：%s（%.1fs）" % (reply.replace("\n", " ")[:60], cost))
    except AIError as exc:
        failures += 1
        print("[FAIL] AI 接口不可用：%s" % exc.user_msg)
        if exc.detail:
            print("       详情：%s" % exc.detail[:300])
        print("       检查：AI_BASE_URL（应为 https://host/v1 或 /v1/chat/completions）、"
              "AI_API_KEY、AI_MODEL")
    except Exception as exc:
        failures += 1
        print("[FAIL] AI 调用异常：%s" % exc)

    test_chat = os.environ.get("TEST_CHAT_ID", "").strip()
    if test_chat and username:
        try:
            tg.send_message(int(test_chat),
                            "✅ 自检消息：机器人已连通。\n如果你看到这条，说明 token 与网络正常。")
            print("[PASS] 已向 chat_id=%s 发送测试消息（去 Telegram 里确认）" % test_chat)
        except Exception as exc:
            failures += 1
            print("[FAIL] 发送测试消息失败：%s" % exc)
    elif username:
        print("[INFO] 想顺便验证发消息：设置 TEST_CHAT_ID=<你的数字 id> 后再跑 --check")
        print("       获取方式：私聊 @userinfobot，或先给机器人发一条消息后用 --check --dump-updates")

    print("-" * 62)
    if failures:
        print("结果：%d 项失败 —— 按上面提示修正 .env 后重跑。" % failures)
        return 1
    print("结果：全部通过。可以启动：python3 bot.py")
    return 0


def run_dump_updates(cfg: Config, limit: int = 10) -> int:
    """帮助用户拿到自己的 chat_id。"""
    tg = TelegramClient(cfg.bot_token)
    print("请在 Telegram 里给机器人发一条消息，10 秒内抓取…")
    try:
        ups = tg.get_updates(0, timeout=10)
    except Exception as exc:
        print("抓取失败：%s" % exc)
        return 1
    if not ups:
        print("没抓到任何消息。先给机器人发一句话（群聊里要 @ 它），再运行本命令。")
        return 1
    for upd in ups[:limit]:
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        print("chat_id=%s  type=%s  title=%s  text=%s" % (
            chat.get("id"), chat.get("type"),
            chat.get("title") or chat.get("username") or chat.get("first_name"),
            (msg.get("text") or "")[:40],
        ))
    return 0


# --------------------------------------------------------------------------- Web 部署（webhook）

def run_manage_webhook(cfg: Config, register: bool) -> int:
    """注册或注销 webhook（不改动长轮询/服务的启动方式）。"""
    tg = TelegramClient(cfg.bot_token)
    if register:
        try:
            target = cfg.webhook_target()
        except ConfigError as exc:
            print("配置错误：%s" % exc, file=sys.stderr)
            return 2
        secret = cfg.webhook_secret
        if not secret:
            print("配置错误：注册 webhook 前必须设置 WEBHOOK_SECRET（防止他人伪造 POST 消耗额度）。",
                  file=sys.stderr)
            return 2
        try:
            tg.set_webhook(target, secret)
            info = tg.get_webhook_info()
        except TelegramError as exc:
            print("注册失败（%s）：%s" % (exc.code, exc.desc), file=sys.stderr)
            return 1
        print("[OK] 已注册 webhook：%s" % (info or {}).get("url", target))
        pending = (info or {}).get("pending_update_count")
        if pending:
            print("     当前积压 %s 条（Telegram 会陆续投递）" % pending)
        if (info or {}).get("last_error_message"):
            print("     ⚠ 上次投递报错：%s" % info.get("last_error_message"))
        print("     提示：webhook 已生效后，长轮询模式将无法再用（会 409 冲突）。")
        return 0
    try:
        tg.delete_webhook(drop_pending=False)
    except TelegramError as exc:
        print("注销失败（%s）：%s" % (exc.code, exc.desc), file=sys.stderr)
        return 1
    print("[OK] 已注销 webhook，已切回长轮询可用状态。")
    return 0


def make_webhook_handler(cfg: Config, app, secret: str):
    """构造 webhook 的 HTTP handler 类（与 Telegram 注册解耦，便于单测）。

    app 需提供 handle(update_dict)；secret 非空时校验 Telegram 的
    X-Telegram-Bot-Api-Secret-Token 头。
    """
    from http.server import BaseHTTPRequestHandler

    class HookHandler(BaseHTTPRequestHandler):
        server_version = "tgbot/%s" % VERSION
        protocol_version = "HTTP/1.1"

        def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            # 健康检查只认固定路径；不要在这里暴露 webhook 路径，避免让人探测到端点
            if self.path.split("?", 1)[0].rstrip("/") in ("", "/health", "/healthz"):
                self._send(200, b"ok", "text/plain; charset=utf-8")
            else:
                self._send(404, b"not found")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path.rstrip("/") != cfg.webhook_path.rstrip("/"):
                self._send(404, b"not found")
                return
            # secret 必填（启动时已强制要求），并用常量时间比较避免时序侧信道
            got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not _const_time_eq(got, secret):
                LOG.warning("webhook secret 不匹配，拒绝（来源 %s）", self.client_address[0])
                self._send(403, b"forbidden")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except Exception:
                length = 0
            # 限制请求体大小，避免被超大 body 打爆内存
            if length < 0 or length > MAX_UPDATE_BYTES:
                self._send(413, b"payload too large")
                return
            raw = self.rfile.read(length) if length else b""
            # 关键：必须尽快 200 回 Telegram，否则它会重投。业务处理放后台线程。
            self._send(200, b"ok")

            def _work(data: bytes):
                try:
                    upd = json.loads(data.decode("utf-8", "replace"))
                except Exception:
                    LOG.warning("webhook 收到非 JSON 体，忽略")
                    return
                if not isinstance(upd, dict):
                    LOG.warning("webhook 收到非对象 JSON，忽略")
                    return
                # 重放保护：同一 update_id 只处理一次（长轮询靠 offset，webhook 没有 offset）
                upd_id = upd.get("update_id")
                try:
                    upd_id = int(upd_id)
                except Exception:
                    upd_id = 0
                if upd_id:
                    if not _seen_update(upd_id):
                        LOG.info("webhook 收到重复 update_id=%s，已忽略（防重放）", upd_id)
                        return
                try:
                    app.handle(upd)
                except Exception:
                    LOG.exception("处理 webhook update 失败")

            threading.Thread(target=_work, args=(raw,), daemon=True).start()

        def log_message(self, fmt, *args):
            LOG.debug("webhook %s - %s", self.client_address[0], fmt % args)

    return HookHandler


def serve_webhook(cfg: Config) -> int:
    """以 webhook 模式运行：起 HTTP 服务收 Telegram 回调，适合网站/服务器环境。

    - 需要公网可达的 https 地址（Telegram 只往 https 或 80/443/88/8443 端口投递）
    - 建议放在 nginx/caddy 反代后面，由反代终结 TLS
    - WEBHOOK_SECRET 为必填：不配就不启动（否则任何人知道路径都能伪造 POST 刷你的额度）
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    try:
        target = cfg.webhook_target()
    except ConfigError as exc:
        print("配置错误：%s" % exc, file=sys.stderr)
        return 2

    secret = cfg.webhook_secret
    if not secret:
        print("配置错误：webhook 模式必须设置 WEBHOOK_SECRET。\n"
              "  否则任何人只要知道回调路径，就能伪造 POST 让机器人回消息、消耗你的 AI 额度。\n"
              "  填一串随机字符即可（例如 openssl rand -hex 24 的输出）。", file=sys.stderr)
        return 2

    app = BotApp(cfg)
    app.bootstrap()
    secret = cfg.webhook_secret
    HookHandler = make_webhook_handler(cfg, app, secret)

    host = cfg.webhook_listen_host
    port = cfg.webhook_listen_port
    try:
        httpd = ThreadingHTTPServer((host, port), HookHandler)
    except OSError as exc:
        print("无法监听 %s:%s —— %s（端口被占用或无权限？）" % (host, port, exc), file=sys.stderr)
        return 1

    LOG.info("webhook 监听 http://%s:%s%s", host, port, cfg.webhook_path)
    LOG.info("回调地址：%s", target)

    # 注册 webhook 到 Telegram
    try:
        app.tg.set_webhook(target, secret)
        info = app.tg.get_webhook_info()
        LOG.info("已注册 webhook：%s", (info or {}).get("url"))
        pending = (info or {}).get("pending_update_count")
        if pending:
            LOG.info("当前待处理积压：%s 条", pending)
        if (info or {}).get("last_error_message"):
            LOG.warning("Telegram 上次投递报错：%s", info.get("last_error_message"))
    except TelegramError as exc:
        print("注册 webhook 失败（%s）：%s\n"
              "  - 检查回调地址是否为公网 https，且端口是 443/80/88/8443\n"
              "  - 检查 TELEGRAM_BOT_TOKEN 是否正确" % (exc.code, exc.desc), file=sys.stderr)
        return 1

    LOG.info("webhook 模式已启动（Ctrl+C 退出）；访问 /health 可做存活检查")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        STOP.set()
    finally:
        httpd.server_close()
        LOG.info("已停止 webhook 服务")
    return 0


# --------------------------------------------------------------------------- 入口

def setup_logging(level: str, log_file: str) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.handlers[:] = []
    root.setLevel(getattr(logging, level, logging.INFO))
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if log_file:
        try:
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024,
                                                      backupCount=3, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except Exception as exc:
            LOG.warning("日志文件不可写（%s），只输出到控制台", exc)


def _install_signals() -> None:
    def handler(signum, frame):
        LOG.info("收到信号 %s，准备退出…", signum)
        STOP.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except Exception:
            pass


def main(argv: List[str]) -> int:
    env_path = None
    mode = "run"
    args = argv[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--check", "-c"):
            mode = "check"
        elif arg in ("--dump-updates", "--ids"):
            mode = "ids"
        elif arg in ("--webhook", "--serve"):
            mode = "webhook"
        elif arg == "--set-webhook":
            mode = "setwebhook"
        elif arg == "--delete-webhook":
            mode = "delwebhook"
        elif arg in ("--config", "--env"):
            i += 1
            if i >= len(args):
                print("--config 后面要跟 .env 路径")
                return 2
            env_path = args[i]
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
        elif arg in ("-v", "--version"):
            print(VERSION)
            return 0
        else:
            print("未知参数：%s（用 --help 查看）" % arg)
            return 2
        i += 1

    try:
        cfg = load_config(env_path)
    except ConfigError as exc:
        print("配置错误：\n%s" % exc, file=sys.stderr)
        return 2

    setup_logging(cfg.log_level, cfg.log_file)

    if mode == "check":
        return run_check(cfg)
    if mode == "ids":
        return run_dump_updates(cfg)
    if mode == "webhook":
        _install_signals()
        return serve_webhook(cfg)
    if mode == "setwebhook":
        return run_manage_webhook(cfg, register=True)
    if mode == "delwebhook":
        return run_manage_webhook(cfg, register=False)

    _install_signals()
    app = BotApp(cfg)
    try:
        app.run()
    except KeyboardInterrupt:
        STOP.set()
    except TelegramError as exc:
        LOG.error("启动失败：%s %s", exc.code, exc.desc)
        if exc.code in (401, 404):
            LOG.error("TELEGRAM_BOT_TOKEN 无效，请去 @BotFather 重新获取。")
        return 1
    except Exception:
        LOG.exception("启动失败")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))