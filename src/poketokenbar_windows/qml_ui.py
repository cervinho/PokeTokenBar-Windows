from __future__ import annotations

import os
from bisect import bisect_right
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QDate, QEvent, Property, QObject, QRect, QSettings, Qt, QTimer, QUrl, Signal, Slot, QLocale
from PySide6.QtGui import QCloseEvent, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QMainWindow

from .floating_pet import PET_ALERTS_KEY, PET_ENABLED_KEY, PET_SIZE_KEY
from .formatting import (
    DEFAULT_FORECAST_ENABLED,
    DEFAULT_LIMIT_DISPLAY_MODE,
    FORECAST_ENABLED_KEY,
    LIMIT_DISPLAY_MODE_KEY,
    LIMIT_TIME_MODE_KEY,
    DEFAULT_LIMIT_TIME_MODE,
    compact_tokens,
    compact_tokens_is_exact,
    display_saved_date,
    format_limit_countdown,
    format_limit_datetime,
    limit_display_percent,
    limit_forecast,
    limit_forecast_unavailable_reason,
    limit_reset_expiry,
    limit_reset_urgency,
    normalize_limit_display_mode,
    normalize_limit_time_mode,
    ordered_limit_windows,
)
from .notifications import (
    BANKED_RESET_NOTIFICATIONS_KEY,
    DEFAULT_BANKED_RESET_NOTIFICATIONS,
    DEFAULT_LIMIT_RESET_NOTIFICATIONS,
    LIMIT_RESET_NOTIFICATIONS_KEY,
    COMPANION_NOTIFICATIONS_KEY,
    CRITICAL_THRESHOLD_KEY,
    DEFAULT_COMPANION_NOTIFICATIONS,
    DEFAULT_CRITICAL_THRESHOLD,
    DEFAULT_LIMIT_NOTIFICATIONS,
    DEFAULT_WARNING_THRESHOLD,
    LIMIT_NOTIFICATIONS_KEY,
    WARNING_THRESHOLD_KEY,
    normalize_critical_threshold,
    normalize_warning_threshold,
)
from .localization import (
    LANGUAGE_OPTIONS,
    localized_nature,
    normalize_language,
    text as translated_text,
    ui_strings,
)
from .pet_logic import PET_DEFAULT_SIZE, normalize_pet_size, settings_bool
from .pokemon import (
    EGG_HATCH_THRESHOLD,
    MINT_PRICE,
    RARE_CANDY_XP,
    RARE_CANDY_PRICE,
    SHINY_CHARM_PRICE,
    PokeAPIClient,
    egg_price,
)
from .state import GameState, companion_progress_percent, owned_representative_options, plan_rare_candy_use, recent_bag_activity
from .usage import PROVIDER_LABELS, scan_month_history
from .updates import UpdateState
from .update_install import install_supported
from .version import build_identity
from .windows import APP_NAME, autostart_enabled, is_isolated_profile, set_autostart


_WINDOWS_SNAP_STYLE = 0x00040000 | 0x00010000  # WS_THICKFRAME | WS_MAXIMIZEBOX
_ITEM_ICONS = {"rare_candy": "🍬", "mint": "🌿", "shiny_charm": "✨"}


def _enable_windows_snap(hwnd: int) -> bool:
    """Restore the native sizing style required by Windows edge snapping."""
    if os.name != "nt":
        return True

    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    get_style = user32.GetWindowLongPtrW
    get_style.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_style.restype = ctypes.c_ssize_t
    set_style = user32.SetWindowLongPtrW
    set_style.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    set_style.restype = ctypes.c_ssize_t
    set_position = user32.SetWindowPos
    set_position.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    set_position.restype = ctypes.c_bool

    handle = ctypes.c_void_p(hwnd)
    current = int(get_style(handle, -16))
    desired = current | _WINDOWS_SNAP_STYLE
    if desired != current:
        ctypes.set_last_error(0)
        previous = int(set_style(handle, -16, desired))
        if previous == 0 and ctypes.get_last_error() != 0:
            return False
        # Recalculate the non-client area without moving or activating the window.
        set_position(handle, None, 0, 0, 0, 0, 0x0037)
    return (int(get_style(handle, -16)) & _WINDOWS_SNAP_STYLE) == _WINDOWS_SNAP_STYLE


def _file_url(path: Path | None) -> str:
    if path is None:
        return ""
    return QUrl.fromLocalFile(str(path.resolve())).toString()


class _TextProxy(QObject):
    def __init__(self, setter, parent: QObject | None = None):
        super().__init__(parent)
        self._setter = setter

    def setText(self, value: str) -> None:
        self._setter(str(value))


class _ButtonProxy(QObject):
    clicked = Signal()

    def __init__(self, enabled_setter=None, parent: QObject | None = None):
        super().__init__(parent)
        self._enabled_setter = enabled_setter

    def setEnabled(self, value: bool) -> None:
        if self._enabled_setter is not None:
            self._enabled_setter(bool(value))


class QmlViewModel(QObject):
    shareRequested = Signal(str, int)

    @Slot(str, int)
    def share(self, kind: str, index: int) -> None:
        self.shareRequested.emit(kind, index)

    dataChanged = Signal()
    updateChanged = Signal()
    revealChanged = Signal()

    refreshRequested = Signal()
    petVisibilityChanged = Signal(bool)
    petSizeChanged = Signal(int)
    preferencesChanged = Signal()
    representativeChanged = Signal(object)
    languageChanged = Signal(str)
    exportRequested = Signal()
    importRequested = Signal()
    useItemRequested = Signal(str)
    useRareCandyRequested = Signal(int)
    buyItemRequested = Signal(str)
    buyEggRequested = Signal(object)
    windowMinimizeRequested = Signal()
    windowToggleMaximizeRequested = Signal()
    windowCloseRequested = Signal()
    windowMoveRequested = Signal()
    windowResizeRequested = Signal(int)
    monthHistoryRequested = Signal()
    checkUpdatesRequested = Signal()
    openReleaseRequested = Signal()
    installUpdateRequested = Signal()

    def __init__(self, state: GameState, settings: QSettings, api: PokeAPIClient):
        super().__init__()
        self.state = state
        self.settings = settings
        self.api = api
        self._dex_page = 0
        self._dex_page_starts = [0]
        self._dex_filtered_rows: list[dict[str, Any]] = []
        self._dex_columns = 3
        self._dex_grid_height = 400
        self._current_month = ""
        self._selected_month = ""
        self._month_history: dict[str, tuple[list[int], list[float]]] | None = None
        self._pending_previous = False
        self.share_dex = []
        self._snapshot = None
        self._dex_filter = "all"
        self._dex_shiny_only = False
        self._dex_shiny_by_species: dict[int, bool] = {}
        language = normalize_language(state.language)
        identity = build_identity()
        self._values: dict[str, Any] = {
            "loading": True,
            "refreshEnabled": False,
            "statusText": translated_text(language, "loading"),
            "dataStatus": "loading",
            "versionShort": f"v{identity.version}" + ("" if identity.release else "-dev"),
            "buildVersion": identity.label,
            "updateStatus": "idle",
            "latestVersion": "",
            "latestReleaseUrl": "",
            "canInstallUpdate": False,
            "updateProgress": 0,
            "updateDetail": "",
            "updateFixture": False,
            "feedbackText": "",
            "toastText": "",
            "toastShiny": False,
            "revealActive": False,
            "companionName": translated_text(language, "pokemon_egg"),
            "companionSubtitle": translated_text(language, "waiting_to_hatch", tier=""),
            "companionProgress": 0,
            "companionProgressText": f"0 / {compact_tokens(EGG_HATCH_THRESHOLD)}",
            "companionLevelText": "Lv. 0",
            "companionEvolutionText": translated_text(language, "hatch_hint"),
            "spriteUrl": "",
            "todayTokens": "—",
            "todayTokensExact": "",
            "todayCost": "—",
            "weekTokens": "—",
            "weekTokensExact": "",
            "weekCost": "—",
            "wallet": "",
            "walletExact": "",
            "providers": [],
            "monthTrend": [],
            "trendMonthLabel": "",
            "trendMonthTokens": "—",
            "trendMonthTokensExact": "",
            "trendMonthCost": "—",
            "trendCaption": "",
            "trendPeak": "",
            "trendCanPrevious": False,
            "trendCanNext": False,
            "trendLoading": False,
            "growthBoost": False,
            "limits": [],
            "collection": [],
            "dexEntries": [],
            "dexBrowseEntries": [],
            "dexFilters": [],
            "dexSummary": "0 especies",
            "dexPage": 1,
            "dexPageCount": 1,
            "dexFilter": "all",
            "dexShinyOnly": False,
            "dexShinyCount": 0,
            "catches": [],
            "bagActivity": [],
            "shopItems": [],
            "rareCandyCount": 0,
            "rareCandyXp": compact_tokens(RARE_CANDY_XP),
            "mintCount": 0,
            "shinyCharmActive": False,
            "hasActiveCompanion": state.mon is not None,
            "activeCompanionShiny": bool(state.mon and state.mon.is_shiny),
            "representativeFollowsCurrent": state.representative_species_id is None,
            "refreshMinutes": int(settings.value("refresh_minutes", 5)),
            "petEnabled": settings_bool(settings.value(PET_ENABLED_KEY, False), False),
            "petSize": normalize_pet_size(
                settings.value(PET_SIZE_KEY, PET_DEFAULT_SIZE)
            ),
            "petAlerts": settings_bool(settings.value(PET_ALERTS_KEY, True), True),
            "trayShowTokens": settings.value("tray_show_tokens", True, type=bool),
            "trayShowCost": settings.value("tray_show_cost", False, type=bool),
            "trayShowLimit": settings.value("tray_show_limit", True, type=bool),
            "limitDisplayMode": normalize_limit_display_mode(
                settings.value(LIMIT_DISPLAY_MODE_KEY, DEFAULT_LIMIT_DISPLAY_MODE)
            ),
            "limitTimeMode": normalize_limit_time_mode(
                settings.value(LIMIT_TIME_MODE_KEY, DEFAULT_LIMIT_TIME_MODE)
            ),
            "forecastEnabled": settings_bool(
                settings.value(FORECAST_ENABLED_KEY, DEFAULT_FORECAST_ENABLED),
                DEFAULT_FORECAST_ENABLED,
            ),
            "limitNotifications": settings_bool(
                settings.value(LIMIT_NOTIFICATIONS_KEY, DEFAULT_LIMIT_NOTIFICATIONS),
                DEFAULT_LIMIT_NOTIFICATIONS,
            ),
            "limitResetNotifications": settings_bool(
                settings.value(
                    LIMIT_RESET_NOTIFICATIONS_KEY, DEFAULT_LIMIT_RESET_NOTIFICATIONS
                ),
                DEFAULT_LIMIT_RESET_NOTIFICATIONS,
            ),
            "bankedResetNotifications": settings_bool(
                settings.value(
                    BANKED_RESET_NOTIFICATIONS_KEY, DEFAULT_BANKED_RESET_NOTIFICATIONS
                ),
                DEFAULT_BANKED_RESET_NOTIFICATIONS,
            ),
            "companionNotifications": settings_bool(
                settings.value(
                    COMPANION_NOTIFICATIONS_KEY, DEFAULT_COMPANION_NOTIFICATIONS
                ),
                DEFAULT_COMPANION_NOTIFICATIONS,
            ),
            "warningThreshold": int(
                settings.value(WARNING_THRESHOLD_KEY, DEFAULT_WARNING_THRESHOLD)
            ),
            "criticalThreshold": int(
                settings.value(CRITICAL_THRESHOLD_KEY, DEFAULT_CRITICAL_THRESHOLD)
            ),
            "theme": str(settings.value("theme", "system")),
            "darkMode": False,
            "windowMaximized": False,
            "windowActive": False,
            "language": language,
            "strings": ui_strings(language),
            "languageOptions": list(LANGUAGE_OPTIONS),
            "autostart": autostart_enabled(),
        }
        self._refresh_dark_mode()
        self._render_state()

    windowActive = Property(bool, lambda self: self._values["windowActive"], notify=dataChanged)
    loading = Property(bool, lambda self: self._values["loading"], notify=dataChanged)
    refreshEnabled = Property(
        bool, lambda self: self._values["refreshEnabled"], notify=dataChanged
    )
    statusText = Property(
        str, lambda self: self._values["statusText"], notify=dataChanged
    )
    dataStatus = Property(str, lambda self: self._values["dataStatus"], notify=dataChanged)
    versionShort = Property(str, lambda self: self._values["versionShort"], notify=dataChanged)
    buildVersion = Property(str, lambda self: self._values["buildVersion"], notify=dataChanged)
    updateStatus = Property(str, lambda self: self._values["updateStatus"], notify=updateChanged)
    latestVersion = Property(str, lambda self: self._values["latestVersion"], notify=updateChanged)
    latestReleaseUrl = Property(str, lambda self: self._values["latestReleaseUrl"], notify=updateChanged)
    canInstallUpdate = Property(bool, lambda self: self._values["canInstallUpdate"], notify=updateChanged)
    updateProgress = Property(int, lambda self: self._values["updateProgress"], notify=updateChanged)
    updateDetail = Property(str, lambda self: self._values["updateDetail"], notify=updateChanged)
    updateFixture = Property(bool, lambda self: self._values["updateFixture"], notify=updateChanged)
    feedbackText = Property(
        str, lambda self: self._values["feedbackText"], notify=dataChanged
    )
    toastText = Property(
        str, lambda self: self._values["toastText"], notify=dataChanged
    )
    toastShiny = Property(
        bool, lambda self: self._values["toastShiny"], notify=dataChanged
    )
    revealActive = Property(
        bool, lambda self: self._values["revealActive"], notify=revealChanged
    )
    companionName = Property(
        str, lambda self: self._values["companionName"], notify=dataChanged
    )
    companionSubtitle = Property(
        str, lambda self: self._values["companionSubtitle"], notify=dataChanged
    )
    companionProgress = Property(
        int, lambda self: self._values["companionProgress"], notify=dataChanged
    )
    companionProgressText = Property(
        str, lambda self: self._values["companionProgressText"], notify=dataChanged
    )
    companionLevelText = Property(
        str, lambda self: self._values["companionLevelText"], notify=dataChanged
    )
    companionEvolutionText = Property(
        str, lambda self: self._values["companionEvolutionText"], notify=dataChanged
    )
    spriteUrl = Property(
        str, lambda self: self._values["spriteUrl"], notify=dataChanged
    )
    todayTokens = Property(
        str, lambda self: self._values["todayTokens"], notify=dataChanged
    )
    todayTokensExact = Property(str, lambda self: self._values["todayTokensExact"], notify=dataChanged)
    todayCost = Property(
        str, lambda self: self._values["todayCost"], notify=dataChanged
    )
    weekTokens = Property(
        str, lambda self: self._values["weekTokens"], notify=dataChanged
    )
    weekTokensExact = Property(str, lambda self: self._values["weekTokensExact"], notify=dataChanged)
    weekCost = Property(str, lambda self: self._values["weekCost"], notify=dataChanged)
    wallet = Property(str, lambda self: self._values["wallet"], notify=dataChanged)
    walletExact = Property(str, lambda self: self._values["walletExact"], notify=dataChanged)
    bagActivity = Property("QVariantList", lambda self: self._values["bagActivity"], notify=dataChanged)
    providers = Property(
        "QVariantList", lambda self: self._values["providers"], notify=dataChanged
    )
    limits = Property(
        "QVariantList", lambda self: self._values["limits"], notify=dataChanged
    )
    monthTrend = Property(
        "QVariantList", lambda self: self._values["monthTrend"], notify=dataChanged
    )
    trendMonthLabel = Property(str, lambda self: self._values["trendMonthLabel"], notify=dataChanged)
    trendMonthTokens = Property(str, lambda self: self._values["trendMonthTokens"], notify=dataChanged)
    trendMonthTokensExact = Property(str, lambda self: self._values["trendMonthTokensExact"], notify=dataChanged)
    trendMonthCost = Property(str, lambda self: self._values["trendMonthCost"], notify=dataChanged)
    trendCaption = Property(str, lambda self: self._values["trendCaption"], notify=dataChanged)
    trendPeak = Property(str, lambda self: self._values["trendPeak"], notify=dataChanged)
    trendCanPrevious = Property(bool, lambda self: self._values["trendCanPrevious"], notify=dataChanged)
    trendCanNext = Property(bool, lambda self: self._values["trendCanNext"], notify=dataChanged)
    trendLoading = Property(bool, lambda self: self._values["trendLoading"], notify=dataChanged)

    growthBoost = Property(
        bool, lambda self: self._values["growthBoost"], notify=dataChanged
    )
    collection = Property(
        "QVariantList", lambda self: self._values["collection"], notify=dataChanged
    )
    dexEntries = Property(
        "QVariantList", lambda self: self._values["dexEntries"], notify=dataChanged
    )
    dexBrowseEntries = Property(
        "QVariantList", lambda self: self._values["dexBrowseEntries"], notify=dataChanged
    )
    dexFilters = Property(
        "QVariantList", lambda self: self._values["dexFilters"], notify=dataChanged
    )
    dexSummary = Property(
        str, lambda self: self._values["dexSummary"], notify=dataChanged
    )
    dexPage = Property(int, lambda self: self._values["dexPage"], notify=dataChanged)
    dexPageCount = Property(
        int, lambda self: self._values["dexPageCount"], notify=dataChanged
    )
    dexFilter = Property(
        str, lambda self: self._values["dexFilter"], notify=dataChanged
    )
    dexShinyOnly = Property(
        bool, lambda self: self._values["dexShinyOnly"], notify=dataChanged
    )
    dexShinyCount = Property(
        int, lambda self: self._values["dexShinyCount"], notify=dataChanged
    )
    catches = Property(
        "QVariantList", lambda self: self._values["catches"], notify=dataChanged
    )
    shopItems = Property(
        "QVariantList", lambda self: self._values["shopItems"], notify=dataChanged
    )
    rareCandyCount = Property(
        int, lambda self: self._values["rareCandyCount"], notify=dataChanged
    )
    rareCandyXp = Property(
        str, lambda self: self._values["rareCandyXp"], notify=dataChanged
    )
    mintCount = Property(
        int, lambda self: self._values["mintCount"], notify=dataChanged
    )
    shinyCharmActive = Property(
        bool, lambda self: self._values["shinyCharmActive"], notify=dataChanged
    )
    hasActiveCompanion = Property(
        bool, lambda self: self._values["hasActiveCompanion"], notify=dataChanged
    )
    activeCompanionShiny = Property(
        bool, lambda self: self._values["activeCompanionShiny"], notify=dataChanged
    )
    representativeFollowsCurrent = Property(
        bool, lambda self: self._values["representativeFollowsCurrent"], notify=dataChanged
    )
    refreshMinutes = Property(
        int, lambda self: self._values["refreshMinutes"], notify=dataChanged
    )
    petEnabled = Property(
        bool, lambda self: self._values["petEnabled"], notify=dataChanged
    )
    petSize = Property(int, lambda self: self._values["petSize"], notify=dataChanged)
    petAlerts = Property(
        bool, lambda self: self._values["petAlerts"], notify=dataChanged
    )
    trayShowTokens = Property(
        bool, lambda self: self._values["trayShowTokens"], notify=dataChanged
    )
    trayShowCost = Property(
        bool, lambda self: self._values["trayShowCost"], notify=dataChanged
    )
    trayShowLimit = Property(
        bool, lambda self: self._values["trayShowLimit"], notify=dataChanged
    )
    limitDisplayMode = Property(
        str, lambda self: self._values["limitDisplayMode"], notify=dataChanged
    )
    limitTimeMode = Property(
        str, lambda self: self._values["limitTimeMode"], notify=dataChanged
    )
    forecastEnabled = Property(
        bool, lambda self: self._values["forecastEnabled"], notify=dataChanged
    )
    limitNotifications = Property(
        bool, lambda self: self._values["limitNotifications"], notify=dataChanged
    )
    limitResetNotifications = Property(
        bool, lambda self: self._values["limitResetNotifications"], notify=dataChanged
    )
    bankedResetNotifications = Property(
        bool, lambda self: self._values["bankedResetNotifications"], notify=dataChanged
    )
    companionNotifications = Property(
        bool, lambda self: self._values["companionNotifications"], notify=dataChanged
    )
    warningThreshold = Property(
        int, lambda self: self._values["warningThreshold"], notify=dataChanged
    )
    criticalThreshold = Property(
        int, lambda self: self._values["criticalThreshold"], notify=dataChanged
    )
    theme = Property(str, lambda self: self._values["theme"], notify=dataChanged)
    darkMode = Property(bool, lambda self: self._values["darkMode"], notify=dataChanged)
    windowMaximized = Property(
        bool, lambda self: self._values["windowMaximized"], notify=dataChanged
    )
    language = Property(str, lambda self: self._values["language"], notify=dataChanged)
    strings = Property(
        "QVariantMap", lambda self: self._values["strings"], notify=dataChanged
    )
    languageOptions = Property(
        "QVariantList", lambda self: self._values["languageOptions"], notify=dataChanged
    )
    autostart = Property(
        bool, lambda self: self._values["autostart"], notify=dataChanged
    )
    isolatedProfile = Property(bool, lambda self: is_isolated_profile(), constant=True)

    def _refresh_dark_mode(self) -> None:
        theme = str(self._values["theme"])
        system_dark = False
        try:
            system_dark = QGuiApplication.styleHints().colorScheme().name == "Dark"
        except (AttributeError, RuntimeError):
            pass
        self._values["darkMode"] = theme == "dark" or (
            theme == "system" and system_dark
        )

    def _set(self, key: str, value: Any) -> None:
        if self._values.get(key) == value:
            return
        self._values[key] = value
        self.dataChanged.emit()

    def _language(self) -> str:
        return normalize_language(self._values.get("language", self.state.language))

    def _tr(self, key: str, **values: Any) -> str:
        return translated_text(self._language(), key, **values)

    def _exact_tokens(self, count: int) -> str:
        number = f"{count:,}"
        return number if self._language() == "en" else number.replace(",", ".")

    def _usage_token_tooltip(self, count: int) -> str:
        return f"{self._exact_tokens(count)} {self._tr('tokens')}" if abs(count) >= 1_000 else ""

    def _precise_tokens(self, count: int) -> str:
        return compact_tokens(count) if compact_tokens_is_exact(count) else self._exact_tokens(count)

    def _event_text(
        self,
        label: str,
        value: Any,
        time_mode: str,
        now: Any = None,
        *,
        approximate: bool = False,
    ) -> str:
        if normalize_limit_time_mode(time_mode) == "datetime":
            return f"{label} {format_limit_datetime(value)}"
        connector = "in" if self._language() == "en" else "en"
        countdown = format_limit_countdown(value, now, approximate=approximate)
        return f"{label} {connector} {countdown}"

    def _render_state(self) -> None:
        state = self.state
        language = normalize_language(state.language)
        self._values["language"] = language
        self._values["strings"] = ui_strings(language)
        progress = companion_progress_percent(state)
        level_prefix = "Lv." if language == "en" else "Nv."
        if state.mon is None:
            name = self._tr("pokemon_egg")
            tier = (
                " · " + self._tr("egg_tier_guarantee", rarity=self._tr(state.egg_tier))
                if state.egg_tier else ""
            )
            subtitle = self._tr("waiting_to_hatch", tier=tier)
            evolution_text = self._tr("hatch_hint")
            value = state.egg_usage
            target = EGG_HATCH_THRESHOLD
            sprite_path = self.api.egg_sprite_path()
        else:
            mon = state.mon
            name = self.api.localized_name(mon.current_id, language)
            shiny = "✨ " if mon.is_shiny else ""
            rarity = self._tr(mon.rarity)
            nature = localized_nature(mon.nature, language)
            nature_label = (
                f"{self._tr('nature').capitalize()} {nature.lower()}"
                if language in {"gl", "es"}
                else f"{nature} {self._tr('nature')}"
            )
            subtitle = (
                f"{shiny}{rarity} · {nature_label} · "
                f"{self._tr('stage')} {mon.stage_index + 1}/{len(mon.path_ids)}"
            )
            value = mon.used_at_stage
            target = mon.stage_threshold
            if mon.stage_index + 1 < len(mon.path_ids):
                next_name = self.api.localized_name(
                    mon.path_ids[mon.stage_index + 1], language
                )
                evolution_text = self._tr("current_next", current=name, next=next_name)
            else:
                evolution_text = self._tr("current_final", current=name)
            sprite_path = self.api.sprite_path(mon.current_id, shiny=mon.is_shiny)

        self._values.update(
            companionName=name,
            growthBoost=bool(state.mon and state.mon.has_growth_boost),
            companionSubtitle=subtitle,
            companionProgress=progress,
            companionProgressText=f"{compact_tokens(value)} / {compact_tokens(target)}",
            companionLevelText=f"{level_prefix} {progress}",
            companionEvolutionText=evolution_text,
            spriteUrl=_file_url(sprite_path),
            wallet=compact_tokens(state.wallet),
            walletExact=(
                "" if compact_tokens_is_exact(state.wallet)
                else f"{self._exact_tokens(state.wallet)} {self._tr('tokens')}"
            ),
            rareCandyCount=int(state.inventory.get("rare_candy", 0)),
            mintCount=int(state.inventory.get("mint", 0)),
            shinyCharmActive=state.shiny_charm_active,
            hasActiveCompanion=state.mon is not None,
            activeCompanionShiny=bool(state.mon and state.mon.is_shiny),
            representativeFollowsCurrent=state.representative_species_id is None,
            language=language,
            strings=ui_strings(language),
        )
        self._values["collection"] = self._collection_rows()
        self._refresh_dex_rows()
        self._values["catches"] = self._catch_rows()
        self._render_bag_activity()
        self._values["shopItems"] = self._shop_rows()

    def _render_bag_activity(self) -> None:
        rows = []
        for event in reversed(recent_bag_activity(self.state.bag_activity)):
            gained = event.kind != "used"
            sign = "+" if gained else "−"
            item_key = "rare_candy_plural" if event.item == "rare_candy" and event.count > 1 else event.item
            date_label = display_saved_date(event.recorded_at, self._language(), include_time=True)
            details = [date_label]
            if event.provider:
                details.append(PROVIDER_LABELS.get(event.provider, event.provider))
            if event.window:
                details.append(self._limit_name(event.window))
            rows.append({
                "title": f"{sign}{self._exact_tokens(event.count)} {self._tr(item_key)}",
                "spent": f"−{self._precise_tokens(event.tokens)} {self._tr('tokens')}" if event.tokens else "",
                "detail": " · ".join(filter(None, details)),
                "icon": _ITEM_ICONS.get(event.item, "🥚"),
                "gained": gained,
            })
        self._values["bagActivity"] = rows

    @Slot()
    def refreshBagActivity(self) -> None:
        self._render_bag_activity()
        self.dataChanged.emit()

    def _limit_name(self, label: str) -> str:
        translation = {"5-hour": "limit_5_hour", "weekly": "limit_weekly"}.get(label.lower())
        return self._tr(translation) if translation else label

    def _collection_rows(self) -> list[dict[str, Any]]:
        selected_id = self.state.representative_species_id
        selected_shiny = self.state.representative_is_shiny
        rows: list[dict[str, Any]] = [
            {
                "speciesId": 0,
                "name": self._tr("follow_companion"),
                "display": self._tr("follow_companion"),
                "number": "AUTO",
                "shiny": False,
                "sprite": self._values.get("spriteUrl", ""),
                "selected": selected_id is None,
            }
        ]
        for subject in owned_representative_options(self.state):
            species_id = int(subject.species_id or 0)
            name = self.api.localized_name(species_id, self._language())
            number = f"#{species_id:03d}"
            shiny = bool(subject.is_shiny)
            rows.append(
                {
                    "speciesId": species_id,
                    "name": name,
                    "display": f"{'✨ ' if shiny else ''}{number} {name}",
                    "number": number,
                    "shiny": shiny,
                    "sprite": _file_url(
                        self.api.sprite_path(
                            species_id, shiny=subject.is_shiny, animated=False
                        )
                    ),
                    "selected": species_id == selected_id
                    and bool(subject.is_shiny) == bool(selected_shiny),
                }
            )
        return rows

    def _is_current_catch(self, catch: Any) -> bool:
        mon = self.state.mon
        return bool(
            mon
            and self.state.catches
            and catch is self.state.catches[-1]
            and catch.released_at is None
            and catch.base_id == mon.base_id
            and catch.path_ids == mon.path_ids
            and catch.nature == mon.nature
            and catch.is_shiny == mon.is_shiny
        )

    def _all_dex_rows(self) -> list[dict[str, Any]]:
        species: dict[int, dict[str, Any]] = {}
        for catch in self.state.catches:
            path_ids = catch.path_ids or [catch.species_id]
            obtained_count = len(path_ids)
            if self._is_current_catch(catch) and self.state.mon is not None:
                obtained_count = min(len(path_ids), self.state.mon.stage_index + 1)
            for species_id in path_ids[:obtained_count]:
                row = species.setdefault(
                    int(species_id),
                    {
                        "speciesId": int(species_id),
                        "rarity": catch.rarity,
                        "hasShiny": False,
                        "hasNormal": False,
                    },
                )
                row["hasShiny"] = bool(row["hasShiny"] or catch.is_shiny)
                row["hasNormal"] = bool(row["hasNormal"] or not catch.is_shiny)

        selected_id = self.state.representative_species_id
        selected_shiny = bool(self.state.representative_is_shiny)
        follows_current = selected_id is None
        current_id = self.state.mon.current_id if self.state.mon is not None else None
        current_shiny = bool(self.state.mon.is_shiny) if self.state.mon is not None else False

        rows: list[dict[str, Any]] = []
        for species_id, row in sorted(species.items()):
            has_shiny = bool(row["hasShiny"])
            has_normal = bool(row["hasNormal"])
            default_shiny = has_shiny
            if selected_id == species_id:
                default_shiny = selected_shiny
            elif follows_current and current_id == species_id:
                default_shiny = current_shiny
            show_shiny = self._dex_shiny_by_species.get(species_id, default_shiny)
            if not has_shiny:
                show_shiny = False
            elif not has_normal:
                show_shiny = True
            is_representative = (
                selected_id == species_id and selected_shiny == show_shiny
            ) or (
                follows_current
                and current_id == species_id
                and current_shiny == show_shiny
            )
            rows.append(
                {
                    **row,
                    "name": self.api.localized_name(species_id, self._language()),
                    "number": f"#{species_id:03d}",
                    "showShiny": show_shiny,
                    "representative": is_representative,
                    "followingCurrent": is_representative and follows_current,
                    "sprite": _file_url(
                        self.api.sprite_path(
                            species_id, shiny=show_shiny, animated=False
                        )
                    ),
                    "animatedSprite": _file_url(
                        self.api.sprite_path(
                            species_id, shiny=show_shiny, animated=True
                        )
                    ),
                }
            )
        return rows

    @staticmethod
    def _pokedex_page_starts(
        rows: list[dict[str, Any]], columns: int, grid_height: int
    ) -> list[int]:
        starts = [0]
        index = 0
        while index < len(rows):
            occupied = 0
            first_row = True
            while index < len(rows):
                row = rows[index : index + columns]
                row_height = 174
                needed = row_height + (0 if first_row else 7)
                if not first_row and occupied + needed > grid_height:
                    break
                occupied += needed
                index += len(row)
                first_row = False
            if index < len(rows):
                starts.append(index)
        return starts

    def _refresh_dex_rows(self, *, anchor: int | None = None) -> None:
        all_rows = self._all_dex_rows()
        self.share_dex = all_rows
        rarity_order = ("common", "uncommon", "rare", "legendary")
        counts = {
            rarity: sum(row["rarity"] == rarity for row in all_rows)
            for rarity in rarity_order
        }
        filters = [{"key": "all", "label": self._tr("all"), "count": len(all_rows)}]
        filters.extend(
            {"key": rarity, "label": self._tr(rarity), "count": counts[rarity]}
            for rarity in rarity_order
            if counts[rarity]
        )
        valid_filters = {item["key"] for item in filters}
        if self._dex_filter not in valid_filters:
            self._dex_filter = "all"
        rarity_rows = (
            all_rows
            if self._dex_filter == "all"
            else [row for row in all_rows if row["rarity"] == self._dex_filter]
        )
        shiny_count = sum(bool(row["hasShiny"]) for row in rarity_rows)
        filtered = (
            [row for row in rarity_rows if row["hasShiny"]]
            if self._dex_shiny_only else rarity_rows
        )
        self._dex_filtered_rows = filtered
        self._dex_page_starts = self._pokedex_page_starts(
            filtered, self._dex_columns, self._dex_grid_height
        )
        page_count = len(self._dex_page_starts)
        if anchor is not None:
            self._dex_page = bisect_right(self._dex_page_starts, anchor) - 1
        self._dex_page = max(0, min(self._dex_page, page_count - 1))
        start = self._dex_page_starts[self._dex_page]
        end = (
            self._dex_page_starts[self._dex_page + 1]
            if self._dex_page + 1 < page_count
            else len(filtered)
        )
        rarity_summary = " · ".join(
            f"{self._tr(rarity)} {counts[rarity]}"
            for rarity in rarity_order
            if counts[rarity]
        )
        summary = self._tr("species_count", count=len(all_rows))
        if self._dex_shiny_only:
            summary = self._tr("shiny_species_count", count=len(filtered))
            if self._dex_filter != "all":
                summary += f" · {self._tr(self._dex_filter)}"
        elif rarity_summary:
            summary += f" · {rarity_summary}"
        self._values.update(
            dexEntries=filtered[start:end],
            dexBrowseEntries=filtered,
            dexFilters=filters,
            dexSummary=summary,
            dexPage=self._dex_page + 1,
            dexPageCount=page_count,
            dexFilter=self._dex_filter,
            dexShinyOnly=self._dex_shiny_only,
            dexShinyCount=shiny_count,
        )

    def _catch_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for catch in reversed(self.state.catches):
            path_ids = catch.path_ids or [catch.species_id]
            is_current = self._is_current_catch(catch)
            is_released = catch.released_at is not None
            owned_index = len(path_ids) - 1
            if is_current and self.state.mon is not None:
                owned_index = min(len(path_ids) - 1, self.state.mon.stage_index)
            display_id = path_ids[owned_index]
            if is_released:
                description = self._tr("released_catch_description")
            elif is_current and self.state.mon is not None and owned_index == len(path_ids) - 1:
                remaining = max(0, self.state.mon.stage_threshold - self.state.mon.used_at_stage)
                description = self._tr("final_stage_in_progress", remaining=compact_tokens(remaining))
            elif owned_index == len(path_ids) - 1:
                description = self._tr("fully_evolved")
            else:
                description = self._tr("have_only_stage", stage=owned_index + 1, total=len(path_ids))
            stages = []
            for index, species_id in enumerate(path_ids):
                owned = index <= owned_index
                current = index == owned_index
                stages.append(
                    {
                        "name": (
                            self.api.localized_name(species_id, self._language())
                            if owned
                            else "???"
                        ),
                        "status": (
                            self._tr("catch_owned")
                            if index == owned_index
                            else self._tr("catch_previous" if owned else "catch_future")
                        ),
                        "speciesId": species_id if owned else None,
                        "owned": owned,
                        "current": current,
                        "sprite": _file_url(
                            self.api.sprite_path(
                                species_id,
                                shiny=bool(catch.is_shiny and owned),
                                animated=False,
                            )
                        ),
                    }
                )
            rows.append(
                {
                    "name": self.api.localized_name(display_id, self._language()),
                    "number": f"#{display_id:03d}",
                    "meta": " · ".join(filter(None, (
                        self._tr(catch.rarity),
                        localized_nature(catch.nature, self._language()),
                        display_saved_date(catch.caught_at, self._language()),
                    ))),
                    "shiny": bool(catch.is_shiny),
                    "caughtAt": catch.caught_at,
                    "nature": catch.nature,
                    "rarity": catch.rarity,
                    "traits": f"{self._tr(catch.rarity)}  ·  {localized_nature(catch.nature, self._language())}",
                    "date": display_saved_date(catch.caught_at, self._language()),
                    "current": is_current,
                    "released": is_released,
                    "statusLabel": self._tr("raising" if is_current else "catch_released")
                    if (is_current or is_released) else "",
                    "description": description,
                    "stages": stages,
                    "sprite": _file_url(
                        self.api.sprite_path(
                            display_id, shiny=catch.is_shiny, animated=False
                        )
                    ),
                }
            )
        return rows

    def _shop_rows(self) -> list[dict[str, Any]]:
        wallet = self.state.wallet
        inventory = self.state.inventory
        definitions = (
            ("item", "rare_candy", "rare_candy", "rare_candy_description", _ITEM_ICONS["rare_candy"], RARE_CANDY_PRICE),
            ("item", "mint", "mint", "mint_description", _ITEM_ICONS["mint"], MINT_PRICE),
            ("item", "shiny_charm", "shiny_charm", "shiny_charm_description", _ITEM_ICONS["shiny_charm"], SHINY_CHARM_PRICE),
            ("egg", "normal", "normal_egg", "normal_egg_description", "🥚", egg_price(None)),
            ("egg", "uncommon", "uncommon_egg", "uncommon_egg_description", "🔵", egg_price("uncommon")),
            ("egg", "rare", "rare_egg", "rare_egg_description", "🟣", egg_price("rare")),
        )
        rows = []
        for kind, key, title_key, subtitle_key, icon, price in definitions:
            owned = key == "shiny_charm" and inventory.get("shiny_charm", 0) > 0
            disabled_reason = ""
            details = []
            if not compact_tokens_is_exact(price):
                details.append(f"{self._exact_tokens(price)} {self._tr('tokens')}")
            if kind == "egg" and self.state.mon is None:
                disabled_reason = self._tr("egg_requires_companion")
            elif wallet < price and not owned:
                missing = price - wallet
                message = "shop_one_token_missing" if missing == 1 else "shop_tokens_missing"
                details.append(self._tr(message, count=self._precise_tokens(missing)))
            rows.append(
                {
                    "kind": kind,
                    "key": key,
                    "title": self._tr(title_key),
                    "subtitle": self._tr(subtitle_key),
                    "icon": icon,
                    "eggTier": key if kind == "egg" else "",
                    "price": compact_tokens(price),
                    "enabled": not owned and not disabled_reason and wallet >= price,
                    "disabledReason": disabled_reason,
                    "details": "\n".join(details),
                    "owned": owned,
                }
            )
        return rows

    def set_state(self, state: GameState) -> None:
        self.state = state
        self._render_state()
        self.dataChanged.emit()

    @staticmethod
    def _adjacent_month(key: str, step: int) -> str:
        year, month = map(int, key.split("-"))
        index = year * 12 + month - 1 + step
        return f"{index // 12:04d}-{index % 12 + 1:02d}"

    @property
    def current_month_series(self):
        """Use the same retained history for the home graph and the shared recap."""
        if self._snapshot is None:
            return None
        series = self._snapshot.archived_month or (self._snapshot.month_daily, self._snapshot.month_daily_cost)
        backfill = (self._month_history or {}).get(self._current_month)
        if backfill and sum(backfill[0]) > sum(series[0]):
            return backfill
        return series

    def _rebuild_month_trend(self) -> None:
        if self._snapshot is None or not self._selected_month:
            return
        language = self._values["language"]
        year, month = map(int, self._selected_month.split("-"))
        history = self._month_history or {}
        earliest = min(history, default=self._current_month)
        is_current = self._selected_month == self._current_month
        if is_current:
            tokens, costs = self.current_month_series
            today_day = self._snapshot.scanned_at.astimezone().day if self._snapshot.scanned_at else len(tokens)
            tokens, costs = tokens[:today_day], costs[:today_day]
        else:
            tokens, costs = history.get(self._selected_month, ([], []))
            today_day = -1
        first_day = 1
        if self._selected_month == earliest:
            first_day = next((day for day, value in enumerate(tokens, 1) if value > 0), len(tokens) + 1)
        days = len(tokens)
        peak = max(tokens, default=0)
        rows = []
        locale = QLocale({"en": "en_US", "es": "es_ES", "gl": "gl_ES"}.get(language, "en_US"))
        for day in range(first_day, days + 1):
            value = tokens[day - 1]
            date_label = locale.toString(QDate(year, month, day), "ddd d MMM")
            caption = self._tr("trend_day", day=date_label, tokens=compact_tokens(value))
            if day <= len(costs) and costs[day - 1] > 0:
                caption += f" · ${costs[day - 1]:,.2f}"
            rows.append({
                "day": day, "tokens": value,
                "barHeight": max(1.5, round(value * 34 / peak)) if peak else 1.5,
                "label": str(day) if day == first_day or day == today_day or (
                    not is_current and day == days
                ) or (
                    day % 7 == 0 and day - first_day > 3
                    and abs(day - (today_day if is_current else days)) > 3
                ) else "",
                "weekend": datetime(year, month, day).weekday() >= 5,
                "today": day == today_day,
                "empty": value == 0,
                "caption": caption,
            })
        month_label = locale.monthName(month, QLocale.FormatType.LongFormat)
        self._values["monthTrend"] = rows
        self._values["trendMonthLabel"] = f"{month_label.capitalize()} {year}"
        month_total = sum(tokens)
        self._values["trendMonthTokens"] = compact_tokens(month_total)
        self._values["trendMonthTokensExact"] = self._usage_token_tooltip(month_total)
        self._values["trendMonthCost"] = f"${sum(costs):,.2f}"
        self._values["trendCaption"] = rows[-1]["caption"] if rows else self._tr("trend_no_data")
        self._values["trendPeak"] = self._tr("trend_peak", tokens=compact_tokens(peak))
        self._values["trendCanPrevious"] = (
            not self._values["trendLoading"] and (
                self._month_history is None or self._selected_month > earliest
            )
        )
        self._values["trendCanNext"] = self._selected_month < self._current_month

    @Slot(int)
    def moveMonth(self, step: int) -> None:
        if step not in (-1, 1) or not self._selected_month:
            return
        target = self._adjacent_month(self._selected_month, step)
        if target > self._current_month:
            return
        if step < 0 and self._month_history is None:
            self._pending_previous = True
            self._values["trendLoading"] = True
            self._rebuild_month_trend()
            self.dataChanged.emit()
            self.monthHistoryRequested.emit()
            return
        if step < 0 and (not self._month_history or target < min(self._month_history)):
            return
        self._selected_month = target
        self._rebuild_month_trend()
        self.dataChanged.emit()

    @Slot()
    def showCurrentMonth(self) -> None:
        self._pending_previous = False
        self._selected_month = self._current_month
        self._rebuild_month_trend()
        self.dataChanged.emit()

    def set_month_history(self, history: dict[str, tuple[list[int], list[float]]]) -> None:
        self._month_history = history
        self._values["trendLoading"] = False
        if self._pending_previous and history:
            target = self._adjacent_month(self._selected_month, -1)
            if target >= min(history):
                self._selected_month = target
        self._pending_previous = False
        self._rebuild_month_trend()
        self.dataChanged.emit()

    def render(self, result: Any) -> None:
        self.state = result.state
        language = normalize_language(result.state.language)
        self._values["language"] = language
        self._values["strings"] = ui_strings(language)
        snapshot = result.snapshot
        providers = []
        for key, usage in sorted(
            snapshot.providers.items(),
            key=lambda item: item[1].today_tokens,
            reverse=True,
        ):
            providers.append(
                {
                    "key": key,
                    "name": PROVIDER_LABELS.get(key, key.title()),
                    "today": compact_tokens(usage.today_tokens),
                    "week": compact_tokens(usage.week_tokens),
                    "month": compact_tokens(usage.month_tokens),
                    "cost": f"${usage.today_cost:,.2f}",
                    "error": key in result.scan_errors,
                }
            )
        self.share_partial = bool(result.scan_errors)
        self._snapshot = snapshot
        local_now = (snapshot.scanned_at or datetime.now().astimezone()).astimezone()
        current_month = f"{local_now.year:04d}-{local_now.month:02d}"
        if current_month != self._current_month:
            self._current_month = current_month
            self._selected_month = current_month
            self._month_history = None
        self._rebuild_month_trend()

        display_mode = normalize_limit_display_mode(
            self.settings.value(LIMIT_DISPLAY_MODE_KEY, DEFAULT_LIMIT_DISPLAY_MODE)
        )
        time_mode = normalize_limit_time_mode(
            self.settings.value(LIMIT_TIME_MODE_KEY, DEFAULT_LIMIT_TIME_MODE)
        )
        forecast_enabled = settings_bool(
            self.settings.value(FORECAST_ENABLED_KEY, DEFAULT_FORECAST_ENABLED),
            DEFAULT_FORECAST_ENABLED,
        )
        warning = normalize_warning_threshold(
            self.settings.value(WARNING_THRESHOLD_KEY, DEFAULT_WARNING_THRESHOLD)
        )
        critical = normalize_critical_threshold(
            self.settings.value(CRITICAL_THRESHOLD_KEY, DEFAULT_CRITICAL_THRESHOLD)
        )
        now = snapshot.scanned_at
        limits = []
        reason_keys = {
            "reset time unavailable": "forecast_reset_unknown",
            "window duration unavailable": "forecast_duration_unknown",
            "window already reset": "forecast_already_reset",
            "not enough data yet": "forecast_not_enough",
            "collecting usage data": "forecast_collecting",
        }
        for key, provider_limits in result.limits.items():
            provider_name = PROVIDER_LABELS.get(key, key.title())
            ordered_windows = ordered_limit_windows(provider_limits)
            for window in ordered_windows:
                reset = (
                    self._event_text(self._tr("resets"), window.resets_at, time_mode, now)
                    if window.resets_at
                    else self._tr("reset_unknown")
                )
                used = max(0.0, min(100.0, float(window.used_percent)))
                urgency = (
                    "critical"
                    if used >= critical
                    else ("warning" if used >= warning else "neutral")
                )
                forecast_text = ""
                if forecast_enabled:
                    forecast = limit_forecast(window, now)
                    if forecast is not None:
                        if forecast.before_reset:
                            when = (
                                format_limit_datetime(forecast.depletion_at)
                                if time_mode == "datetime"
                                else format_limit_countdown(
                                    forecast.depletion_at, now, approximate=True
                                )
                            )
                            forecast_text = self._tr("forecast_full", when=when)
                        else:
                            forecast_text = self._tr("forecast_safe")
                    else:
                        reason = limit_forecast_unavailable_reason(window, now)
                        if reason:
                            forecast_text = self._tr(reason_keys.get(reason, reason))
                limits.append(
                    {
                        "kind": "window",
                        "provider": provider_name,
                        "plan": provider_limits.plan or "",
                        "label": self._limit_name(window.label),
                        "percent": round(limit_display_percent(used, display_mode)),
                        "percentText": (
                            f"{round(limit_display_percent(used, display_mode))}% "
                            f"{self._tr('remaining' if display_mode == 'remaining' else 'used').lower()}"
                        ),
                        "reset": reset,
                        "forecast": forecast_text,
                        "details": "",
                        "urgency": urgency,
                    }
                )

            count = int(provider_limits.reset_credits_available)
            if count > 0:
                expiry = limit_reset_expiry(provider_limits)
                summary = self._tr(
                    "reset_available" if count == 1 else "resets_available",
                    count=count,
                )
                if expiry is not None:
                    expiry_label = self._tr("expires" if count == 1 else "first_expires")
                    summary += " · " + self._event_text(
                        expiry_label, expiry, time_mode, now
                    )
                else:
                    summary += " · " + self._tr("expiry_unknown")
                credits = sorted(
                    provider_limits.reset_credits,
                    key=lambda credit: credit.expires_at.timestamp() if credit.expires_at else float("inf"),
                )
                details = []
                for credit in credits[:count]:
                    label = credit.title or self._tr("reset_credit")
                    expiry_text = self._tr("expiry_unknown")
                    if credit.expires_at:
                        local_expiry = credit.expires_at.astimezone().isoformat()
                        day = display_saved_date(local_expiry, self._language(), include_time=True)
                        expiry_text = f"{self._tr('expires')} {day}"
                    details.append(f"{label} · {expiry_text}")
                if len(details) < count:
                    details.append(self._tr("reset_details_unavailable", count=count - len(details)))
                limits.append(
                    {
                        "kind": "credit",
                        "provider": provider_name,
                        "plan": provider_limits.plan or "",
                        "label": summary,
                        "percent": 0,
                        "percentText": "",
                        "reset": "",
                        "forecast": "",
                        "details": "\n".join(details) if count > 1 else "",
                        "urgency": limit_reset_urgency(provider_limits, now),
                    }
                )

        status_key = "updated_warnings" if result.scan_errors else "updated"
        stamp = (
            snapshot.scanned_at.astimezone().strftime("%H:%M")
            if snapshot.scanned_at
            else ""
        )
        self._values.update(
            loading=False,
            refreshEnabled=True,
            statusText=self._tr(status_key) + (f" · {stamp}" if stamp else ""),
            dataStatus="warning" if result.scan_errors else "ok",
            todayTokens=compact_tokens(snapshot.today_tokens),
            todayTokensExact=self._usage_token_tooltip(snapshot.today_tokens),
            todayCost=f"${snapshot.today_cost:,.2f}",
            weekTokens=compact_tokens(snapshot.week_tokens),
            weekTokensExact=self._usage_token_tooltip(snapshot.week_tokens),
            weekCost=f"${snapshot.week_cost:,.2f}",
            providers=providers,
            limits=limits,
        )
        self._render_state()
        self.dataChanged.emit()

    def set_refresh_enabled(self, enabled: bool) -> None:
        self._values["refreshEnabled"] = bool(enabled)
        # Loading belongs to the initial render, not to the presence of usage rows.
        if enabled:
            self._values["loading"] = False
        self.dataChanged.emit()

    def set_status(self, text: str) -> None:
        known = {
            "Data is stale · refreshing…": "status_stale",
            "Updating…": "status_updating",
            "Update failed · retry scheduled": "status_failed",
        }
        self._values["statusText"] = self._tr(known[text]) if text in known else text
        if text == "Update failed · retry scheduled":
            self._values["dataStatus"] = "error"
        elif text == "Data is stale · refreshing…":
            self._values["dataStatus"] = "warning"
        elif text == "Updating…":
            self._values["dataStatus"] = "loading"
        self.dataChanged.emit()

    def set_update_state(self, state: UpdateState) -> None:
        self._values["updateStatus"] = state.status
        self._values["latestVersion"] = state.version
        self._values["latestReleaseUrl"] = state.url
        self._values["canInstallUpdate"] = (
            state.status == "available" and state.asset is not None and install_supported()
        )
        self._values["updateProgress"] = state.progress
        self._values["updateDetail"] = state.detail
        self._values["updateFixture"] = state.fixture
        self.updateChanged.emit()

    @Slot()
    def checkUpdates(self) -> None:
        self.checkUpdatesRequested.emit()

    @Slot()
    def openRelease(self) -> None:
        self.openReleaseRequested.emit()

    @Slot()
    def installUpdate(self) -> None:
        self.installUpdateRequested.emit()

    def show_feedback(self, text: str) -> None:
        self._set("feedbackText", text)

    def celebrate(self, text: str, shiny: bool = False) -> None:
        self._values["toastText"] = text
        self._values["toastShiny"] = shiny
        self.dataChanged.emit()

    def set_reveal(self, active: bool) -> None:
        active = bool(active)
        if self._values["revealActive"] == active:
            return
        self._values["revealActive"] = active
        self.revealChanged.emit()

    @Slot()
    def requestRefresh(self) -> None:
        if self.refreshEnabled:
            self.refreshRequested.emit()

    @Slot()
    def minimizeWindow(self) -> None:
        self.windowMinimizeRequested.emit()

    @Slot()
    def toggleMaximizeWindow(self) -> None:
        self.windowToggleMaximizeRequested.emit()

    @Slot()
    def closeWindow(self) -> None:
        self.windowCloseRequested.emit()

    @Slot()
    def startWindowMove(self) -> None:
        self.windowMoveRequested.emit()

    @Slot(int)
    def startWindowResize(self, edges: int) -> None:
        self.windowResizeRequested.emit(int(edges))

    @Slot(bool)
    def setPetEnabled(self, enabled: bool) -> None:
        self.settings.setValue(PET_ENABLED_KEY, enabled)
        self._set("petEnabled", bool(enabled))
        self.petVisibilityChanged.emit(bool(enabled))

    @Slot(int)
    def setPetSize(self, size: int) -> None:
        normalized = normalize_pet_size(size)
        self.settings.setValue(PET_SIZE_KEY, normalized)
        self._set("petSize", normalized)
        self.petSizeChanged.emit(normalized)

    @Slot(str, "QVariant")
    def setPreference(self, key: str, value: Any) -> None:
        known = {
            "petAlerts": PET_ALERTS_KEY,
            "trayShowTokens": "tray_show_tokens",
            "trayShowCost": "tray_show_cost",
            "trayShowLimit": "tray_show_limit",
            "limitDisplayMode": LIMIT_DISPLAY_MODE_KEY,
            "limitTimeMode": LIMIT_TIME_MODE_KEY,
            "forecastEnabled": FORECAST_ENABLED_KEY,
            "limitNotifications": LIMIT_NOTIFICATIONS_KEY,
            "limitResetNotifications": LIMIT_RESET_NOTIFICATIONS_KEY,
            "bankedResetNotifications": BANKED_RESET_NOTIFICATIONS_KEY,
            "companionNotifications": COMPANION_NOTIFICATIONS_KEY,
            "warningThreshold": WARNING_THRESHOLD_KEY,
            "criticalThreshold": CRITICAL_THRESHOLD_KEY,
            "theme": "theme",
        }
        setting_key = known.get(key)
        if setting_key is None:
            return
        if key == "warningThreshold":
            value = normalize_warning_threshold(value)
            critical = normalize_critical_threshold(
                self._values["criticalThreshold"]
            )
            if value >= critical:
                critical = normalize_critical_threshold(value + 5)
                self.settings.setValue(CRITICAL_THRESHOLD_KEY, critical)
                self._values["criticalThreshold"] = critical
        elif key == "criticalThreshold":
            value = normalize_critical_threshold(value)
            warning = normalize_warning_threshold(self._values["warningThreshold"])
            if value <= warning:
                warning = normalize_warning_threshold(value - 5)
                self.settings.setValue(WARNING_THRESHOLD_KEY, warning)
                self._values["warningThreshold"] = warning
        elif key == "limitDisplayMode":
            value = normalize_limit_display_mode(value)
        elif key == "limitTimeMode":
            value = normalize_limit_time_mode(value)
        self.settings.setValue(setting_key, value)
        self.settings.sync()
        self._values[key] = value
        if key == "theme":
            self._refresh_dark_mode()
        self.dataChanged.emit()
        self.preferencesChanged.emit()

    @Slot(str)
    def setDexFilter(self, value: str) -> None:
        self._dex_filter = str(value)
        self._dex_page = 0
        self._refresh_dex_rows()
        self.dataChanged.emit()

    @Slot(bool)
    def setDexShinyOnly(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._dex_shiny_only == enabled:
            return
        self._dex_shiny_only = enabled
        if enabled:
            # Opening the shiny view shows every owned shiny appearance first.
            for row in self._all_dex_rows():
                if row["hasShiny"]:
                    self._dex_shiny_by_species[row["speciesId"]] = True
        self._dex_page = 0
        self._refresh_dex_rows()
        self.dataChanged.emit()

    @Slot(int)
    def moveDexPage(self, delta: int) -> None:
        target = max(0, min(self._dex_page + int(delta), len(self._dex_page_starts) - 1))
        if target == self._dex_page:
            return
        self._dex_page = target
        self._refresh_dex_rows()
        self.dataChanged.emit()

    @Slot(int, int)
    def setDexViewport(self, columns: int, grid_height: int) -> None:
        columns = max(1, min(4, int(columns)))
        grid_height = max(210, int(grid_height))
        if (columns, grid_height) == (self._dex_columns, self._dex_grid_height):
            return
        anchor = self._dex_page_starts[self._dex_page]
        old_starts = self._dex_page_starts
        self._dex_columns = columns
        self._dex_grid_height = grid_height
        if self._pokedex_page_starts(self._dex_filtered_rows, columns, grid_height) == old_starts:
            return
        self._refresh_dex_rows(anchor=anchor)
        self.dataChanged.emit()

    @Slot(int, result=int)
    def dexPageForIndex(self, index: int) -> int:
        return max(1, bisect_right(self._dex_page_starts, int(index)))

    @Slot(int)
    def showDexIndex(self, index: int) -> None:
        target = self.dexPageForIndex(index) - 1
        if target == self._dex_page:
            return
        self._dex_page = target
        self._refresh_dex_rows()
        self.dataChanged.emit()

    @Slot(int)
    def toggleDexVariant(self, species_id: int) -> None:
        species_id = int(species_id)
        row = next((item for item in self._all_dex_rows() if item["speciesId"] == species_id), None)
        if row is None or not (row["hasNormal"] and row["hasShiny"]):
            return
        self._dex_shiny_by_species[species_id] = not row["showShiny"]
        self._refresh_dex_rows()
        self.dataChanged.emit()

    @Slot(int)
    def setRefreshMinutes(self, minutes: int) -> None:
        minutes = max(1, int(minutes))
        self.settings.setValue("refresh_minutes", minutes)
        self.settings.sync()
        self._set("refreshMinutes", minutes)
        self.refreshRequested.emit()

    @Slot(str)
    def setLanguage(self, language: str) -> None:
        normalized = normalize_language(language)
        if normalized != language:
            return
        self._values["language"] = normalized
        self._values["strings"] = ui_strings(normalized)
        self.dataChanged.emit()
        self.languageChanged.emit(normalized)

    @Slot(int)
    def chooseRepresentative(self, index: int) -> None:
        rows = self._values["collection"]
        if not 0 <= index < len(rows):
            return
        row = rows[index]
        selection = (
            None
            if row["speciesId"] == 0
            else (int(row["speciesId"]), bool(row["shiny"]))
        )
        self.representativeChanged.emit(selection)

    @Slot(int, bool)
    def chooseDexRepresentative(self, species_id: int, shiny: bool) -> None:
        self.representativeChanged.emit((int(species_id), bool(shiny)))

    @Slot()
    def followCurrentRepresentative(self) -> None:
        self.representativeChanged.emit(None)

    @Slot(str)
    def useItem(self, key: str) -> None:
        self.useItemRequested.emit(key)

    @Slot(result="QVariantMap")
    def candyOptions(self) -> dict[str, Any]:
        plan = plan_rare_candy_use(self.state, 1)
        mon = self.state.mon
        if plan is None or mon is None:
            return {}
        return {
            "maxCount": plan.max_count,
            "nextCount": plan.next_count,
            "completionCount": plan.completion_count,
            "name": self.api.localized_name(mon.current_id, self._language()),
            "progress": f"{compact_tokens(mon.used_at_stage)} / {compact_tokens(mon.stage_threshold)}",
            "available": self.state.inventory.get("rare_candy", 0),
        }

    @Slot(int, result="QVariantMap")
    def candyPreview(self, count: int) -> dict[str, Any]:
        plan = plan_rare_candy_use(self.state, count)
        if plan is None or self.state.mon is None:
            return {}
        if plan.graduated:
            outcome = self._tr("candy_preview_completion")
        elif plan.result_id != self.state.mon.current_id:
            outcome = self._tr(
                "candy_preview_evolution",
                name=self.api.localized_name(plan.result_id, self._language()),
            )
        else:
            outcome = self._tr("candy_preview_progress")
        return {
            "count": plan.count,
            "amount": compact_tokens(plan.count * RARE_CANDY_XP),
            "outcome": outcome,
            "discarded": (
                self._tr("candy_discarded_xp", amount=compact_tokens(plan.discarded_xp))
                if plan.discarded_xp else ""
            ),
        }

    @Slot(int)
    def useRareCandy(self, count: int) -> None:
        if count > 0:
            self.useRareCandyRequested.emit(count)

    @Slot(str, str)
    def buy(self, kind: str, key: str) -> None:
        if kind == "egg":
            self.buyEggRequested.emit(None if key == "normal" else key)
        else:
            self.buyItemRequested.emit(key)

    @Slot()
    def requestExport(self) -> None:
        self.exportRequested.emit()

    @Slot()
    def requestImport(self) -> None:
        self.importRequested.emit()

    @Slot(bool)
    def setAutostart(self, enabled: bool) -> None:
        try:
            set_autostart(enabled)
        except OSError:
            enabled = autostart_enabled()
            self.show_feedback(self._tr("startup_error"))
        self._set("autostart", bool(enabled))


class QmlMainWindow(QMainWindow):
    refresh_requested = Signal()
    pet_visibility_changed = Signal(bool)
    pet_size_changed = Signal(int)
    preferences_changed = Signal()
    representative_changed = Signal(object)
    language_changed = Signal(str)
    export_requested = Signal()
    import_requested = Signal()
    use_item_requested = Signal(str)
    use_rare_candy_requested = Signal(int)
    buy_item_requested = Signal(str)
    buy_egg_requested = Signal(object)

    def __init__(
        self, state: GameState, settings: QSettings, api: PokeAPIClient, *, archive_path: Path | None = None
    ):
        super().__init__()
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(520, 640)
        self.resize(560, 740)
        self.settings = settings
        self._geometry_ready = False
        self._last_normal_rect = QRect(self.geometry())
        self._saved_normal_rect = QRect(self.geometry())
        self._saved_maximized = False
        self._reapply_rect_on_show = False
        self._geometry_timer = QTimer(self)
        self._geometry_timer.setSingleShot(True)
        self._geometry_timer.setInterval(250)
        self._geometry_timer.timeout.connect(self.save_window_geometry)

        self._archive_path = archive_path
        self._history_backfill_pending = archive_path is not None
        self._month_history_executor: ThreadPoolExecutor | None = None
        self._month_history_future: Future | None = None
        self._month_history_timer = QTimer(self)
        self._month_history_timer.setInterval(100)
        self._month_history_timer.timeout.connect(self._poll_month_history)
        self.view_model = QmlViewModel(state, settings, api)
        self.view_model.shareRequested.connect(self._share)
        self._companion_subject = (
            (state.mon.current_id, state.mon.is_shiny) if state.mon else (None, False)
        )
        self._companion_reveal_timer = QTimer(self)
        self._companion_reveal_timer.setSingleShot(True)
        self._companion_reveal_timer.setInterval(1200)
        self._companion_reveal_timer.timeout.connect(lambda: self.view_model.set_reveal(False))
        self.view_model.refreshRequested.connect(self.refresh_requested)
        self.view_model.monthHistoryRequested.connect(self._load_month_history)
        self.view_model.petVisibilityChanged.connect(self.pet_visibility_changed)
        self.view_model.petSizeChanged.connect(self.pet_size_changed)
        self.view_model.preferencesChanged.connect(self.preferences_changed)
        self.view_model.representativeChanged.connect(self.representative_changed)
        self.view_model.languageChanged.connect(self.language_changed)
        self.view_model.exportRequested.connect(self.export_requested)
        self.view_model.importRequested.connect(self.import_requested)
        self.view_model.useItemRequested.connect(self.use_item_requested)
        self.view_model.useRareCandyRequested.connect(self.use_rare_candy_requested)
        self.view_model.buyItemRequested.connect(self.buy_item_requested)
        self.view_model.buyEggRequested.connect(self.buy_egg_requested)
        self.view_model.windowMinimizeRequested.connect(self.showMinimized)
        self.view_model.windowToggleMaximizeRequested.connect(self._toggle_maximized)
        self.view_model.windowCloseRequested.connect(self.close)
        self.view_model.windowMoveRequested.connect(self._start_system_move)
        self.view_model.windowResizeRequested.connect(self._start_system_resize)

        self.quick = QQuickWidget(self)
        self.quick.setResizeMode(QQuickWidget.ResizeMode.SizeRootObjectToView)
        self.quick.rootContext().setContextProperty("appModel", self.view_model)
        qml_path = Path(__file__).resolve().parent / "qml" / "Main.qml"
        self.quick.setSource(QUrl.fromLocalFile(str(qml_path)))
        if self.quick.status() == QQuickWidget.Status.Error:
            details = "\n".join(error.toString() for error in self.quick.errors())
            raise RuntimeError(f"Could not load the QML interface:\n{details}")
        self.setCentralWidget(self.quick)
        self._refresh_shortcut = QShortcut(QKeySequence("F5"), self.quick)
        self._refresh_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._refresh_shortcut.activated.connect(self._refresh_from_shortcut)
        self._previous_dex_shortcut = QShortcut(QKeySequence("Left"), self.quick)
        self._previous_dex_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._previous_dex_shortcut.activated.connect(lambda: self._navigate_dex_shortcut(-1))
        self._next_dex_shortcut = QShortcut(QKeySequence("Right"), self.quick)
        self._next_dex_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._next_dex_shortcut.activated.connect(lambda: self._navigate_dex_shortcut(1))
        root = self.quick.rootObject()
        root.currentPageChanged.connect(self._sync_dex_shortcuts)
        root.collectionModeChanged.connect(self._sync_dex_shortcuts)
        self._sync_dex_shortcuts()
        self.statusBar().hide()
        self.windows_snap_enabled = _enable_windows_snap(int(self.winId()))
        self._restore_window_geometry()
        self._geometry_ready = True

        self.refresh_button = _ButtonProxy(self.view_model.set_refresh_enabled, self)
        self.refresh_status = _TextProxy(self.view_model.set_status, self)
        self.action_feedback = _TextProxy(self.view_model.show_feedback, self)
        self.use_candy_btn = _ButtonProxy(parent=self)
        self.use_mint_btn = _ButtonProxy(parent=self)
        self.buy_candy_btn = _ButtonProxy(parent=self)
        self.buy_mint_btn = _ButtonProxy(parent=self)
        self.buy_charm_btn = _ButtonProxy(parent=self)
        self.buy_egg_btn = _ButtonProxy(parent=self)
        self.buy_uncommon_egg_btn = _ButtonProxy(parent=self)
        self.buy_rare_egg_btn = _ButtonProxy(parent=self)

    def _refresh_from_shortcut(self) -> None:
        if self.view_model.refreshEnabled:
            self.view_model.requestRefresh()

    def _share(self, kind: str, index: int) -> None:
        from .share_dialog import ShareDialog

        model = self.view_model
        if kind == "catch" and not 0 <= index < len(model.catches):
            return
        dialog = ShareDialog(self, model, kind, index, self._archive_path)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _sync_dex_shortcuts(self) -> None:
        root = self.quick.rootObject()
        enabled = (
            root is not None
            and root.property("currentPage") == 1
            and root.property("collectionMode") == "dex"
        )
        self._previous_dex_shortcut.setEnabled(enabled)
        self._next_dex_shortcut.setEnabled(enabled)

    def _navigate_dex_shortcut(self, direction: int) -> None:
        root = self.quick.rootObject()
        if root is None or root.property("currentPage") != 1:
            return
        if root.property("collectionMode") != "dex":
            return
        popup = root.findChild(QObject, "useItemPopup")
        if popup is not None and popup.property("visible"):
            return
        root.navigateDex(direction)

    def _load_month_history(self) -> None:
        if self._month_history_future is not None:
            return
        self._month_history_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="poketokenbar-history")
        self._month_history_future = self._month_history_executor.submit(
            scan_month_history, archive_path=self._archive_path
        )
        self._month_history_timer.start()

    def _poll_month_history(self) -> None:
        future = self._month_history_future
        if future is None or not future.done():
            return
        self._month_history_timer.stop()
        try:
            history = future.result()
        except Exception:  # noqa: BLE001  # restore navigation if a log is unreadable
            history = {}
        self._month_history_future = None
        self.view_model.set_month_history(history)
        if self._month_history_executor is not None:
            self._month_history_executor.shutdown(wait=False)
            self._month_history_executor = None

    def _restore_window_geometry(self) -> None:
        rect = self.settings.value("main_window_rect")
        if isinstance(rect, QRect) and rect.isValid():
            self._last_normal_rect = QRect(rect)
            self._saved_normal_rect = QRect(rect)
            self.setGeometry(rect)
            self._saved_maximized = settings_bool(
                self.settings.value("main_window_maximized", False), False
            )
            if self._saved_maximized:
                self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)
            self._reapply_rect_on_show = True
        else:
            saved = self.settings.value("main_window_geometry")
            if saved and self.restoreGeometry(saved):
                self._last_normal_rect = QRect(self.normalGeometry())
                self._saved_normal_rect = QRect(self._last_normal_rect)
                self._saved_maximized = self.isMaximized()
                self._reapply_rect_on_show = True
        visible = any(
            screen.availableGeometry().intersects(self._saved_normal_rect)
            for screen in QGuiApplication.screens()
        )
        if not visible:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                normal = self._saved_normal_rect
                self.setGeometry(
                    area.x() + max(0, (area.width() - normal.width()) // 2),
                    area.y() + max(0, (area.height() - normal.height()) // 2),
                    normal.width(),
                    normal.height(),
                )
                self._last_normal_rect = QRect(self.geometry())
                self._saved_normal_rect = QRect(self._last_normal_rect)

    def save_window_geometry(self) -> None:
        if not self._geometry_ready:
            return
        if self.isVisible():
            maximized = self.isMaximized()
            normal = (
                QRect(self._last_normal_rect)
                if maximized or self.isMinimized()
                else QRect(self.geometry())
            )
            if not maximized and not self.isMinimized():
                self._last_normal_rect = QRect(normal)
            self._saved_maximized = maximized
            self.settings.setValue("main_window_geometry", self.saveGeometry())
        else:
            # Hiding a snapped window can expose its previous unsnapped geometry.
            normal = QRect(self._saved_normal_rect)
            maximized = self._saved_maximized
        if normal.isValid():
            self._saved_normal_rect = QRect(normal)
            self.settings.setValue("main_window_rect", normal)
        self.settings.setValue("main_window_maximized", maximized)
        self.settings.sync()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if self._geometry_ready and self.isVisible():
            if not self.isMaximized() and not self.isMinimized():
                self._last_normal_rect = QRect(self.geometry())
            self._geometry_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._geometry_ready and self.isVisible():
            if not self.isMaximized() and not self.isMinimized():
                self._last_normal_rect = QRect(self.geometry())
            self._geometry_timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._geometry_ready and self._reapply_rect_on_show:
            self._reapply_rect_on_show = False
            rect = QRect(self._saved_normal_rect)
            QTimer.singleShot(0, lambda: self._apply_saved_window_rect(rect))

    def _apply_saved_window_rect(self, rect: QRect) -> None:
        if (
            self.isVisible()
            and not self.isMaximized()
            and not self.isMinimized()
            and rect.isValid()
        ):
            self.setGeometry(rect)
            self._last_normal_rect = QRect(rect)

    def _sync_window_state(self) -> None:
        self.view_model._set("windowMaximized", self.isMaximized())

    def _toggle_maximized(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self._last_normal_rect = QRect(self.geometry())
            self.showMaximized()
        QTimer.singleShot(0, self._sync_window_state)

    def _start_system_move(self) -> None:
        handle = self.windowHandle()
        if handle is not None:
            handle.startSystemMove()

    def _start_system_resize(self, edges: int) -> None:
        handle = self.windowHandle()
        if handle is not None and not self.isMaximized():
            handle.startSystemResize(Qt.Edge(edges))

    def changeEvent(self, event) -> None:
        was_maximized = (
            event.type() == QEvent.Type.WindowStateChange
            and bool(event.oldState() & Qt.WindowState.WindowMaximized)
        )
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and hasattr(self, "view_model"):
            self.view_model._set("windowActive", self.isActiveWindow())
        if event.type() == QEvent.Type.WindowStateChange:
            if was_maximized and not self.isMaximized() and not self.isMinimized():
                normal = QRect(self._last_normal_rect)
                QTimer.singleShot(0, lambda: self.setGeometry(normal))
            QTimer.singleShot(0, self._sync_window_state)

    def set_state(self, state: GameState) -> None:
        self.view_model.set_state(state)
        self._sync_companion_reveal()

    def render(self, result: Any) -> None:
        self.view_model.render(result)
        if self._history_backfill_pending:
            self._history_backfill_pending = False
            self._load_month_history()
        self._sync_companion_reveal()

    def _sync_companion_reveal(self) -> None:
        mon = self.view_model.state.mon
        subject = (mon.current_id, mon.is_shiny) if mon else (None, False)
        if subject != self._companion_subject:
            self._companion_subject = subject
            self.start_companion_reveal(None, is_egg=mon is None)

    def sync_floating_pet_settings(
        self, *, enabled: bool | None = None, size: int | None = None
    ) -> None:
        if enabled is not None:
            self.view_model._set("petEnabled", bool(enabled))
        if size is not None:
            self.view_model._set("petSize", normalize_pet_size(size))

    def celebrate(self, text: str, *, shiny: bool = False) -> None:
        self.view_model.celebrate(text, shiny)
        QTimer.singleShot(5000, lambda: self.view_model.celebrate("", False))

    def start_companion_reveal(
        self,
        sprite_path: Path | None,
        *,
        is_egg: bool = False,
        ball_path: Path | None = None,
    ) -> None:
        del sprite_path, is_egg, ball_path
        self.view_model.set_reveal(True)
        self._companion_reveal_timer.start()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._geometry_timer.stop()
        self.save_window_geometry()
        self._reapply_rect_on_show = True
        event.ignore()
        self.hide()
