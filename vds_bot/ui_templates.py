#!/usr/bin/env python3
"""UI layout templates and text formatters for Telegram Bot."""

import html
import logging
import math
import re

from .antigravity_ui import (
    antigravity_account_text as _ag_account_text,
)
from .antigravity_ui import (
    antigravity_card_text as _ag_card_text,
)
from .antigravity_ui import (
    antigravity_settings_text as _ag_settings_text,
)
from .ui_icons import DEFAULT_PLAYER_ICONS, ICONS
from .ui_markups import UiMarkupsMixin

LOG = logging.getLogger("pc-control-bot.ui_templates")


def _safe_finite_float(val, default=0.0):
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _safe_emoji_attr(val):
    return html.escape(str(val), quote=True)


def _format_model_family_label(model_id, entry):
    """Derive readable family label from model display_name or model slug."""
    raw_name = entry.get("name")
    if raw_name:
        cleaned = re.sub(
            r"\s*\((?:XHigh|High|Medium|Low|Extra Low|Thinking|Tiered)\)\s*$",
            "",
            str(raw_name).strip(),
            flags=re.IGNORECASE,
        ).strip()
        return cleaned or str(model_id)

    slug = str(model_id).strip()
    stripped = re.sub(
        r"-(?:xhigh|high|medium|low|extra-low|tiered|thinking)$",
        "",
        slug,
        flags=re.IGNORECASE,
    )
    if "-" in stripped:
        tokens = [
            tok.upper() if tok in ("ai", "gpt", "oss") else (tok if any(c.isdigit() for c in tok) else tok.capitalize())
            for tok in stripped.split("-")
            if tok
        ]
        if tokens:
            return " ".join(tokens)
    return slug


def _summarize_model_quotas(quotas, limit=4):
    """Group per-tier model entries into deduplicated family summaries without hardcoded names."""
    if not isinstance(quotas, dict) or not quotas:
        return []

    families = {}
    for model_id, entry in quotas.items():
        if not isinstance(entry, dict):
            continue
        family = _format_model_family_label(model_id, entry)
        raw_pct = entry.get("percentage")
        pct = 0 if raw_pct is None else raw_pct
        pct_num = _safe_finite_float(pct, 0.0)

        # Keep the original first-seen entry order for stable custom/synthetic tests,
        # while aggregating lowest percentage per family.
        if family not in families:
            lower_fam = f"{family} {model_id}".lower()
            is_secondary = any(tag in lower_fam for tag in ("lite", "image", "banana", "sonar", "agent"))
            version_nums = tuple(int(n) for n in re.findall(r"\d+", family)[:3])
            has_explicit_name = bool(entry.get("name"))
            families[family] = {
                "label": family,
                "pct": pct,
                "pct_num": pct_num,
                "is_secondary": is_secondary,
                "has_explicit_name": has_explicit_name,
                "version_nums": version_nums,
            }
        else:
            if pct_num < families[family]["pct_num"]:
                families[family]["pct"] = pct
                families[family]["pct_num"] = pct_num

    entries = list(families.values())
    if any(item["version_nums"] for item in entries) and len(entries) > limit:
        entries.sort(
            key=lambda item: (
                not item["is_secondary"],
                item["has_explicit_name"],
                item["version_nums"],
                item["label"],
            ),
            reverse=True,
        )
    return [(item["label"], item["pct"]) for item in entries[:limit]]


def _format_launch_mmss(sec):
    if sec is None:
        return "--:--"
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


def _resolve_launch_mode_and_status(
    stage: str,
    sess_clean: str,
    system_status: str,
    target_mode: str | None,
    target_detail: str | None,
    unlock_attempts: int,
) -> tuple[str, str, str]:
    if target_mode == "workspace":
        vpn_name = html.escape(str(target_detail or "INCY VPN"))
        mode_label = f"Разблок + Сетап ({vpn_name})"
        note_line = "\n<i>Запуск начнётся сразу после разблокировки.</i>\n"
    elif target_mode == "game":
        g_name = html.escape(str(target_detail or "Игра"))
        mode_label = f"Разблок + Игра ({g_name})"
        note_line = "\n<i>Запуск начнётся сразу после разблокировки.</i>\n"
    elif target_mode == "unlock":
        mode_label = "Только авторазблок"
        note_line = ""
    elif target_mode is None and stage == "POWERING_ON":
        mode_label = "Ожидание выбора режима"
        note_line = ""
    else:
        mode_label = "Без авторазблокировки"
        note_line = ""

    if sess_clean == "unlocked":
        status_desc = "Windows разблокирована"
    elif stage == "UNLOCK_FAILED":
        status_desc = "Сбой ввода пароля"
    elif stage == "UNLOCKING" and sess_clean in ("login_screen", "locked"):
        status_desc = f"Ввод пароля (попытка {max(1, unlock_attempts)}/2)..."
    elif system_status == "online":
        status_desc = "Windows в сети, ожидание экрана входа..."
    else:
        status_desc = "Загрузка ядра и служб Windows..."
    return mode_label, note_line, status_desc


def _build_launch_log_lines(
    stage: str,
    elapsed_seconds: int,
    sess_clean: str,
    system_status: str,
    target_mode: str | None,
    target_detail: str | None,
    win_online_elapsed: int | None,
    logon_ready_elapsed: int | None,
    unlocked_elapsed: int | None,
    tags: dict[str, str],
) -> list[str]:
    check_tag = tags["check"]
    spinner_tag = tags["spinner"]
    clock_tag = tags["clock"]
    lock_tag = tags["lock"]
    cross_tag = tags["cross"]
    log_lines = [f"{check_tag} 00:00 · Подача питания (ESP8266)"]

    if system_status == "online" or win_online_elapsed is not None:
        t_win = _format_launch_mmss(win_online_elapsed if win_online_elapsed is not None else elapsed_seconds)
        log_lines.append(f"{check_tag} {t_win} · Windows в сети (System Agent)")
    else:
        log_lines.append(f"{spinner_tag} {_format_launch_mmss(elapsed_seconds)} · Загрузка Windows (⏱ {elapsed_seconds}с)")

    if sess_clean in ("login_screen", "locked", "unlocked") or logon_ready_elapsed is not None:
        t_logon = _format_launch_mmss(logon_ready_elapsed if logon_ready_elapsed is not None else elapsed_seconds)
        log_lines.append(f"{check_tag} {t_logon} · Экран входа готов")
    elif system_status == "online":
        log_lines.append(f"{spinner_tag} {_format_launch_mmss(elapsed_seconds)} · Инициализация экрана входа...")
    else:
        log_lines.append(f"{clock_tag} --:-- · Экран входа Windows")

    if sess_clean == "unlocked" or unlocked_elapsed is not None:
        t_unl = _format_launch_mmss(unlocked_elapsed if unlocked_elapsed is not None else elapsed_seconds)
        log_lines.append(f"{check_tag} {t_unl} · Сессия разблокирована")
    elif stage == "UNLOCK_FAILED":
        log_lines.append(f"{cross_tag} {_format_launch_mmss(elapsed_seconds)} · Ошибка ввода пароля")
    elif stage == "UNLOCKING":
        if sess_clean in ("login_screen", "locked"):
            log_lines.append(f"{spinner_tag} {_format_launch_mmss(elapsed_seconds)} · Ввод пароля в Windows...")
        else:
            log_lines.append(f"{clock_tag} {_format_launch_mmss(elapsed_seconds)} · Авторазблок в очереди")
    elif target_mode is None:
        log_lines.append(f"{lock_tag} --:-- · Разблокировка (ожидание решения)")
    else:
        log_lines.append(f"{lock_tag} --:-- · Разблокировка пропущена")

    if target_mode == "workspace":
        safe_detail_ws = html.escape(str(target_detail or "INCY"))
        if sess_clean == "unlocked":
            log_lines.append(f"{spinner_tag} {_format_launch_mmss(elapsed_seconds)} · Запуск сетапа ({safe_detail_ws})...")
        else:
            log_lines.append(f"{tags['apps']} --:-- · Рабочий сетап ({safe_detail_ws})")
    elif target_mode == "game":
        safe_detail_game = html.escape(str(target_detail or "Игра"))
        if sess_clean == "unlocked":
            log_lines.append(f"{spinner_tag} {_format_launch_mmss(elapsed_seconds)} · Запуск игры ({safe_detail_game})...")
        else:
            log_lines.append(f"{tags['game']} --:-- · Игровой сетап ({safe_detail_game})")
    return log_lines


class UiTemplatesMixin(UiMarkupsMixin):
    def player_card_text(self, media_state):
        if not media_state or not media_state.get("active"):
            return "🎵 <b>Яндекс Музыка</b>\n\n<i>Сейчас ничего не играет или плеер закрыт.</i>"

        title = media_state.get("title") or "Неизвестный трек"
        artist = media_state.get("artist") or "Неизвестный исполнитель"
        pos = _safe_finite_float(media_state.get("position"), 0.0)
        dur = _safe_finite_float(media_state.get("duration"), 0.0)
        is_playing = media_state.get("is_playing", False)
        icons = dict(DEFAULT_PLAYER_ICONS)
        if media_state and media_state.get("ui_icons"):
            icons.update(media_state["ui_icons"])

        tag_note = icons.get("tag_note")
        tag_artist = icons.get("tag_artist")
        note_badge = f'<tg-emoji emoji-id="{_safe_emoji_attr(tag_note)}">🎵</tg-emoji> ' if tag_note else ""

        # Artist Avatar: Use artist circular avatar custom emoji if available, fallback to white headphone tag
        artist_avatar_id = media_state.get("artist_avatar_id") if media_state else None
        if artist_avatar_id:
            artist_badge = f'<tg-emoji emoji-id="{_safe_emoji_attr(artist_avatar_id)}">👤</tg-emoji> '
        elif tag_artist:
            artist_badge = f'<tg-emoji emoji-id="{_safe_emoji_attr(tag_artist)}">🎧</tg-emoji> '
        else:
            artist_badge = ""

        # Title and artist formatting (clamp plaintext so HTML tags never exceed Telegram 1024-char caption limit)
        raw_title = str(title).strip()
        raw_artist = str(artist).strip()
        if len(raw_title) > 180:
            raw_title = raw_title[:179] + "…"
        if len(raw_artist) > 140:
            raw_artist = raw_artist[:139] + "…"
        safe_title = html.escape(raw_title, quote=False)
        safe_artist = html.escape(raw_artist, quote=False)

        # 2. Format timeline & progress bar
        # Add +2s latency compensation when playing, and +1s to duration
        display_pos = max(0.0, (pos + 2.0) if is_playing else pos)
        display_dur = max(0.0, (dur + 1.0) if dur > 0 else 0.0)
        if display_dur > 0:
            display_pos = min(display_dur, display_pos)

        def format_time(seconds):
            total_sec = max(0, round(seconds))
            m = total_sec // 60
            s = total_sec % 60
            return f"{m:02d}:{s:02d}"

        pos_str = format_time(display_pos)
        dur_str = format_time(display_dur) if display_dur > 0 else "--:--"

        tag_dot = icons.get("tag_slider_dot") or ICONS.get("dot", "5330193051585391352")
        dot = f'<tg-emoji emoji-id="{_safe_emoji_attr(tag_dot)}">⚪</tg-emoji>'

        bar_len = 12
        if display_dur > 0:
            pct = min(1.0, max(0.0, display_pos / display_dur))
            filled = round(pct * (bar_len - 1))
            bar = "━" * filled + dot + "━" * (bar_len - 1 - filled)
        else:
            bar = "━" * (bar_len // 2) + dot + "━" * (bar_len // 2)

        # Vector play/pause status icon matching the minimalist button style
        btn_play = icons.get("btn_play") or ICONS.get("play", "5330015871299527534")
        btn_pause = icons.get("btn_pause") or ICONS.get("pause", "5330570905628222348")
        status_eid = (btn_play if is_playing else btn_pause) or icons.get("tag_status_play" if is_playing else "tag_status_pause")
        if status_eid:
            status_badge = f'<tg-emoji emoji-id="{_safe_emoji_attr(status_eid)}">{"▶️" if is_playing else "⏸"}</tg-emoji>'
        else:
            status_badge = "▶️" if is_playing else "⏸"

        text = (
            f'{note_badge}<b>{safe_title}</b>\n'
            f'{artist_badge}<i>{safe_artist}</i>\n\n'
            f'{bar}\n'
            f'{status_badge} <b>{pos_str}</b> / {dur_str}'
        )
        return text

    def player_card_caption(self, media_state):
        text = self.player_card_text(media_state)
        if len(text) <= 1024:
            return text
        # Trim raw title/artist progressively BEFORE HTML escaping/wrapping so tags never break.
        raw_title = str((media_state or {}).get("title") or "").strip()
        raw_artist = str((media_state or {}).get("artist") or "").strip()
        for t_limit, a_limit in ((60, 50), (36, 30), (20, 16), (8, 8)):
            trimmed_state = dict(media_state or {})
            trimmed_state["title"] = (raw_title[: t_limit - 1] + "…") if len(raw_title) > t_limit else raw_title
            trimmed_state["artist"] = (raw_artist[: a_limit - 1] + "…") if len(raw_artist) > a_limit else raw_artist
            text = self.player_card_text(trimmed_state)
            if len(text) <= 1024:
                return text
        trimmed_state = dict(media_state or {})
        trimmed_state["title"] = ""
        trimmed_state["artist"] = ""
        return self.player_card_text(trimmed_state)

    def activity_card_text(self, summary_data, date_str):
        safe_date = html.escape(str(date_str))
        if not summary_data:
            return f"📊 <b>Активность за {safe_date}</b>\n\n<i>Записей за этот день пока нет.</i>"
        lines = [f"📊 <b>Активность за {safe_date}</b>:\n"]
        for i, item in enumerate(summary_data[:12], 1):
            app = str(item.get("app_name", "unknown"))
            if len(app) > 80:
                app = app[:79] + "…"
            dur = max(0.0, _safe_finite_float(item.get("total_duration"), 0.0))
            eid = item.get("emoji_id")
            emoji_tag = f'<tg-emoji emoji-id="{_safe_emoji_attr(eid)}">🪟</tg-emoji> ' if eid else "📱 "
            m = int(dur) // 60
            h = m // 60
            rem_m = m % 60
            time_str = f"{h}ч {rem_m}м" if h > 0 else f"{rem_m}м"
            lines.append(f"{i}. {emoji_tag}<b>{html.escape(app)}</b> — {time_str}")
        while len(lines) > 2 and sum(len(ln) + 1 for ln in lines) > 4000:
            lines.pop()
        return "\n".join(lines)

    def console_card_text(self, target="desktop", shell="powershell", last_cmd=None, is_executing=False):
        shell_name = "PowerShell" if (shell or "").lower() == "powershell" else "CMD"
        target_name = "Desktop (User)" if (target or "").lower() == "desktop" else "SYSTEM (Admin)"

        status_act_id = ICONS.get("status_active") or ICONS.get("check")
        status_clock_id = ICONS.get("clock")

        if is_executing:
            status_icon = f'<tg-emoji emoji-id="{status_clock_id}">🕒</tg-emoji> Выполняется...' if status_clock_id else "⏳ Выполняется..."
        else:
            status_icon = f'<tg-emoji emoji-id="{status_act_id}">✔️</tg-emoji> Готова к вводу' if status_act_id else "🟢 Готова к вводу"

        term_id = ICONS.get("terminal")
        header_icon = f'<tg-emoji emoji-id="{term_id}">⌨️</tg-emoji> ' if term_id else "💻 "

        text = (
            f"{header_icon}<b>Консоль Windows</b>\n\n"
            f"• <b>Окружение:</b> <code>{target_name}</code>\n"
            f"• <b>Оболочка:</b> <code>{shell_name}</code>\n"
            f"• <b>Статус:</b> {status_icon}\n\n"
        )
        if is_executing and last_cmd:
            safe_cmd = html.escape(str(last_cmd))
            text += f"<i>Текущая команда:</i> <code>{safe_cmd}</code>\n\n"
        text += (
            "Отправьте команду обычным сообщением в чат.\n"
            "Быстрые команды:\n"
            "• <code>/cmd &lt;команда&gt;</code> — в CMD\n"
            "• <code>/ps &lt;команда&gt;</code> — в PowerShell\n"
            "• <code>/exit</code> — закрыть консоль"
        )
        return text

    def power_menu_text(self, pc_state, session=None, desktop_status=None, esp_status=None):
        power_id = ICONS.get("power")
        user_id = ICONS.get("user")
        green_pulse = ICONS.get("status_active") or "5345809221961167372"
        yellow_pulse = ICONS.get("status_warning") or ICONS.get("pulse_yellow") or "5359432244043754958"
        red_pulse = ICONS.get("status_inactive") or "5345825096160291312"

        power_tag = f'<tg-emoji emoji-id="{power_id}">⚡</tg-emoji> ' if power_id else ""
        user_tag = f'<tg-emoji emoji-id="{user_id}">👤</tg-emoji> ' if user_id else ""

        state_val = getattr(pc_state, "state", None)
        if hasattr(state_val, "value"):
            state_val = state_val.value
        state_val = str(state_val or "").upper()

        if state_val in ("READY", "VERIFIED", "ONLINE"):
            status_icon = f'<tg-emoji emoji-id="{green_pulse}">🟢</tg-emoji>'
        elif state_val in ("BOOTING", "STARTING", "CONNECTING", "DEGRADED", "LOCKED"):
            status_icon = f'<tg-emoji emoji-id="{yellow_pulse}">🟡</tg-emoji>'
        else:
            status_icon = f'<tg-emoji emoji-id="{red_pulse}">🔴</tg-emoji>'

        sess_str = str(session or "").lower().strip()
        if sess_str == "unlocked":
            sess_icon = f'<tg-emoji emoji-id="{green_pulse}">🟢</tg-emoji> '
            sess_ru = f"{sess_icon}Разблокирована"
        elif sess_str in ("locked", "login_screen"):
            sess_icon = f'<tg-emoji emoji-id="{yellow_pulse}">🟡</tg-emoji> '
            sess_ru = f"{sess_icon}Заблокирована"
        elif sess_str in ("unknown", "none", ""):
            sess_icon = f'<tg-emoji emoji-id="{red_pulse}">🔴</tg-emoji> '
            sess_ru = f"{sess_icon}Неизвестно"
        else:
            sess_icon = f'<tg-emoji emoji-id="{red_pulse}">🔴</tg-emoji> '
            sess_ru = f"{sess_icon}{html.escape(sess_str.capitalize())}"

        desk_str = str(desktop_status or "").lower().strip()
        if desk_str == "online":
            desk_icon = f'<tg-emoji emoji-id="{green_pulse}">🟢</tg-emoji> '
            desk_ru = f"{desk_icon}В сети"
        elif desk_str == "offline":
            desk_icon = f'<tg-emoji emoji-id="{red_pulse}">🔴</tg-emoji> '
            desk_ru = f"{desk_icon}Не в сети"
        else:
            desk_icon = f'<tg-emoji emoji-id="{red_pulse}">🔴</tg-emoji> '
            desk_ru = f"{desk_icon}Ожидание"

        esp_str = str(esp_status or "").lower().strip()
        if esp_str == "online":
            esp_icon = f'<tg-emoji emoji-id="{green_pulse}">🟢</tg-emoji> '
            esp_ru = f"{esp_icon}В сети"
        elif esp_str == "offline":
            esp_icon = f'<tg-emoji emoji-id="{yellow_pulse}">🟡</tg-emoji> '
            esp_ru = f"{esp_icon}Не в сети (отключена)"
        else:
            esp_icon = f'<tg-emoji emoji-id="{yellow_pulse}">🟡</tg-emoji> '
            esp_ru = f"{esp_icon}Недоступна"

        clean_label = str(getattr(pc_state, "label", "Готов к работе") or "Готов к работе")
        for e in ("🟢", "🟡", "🔴", "⚪", "⚪️"):
            clean_label = clean_label.replace(e, "").strip()
        safe_label = html.escape(clean_label)

        reason = getattr(pc_state, "reason", None)
        reason_line = f"\n\n<i>{html.escape(str(reason))}</i>" if reason else ""

        return (
            f"{power_tag}<b>ПК и экран</b>\n\n"
            f"{user_tag}<b>Состояние</b>\n"
            f" ├ Статус: {status_icon} {safe_label}\n"
            f" ├ Сессия: {sess_ru}\n"
            f" ├ Desktop-агент: {desk_ru}\n"
            f" └ Контроллер ESP: {esp_ru}"
            f"{reason_line}"
        )

    def apps_menu_text(self):
        apps_id = ICONS.get("apps") or ICONS.get("game")
        apps_tag = f'<tg-emoji emoji-id="{apps_id}">📱</tg-emoji> ' if apps_id else ""
        return f"{apps_tag}<b>Программы</b>\n\nЗапуск установленных приложений и рабочего сетапа:"

    def sound_menu_text(self, volume=None):
        sound_id = ICONS.get("sound")
        sound_tag = f'<tg-emoji emoji-id="{sound_id}">🔊</tg-emoji> ' if sound_id else ""
        if isinstance(volume, dict):
            pct = volume.get("percent")
            muted = bool(volume.get("muted", False))
            if pct is not None:
                mute_suffix = " (🔇 без звука)" if muted else ""
                vol_line = f" ├ Текущая громкость: {pct}%{mute_suffix}\n"
            elif muted:
                vol_line = " ├ Звук: 🔇 без звука\n"
            else:
                vol_line = ""
        elif volume is not None:
            vol_line = f" ├ Текущая громкость: {volume}%\n"
        else:
            vol_line = ""
        return (
            f"{sound_tag}<b>Управление звуком</b>\n\n"
            f"<b>Параметры аудио</b>\n"
            f"{vol_line}"
            f" └ Выберите действие:"
        )

    def history_menu_text(self, count=0):
        chart_id = ICONS.get("chart")
        chart_tag = f'<tg-emoji emoji-id="{chart_id}">📈</tg-emoji> ' if chart_id else ""
        return (
            f"{chart_tag}<b>Графики и телеметрия</b>\n\n"
            f"<b>История метрик</b>\n"
            f" ├ Точек в базе: {count}\n"
            f" └ Выберите период для графика нагрузки, RAM, диска и сети:"
        )

    def workspace_vpn_choice_text(self):
        net_id = ICONS.get("network") or ICONS.get("wifi")
        net_tag = f'<tg-emoji emoji-id="{net_id}">📡</tg-emoji> ' if net_id else ""
        return (
            f"{net_tag}<b>Рабочий сетап — Выбор VPN</b>\n\n"
            f"Выберите VPN-туннель для подключения:"
        )

    def launch_card_text(
        self,
        stage: str,
        elapsed_seconds: int = 0,
        session_status: str = "unknown",
        system_status: str = "offline",
        target_mode: str | None = None,
        target_detail: str | None = None,
        unlock_attempts: int = 0,
        win_online_elapsed: int | None = None,
        logon_ready_elapsed: int | None = None,
        unlocked_elapsed: int | None = None,
        is_delayed: bool = False,
    ) -> str:
        power_id = ICONS.get("power")
        pc_id = ICONS.get("pc")
        power_tag = f'<tg-emoji emoji-id="{power_id}">⚡</tg-emoji> ' if power_id else "⚡ "
        pc_tag = f'<tg-emoji emoji-id="{pc_id}">💻</tg-emoji> ' if pc_id else "💻 "
        tags = {
            "check": f'<tg-emoji emoji-id="{ICONS.get("check")}">✅</tg-emoji>' if ICONS.get("check") else "✅",
            "spinner": f'<tg-emoji emoji-id="{ICONS.get("spinner")}">⚪</tg-emoji>' if ICONS.get("spinner") else "🔄",
            "clock": f'<tg-emoji emoji-id="{ICONS.get("clock")}">🕒</tg-emoji>' if ICONS.get("clock") else "⏳",
            "lock": f'<tg-emoji emoji-id="{ICONS.get("lock")}">🔒</tg-emoji>' if ICONS.get("lock") else "🔒",
            "cross": f'<tg-emoji emoji-id="{ICONS.get("cross")}">❌</tg-emoji>' if ICONS.get("cross") else "❌",
            "apps": f'<tg-emoji emoji-id="{ICONS.get("apps")}">🗂️</tg-emoji>' if ICONS.get("apps") else "📱",
            "game": f'<tg-emoji emoji-id="{ICONS.get("game")}">🎮</tg-emoji>' if ICONS.get("game") else "🎮",
        }

        elapsed_seconds = max(0, int(elapsed_seconds or 0))
        sess_clean = str(session_status or "").lower()
        mode_label, note_line, status_desc = _resolve_launch_mode_and_status(
            stage, sess_clean, system_status, target_mode, target_detail, unlock_attempts
        )
        log_lines = _build_launch_log_lines(
            stage,
            elapsed_seconds,
            sess_clean,
            system_status,
            target_mode,
            target_detail,
            win_online_elapsed,
            logon_ready_elapsed,
            unlocked_elapsed,
            tags,
        )
        log_quote = "<blockquote>\n" + "\n".join(log_lines) + "\n</blockquote>"
        delay_warning = (
            "\n\n⚠️ <i>Загрузка занимает больше минуты. Если ПК завис, доступно аварийное выключение.</i>"
            if is_delayed or (elapsed_seconds >= 60 and system_status != "online")
            else ""
        )
        return (
            f"{power_tag}<b>Запуск компьютера</b>\n\n"
            f"{pc_tag}<b>Инициализация</b>\n"
            f" ├ Время старта: ⏱ {elapsed_seconds} сек\n"
            f" ├ Статус: <i>{status_desc}</i>\n"
            f" └ Режим: <i>{mode_label}</i>\n"
            f"{note_line}\n"
            f"{log_quote}"
            f"{delay_warning}"
        )

    def emergency_power_off_confirm_text(self) -> str:
        alert_tag = f'<tg-emoji emoji-id="{ICONS.get("alert")}">⚠️</tg-emoji> ' if ICONS.get("alert") else "⚠️ "
        return (
            f"{alert_tag}<b>Аварийное выключение ПК</b>\n\n"
            "Зажать кнопку питания на 5 секунд через ESP8266?\n\n"
            "<i>Это приведет к принудительному обесточиванию материнской платы (Hard Power Off).\n"
            "Используйте только если Windows зависла или не отвечает на команды.</i>"
        )

    def antigravity_card_text(self, data: dict, notice: str = "") -> str:
        return _ag_card_text(data, notice=notice)

    def antigravity_account_text(self, data: dict, account_ref: str, notice: str = "") -> str:
        return _ag_account_text(data, account_ref, notice=notice)

    def antigravity_settings_text(self, data: dict, notice: str = "") -> str:
        return _ag_settings_text(data, notice=notice)

