"""账号与额度相关的数据模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    """返回 UTC ISO8601 时间字符串。"""
    return datetime.now(timezone.utc).isoformat()


@dataclass
class PeriodQuota:
    """单一周期（周 / 月）额度。

    说明：
    - 周额度接口（format=credits）通常只给 usage_percent，不给绝对 used/limit
    - 月额度接口（默认 /v1/billing）给 used + monthlyLimit 绝对值
    """

    period_type: str = ""  # weekly | monthly | unknown
    used: float | None = None
    limit: float | None = None
    remaining: float | None = None
    # 已用百分比 0–100；优先用服务端 creditUsagePercent，否则 used/limit 推算
    used_percent: float | None = None
    remaining_percent: float | None = None
    period_start: str | None = None
    period_end: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PeriodQuota":
        if not data:
            return cls()
        return cls(
            period_type=str(data.get("period_type") or ""),
            used=_maybe_float(data.get("used")),
            limit=_maybe_float(data.get("limit")),
            remaining=_maybe_float(data.get("remaining")),
            used_percent=_maybe_float(data.get("used_percent")),
            remaining_percent=_maybe_float(data.get("remaining_percent")),
            period_start=data.get("period_start"),
            period_end=data.get("period_end"),
        )

    def has_quota_data(self) -> bool:
        """是否已拿到有效额度数据（含「用量为 0」）。

        注意：必须用 is not None 判断，不能用 truthiness，否则 0 会被当成无数据。
        """
        return (
            self.used_percent is not None
            or self.remaining_percent is not None
            or self.used is not None
            or self.limit is not None
        )

    def ensure_percents(self) -> None:
        """在缺少百分比时用 used/limit 回填；互推 remaining。

        边界：
        - used=0 / used_percent=0 是合法值，必须保留
        - limit=0 时无法算百分比，保持 None，展示绝对值
        """
        if self.used is not None and self.limit is not None:
            if self.remaining is None:
                self.remaining = self.limit - self.used
            if self.used_percent is None and self.limit > 0:
                self.used_percent = max(0.0, min(100.0, 100.0 * float(self.used) / float(self.limit)))
            elif self.used_percent is None and self.limit == 0 and self.used == 0:
                # 上限与已用都是 0：视为 0% 已用，避免 UI 画空白杠
                self.used_percent = 0.0
        if self.used_percent is not None and self.remaining_percent is None:
            self.remaining_percent = max(0.0, min(100.0, 100.0 - float(self.used_percent)))
        if self.remaining_percent is not None and self.used_percent is None:
            self.used_percent = max(0.0, min(100.0, 100.0 - float(self.remaining_percent)))

    def format_bar(self, width: int = 10) -> str:
        """按已用百分比画进度条；0% 画全空条，不是「—」。"""
        pct = self.used_percent
        if pct is None:
            return "─" * width
        ratio = max(0.0, min(1.0, float(pct) / 100.0))
        filled = int(round(ratio * width))
        # 0% 时 filled=0，应得到全 ░，表示「已拉取且未使用」
        return "█" * filled + "░" * (width - filled)

    def format_short(self) -> str:
        """表格用短摘要，含百分比。"""
        self.ensure_percents()
        if not self.has_quota_data():
            return "—"
        bar = self.format_bar(8)
        parts: list[str] = [bar]
        if self.used_percent is not None:
            parts.append(f"已用{_fmt_pct(self.used_percent)}")
        if self.remaining_percent is not None:
            parts.append(f"剩{_fmt_pct(self.remaining_percent)}")
        if self.used is not None or self.limit is not None:
            parts.append(f"{_fmt_num(self.used)}/{_fmt_num(self.limit)}")
        return " ".join(parts)

    def format_detail(self, label: str) -> str:
        """详情行，如「周额度: 已用 91% · 剩余 9% · 重置 07-15」。"""
        self.ensure_percents()
        if not self.has_quota_data():
            return f"{label}: —"
        segs: list[str] = []
        if self.used_percent is not None:
            segs.append(f"已用 {_fmt_pct(self.used_percent)}")
        if self.remaining_percent is not None:
            segs.append(f"剩余 {_fmt_pct(self.remaining_percent)}")
        if self.used is not None or self.limit is not None:
            segs.append(f"{_fmt_num(self.used)}/{_fmt_num(self.limit)}")
            if self.remaining is not None:
                segs.append(f"剩 {_fmt_num(self.remaining)}")
        bar = self.format_bar(12)
        reset = _short_date(self.period_end)
        extra = f" · 重置 {reset}" if reset != "?" else ""
        return f"{label}: {bar} {' · '.join(segs)}{extra}"


@dataclass
class QuotaInfo:
    """账号额度快照（周 + 月）。

    数据来源（cli-chat-proxy）：
    - 周：GET /v1/billing?format=credits  → creditUsagePercent + currentPeriod(WEEKLY)
    - 月：GET /v1/billing               → monthlyLimit + used + 自然月周期
    """

    weekly: PeriodQuota = field(default_factory=lambda: PeriodQuota(period_type="weekly"))
    monthly: PeriodQuota = field(default_factory=lambda: PeriodQuota(period_type="monthly"))
    prepaid_balance: float | None = None
    on_demand_cap: float | None = None
    on_demand_used: float | None = None
    product_usage: list[dict[str, Any]] = field(default_factory=list)
    is_unified: bool | None = None
    fetched_at: str | None = None
    error: str | None = None

    # ---- 兼容旧字段（仅月额度时代） ----
    @property
    def monthly_limit(self) -> float | None:
        return self.monthly.limit

    @property
    def used(self) -> float | None:
        return self.monthly.used

    @property
    def remaining(self) -> float | None:
        return self.monthly.remaining

    def to_dict(self) -> dict[str, Any]:
        return {
            "weekly": self.weekly.to_dict(),
            "monthly": self.monthly.to_dict(),
            "prepaid_balance": self.prepaid_balance,
            "on_demand_cap": self.on_demand_cap,
            "on_demand_used": self.on_demand_used,
            "product_usage": self.product_usage,
            "is_unified": self.is_unified,
            "fetched_at": self.fetched_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "QuotaInfo":
        if not data:
            return cls()
        # 新结构
        if "weekly" in data or "monthly" in data:
            q = cls(
                weekly=PeriodQuota.from_dict(data.get("weekly")),
                monthly=PeriodQuota.from_dict(data.get("monthly")),
                prepaid_balance=_maybe_float(data.get("prepaid_balance")),
                on_demand_cap=_maybe_float(data.get("on_demand_cap")),
                on_demand_used=_maybe_float(data.get("on_demand_used")),
                product_usage=list(data.get("product_usage") or []),
                is_unified=data.get("is_unified"),
                fetched_at=data.get("fetched_at"),
                error=data.get("error"),
            )
            q.weekly.ensure_percents()
            q.monthly.ensure_percents()
            return q
        # 旧结构兼容：只有 monthly_limit / used
        monthly = PeriodQuota(
            period_type="monthly",
            used=_maybe_float(data.get("used")),
            limit=_maybe_float(data.get("monthly_limit")),
            remaining=_maybe_float(data.get("remaining")),
            period_start=data.get("period_start"),
            period_end=data.get("period_end"),
        )
        monthly.ensure_percents()
        return cls(
            monthly=monthly,
            on_demand_cap=_maybe_float(data.get("on_demand_cap")),
            fetched_at=data.get("fetched_at"),
            error=data.get("error"),
        )

    def format_summary(self) -> str:
        """人类可读摘要（周 + 月 + 百分比）。"""
        if self.error and not self.weekly.has_quota_data() and not self.monthly.has_quota_data():
            return f"错误: {self.error}"
        w = self.weekly.format_detail("周")
        m = self.monthly.format_detail("月")
        if not self.weekly.has_quota_data() and not self.monthly.has_quota_data():
            return "未拉取"
        return f"{w}  |  {m}"

    def format_compact_weekly(self) -> str:
        return self.weekly.format_short()

    def format_compact_monthly(self) -> str:
        return self.monthly.format_short()


@dataclass
class Account:
    """已托管账号。

    kind:
      - oauth: 官方 Grok 登录（auth_blob → ~/.grok/auth.json）
      - api:   第三方 OpenAI 兼容接口（base_url + api_key → config.toml 覆盖）
    """

    id: str
    email: str
    alias: str = ""
    user_id: str = ""
    team_id: str = ""
    scope_key: str = ""
    auth_blob: dict[str, Any] = field(default_factory=dict)
    # oauth | api
    kind: str = "oauth"
    base_url: str = ""
    api_key: str = ""
    # 上游 model id（如 grok-4.5 / gpt-4o）；空则用 config 当前 default
    default_model: str = ""
    api_backend: str = "chat_completions"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    last_switched_at: str | None = None
    last_quota: QuotaInfo = field(default_factory=QuotaInfo)

    def is_api(self) -> bool:
        return (self.kind or "oauth").lower() == "api"

    def is_oauth(self) -> bool:
        return not self.is_api()

    def display_name(self) -> str:
        """列表展示名：优先别名，否则邮箱/host。"""
        if self.alias and self.email:
            return f"{self.alias} <{self.email}>"
        if self.alias:
            return self.alias
        if self.email:
            return self.email
        if self.is_api() and self.base_url:
            return f"api:{self.base_url}"
        return self.id

    def api_key_hint(self) -> str:
        key = self.api_key or ""
        if len(key) <= 8:
            return "***" if key else "-"
        return f"{key[:4]}…{key[-4:]}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "alias": self.alias,
            "user_id": self.user_id,
            "team_id": self.team_id,
            "scope_key": self.scope_key,
            "auth_blob": self.auth_blob,
            "kind": self.kind or "oauth",
            "base_url": self.base_url,
            "api_key": self.api_key,
            "default_model": self.default_model,
            "api_backend": self.api_backend,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_switched_at": self.last_switched_at,
            "last_quota": self.last_quota.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Account":
        kind = str(data.get("kind") or "oauth").lower()
        if kind not in ("oauth", "api"):
            kind = "oauth"
        return cls(
            id=str(data["id"]),
            email=str(data.get("email") or ""),
            alias=str(data.get("alias") or ""),
            user_id=str(data.get("user_id") or ""),
            team_id=str(data.get("team_id") or ""),
            scope_key=str(data.get("scope_key") or ""),
            auth_blob=dict(data.get("auth_blob") or {}),
            kind=kind,
            base_url=str(data.get("base_url") or ""),
            api_key=str(data.get("api_key") or ""),
            default_model=str(data.get("default_model") or ""),
            api_backend=str(data.get("api_backend") or "chat_completions"),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
            last_switched_at=data.get("last_switched_at"),
            last_quota=QuotaInfo.from_dict(data.get("last_quota")),
        )


def _maybe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_num(value: float | None) -> str:
    if value is None:
        return "?"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    return f"{value:,.2f}"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "?"
    # 整数百分比更干净；有小数则保留 1 位
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))}%"
    return f"{value:.1f}%"


def _short_date(value: str | None) -> str:
    if not value:
        return "?"
    # 2026-07-15T07:45:56... → 07-15
    try:
        return value[5:10]
    except Exception:
        return value[:10]
