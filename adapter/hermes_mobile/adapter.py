"""Платформенный адаптер **hermes-mobile** — WebSocket-мост между мобильным
приложением и Hermes Agent.

Как это работает
----------------

Адаптер поднимает внутри шлюза WebSocket-сервер (по умолчанию ``0.0.0.0:8787/ws``).
Любое мобильное приложение подключается к нему, проходит авторизацию по
токену, и дальше:

* **клиент → агент**: ``text`` (сообщение), ``audio`` (голос в WAV/OGG), ``typing``,
  ``ping``. Каждое сообщение превращается в ``MessageEvent`` и уходит в агента через
  ``self.handle_message(event)`` — то есть агент, история, инструменты и сессии те же,
  что и в остальных платформах.
* **агент → клиент**: текст ответа нарезается на куски (``message`` + ``chunk``),
  приложение получает ``typing`` и события аватара (``avatar: thinking/speaking/idle``),
  чтобы отрисовать «наш» аватар во время ответа.
* **вне процесса агента** (cron, ``hermes send --to mobile:<устройство>``): адаптер
  умеет отправить сообщение, подключившись к уже работающему шлюзу как служебный
  клиент (``standalone_sender_fn``).

Конфигурация
------------

Обязательно: ``MOBILE_TOKEN`` — общий секрет приложения (``openssl rand -hex 32``).
Опционально: ``MOBILE_HOST`` (0.0.0.0), ``MOBILE_PORT`` (8787), ``MOBILE_PATH`` (/ws),
``MOBILE_AVATAR_URL``, ``MOBILE_HOME_DEVICE``, ``MOBILE_ALLOWED_USERS``,
``MOBILE_EXTRA_TOKENS``; то же самое можно задать в ``config.yaml`` ->
``gateway.platforms.mobile.extra`` (env имеет приоритет).

Безопасность: без валидного токена соединение закрывается с кодом 1008, сам токен в
логи никогда не попадает (``protocol.redact_token``); устройство можно дополнительно
ограничить белым списком ``MOBILE_ALLOWED_USERS``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # обычная загрузка как пакет плагина
    from . import protocol as proto
    from . import i18n
except ImportError:  # pragma: no cover — загрузка адаптера как отдельного модуля
    import protocol as proto  # type: ignore
    import i18n  # type: ignore

from gateway.config import Platform
from gateway.platforms._shared import (
    coerce_port,
    get_scoped_secret as _get_scoped_secret,
    seed_extra_from_env as _seed_extra_from_env,
)
from hermes_constants import get_hermes_home as _get_hermes_home
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.access_policy_mixin import OwnAccessPolicyMixin
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import MessageDeduplicator, cancel_task

try:  # Hermes с #140168: платформа сама объявляет, как send_message шлёт вложения
    from gateway.platforms.send_targets import StandaloneSendPolicy
except ImportError:  # старый Hermes: политики нет, вложения маршрутизирует таблица в ядре
    StandaloneSendPolicy = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

PLATFORM_NAME = "mobile"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_PATH = "/ws"
DEFAULT_HELLO_TIMEOUT = 15.0
DEFAULT_OUTBOX_TTL = 900.0
DEFAULT_OUTBOX_LIMIT = 20
DEFAULT_TYPING_IDLE_SECONDS = 3.0
MAX_OPEN_MEDIA_UPLOADS = 8  # незавершённых многочастных загрузок на устройство
CLOSE_UNAUTHORIZED = 1008  # policy violation — WebSocket-стандарт для отказа в доступе
DEFAULT_DISCOVERY_BURST = 10      # ответов discovery одному адресу за окно
DEFAULT_DISCOVERY_WINDOW = 10.0   # окно ограничения, секунд
DEFAULT_TELEGRAM_API = "https://api.telegram.org"
INVITE_FILE = "mobile-invite.json"   # отметка об отправленном приглашении (по отпечатку токена)


def _plugin_version(default: str = "") -> str:
    """Версия адаптера из ``plugin.yaml`` — её показываем в кадре discover."""
    with contextlib.suppress(Exception):
        for line in Path(__file__).with_name("plugin.yaml").read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("\"'")
    return default


ADAPTER_VERSION = _plugin_version()


def _fingerprint(value: str) -> str:
    """Короткий отпечаток секрета: по нему видно, что токен сменился (сам не раскрывается)."""
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:16]


def _hermes_env_path() -> Path:
    """Файл `.env` профиля агента — туда пишем сгенерированный токен."""
    return Path(_get_hermes_home()).expanduser() / ".env"


def save_profile_env(key: str, value: str) -> bool:
    """Пишет `KEY=value` в `.env` профиля (заменяя прежнее значение) с правами 600.

    Возвращает False, если файл записать нельзя: тогда вызывающий обязан сказать
    об этом словами, а не делать вид, что токен сохранён.
    """
    key = str(key or "").strip()
    if not key:
        return False
    path = _hermes_env_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = []
        if path.exists():
            lines = path.read_text(encoding="utf-8").splitlines()
        line = f"{key}={value}"
        replaced = False
        for index, existing in enumerate(lines):
            if existing.strip().startswith(f"{key}="):
                lines[index] = line
                replaced = True
                break
        if not replaced:
            lines.append(line)
        path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return True
    except OSError:
        logger.warning("hermes-mobile: could not save %s to %s", key, path)
        return False


def lan_addresses() -> List[str]:
    """Адреса, по которым агент виден в локальной сети (частные IPv4).

    `socket.gethostname()` на многих серверах не даёт ничего полезного, поэтому
    второй заход — UDP-сокет «наружу»: пакет не отправляется, но ядро выбирает
    адрес исходящего интерфейса.
    """
    found: List[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(str(info[4][0]))
    with contextlib.suppress(OSError):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 53))
            found.append(str(probe.getsockname()[0]))
        finally:
            probe.close()
    unique: List[str] = []
    for address in found:
        parts = address.split(".")
        private = (
            len(parts) == 4
            and parts[0].isdigit()
            and (
                parts[0] == "10"
                or (parts[0] == "172" and 16 <= int(parts[1]) <= 31)
                or (parts[0] == "192" and parts[1] == "168")
            )
        )
        if private and address not in unique:
            unique.append(address)
    return unique


def _profile_secret(name: str) -> str:
    """Секрет профиля: сначала scoped-хранилище Hermes, затем переменные окружения."""
    with contextlib.suppress(Exception):
        value = _get_scoped_secret(name)
        if value:
            return str(value).strip()
    return str(os.getenv(name, "") or "").strip()


def telegram_target(chat_override: str = "") -> Tuple[str, str]:
    """Бот и чат владельца для приглашения: `TELEGRAM_BOT_TOKEN` + домашний чат."""
    bot = _profile_secret("TELEGRAM_BOT_TOKEN")
    chat = (
        str(chat_override or "").strip()
        or _profile_secret("TELEGRAM_HOME_CHANNEL")
        or (_profile_secret("TELEGRAM_ALLOWED_USERS").split(",")[0].strip() if _profile_secret("TELEGRAM_ALLOWED_USERS") else "")
    )
    return bot, chat


def send_telegram_card(api: str, bot: str, chat: str, text: str, timeout: float = 10.0) -> Tuple[bool, str]:
    """Отправляет карточку подключения в Telegram. Секрет в журнал не попадает."""
    if not bot or not chat:
        return False, "telegram_not_configured"
    url = f"{str(api or DEFAULT_TELEGRAM_API).rstrip('/')}/bot{bot}/sendMessage"
    payload = json.dumps(
        {"chat_id": chat, "text": text, "disable_web_page_preview": True},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "ignore")
        ok = '"ok":true' in body.replace(" ", "")
        return (True, "") if ok else (False, "telegram_rejected")
    except urllib.error.HTTPError as exc:
        return False, f"telegram_http_{exc.code}"
    except Exception as exc:  # сеть, таймаут, DNS
        return False, exc.__class__.__name__


def invite_text(
    name: str, token: str, address: str, port: int, path: str, loopback: bool = False
) -> str:
    """Текст карточки подключения (локаль из i18n).

    ``loopback`` — платформа слушает только 127.0.0.1: адрес в локальной сети тогда
    недоступен, и карточка обязана это сказать, а не выдавать нерабочую ссылку.
    """
    urls = (
        i18n.t("invite.loopback")
        if loopback
        else "\n".join(f"ws://{host}:{port}{path}" for host in [address] if host)
    )
    return i18n.t(
        "invite.card",
        name=name or i18n.t("invite.name_default"),
        urls=urls or i18n.t("invite.no_address", port=port, path=path),
        token=token,
        fingerprint=_fingerprint(token),
    )


@dataclass
class MobileDevice:
    """Подключённое устройство. ``chat_id`` — идентификатор сессии в терминах Hermes."""

    device_id: str
    chat_id: str
    agent: str = ""
    name: str = ""
    platform: str = ""
    app_version: str = ""
    user_id: str = ""
    user_name: str = ""
    connected_at: float = 0.0
    last_seen: float = 0.0

    def display_name(self) -> str:
        return self.name or self.user_name or self.device_id


def _is_loopback(host: str) -> bool:
    """Локальный peer (127.0.0.0/8, ::1): с него разрешена служебная доставка cron."""
    value = str(host or "").strip()
    return value.startswith("127.") or value in {"::1", "localhost"}


def _env_or_extra(extra: Dict[str, Any], env_key: str, extra_key: str, default: Any = None) -> Any:
    """Значение env имеет приоритет над ``config.yaml`` → ``extra``."""
    raw = _get_scoped_secret(env_key)
    if raw not in (None, ""):
        return raw
    value = extra.get(extra_key)
    return default if value in (None, "") else value


def _default_suffix(kind: str, mime: str) -> str:
    """Расширение для сохранённого входящего файла, если приложение его не назвало."""
    by_mime = {
        "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
        "image/heic": ".heic", "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
        "audio/wav": ".wav", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
        "application/pdf": ".pdf", "text/plain": ".txt",
    }
    if mime in by_mime:
        return by_mime[mime]
    return {"image": ".jpg", "video": ".mp4", "audio": ".ogg", "document": ".bin"}.get(kind, ".bin")


def parse_target_ref(target_ref: str) -> Optional[tuple]:
    """Разбирает адрес доставки для ``hermes send --to mobile:<устройство>`` и cron.

    Принимает ``mobile:dev-1`` и просто ``dev-1`` (тогда подставляем префикс платформы).
    Возвращает ``(chat_id, thread_id)``; ``None`` — не наш адрес, пусть решает шлюз.
    """
    raw = str(target_ref or "").strip()
    if not raw:
        return None
    if raw.lower() in ("home", "mobile", PLATFORM_NAME, f"{PLATFORM_NAME}:home"):
        return None  # домашний канал/устройство резолвит сам шлюз
    if raw.startswith(f"{PLATFORM_NAME}:"):
        device = raw.split(":", 1)[1].strip()
        return (f"{PLATFORM_NAME}:{device}", None) if device else None
    return (f"{PLATFORM_NAME}:{raw}", None)


def validate_target_ref(target_ref: str) -> bool | str:
    """Проверка адреса доставки: непустое имя устройства (диагностику показывает шлюз)."""
    raw = str(target_ref or "").strip()
    if not raw:
        return i18n.t("err.empty_target")
    return True


class HermesMobileAdapter(OwnAccessPolicyMixin, BasePlatformAdapter):
    """WebSocket-адаптер мобильного приложения (платформа hermes-mobile)."""

    # Доступ к агенту решает адаптер: соединение уже авторизовано токеном приложения,
    # поэтому отдельного «пользователя» для pairing нет — токен и есть ключ.
    # Список MOBILE_ALLOWED_USERS, если владелец его задал, уважаем внутри _is_dm_allowed.
    ALLOW_ALL_ENV_PREFIX = "MOBILE"

    @property
    def authorization_is_upstream(self) -> bool:
        """Соединение авторизовано токеном приложения на входе (upstream).

        На свежих версиях Hermes без этого признака native admission отвечает
        `permission_denied` — ядро пытается само решить, «можно ли этому пользователю»,
        хотя решение уже принято при подключении. Ограничение MOBILE_ALLOWED_USERS,
        если оно задано, проверяем сами — до отправки события агенту.
        """
        return True

    # Сколько символов шлём одним кадром message. База читает этот атрибут для нарезки
    # и для стриминга (gateway/platforms/base.py: MAX_MESSAGE_LENGTH, по умолчанию 4096).
    MAX_MESSAGE_LENGTH = proto.DEFAULT_CHUNK_LIMIT

    def __init__(self, config, **kwargs):
        super().__init__(config=config, platform=Platform(PLATFORM_NAME))
        extra = getattr(config, "extra", {}) or {}

        self.token = str(_env_or_extra(extra, "MOBILE_TOKEN", "token", "") or "").strip()
        raw_extra_tokens = _env_or_extra(extra, "MOBILE_EXTRA_TOKENS", "extra_tokens", "")
        if isinstance(raw_extra_tokens, (list, tuple, set)):
            raw_extra_tokens = ",".join(str(item).strip() for item in raw_extra_tokens if str(item).strip())
        # Элемент ``device_id=token`` привязывает токен к устройству: с этим токеном нельзя
        # занять чужой device id (иначе перехват чужой сессии, ответов и карточек одобрения).
        self.token_bindings = proto.split_token_bindings(raw_extra_tokens)
        self.extra_tokens = list(self.token_bindings)
        # ``deliver`` (служебная доставка от cron) разрешён только loopback-пиру или
        # соединению с токеном из ``MOBILE_DELIVER_TOKENS``.
        self.deliver_tokens = set(
            proto.split_tokens(_env_or_extra(extra, "MOBILE_DELIVER_TOKENS", "deliver_tokens", ""))
        )
        self.host = str(_env_or_extra(extra, "MOBILE_HOST", "host", DEFAULT_HOST) or DEFAULT_HOST)
        self.port = coerce_port(_env_or_extra(extra, "MOBILE_PORT", "port", DEFAULT_PORT), DEFAULT_PORT)
        raw_path = str(_env_or_extra(extra, "MOBILE_PATH", "path", DEFAULT_PATH) or DEFAULT_PATH)
        self.path = "/" + raw_path.strip().strip("/")
        self.avatar_url = str(_env_or_extra(extra, "MOBILE_AVATAR_URL", "avatar_url", "") or "").strip()

        # Поиск агента в локальной сети (кадр discover до авторизации). По умолчанию
        # включён: в ответе только имя агента и адрес — ни токена, ни списков.
        raw_discovery = _env_or_extra(extra, "MOBILE_DISCOVERY", "discovery", "1")
        self.discovery_enabled = str(raw_discovery).strip().lower() not in ("0", "false", "no", "off")
        # Имя агента в списке найденных: по умолчанию профиль, затем имя хоста.
        self.agent_name = str(_env_or_extra(extra, "MOBILE_AGENT_NAME", "agent_name", "") or "").strip()
        # Ограничение частоты: за окно одному адресу отвечаем не больше N раз. Строгий
        # «раз в секунду» ломает честный поиск, когда приложение и агент на одной машине
        # (проба до перебора съедает окно) — а от чужого сканера хватает и пачки.
        self.discovery_burst = int(extra.get("discovery_burst", DEFAULT_DISCOVERY_BURST) or DEFAULT_DISCOVERY_BURST)
        self.discovery_window = float(extra.get("discovery_window", DEFAULT_DISCOVERY_WINDOW) or DEFAULT_DISCOVERY_WINDOW)
        self._discovery_hits: Dict[str, List[float]] = {}

        # Токен и приглашение. Плагин сам заводит секрет, если его нет (MOBILE_AUTO_TOKEN),
        # и один раз присылает владельцу карточку подключения в Telegram: адрес, токен,
        # отпечаток. Приглашение не уходит повторно на тот же токен (отметка в профиле).
        raw_auto = _env_or_extra(extra, "MOBILE_AUTO_TOKEN", "auto_token", "1")
        self.auto_token = str(raw_auto).strip().lower() not in ("0", "false", "no", "off")
        raw_invite = _env_or_extra(extra, "MOBILE_INVITE", "invite", "1")
        self.invite_enabled = str(raw_invite).strip().lower() not in ("0", "false", "no", "off")
        self.invite_chat = str(_env_or_extra(extra, "MOBILE_INVITE_CHAT", "invite_chat", "") or "").strip()
        self.telegram_api = str(
            _env_or_extra(extra, "MOBILE_TELEGRAM_API", "telegram_api", DEFAULT_TELEGRAM_API)
            or DEFAULT_TELEGRAM_API
        ).strip()
        self.token_generated = False
        self._invite_task: Optional[asyncio.Task] = None

        # Белый список устройств — отдельный от пользовательского: MOBILE_ALLOWED_USERS
        # проверяет сам Hermes (это список пользователей, там pairing/политики), а устройства
        # ограничиваем отдельной переменной, чтобы одно имя не значило две разные вещи.
        allowed_devices = extra.get("allowed_devices") or proto.split_tokens(
            _get_scoped_secret("MOBILE_ALLOWED_DEVICES", "")
        )
        if isinstance(allowed_devices, str):
            allowed_devices = proto.split_tokens(allowed_devices)
        self.allowed_devices: List[str] = [str(a).strip() for a in allowed_devices if str(a).strip()]
        self.home_device = str(extra.get("home_device") or _get_scoped_secret("MOBILE_HOME_DEVICE", "") or "").strip()

        # Собственная политика доступа. Пользователь приложения уже авторизован токеном
        # приложения (без него соединение не открывается), поэтому по умолчанию доступ
        # открыт и ядро не просит pairing. Если владелец задал MOBILE_ALLOWED_USERS,
        # разрешаем только перечисленные идентификаторы — это и есть «узкая» настройка.
        raw_users = extra.get("allowed_users") or _get_scoped_secret("MOBILE_ALLOWED_USERS", "") or ""
        if isinstance(raw_users, (list, tuple, set)):
            raw_users = ",".join(str(item) for item in raw_users)
        self.allowed_users: List[str] = proto.split_tokens(str(raw_users)) if str(raw_users).strip() else []
        self._dm_policy = "allowlist"      # вердикт считает _is_dm_allowed ниже
        self._group_policy = "disabled"    # групп в приложении нет
        self._allow_from = tuple(self.allowed_users)

        max_len = extra.get("max_message_length")
        if max_len is None:
            with contextlib.suppress(Exception):
                from gateway.platform_registry import platform_registry
                max_len = platform_registry.get(PLATFORM_NAME).max_message_length
        self.max_message_length = int(max_len or proto.DEFAULT_CHUNK_LIMIT)
        # Каталог команд: по умолчанию отдаём только по запросу приложения ({t:"commands"}),
        # чтобы поток кадров не менялся для уже выпущенных приложений. Автоматическую
        # отправку сразу после ready можно включить: MOBILE_CATALOG_AFTER_READY=1.
        raw_catalog = _env_or_extra(extra, "MOBILE_CATALOG_AFTER_READY", "catalog_after_ready", False)
        self.catalog_after_ready = str(raw_catalog).strip().lower() in ("1", "true", "yes", "on")

        self.hello_timeout = float(extra.get("hello_timeout", DEFAULT_HELLO_TIMEOUT) or DEFAULT_HELLO_TIMEOUT)
        self.typing_idle_seconds = float(extra.get("typing_idle_seconds", DEFAULT_TYPING_IDLE_SECONDS))

        self._server: Any = None
        self.listener_base: Optional[str] = None  # ws://host:port/path — публикуется в статусе шлюза
        self._sessions: Dict[str, MobileDevice] = {}          # chat_id -> устройство
        self._connections: Dict[str, Any] = {}                # chat_id -> websocket
        self._connection_tokens: Dict[str, str] = {}          # chat_id -> токен соединения
        self._deliver_allowed: Dict[str, bool] = {}           # chat_id -> можно ли слать deliver
        self._lock = asyncio.Lock()
        self._dedup = MessageDeduplicator(max_size=4000, ttl_seconds=600)
        self._idle_tasks: Dict[str, asyncio.Task] = {}
        # Ядро Hermes читает вложения агента только из своих каталогов медиа
        # (``tools/image_source._media_cache_roots``: ``cache/``, ``images/`` и подобные), а на
        # мультипрофильном шлюзе ещё и переносит их в ``cache`` активного профиля
        # (``gateway/run_inbound_media.rehome_inbound_media``). Файл вне этих каталогов агент
        # получает как путь, которого не видит, — вложение «теряется», остаётся только текст.
        self._media_dir = Path(_get_hermes_home()).expanduser() / "cache" / "mobile-media"
        # Карточки-вопросы (одобрение команды, clarify, подтверждение слэш-команды):
        # prompt_id → {kind, session_key, chat_id, token, choices, created_at}.
        self._pending_prompts: Dict[str, Dict[str, Any]] = {}
        self._prompt_tasks: Dict[str, asyncio.Task] = {}
        self.prompt_ttl = float(extra.get("prompt_ttl", proto.DEFAULT_PROMPT_TTL) or proto.DEFAULT_PROMPT_TTL)
        # Сборка больших входящих файлов: "<chat_id>:<message_id>" → части.
        self._media_buffers: Dict[str, Dict[str, Any]] = {}
        # Недоставленные ответы: телефон отвалился в момент ответа (смена сети, уход в
        # фон) — ответ не теряем, а отдаём при первом же переподключении этого устройства.
        # chat_id -> {id сообщения: {"frame": …, "at": time.time()}}
        self._outbox: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.outbox_ttl = float(extra.get("outbox_ttl", DEFAULT_OUTBOX_TTL) or DEFAULT_OUTBOX_TTL)
        self.outbox_limit = int(extra.get("outbox_limit", DEFAULT_OUTBOX_LIMIT) or DEFAULT_OUTBOX_LIMIT)

    # ── доступ пользователя ──────────────────────────────────────────────────

    def _user_allowed(self, device: "MobileDevice") -> bool:
        """Пускаем ли этого пользователя к агенту (ограничение MOBILE_ALLOWED_USERS)."""
        return self._is_dm_allowed(device.user_id or device.device_id)

    def _require_user_allowed(self, device: "MobileDevice") -> None:
        """Отказ до агента: сообщение не должно уходить в сессию чужого пользователя."""
        if not self._user_allowed(device):
            raise proto.ProtocolError(proto.E_FORBIDDEN, i18n.t("err.user_not_allowed"))

    def _is_dm_allowed(self, sender_id: str) -> bool:
        """Кого пускаем к агенту без pairing.

        Соединение уже авторизовано токеном приложения: у кого токен — тот и владелец.
        Поэтому по умолчанию пускаем любого, у кого есть идентификатор (приложение
        шлёт `user.id` в кадре hello). Если владелец задал MOBILE_ALLOWED_USERS,
        пускаем только перечисленных — и тогда остальным ядро предложит pairing-код.
        """
        principal = str(sender_id or "").strip()
        if not principal:
            return False
        if not self.allowed_users:
            return True
        normalized = {str(item).strip() for item in self.allowed_users if str(item).strip()}
        return principal in normalized or f"{PLATFORM_NAME}:{principal}" in normalized

    # ── служебное ────────────────────────────────────────────────────────────

    @property
    def name(self) -> str:
        return "Mobile App"

    def _fail(self, code: str, message: str, *, retryable: bool) -> bool:
        self._set_fatal_error(code, message, retryable=retryable)
        return False

    def _all_tokens(self) -> List[str]:
        return [t for t in [self.token, *self.extra_tokens] if t]

    # ── жизненный цикл ───────────────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Поднимает WebSocket-сервер для приложения."""
        if not self.token and not self._ensure_token():
            return self._fail(
                "config_missing",
                "MOBILE_TOKEN is not set: the mobile app will not be able to authenticate "
                "(generate a token: openssl rand -hex 32, or allow MOBILE_AUTO_TOKEN=1)",
                retryable=False,
            )
        if not self._acquire_platform_lock(
            PLATFORM_NAME, f"{self.host}:{self.port}", f"hermes-mobile adapter on {self.host}:{self.port}"
        ):
            return False
        try:
            import websockets
        except ImportError as exc:  # pragma: no cover — ставится ensure_deps_fn
            return self._fail("deps_missing", f"websockets package is not installed: {exc}", retryable=False)
        try:
            self._server = await websockets.serve(
                self._handle_connection,
                self.host,
                self.port,
                max_size=proto.MAX_FRAME_BYTES,
                ping_interval=20,
                ping_timeout=20,
            )
        except OSError as exc:
            return self._fail("bind_failed", f"failed to bind {self.host}:{self.port} — {exc}", retryable=True)
        if _is_loopback(self.host):
            # Порт открыт только на этой машине: локальные проверки («слушает!») проходят,
            # а телефон в сети до него не доходит. Пишем прямо, иначе ищут причину в сети.
            logger.warning(
                "hermes-mobile: listening on %s:%s — the phone will not reach this port over the network; "
                "set MOBILE_HOST=0.0.0.0 in the profile .env to allow LAN connections",
                self.host,
                self.port,
            )
        self.listener_base = f"ws://{self.host}:{self.port}{self.path}"
        self._mark_connected(listener_base=self.listener_base)
        logger.info(
            "hermes-mobile: listening on ws://%s:%s%s (allow-listed devices: %d)",
            self.host, self.port, self.path, len(self.allowed_devices),
        )
        # Карточку подключения владельцу шлём в фоне: недоступный Telegram не должен
        # задерживать старт шлюза и тем более ломать платформу.
        with contextlib.suppress(RuntimeError):
            self._invite_task = asyncio.create_task(self._announce_invite())
        return True

    async def disconnect(self) -> None:
        """Закрывает сервер и все активные соединения."""
        if self._invite_task is not None:
            await cancel_task(self._invite_task)
            self._invite_task = None
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for chat_id, websocket in list(self._connections.items()):
            with contextlib.suppress(Exception):
                await websocket.close(code=1001, reason="gateway shutting down")
            self._connections.pop(chat_id, None)
        for task in list(self._idle_tasks.values()):
            await cancel_task(task)
        self._idle_tasks.clear()
        for task in list(self._prompt_tasks.values()):
            await cancel_task(task)
        self._prompt_tasks.clear()
        self._pending_prompts.clear()
        self._media_buffers.clear()
        self._sessions.clear()
        self._mark_disconnected()

    # ── соединение приложения ────────────────────────────────────────────────

    async def _handle_connection(self, websocket) -> None:
        """Обслуживает одно подключение приложения до разрыва."""
        device: Optional[MobileDevice] = None
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=self.hello_timeout)
            frame = proto.loads(raw)
            kind = proto.frame_type(frame)
            # Поиск агента в локальной сети: кадр discover принимаем ДО авторизации и на
            # любом пути. Порт целиком наш, а приложение перебирает адреса подсети и о
            # настоящем пути узнаёт из ответа (поэтому путь здесь ещё не проверяем).
            if kind == proto.C_DISCOVER:
                await self._on_discover(websocket)
                return
            if not self._path_matches(websocket):
                await self._reject(websocket, proto.E_UNSUPPORTED, i18n.t("err.unknown_path", path=self._request_path(websocket)))
                return
            if kind != proto.C_HELLO:
                await self._reject(websocket, proto.E_BAD_FRAME, i18n.t("err.first_frame_hello"))
                return
            token = self._token_from(frame, websocket)
            if not proto.is_authorized(token, self._all_tokens()):
                logger.warning("hermes-mobile: connection rejected, token %s", proto.redact_token(token))
                await self._reject(websocket, proto.E_AUTH_FAILED, i18n.t("err.bad_token"))
                return

            info = proto.parse_device(frame)
            candidate = info.get("id") or proto.parse_user(frame).get("id") or ""
            if not proto.device_allowed(candidate, self.allowed_devices):
                logger.warning("hermes-mobile: device %s is not in the allow list", candidate or "<no id>")
                await self._reject(websocket, proto.E_AUTH_FAILED, i18n.t("err.device_not_allowed"))
                return

            device = self._register(frame, websocket, token)
            await self._push(
                device,
                {
                    "t": proto.S_READY,
                    "v": proto.PROTOCOL_VERSION,
                    "session": device.chat_id,
                    "device": {"id": device.device_id, "name": device.display_name()},
                    "avatar_url": self.avatar_url,
                    "capabilities": {
                        "text": True,
                        "voice": True,
                        "typing": True,
                        "avatar_states": list(proto.AVATAR_STATES),
                        "media_in": list(proto.INBOUND_MEDIA_KINDS),
                        "media_out": list(proto.OUTBOUND_MEDIA_KINDS),
                        "prompts": list(proto.PROMPT_KINDS),
                        "commands": True,          # умеем отдавать каталог команд агента
                        "models": True,            # умеем отдавать список моделей для выбора
                        "edit": True,               # приложение умеет править сообщение по id (стриминг)
                        "max_media_bytes": proto.MAX_MEDIA_BYTES,
                        "max_text_chars": proto.MAX_TEXT_CHARS,
                    },
                },
            )
            # Каталог команд сразу после ready — только если так настроено (issue #23):
            # по умолчанию приложение само присылает {t:"commands"}.
            if self.catalog_after_ready:
                await self._send_command_catalog(device)
            logger.info("hermes-mobile: device %s (%s) connected", device.device_id, device.display_name())
            # Ответы, не дошедшие пока телефон был не на связи.
            await self._flush_outbox(device)

            async for raw in websocket:
                await self._dispatch(device, websocket, raw)
        except proto.ProtocolError as exc:
            logger.warning("hermes-mobile: protocol error — %s", exc.message)
            with contextlib.suppress(Exception):
                await websocket.send(proto.dumps(exc.to_frame()))
            if exc.fatal:
                with contextlib.suppress(Exception):
                    await websocket.close(code=CLOSE_UNAUTHORIZED, reason=exc.code)
        except asyncio.TimeoutError:
            logger.warning("hermes-mobile: no hello received within %.0f s", self.hello_timeout)
            with contextlib.suppress(Exception):
                await websocket.close(code=CLOSE_UNAUTHORIZED, reason="hello timeout")
        except asyncio.CancelledError:  # shuts down cleanly
            raise
        except Exception:
            logger.exception("hermes-mobile: connection failed")
        finally:
            if device is not None:
                await self._unregister(device)

    async def _dispatch(self, device: MobileDevice, websocket, raw: Any) -> None:
        """Разбирает кадр и выполняет действие. Неизвестные кадры не рвут соединение."""
        device.last_seen = time.time()
        frame = proto.loads(raw)
        kind = proto.frame_type(frame)
        try:
            if kind == proto.C_TEXT:
                await self._on_text(device, frame)
            elif kind == proto.C_AUDIO:
                await self._on_audio(device, frame)
            elif kind == proto.C_TYPING:
                return
            elif kind == proto.C_PING:
                await websocket.send(proto.dumps({"t": proto.S_PONG, "ts": frame.get("ts")}))
            elif kind == proto.C_DELIVER:
                await self._on_deliver(device, frame)
            elif kind == proto.C_MEDIA:
                await self._on_media(device, frame)
            elif kind == proto.C_PROMPT:
                await self._on_prompt_response(device, frame)
            elif kind == proto.C_ACK:
                return
            elif kind == proto.C_COMMANDS:
                await self._send_command_catalog(device)
            elif kind == proto.C_MODELS:
                await self._send_model_options(device)
            elif kind == proto.C_DISCOVER:
                # Повторный поиск по уже подключённому соединению (диагностика).
                await websocket.send(proto.dumps(self._discover_payload()))
            elif kind == proto.C_HELLO:
                raise proto.ProtocolError(proto.E_BAD_FRAME, i18n.t("err.repeated_hello"))
            else:
                logger.debug("hermes-mobile: unknown frame %r — ignoring", proto.frame_type(frame))
        except proto.ProtocolError as exc:
            logger.warning("hermes-mobile: %s (%s)", exc.message, exc.code)
            await websocket.send(proto.dumps(exc.to_frame()))

    # ── входящие сообщения ───────────────────────────────────────────────────

    async def _on_text(self, device: MobileDevice, frame: Dict[str, Any]) -> None:
        self._require_user_allowed(device)
        message_id = proto.client_id(frame) or uuid.uuid4().hex
        if self._dedup.is_duplicate(f"{device.chat_id}:{message_id}"):
            logger.info("hermes-mobile: duplicate message %s — skipping", message_id)
            return
        text = proto.require_text(frame)
        await self._set_avatar(device, "thinking")
        event = self._build_event(
            device,
            text=text,
            message_id=message_id,
            message_type=MessageType.TEXT,
        )
        await self.handle_message(event)

    async def _on_audio(self, device: MobileDevice, frame: Dict[str, Any]) -> None:
        self._require_user_allowed(device)
        message_id = proto.client_id(frame) or uuid.uuid4().hex
        if self._dedup.is_duplicate(f"{device.chat_id}:{message_id}"):
            logger.info("hermes-mobile: duplicate voice message %s — skipping", message_id)
            return
        audio, fmt = proto.require_audio(frame)
        path = self._store_audio(message_id, audio, fmt)
        transcript = str(frame.get("text") or "").strip()
        await self._set_avatar(device, "thinking")
        event = self._build_event(
            device,
            text=transcript,
            message_id=message_id,
            message_type=MessageType.VOICE,
            media_urls=[str(path)],
            media_types=["audio/wav" if fmt == "wav" else "audio/ogg"],
            media_filenames=[path.name],
        )
        await self.handle_message(event)

    async def _on_media(self, device: MobileDevice, frame: Dict[str, Any]) -> None:
        """Медиа от приложения: фото, видео, файл, аудио.

        Большие файлы приходят несколькими кадрами (``part``/``parts``) — собираем их
        до последнего куска и только потом отдаём агенту, иначе он получит обрывок.
        """
        info = proto.parse_media_upload(frame)
        self._require_user_allowed(device)
        message_id = info["message_id"]
        key = f"{device.chat_id}:{message_id}"
        if info["parts"] > 1:
            # Многочастный файл: собираем куски и дедуп проверяем только на целом файле —
            # иначе вторая часть была бы отброшена как «повтор» первой.
            buffer = self._media_buffers.get(key)
            if buffer is None:
                # Ограничиваем незавершённые загрузки: иначе клиент держит память шлюза
                # открытыми буферами (и по числу загрузок, и по суммарному объёму).
                if len(self._device_buffers(device.chat_id)) >= MAX_OPEN_MEDIA_UPLOADS:
                    raise proto.ProtocolError(
                        proto.E_TOO_BIG,
                        i18n.t("err.too_many_uploads", limit=MAX_OPEN_MEDIA_UPLOADS),
                    )
                buffer = {
                    "parts": info["parts"], "chunks": {}, "bytes": 0, "kind": info["kind"],
                    "mime": info["mime"], "filename": info["filename"], "caption": info["caption"],
                }
                self._media_buffers[key] = buffer
            buffer["chunks"][info["part"]] = info["data"]
            buffer["bytes"] = int(buffer.get("bytes") or 0) + len(info["data"])
            if (
                buffer["bytes"] > proto.MAX_MEDIA_BYTES
                or self._device_buffer_bytes(device.chat_id) > proto.MAX_MEDIA_BYTES
            ):
                self._media_buffers.pop(key, None)
                raise proto.ProtocolError(
                    proto.E_TOO_BIG,
                    i18n.t("err.total_upload_too_big", limit=proto.MAX_MEDIA_BYTES // (1024 * 1024)),
                )
            if len(buffer["chunks"]) < info["parts"]:
                logger.debug(
                    "hermes-mobile: media %s — part %d/%d", message_id, info["part"] + 1, info["parts"]
                )
                return
            part_map = buffer["chunks"]
            info = {**info, **{field: buffer[field] for field in ("kind", "mime", "filename", "caption")}}
        else:
            part_map = {0: info["data"]}
        if self._dedup.is_duplicate(key):
            self._media_buffers.pop(key, None)
            logger.info("hermes-mobile: duplicate media %s — skipping", message_id)
            return
        payload = b"".join(part_map[index] for index in sorted(part_map))
        self._media_buffers.pop(key, None)
        await self._finish_media(device, info, payload, message_id)

    async def _finish_media(
        self, device: MobileDevice, info: Dict[str, Any], payload: bytes, message_id: str
    ) -> None:
        """Сохраняет файл на диск и передаёт агенту как медиа-событие."""
        if len(payload) > proto.MAX_MEDIA_BYTES:
            raise proto.ProtocolError(
                proto.E_TOO_BIG,
                i18n.t("err.file_too_big", limit=proto.MAX_MEDIA_BYTES // (1024 * 1024)),
            )
        suffix = Path(info["filename"] or "").suffix or _default_suffix(info["kind"], info["mime"])
        path = self._store_bytes(message_id, payload, suffix)
        kind = info["kind"]
        message_type = {
            "image": MessageType.PHOTO,
            "video": MessageType.VIDEO,
            "document": MessageType.DOCUMENT,
            "audio": MessageType.VOICE,
        }.get(kind, MessageType.DOCUMENT)
        await self._set_avatar(device, "thinking")
        event = self._build_event(
            device,
            text=info["caption"] or "",
            message_id=message_id,
            message_type=message_type,
            media_urls=[str(path)],
            media_types=[info["mime"]],
            media_text_inlined=[False],   # текст в файле не подставляем в сообщение
            media_filenames=[info["filename"] or path.name],
        )
        await self.handle_message(event)

    async def _on_deliver(self, device: MobileDevice, frame: Dict[str, Any]) -> None:
        """Служебная доставка от другого процесса (cron) — отдаём целевому устройству."""
        if not self._deliver_allowed.get(device.chat_id, False):
            raise proto.ProtocolError(
                proto.E_FORBIDDEN,
                i18n.t("err.deliver_not_allowed"),
            )
        target = str(frame.get("target") or "").strip() or self.home_device
        text = str(frame.get("text") or "")
        media = frame.get("media")
        if not text.strip() and not (isinstance(media, dict) and media.get("data")):
            raise proto.ProtocolError(proto.E_BAD_FRAME, i18n.t("err.deliver_empty"))
        session = await self._session_for(target)
        if session is None:
            raise proto.ProtocolError(proto.E_DEVICE_OFFLINE, i18n.t("err.device_offline", device=target or i18n.t("err.device_default")))
        if isinstance(media, dict) and media.get("data"):
            await self._deliver_media(session, media, text)
            return
        result = await self.send(session.chat_id, text)
        if not result.success:
            raise proto.ProtocolError(proto.E_DEVICE_OFFLINE, result.error or "not delivered")

    async def _deliver_media(self, session: MobileDevice, media: Dict[str, Any], caption: str) -> None:
        """Вложение из служебной доставки: сохраняем во временный файл и отдаём как медиа."""
        try:
            payload = base64.b64decode(str(media.get("data") or ""), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise proto.ProtocolError(proto.E_BAD_FRAME, i18n.t("err.media_bad_base64")) from exc
        if not payload:
            raise proto.ProtocolError(proto.E_BAD_FRAME, i18n.t("err.empty_attachment"))
        if len(payload) > proto.MAX_MEDIA_BYTES:
            raise proto.ProtocolError(
                proto.E_TOO_BIG, i18n.t("err.attachment_too_big", limit=proto.MAX_MEDIA_BYTES // (1024 * 1024))
            )
        kind = str(media.get("kind") or "document")
        filename = str(media.get("filename") or "") or None
        suffix = Path(filename or "").suffix or _default_suffix(kind, str(media.get("mime") or ""))
        path = self._store_bytes(uuid.uuid4().hex, payload, suffix)
        out_kind = kind if kind in ("image", "voice", "video") else "document"
        result = await self._send_media_file(
            session.chat_id, str(path), out_kind, caption or None, filename=filename
        )
        if not result.success:
            raise proto.ProtocolError(proto.E_DEVICE_OFFLINE, result.error or "attachment not delivered")

    def _build_event(
        self,
        device: MobileDevice,
        *,
        text: str,
        message_id: str,
        message_type: MessageType,
        media_urls: Optional[List[str]] = None,
        media_types: Optional[List[str]] = None,
        media_text_inlined: Optional[List[Optional[bool]]] = None,
        media_filenames: Optional[List[str]] = None,
    ) -> MessageEvent:
        user_id = device.user_id or device.device_id
        user_name = device.display_name()
        source = self.build_source(
            chat_id=device.chat_id,
            chat_name=device.display_name(),
            chat_type="dm",
            user_id=user_id,
            user_name=user_name,
            message_id=message_id,
        )
        # ``media_filenames`` появился в новых ядрах; на старых его нет — передаём только
        # если поле существует, иначе конструктор события упадёт и сообщение не дойдёт.
        extra: Dict[str, Any] = {}
        if "media_filenames" in getattr(MessageEvent, "__dataclass_fields__", {}):
            extra["media_filenames"] = list(media_filenames or [])
        return MessageEvent(
            text=text,
            message_type=message_type,
            user_id=user_id,
            user_name=user_name,
            source=source,
            message_id=message_id,
            media_urls=list(media_urls or []),
            media_types=list(media_types or []),
            media_text_inlined=list(media_text_inlined or []),
            # ``metadata`` намеренно не заполняем: ядро Hermes (native admission,
            # ``session_envelope._native_metadata``) принимает во входящем событии только
            # метаданные WhatsApp, а любые другие отклоняет целиком с ``invalid_params`` —
            # и сообщение не сохраняется и не доходит до агента. Сведения об устройстве
            # уже есть в ``source`` (chat_id, user_id) и в журнале адаптера.
        )

    def _store_audio(self, message_id: str, audio: bytes, fmt: str) -> Path:
        """Сохраняет голосовое во временный файл: Hermes читает медиа с диска."""
        return self._store_bytes(message_id, audio, f".{fmt}")

    def _store_bytes(self, message_id: str, payload: bytes, suffix: str) -> Path:
        """Сохраняет входящий файл в каталог медиа профиля и возвращает путь."""
        self._media_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch for ch in message_id if ch.isalnum() or ch in "-_") or uuid.uuid4().hex
        clean_suffix = suffix if suffix.startswith(".") and len(suffix) <= 12 else ""
        path = self._media_dir / f"{safe}{clean_suffix}"
        path.write_bytes(payload)
        return path

    # ── медиа наружу (агент → приложение) ────────────────────────────────────

    async def _send_media_file(
        self,
        chat_id: str,
        path: str,
        kind: str,
        caption: Optional[str] = None,
        filename: Optional[str] = None,
        reply_to: Optional[str] = None,
        url: Optional[str] = None,
    ) -> SendResult:
        """Отправляет файл приложению кадром ``media`` (большие — несколькими частями).

        Локальный файл читается с диска; если файла нет, но есть ``url`` — шлём ссылку,
        приложение скачает само. Никаких «тихих» успехов: если не отправили — success=False,
        и шлюз сам сообщит агенту, что доставка не удалась.
        """
        session = await self._session_for(chat_id)
        if session is None:
            return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        message_id = uuid.uuid4().hex
        name = filename or (Path(path).name if path else None)
        mime = proto.guess_mime(name, "application/octet-stream")
        if kind == "voice" and mime == "application/octet-stream":
            mime = "audio/ogg"

        payload = b""
        if path and Path(path).is_file():
            try:
                payload = Path(path).read_bytes()
            except OSError as exc:
                logger.warning("hermes-mobile: could not read file %s — %s", path, exc)
        if not payload and not url:
            return SendResult(success=False, error=f"File unavailable: {path}", retryable=False)
        if payload and len(payload) > proto.MAX_MEDIA_BYTES:
            return SendResult(
                success=False,
                error=(
                    f"File is {len(payload) / 1048576:.1f} MB, above the "
                    f"{proto.MAX_MEDIA_BYTES // 1048576} MB limit of the mobile channel"
                ),
                retryable=False,
            )

        chunks = proto.split_bytes(payload) if payload else [b""]
        total = len(chunks)
        await self._set_avatar(session, "speaking")
        for index, chunk in enumerate(chunks):
            frame: Dict[str, Any] = {
                "t": proto.S_MEDIA,
                "id": message_id,
                "kind": kind,
                "mime": mime,
                "filename": name,
                "caption": caption or "",
                "part": index,
                "parts": total,
                "final": index == total - 1,
                "size": len(payload),
            }
            if chunk:
                frame["data"] = base64.b64encode(chunk).decode()
            if url and index == 0:
                frame["url"] = url
            if reply_to:
                frame["reply_to"] = reply_to
            if not await self._push(session, frame):
                return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        self._schedule_idle(session)
        return SendResult(success=True, message_id=message_id)

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        """Картинка из локального файла (агент сгенерировал график/скриншот)."""
        return await self._send_media_file(chat_id, image_path, "image", caption, reply_to=reply_to)

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Картинка по ссылке либо из локального файла (``file://`` или путь)."""
        target = str(image_url or "")
        local = target[7:] if target.startswith("file://") else target
        if local and not target.startswith(("http://", "https://")) and Path(local).is_file():
            return await self._send_media_file(chat_id, local, "image", caption, reply_to=reply_to)
        return await self._send_media_file(chat_id, "", "image", caption, reply_to=reply_to, url=target)

    async def send_animation(
        self,
        chat_id: str,
        animation_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """GIF/анимация — приложение покажет её как картинку или видео."""
        return await self.send_image(chat_id, animation_url, caption, reply_to, metadata)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        """Голосовое сообщение от агента (озвучка ответа аватаром)."""
        return await self._send_media_file(chat_id, audio_path, "voice", caption, reply_to=reply_to)

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        """Видео — приложение проигрывает его инлайн."""
        return await self._send_media_file(chat_id, video_path, "video", caption, reply_to=reply_to)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        """Файл (PDF, xlsx, zip…) — приложение сохраняет или открывает его."""
        return await self._send_media_file(
            chat_id, file_path, "document", caption, filename=file_name, reply_to=reply_to
        )

    async def send_multiple_images(
        self,
        chat_id: str,
        images: List[Any],
        metadata: Optional[Dict[str, Any]] = None,
        human_delay: float = 0.0,
    ) -> SendResult:
        """Несколько картинок подряд. Успех — если доставлена хотя бы одна (как в контракте базы)."""
        delivered, last_id, first_error = 0, None, None
        for item in images:
            url = item[0] if isinstance(item, (tuple, list)) and item else str(item)
            caption = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else None
            result = await self.send_image(chat_id, url, caption)
            if result.success:
                delivered += 1
                last_id = result.message_id
            elif first_error is None:
                first_error = result.error
            if human_delay:
                await asyncio.sleep(human_delay)
        if delivered:
            return SendResult(success=True, message_id=last_id)
        return SendResult(success=False, error=first_error or "no image was delivered")

    # ── карточки-вопросы (одобрение команды, clarify, подтверждение) ─────────

    async def _send_prompt(
        self,
        *,
        chat_id: str,
        kind: str,
        text: str,
        options: List[Dict[str, Any]],
        session_key: str = "",
        token: str = "",
        choices: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        extra_fields: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Шлёт приложению карточку с вариантами и запоминает её до ответа или истечения.

        Если карточку не удалось отправить, состояние не оставляем: иначе следующий,
        никак не связанный ответ пользователя был бы принят за ответ на невидимую карточку.
        """
        session = await self._session_for(chat_id)
        if session is None:
            return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        prompt_id = uuid.uuid4().hex
        self._pending_prompts[prompt_id] = {
            "kind": kind,
            "session_key": session_key,
            "token": token,
            "chat_id": session.chat_id,
            "choices": list(choices or []),
            "created_at": time.time(),
        }
        payload: Dict[str, Any] = {
            "t": proto.S_PROMPT,
            "id": prompt_id,
            "kind": kind,
            "text": text,
            "options": options,
            "session": session.chat_id,
            "timeout_seconds": int(self.prompt_ttl),
        }
        if extra_fields:
            payload.update({key: value for key, value in extra_fields.items() if value not in (None, "")})
        ok = await self._push(session, payload)
        if not ok:
            self._pending_prompts.pop(prompt_id, None)
            return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        self._schedule_prompt_expiry(prompt_id)
        logger.info("hermes-mobile: prompt %s (%s) sent to device %s", prompt_id, kind, session.device_id)
        return SendResult(success=True, message_id=prompt_id)

    async def _send_exec_approval_prompt(self, prompt) -> SendResult:
        """Кнопки одобрения опасной команды: once / session / always / deny.

        База собирает ``ExecApprovalPrompt`` с готовыми вариантами (учитывая
        ``allow_permanent``/``allow_session``/``smart_denied``) — берём их как есть.
        """
        options = [
            {"id": choice, "label": label, "style": style or ""}
            for label, choice, style in (getattr(prompt, "actions", None) or [])
        ]
        return await self._send_prompt(
            chat_id=prompt.chat_id,
            kind=proto.P_EXEC_APPROVAL,
            text=prompt.text,
            options=options,
            session_key=prompt.session_key,
            metadata=getattr(prompt, "metadata", None),
            # Команду и описание отдаём отдельными полями: приложение показывает их
            # рядом с кнопками, чтобы человек видел, что именно одобряет.
            extra_fields={
                "command": str(getattr(prompt, "command", "") or ""),
                "description": str(getattr(prompt, "description", "") or ""),
            },
        )

    async def send_slash_confirm(
        self,
        chat_id: str,
        title: str,
        message: str,
        session_key: str,
        confirm_id: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Подтверждение слэш-команды: Approve Once / Always Approve / Cancel."""
        text = f"{title}\n\n{message}" if title and message else (message or title)
        return await self._send_prompt(
            chat_id=chat_id,
            kind=proto.P_SLASH_CONFIRM,
            text=text,
            options=[
                {"id": "once", "label": i18n.t("label.approve_once"), "style": "primary"},
                {"id": "always", "label": i18n.t("label.approve_always"), "style": ""},
                {"id": "cancel", "label": i18n.t("label.cancel"), "style": "danger"},
            ],
            session_key=session_key,
            token=confirm_id,
            metadata=metadata,
        )

    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: Optional[list],
        clarify_id: str,
        session_key: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Уточняющий вопрос: кнопки по вариантам + «свой ответ» (текстом)."""
        options = [
            {"id": f"c{index}", "label": str(choice), "style": ""}
            for index, choice in enumerate(choices or [])
        ]
        if options:
            options.append({"id": proto.CLARIFY_OTHER, "label": i18n.t("label.clarify_other"), "style": ""})
        return await self._send_prompt(
            chat_id=chat_id,
            kind=proto.P_CLARIFY,
            text=question,
            options=options,
            session_key=session_key,
            token=clarify_id,
            choices=[str(choice) for choice in (choices or [])],
            metadata=metadata,
        )

    async def _on_prompt_response(self, device: MobileDevice, frame: Dict[str, Any]) -> None:
        """Ответ на карточку: резолвим через штатные резолверы Hermes, не как сообщение в чат."""
        info = proto.parse_prompt_response(frame)
        pending = self._pending_prompts.get(info["prompt_id"])
        if pending is None:
            logger.info("hermes-mobile: response to unknown/expired prompt %s — ignoring", info["prompt_id"])
            await self._push(device, {"t": proto.S_PROMPT_DONE, "id": info["prompt_id"], "expired": True})
            return
        # Карточку может закрыть только то устройство, которому она показана: иначе
        # подключившийся с общим токеном клиент одобрял бы чужие опасные команды.
        if pending.get("chat_id") and pending["chat_id"] != device.chat_id:
            logger.warning(
                "hermes-mobile: device %s answered prompt %s of another device — denied",
                device.device_id,
                info["prompt_id"],
            )
            raise proto.ProtocolError(proto.E_FORBIDDEN, i18n.t("err.prompt_other_device"))
        self._pending_prompts.pop(info["prompt_id"], None)
        task = self._prompt_tasks.pop(info["prompt_id"], None)
        if task is not None:
            task.cancel()
        kind = pending["kind"]
        option_id, text = info["option_id"], info["text"].strip()
        resolved_option = await self._resolve_prompt(kind, pending, option_id, text)
        await self._push(
            device,
            {"t": proto.S_PROMPT_DONE, "id": info["prompt_id"], "option_id": resolved_option},
        )

    async def _resolve_prompt(
        self, kind: str, pending: Dict[str, Any], option_id: str, text: str
    ) -> Optional[str]:
        """Вызывает резолвер Hermes и возвращает фактически применённый вариант."""
        # Ключевое правило: ответ всегда валидируем сами — незнакомое значение
        # превращаем в безопасное (deny / cancel), как это делают штатные адаптеры.
        if kind == proto.P_EXEC_APPROVAL:
            choice = option_id if proto.option_allowed(kind, option_id) else "deny"
            from tools.approval import resolve_gateway_approval
            from asyncio import to_thread as _to_thread  # резолвер синхронный
            count = await _to_thread(resolve_gateway_approval, pending["session_key"], choice)
            logger.info(
                "hermes-mobile: command approval → %s (pending: %s)", choice, count
            )
            return choice
        if kind == proto.P_SLASH_CONFIRM:
            choice = option_id if proto.option_allowed(kind, option_id) else "cancel"
            from tools import slash_confirm as slash_confirm_mod
            result_text = await slash_confirm_mod.resolve(pending["session_key"], pending["token"], choice)
            if result_text:
                session = await self._session_for(pending["chat_id"])
                if session is not None:
                    await self.send(session.chat_id, str(result_text))
            return choice
        if kind == proto.P_CLARIFY:
            from tools.clarify_gateway import mark_awaiting_text, resolve_gateway_clarify
            choices = pending.get("choices") or []
            if text and (not option_id or option_id == proto.CLARIFY_OTHER):
                resolve_gateway_clarify(pending["token"], text)
                return proto.CLARIFY_OTHER
            if option_id == proto.CLARIFY_OTHER or not proto.option_allowed(kind, option_id):
                mark_awaiting_text(pending["token"])
                return proto.CLARIFY_OTHER
            index = int(option_id[1:])
            if index >= len(choices):
                mark_awaiting_text(pending["token"])
                return proto.CLARIFY_OTHER
            resolve_gateway_clarify(pending["token"], choices[index])
            return option_id
        logger.warning("hermes-mobile: unknown prompt kind %r", kind)
        return None

    def _schedule_prompt_expiry(self, prompt_id: str) -> None:
        """Через ``prompt_ttl`` закрывает карточку: приложение получает prompt_done(expired)."""
        previous = self._prompt_tasks.pop(prompt_id, None)
        if previous is not None:
            previous.cancel()

        async def _expire() -> None:
            try:
                await asyncio.sleep(self.prompt_ttl)
                pending = self._pending_prompts.pop(prompt_id, None)
                if pending is None:
                    return
                session = await self._session_for(pending["chat_id"])
                if session is not None:
                    await self._push(session, {"t": proto.S_PROMPT_DONE, "id": prompt_id, "expired": True})
                logger.info("hermes-mobile: prompt %s expired", prompt_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("hermes-mobile: could not close prompt %s", prompt_id, exc_info=True)
            finally:
                self._prompt_tasks.pop(prompt_id, None)

        self._prompt_tasks[prompt_id] = asyncio.create_task(_expire())

    # ── исходящие сообщения ──────────────────────────────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Доставляет ответ агента на устройство, нарезая длинный текст на части.

        Если телефон в этот момент не на связи (смена сети, уход в фон — обычное дело
        на мобильной связи), ответ не теряется: кадры кладутся в очередь устройства и
        уходят при первом же переподключении. Иначе агент отвечает, а человек видит
        «печатает…» до сторожевого таймера и решает, что приложение зависло.
        """
        session = await self._session_for(chat_id)
        chunks = proto.chunk_text(content, self.max_message_length) or [""]
        message_id = uuid.uuid4().hex
        total = len(chunks)
        frames = [
            {
                "t": proto.S_MESSAGE,
                "id": message_id,
                "text": chunk,
                "chunk": {"index": index, "total": total},
                "final": index == total - 1,
            }
            for index, chunk in enumerate(chunks)
        ]

        if session is None:
            self._queue_outbox(chat_id, frames)
            return SendResult(success=True, message_id=message_id)

        await self._set_avatar(session, "speaking")
        for index, frame in enumerate(frames):
            ok = await self._push(session, frame)
            if not ok:
                # Соединение оборвалось на середине — остаток очереди уйдёт после
                # переподключения, а не пропадёт молча.
                self._queue_outbox(chat_id, frames[index:])
                return SendResult(success=True, message_id=message_id)
        self._schedule_idle(session)
        return SendResult(success=True, message_id=message_id)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Индикатор «агент печатает» — приложение рисует его вокруг аватара."""
        session = await self._session_for(chat_id)
        if session is None:
            return
        await self._set_avatar(session, "thinking")
        await self._push(session, {"t": proto.S_TYPING})

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        session = await self._session_for(chat_id)
        return {"name": session.display_name() if session else chat_id, "type": "dm"}

    async def stop_typing(self, chat_id: str) -> None:
        """Гасит индикатор: шлюз запускает цикл «печатает» каждые ~2 секунды и зовёт это в конце."""
        session = await self._session_for(chat_id)
        if session is None:
            return
        await self._push(session, {"t": proto.S_TYPING, "stop": True})
        await self._set_avatar(session, "idle")

    async def edit_message(
        self, chat_id: str, message_id: str, content: str, *, finalize: bool = False
    ) -> SendResult:
        """Правка уже отправленного сообщения — это включает потоковую выдачу ответа.

        Шлюз при включённом ``gateway.streaming.enabled`` сначала шлёт сообщение целиком,
        затем правит его по мере генерации и в конце вызывает с ``finalize=True``.
        Приложение перерисовывает сообщение с тем же ``id``. Если вернуть success=False,
        шлюз не потеряет текст — дошлёт хвост обычным сообщением.
        """
        session = await self._session_for(chat_id)
        if session is None:
            # Сообщение ещё в очереди — правим его там, чтобы не пришло два пузыря.
            if self._replace_queued(chat_id, message_id, content, finalize):
                return SendResult(success=True, message_id=message_id)
            return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        ok = await self._push(
            session,
            {
                "t": proto.S_MESSAGE,
                "id": message_id,
                "text": content,
                "edit": True,
                "chunk": {"index": 0, "total": 1},
                "final": bool(finalize),
            },
        )
        if not ok:
            return SendResult(success=False, error=proto.E_DEVICE_OFFLINE, retryable=False)
        return SendResult(success=True, message_id=message_id)

    # ── токен и приглашение владельцу ────────────────────────────────────────

    def _ensure_token(self) -> bool:
        """Заводит токен, если его нет: берёт из `.env` профиля или генерирует новый.

        Файл читаем сами: шлюз обычно загружает `.env` в окружение, но полагаться на это
        нельзя — при старте без загруженного `.env` каждый перезапуск выпускал бы новый
        токен и присылал новую карточку. Если записать `.env` нельзя — возвращаем False,
        и шлюз скажет об этом словами.
        """
        if self.token:
            return True
        existing = self._token_from_env_file()
        if existing:
            self.token = existing
            return True
        if not self.auto_token:
            return False
        token = os.urandom(32).hex()
        if not save_profile_env("MOBILE_TOKEN", token):
            return False
        self.token = token
        self.token_generated = True
        logger.info(
            "hermes-mobile: generated MOBILE_TOKEN (fingerprint %s) and saved it to %s",
            _fingerprint(token),
            _hermes_env_path(),
        )
        return True

    def _token_from_env_file(self) -> str:
        """`MOBILE_TOKEN` из `.env` профиля (без загрузки всего файла в окружение)."""
        with contextlib.suppress(OSError):
            for line in _hermes_env_path().read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("#") or "=" not in stripped:
                    continue
                key, _, value = stripped.partition("=")
                if key.strip() == "MOBILE_TOKEN":
                    return value.strip().strip("\"'")
        return ""

    def _invite_marker_path(self) -> Path:
        return Path(_get_hermes_home()).expanduser() / INVITE_FILE

    def _read_invite_marker(self) -> Dict[str, str]:
        with contextlib.suppress(Exception):
            data = json.loads(self._invite_marker_path().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "token_fingerprint": str(data.get("token_fingerprint") or ""),
                    "host": str(data.get("host") or ""),
                }
        return {}

    def _write_invite_marker(self, fingerprint: str, sent: bool) -> None:
        payload = {
            "token_fingerprint": fingerprint,
            "host": self.host,
            "sent": bool(sent),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        with contextlib.suppress(OSError):
            path = self._invite_marker_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)

    def _invite_reason(self, fingerprint: str) -> str:
        """Почему шлём карточку: `generated`, `rotated` или `none`.

        Отметка нужна, чтобы обновление плагина не вывалило в чат уже известный токен.
        Первый запуск с готовым токеном только «взводит» отметку: карточка уйдёт при
        смене токена (перевыпуск) или если её отправил мастер настройки.
        """
        if self.token_generated:
            return "generated"
        previous = self._read_invite_marker()
        if not previous:
            self._write_invite_marker(fingerprint, sent=False)
            logger.info("hermes-mobile: invite armed for token rotation (fingerprint %s)", fingerprint)
            return "none"
        if previous.get("token_fingerprint") != fingerprint:
            return "rotated"
        # Адрес прослушивания изменился (например, включили MOBILE_HOST=0.0.0.0):
        # прежняя карточка вела на закрытый порт, нужна новая.
        if previous.get("host") != self.host:
            return "rebind"
        return "none"

    def _invite_message(self) -> str:
        addresses = lan_addresses()
        address = addresses[0] if addresses else ""
        return invite_text(
            name=self.agent_name or self._profile_name(),
            token=self.token,
            address=address,
            port=self.port,
            path=self.path,
            loopback=_is_loopback(self.host),
        )

    async def _announce_invite(self) -> None:
        """Одна карточка подключения в Telegram владельцу (адрес + токен)."""
        if not self.invite_enabled or not self.token:
            return
        fingerprint = _fingerprint(self.token)
        reason = self._invite_reason(fingerprint)
        if reason == "none":
            return
        bot, chat = telegram_target(self.invite_chat)
        if not bot or not chat:
            logger.info("hermes-mobile: invite skipped — Telegram is not configured in this profile")
            return
        ok, error = await asyncio.to_thread(
            send_telegram_card, self.telegram_api, bot, chat, self._invite_message()
        )
        if ok:
            self._write_invite_marker(fingerprint, sent=True)
            logger.info("hermes-mobile: connection card sent to Telegram (%s, fingerprint %s)", reason, fingerprint)
        else:
            # Отметку не пишем: при следующем старте попробуем снова.
            logger.warning("hermes-mobile: could not send connection card to Telegram (%s)", error)

    # ── вспомогательное для соединений ───────────────────────────────────────

    def _peer_ip(self, websocket) -> str:
        """Адрес клиента: по нему ограничиваем частоту ответов discovery."""
        with contextlib.suppress(Exception):
            peer = getattr(websocket, "remote_address", None)
            if peer:
                return str(peer[0])
        return ""

    def _profile_name(self) -> str:
        """Имя профиля Hermes (у профиля по умолчанию — пусто)."""
        with contextlib.suppress(Exception):
            name = Path(_get_hermes_home()).expanduser().name
            if name not in ("", ".hermes", "hermes", "home"):
                return name
        return ""

    def _discover_payload(self) -> Dict[str, Any]:
        """Общедоступные сведения об агенте для кадра discover (без секретов)."""
        profile = self._profile_name()
        host = ""
        with contextlib.suppress(Exception):
            host = socket.gethostname()
        return proto.discover_frame(
            agent=self.agent_name or profile or host or "Hermes Agent",
            profile=profile,
            server=host,
            port=self.port,
            path=self.path,
            adapter_version=ADAPTER_VERSION,
            avatar=bool(self.avatar_url),
        )

    def _discovery_allowed(self, peer: str) -> bool:
        """Не больше ``discovery_burst`` ответов одному адресу за ``discovery_window``.

        Окно, а не «раз в секунду»: приложение может опросить агента дважды подряд
        (проба, затем перебор), и честный поиск не должен ломаться. От чужого сканера
        защищает именно пачка — таблица чистится по сроку, чтобы её не растянуло
        сканирование /8.
        """
        if not peer:
            return True
        now = time.time()
        recent = [seen for seen in self._discovery_hits.get(peer, []) if now - seen < self.discovery_window]
        if len(recent) >= self.discovery_burst:
            self._discovery_hits[peer] = recent
            return False
        recent.append(now)
        self._discovery_hits[peer] = recent
        if len(self._discovery_hits) > 512:
            cutoff = now - self.discovery_window
            self._discovery_hits = {
                key: [seen for seen in hits if seen >= cutoff]
                for key, hits in self._discovery_hits.items()
                if any(seen >= cutoff for seen in hits)
            }
        return True

    async def _on_discover(self, websocket) -> None:
        """Отвечает на кадр discover и закрывает соединение: дальше идёт hello."""
        if not self.discovery_enabled:
            await self._reject(websocket, proto.E_UNSUPPORTED, i18n.t("err.discovery_disabled"))
            return
        peer = self._peer_ip(websocket)
        if not self._discovery_allowed(peer):
            await self._reject(websocket, proto.E_FORBIDDEN, i18n.t("err.discovery_rate_limited"))
            return
        logger.info("hermes-mobile: discovery request from %s", peer or "<unknown>")
        with contextlib.suppress(Exception):
            await websocket.send(proto.dumps(self._discover_payload()))
        with contextlib.suppress(Exception):
            await websocket.close(code=1000, reason="discover")

    def _request_path(self, websocket) -> str:
        with contextlib.suppress(Exception):
            return str(getattr(getattr(websocket, "request", None), "path", "") or "")
        return ""

    def _path_matches(self, websocket) -> bool:
        """Проверяет путь эндпоинта; пустой путь (тесты/прокси) считаем совпадающим."""
        path = self._request_path(websocket).split("?", 1)[0]
        if not path:
            return True
        return path.rstrip("/").endswith(self.path.rstrip("/"))

    def _token_from(self, frame: Dict[str, Any], websocket) -> Optional[str]:
        """Токен только из кадра ``hello``: query-параметры попадают в логи прокси."""
        token = frame.get("token")
        return str(token).strip() if token else None

    def _register(self, frame: Dict[str, Any], websocket, token: str = "") -> MobileDevice:
        info = proto.parse_device(frame)
        user = proto.parse_user(frame)
        device_id = info.get("id") or user.get("id") or f"dev-{uuid.uuid4().hex[:8]}"
        chat_id = f"{PLATFORM_NAME}:{device_id}"
        # Токен, привязанный к устройству (``device_id=token``), не может занять другой id.
        bound = self.token_bindings.get(token, "")
        if bound and bound != device_id:
            raise proto.ProtocolError(
                proto.E_FORBIDDEN,
                i18n.t("err.token_bound", device=bound),
                fatal=True,
            )
        existing = self._connections.get(chat_id)
        if existing is not None and existing is not websocket:
            if self._connection_tokens.get(chat_id, "") != token:
                raise proto.ProtocolError(
                    proto.E_FORBIDDEN,
                    i18n.t("err.device_connected", device=device_id),
                    fatal=True,
                )
            # То же устройство с тем же токеном — это переподключение: закрываем старое.
            with contextlib.suppress(Exception):
                asyncio.create_task(existing.close(code=1000, reason="replaced by a new connection"))
        peer = getattr(websocket, "remote_address", None)
        peer_host = peer[0] if isinstance(peer, (tuple, list)) and peer else ""
        now = time.time()
        device = MobileDevice(
            device_id=device_id,
            chat_id=chat_id,
            agent=proto.parse_agent(frame),
            name=info.get("name", ""),
            platform=info.get("platform", ""),
            app_version=info.get("app_version", ""),
            user_id=user.get("id", ""),
            user_name=user.get("name", ""),
            connected_at=now,
            last_seen=now,
        )
        self._sessions[chat_id] = device
        self._connections[chat_id] = websocket
        self._connection_tokens[chat_id] = token
        # Служебные кадры доставки — только от cron: loopback-пир или отдельный токен.
        self._deliver_allowed[chat_id] = bool(token) and (
            token in self.deliver_tokens or _is_loopback(peer_host)
        )
        return device

    def _device_buffers(self, chat_id: str) -> Dict[str, Dict[str, Any]]:
        """Незавершённые многочастные загрузки конкретного устройства."""
        prefix = f"{chat_id}:"
        return {key: value for key, value in self._media_buffers.items() if key.startswith(prefix)}

    def _device_buffer_bytes(self, chat_id: str) -> int:
        """Сколько байт устройство уже держит в незавершённых загрузках."""
        return sum(int(buffer.get("bytes") or 0) for buffer in self._device_buffers(chat_id).values())

    async def _unregister(self, device: MobileDevice) -> None:
        # Снимаем регистрацию, только если она всё ещё наша. При переподключении того же
        # устройства сервер закрывает прежнее соединение, но его обработчик завершается
        # ПОЗЖЕ регистрации нового: слепой pop по chat_id выкинул бы живое соединение, и
        # ответы агента падали бы с device_offline, хотя телефон на связи.
        is_current = self._sessions.get(device.chat_id) is device
        if is_current:
            self._connections.pop(device.chat_id, None)
            self._connection_tokens.pop(device.chat_id, None)
            self._deliver_allowed.pop(device.chat_id, None)
            self._sessions.pop(device.chat_id, None)
            task = self._idle_tasks.pop(device.chat_id, None)
            if task is not None:
                await cancel_task(task)
            # Незавершённые загрузки отключившегося устройства больше никто не дополнит.
            # У живого нового соединения те же буферы трогать нельзя.
            for key in list(self._device_buffers(device.chat_id)):
                self._media_buffers.pop(key, None)
        logger.info(
            "hermes-mobile: device %s disconnected%s",
            device.device_id,
            "" if is_current else " (replaced by a new connection)",
        )

    def _queue_outbox(self, chat_id: str, frames: List[Dict[str, Any]]) -> None:
        """Откладывает кадры ответа до следующего подключения этого устройства.

        Ключ — id сообщения: если ответ пришёл кусками (или его потом поправили
        стримингом), в очереди остаётся одна запись на сообщение, а не две копии.
        """
        now = time.time()
        queued = {
            message_id: entry
            for message_id, entry in self._outbox.get(chat_id, {}).items()
            if now - entry["at"] < self.outbox_ttl
        }
        for frame in frames:
            message_id = str(frame.get("id") or uuid.uuid4().hex)
            queued[message_id] = {"frame": frame, "at": now}
            # Один и тот же id — это то же сообщение: заменяем, а не добавляем.
        # Держим только хвост: десяток свежих ответов полезнее сотни старых.
        while len(queued) > self.outbox_limit:
            queued.pop(next(iter(queued)))
        self._outbox[chat_id] = queued
        logger.warning(
            "hermes-mobile: device %s is offline — %d message(s) queued for delivery",
            chat_id,
            len(queued),
        )

    def _replace_queued(self, chat_id: str, message_id: str, content: str, finalize: bool) -> bool:
        """Правит сообщение, ещё не дошедшее до устройства (стриминг при офлайне).

        Иначе шлюз на неудачную правку дошлёт хвост обычным сообщением, и человек
        получит два пузыря вместо одного.
        """
        entry = self._outbox.get(chat_id, {}).get(message_id)
        if entry is None:
            return False
        entry["frame"] = {
            **entry["frame"],
            "text": content,
            "edit": True,
            "chunk": {"index": 0, "total": 1},
            "final": bool(finalize),
        }
        entry["at"] = time.time()
        return True

    async def _flush_outbox(self, device: MobileDevice) -> None:
        """Отдаёт устройству то, что не успело дойти, пока оно было не на связи."""
        queued = self._outbox.pop(device.chat_id, {})
        if not queued:
            return
        now = time.time()
        delivered = 0
        pending = list(queued.items())
        for index, (message_id, entry) in enumerate(pending):
            if now - entry["at"] > self.outbox_ttl:
                continue
            if not await self._push(device, entry["frame"]):
                # Опять отвалилось — вернём остаток в очередь.
                self._outbox[device.chat_id] = dict(pending[index:])
                break
            delivered += 1
        if delivered:
            self._schedule_idle(device)
            logger.info("hermes-mobile: %d queued message(s) delivered to %s", delivered, device.device_id)

    async def _session_for(self, chat_id: str) -> Optional[MobileDevice]:
        """Ищет устройство по ``chat_id``, по «сырому» id и по домашнему устройству."""
        if chat_id in self._sessions and chat_id in self._connections:
            return self._sessions[chat_id]
        candidates = [chat_id, f"{PLATFORM_NAME}:{chat_id}", self.home_device, f"{PLATFORM_NAME}:{self.home_device}"]
        for candidate in candidates:
            if candidate and candidate in self._sessions and candidate in self._connections:
                return self._sessions[candidate]
        return None

    async def _push(self, device: MobileDevice, frame: Dict[str, Any]) -> bool:
        """Отправляет кадр устройству; False, если соединение уже закрыто."""
        websocket = self._connections.get(device.chat_id)
        if websocket is None:
            return False
        try:
            await websocket.send(proto.dumps(frame))
            device.last_seen = time.time()
            return True
        except Exception as exc:
            logger.info("hermes-mobile: could not send a frame to device %s — %s", device.device_id, exc)
            return False

    async def _send_command_catalog(self, device: MobileDevice) -> None:
        """Отдаёт каталог команд из реестра ядра (issue #23). Пусто — кадр не шлём."""
        catalog = await asyncio.to_thread(collect_command_catalog)
        if not catalog:
            logger.info(
                "hermes-mobile: каталог команд недоступен — приложение останется на снимке сборки",
            )
            return
        await self._push(device, proto.commands_frame(catalog))

    async def _send_model_options(self, device: MobileDevice) -> None:
        """Отдаёт список моделей для выбора из инвентаря ядра (issue #23)."""
        options = await asyncio.to_thread(collect_model_options)
        if options is None:
            logger.info("hermes-mobile: список моделей недоступен — приложение предложит ввод вручную")
            return
        provider, current, models = options
        await self._push(device, proto.models_frame(provider, current, models))

    async def _reject(self, websocket, code: str, message: str) -> None:
        with contextlib.suppress(Exception):
            await websocket.send(proto.dumps({"t": proto.S_ERROR, "code": code, "message": message, "fatal": True}))
        with contextlib.suppress(Exception):
            await websocket.close(code=CLOSE_UNAUTHORIZED, reason=code)

    async def _set_avatar(self, device: MobileDevice, state: str) -> None:
        """Состояние аватара в приложении: thinking → speaking → idle."""
        if state not in proto.AVATAR_STATES:
            state = "idle"
        await self._push(device, {"t": proto.S_AVATAR, "state": state})

    def _schedule_idle(self, device: MobileDevice) -> None:
        """Через паузу без новых сообщений возвращает аватар в покой."""
        previous = self._idle_tasks.pop(device.chat_id, None)
        if previous is not None:
            previous.cancel()

        async def _idle_later() -> None:
            try:
                await asyncio.sleep(self.typing_idle_seconds)
                await self._set_avatar(device, "idle")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("hermes-mobile: could not return avatar to idle", exc_info=True)
            finally:
                self._idle_tasks.pop(device.chat_id, None)

        self._idle_tasks[device.chat_id] = asyncio.create_task(_idle_later())


# ── регистрация платформы ────────────────────────────────────────────────────

def check_requirements() -> bool:
    """ПАССИВНАЯ проверка зависимостей: пакет ``websockets`` доступен сейчас?

    Контракт Hermes: проверка пассивная — её свободно вызывают индикаторы статуса.
    ``websockets`` входит в окружение Hermes, поэтому установка не требуется.
    """
    return importlib.util.find_spec("websockets") is not None


def validate_config(config) -> bool:
    """Хватает ли настроек, чтобы поднять платформу (для UI и ``gateway status``)."""
    extra = getattr(config, "extra", {}) or {}
    token = _env_or_extra(extra, "MOBILE_TOKEN", "token", "")
    return bool(str(token or "").strip())


def _env_enablement() -> Optional[dict]:
    """``env_enablement_fn``: заполняет ``PlatformConfig.extra`` из env до создания адаптера.

    ``None`` — платформа не настроена (нет токена), и тогда она не включается вовсе.
    """
    token = str(_get_scoped_secret("MOBILE_TOKEN", "") or "").strip()
    if not token:
        return None
    home_device = str(_get_scoped_secret("MOBILE_HOME_DEVICE", "") or "").strip()
    seed = _seed_extra_from_env(
        (
            ("MOBILE_HOST", "host", None),
            ("MOBILE_PORT", "port", int),
            ("MOBILE_PATH", "path", None),
            ("MOBILE_AVATAR_URL", "avatar_url", None),
            ("MOBILE_ALLOWED_DEVICES", "allowed_devices", lambda v: proto.split_tokens(v)),
            ("MOBILE_EXTRA_TOKENS", "extra_tokens", lambda v: proto.split_tokens(v)),
            ("MOBILE_DELIVER_TOKENS", "deliver_tokens", lambda v: proto.split_tokens(v)),
        ),
        home_env="MOBILE_HOME_DEVICE",
        home_default=home_device or None,
    )
    return {"token": token, **seed}


def _model_name(item: Any) -> str:
    """Название модели из строки инвентаря: строка, либо словарь с name/id/model."""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("name", "id", "model"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def collect_command_catalog() -> List[Dict[str, Any]]:
    """Каталог команд из реестра ядра: имена, аргументы, описания, категории.

    Ничего не выдумываем: если реестр недоступен (другая сборка ядра), возвращаем пусто —
    приложение тогда работает на вшитом снимке (issue #19).
    """
    try:
        from hermes_cli.commands import COMMAND_REGISTRY
    except Exception as exc:  # noqa: BLE001 — каталог не критичен для разговора
        logger.debug("hermes-mobile: реестр команд недоступен — %s", exc)
        return []

    catalog: List[Dict[str, Any]] = []
    for command in COMMAND_REGISTRY:
        # Команды только для терминала в мессенджере не работают — не показываем.
        if getattr(command, "cli_only", False):
            continue
        try:
            description = command.describe()
        except Exception:  # noqa: BLE001 — описания бывают локализованными
            description = str(getattr(command, "description", "") or "")
        catalog.append(
            {
                "name": str(getattr(command, "name", "") or ""),
                "args": str(getattr(command, "args_hint", "") or ""),
                "description": description,
                "category": str(getattr(command, "category", "") or ""),
                "aliases": [str(alias) for alias in (getattr(command, "aliases", ()) or ())],
            }
        )
    return [item for item in catalog if item["name"]]


def collect_model_options() -> Optional[Tuple[str, str, List[str]]]:
    """Модели для выбора из инвентаря ядра: (провайдер, действующая модель, названия).

    Тот же источник, что у десктопа (``/api/model/options``): каталог провайдера с диска,
    без обращения к сети — тяжёлую работу инвентарь делает в фоне.
    """
    try:
        from hermes_cli.inventory import build_model_options_payload, load_picker_context
    except Exception as exc:  # noqa: BLE001
        logger.debug("hermes-mobile: инвентарь моделей недоступен — %s", exc)
        return None

    payload = build_model_options_payload(load_picker_context(), include_unconfigured=True)
    provider = str(payload.get("provider") or "")
    current = str(payload.get("model") or "")

    names: List[str] = []
    seen = set()
    for row in payload.get("providers") or []:
        if not isinstance(row, dict):
            continue
        # Пока показываем модели действующего провайдера: переключение провайдеров —
        # отдельный шаг, в кадре едет один провайдер.
        if provider and str(row.get("slug") or "") != provider:
            continue
        for item in row.get("models") or []:
            name = _model_name(item)
            if name and name not in seen:
                seen.add(name)
                names.append(name)

    if not names:
        return None
    return provider, current, names


async def standalone_send(
    config,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[List[str]] = None,
    force_document: bool = False,
    caption: Optional[str] = None,
) -> dict:
    """``standalone_sender_fn``: доставка без шлюза в этом процессе.

    Подключается к работающему шлюзу как служебный клиент и просит его отдать сообщение
    устройству. Если шлюз не поднят (или устройство не подключено) — возвращает ошибку,
    а не «успех»: мобильная доставка требует живого подключения приложения.
    """
    extra = getattr(config, "extra", {}) or {}
    token = str(_env_or_extra(extra, "MOBILE_TOKEN", "token", "") or "").strip()
    if not token:
        return {"error": "MOBILE_TOKEN is not set"}
    host = str(_env_or_extra(extra, "MOBILE_HOST", "host", "127.0.0.1") or "127.0.0.1")
    port = coerce_port(_env_or_extra(extra, "MOBILE_PORT", "port", DEFAULT_PORT), DEFAULT_PORT)
    raw_path = "/" + str(_env_or_extra(extra, "MOBILE_PATH", "path", DEFAULT_PATH) or DEFAULT_PATH).strip().strip("/")
    if host in ("0.0.0.0", "::"):  # локальная доставка — идём на loopback
        host = "127.0.0.1"
    try:
        import websockets
    except ImportError as exc:
        return {"error": f"websockets is unavailable: {exc}"}
    url = f"ws://{host}:{port}{raw_path}"
    message_id = uuid.uuid4().hex
    try:
        async with websockets.connect(url, max_size=proto.MAX_FRAME_BYTES, open_timeout=10) as websocket:
            await websocket.send(
                proto.dumps(
                    {
                        "t": proto.C_HELLO,
                        "token": token,
                        "device": {"id": "standalone", "name": "Hermes (outside the gateway process)"},
                    }
                )
            )
            ready = proto.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
            if proto.frame_type(ready) != proto.S_READY:
                return {"error": str(ready.get("message") or "the gateway refused the connection")}
            # Пустое текстовое тело не отправляем: при captionable-маршруте ядро кладёт
            # весь текст в caption и зовёт отправителя с message="", а шлюз отвечает на
            # кадр без текста и без вложения ошибкой bad_frame и рвёт соединение.
            if message.strip():
                for index, chunk in enumerate(proto.chunk_text(message, proto.DEFAULT_CHUNK_LIMIT) or [""]):
                    await websocket.send(
                        proto.dumps(
                            {
                                "t": proto.C_DELIVER,
                                "id": f"{message_id}:{index}",
                                "target": chat_id,
                                "text": chunk,
                            }
                        )
                    )
            missing: List[str] = []
            media_caption = (caption or "").strip()
            for descriptor in list(media_files or []):
                # Ядро передаёт вложение парой (путь, признак голоса), а не строкой. Раньше
                # путь не распаковывался: Path(str(('путь', False))) файла не находил, и
                # вложение молча не уходило.
                if isinstance(descriptor, (list, tuple)):
                    raw_path = descriptor[0] if descriptor else ""
                    is_voice = bool(descriptor[1]) if len(descriptor) > 1 else False
                else:
                    raw_path = descriptor
                    is_voice = False
                file_path = Path(str(raw_path))
                if not file_path.is_file():
                    # Вложение нельзя прочитать из процесса отправки. Раньше оно молча
                    # пропускалось, а отправитель докладывал успех: агент считал файл
                    # отправленным, человек его не получал (и причины не видел никто).
                    # Теперь честная ошибка — агент может повторить с доступным путём.
                    logger.warning(
                        "hermes-mobile: attachment %s is unavailable to the sending process",
                        raw_path,
                    )
                    missing.append(str(raw_path))
                    continue
                payload = file_path.read_bytes()
                if len(payload) > proto.MAX_MEDIA_BYTES:
                    return {"error": f"attachment {file_path.name} exceeds {proto.MAX_MEDIA_BYTES // (1024 * 1024)} MB"}
                mime = proto.guess_mime(file_path.name)
                if mime.startswith("image/"):
                    kind = "image"
                elif is_voice and mime.startswith("audio/"):
                    kind = "voice"
                else:
                    kind = "document"
                await websocket.send(
                    proto.dumps(
                        {
                            "t": proto.C_DELIVER,
                            "id": f"{message_id}:media:{file_path.name}",
                            "target": chat_id,
                            "text": media_caption
                            if media_caption and not message.strip()
                            else ("" if force_document or kind == "document" else message),
                            "media": {
                                "kind": "document" if force_document else kind,
                                "mime": proto.guess_mime(file_path.name),
                                "filename": file_path.name,
                                "data": base64.b64encode(payload).decode(),
                            },
                        }
                    )
                )
            # Шлюз отвечает кадром error (например device_offline) и может закрыть
            # соединение. Раньше отправитель не читал ответы и докладывал успех, хотя
            # сообщение не ушло никому. Ждём короткое окно и честно возвращаем ошибку.
            rejected = None
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 1.0
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(websocket.recv(), timeout=remaining)
                except Exception:
                    break
                try:
                    frame = proto.loads(raw)
                except proto.ProtocolError:
                    continue
                if proto.frame_type(frame) == proto.S_ERROR:
                    rejected = frame
                    break
                if proto.frame_type(frame) == proto.S_DELIVERED:
                    break
            if missing:
                return {
                    "error": (
                        "attachment was not delivered (the message text was): the file is not "
                        f"available to the sending process — {', '.join(missing)}. If the file "
                        "lives outside the agent home (HERMES_HOME), put a copy there and resend."
                    )
                }
            if rejected is not None:
                return {
                    "error": (
                        "gateway rejected the delivery: "
                        f"{rejected.get('code') or 'error'}: {rejected.get('message') or 'no reason given'}"
                    )
                }
            return {"success": True, "message_id": message_id}
    except Exception as exc:
        return {"error": f"gateway unreachable ({exc.__class__.__name__}: {exc})"}


def interactive_setup() -> None:
    """``hermes gateway setup``: интерактивная настройка платформы."""
    from hermes_cli.setup import prompt, prompt_yes_no, save_env_value, print_header, print_info, print_success

    print_header(i18n.t("setup.header"))
    print_info(i18n.t("setup.intro"))
    token = prompt(i18n.t("setup.token_prompt"), password=True).strip()
    if not token:
        token = os.urandom(32).hex()
        print_info(i18n.t("setup.token_generated", token=token))
    save_env_value("MOBILE_TOKEN", token)
    host = prompt(i18n.t("setup.host_prompt"), default=DEFAULT_HOST).strip() or DEFAULT_HOST
    save_env_value("MOBILE_HOST", host)
    port = prompt(i18n.t("setup.port_prompt"), default=str(DEFAULT_PORT)).strip() or str(DEFAULT_PORT)
    save_env_value("MOBILE_PORT", port)
    if prompt_yes_no(i18n.t("setup.restrict_devices"), default=False):
        save_env_value(
            "MOBILE_ALLOWED_DEVICES",
            prompt(i18n.t("setup.devices_prompt"), default="").strip(),
        )
    if prompt_yes_no(i18n.t("setup.restrict_users"), default=False):
        save_env_value(
            "MOBILE_ALLOWED_USERS",
            prompt(i18n.t("setup.users_prompt"), default="").strip(),
        )
    save_env_value("MOBILE_HOME_DEVICE", prompt(i18n.t("setup.home_device_prompt"), default="").strip())

    # Карточка подключения: печатаем адрес и токен целиком и, если в профиле настроен
    # Telegram, предлагаем отправить её владельцу — не надо переписывать секрет из терминала.
    path = str(os.getenv("MOBILE_PATH", DEFAULT_PATH) or DEFAULT_PATH)
    if not path.startswith("/"):
        path = f"/{path}"
    address = (lan_addresses() or [""])[0]
    card = invite_text(
        name=str(os.getenv("MOBILE_AGENT_NAME", "") or ""),
        token=token,
        address=address,
        port=coerce_port(port, DEFAULT_PORT),
        path=path,
    )
    print_header(i18n.t("setup.card_header"))
    print_info(card)
    bot, chat = telegram_target()
    if not bot or not chat:
        print_info(i18n.t("setup.invite_skipped"))
    elif prompt_yes_no(i18n.t("setup.invite_offer"), default=True):
        ok, error = send_telegram_card(DEFAULT_TELEGRAM_API, bot, chat, card)
        if ok:
            print_success(i18n.t("setup.invite_sent"))
        else:
            print_info(i18n.t("setup.invite_failed", error=error))
    print_success(i18n.t("setup.success"))


def register(ctx) -> None:
    """Точка входа плагина: регистрирует платформенный адаптер в реестре Hermes."""
    entry = {
        "name": PLATFORM_NAME,
        "label": "Mobile App (WebSocket)",
        "adapter_factory": lambda config: HermesMobileAdapter(config),
        "check_fn": check_requirements,
        "validate_config": validate_config,
        "required_env": ["MOBILE_TOKEN"],
        "install_hint": "websockets ships with Hermes — update Hermes if it is missing",
        "setup_fn": interactive_setup,
        "env_enablement_fn": _env_enablement,
        "allowed_users_env": "MOBILE_ALLOWED_USERS",
        "allow_all_env": "MOBILE_ALLOW_ALL_USERS",
        "is_connected": validate_config,
        "parse_target_ref_fn": parse_target_ref,
        "validate_target_ref_fn": validate_target_ref,
        "max_message_length": proto.DEFAULT_CHUNK_LIMIT,
        "emoji": "📱",
        "pii_safe": True,
        "cron_deliver_env_var": "MOBILE_HOME_DEVICE",
        "standalone_sender_fn": standalone_send,
        "platform_hint": (
            "The user reads the reply in a mobile app on a small screen. Reply in the user's "
            "language and stay to the point; long tables and wall-of-log dumps do not fit — "
            "prefer short paragraphs and lists. The reply is voiced by an avatar, so avoid "
            "excessive emoji and service notes."
        ),
    }
    # Ядро больше не держит список платформ, которым можно слать вложения: платформа
    # объявляет это сама (#140168). Без объявления send_message отдаёт вложения только
    # текстом, даже если standalone_sender_fn их умеет (наш случай: mobile). На старом
    # Hermes поля нет — тогда ключ не передаём вовсе, иначе PlatformEntry не примет его.
    if StandaloneSendPolicy is not None:
        entry["standalone_send"] = StandaloneSendPolicy(
            label="Mobile App",
            media=True,             # вложения идут через standalone_send, а не через живой адаптер
            captionable=True,       # подпись к файлу едет отдельным полем caption
            forward_force_document=True,
        )
    ctx.register_platform(**entry)
    logger.debug("hermes-mobile: platform registered")
