import json
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone, timedelta
from config import BASE_DIR

STATE_FILE = BASE_DIR / "bot_state.json"
DEFAULT_TEMPLATE_COUNT = 3
MSK_TZ = timezone(timedelta(hours=3))


def _normalize_templates(
    raw_templates: object, fallback_messages: list[str] | None = None
) -> list[list[str]]:
    templates: list[list[str]] = []
    if isinstance(raw_templates, list):
        for item in raw_templates:
            if isinstance(item, list):
                templates.append([str(x).strip() for x in item if str(x).strip()])
            elif isinstance(item, str) and item.strip():
                templates.append([item.strip()])

    while len(templates) < DEFAULT_TEMPLATE_COUNT:
        templates.append([])

    if not any(templates) and fallback_messages:
        clean_fb = [str(x).strip() for x in fallback_messages if str(x).strip()]
        if clean_fb:
            templates[0] = clean_fb

    return templates


def _parse_hhmm(value: str) -> int | None:
    """Преобразует 'HH:MM' в количество минут от полуночи (0..1439)."""
    raw = (value or "").strip()
    parts = raw.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    h, m = int(parts[0]), int(parts[1])
    if 0 <= h <= 23 and 0 <= m <= 59:
        return h * 60 + m
    return None


@dataclass
class AccountProfile:
    name: str = "default"
    usernames: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    templates: list[list[str]] = field(
        default_factory=lambda: [[] for _ in range(DEFAULT_TEMPLATE_COUNT)]
    )
    active_template_index: int = 0
    channel_post_link: str = ""
    proxy: str = ""
    proxy_expires_at: str = ""          # формат YYYY-MM-DD
    proxy_warned_date: str = ""         # дата последнего уведомления об окончании
    daily_limit: int = 0                # 0 = без лимита
    daily_sent_count: int = 0
    daily_sent_date: str = ""           # формат YYYY-MM-DD
    active_hours_start: str = ""        # формат HH:MM по МСК (пусто = 24/7)
    active_hours_end: str = ""          # формат HH:MM по МСК (пусто = 24/7)
    msg_delay_min: int = 3
    msg_delay_max: int = 7
    user_delay_min: int = 120
    user_delay_max: int = 150
    current_index: int = 0
    is_running: bool = False
    is_paused: bool = False
    sent_count: int = 0
    skipped_count: int = 0
    last_error: str = ""

    def sync_templates(self) -> None:
        self.templates = _normalize_templates(self.templates, self.messages)
        if self.active_template_index < 0 or self.active_template_index >= len(self.templates):
            self.active_template_index = 0
        self.messages = list(self.templates[self.active_template_index])

    def set_template(self, slot_index: int, lines: list[str]) -> None:
        self.sync_templates()
        while len(self.templates) <= slot_index:
            self.templates.append([])
        self.templates[slot_index] = [line.strip() for line in lines if line.strip()]
        self.active_template_index = slot_index
        self.messages = list(self.templates[slot_index])

    def non_empty_templates(self) -> list[list[str]]:
        self.sync_templates()
        return [tpl for tpl in self.templates if any(line.strip() for line in tpl)]

    def sync_daily_counter(self) -> None:
        today = date.today().isoformat()
        if self.daily_sent_date != today:
            self.daily_sent_date = today
            self.daily_sent_count = 0

    def daily_limit_label(self) -> str:
        self.sync_daily_counter()
        if self.daily_limit <= 0:
            return f"{self.daily_sent_count} / без лимита"
        return f"{self.daily_sent_count} / {self.daily_limit}"

    def active_hours_label(self) -> str:
        if self.active_hours_start and self.active_hours_end:
            return f"{self.active_hours_start}–{self.active_hours_end} МСК"
        return "24/7 (без ограничений)"

    def is_within_active_hours(self) -> bool:
        """Проверяет, попадает ли текущее московское время в окно отправки."""
        start_min = _parse_hhmm(self.active_hours_start)
        end_min = _parse_hhmm(self.active_hours_end)
        if start_min is None or end_min is None or start_min == end_min:
            return True
        now_msk = datetime.now(MSK_TZ)
        cur_min = now_msk.hour * 60 + now_msk.minute
        if start_min < end_min:
            return start_min <= cur_min < end_min
        # Окно с переходом через полночь (например, 22:00–06:00)
        return cur_min >= start_min or cur_min < end_min

    def proxy_days_left(self) -> int | None:
        raw = (self.proxy_expires_at or "").strip()
        if not raw:
            return None
        try:
            exp = date.fromisoformat(raw)
            return (exp - date.today()).days
        except ValueError:
            return None

    def proxy_label(self) -> str:
        """Возвращает короткий вид прокси без пароля и остаток дней."""
        raw = (self.proxy or "").strip()
        if not raw:
            return "не задан (напрямую)"
        if raw.lower().startswith(("socks5://", "socks5h://")):
            host_part = raw.split("@")[-1]
            base = f"SOCKS5 {host_part}"
        else:
            parts = raw.split(":")
            base = f"SOCKS5 {parts[0]}:{parts[1]}" if len(parts) >= 2 else "задан"

        days = self.proxy_days_left()
        if days is None:
            return base
        if days < 0:
            return f"{base} (истёк {-days} дн. назад)"
        if days == 0:
            return f"{base} (истекает сегодня)"
        return f"{base} (осталось {days} дн., до {self.proxy_expires_at})"

    def reset_queue_if_completed(self) -> bool:
        """Сбрасывает очередь юзеров, если рассылка уже дошла до конца. Настройки не трогает."""
        if self.usernames and self.current_index >= len(self.usernames) and not self.is_running:
            self.usernames = []
            self.current_index = 0
            self.sent_count = 0
            self.skipped_count = 0
            self.is_paused = False
            return True
        return False


@dataclass
class BotState:
    active_profile: str = "default"
    profiles: dict[str, AccountProfile] = field(default_factory=dict)

    def get_active(self) -> AccountProfile:
        if self.active_profile not in self.profiles:
            if self.profiles:
                self.active_profile = next(iter(self.profiles))
            else:
                self.profiles["default"] = AccountProfile(name="default")
                self.active_profile = "default"
        prof = self.profiles[self.active_profile]
        prof.sync_templates()
        prof.sync_daily_counter()
        return prof

    def ensure_profile(self, name: str) -> AccountProfile:
        clean = name.strip()
        if clean not in self.profiles:
            self.profiles[clean] = AccountProfile(name=clean)
        self.profiles[clean].sync_templates()
        self.profiles[clean].sync_daily_counter()
        return self.profiles[clean]

    def rename_profile(self, old_name: str, new_name: str) -> bool:
        old_clean = old_name.strip()
        new_clean = new_name.strip()
        if old_clean not in self.profiles or not new_clean:
            return False
        if old_clean == new_clean:
            return True
        if new_clean in self.profiles:
            return False

        profile = self.profiles.pop(old_clean)
        profile.name = new_clean
        profile.sync_templates()
        self.profiles[new_clean] = profile
        if self.active_profile == old_clean:
            self.active_profile = new_clean
        return True

    def delete_profile(self, name: str) -> bool:
        if name not in self.profiles:
            return False
        del self.profiles[name]
        if self.active_profile == name:
            self.active_profile = next(iter(self.profiles), "default")
            if self.active_profile not in self.profiles:
                self.profiles["default"] = AccountProfile(name="default")
        return True

    def save(self) -> None:
        for prof in self.profiles.values():
            prof.sync_templates()
            prof.sync_daily_counter()
        STATE_FILE.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load(cls) -> "BotState":
        if not STATE_FILE.exists():
            st = cls()
            st.profiles["default"] = AccountProfile(name="default")
            return st
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            st = cls()
            st.profiles["default"] = AccountProfile(name="default")
            return st

        if "profiles" not in data:
            prof = AccountProfile(
                name="default",
                **{
                    k: v
                    for k, v in data.items()
                    if k in AccountProfile.__dataclass_fields__ and k != "name"
                },
            )
            prof.is_running = False
            prof.is_paused = False
            prof.sync_templates()
            prof.sync_daily_counter()
            st = cls(active_profile="default", profiles={"default": prof})
            st.save()
            return st

        profiles: dict[str, AccountProfile] = {}
        for pname, pdata in data.get("profiles", {}).items():
            if isinstance(pdata, dict):
                prof = AccountProfile(
                    **{k: v for k, v in pdata.items() if k in AccountProfile.__dataclass_fields__}
                )
                prof.is_running = False
                prof.is_paused = False
                prof.sync_templates()
                prof.sync_daily_counter()
                profiles[pname] = prof
        active = data.get("active_profile", "default")
        st = cls(active_profile=active, profiles=profiles)
        st.get_active()
        return st