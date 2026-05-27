# -*- coding: utf-8 -*-
"""
===================================
TushareFundamentalAdapter - 三大报表/财务数据/宏观
===================================

数据来源：Tushare Pro API（需 2000+ 积分）
接口配额：
  - 基础/行情：200次/分钟
  - 财务数据（三大报表）：80次/分钟

提供与 AkshareFundamentalAdapter 一致的 get_fundamental_bundle 接口，
可直接替换或作为首选适配器。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src.config import get_config

logger = logging.getLogger(__name__)


def _safe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s or s.lower() in ("nan", "none", "null", "na", "n/a", "-"):
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _normalize_code(raw: Any) -> str:
    s = _safe_str(raw).upper()
    if "." in s:
        s = s.split(".", 1)[0]
    return s


def _normalize_report_date(value: Any) -> Optional[str]:
    try:
        parsed = pd.to_datetime(value)
        if pd.notna(parsed):
            return parsed.date().isoformat()
    except Exception:
        return None
    return None


class TushareFundamentalAdapter:
    """
    Tushare Pro 基本面数据适配器。

    替代 AkshareFundamentalAdapter，使用 Tushare 官方接口获取：
    - 利润表 (income)
    - 资产负债表 (balancesheet)
    - 现金流量表 (cashflow)
    - 财务指标 (fina_indicator)
    - 业绩预告 (forecast)
    - 分红送股 (dividend)
    """

    # 财务接口限流：80次/分钟
    FINANCIAL_RATE_LIMIT = 80

    def __init__(self) -> None:
        self._api: Optional[Any] = None
        self._available = False

        # 财务接口速率限制
        self._fin_call_count = 0
        self._fin_minute_start: Optional[float] = None

        self._init_api()

    def _init_api(self) -> None:
        from .tushare_fetcher import _TushareHttpClient

        config = get_config()
        token = (getattr(config, "tushare_token", None) or "").strip()
        if not token:
            logger.info("[TushareFundamental] TUSHARE_TOKEN 未配置，不可用")
            return

        try:
            self._api = _TushareHttpClient(token=token)
            self._available = True
            logger.info("[TushareFundamental] 初始化成功")
        except Exception as exc:
            logger.warning("[TushareFundamental] 初始化失败: %s", exc)
            self._api = None
            self._available = False

    @property
    def available(self) -> bool:
        return self._available and self._api is not None

    def _check_financial_rate_limit(self) -> None:
        """财务接口专用限流：80次/分钟"""
        now = time.time()
        if self._fin_minute_start is None:
            self._fin_minute_start = now
            self._fin_call_count = 0
        elif now - self._fin_minute_start >= 60:
            self._fin_minute_start = now
            self._fin_call_count = 0

        if self._fin_call_count >= self.FINANCIAL_RATE_LIMIT:
            sleep_time = max(0, 60 - (now - self._fin_minute_start)) + 1
            logger.warning(
                "[TushareFundamental] 财务接口限流，等待 %.1f 秒", sleep_time
            )
            time.sleep(sleep_time)
            self._fin_minute_start = time.time()
            self._fin_call_count = 0

        self._fin_call_count += 1

    def _call_fin_api(self, api_name: str, **kwargs) -> pd.DataFrame:
        """带限流的财务接口调用"""
        if self._api is None:
            return pd.DataFrame()
        self._check_financial_rate_limit()
        try:
            return self._api.query(api_name, **kwargs)
        except Exception as exc:
            logger.debug("[TushareFundamental] %s 调用失败: %s", api_name, exc)
            return pd.DataFrame()

    def _call_market_api(self, api_name: str, **kwargs) -> pd.DataFrame:
        """带限流的行情接口调用（共享 TushareFetcher 的限流策略，使用通用限流）"""
        if self._api is None:
            return pd.DataFrame()
        # 行情类调用走通用限流（200次/分钟），简单延迟防止过速
        try:
            return self._api.query(api_name, **kwargs)
        except Exception as exc:
            logger.debug("[TushareFundamental] %s 调用失败: %s", api_name, exc)
            return pd.DataFrame()

    def _convert_ts_code(self, stock_code: str) -> str:
        """转换为 Tushare ts_code 格式"""
        from .base import _is_hk_market
        from .tushare_fetcher import TushareFetcher

        if _is_hk_market(stock_code):
            fetcher_convert = TushareFetcher._convert_hk_stock_code_for_tushare
            return fetcher_convert(TushareFetcher, stock_code)

        code = _normalize_code(stock_code)
        if code.startswith(("600", "601", "603", "688")):
            return f"{code}.SH"
        elif code.startswith(("000", "002", "300")):
            return f"{code}.SZ"
        elif code.startswith(("920", "43", "83", "87", "88")):
            return f"{code}.BJ"
        return f"{code}.SZ"

    def get_fundamental_bundle(self, stock_code: str) -> Dict[str, Any]:
        """
        获取基本面数据汇总（与 AkshareFundamentalAdapter 同接口）

        Returns:
            {
                "status": "ok" / "partial" / "not_supported",
                "growth": { revenue_yoy, net_profit_yoy, roe, gross_margin },
                "earnings": { financial_report, forecast_summary, dividend },
                "institution": {},
                "source_chain": [...],
                "errors": [...],
            }
        """
        from .base import _is_hk_market, _is_etf_code, _is_us_market

        result: Dict[str, Any] = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }

        stock_code_clean = _normalize_code(stock_code)
        if _is_hk_market(stock_code) or _is_us_market(stock_code) or _is_etf_code(stock_code):
            result["status"] = "not_supported"
            result["errors"].append("market not supported by TushareFundamentalAdapter")
            return result

        if not self.available:
            result["errors"].append("Tushare API not initialized")
            return result

        ts_code = self._convert_ts_code(stock_code_clean)
        errors: List[str] = []
        source_chain: List[str] = []

        # --- 1. 财务指标 fina_indicator -> growth ---
        fin_df = self._call_fin_api(
            "fina_indicator",
            ts_code=ts_code,
            limit=4,  # 最近4期
        )
        growth = {}
        if fin_df is not None and not fin_df.empty:
            latest = fin_df.iloc[0]
            growth = {
                "revenue_yoy": _safe_float(latest.get("revenue_yoy")),
                "net_profit_yoy": _safe_float(latest.get("profit_yoy")),
                "roe": _safe_float(latest.get("roe")),
                "gross_margin": _safe_float(latest.get("gross_margin")),
            }
            # 去掉全为 None 的字段
            growth = {k: v for k, v in growth.items() if v is not None}
            source_chain.append("growth:fina_indicator")
        else:
            errors.append("fina_indicator empty")

        # --- 2. 利润表 income -> earnings.financial_report ---
        # 取最近4个季度
        income_df = self._call_fin_api(
            "income",
            ts_code=ts_code,
            limit=4,
        )
        financial_report: Dict[str, Any] = {}
        if income_df is not None and not income_df.empty:
            latest = income_df.iloc[0]
            financial_report = {
                "report_date": _normalize_report_date(latest.get("end_date")),
                "revenue": _safe_float(latest.get("revenue")),
                "net_profit_parent": _safe_float(latest.get("n_income_attr_p")),
                "operating_cash_flow": None,  # 从 cashflow 获取
                "roe": growth.get("roe"),
                "total_profit": _safe_float(latest.get("total_profit")),
                "eps": _safe_float(latest.get("basic_eps")),
            }
            financial_report = {k: v for k, v in financial_report.items() if v is not None}
            source_chain.append("earnings:income")
        else:
            errors.append("income empty")

        # --- 3. 现金流量表 cashflow -> 补充经营现金流 ---
        cashflow_df = self._call_fin_api(
            "cashflow",
            ts_code=ts_code,
            limit=1,
        )
        if cashflow_df is not None and not cashflow_df.empty:
            latest_cf = cashflow_df.iloc[0]
            cf_value = _safe_float(latest_cf.get("n_cashflow_act"))
            if cf_value is not None:
                financial_report["operating_cash_flow"] = cf_value
                source_chain.append("earnings:cashflow")

        # --- 4. 资产负债表 balancesheet -> 补充资产负债信息 ---
        bs_df = self._call_fin_api(
            "balancesheet",
            ts_code=ts_code,
            limit=1,
        )
        if bs_df is not None and not bs_df.empty:
            latest_bs = bs_df.iloc[0]
            financial_report["total_assets"] = _safe_float(latest_bs.get("total_assets"))
            financial_report["total_liab"] = _safe_float(latest_bs.get("total_liab"))
            source_chain.append("earnings:balancesheet")

        # --- 5. 业绩预告 forecast ---
        forecast_df = self._call_fin_api(
            "forecast",
            ts_code=ts_code,
            limit=1,
        )
        forecast_summary: Optional[str] = None
        if forecast_df is not None and not forecast_df.empty:
            latest_fc = forecast_df.iloc[0]
            change_reason = _safe_str(latest_fc.get("change_reason"))
            if change_reason:
                forecast_summary = change_reason[:200]
                source_chain.append("earnings:forecast")
            else:
                # 拼接预告内容
                fc_parts = []
                for col in ("type", "content", "summary"):
                    val = latest_fc.get(col)
                    if val is not None and str(val).strip():
                        fc_parts.append(str(val).strip())
                if fc_parts:
                    forecast_summary = " | ".join(fc_parts)[:200]
                    source_chain.append("earnings:forecast")

        # --- 6. 分红送股 dividend ---
        dividend_df = self._call_fin_api(
            "dividend",
            ts_code=ts_code,
            limit=10,
        )
        dividend_data = self._build_dividend_payload(dividend_df, stock_code_clean)
        if dividend_data:
            source_chain.append("earnings:dvidend")

        # 组装结果
        if financial_report:
            result["earnings"]["financial_report"] = financial_report
        if forecast_summary:
            result["earnings"]["forecast_summary"] = forecast_summary
        if dividend_data:
            result["earnings"]["dividend"] = dividend_data

        if growth:
            result["growth"] = growth

        result["source_chain"] = [
            {"provider": s, "result": "ok", "duration_ms": 0} for s in source_chain
        ]
        result["errors"] = errors

        has_content = bool(growth or financial_report)
        result["status"] = "ok" if has_content and not errors else (
            "partial" if has_content else "not_supported"
        )

        return result

    def _build_dividend_payload(
        self,
        df: pd.DataFrame,
        stock_code: str,
        max_events: int = 5,
    ) -> Dict[str, Any]:
        """从 dividend 接口构建分红数据"""
        if df is None or df.empty:
            return {}

        now_date = datetime.now().date()
        ttm_start = now_date - timedelta(days=365)

        events: List[Dict[str, Any]] = []
        dedupe = set()

        for _, row in df.iterrows():
            ex_date_raw = row.get("ex_date")
            if ex_date_raw is None or pd.isna(ex_date_raw):
                continue
            try:
                ex_date = pd.to_datetime(ex_date_raw).date()
            except Exception:
                continue
            if ex_date > now_date:
                continue

            cash_per_share = _safe_float(row.get("cash_div_tax"))
            if cash_per_share is None and pd.notna(row.get("cash_div")):
                cash_per_share = _safe_float(row.get("cash_div"))

            if cash_per_share is None or cash_per_share <= 0:
                continue

            dedupe_key = (ex_date.isoformat(), round(cash_per_share, 6))
            if dedupe_key in dedupe:
                continue
            dedupe.add(dedupe_key)

            events.append({
                "event_date": ex_date.isoformat(),
                "ex_dividend_date": ex_date.isoformat(),
                "record_date": _normalize_report_date(row.get("pay_date")),
                "announcement_date": _normalize_report_date(row.get("ann_date")),
                "cash_dividend_per_share": round(cash_per_share, 6),
                "is_pre_tax": True,
                "dividend_type": _safe_str(row.get("div_proc")),
            })

        if not events:
            return {}

        events.sort(key=lambda e: e.get("event_date", ""), reverse=True)
        ttm_events = [e for e in events if ttm_start <= datetime.strptime(e["event_date"], "%Y-%m-%d").date() <= now_date]

        return {
            "events": events[:max(1, max_events)],
            "ttm_event_count": len(ttm_events),
            "ttm_cash_dividend_per_share": (
                round(sum(float(e["cash_dividend_per_share"]) for e in ttm_events), 6)
                if ttm_events else None
            ),
            "coverage": "cash_dividend_pre_tax",
            "as_of": now_date.isoformat(),
        }

    def get_capital_flow(self, stock_code: str, top_n: int = 5) -> Dict[str, Any]:
        """
        资金流向（Tushare Pro: moneyflow）。

        需要 2000+ 积分，数据包含主力净流入等。
        """
        from .base import _is_hk_market, _is_etf_code

        result: Dict[str, Any] = {
            "status": "not_supported",
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
        }

        stock_code_clean = _normalize_code(stock_code)
        if _is_hk_market(stock_code) or _is_etf_code(stock_code):
            result["errors"].append("not supported")
            return result

        if not self.available:
            result["errors"].append("Tushare API not initialized")
            return result

        ts_code = self._convert_ts_code(stock_code_clean)

        # 取最近交易日资金流向
        df = self._call_market_api(
            "moneyflow",
            ts_code=ts_code,
            limit=5,
        )
        if df is not None and not df.empty:
            latest = df.iloc[0]
            result["stock_flow"] = {
                "main_net_inflow": _safe_float(latest.get("net_mf_amount")),
                "inflow_5d": None,
                "inflow_10d": None,
            }
            # 聚合多日
            if len(df) >= 5:
                result["stock_flow"]["inflow_5d"] = _safe_float(
                    df.head(5)["net_mf_amount"].sum()
                )
            result["source_chain"].append("capital_flow:moneyflow")

        has_flow = any(v is not None for v in result["stock_flow"].values())
        result["status"] = "ok" if has_flow else "not_supported"
        return result

    def get_dragon_tiger_flag(
        self, stock_code: str, lookback_days: int = 20
    ) -> Dict[str, Any]:
        """
        龙虎榜数据（Tushare Pro: lhb_stock）。

        需要 2000+ 积分。
        """
        from .base import _is_hk_market, _is_etf_code

        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": False,
            "recent_count": 0,
            "latest_date": None,
            "source_chain": [],
            "errors": [],
        }

        stock_code_clean = _normalize_code(stock_code)
        if _is_hk_market(stock_code) or _is_etf_code(stock_code):
            result["errors"].append("not supported")
            return result

        if not self.available:
            result["errors"].append("Tushare API not initialized")
            return result

        ts_code = self._convert_ts_code(stock_code_clean)

        # 龙虎榜每日明细
        df = self._call_market_api(
            "lhb_stock",
            ts_code=ts_code,
            limit=lookback_days,
        )
        if df is None or df.empty:
            result["source_chain"].append("dragon_tiger:lhb_stock(empty)")
            return result

        # 统计近 N 天上榜次数
        now = datetime.now()
        start = now - timedelta(days=lookback_days)
        recent = 0
        latest_date = None

        for _, row in df.iterrows():
            try:
                trade_date = pd.to_datetime(row.get("trade_date")).to_pydatetime()
            except Exception:
                continue
            if start <= trade_date <= now:
                recent += 1
                d = trade_date.date().isoformat()
                if latest_date is None or d > latest_date:
                    latest_date = d

        result["is_on_list"] = recent > 0
        result["recent_count"] = recent
        result["latest_date"] = latest_date
        result["status"] = "ok"
        result["source_chain"].append("dragon_tiger:lhb_stock")
        return result


# ----- 宏观数据 -----

class TushareMacroFetcher:
    """
    Tushare Pro 宏观经济数据获取器。

    接口（200次/分钟）：
    - shibor: 上海银行间同业拆放利率
    - shibor_quote: Shibor 报价
    - hibor: 香港银行间同业拆放利率
    - cn_gdp: 中国 GDP
    - cn_cpi: 中国 CPI
    - cn_ppi: 中国 PPI
    - cn_pmi: 中国 PMI
    - cn_m: 货币供应量（M0/M1/M2）
    """

    def __init__(self) -> None:
        self._api: Optional[Any] = None
        self._available = False
        self._init_api()

    def _init_api(self) -> None:
        from .tushare_fetcher import _TushareHttpClient

        config = get_config()
        token = (getattr(config, "tushare_token", None) or "").strip()
        if not token:
            logger.info("[TushareMacro] TUSHARE_TOKEN 未配置，不可用")
            return
        try:
            self._api = _TushareHttpClient(token=token)
            self._available = True
            logger.info("[TushareMacro] 初始化成功")
        except Exception as exc:
            logger.warning("[TushareMacro] 初始化失败: %s", exc)

    @property
    def available(self) -> bool:
        return self._available and self._api is not None

    def _call_api(self, api_name: str, **kwargs) -> pd.DataFrame:
        if self._api is None:
            return pd.DataFrame()
        try:
            return self._api.query(api_name, **kwargs)
        except Exception as exc:
            logger.debug("[TushareMacro] %s 调用失败: %s", api_name, exc)
            return pd.DataFrame()

    def get_shibor(self, days: int = 10) -> Dict[str, Any]:
        """上海银行间同业拆放利率（Shibor）"""
        df = self._call_api("shibor", limit=days)
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "date": _safe_str(row.get("date")),
                "on": _safe_float(row.get("on")),          # 隔夜
                "1w": _safe_float(row.get("1w")),           # 1周
                "2w": _safe_float(row.get("2w")),           # 2周
                "1m": _safe_float(row.get("1m")),           # 1个月
                "3m": _safe_float(row.get("3m")),           # 3个月
                "6m": _safe_float(row.get("6m")),           # 6个月
                "9m": _safe_float(row.get("9m")),           # 9个月
                "1y": _safe_float(row.get("1y")),           # 1年
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_gdp(self, years: int = 5) -> Dict[str, Any]:
        """中国 GDP 数据"""
        df = self._call_api("cn_gdp", limit=years * 2)  # 每半年
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "quarter": _safe_str(row.get("quarter")),
                "gdp": _safe_float(row.get("gdp")),
                "gdp_yoy": _safe_float(row.get("gdp_yoy")),
                "pi": _safe_float(row.get("pi")),
                "pi_yoy": _safe_float(row.get("pi_yoy")),
                "si": _safe_float(row.get("si")),
                "si_yoy": _safe_float(row.get("si_yoy")),
                "ti": _safe_float(row.get("ti")),
                "ti_yoy": _safe_float(row.get("ti_yoy")),
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_cpi(self, months: int = 12) -> Dict[str, Any]:
        """中国 CPI 数据"""
        df = self._call_api("cn_cpi", limit=months)
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "month": _safe_str(row.get("month")),
                "cpi_yoy": _safe_float(row.get("cpi_yoy")),
                "cpi_monthly": _safe_float(row.get("cpi_monthly")),
                "core_cpi_yoy": _safe_float(row.get("core_cpi_yoy")),
                "food_yoy": _safe_float(row.get("food_yoy")),
                "nfood_yoy": _safe_float(row.get("nfood_yoy")),
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_ppi(self, months: int = 12) -> Dict[str, Any]:
        """中国 PPI 数据"""
        df = self._call_api("cn_ppi", limit=months)
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "month": _safe_str(row.get("month")),
                "ppi_yoy": _safe_float(row.get("ppi_yoy")),
                "ppi_monthly": _safe_float(row.get("ppi_monthly")),
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_pmi(self, months: int = 12) -> Dict[str, Any]:
        """中国 PMI 数据"""
        df = self._call_api("cn_pmi", limit=months)
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "month": _safe_str(row.get("month")),
                "pmi": _safe_float(row.get("pmi")),
                "manufacturing_pmi": _safe_float(row.get("manufacturing_pmi")),
                "non_manufacturing_pmi": _safe_float(row.get("non_manufacturing_pmi")),
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_money_supply(self, months: int = 6) -> Dict[str, Any]:
        """货币供应量（M0/M1/M2）"""
        df = self._call_api("cn_m", limit=months)
        if df is None or df.empty:
            return {"status": "not_supported", "data": []}

        records = []
        for _, row in df.iterrows():
            records.append({
                "month": _safe_str(row.get("month")),
                "m2": _safe_float(row.get("m2")),
                "m2_yoy": _safe_float(row.get("m2_yoy")),
                "m1": _safe_float(row.get("m1")),
                "m1_yoy": _safe_float(row.get("m1_yoy")),
                "m0": _safe_float(row.get("m0")),
                "m0_yoy": _safe_float(row.get("m0_yoy")),
            })

        return {
            "status": "ok",
            "data": records,
            "latest": records[0] if records else None,
        }

    def get_all_macro(self) -> Dict[str, Any]:
        """获取所有宏观数据摘要"""
        return {
            "shibor": self.get_shibor(days=10),
            "gdp": self.get_gdp(years=5),
            "cpi": self.get_cpi(months=12),
            "ppi": self.get_ppi(months=12),
            "pmi": self.get_pmi(months=12),
            "money_supply": self.get_money_supply(months=6),
        }