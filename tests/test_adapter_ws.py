"""Живые тесты адаптера hermes-mobile: реальный WebSocket-сервер, реальный клиент.

Ничего не подменяется «наполовину»: поднимается настоящий сервер адаптера
(``websockets.serve``), к нему подключается настоящий клиент, кадры идут по сети
loopback. У агента подменяется только обработчик входящих (``handle_message``) —
в тесте он записывает события, потому что полный прогон агента это отдельный тест
уровня шлюза.

Платформа регистрируется в настоящем реестре через ``register(fake_ctx)``: так
проверяется и то, что наши аргументы регистрации принимаются ``PlatformEntry``.
"""

import asyncio
import base64
import contextlib
import json
import os
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "adapter"))

import websockets  # noqa: E402

try:  # тесты адаптера требуют платформенный API Hermes; протокольные тесты — нет
    from gateway.config import PlatformConfig  # noqa: E402
    from gateway.platform_registry import PlatformEntry, platform_registry  # noqa: E402

    HAS_HERMES = True
except ImportError:  # pragma: no cover — CI без Hermes
    HAS_HERMES = False
    PlatformConfig = object  # type: ignore[assignment,misc]
    PlatformEntry = object  # type: ignore[assignment,misc]
    platform_registry = None  # type: ignore[assignment]

from hermes_mobile import adapter as mobile_adapter  # noqa: E402
from hermes_mobile import protocol as proto  # noqa: E402

TOKEN = "t" * 64


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _register_platform() -> dict:
    """Регистрирует платформу так же, как это делает менеджер плагинов Hermes."""
    captured: dict = {}

    class FakeCtx:
        def register_platform(self, **kwargs):
            captured.update(kwargs)
            fields = {k: v for k, v in kwargs.items() if k in PlatformEntry.__dataclass_fields__}
            entry = PlatformEntry(**fields)
            platform_registry.register(entry)
            return entry

    mobile_adapter.register(FakeCtx())
    return captured


class RecorderAdapter(mobile_adapter.HermesMobileAdapter):
    """Адаптер, который вместо запуска агента записывает входящие события."""

    def __init__(self, config, **kwargs):
        super().__init__(config, **kwargs)
        self.events = []
        self._event_signal = asyncio.Event()

    async def handle_message(self, event):
        self.events.append(event)
        self._event_signal.set()

    async def next_event(self, timeout: float = 5.0):
        for _ in range(50):
            if self.events:
                return self.events[-1]
            self._event_signal.clear()
            try:
                await asyncio.wait_for(self._event_signal.wait(), timeout=timeout / 10)
            except asyncio.TimeoutError:
                continue
        raise AssertionError("адаптер не передал событие агенту")


@unittest.skipUnless(HAS_HERMES, "нужен Hermes Agent (платформенный API)")
class BaseWS(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._hermes_home = tempfile.mkdtemp(prefix="mobile-test-home-")
        os.environ["HERMES_HOME"] = self._hermes_home
        for key in ("MOBILE_TOKEN", "MOBILE_HOST", "MOBILE_PORT", "MOBILE_PATH", "MOBILE_ALLOWED_USERS"):
            os.environ.pop(key, None)
        self.captured = _register_platform()
        self.port = _free_port()
        self.extra = {
            "token": TOKEN,
            "host": "127.0.0.1",
            "port": self.port,
            "path": "/ws",
            "avatar_url": "https://hermes-go.com/avatar/index.html?v=2",
        }
        self.config = PlatformConfig(enabled=True, extra=dict(self.extra))
        self.adapter = RecorderAdapter(self.config)

    async def asyncTearDown(self):
        await self.adapter.disconnect()
        os.environ.pop("HERMES_HOME", None)

    def url(self, token: str | None = TOKEN) -> str:
        base = f"ws://127.0.0.1:{self.port}/ws"
        return f"{base}?token={token}" if token else base

    async def hello(self, websocket, *, token=TOKEN, device_id="dev-1"):
        await websocket.send(
            proto.dumps(
                {
                    "t": proto.C_HELLO,
                    "token": token,
                    "device": {"id": device_id, "name": "Телефон Евгения", "platform": "android", "app_version": "1.0.0"},
                    "user": {"id": "u-1", "name": "Евгений"},
                }
            )
        )
        self.ready_frame = proto.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
        return self.ready_frame

    async def hello_and_store(self, websocket, **kwargs):
        """Как ``hello``, но запоминает кадр ready (для проверок возможностей)."""
        self.ready_frame = await self.hello(websocket, **kwargs)
        return self.ready_frame

    async def recv_frame(self, websocket, kind=None, timeout=5.0):
        """Читает кадры до нужного типа (аватар/typing приходят вперемешку с сообщениями)."""
        for _ in range(50):
            frame = proto.loads(await asyncio.wait_for(websocket.recv(), timeout=timeout))
            if kind is None or frame.get("t") == kind:
                return frame
        raise AssertionError(f"кадр {kind} не пришёл")


class TestRegistration(BaseWS):
    async def test_register_passes_real_contract(self):
        """register() отдаёт реестру корректные аргументы (иначе PlatformEntry упал бы)."""
        self.assertEqual(self.captured["name"], "mobile")
        self.assertEqual(self.captured["label"], "Mobile App (WebSocket)")
        self.assertEqual(self.captured["required_env"], ["MOBILE_TOKEN"])
        self.assertTrue(self.captured["check_fn"]())  # websockets установлен
        self.assertTrue(callable(self.captured["standalone_sender_fn"]))
        self.assertTrue(callable(self.captured["env_enablement_fn"]))
        self.assertIsInstance(self.captured["adapter_factory"](self.config), mobile_adapter.HermesMobileAdapter)
        self.assertIn("language", self.captured["platform_hint"].lower())

    async def test_media_policy_declared_when_core_supports_it(self):
        """Вложения маршрутизируются объявлением платформы, а не таблицей в ядре (#121864)."""
        if mobile_adapter.StandaloneSendPolicy is None:
            self.skipTest("ядро без StandaloneSendPolicy")
        policy = self.captured.get("standalone_send")
        self.assertIsNotNone(policy)
        self.assertTrue(policy.media)
        self.assertTrue(policy.captionable)

    async def test_platform_enum_resolves(self):
        self.assertEqual(str(mobile_adapter.Platform("mobile").value), "mobile")


class TestConnectAndAuth(BaseWS):
    async def test_connect_starts_server(self):
        self.assertTrue(await self.adapter.connect())
        self.assertIn(f"ws://127.0.0.1:{self.port}/ws", self.adapter.listener_base or "")

    async def test_connect_without_token_fails_descriptively(self):
        # Автогенерация выключена — тогда шлюз говорит словами, что токена нет.
        self.adapter.token = ""
        self.adapter.auto_token = False
        self.assertFalse(await self.adapter.connect())
        self.assertIn("MOBILE_TOKEN", self.adapter._fatal_error_message or "")

    async def test_connect_without_token_generates_it(self):
        # По умолчанию плагин заводит секрет сам и не требует ручной настройки.
        self.adapter.token = ""
        self.assertTrue(await self.adapter.connect())
        self.assertEqual(len(self.adapter.token), 64)
        self.assertTrue(self.adapter.token_generated)

    async def test_ready_frame_on_valid_token(self):
        await self.adapter.connect()
        async with websockets.connect(self.url()) as websocket:
            ready = await self.hello(websocket)
        self.assertEqual(ready["t"], proto.S_READY)
        self.assertEqual(ready["v"], proto.PROTOCOL_VERSION)
        self.assertEqual(ready["session"], "mobile:dev-1")
        self.assertEqual(ready["avatar_url"], self.extra["avatar_url"])
        self.assertTrue(ready["capabilities"]["voice"])

    async def test_wrong_token_is_rejected_and_closed(self):
        await self.adapter.connect()
        async with websockets.connect(self.url()) as websocket:
            frame = await self.hello(websocket, token="неверный-токен")
            self.assertEqual(frame["t"], proto.S_ERROR)
            self.assertEqual(frame["code"], proto.E_AUTH_FAILED)
            self.assertTrue(frame["fatal"])
            with self.assertRaises(websockets.exceptions.ConnectionClosed) as ctx:
                await asyncio.wait_for(websocket.recv(), timeout=5)
            self.assertEqual(ctx.exception.rcvd.code, mobile_adapter.CLOSE_UNAUTHORIZED)

    async def test_token_in_query_string_is_rejected(self):
        """Токен в URL не принимается: query-строки попадают в логи прокси."""
        await self.adapter.connect()
        async with websockets.connect(self.url(TOKEN)) as websocket:
            await websocket.send(proto.dumps({"t": proto.C_HELLO, "device": {"id": "dev-q"}}))
            frame = proto.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
            self.assertEqual(frame["t"], proto.S_ERROR)
            self.assertEqual(frame["code"], proto.E_AUTH_FAILED)
            with self.assertRaises(websockets.exceptions.ConnectionClosed) as ctx:
                await asyncio.wait_for(websocket.recv(), timeout=5)
            self.assertEqual(ctx.exception.rcvd.code, mobile_adapter.CLOSE_UNAUTHORIZED)

    async def test_first_frame_must_be_hello(self):
        await self.adapter.connect()
        async with websockets.connect(self.url()) as websocket:
            await websocket.send(proto.dumps({"t": proto.C_TEXT, "text": "привет"}))
            frame = proto.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
        self.assertEqual(frame["code"], proto.E_BAD_FRAME)


class TestInbound(BaseWS):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.adapter.connect()
        self.websocket = await websockets.connect(self.url())
        await self.hello(self.websocket)

    async def asyncTearDown(self):
        await self.websocket.close()
        await super().asyncTearDown()

    async def test_text_reaches_agent_with_normalized_source(self):
        await self.websocket.send(proto.dumps({"t": proto.C_TEXT, "id": "m1", "text": "Сколько стоит сервер?"}))
        event = await self.adapter.next_event()
        self.assertEqual(event.text, "Сколько стоит сервер?")
        self.assertEqual(event.message_id, "m1")
        self.assertEqual(event.source.chat_id, "mobile:dev-1")
        self.assertEqual(event.source.chat_type, "dm")
        self.assertEqual(event.source.user_id, "u-1")
        # Метаданные события должны остаться пустыми: ядро Hermes (native admission,
        # session_envelope._native_metadata) принимает во входящем событии только метаданные
        # WhatsApp, а любые другие отклоняет с invalid_params — сообщение тогда не сохраняется
        # и до агента не доходит. Устройство видно из source и журнала адаптера.
        self.assertEqual(event.metadata, {})

    async def test_avatar_goes_thinking_then_idle(self):
        await self.websocket.send(proto.dumps({"t": proto.C_TEXT, "id": "m2", "text": "привет"}))
        frame = proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))
        self.assertEqual((frame["t"], frame["state"]), (proto.S_AVATAR, "thinking"))
        await self.adapter.send("mobile:dev-1", "ответ")
        self.assertEqual(proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))["state"], "speaking")

    async def test_duplicate_message_id_is_ignored(self):
        for _ in range(3):
            await self.websocket.send(proto.dumps({"t": proto.C_TEXT, "id": "dup", "text": "один раз"}))
        await self.adapter.next_event()
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.adapter.events), 1)

    async def test_empty_text_is_rejected_with_error_frame(self):
        await self.websocket.send(proto.dumps({"t": proto.C_TEXT, "id": "m3", "text": "   "}))
        frame = proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))
        self.assertEqual(frame["t"], proto.S_ERROR)
        self.assertEqual(frame["code"], proto.E_BAD_FRAME)
        self.assertEqual(self.adapter.events, [])

    async def test_unknown_frame_is_ignored(self):
        await self.websocket.send(proto.dumps({"t": "какой-то-новый-кадр", "поле": 1}))
        await self.websocket.send(proto.dumps({"t": proto.C_TEXT, "id": "m4", "text": "работает"}))
        event = await self.adapter.next_event()
        self.assertEqual(event.text, "работает")

    async def test_ping_pong(self):
        await self.websocket.send(proto.dumps({"t": proto.C_PING, "ts": 42}))
        frame = proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))
        self.assertEqual(frame, {"t": proto.S_PONG, "ts": 42})

    async def test_voice_message_saved_and_forwarded(self):
        wav = b"RIFF" + b"\x00" * 64 + b"WAVEfmt "
        await self.websocket.send(
            proto.dumps(
                {
                    "t": proto.C_AUDIO,
                    "id": "v1",
                    "format": "wav",
                    "data": base64.b64encode(wav).decode(),
                    "text": "распознанный текст",
                }
            )
        )
        event = await self.adapter.next_event()
        self.assertEqual(str(event.message_type), "MessageType.VOICE")
        self.assertEqual(event.text, "распознанный текст")
        self.assertEqual(event.metadata, {})   # см. тест выше: метаданные ядро отклоняет
        self.assertEqual(len(event.media_urls), 1)
        saved = os.path.join(self._hermes_home, "cache", "mobile-media", "v1.wav")
        self.assertTrue(os.path.exists(saved))
        with open(saved, "rb") as handle:
            self.assertEqual(handle.read(), wav)

    async def test_two_devices_are_separate_sessions(self):
        second = await websockets.connect(self.url())
        await self.hello(second, device_id="dev-2")
        await second.send(proto.dumps({"t": proto.C_TEXT, "id": "s1", "text": "со второго телефона"}))
        for _ in range(50):
            if self.adapter.events:
                break
            await asyncio.sleep(0.1)
        self.assertEqual(self.adapter.events[-1].source.chat_id, "mobile:dev-2")
        # Ответ уходит именно на второе устройство.
        await self.adapter.send("mobile:dev-2", "ответ второму")
        frame = await self.recv_frame(second, proto.S_MESSAGE)
        self.assertEqual(frame["text"], "ответ второму")
        await second.close()


class TestOutbound(BaseWS):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.adapter.connect()
        self.websocket = await websockets.connect(self.url())
        await self.hello(self.websocket)

    async def asyncTearDown(self):
        await self.websocket.close()
        await super().asyncTearDown()

    async def test_send_chunks_long_answer(self):
        long_text = "Строка про тарифы и слоты. " * 300
        result = await self.adapter.send("mobile:dev-1", long_text)
        self.assertTrue(result.success)
        self.assertTrue(result.message_id)
        frames = []
        while True:
            frame = await self.recv_frame(self.websocket, proto.S_MESSAGE)
            frames.append(frame)
            if frame["final"]:
                break
        self.assertGreater(len(frames), 1)
        self.assertEqual([f["chunk"]["index"] for f in frames], list(range(len(frames))))
        self.assertEqual(frames[0]["chunk"]["total"], len(frames))
        self.assertEqual(
            "".join("".join(f["text"] for f in frames).split()), "".join(long_text.split())
        )
        self.assertEqual(len({f["id"] for f in frames}), 1)

    async def test_send_to_offline_device_is_queued_not_lost(self):
        """Ответ офлайн-устройству не теряется: он ждёт переподключения (см. TestOutbox).

        Прежде такой ответ возвращал ошибку device_offline и пропадал: агент ответил,
        а человек до сторожа так и не увидел ничего.
        """
        result = await self.adapter.send("mobile:не-подключено", "привет")
        self.assertTrue(result.success, result.error)
        self.assertTrue(self.adapter._outbox.get("mobile:не-подключено"))

    async def test_typing_indicator(self):
        await self.adapter.send_typing("mobile:dev-1")
        states = []
        for _ in range(2):
            frame = proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))
            states.append((frame["t"], frame.get("state")))
        self.assertIn((proto.S_AVATAR, "thinking"), states)
        self.assertIn((proto.S_TYPING, None), states)

    async def test_chat_info_and_session_lookup_by_raw_id(self):
        info = await self.adapter.get_chat_info("dev-1")  # без префикса mobile:
        self.assertEqual(info, {"name": "Телефон Евгения", "type": "dm"})

    async def test_home_device_fallback(self):
        self.adapter.home_device = "dev-1"
        result = await self.adapter.send("", "в домашнее устройство")
        self.assertTrue(result.success)

    async def test_deliver_frame_routes_to_target(self):
        await self.websocket.send(
            proto.dumps({"t": proto.C_DELIVER, "id": "d1", "target": "dev-1", "text": "напоминание из cron"})
        )
        frame = await self.recv_frame(self.websocket, proto.S_MESSAGE)
        self.assertEqual(frame["text"], "напоминание из cron")

    async def test_deliver_to_unknown_target_returns_error(self):
        await self.websocket.send(
            proto.dumps({"t": proto.C_DELIVER, "id": "d2", "target": "нет-такого", "text": "текст"})
        )
        frame = proto.loads(await asyncio.wait_for(self.websocket.recv(), timeout=5))
        self.assertEqual(frame["code"], proto.E_DEVICE_OFFLINE)

    async def test_standalone_send_end_to_end(self):
        """standalone_sender_fn (cron вне шлюза) реально доставляет сообщение устройству."""
        config = PlatformConfig(enabled=True, extra={"token": TOKEN, "host": "127.0.0.1", "port": self.port, "path": "/ws"})
        result = await mobile_adapter.standalone_send(config, "dev-1", "сообщение из cron")
        self.assertTrue(result["success"], result)
        frame = await self.recv_frame(self.websocket, proto.S_MESSAGE)
        self.assertEqual(frame["text"], "сообщение из cron")

    async def test_standalone_send_delivers_markdown_attachment(self):
        """Файл .md уходит приложению кадром media (kind=document, mime=text/markdown).

        Вложение передаём ПАРОЙ (путь, признак голоса) — именно так его передаёт ядро.
        Раньше отправитель ждал строку: путь не распаковывался, файл «не находился»
        и вложение молча не уходило.
        """
        config = PlatformConfig(enabled=True, extra={"token": TOKEN, "host": "127.0.0.1", "port": self.port, "path": "/ws"})
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "заметка.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("# Привет\n")

            for attachment in ((path, False), path):
                with self.subTest(attachment=attachment):
                    # Ядро зовёт отправителя с подписью и признаком документа — повторяем это.
                    result = await mobile_adapter.standalone_send(
                        config, "dev-1", "Заметка во вложении.", media_files=[attachment],
                        caption="Заметка во вложении.", force_document=False,
                    )

                    self.assertTrue(result.get("success"), result)
                    frame = await self.recv_frame(self.websocket, proto.S_MEDIA)
                    self.assertEqual(frame["kind"], "document")
                    self.assertEqual(frame["mime"], "text/markdown")
                    self.assertEqual(frame["filename"], "заметка.md")
                    self.assertTrue(frame["final"])
                    self.assertEqual(base64.b64decode(frame["data"]).decode("utf-8"), "# Привет\n")

    async def test_standalone_send_reports_unavailable_attachment(self):
        """Недоступный файл — ошибка, а не «успех»: иначе агент считает вложение отправленным."""
        config = PlatformConfig(enabled=True, extra={"token": TOKEN, "host": "127.0.0.1", "port": self.port, "path": "/ws"})
        missing = "/нет-такой-папки/заметка.md"

        result = await mobile_adapter.standalone_send(
            config, "dev-1", "Заметка во вложении.", media_files=[(missing, False)]
        )

        self.assertFalse(result.get("success"))
        self.assertIn("error", result)
        self.assertIn("заметка.md", result["error"])
        # В сообщении — путь, а не repr пары.
        self.assertNotIn("False", result["error"])
        # Текст уходит (он не зависит от файла), а вложения быть не должно.
        frame = await self.recv_frame(self.websocket, proto.S_MESSAGE)
        self.assertEqual(frame["text"], "Заметка во вложении.")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.websocket.recv(), timeout=1)

    async def test_standalone_send_without_gateway_reports_error(self):
        config = PlatformConfig(enabled=True, extra={"token": TOKEN, "host": "127.0.0.1", "port": _free_port(), "path": "/ws"})
        result = await mobile_adapter.standalone_send(config, "dev-1", "некому доставить")
        self.assertIn("error", result)
        self.assertFalse(result.get("success"))


class TestAllowedUsers(BaseWS):
    async def test_device_not_in_whitelist_is_rejected(self):
        self.adapter.allowed_devices = ["dev-allowed"]
        await self.adapter.connect()
        async with websockets.connect(self.url()) as websocket:
            frame = await self.hello(websocket, device_id="dev-чужой")
            self.assertEqual(frame["code"], proto.E_AUTH_FAILED)


class TestEnvEnablement(BaseWS):
    async def test_env_enablement_seeds_extra(self):
        os.environ["MOBILE_TOKEN"] = "e" * 64
        os.environ["MOBILE_PORT"] = "9999"
        os.environ["MOBILE_ALLOWED_DEVICES"] = "dev-1, dev-2"
        try:
            seed = mobile_adapter._env_enablement()
        finally:
            for key in ("MOBILE_TOKEN", "MOBILE_PORT", "MOBILE_ALLOWED_DEVICES"):
                os.environ.pop(key, None)
        self.assertEqual(seed["token"], "e" * 64)
        self.assertEqual(seed["port"], 9999)
        self.assertEqual(seed["allowed_devices"], ["dev-1", "dev-2"])

    async def test_env_enablement_returns_none_without_token(self):
        self.assertIsNone(mobile_adapter._env_enablement())

    async def test_validate_config(self):
        self.assertTrue(mobile_adapter.validate_config(self.config))
        self.assertFalse(mobile_adapter.validate_config(PlatformConfig(enabled=True, extra={})))


if __name__ == "__main__":
    unittest.main()


class TestReconnect(BaseWS):
    """Переподключение того же устройства не должно «глушить» новые ответы.

    Приложение переподключается routinely (уход в фон, смена сети). Сервер закрывает
    прежнее соединение, но обработчик прежнего соединения завершается ПОЗЖЕ регистрации
    нового и снимает запись по chat_id — после чего исходящие ответы падают с
    device_offline, хотя телефон на связи (и агент уже ответил).
    """

    async def test_reply_reaches_device_after_reconnect(self):
        await self.adapter.connect()

        first = await websockets.connect(self.url())
        ready = await self.hello(first)
        chat_id = ready["session"]

        second = await websockets.connect(self.url())
        await self.hello(second)  # то же устройство: сервер закрывает first

        # Ждём, пока обработчик первого соединения завершится и снимет регистрацию.
        for _ in range(60):
            try:
                await asyncio.wait_for(first.recv(), timeout=0.05)
            except websockets.exceptions.ConnectionClosed:
                break
            except asyncio.TimeoutError:
                continue
        await asyncio.sleep(0.2)

        result = await self.adapter.send(chat_id, "ответ после переподключения")
        self.assertTrue(result.success, result.error)

        frame = await self.recv_frame(second, proto.S_MESSAGE)
        self.assertEqual(frame["text"], "ответ после переподключения")

        await second.close()
        with contextlib.suppress(Exception):
            await first.close()


class TestOutbox(BaseWS):
    """Ответ, пришедший пока телефон не на связи, не теряется.

    Симптом из жизни: человек наговорил заметку, агент ответил, а приложение так и
    показывает «записывает…» — соединение в этот момент оборвалось, и ответ ушёл в
    никуда. Теперь он ждёт переподключения.
    """

    async def test_send_while_offline_is_delivered_after_reconnect(self):
        await self.adapter.connect()

        # Отправляем ответ, когда телефон ещё ни разу не подключался.
        result = await self.adapter.send("mobile:dev-1", "ответ, пока телефон офлайн")
        self.assertTrue(result.success, result.error)

        async with websockets.connect(self.url()) as websocket:
            ready = await self.hello(websocket)
            self.assertEqual(ready["session"], "mobile:dev-1")
            frame = await self.recv_frame(websocket, proto.S_MESSAGE)
            self.assertEqual(frame["text"], "ответ, пока телефон офлайн")

    async def test_expired_outbox_is_dropped(self):
        await self.adapter.connect()
        await self.adapter.send("mobile:dev-2", "старый ответ")
        # Сдвигаем время очереди в прошлое больше, чем на срок жизни.
        for entry in self.adapter._outbox["mobile:dev-2"].values():
            entry["at"] -= self.adapter.outbox_ttl + 10

        async with websockets.connect(self.url()) as websocket:
            await self.hello(websocket, device_id="dev-2")
            with self.assertRaises(asyncio.TimeoutError):
                await self.recv_frame(websocket, proto.S_MESSAGE, timeout=0.5)


class TestOutboxStreaming(BaseWS):
    """Стриминг при офлайне: человек получает один пузырь с готовым текстом."""

    async def test_offline_edit_replaces_queued_message(self):
        await self.adapter.connect()
        first = await self.adapter.send("mobile:dev-3", "Звонок ма")
        self.assertTrue(first.success)

        edited = await self.adapter.edit_message("mobile:dev-3", first.message_id or "", "Звонок маме в четверг", finalize=True)
        self.assertTrue(edited.success, edited.error)

        async with websockets.connect(self.url()) as websocket:
            await self.hello(websocket, device_id="dev-3")
            frame = await self.recv_frame(websocket, proto.S_MESSAGE)
            self.assertEqual(frame["text"], "Звонок маме в четверг")
            # Второго пузыря быть не должно: правка заменила очередь, а не добавила запись.
            with self.assertRaises(asyncio.TimeoutError):
                await self.recv_frame(websocket, proto.S_MESSAGE, timeout=0.6)
