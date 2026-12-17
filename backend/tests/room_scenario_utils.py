"""Shared constants, small helpers and readable records for the formal room harness.

Extracted from ``room_scenario_support.py`` so that the main fixture module stays
within a reviewable size.  Pure helpers only; no room manager or HTTP state.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]  # backend/

#: 设计/18、/23 场景使用的固定经济纪元（与旧夹具 D0 / T_OPEN 一致）。
EPOCH = datetime(2026, 12, 17, 9, 0, 0, tzinfo=timezone.utc)
#: 旧场景中常用的“日”刻度：D0、D1 ...（UTC 09:00）。
DAY = 86_400

_REAL_DATA_PATHS = (
    ROOT / "data",
    ROOT / "global_studio.db",
    ROOT / "ifrontier.db",
)
_RECORD_DIR = ROOT.parent / "pytest-tmp-check" / "room-records"
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)

_LEGACY_EVENT_NAMES = {
    "NEWS_CARD_CREATED": "news.card_created",
    "NEWS_VARIANT_EMITTED": "news.variant_emitted",
    "NEWS_DELIVERED": "news.delivered",
    "NEWS_BROADCASTED": "news.broadcasted",
    "CONTRACT_ACTIVATED": "contract.activated",
    "CONTRACT_RULE_EXECUTED": "contract.rule_executed",
    "CONTRACT_SETTLED": "contract.settled",
}

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def day(n: int, *, hour: int = 9, minute: int = 0) -> str:
    """UTC ISO timestamp ``n`` days after EPOCH (old scenario fixtures' ``day``)."""

    return (EPOCH + timedelta(days=n, hours=hour - 9, minutes=minute)).isoformat()


def parse_dt(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(value: datetime | str) -> str:
    return parse_dt(value).isoformat()


def normalize_actor(actor: str) -> str:
    raw = str(actor or "").strip().lower()
    if not raw:
        raise ValueError("actor is required")
    if ":" not in raw:
        return f"user:{raw}"
    return raw


def event_member(event_type: object) -> str:
    """Normalize both ``contract.settled`` and ``EventType.CONTRACT_SETTLED``."""

    text = str(event_type or "")
    for member, legacy in _LEGACY_EVENT_NAMES.items():
        if text == legacy:
            return member
    if text.startswith("EventType."):
        return text.rsplit(".", 1)[-1]
    if "." in text:
        return text.rsplit(".", 1)[-1]
    return text


def event_key(value: object) -> str:
    """Case/format-insensitive key for event-type matching.

    ``EventType.CONTRACT_RULE_EXECUTED``, ``CONTRACT_RULE_EXECUTED`` and
    ``contract.rule_executed`` all map to ``contract_rule_executed``; likewise
    ``attestation.service_registered`` and its enum spelling match.
    """

    text = str(value or "").strip()
    if text.startswith("EventType."):
        text = text[len("EventType.") :]
    return text.replace(".", "_").lower()


def default_game_settings(
    *,
    epoch: datetime = EPOCH,
    seconds_per_game_day: int = DAY,
    speed: float = 1.0,
) -> dict[str, Any]:
    """Room-level clock settings written at room creation.

    The room clock is enabled and anchored at (real=EPOCH, logical=EPOCH) so
    that logical time is fully controlled by test code through persisted
    anchors / ``IF_GAME_NOW_UTC``.  Production code reads these through
    ``services.game_time`` exactly as it does for a real accelerated room.
    """

    anchor = epoch.isoformat()
    return {
        "game_time_enabled": True,
        "game_epoch_utc": anchor,
        "seconds_per_game_day": int(seconds_per_game_day),
        "time_speed_multiplier": float(speed),
        "holiday_every_days": 0,
        "holiday_length_days": 0,
        "game_time_paused": False,
        "game_clock_anchor_real_utc": anchor,
        "game_clock_anchor_logical_utc": anchor,
        "game_clock_anchor_speed_multiplier": float(speed),
    }


def snapshot_real_data() -> dict[str, tuple[int, int]]:
    """Metadata snapshot of the real room data; used to prove isolation."""

    out: dict[str, tuple[int, int]] = {}
    for path in _REAL_DATA_PATHS:
        if path.is_dir():
            for file in sorted(path.rglob("*")):
                if file.is_file():
                    try:
                        st = file.stat()
                    except OSError:
                        continue
                    out[str(file.relative_to(ROOT))] = (int(st.st_size), int(st.st_mtime_ns))
        elif path.exists():
            try:
                st = path.stat()
            except OSError:
                continue
            out[str(path.relative_to(ROOT))] = (int(st.st_size), int(st.st_mtime_ns))
    return out


def diff_snapshots(
    before: Mapping[str, tuple[int, int]], after: Mapping[str, tuple[int, int]]
) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(key for key in set(before) & set(after) if before[key] != after[key])
    return {"added": added, "removed": removed, "changed": changed}


def _noop_lifespan(_app):
    @asynccontextmanager
    async def _ctx():
        yield

    return _ctx()


# ---------------------------------------------------------------------------
# Readable record (设计/23 §4: 每条场景保留一份可读记录)
# ---------------------------------------------------------------------------


@dataclass
class RecordStep:
    logical_at: str
    channel: str  # "player" | "service" | "system" | "observe"
    actor: str
    action: str
    via: str
    result: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


class ReadableRecord:
    """Collects attributed steps plus real ledger/event snapshots."""

    def __init__(self, env: "RoomTestEnv", *, name: str, room: str) -> None:
        self.env = env
        self.name = name
        self.room = room
        self.steps: list[RecordStep] = []
        self.extras: dict[str, Any] = {}
        self.saved_paths: dict[str, str] | None = None

    def step(
        self,
        *,
        actor: str,
        action: str,
        via: str,
        channel: str = "player",
        logical_at: datetime | str | None = None,
        result: Any = "",
        detail: Mapping[str, Any] | None = None,
    ) -> RecordStep:
        when = (
            iso(logical_at)
            if logical_at is not None
            else str(self.env.clock_state(self.room)["logical_now_utc"])
        )
        entry = RecordStep(
            logical_at=when,
            channel=channel,
            actor=str(actor),
            action=str(action),
            via=str(via),
            result="" if result is None else str(result),
            detail=dict(detail or {}),
        )
        self.steps.append(entry)
        return entry

    def extra(self, key: str, value: Any) -> None:
        self.extras[str(key)] = value

    def save(self, *, output_dir: Path | None = None) -> dict[str, str]:
        out_dir = Path(output_dir) if output_dir is not None else _RECORD_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        state = self.env.room_state(self.room)
        payload = {
            "name": self.name,
            "room_id": self.room,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "via_note": (
                "经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。"
                "受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。"
            ),
            "steps": [
                {
                    "logical_at": s.logical_at,
                    "channel": s.channel,
                    "actor": s.actor,
                    "action": s.action,
                    "via": s.via,
                    "result": s.result,
                    "detail": s.detail,
                }
                for s in self.steps
            ],
            "state": state,
            "extras": self.extras,
        }
        md_path = out_dir / f"{self.name}.md"
        json_path = out_dir / f"{self.name}.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        md_path.write_text(self._render_markdown(payload), encoding="utf-8")
        self.saved_paths = {"markdown": str(md_path), "json": str(json_path)}
        return dict(self.saved_paths)

    @staticmethod
    def _cell(value: Any) -> str:
        text = "" if value is None else str(value)
        return text.replace("|", "\\|").replace("\n", "<br>")

    def _render_markdown(self, payload: Mapping[str, Any]) -> str:
        lines: list[str] = []
        lines.append(f"# 正式房间验收记录：{self.name}")
        lines.append("")
        lines.append(f"- 房间：`{self.room}`（隔离临时目录）")
        lines.append(f"- 生成时间：{payload['generated_at']}")
        lines.append(f"- 驱动方式：{payload['via_note']}")
        lines.append("")
        lines.append("## 一、局内动作与自动动作")
        lines.append("")
        lines.append("| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for index, step in enumerate(payload["steps"], start=1):
            lines.append(
                "| {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    index,
                    self._cell(step["logical_at"]),
                    self._cell(step["channel"]),
                    self._cell(step["actor"]),
                    self._cell(step["action"]),
                    self._cell(step["via"]),
                    self._cell(step["result"]),
                    self._cell(json.dumps(step["detail"], ensure_ascii=False, default=str) if step["detail"] else ""),
                )
            )
        lines.append("")
        for key, value in payload["extras"].items():
            lines.append(f"## {key}")
            lines.append("")
            if isinstance(value, str):
                lines.append(value)
            else:
                lines.append("```json")
                lines.append(json.dumps(value, ensure_ascii=False, indent=2, default=str))
                lines.append("```")
            lines.append("")
        state = payload["state"]
        lines.append("## 账本与账户（真实 SQLite）")
        lines.append("")
        lines.append("| 账户 | 类型 | 现金 |")
        lines.append("|---|---|---|")
        for row in state.get("accounts", []):
            lines.append(f"| {self._cell(row['account_id'])} | {self._cell(row['owner_type'])} | {row['cash']} |")
        lines.append("")
        lines.append("## 分录（真实 SQLite）")
        lines.append("")
        lines.append("| 时间 | 账户 | 资产 | 数量 | 事件 |")
        lines.append("|---|---|---|---|---|")
        for row in state.get("ledger", []):
            lines.append(
                f"| {self._cell(row['created_at'])} | {self._cell(row['account_id'])} | "
                f"{self._cell(row['asset_type'])} | {row['delta']} | {self._cell(row['event_id'])} |"
            )
        lines.append("")
        lines.append("## 事件（真实 SQLite）")
        lines.append("")
        lines.append("| 时间 | 类型 | 合约 | 载荷摘要 |")
        lines.append("|---|---|---|---|")
        for row in state.get("events", []):
            lines.append(
                f"| {self._cell(row['occurred_at'])} | {self._cell(row['event_type'])} | "
                f"{self._cell(row.get('contract_id') or '')} | {self._cell(row.get('payload_digest', ''))} |"
            )
        lines.append("")
        lines.append("## 数据表计数")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(state.get("tables", {}), ensure_ascii=False, indent=2, sort_keys=True))
        lines.append("```")
        lines.append("")
        return "\n".join(lines)


__all__ = [
    "DAY",
    "EPOCH",
    "ReadableRecord",
    "RecordStep",
    "_FAR_FUTURE",
    "_RECORD_DIR",
    "_REAL_DATA_PATHS",
    "_noop_lifespan",
    "day",
    "default_game_settings",
    "diff_snapshots",
    "event_key",
    "event_member",
    "iso",
    "normalize_actor",
    "parse_dt",
    "snapshot_real_data",
]
