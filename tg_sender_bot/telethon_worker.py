import asyncio
import random
import re
from pathlib import Path
from typing import Callable, Awaitable
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PeerFloodError,
    SessionPasswordNeededError,
    UserPrivacyRestrictedError,
    UserIsBlockedError,
    UsernameNotOccupiedError,
    UsernameInvalidError,
    ChatWriteForbiddenError,
    InputUserDeactivatedError,
)
from config import API_ID, API_HASH, SESSIONS_DIR

try:
    import socks
    from socks import ProxyError as SocksProxyError
except ImportError:
    socks = None
    SocksProxyError = None

_SPINTAX_RE = re.compile(r"\{([^{}]+)\}")


def render_spintax(text: str) -> str:
    """Раскрывает конструкции вида {Привет|Здравствуйте|Добрый день}, включая вложенные."""
    result = text
    for _ in range(10):
        match = _SPINTAX_RE.search(result)
        if not match:
            break
        choices = [part for part in match.group(1).split("|")]
        result = result[: match.start()] + random.choice(choices) + result[match.end() :]
    return result


def parse_channel_post(link: str) -> tuple[str, int] | None:
    link = link.strip()
    m = re.match(r"^https?://t\.me/([A-Za-z0-9_]+)/(\d+)$", link)
    if m:
        return m.group(1), int(m.group(2))
    m2 = re.match(r"^@([A-Za-z0-9_]+)/(\d+)$", link)
    if m2:
        return m2.group(1), int(m2.group(2))
    return None


def parse_proxy_string(raw: str) -> tuple | None:
    raw = (raw or "").strip()
    if not raw or raw == "-":
        return None
    if socks is None:
        raise RuntimeError("Не установлена библиотека PySocks. Выполни: pip install PySocks")

    m_url = re.match(r"^socks5h?://(?:([^:@]+):([^@]+)@)?([^:/]+):(\d+)$", raw, re.IGNORECASE)
    if m_url:
        user, pwd, host, port = m_url.groups()
        if user and pwd:
            return (socks.SOCKS5, host, int(port), True, user, pwd)
        return (socks.SOCKS5, host, int(port), True)

    parts = raw.split(":")
    if len(parts) == 4:
        host, port_s, user, pwd = parts
        if not port_s.isdigit():
            raise ValueError("Порт прокси должен быть числом")
        return (socks.SOCKS5, host.strip(), int(port_s), True, user.strip(), pwd.strip())
    if len(parts) == 2:
        host, port_s = parts
        if not port_s.isdigit():
            raise ValueError("Порт прокси должен быть числом")
        return (socks.SOCKS5, host.strip(), int(port_s), True)

    raise ValueError("Неверный формат прокси. Используй: host:port:login:password")


def is_proxy_or_connection_error(exc: Exception) -> bool:
    if SocksProxyError is not None and isinstance(exc, SocksProxyError):
        return True
    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError)):
        return True
    err_name = type(exc).__name__.lower()
    err_text = str(exc).lower()
    markers = (
        "proxy",
        "socks",
        "connection",
        "timed out",
        "timeout",
        "unreachable",
        "authentication failed",
        "general proxy error",
        "ttl expired",
    )
    return any(m in err_name or m in err_text for m in markers)


def session_path_for(profile_name: str) -> str:
    if profile_name == "default":
        return str(SESSIONS_DIR / "user_account")
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", profile_name)
    return str(SESSIONS_DIR / f"acc_{safe}")


def is_paid_message_error(exc: Exception) -> bool:
    err_name = type(exc).__name__.lower()
    err_text = str(exc).lower()
    markers = (
        "payment_required",
        "paymentrequired",
        "allow_payment_required",
        "paid_messages",
        "stars_required",
        "send_as_peer_payment",
        "message_send_prohibited",
    )
    return any(m in err_name or m in err_text for m in markers)


class AccountWorker:
    def __init__(self, profile_name: str, proxy_str: str = "") -> None:
        self.profile_name = profile_name
        self.proxy_str = proxy_str
        self.session_path = session_path_for(profile_name)
        self.client: TelegramClient | None = None
        self._pending_phone: str | None = None
        self._pending_hash: str | None = None
        self._qr_login = None
        self._lock = asyncio.Lock()

    async def set_proxy(self, proxy_str: str) -> None:
        clean = (proxy_str or "").strip()
        if clean != self.proxy_str:
            self.proxy_str = clean
            await self.disconnect()

    async def ensure_connected(self) -> TelegramClient:
        if self.client is None:
            proxy_tuple = parse_proxy_string(self.proxy_str)
            kwargs = {"proxy": proxy_tuple} if proxy_tuple else {}
            self.client = TelegramClient(self.session_path, API_ID, API_HASH, **kwargs)
        if not self.client.is_connected():
            await asyncio.wait_for(self.client.connect(), timeout=20)
        return self.client

    async def is_authorized(self) -> bool:
        client = await self.ensure_connected()
        return await client.is_user_authorized()

    async def send_login_code(self, phone: str) -> None:
        client = await self.ensure_connected()
        clean_phone = re.sub(r"\s+", "", phone)
        sent = await client.send_code_request(clean_phone)
        self._pending_phone = clean_phone
        self._pending_hash = sent.phone_code_hash

    async def sign_in_code(self, code_spaced: str) -> str:
        client = await self.ensure_connected()
        code = code_spaced.replace(" ", "").strip()
        try:
            await client.sign_in(
                phone=self._pending_phone,
                code=code,
                phone_code_hash=self._pending_hash,
            )
            return "ok"
        except Exception as e:
            if "SessionPasswordNeeded" in type(e).__name__ or "2FA" in str(e):
                return "2fa_required"
            raise

    async def sign_in_2fa(self, password: str) -> None:
        client = await self.ensure_connected()
        await client.sign_in(password=password)

    async def start_qr_login(self) -> str:
        """Создаёт QR-сессию и возвращает tg://login?token=... ссылку."""
        client = await self.ensure_connected()
        self._qr_login = await client.qr_login()
        return self._qr_login.url

    async def wait_qr_login(self, timeout: float = 90.0) -> str:
        """Ждёт подтверждения в приложении. Возвращает 'ok' | '2fa_required' | 'expired'."""
        if self._qr_login is None:
            raise RuntimeError("QR-сессия не запущена")
        try:
            await self._qr_login.wait(timeout=timeout)
            return "ok"
        except SessionPasswordNeededError:
            return "2fa_required"
        except asyncio.TimeoutError:
            return "expired"
        finally:
            self._qr_login = None

    async def disconnect(self) -> None:
        self._qr_login = None
        if self.client is not None and self.client.is_connected():
            await self.client.disconnect()
        self.client = None

    async def check_spam_block(self) -> tuple[bool, str]:
        client = await self.ensure_connected()
        async with client.conversation("@SpamBot", timeout=20) as conv:
            await conv.send_message("/start")
            reply = await conv.get_response()
            text = reply.text or ""
            lower = text.lower()
            is_free = any(
                k in lower
                for k in [
                    "free of any limitations",
                    "no limitations",
                    "свободен от ограничений",
                ]
            )
            if is_free:
                return False, text
            if any(k in lower for k in ["ограничен", "limited", "restricted", "until", "до "]):
                return True, text
            return False, text

    async def _has_paid_dm(self, entity: object) -> int | None:
        stars = getattr(entity, "send_paid_messages_stars", None)
        if isinstance(stars, int) and stars > 0:
            return stars
        return None

    async def send_to_user(
        self,
        username: str,
        messages: list[str],
        channel_post_link: str,
        msg_delay_min: int,
        msg_delay_max: int,
        notify: Callable[[str], Awaitable[None]],
    ) -> tuple[str, str]:
        async with self._lock:
            try:
                client = await self.ensure_connected()
            except Exception as e:
                if is_proxy_or_connection_error(e):
                    return "proxy_error", f"Ошибка подключения к прокси/сети: {e}"
                raise

            clean_user = username.lstrip("@").strip()

            try:
                entity = await client.get_entity(clean_user)
            except (UsernameNotOccupiedError, UsernameInvalidError, ValueError) as e:
                return "skipped", f"@{clean_user}: не найден ({e})"
            except Exception as e:
                if is_proxy_or_connection_error(e):
                    return "proxy_error", f"Прокси перестал отвечать: {e}"
                return "skipped", f"@{clean_user}: ошибка получения ({type(e).__name__}: {e})"

            paid_stars = await self._has_paid_dm(entity)
            if paid_stars is not None:
                return "skipped", f"@{clean_user}: платные сообщения ({paid_stars} ⭐)"

            sent_any_text = False
            for idx, raw_text in enumerate(messages):
                if not raw_text.strip():
                    continue
                text = render_spintax(raw_text)
                attempt = 0
                while True:
                    try:
                        await client.send_message(entity, text)
                        sent_any_text = True
                        break
                    except (
                        UserPrivacyRestrictedError,
                        UserIsBlockedError,
                        ChatWriteForbiddenError,
                        InputUserDeactivatedError,
                    ) as e:
                        return "skipped", f"@{clean_user}: нельзя отправить ({type(e).__name__})"
                    except FloodWaitError as e:
                        wait_sec = e.seconds + 5
                        await notify(
                            f"[{self.profile_name}] ⏳ FloodWait {e.seconds} сек на @{clean_user}. Жду..."
                        )
                        await asyncio.sleep(wait_sec)
                    except PeerFloodError:
                        attempt += 1
                        await notify(
                            f"[{self.profile_name}] ⚠️ Похоже на спамблок при отправке @{clean_user}. "
                            f"Проверяю @SpamBot (попытка {attempt}/3)..."
                        )
                        blocked, spam_text = await self._retry_spambot()
                        if attempt >= 3:
                            return "spam_stop", spam_text
                        await asyncio.sleep(30 if blocked else 10)
                    except Exception as e:
                        if is_proxy_or_connection_error(e):
                            return "proxy_error", f"Сбой прокси при отправке @{clean_user}: {e}"
                        if is_paid_message_error(e):
                            return "skipped", f"@{clean_user}: платные сообщения (звёзды)"
                        msg_err = str(e).lower()
                        if "spam" in msg_err or "flood" in msg_err or "peer_flood" in msg_err:
                            attempt += 1
                            await notify(
                                f"[{self.profile_name}] ⚠️ Ошибка спама на @{clean_user}: {e}. "
                                f"Проверяю @SpamBot ({attempt}/3)..."
                            )
                            blocked, spam_text = await self._retry_spambot()
                            if blocked and attempt >= 3:
                                return "spam_stop", spam_text
                            await asyncio.sleep(20)
                        else:
                            return "skipped", f"@{clean_user}: ошибка {type(e).__name__} ({e})"

                if idx < len(messages) - 1:
                    await asyncio.sleep(random.uniform(msg_delay_min, msg_delay_max))

            if channel_post_link.strip():
                if sent_any_text:
                    await asyncio.sleep(random.uniform(msg_delay_min, msg_delay_max))

                parsed = parse_channel_post(channel_post_link)
                if not parsed:
                    await notify(
                        f"[{self.profile_name}] ⚠️ Неверная ссылка на пост канала: {channel_post_link}"
                    )
                else:
                    ch_username, msg_id = parsed
                    try:
                        await client.forward_messages(
                            entity, messages=msg_id, from_peer=ch_username
                        )
                    except Exception as e:
                        if is_proxy_or_connection_error(e):
                            return "proxy_error", f"Сбой прокси при пересылке @{clean_user}: {e}"
                        if is_paid_message_error(e):
                            await notify(
                                f"[{self.profile_name}] ⏭ @{clean_user}: пересылка недоступна (платные сообщения ⭐)"
                            )
                        else:
                            await notify(
                                f"[{self.profile_name}] ⚠️ Не удалось переслать пост @{clean_user}: {e}"
                            )

            return "sent", f"@{clean_user}: успешно"

    async def _retry_spambot(self) -> tuple[bool, str]:
        last_text = ""
        for i in range(3):
            try:
                blocked, text = await self.check_spam_block()
                last_text = text
                if not blocked:
                    return False, text
            except Exception as e:
                last_text = str(e)
            await asyncio.sleep(5 * (i + 1))
        return True, last_text


class WorkerManager:
    def __init__(self) -> None:
        self._workers: dict[str, AccountWorker] = {}

    def get(self, profile_name: str, proxy_str: str = "") -> AccountWorker:
        if profile_name not in self._workers:
            self._workers[profile_name] = AccountWorker(profile_name, proxy_str=proxy_str)
        return self._workers[profile_name]

    async def sync_proxy(self, profile_name: str, proxy_str: str) -> AccountWorker:
        w = self.get(profile_name, proxy_str=proxy_str)
        await w.set_proxy(proxy_str)
        return w

    async def remove(self, profile_name: str) -> None:
        w = self._workers.pop(profile_name, None)
        if w is not None:
            await w.disconnect()

    async def disconnect_all(self) -> None:
        names = list(self._workers.keys())
        for name in names:
            w = self._workers.pop(name, None)
            if w is not None:
                try:
                    await w.disconnect()
                except Exception:
                    pass

    async def rename(self, old_name: str, new_name: str) -> None:
        await self.remove(old_name)
        await self.remove(new_name)

        old_base = Path(session_path_for(old_name))
        new_base = Path(session_path_for(new_name))

        suffixes = ["", "-journal", "-shm", "-wal"]
        for suffix in suffixes:
            src = Path(f"{old_base}.session{suffix}")
            dst = Path(f"{new_base}.session{suffix}")
            if src.exists():
                src.replace(dst)