"""查询 Grok CLI 周/月额度。

数据源（与官方 /usage 面板一致）：
- 周额度：GET {base}/v1/billing?format=credits
  → creditUsagePercent、currentPeriod(USAGE_PERIOD_TYPE_WEEKLY)、productUsage
- 月额度：GET {base}/v1/billing
  → monthlyLimit、used、自然月 billingPeriodStart/End

必须带 x-grok-client-version 等头时部分环境更稳定；
format=credits 才返回周百分比，默认路径只返回月绝对值。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from .models import PeriodQuota, QuotaInfo, utc_now_iso
from .paths import DEFAULT_BILLING_URL


class BillingError(RuntimeError):
    """额度查询失败。"""


def fetch_quota(access_token: str, *, url: str = DEFAULT_BILLING_URL) -> QuotaInfo:
    """并行拉取周额度 + 月额度并合并。"""
    weekly_url = _with_query(url, format="credits")
    monthly_url = url  # 默认即月额度视图

    def _get(u: str) -> dict[str, Any] | Exception:
        try:
            return _http_get_json(u, access_token)
        except Exception as exc:  # noqa: BLE001 — 单路失败不拖垮另一路
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_w = pool.submit(_get, weekly_url)
        fut_m = pool.submit(_get, monthly_url)
        weekly_raw = fut_w.result()
        monthly_raw = fut_m.result()

    errors: list[str] = []
    weekly_cfg: dict[str, Any] = {}
    monthly_cfg: dict[str, Any] = {}

    if isinstance(weekly_raw, Exception):
        errors.append(f"周额度: {weekly_raw}")
    else:
        cfg = weekly_raw.get("config") if isinstance(weekly_raw, dict) else None
        if isinstance(cfg, dict):
            weekly_cfg = cfg
        else:
            errors.append("周额度: 响应缺少 config")

    if isinstance(monthly_raw, Exception):
        errors.append(f"月额度: {monthly_raw}")
    else:
        cfg = monthly_raw.get("config") if isinstance(monthly_raw, dict) else None
        if isinstance(cfg, dict):
            monthly_cfg = cfg
        else:
            errors.append("月额度: 响应缺少 config")

    if not weekly_cfg and not monthly_cfg:
        return QuotaInfo(error="; ".join(errors) or "额度查询失败", fetched_at=utc_now_iso())

    info = merge_billing_configs(weekly_cfg, monthly_cfg)
    if errors:
        # 部分成功时仍返回数据，把错误记在 error 里供状态栏提示
        info.error = "; ".join(errors)
    return info


def merge_billing_configs(
    weekly_cfg: dict[str, Any],
    monthly_cfg: dict[str, Any],
) -> QuotaInfo:
    """把周/月两份 config 合并为 QuotaInfo。"""
    weekly = PeriodQuota(period_type="weekly")
    monthly = PeriodQuota(period_type="monthly")

    # ---- 周：优先 creditUsagePercent + currentPeriod ----
    # 注意：用量为 0 时服务端常省略 creditUsagePercent 字段（不是 null），
    # 只要 credits 视图成功返回 currentPeriod / isUnifiedBillingUser，就应视为 0%。
    if weekly_cfg:
        period = weekly_cfg.get("currentPeriod") if isinstance(weekly_cfg.get("currentPeriod"), dict) else {}
        ptype = str(period.get("type") or "")
        if "WEEKLY" in ptype.upper():
            weekly.period_type = "weekly"
        elif "MONTHLY" in ptype.upper():
            # 极少数账号 currentPeriod 可能是月；仍写入 weekly 槽并标注
            weekly.period_type = "monthly"

        weekly.period_start = period.get("start") or weekly_cfg.get("billingPeriodStart")
        weekly.period_end = period.get("end") or weekly_cfg.get("billingPeriodEnd")

        # 显式 0 与缺省字段都要落到 0，不能显示成「—」
        if "creditUsagePercent" in weekly_cfg:
            weekly.used_percent = _maybe_float(weekly_cfg.get("creditUsagePercent")) or 0.0
        elif period or weekly_cfg.get("isUnifiedBillingUser") is not None:
            weekly.used_percent = 0.0

        # 若 credits 视图意外带了绝对值也解析（0 也是合法值）
        if "used" in weekly_cfg:
            weekly.used = _money_val(weekly_cfg.get("used"))
            if weekly.used is None:
                weekly.used = 0.0
        if "monthlyLimit" in weekly_cfg:
            weekly.limit = _money_val(weekly_cfg.get("monthlyLimit"))
        weekly.ensure_percents()

    # ---- 月：monthlyLimit + used ----
    src_m = monthly_cfg or {}
    # 若月接口为空，但周接口带了 monthly 字段，兜底用周接口
    if not src_m and weekly_cfg.get("monthlyLimit") is not None:
        src_m = weekly_cfg
    if src_m:
        monthly.limit = _money_val(src_m.get("monthlyLimit"))
        # used 缺省且有上限时按 0 处理（新号 / 尚未产生账单用量）
        if "used" in src_m:
            monthly.used = _money_val(src_m.get("used"))
            if monthly.used is None:
                monthly.used = 0.0
        elif monthly.limit is not None:
            monthly.used = 0.0
        monthly.period_start = src_m.get("billingPeriodStart")
        monthly.period_end = src_m.get("billingPeriodEnd")
        monthly.ensure_percents()

    # 产品分解（仅 credits 视图）；usagePercent 缺省同样视为 0
    product_usage: list[dict[str, Any]] = []
    raw_products = weekly_cfg.get("productUsage") if weekly_cfg else None
    if isinstance(raw_products, list):
        for item in raw_products:
            if not isinstance(item, dict):
                continue
            if "usagePercent" in item:
                up = _maybe_float(item.get("usagePercent"))
                if up is None:
                    up = 0.0
            else:
                up = 0.0
            product_usage.append(
                {
                    "product": item.get("product"),
                    "usage_percent": up,
                }
            )

    # on-demand / prepaid：两路都可能有，优先 credits 视图
    src_extra = weekly_cfg or monthly_cfg
    return QuotaInfo(
        weekly=weekly,
        monthly=monthly,
        prepaid_balance=_money_val(src_extra.get("prepaidBalance")),
        on_demand_cap=_money_val(src_extra.get("onDemandCap")),
        on_demand_used=_money_val(src_extra.get("onDemandUsed")),
        product_usage=product_usage,
        is_unified=src_extra.get("isUnifiedBillingUser"),
        fetched_at=utc_now_iso(),
        error=None,
    )


def parse_billing_payload(data: dict[str, Any]) -> QuotaInfo:
    """兼容旧调用：只解析单份响应（自动判断周/月）。"""
    config = data.get("config") if isinstance(data, dict) else None
    if not isinstance(config, dict):
        return QuotaInfo(error="响应缺少 config", fetched_at=utc_now_iso())

    # credits 视图特征
    if "creditUsagePercent" in config or (
        isinstance(config.get("currentPeriod"), dict)
        and "WEEKLY" in str(config["currentPeriod"].get("type", "")).upper()
    ):
        return merge_billing_configs(config, {})
    return merge_billing_configs({}, config)


def _http_get_json(url: str, access_token: str) -> dict[str, Any]:
    """GET JSON；失败抛异常（由上层汇总）。"""
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            # 与官方 CLI 对齐，便于服务端返回完整 credits 字段
            "User-Agent": "grok-switch/0.1 (grok-shell compatible)",
            "x-grok-client-version": "0.2.101",
            "x-grok-client-identifier": "grok-switch",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise BillingError(f"非 JSON 对象响应: {type(data).__name__}")
            return data
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise BillingError(f"HTTP {exc.code}: {detail}") from exc
    except BillingError:
        raise
    except Exception as exc:
        raise BillingError(str(exc)) from exc


def _with_query(url: str, **params: str) -> str:
    """在 URL 上追加/覆盖 query 参数。"""
    parts = urlsplit(url)
    q = dict(parse_qsl(parts.query, keep_blank_values=True))
    q.update({k: v for k, v in params.items() if v is not None})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def _money_val(node: Any) -> float | None:
    """billing 字段形如 {"val": 123} 或直接数字。"""
    if node is None:
        return None
    if isinstance(node, dict) and "val" in node:
        try:
            return float(node["val"])
        except (TypeError, ValueError):
            return None
    try:
        return float(node)
    except (TypeError, ValueError):
        return None


def _maybe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
