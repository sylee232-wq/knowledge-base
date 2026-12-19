"""국내 주식 실시간 시세(프리마켓·정규장·애프터마켓 08:00~20:00) 및 일봉 기술적 지표 조회 모듈.

- 실시간 시세: 네이버금융 폴링 API (`polling.finance.naver.com`)
  * 프리마켓(08:00~08:50) 및 애프터마켓(15:40~20:00) 시간대에는 `overMarketPriceInfo`가 열려 있을 경우 해당 체결가를 우선 반영합니다.
- 일봉 히스토리: 네이버 fchart XML API (`fchart.stock.naver.com`) — 외부 무거운 패키지 없이 표준 XML 파서로 최근 일봉을 수집해 MA5/MA20/RSI14/20일 고점을 계산합니다.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

try:
    from zoneinfo import ZoneInfo

    KST = ZoneInfo("Asia/Seoul")
except Exception:
    KST = timezone(timedelta(hours=9))

BOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BOT_DIR / "config.json"
HOLIDAYS_PATH = BOT_DIR / "holidays.json"

NAVER_REALTIME_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/{code}"
NAVER_FCHART_URL = "https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count={count}&requestType=0"
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) stock-guardian/1.0",
    "Accept": "application/json, text/xml, */*",
}
TRADE_STOP_OK_CODE = "1"


class QuoteError(RuntimeError):
    """시세 조회 또는 파싱 실패."""


@dataclass(frozen=True)
class DomesticQuote:
    code: str
    name: str
    market: str
    price: int
    change_pct: float
    open_price: int | None
    high_price: int | None
    low_price: int | None
    traded_at: datetime
    market_status: str
    session: str
    tradable: bool
    volume: int | None


@dataclass(frozen=True)
class DailyBar:
    day: date
    open: int
    high: int
    low: int
    close: int
    volume: int


@dataclass(frozen=True)
class TechnicalIndicators:
    ma_short: float | None
    ma_long: float | None
    rsi: float | None
    recent_high: int | None
    recent_low: int | None
    pullback_from_high_pct: float | None
    rebound_from_low_pct: float | None


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_holidays(path: Path = HOLIDAYS_PATH) -> set[date]:
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {date.fromisoformat(item["date"]) for item in data.get("dates", [])}


def is_market_operating(
    now: datetime | None = None,
    *,
    config: Mapping[str, Any] | None = None,
    holidays: set[date] | None = None,
) -> tuple[bool, str]:
    """국내 주식시장 운영 시간(평일 08:00 ~ 20:00, 휴장일 제외) 여부를 판정한다."""
    now = (now or datetime.now(KST)).astimezone(KST)
    cfg = config or load_config()
    mh = cfg.get("market_hours", {})

    start_str = mh.get("start", "08:00")
    end_str = mh.get("end", "20:00")
    weekdays_only = bool(mh.get("weekdays_only", True))

    sh, sm = (int(x) for x in start_str.split(":"))
    eh, em = (int(x) for x in end_str.split(":"))
    start_t = time(sh, sm)
    end_t = time(eh, em)

    if weekdays_only and now.weekday() >= 5:
        return False, f"주말 휴장 ({now.strftime('%Y-%m-%d %a')})"

    hols = holidays if holidays is not None else load_holidays()
    if now.date() in hols:
        return False, f"국내 증시 휴장일 ({now.strftime('%Y-%m-%d')})"

    cur_t = now.time()
    if cur_t < start_t or cur_t > end_t:
        return False, f"운영 시간 외 ({now.strftime('%H:%M')} / 운영 {start_str}~{end_str})"

    return True, f"운영 중 ({now.strftime('%H:%M')})"


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise QuoteError(f"정수 필드에 불리언 값: {value!r}")
    cleaned = str(value).replace(",", "").strip()
    if not cleaned or cleaned == "-":
        return None
    try:
        return int(float(cleaned))
    except ValueError as exc:
        raise QuoteError(f"정수 변환 실패: {value!r}") from exc


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    cleaned = str(value).replace(",", "").strip()
    if not cleaned or cleaned == "-":
        return None
    try:
        return float(cleaned)
    except ValueError as exc:
        raise QuoteError(f"실수 변환 실패: {value!r}") from exc


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(KST)
    s = str(value).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def parse_naver_realtime(payload: Mapping[str, Any] | str, *, code: str | None = None) -> DomesticQuote:
    """네이버 실시간 폴링 JSON을 DomesticQuote로 변환한다 (08:00~20:00 시간외/대체거래소 가격 반영)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise QuoteError(f"JSON 파싱 실패: {exc}") from exc

    datas = payload.get("datas")
    if not isinstance(datas, list) or not datas:
        raise QuoteError("응답에 datas 배열이 없습니다.")

    raw = datas[0]
    exchange = raw.get("stockExchangeType") or {}
    stop = raw.get("tradeStopType") or {}
    over = raw.get("overMarketPriceInfo") or {}
    integrated = raw.get("integratedPriceInfo") or {}

    resolved_code = str(raw.get("itemCode") or code or "").strip()
    if not resolved_code:
        raise QuoteError("종목코드(itemCode)를 확인할 수 없습니다.")

    price = _to_int(raw.get("closePriceRaw") or raw.get("closePrice"))
    change_pct = _to_float(raw.get("fluctuationsRatioRaw") or raw.get("fluctuationsRatio")) or 0.0
    traded_at_raw = raw.get("localTradedAt")
    session = str(raw.get("marketSessionType") or "regularMarket").strip()
    market_status = str(raw.get("marketStatus") or "").strip()

    # 프리마켓(08:00~08:50) 또는 애프터마켓(15:40~20:00) 진행 중 overPrice가 유효하면 우선 사용
    over_status = str(over.get("overMarketStatus") or "").upper()
    over_price = _to_int(over.get("overPrice"))
    if over_status == "OPEN" and over_price and over_price > 0:
        price = over_price
        over_chg = _to_float(over.get("fluctuationsRatio"))
        if over_chg is not None:
            change_pct = over_chg
        if over.get("localTradedAt"):
            traded_at_raw = over.get("localTradedAt")
        session = str(over.get("tradingSessionType") or session)
        market_status = "OPEN"

    if price is None or price <= 0:
        raise QuoteError(f"유효하지 않은 현재가: {price!r}")

    open_p = _to_int(integrated.get("openPrice")) or _to_int(raw.get("openPriceRaw") or raw.get("openPrice"))
    high_p = _to_int(integrated.get("highPrice")) or _to_int(raw.get("highPriceRaw") or raw.get("highPrice"))
    low_p = _to_int(integrated.get("lowPrice")) or _to_int(raw.get("lowPriceRaw") or raw.get("lowPrice"))
    vol = _to_int(integrated.get("accumulatedTradingVolumeRaw")) or _to_int(
        raw.get("accumulatedTradingVolumeRaw")
    )

    stop_code = str(stop.get("code") or "")
    tradable_status = str(raw.get("tradableStatus") or "")
    tradable = (stop_code in ("", TRADE_STOP_OK_CODE)) and tradable_status in ("", "tradable")

    return DomesticQuote(
        code=resolved_code,
        name=str(raw.get("stockName") or resolved_code).strip(),
        market=str(exchange.get("name") or exchange.get("nameKor") or "KRX").strip(),
        price=price,
        change_pct=change_pct,
        open_price=open_p,
        high_price=high_p,
        low_price=low_p,
        traded_at=_parse_dt(traded_at_raw),
        market_status=market_status,
        session=session,
        tradable=tradable,
        volume=vol,
    )


def fetch_realtime_quote(code: str, *, timeout: float = 7.0) -> DomesticQuote:
    import requests

    url = NAVER_REALTIME_URL.format(code=code)
    resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
    if resp.status_code != 200:
        raise QuoteError(f"네이버 실시간 시세 HTTP {resp.status_code} ({code})")
    return parse_naver_realtime(resp.text, code=code)


def parse_fchart_xml(xml_text: str) -> list[DailyBar]:
    """네이버 fchart 일봉 XML 응답을 DailyBar 리스트(오름차순)로 파싱한다."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        raise QuoteError(f"일봉 XML 파싱 실패: {exc}") from exc

    bars: list[DailyBar] = []
    for item in root.findall(".//item"):
        data = item.attrib.get("data", "")
        parts = data.split("|")
        if len(parts) < 6:
            continue
        day_s, open_s, high_s, low_s, close_s, vol_s = parts[:6]
        try:
            d = date(int(day_s[:4]), int(day_s[4:6]), int(day_s[6:8]))
            close_v = int(close_s)
            if close_v <= 0:
                continue
            open_v = int(open_s) if int(open_s) > 0 else close_v
            high_v = int(high_s) if int(high_s) > 0 else close_v
            low_v = int(low_s) if int(low_s) > 0 else close_v
            vol_v = int(vol_s)
            bars.append(DailyBar(day=d, open=open_v, high=high_v, low=low_v, close=close_v, volume=vol_v))
        except ValueError:
            continue
    bars.sort(key=lambda b: b.day)
    return bars


def fetch_daily_bars(code: str, *, count: int = 60, timeout: float = 7.0) -> list[DailyBar]:
    import requests

    url = NAVER_FCHART_URL.format(code=code, count=count)
    resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
    if resp.status_code != 200:
        raise QuoteError(f"네이버 일봉 조회 HTTP {resp.status_code} ({code})")
    return parse_fchart_xml(resp.text)


def compute_rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder 방식 RSI 계산."""
    if len(closes) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def compute_indicators(
    bars: list[DailyBar],
    current_price: int,
    *,
    current_day: date | None = None,
    current_low: int | None = None,
    current_high: int | None = None,
    lookback_days: int = 20,
    ma_short_period: int = 5,
    ma_long_period: int = 20,
    rsi_period: int = 14,
) -> TechnicalIndicators:
    """일봉 + 현재 실시간 가격을 결합해 이동평균선, RSI, 최근 고점/저점 대비 비율을 계산한다."""
    if not bars:
        return TechnicalIndicators(None, None, None, None, None, None, None)

    # 마지막 일봉이 오늘이면 실시간 가격으로 교체, 아니면 오늘 임시 바를 끝에 추가
    today = current_day or bars[-1].day
    closes = [float(b.close) for b in bars]
    highs = [int(b.high) for b in bars]
    lows = [int(b.low) for b in bars]

    eff_high = max(current_price, current_high or current_price)
    eff_low = min(current_price, current_low or current_price)

    if bars[-1].day == today:
        closes[-1] = float(current_price)
        highs[-1] = max(highs[-1], eff_high)
        lows[-1] = min(lows[-1], eff_low)
    else:
        closes.append(float(current_price))
        highs.append(eff_high)
        lows.append(eff_low)

    ma_s = round(sum(closes[-ma_short_period:]) / ma_short_period, 2) if len(closes) >= ma_short_period else None
    ma_l = round(sum(closes[-ma_long_period:]) / ma_long_period, 2) if len(closes) >= ma_long_period else None
    rsi_v = compute_rsi(closes, period=rsi_period)

    window_highs = highs[-lookback_days:] if len(highs) >= 1 else []
    window_lows = lows[-min(5, len(lows)) :] if len(lows) >= 1 else []

    recent_high = max(window_highs) if window_highs else None
    recent_low = min(window_lows) if window_lows else None

    pullback_pct = (
        round(((current_price - recent_high) / recent_high) * 100.0, 2)
        if recent_high and recent_high > 0
        else None
    )
    rebound_pct = (
        round(((current_price - recent_low) / recent_low) * 100.0, 2)
        if recent_low and recent_low > 0
        else None
    )

    return TechnicalIndicators(
        ma_short=ma_s,
        ma_long=ma_l,
        rsi=rsi_v,
        recent_high=recent_high,
        recent_low=recent_low,
        pullback_from_high_pct=pullback_pct,
        rebound_from_low_pct=rebound_pct,
    )


def get_stock_quotes() -> list[dict[str, Any]]:
    """daily_report.py (아침 일일 브리핑) 호환용 국내 관심/보유 종목 시세 요약."""
    cfg = load_config()
    seen: set[str] = set()
    targets: list[dict[str, Any]] = []

    for h in cfg.get("holdings", []):
        if int(h.get("qty", 0)) > 0 and h["code"] not in seen:
            seen.add(h["code"])
            targets.append(h)

    for w in cfg.get("watchlist", []):
        if w["code"] not in seen:
            seen.add(w["code"])
            targets.append(w)

    results: list[dict[str, Any]] = []
    for item in targets:
        code = item["code"]
        name = item.get("name", code)
        qty = int(item.get("qty", 0))
        avg_price = float(item.get("avg_price", 0))

        try:
            q = fetch_realtime_quote(code)
            icon = "📈" if q.change_pct > 0 else ("📉" if q.change_pct < 0 else "➖")
            holding_tag = ""
            if qty > 0 and avg_price > 0:
                ret = ((q.price - avg_price) / avg_price) * 100.0
                holding_tag = f" | 보유 {qty}주 ({ret:+.2f}%)"
            results.append(
                {
                    "name": q.name or name,
                    "symbol": code,
                    "text": f"{icon} **{q.name or name}** ({code}): {q.price:,}원 ({q.change_pct:+.2f}%){holding_tag}",
                }
            )
        except Exception as exc:
            results.append(
                {
                    "name": name,
                    "symbol": code,
                    "text": f"⚠️ **{name}** ({code}): 조회 실패 (`{exc}`)",
                }
            )

    return results


if __name__ == "__main__":
    print("=== 📈 국내 주식 실시간 시세 점검 ===")
    for s in get_stock_quotes():
        print(s["text"])
