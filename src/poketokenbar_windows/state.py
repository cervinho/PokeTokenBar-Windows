from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .backups import atomic_write, ensure_daily_backup, save_lock, write_backup
from .pokemon import (
    EGG_HATCH_THRESHOLD,
    MINT_PRICE,
    NATURES,
    RARE_CANDY_PRICE,
    RARE_CANDY_XP,
    SHINY_CHARM_PRICE,
    PokeAPIClient,
    egg_price,
    phase_threshold,
)
from .windows import state_dir


STATE_VERSION = 2


@dataclass(slots=True)
class MonState:
    base_id: int
    path_ids: list[int]
    stage_index: int
    used_at_stage: int
    rarity: str
    is_shiny: bool
    nature: str
    has_growth_boost: bool = False

    @property
    def stage_threshold(self) -> int:
        return phase_threshold(
            self.rarity, len(self.path_ids), self.stage_index,
            2 if self.has_growth_boost else 1,
        )

    @property
    def current_id(self) -> int:
        if not self.path_ids:
            return self.base_id
        return self.path_ids[min(self.stage_index, len(self.path_ids) - 1)]


@dataclass(slots=True)
class CatchRecord:
    species_id: int
    base_id: int
    path_ids: list[int]
    rarity: str
    is_shiny: bool
    nature: str
    caught_at: str
    released_at: str | None = None


@dataclass(slots=True)
class BagEvent:
    recorded_at: str
    kind: str
    item: str
    count: int
    tokens: int = 0
    provider: str = ""
    window: str = ""


def recent_bag_activity(events: list[BagEvent]) -> list[BagEvent]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    recent = []
    for event in events:
        try:
            recorded = datetime.fromisoformat(event.recorded_at).astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue
        if recorded >= cutoff:
            recent.append(event)
    return recent


@dataclass(slots=True)
class GameState:
    version: int = STATE_VERSION
    egg_usage: int = 0
    egg_tier: str | None = None
    mon: MonState | None = None
    catches: list[CatchRecord] = field(default_factory=list)
    inventory: dict[str, int] = field(default_factory=lambda: {"rare_candy": 0, "mint": 0, "shiny_charm": 0})
    install_baseline_set: bool = False
    used_since_install: int = 0
    spent_tokens: int = 0
    claimed_today_tokens_by_provider: dict[str, int] | None = None
    last_day: str = ""  # legacy aggregate baseline (pre-0.1 state)
    last_today_tokens: int = 0  # legacy aggregate baseline (pre-0.1 state)
    representative_species_id: int | None = None
    representative_is_shiny: bool | None = None
    language: str = "en"
    claimed_limit_windows: list[str] = field(default_factory=list)
    candy_feature_seeded: bool = False
    bag_activity: list[BagEvent] = field(default_factory=list)

    @property
    def wallet(self) -> int:
        return max(0, self.used_since_install - self.spent_tokens)

    @property
    def shiny_charm_active(self) -> bool:
        return self.inventory.get("shiny_charm", 0) > 0


@dataclass(slots=True, frozen=True)
class RepresentativeSubject:
    species_id: int | None
    is_shiny: bool = False

    @property
    def is_egg(self) -> bool:
        return self.species_id is None


def _current_catch(state: GameState) -> CatchRecord | None:
    mon = state.mon
    if mon is None or not state.catches:
        return None
    catch = state.catches[-1]
    if (
        catch.released_at is None
        and catch.base_id == mon.base_id
        and catch.path_ids == mon.path_ids
        and catch.nature == mon.nature
        and catch.is_shiny == mon.is_shiny
    ):
        return catch
    return None


def owned_representative_options(state: GameState) -> list[RepresentativeSubject]:
    """Return every actually-owned species/variant eligible as representative."""
    current = _current_catch(state)
    owned: set[tuple[int, bool]] = set()
    for catch in state.catches:
        path = catch.path_ids or [catch.species_id]
        if catch is current and state.mon is not None:
            limit = min(len(path), max(0, state.mon.stage_index) + 1)
        else:
            limit = len(path)
        for species_id in path[:limit]:
            if isinstance(species_id, int) and species_id > 0:
                owned.add((species_id, bool(catch.is_shiny)))
    return [RepresentativeSubject(species_id, shiny) for species_id, shiny in sorted(owned)]


def representative_subject(state: GameState) -> RepresentativeSubject:
    """Resolve the display subject without ever changing the actively-raised Pokemon."""
    options = owned_representative_options(state)
    requested_id = state.representative_species_id
    if isinstance(requested_id, int) and requested_id > 0:
        candidates = [item for item in options if item.species_id == requested_id]
        if state.representative_is_shiny is not None:
            exact = next(
                (item for item in candidates if item.is_shiny == state.representative_is_shiny),
                None,
            )
            if exact is not None:
                return exact
        if candidates:
            # Legacy saves only stored the species ID. Prefer the shiny variant when
            # available so migrating cannot silently discard its appearance.
            return next((item for item in candidates if item.is_shiny), candidates[0])

    if state.mon is not None:
        return RepresentativeSubject(state.mon.current_id, state.mon.is_shiny)
    return RepresentativeSubject(None, False)


def set_representative(
    state: GameState,
    species_id: int | None,
    is_shiny: bool | None = None,
) -> bool:
    """Select an owned representative, or ``None`` to follow the active companion."""
    if species_id is None:
        state.representative_species_id = None
        state.representative_is_shiny = None
        return True
    candidates = [item for item in owned_representative_options(state) if item.species_id == species_id]
    if is_shiny is not None:
        candidates = [item for item in candidates if item.is_shiny == bool(is_shiny)]
    if not candidates:
        return False
    selected = next((item for item in candidates if item.is_shiny), candidates[0])
    state.representative_species_id = selected.species_id
    state.representative_is_shiny = selected.is_shiny
    return True


def normalize_representative(state: GameState) -> None:
    """Migrate a legacy selection to an owned variant or recover to current mode."""
    species_id = state.representative_species_id
    if species_id is None:
        state.representative_is_shiny = None
        return
    options = [item for item in owned_representative_options(state) if item.species_id == species_id]
    selected = None
    if state.representative_is_shiny is not None:
        selected = next(
            (item for item in options if item.is_shiny == state.representative_is_shiny),
            None,
        )
    if selected is None and options:
        selected = next((item for item in options if item.is_shiny), options[0])
    if selected is None:
        state.representative_species_id = None
        state.representative_is_shiny = None
        return
    state.representative_species_id = selected.species_id
    state.representative_is_shiny = selected.is_shiny


def companion_progress_percent(state: GameState) -> int:
    """Return whole-percent progress for the active egg or Pokemon stage."""
    if state.mon is None:
        value = state.egg_usage
        target = EGG_HATCH_THRESHOLD
    else:
        mon = state.mon
        value = mon.used_at_stage
        target = mon.stage_threshold
    return min(100, max(0, round(value * 100 / max(1, target))))


class StateStore:
    def __init__(self, path: Path | None = None):
        self.path = path or state_dir() / "state.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.last_backup_error: str | None = None
        self.load_error: str | None = None

    @staticmethod
    def parse_state(raw: dict[str, Any]) -> GameState:
        if (
            not isinstance(raw, dict)
            or not any(key in raw for key in ("catches", "mon", "egg_usage"))
            or not isinstance(raw.get("catches", []), list)
            or any(not isinstance(item, dict) for item in raw.get("catches", []))
            or (raw.get("mon") is not None and not isinstance(raw.get("mon"), dict))
            or not isinstance(raw.get("inventory", {}), dict)
        ):
            raise ValueError("Invalid PokeTokenBar save")
        try:
            mon_raw = raw.get("mon")
            mon_fields = dict(mon_raw) if isinstance(mon_raw, dict) else None
            legacy_growth_boost = mon_fields.pop("has_growth_boost", None) if mon_fields else None
            mon = MonState(**mon_fields) if mon_fields is not None else None
            catches = [CatchRecord(**item) for item in raw.get("catches", []) if isinstance(item, dict)]
            if mon is not None:
                stored_boost = raw.get("active_has_growth_boost", legacy_growth_boost)
                mon.has_growth_boost = (
                    bool(stored_boost) if stored_boost is not None
                    else sum(catch.base_id == mon.base_id for catch in catches) > 1
                )
            representative_raw = raw.get("representative_species_id")
            try:
                representative_species_id = int(representative_raw) if representative_raw is not None else None
                if representative_species_id is not None and representative_species_id <= 0:
                    representative_species_id = None
            except (TypeError, ValueError):
                representative_species_id = None
            shiny_raw = raw.get("representative_is_shiny")
            representative_is_shiny = shiny_raw if isinstance(shiny_raw, bool) else None
            state = GameState(
                version=STATE_VERSION,
                egg_usage=int(raw.get("egg_usage", 0)),
                egg_tier=raw.get("egg_tier"),
                mon=mon,
                catches=catches,
                inventory={str(k): int(v) for k, v in (raw.get("inventory") or {}).items()},
                install_baseline_set=bool(raw.get("install_baseline_set", False)),
                used_since_install=int(raw.get("used_since_install", 0)),
                spent_tokens=int(raw.get("spent_tokens", 0)),
                claimed_today_tokens_by_provider=(
                    {str(k): max(0, int(v)) for k, v in raw["claimed_today_tokens_by_provider"].items()}
                    if isinstance(raw.get("claimed_today_tokens_by_provider"), dict) else None
                ),
                last_day=str(raw.get("last_day", "")),
                last_today_tokens=int(raw.get("last_today_tokens", 0)),
                representative_species_id=representative_species_id,
                representative_is_shiny=representative_is_shiny,
                language=str(raw.get("language", "en")),
                claimed_limit_windows=[str(v) for v in raw.get("claimed_limit_windows", [])],
                candy_feature_seeded=bool(raw.get("candy_feature_seeded", False)),
                bag_activity=recent_bag_activity([BagEvent(**event) for event in raw.get("bag_activity", [])]),
            )
            for key in ("rare_candy", "mint", "shiny_charm"):
                state.inventory.setdefault(key, 0)
            normalize_representative(state)
            return state
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("Invalid PokeTokenBar save") from exc

    @staticmethod
    def serialize_state(state: GameState) -> str:
        payload = asdict(state)
        payload["bag_activity"] = [asdict(event) for event in recent_bag_activity(state.bag_activity)]
        if payload["mon"] is not None:
            # Older releases reject unknown fields inside "mon" and load a new game.
            # They safely ignore unknown fields at the top level.
            payload["active_has_growth_boost"] = payload["mon"].pop("has_growth_boost")
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def load(self) -> GameState:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            state = self.parse_state(raw)
        except FileNotFoundError:
            self.load_error = None
            return GameState()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"
            return GameState()
        self.load_error = None
        return state

    def ensure_daily_on_open(self) -> None:
        if self.load_error is not None or not self.path.exists():
            return
        with save_lock(self.path):
            try:
                ensure_daily_backup(self.path, self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.last_backup_error = str(exc)
            else:
                self.last_backup_error = None

    def save(self, state: GameState) -> None:
        if self.load_error is not None:
            raise ValueError(f"Refusing to overwrite unreadable save: {self.load_error}")
        serialized = self.serialize_state(state)
        payload = json.loads(serialized)
        with save_lock(self.path):
            recovery = self.path.with_name("state-recovery.json")
            try:
                previous = json.loads(recovery.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                previous = None
            if isinstance(previous, dict) and (
                not isinstance(previous.get("catches"), list)
                or not isinstance(previous.get("used_since_install"), int)
            ):
                previous = None
            if not isinstance(previous, dict) or (
                len(payload["catches"]) >= len(previous["catches"])
                and payload["used_since_install"] >= previous["used_since_install"]
            ):
                atomic_write(recovery, serialized)

            atomic_write(self.path, serialized)
            try:
                ensure_daily_backup(self.path, serialized)
            except (OSError, ValueError) as exc:
                self.last_backup_error = str(exc)
            else:
                self.last_backup_error = None

    def backup_limit_event(self, state: GameState) -> Path:
        serialized = self.serialize_state(state)
        with save_lock(self.path):
            return write_backup(self.path, "limit", serialized)

    def import_payload(self, raw: dict[str, Any]) -> GameState:
        imported = self.parse_state(raw)
        serialized = json.dumps(raw, indent=2, ensure_ascii=False)
        with save_lock(self.path):
            if self.path.exists():
                previous = self.path.read_text(encoding="utf-8")
                try:
                    write_backup(self.path, "before-import", previous)
                except ValueError:
                    # The invalid original is still preserved by write_backup.
                    pass
            write_backup(self.path, "imported", serialized)
            atomic_write(self.path, serialized)
        self.load_error = None
        return imported


def usage_delta(
    state: GameState,
    today_tokens: int | dict[str, int],
    today: date | None = None,
) -> int:
    """Return newly-observed real token usage without crediting pre-install history.

    Upstream tracks a per-provider high-water mark so a temporarily missing provider
    cannot make another provider's usage look new.  An integer is accepted for the
    small public helper/tests and is treated as one aggregate provider.
    """
    today = today or datetime.now().astimezone().date()
    key = today.isoformat()
    if isinstance(today_tokens, int):
        current = {"__aggregate__": max(0, today_tokens)}
    else:
        current = {str(provider): max(0, int(value)) for provider, value in today_tokens.items()}

    # Do not establish the installation baseline until there is an actual provider
    # snapshot.  The first valid snapshot is a baseline only: tokens used before
    # installing the app are never retroactively granted as growth/shop currency.
    if not state.install_baseline_set:
        if not current:
            return 0
        state.install_baseline_set = True
        state.claimed_today_tokens_by_provider = dict(current)
        state.last_day = key
        state.last_today_tokens = sum(current.values())
        return 0

    ledger = state.claimed_today_tokens_by_provider
    if ledger is None:
        # Migration from an aggregate-only state cannot be split safely.  Seed the
        # current provider values rather than guessing and double-crediting history.
        state.claimed_today_tokens_by_provider = dict(current)
        state.last_day = key
        state.last_today_tokens = sum(current.values())
        return 0

    delta = 0
    if state.last_day != key:
        # Daily counters reset at midnight.  Known providers that are absent from the
        # first refresh keep a zero baseline so their usage is counted if they reappear.
        new_ledger = {provider: 0 for provider in ledger}
        for provider, value in current.items():
            new_ledger[provider] = value
            delta += value
        state.claimed_today_tokens_by_provider = new_ledger
    else:
        for provider, value in current.items():
            previous = ledger.get(provider)
            if previous is None:
                # A newly detected provider is seeded, not retroactively credited.
                ledger[provider] = value
                continue
            if value < previous:
                # Rebase only this provider on log truncation/regression.
                ledger[provider] = value
                continue
            delta += value - previous
            ledger[provider] = value

    state.last_day = key
    state.last_today_tokens = sum(current.values())
    state.used_since_install += delta
    return delta


def apply_usage(
    state: GameState, delta: int, api: PokeAPIClient, *, carry_after_graduation: bool = True
) -> list[str]:
    events: list[str] = []
    remaining = max(0, delta)
    while remaining > 0:
        if state.mon is None:
            need = max(0, EGG_HATCH_THRESHOLD - state.egg_usage)
            take = min(remaining, need)
            state.egg_usage += take
            remaining -= take
            if state.egg_usage < EGG_HATCH_THRESHOLD:
                break
            completed_finals = {
                (catch.base_id, (catch.path_ids or [catch.species_id])[-1])
                for catch in state.catches if catch.released_at is None
            }
            hatch = api.hatch(
                minimum_rarity=state.egg_tier,
                shiny_charm=state.shiny_charm_active,
                completed_finals=completed_finals,
            )
            has_growth_boost = any(
                base_id == hatch.base_id for base_id, _ in completed_finals
            )
            state.mon = MonState(
                base_id=hatch.base_id,
                path_ids=hatch.path_ids,
                stage_index=0,
                used_at_stage=0,
                rarity=hatch.rarity,
                is_shiny=hatch.is_shiny,
                nature=hatch.nature,
                has_growth_boost=has_growth_boost,
            )
            state.egg_usage = 0
            state.egg_tier = None
            state.catches.append(CatchRecord(
                species_id=hatch.base_id,
                base_id=hatch.base_id,
                path_ids=hatch.path_ids,
                rarity=hatch.rarity,
                is_shiny=hatch.is_shiny,
                nature=hatch.nature,
                caught_at=datetime.now().astimezone().isoformat(),
            ))
            events.append(f"hatched:{hatch.base_id}")
            continue

        mon = state.mon
        threshold = mon.stage_threshold
        need = max(0, threshold - mon.used_at_stage)
        take = min(remaining, need)
        mon.used_at_stage += take
        remaining -= take
        if mon.used_at_stage < threshold:
            break
        mon.used_at_stage = 0
        if mon.stage_index < len(mon.path_ids) - 1:
            mon.stage_index += 1
            if state.catches:
                state.catches[-1].species_id = mon.current_id
            events.append(f"evolved:{mon.current_id}")
            continue

        # Final form completed: archive it and start a fresh egg. Actual usage carries
        # onward, while Rare Candy discards the excess after graduation.
        events.append(f"graduated:{mon.current_id}")
        state.mon = None
        state.egg_usage = 0
        state.egg_tier = None
        if not carry_after_graduation:
            break
    return events


@dataclass(frozen=True, slots=True)
class RareCandyPlan:
    count: int
    max_count: int
    next_count: int
    completion_count: int
    result_id: int
    graduated: bool
    discarded_xp: int


def plan_rare_candy_use(state: GameState, requested: int) -> RareCandyPlan | None:
    mon = state.mon
    stock = max(0, state.inventory.get("rare_candy", 0))
    if mon is None or not mon.path_ids or stock == 0 or requested <= 0:
        return None
    stage = min(max(0, mon.stage_index), len(mon.path_ids) - 1)
    costs = [
        phase_threshold(mon.rarity, len(mon.path_ids), index, 2 if mon.has_growth_boost else 1)
        for index in range(stage, len(mon.path_ids))
    ]
    completion_count = max(0, sum(costs) - mon.used_at_stage + RARE_CANDY_XP - 1) // RARE_CANDY_XP
    max_count = min(stock, completion_count)
    if max_count == 0:
        return None
    count = min(requested, max_count)
    next_count = (
        max(1, (max(0, costs[0] - mon.used_at_stage) + RARE_CANDY_XP - 1) // RARE_CANDY_XP)
        if stage < len(mon.path_ids) - 1 else 0
    )
    remaining = mon.used_at_stage + count * RARE_CANDY_XP
    result_stage = stage
    graduated = False
    for cost in costs:
        if remaining < cost:
            break
        remaining -= cost
        if result_stage == len(mon.path_ids) - 1:
            graduated = True
            break
        result_stage += 1
    return RareCandyPlan(
        count=count, max_count=max_count, next_count=next_count,
        completion_count=completion_count, result_id=mon.path_ids[result_stage],
        graduated=graduated, discarded_xp=remaining if graduated else 0,
    )


def _record_bag_event(
    state: GameState, kind: str, item: str, count: int = 1, *,
    tokens: int = 0, provider: str = "", window: str = "",
) -> None:
    state.bag_activity = recent_bag_activity(state.bag_activity)
    state.bag_activity.append(BagEvent(
        datetime.now().astimezone().isoformat(), kind, item, count, tokens, provider, window,
    ))


def buy_item(state: GameState, item: str) -> tuple[bool, str]:
    prices = {"rare_candy": RARE_CANDY_PRICE, "mint": MINT_PRICE, "shiny_charm": SHINY_CHARM_PRICE}
    if item not in prices:
        return False, "Unknown item"
    if item == "shiny_charm" and state.shiny_charm_active:
        return False, "Shiny Charm is already active"
    price = prices[item]
    if state.wallet < price:
        return False, "Not enough tokens"
    state.spent_tokens += price
    state.inventory[item] = state.inventory.get(item, 0) + 1
    _record_bag_event(state, "bought", item, tokens=price)
    return True, "Purchased"


def use_item(
    state: GameState, item: str, api: PokeAPIClient, count: int = 1
) -> tuple[bool, str, list[str]]:
    if state.inventory.get(item, 0) <= 0:
        return False, "Item not in bag", []
    if item == "rare_candy":
        if state.mon is None:
            return False, "No Pokemon to use a Rare Candy on", []
        plan = plan_rare_candy_use(state, count)
        if plan is None:
            return False, "Rare Candy unavailable", []
        state.inventory[item] -= plan.count
        events = apply_usage(
            state, plan.count * RARE_CANDY_XP, api, carry_after_graduation=False
        )
        _record_bag_event(state, "used", item, plan.count)
        message = "Rare Candy used" if plan.count == 1 else f"Rare Candy used:{plan.count}"
        return True, message, events
    if item == "mint":
        if state.mon is None:
            return False, "No Pokemon to use a Mint on", []
        import random
        options = [nature for nature in NATURES if nature != state.mon.nature]
        state.mon.nature = random.choice(options or NATURES)
        state.inventory[item] -= 1
        if state.catches:
            state.catches[-1].nature = state.mon.nature
        _record_bag_event(state, "used", item)
        return True, "Nature changed", []
    return False, "Passive items cannot be used", []


def buy_egg(state: GameState, tier: str | None) -> tuple[bool, str]:
    if tier not in (None, "uncommon", "rare"):
        return False, "Egg unavailable"
    if state.mon is None:
        return False, "No Pokemon to release"
    price = egg_price(tier)
    if state.wallet < price:
        return False, "Not enough tokens"
    mon = state.mon
    state.spent_tokens += price
    current = _current_catch(state)
    released_at = datetime.now().astimezone().isoformat()
    reached_path = (mon.path_ids or [mon.base_id])[:max(1, mon.stage_index + 1)]
    # A release keeps reached forms in the Pokédex but never counts as graduation.
    if current is None:
        state.catches.append(CatchRecord(
            mon.current_id, mon.base_id, reached_path, mon.rarity,
            mon.is_shiny, mon.nature, released_at, released_at,
        ))
    else:
        current.path_ids = reached_path
        current.species_id = mon.current_id
        current.released_at = released_at
    state.mon = None
    state.egg_usage = 0
    state.egg_tier = tier
    normalize_representative(state)
    _record_bag_event(state, "bought", f"{tier or 'normal'}_egg", tokens=price)
    return True, "Fresh egg ready"


def apply_limit_rewards(state: GameState, limits: dict[str, Any]) -> list[str]:
    """Grant Rare Candy on a stable below-100 -> 100% limit transition.

    Reset timestamps can drift by a second between otherwise identical Codex
    snapshots, so they must never identify a reward window.  This mirrors the
    upstream edge-triggered map: a capped window remains claimed until a later
    refresh observes it below 100%, which rearms the next cap.
    """

    def reward_key(provider: str, window: Any) -> str:
        identity = getattr(window, "identifier", None) or str(window.label).lower()
        return f"{provider}|{identity}"

    def reward_eligible(window: Any) -> bool:
        label = str(window.label).lower()
        if "spend" in label:
            return False
        duration = getattr(window, "duration_minutes", None)
        if duration is not None:
            return True
        return label in {"5-hour", "weekly"} or "luna reserve" in label

    def previously_claimed(claims: set[str], provider: str, window: Any, key: str) -> bool:
        if key in claims:
            return True
        # Migration from the old reset-timestamp identity.  Suppress at most the
        # currently capped window; once it drops below 100% the legacy key is gone.
        legacy_key = f"{provider}|{window.label}"
        legacy_prefix = legacy_key + "|"
        return legacy_key in claims or any(claim.startswith(legacy_prefix) for claim in claims)

    grants: list[str] = []
    previous_claims = set(state.claimed_limit_windows)
    at_cap: list[tuple[str, Any, str]] = []
    for provider, status in limits.items():
        for window in getattr(status, "windows", []):
            if window.used_percent < 100 or not reward_eligible(window):
                continue
            at_cap.append((provider, window, reward_key(provider, window)))

    if not state.candy_feature_seeded:
        state.candy_feature_seeded = True
        state.claimed_limit_windows = sorted(key for _, _, key in at_cap)
        return []

    active_claims = {
        key
        for provider, window, key in at_cap
        if previously_claimed(previous_claims, provider, window, key)
    }
    for provider, window, key in at_cap:
        if key in active_claims:
            continue
        duration = getattr(window, "duration_minutes", None)
        weekly = (
            (duration is not None and duration > 1_440)
            or "week" in window.label.lower()
            or "luna reserve" in window.label.lower()
        )
        count = 5 if weekly else 1
        state.inventory["rare_candy"] = state.inventory.get("rare_candy", 0) + count
        _record_bag_event(state, "received", "rare_candy", count, provider=provider, window=window.label)
        active_claims.add(key)
        grants.append(f"candy:{count}:{provider}:{window.label}")
    state.claimed_limit_windows = sorted(key for _, _, key in at_cap)
    return grants
