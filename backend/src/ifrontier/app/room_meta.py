import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

class NewsStoreChainTreeNode(BaseModel):
    node_id: str
    kind: str
    text: str = ""
    scheduled_delay_seconds: int = 0
    activation_prob: float = 1.0
    symbols: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    truth_payload: Dict[str, Any] = Field(default_factory=dict)
    parent_node_id: Optional[str] = None


class RoomNewsStoreItemConfig(BaseModel):
    kind: str
    price_cash: float = 0.0
    description: str = ""
    requires_symbols: bool = False
    trigger_mode: str = "IMMEDIATE"
    tags: List[str] = Field(default_factory=list)
    rarity: str = "COMMON"
    chain_kind: Optional[str] = None
    chain_defaults: Dict[str, Any] = Field(default_factory=dict)
    chain_tree: List[NewsStoreChainTreeNode] = Field(default_factory=list)
    enabled: bool = True


class RoomGameSettings(BaseModel):
    time_limit_seconds: Optional[int] = None
    ultimate_owner_threshold: Optional[float] = None
    mass_bankruptcy_mode: Optional[bool] = None
    min_active_players: Optional[int] = None
    scenario_id: Optional[str] = None
    ai_simulation_mode: Optional[bool] = None
    small_news_interval_seconds: Optional[int] = None
    chain_interval_seconds: Optional[int] = None
    # 房间级游戏时间覆盖（测试用时间加速，不影响其他房间）
    game_time_enabled: Optional[bool] = None
    game_epoch_utc: Optional[str] = None
    seconds_per_game_day: Optional[int] = None
    time_speed_multiplier: Optional[float] = None
    trading_ratio: Optional[float] = None
    closing_buffer_ratio: Optional[float] = None
    holiday_every_days: Optional[int] = None
    holiday_length_days: Optional[int] = None
    game_time_paused: Optional[bool] = None
    game_clock_anchor_real_utc: Optional[str] = None
    game_clock_anchor_logical_utc: Optional[str] = None
    game_clock_anchor_speed_multiplier: Optional[float] = None
    news_store_items: List[RoomNewsStoreItemConfig] = Field(default_factory=list)
    # Formal onboarding is server-authoritative.  ``onboarding_mode`` defaults
    # to "draw" (server-side lot); "choose" is an explicit room rule that lets
    # the client pick only from ``onboarding_allowed_castes``.  Weights default
    # to the server's 0.1 ELITE / 0.3 MIDDLE / 0.6 WORKING odds.
    onboarding_mode: Optional[str] = None
    onboarding_allowed_castes: Optional[List[str]] = None
    onboarding_caste_weights: Optional[Dict[str, float]] = None

    @field_validator("onboarding_mode")
    @classmethod
    def _validate_onboarding_mode(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        mode = str(value).strip().lower()
        if mode not in ("draw", "choose"):
            raise ValueError("onboarding_mode must be 'draw' or 'choose'")
        return mode

    @field_validator("onboarding_allowed_castes")
    @classmethod
    def _validate_onboarding_allowed_castes(cls, value: Any) -> Optional[List[str]]:
        if value is None:
            return None
        from ifrontier.domain.players.caste import get_caste_config

        normalized: List[str] = []
        seen: set[str] = set()
        for item in value:
            cid = str(item or "").strip().upper()
            if not cid or get_caste_config(cid) is None:
                raise ValueError(f"unknown caste in onboarding_allowed_castes: {item!r}")
            if cid not in seen:
                seen.add(cid)
                normalized.append(cid)
        if not normalized:
            raise ValueError("onboarding_allowed_castes must not be empty")
        return normalized

    @field_validator("onboarding_caste_weights")
    @classmethod
    def _validate_onboarding_caste_weights(cls, value: Any) -> Optional[Dict[str, float]]:
        if value is None:
            return None
        from ifrontier.domain.players.caste import get_caste_config

        normalized: Dict[str, float] = {}
        for raw_key, raw_weight in value.items():
            cid = str(raw_key or "").strip().upper()
            if not cid or get_caste_config(cid) is None:
                raise ValueError(f"unknown caste in onboarding_caste_weights: {raw_key!r}")
            try:
                weight = float(raw_weight)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"invalid onboarding weight for {raw_key!r}: {raw_weight!r}"
                ) from exc
            if not math.isfinite(weight) or weight < 0:
                raise ValueError(
                    f"onboarding weight for {raw_key!r} must be finite and >= 0"
                )
            normalized[cid] = weight
        if not normalized or sum(normalized.values()) <= 0:
            raise ValueError("onboarding_caste_weights needs at least one positive weight")
        return normalized

    @model_validator(mode="after")
    def _validate_onboarding_policy(self) -> "RoomGameSettings":
        from ifrontier.domain.players.caste import DEFAULT_CASTE_IDS

        if self.onboarding_mode == "choose" and not self.onboarding_allowed_castes:
            raise ValueError("onboarding_mode='choose' requires onboarding_allowed_castes")
        allowed = list(self.onboarding_allowed_castes or DEFAULT_CASTE_IDS)
        if self.onboarding_caste_weights is not None:
            unknown = sorted(set(self.onboarding_caste_weights) - set(allowed))
            if unknown:
                raise ValueError(
                    "onboarding_caste_weights keys must be within onboarding_allowed_castes; "
                    f"unexpected: {unknown}"
                )
            if sum(self.onboarding_caste_weights.get(cid, 0.0) for cid in allowed) <= 0:
                raise ValueError(
                    "onboarding_caste_weights for allowed castes must sum to > 0"
                )
        return self


class RoomMeta(BaseModel):
    room_id: str
    name: str
    player_id: str
    created_at: str
    updated_at: str
    game_started_at: Optional[str] = None
    game_settings: RoomGameSettings = Field(default_factory=RoomGameSettings)

def get_data_root() -> Path:
    """Room data root; tests set ``IF_ROOM_DATA_ROOT`` to a temp directory."""

    override = (os.environ.get("IF_ROOM_DATA_ROOT") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "data"


def get_rooms_dir() -> Path:
    return get_data_root() / "rooms"

def get_legacy_db_path() -> Path:
    return get_data_root() / "ledger.db"

def get_room_meta_path(room_id: str) -> Path:
    if room_id == "default":
        return get_data_root() / "meta.json"
    return get_rooms_dir() / room_id / "meta.json"

def room_exists(room_id: str) -> bool:
    if room_id == "default":
        return get_legacy_db_path().exists() or get_room_meta_path("default").exists()
    room_dir = get_rooms_dir() / room_id
    return room_dir.exists() and room_dir.is_dir() and ((room_dir / "ledger.db").exists() or (room_dir / "meta.json").exists())

def _merge_room_game_settings(current: RoomGameSettings, updates: Dict[str, Any] | RoomGameSettings | None) -> RoomGameSettings:
    if updates is None:
        return current
    if isinstance(updates, RoomGameSettings):
        payload = updates.model_dump(exclude_none=True)
    elif isinstance(updates, dict):
        payload = {k: v for k, v in updates.items() if v is not None}
    else:
        payload = {}
    if not payload:
        return current
    merged = current.model_dump()
    merged.update(payload)
    return RoomGameSettings(**merged)

def load_room_meta(room_id: str) -> Optional[RoomMeta]:
    meta_path = get_room_meta_path(room_id)
    if not meta_path.exists():
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return RoomMeta(**json.load(f))
    except Exception:
        return None

def create_or_update_room_meta(
    room_id: str,
    player_id: str,
    name: Optional[str] = None,
    *,
    game_settings: Dict[str, Any] | RoomGameSettings | None = None,
    ensure_game_started: bool = False,
) -> RoomMeta:
    meta_path = get_room_meta_path(room_id)
    now = datetime.now(timezone.utc).isoformat()
    
    if meta_path.exists():
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            meta = RoomMeta(**data)
            if name is not None:
                meta.name = name
            meta.updated_at = now
        except Exception:
            meta = RoomMeta(room_id=room_id, name=name or room_id, player_id=player_id, created_at=now, updated_at=now)
    else:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta = RoomMeta(room_id=room_id, name=name or room_id, player_id=player_id, created_at=now, updated_at=now)

    if ensure_game_started and not meta.game_started_at:
        meta.game_started_at = now

    if game_settings is not None:
        if isinstance(game_settings, RoomGameSettings):
            updates_payload = game_settings.model_dump(exclude_none=True)
        elif isinstance(game_settings, dict):
            updates_payload = {k: v for k, v in game_settings.items() if v is not None}
        else:
            updates_payload = {}
        old_speed = meta.game_settings.time_speed_multiplier
        new_speed = updates_payload.get("time_speed_multiplier")
        if (
            new_speed is not None
            and old_speed is not None
            and float(new_speed) != float(old_speed)
            and "game_clock_anchor_logical_utc" not in updates_payload
        ):
            try:
                from ifrontier.services.game_time import compute_clock_rebase

                rebase = compute_clock_rebase(room_id, new_speed=float(new_speed))
                if rebase:
                    updates_payload.update(rebase)
            except Exception:
                pass
        meta.game_settings = _merge_room_game_settings(meta.game_settings, updates_payload)
    
    with open(meta_path, "w", encoding="utf-8") as f:
        f.write(meta.model_dump_json())

    # 使房间时间覆盖缓存失效，确保新设置立即生效
    try:
        from ifrontier.services.game_time import _refresh_room_override_cache
        _refresh_room_override_cache(room_id)
    except Exception:
        pass
    
    return meta

def get_local_rooms() -> List[RoomMeta]:
    rooms = []
    
    # Check legacy default
    legacy_db = get_legacy_db_path()
    legacy_meta = get_room_meta_path("default")
    if legacy_db.exists():
        if legacy_meta.exists():
            try:
                with open(legacy_meta, "r", encoding="utf-8") as f:
                    rooms.append(RoomMeta(**json.load(f)))
            except Exception:
                rooms.append(RoomMeta(room_id="default", name="Legacy Save", player_id="UNKNOWN", created_at="", updated_at=""))
        else:
            rooms.append(RoomMeta(room_id="default", name="Legacy Save", player_id="UNKNOWN", created_at="", updated_at=""))

    rooms_dir = get_rooms_dir()
    if rooms_dir.exists():
        for room_path in rooms_dir.iterdir():
            if room_path.is_dir() and (room_path / "ledger.db").exists():
                meta_file = room_path / "meta.json"
                if meta_file.exists():
                    try:
                        with open(meta_file, "r", encoding="utf-8") as f:
                            rooms.append(RoomMeta(**json.load(f)))
                    except Exception:
                        rooms.append(RoomMeta(room_id=room_path.name, name=room_path.name, player_id="UNKNOWN", created_at="", updated_at=""))
                else:
                    rooms.append(RoomMeta(room_id=room_path.name, name=room_path.name, player_id="UNKNOWN", created_at="", updated_at=""))

    # Sort by updated_at descending
    rooms.sort(key=lambda x: x.updated_at, reverse=True)
    return rooms
