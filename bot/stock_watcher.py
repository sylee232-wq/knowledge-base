"""국내 주식 10분 간격 감시 및 상태 변화 알림 실행기 (08:00 ~ 20:00 KST).

핵심 동작:
1. 국내 주식시장 운영 시간(평일 08:00 ~ 20:00, KRX 휴장일 제외)에만 동작하며, 그 외 시각에는 즉시 종료합니다.
2. 매매(주문) 기능은 전혀 수행하지 않고, 시세 분석 및 상태 판정만 수행합니다.
3. 보유 주식(qty > 0)이 1개 이상 있으면 [보유 이익 보존 모드]로 동작하여 원금 사수 및 트레일링 익절 시점을 감시합니다.
4. 보유 주식이 하나도 없으면(모두 qty == 0 이거나 holdings가 비어 있으면) [매수 시점 포착 모드]로 자동 전환하여 watchlist 종목들의 매수 타점을 판단합니다.
5. 판정 결과(`verdict`)에 변화가 있을 때만 텔레그램 메신저로 알림을 보내며, 발송 실패 시 직전 판정 상태를 덮어쓰지 않아 다음 10분 주기에 누락 없이 재발송되도록 보장합니다 (progress_log.md D-08 원칙).
6. 보유 주식 변화(신규 편입·청산·수량/평단 변경·최고가 갱신·보호선 활성화·판정 전이)가 발생하면 `bot/state.json`에 현재 상태와 변화 이력(`history`)을 자동 기록합니다.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

from fetch_stocks import (
    BOT_DIR,
    CONFIG_PATH,
    HOLIDAYS_PATH,
    KST,
    DomesticQuote,
    TechnicalIndicators,
    compute_indicators,
    fetch_daily_bars,
    fetch_realtime_quote,
    is_market_operating,
    load_config,
    load_holidays,
)
from strategy import (
    EntryDecision,
    EntryRules,
    HoldingDecision,
    HoldingRules,
    evaluate_entry,
    evaluate_holding,
)

STATE_PATH = BOT_DIR / "state.json"
MAX_HISTORY_ITEMS = 100

HOLDING_BADGES: dict[str, str] = {
    "STOP_LOSS": "🚨 [원금방어 경보 · 손절선 이탈]",
    "PROTECT_PROFIT": "🛡️ [본절 사수 경보 · 이익 보호선 도달]",
    "TRAILING_TAKE_PROFIT": "💰 [트레일링 익절 시점 · 고점 대비 하락]",
    "TARGET_TAKE_PROFIT": "🎯 [목표 수익 달성 · 익절 구간]",
    "TRAILING_HOLD": "📈 [이익 잠금 활성화 · 고점 추적 중]",
    "PROTECTED_HOLD": "🔒 [본절 보호 활성화 · 손실 0% 보장 구간]",
    "HOLD": "⚪ [보유 관찰 유지]",
}

ENTRY_BADGES: dict[str, str] = {
    "BUY_SIGNAL": "🟢 [매수 적기 포착]",
    "BUY_WATCH": "🟡 [매수 관심 구간 진입]",
    "WAIT": "⚪ [매수 대기 · 관망 전환]",
}

VERDICT_ACTION_LABELS: dict[str, str] = {
    "HOLD": "HOLD(보유)",
    "PROTECTED_HOLD": "PROTECTED_HOLD(보유)",
    "TRAILING_HOLD": "TRAILING_HOLD(보유)",
    "STOP_LOSS": "STOP_LOSS(매도)",
    "PROTECT_PROFIT": "PROTECT_PROFIT(매도)",
    "TRAILING_TAKE_PROFIT": "TRAILING_TAKE_PROFIT(매도)",
    "TARGET_TAKE_PROFIT": "TARGET_TAKE_PROFIT(매도)",
    "WAIT": "WAIT(관망)",
    "BUY_WATCH": "BUY_WATCH(매수대기)",
    "BUY_SIGNAL": "BUY_SIGNAL(매수)",
}


def format_verdict(verdict: str | None, *, default: str = "최초감시") -> str:
    if not verdict:
        return default
    return VERDICT_ACTION_LABELS.get(verdict, verdict)


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"mode": None, "updated_at": None, "positions": {}, "entries": {}, "history": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("positions", {})
        data.setdefault("entries", {})
        data.setdefault("history", [])
        return data
    except Exception:
        return {"mode": None, "updated_at": None, "positions": {}, "entries": {}, "history": []}


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    state["history"] = state.get("history", [])[-MAX_HISTORY_ITEMS:]
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def send_telegram_message(text: str) -> tuple[bool, str]:
    """텔레그램 메시지 발송. 토큰이 없으면 로컬 콘솔 출력 모드로 간주하고 (True, 'dry_no_token')을 반환."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("ℹ️ TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 미설정: 콘솔 출력만 수행합니다.")
        print("--------------------------------------------------")
        print(text)
        print("--------------------------------------------------")
        return True, "dry_no_token"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        res = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if res.status_code == 200:
            return True, "sent"
        return False, f"HTTP {res.status_code}: {res.text[:120]}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def format_holding_alert(
    *,
    quote: DomesticQuote,
    qty: int,
    avg_price: float,
    prev_verdict: str | None,
    decision: HoldingDecision,
) -> str:
    badge = HOLDING_BADGES.get(decision.verdict, "🔔 [보유 상태 변화]")
    pnl_won = round((quote.price - avg_price) * qty)
    eval_won = round(quote.price * qty)
    transition = f"{format_verdict(prev_verdict)} → {format_verdict(decision.verdict)}"

    return "\n".join(
        [
            f"{badge}",
            f"종목: {quote.name} ({quote.code} · {quote.market})",
            f"판정변화: {transition}",
            f"현재가: {quote.price:,}원 ({quote.change_pct:+.2f}% | {quote.traded_at.strftime('%H:%M')} 기준)",
            f"평단가: {round(avg_price):,}원 ({qty:,}주)",
            f"수익률: {decision.return_pct:+.2f}% (수수료반영 {decision.net_return_pct:+.2f}%)",
            f"평가손익: {pnl_won:+,}원 (평가금액 {eval_won:,}원)",
            f"최고가추적: {decision.peak_price:,}원 ({decision.peak_return_pct:+.2f}% / 고점대비 {decision.drop_from_peak_pct:+.2f}%)",
            f"이익방어선: {decision.floor_price:,}원",
            f"사유: {decision.reason}",
            "※ 자동 매매 없음 — 최종 확인 후 직접 대응하세요.",
        ]
    )


def format_entry_alert(
    *,
    quote: DomesticQuote,
    ind: TechnicalIndicators,
    prev_verdict: str | None,
    decision: EntryDecision,
) -> str:
    badge = ENTRY_BADGES.get(decision.verdict, "🔔 [매수 감시 변화]")
    transition = f"{format_verdict(prev_verdict)} → {format_verdict(decision.verdict)}"
    ma_line = (
        f"MA5 {ind.ma_short:,.0f}원 / MA20 {ind.ma_long:,.0f}원"
        if ind.ma_short and ind.ma_long
        else "이평선 집계 중"
    )
    rsi_str = f"{ind.rsi:.1f}" if ind.rsi is not None else "-"
    high_str = (
        f"{ind.recent_high:,}원 ({ind.pullback_from_high_pct:+.2f}%)"
        if ind.recent_high and ind.pullback_from_high_pct is not None
        else "-"
    )

    return "\n".join(
        [
            f"{badge}",
            f"종목: {quote.name} ({quote.code} · {quote.market})",
            f"판정변화: {transition}",
            f"현재가: {quote.price:,}원 ({quote.change_pct:+.2f}% | {quote.traded_at.strftime('%H:%M')} 기준)",
            f"최근고점대비: {high_str}",
            f"기술지표: RSI {rsi_str} | {ma_line}",
            f"사유: {decision.reason}",
            "※ 자동 매매 없음 — 매수 체결 후 config.json의 holdings를 업데이트하세요.",
        ]
    )


def _record_event(state: dict[str, Any], at: str, event_type: str, code: str, name: str, detail: str) -> None:
    state.setdefault("history", []).append(
        {
            "at": at,
            "event": event_type,
            "code": code,
            "name": name,
            "detail": detail,
        }
    )


def run_watch_cycle(
    *,
    now: datetime | None = None,
    config_path: Path = CONFIG_PATH,
    state_path: Path = STATE_PATH,
    holidays_path: Path = HOLIDAYS_PATH,
    force_hours: bool = False,
    quote_fetcher: Callable[[str], DomesticQuote] = fetch_realtime_quote,
    bars_fetcher: Callable[[str], list] = fetch_daily_bars,
    notifier: Callable[[str], tuple[bool, str]] = send_telegram_message,
) -> dict[str, Any]:
    """10분 감시 1회 사이클을 수행하고 요약 결과를 반환한다."""
    now = (now or datetime.now(KST)).astimezone(KST)
    at_str = now.isoformat(timespec="seconds")

    cfg = load_config(config_path)
    hols = load_holidays(holidays_path)

    operating, op_reason = is_market_operating(now, config=cfg, holidays=hols)
    if not operating and not force_hours:
        print(f"⏸️ 감시 건너뜀: {op_reason}")
        return {"skipped": True, "reason": op_reason, "alerts_sent": 0, "state_changed": False}

    state = load_state(state_path)
    state_before = json.dumps(state, ensure_ascii=False, sort_keys=True)

    active_holdings = [
        h for h in cfg.get("holdings", []) if int(h.get("qty", 0)) > 0 and float(h.get("avg_price", 0)) > 0
    ]
    total_qty = sum(int(h["qty"]) for h in active_holdings)
    watch_entry_while_holding = bool(cfg.get("watch_entry_while_holding", True))
    active_codes = {str(h["code"]).strip() for h in active_holdings}
    entry_targets = [
        w for w in cfg.get("watchlist", []) if str(w["code"]).strip() not in active_codes
    ]

    if total_qty > 0 and watch_entry_while_holding and entry_targets:
        current_mode = "HOLDING_AND_ENTRY"
    elif total_qty > 0:
        current_mode = "HOLDING_GUARD"
    else:
        current_mode = "ENTRY_HUNT"

    if state.get("mode") != current_mode:
        if state.get("mode") is not None:
            _record_event(
                state,
                at_str,
                "MODE_CHANGED",
                "-",
                "SYSTEM",
                f"감시 모드 전환: {state.get('mode')} → {current_mode} (총 보유수량 {total_qty}주)",
            )
        state["mode"] = current_mode

    # 이전에 보유 중이었으나 이번에 0주(매도 완료/제거)가 된 종목을 감지하여 state에 기록
    for code, pos in list(state.get("positions", {}).items()):
        if pos.get("qty", 0) > 0 and code not in active_codes:
            _record_event(
                state,
                at_str,
                "POSITION_CLOSED",
                code,
                pos.get("name", code),
                f"보유 수량 {pos.get('qty')}주 → 0주 청산 반영",
            )
            pos["qty"] = 0
            pos["verdict"] = "CLOSED"
            pos["closed_at"] = at_str

    alerts_sent = 0
    holding_rules = HoldingRules.from_dict(cfg.get("rules", {}).get("holding"))
    entry_rules = EntryRules.from_dict(cfg.get("rules", {}).get("entry"))

    if total_qty > 0:
        print(f"🛡️ [보유 이익 보존 감시] 보유 종목 {len(active_holdings)}개 점검 시작 ({at_str})")
        for h in active_holdings:
            code = str(h["code"]).strip()
            name = str(h.get("name", code)).strip()
            qty = int(h["qty"])
            avg_price = float(h["avg_price"])

            prev_pos = state["positions"].get(code)
            prev_verdict = prev_pos.get("verdict") if prev_pos and prev_pos.get("qty", 0) > 0 else None

            # 보유 수량이나 평단가 변화 감지 기록
            if prev_pos is None or prev_pos.get("qty", 0) == 0:
                _record_event(
                    state,
                    at_str,
                    "POSITION_OPENED",
                    code,
                    name,
                    f"보유 편입 감지: {qty:,}주 @ {round(avg_price):,}원",
                )
            elif int(prev_pos.get("qty", 0)) != qty or float(prev_pos.get("avg_price", 0)) != avg_price:
                _record_event(
                    state,
                    at_str,
                    "POSITION_UPDATED",
                    code,
                    name,
                    f"보유 변경 감지: {prev_pos.get('qty')}주@{round(float(prev_pos.get('avg_price', 0))):,}원 → {qty}주@{round(avg_price):,}원",
                )

            try:
                quote = quote_fetcher(code)
            except Exception as exc:
                print(f"⚠️ [{name}({code})] 실시간 시세 조회 실패: {exc}")
                continue

            if not quote.tradable:
                print(f"⚠️ [{name}({code})] 거래정지/비정상 상태 건너뜀")
                continue

            decision = evaluate_holding(
                price=quote.price,
                avg_price=avg_price,
                prev_state=prev_pos if prev_verdict else None,
                rules=holding_rules,
            )

            print(
                f"  - {quote.name}({code}): {quote.price:,}원 ({decision.return_pct:+.2f}%) "
                f"| 최고 {decision.peak_price:,}원 | 방어선 {decision.floor_price:,}원 "
                f"| {format_verdict(prev_verdict, default='-')} -> {format_verdict(decision.verdict)}"
            )

            # 알림 발송 대상일 때만 텔레그램 전송
            verdict_to_save = decision.verdict
            last_notified_at = (prev_pos or {}).get("last_notified_at")

            if decision.should_notify:
                msg = format_holding_alert(
                    quote=quote,
                    qty=qty,
                    avg_price=avg_price,
                    prev_verdict=prev_verdict,
                    decision=decision,
                )
                ok, err = notifier(msg)
                if ok:
                    alerts_sent += 1
                    last_notified_at = at_str
                    _record_event(
                        state,
                        at_str,
                        "VERDICT_CHANGED",
                        code,
                        quote.name,
                        f"{format_verdict(prev_verdict)} → {format_verdict(decision.verdict)} @ {quote.price:,}원 ({decision.return_pct:+.2f}%)",
                    )
                else:
                    # 발송 실패 시 직전 판정 유지 -> 다음 10분 주기에 재시도 (알림 유실 방지)
                    print(f"❌ [{name}({code})] 알림 발송 실패(다음 주기 재시도): {err}")
                    verdict_to_save = prev_verdict

            # 최고가 갱신 또는 보호선 최초 활성화 이벤트 기록
            if prev_pos and decision.peak_price > int(prev_pos.get("peak_price") or 0):
                _record_event(
                    state,
                    at_str,
                    "NEW_PEAK",
                    code,
                    quote.name,
                    f"보유 중 최고가 경신: {decision.peak_price:,}원 ({decision.peak_return_pct:+.2f}%)",
                )

            state["positions"][code] = {
                "code": code,
                "name": quote.name,
                "market": quote.market,
                "qty": qty,
                "avg_price": avg_price,
                "last_price": quote.price,
                "return_pct": decision.return_pct,
                "net_return_pct": decision.net_return_pct,
                "peak_price": decision.peak_price,
                "peak_return_pct": decision.peak_return_pct,
                "floor_price": decision.floor_price,
                "breakeven_armed": decision.breakeven_armed,
                "trailing_armed": decision.trailing_armed,
                "verdict": verdict_to_save,
                "reason": decision.reason,
                "last_notified_at": last_notified_at,
                "updated_at": at_str,
            }

    if (total_qty == 0 or watch_entry_while_holding) and entry_targets:
        print(f"🔍 [관심 종목 매수 시점 감시] 미보유 관심 종목 {len(entry_targets)}개 점검 시작 ({at_str})")
        for item in entry_targets:
            code = str(item["code"]).strip()
            name = str(item.get("name", code)).strip()
            prev_entry = state["entries"].get(code)
            prev_verdict = prev_entry.get("verdict") if prev_entry else None

            try:
                quote = quote_fetcher(code)
                bars = bars_fetcher(code)
            except Exception as exc:
                print(f"⚠️ [{name}({code})] 시세/일봉 조회 실패: {exc}")
                continue

            if not quote.tradable:
                continue

            ind = compute_indicators(
                bars,
                quote.price,
                current_day=now.date(),
                current_low=quote.low_price,
                current_high=quote.high_price,
                lookback_days=entry_rules.lookback_days,
                ma_short_period=entry_rules.ma_short,
                ma_long_period=entry_rules.ma_long,
                rsi_period=entry_rules.rsi_period,
            )

            decision = evaluate_entry(
                price=quote.price,
                change_pct=quote.change_pct,
                ind=ind,
                prev_state=prev_entry,
                rules=entry_rules,
            )

            print(
                f"  - {quote.name}({code}): {quote.price:,}원 ({quote.change_pct:+.2f}%) "
                f"| 고점대비 {ind.pullback_from_high_pct if ind.pullback_from_high_pct is not None else '-'}% "
                f"| RSI {ind.rsi if ind.rsi is not None else '-'} "
                f"| {format_verdict(prev_verdict, default='-')} -> {format_verdict(decision.verdict)}"
            )

            verdict_to_save = decision.verdict
            last_notified_at = (prev_entry or {}).get("last_notified_at")

            if decision.should_notify:
                msg = format_entry_alert(
                    quote=quote,
                    ind=ind,
                    prev_verdict=prev_verdict,
                    decision=decision,
                )
                ok, err = notifier(msg)
                if ok:
                    alerts_sent += 1
                    last_notified_at = at_str
                    _record_event(
                        state,
                        at_str,
                        "ENTRY_VERDICT_CHANGED",
                        code,
                        quote.name,
                        f"{format_verdict(prev_verdict)} → {format_verdict(decision.verdict)} @ {quote.price:,}원 ({decision.reason})",
                    )
                else:
                    print(f"❌ [{name}({code})] 매수 알림 발송 실패(다음 주기 재시도): {err}")
                    verdict_to_save = prev_verdict

            state["entries"][code] = {
                "code": code,
                "name": quote.name,
                "market": quote.market,
                "last_price": quote.price,
                "change_pct": quote.change_pct,
                "rsi": ind.rsi,
                "ma_short": ind.ma_short,
                "ma_long": ind.ma_long,
                "recent_high": ind.recent_high,
                "pullback_from_high_pct": ind.pullback_from_high_pct,
                "verdict": verdict_to_save,
                "score": decision.score,
                "reason": decision.reason,
                "last_notified_at": last_notified_at,
                "updated_at": at_str,
            }

    # 의미 있는 상태 변화(모드, 포지션 값, 최고가, 판정, 이력)가 발생했을 때만 state.json을 갱신한다.
    # (매 10분 가격 미세 변동으로 인한 불필요한 Git 커밋 폭증을 막기 위해 의미 있는 필드를 비교)
    state_changed = _has_meaningful_change(json.loads(state_before), state)
    if state_changed:
        state["updated_at"] = at_str
        save_state(state, state_path)
        print(f"💾 상태 변화 기록 완료: {state_path}")
    else:
        print("✅ 판정 및 보호 상태 변화 없음 (알림 미발송 · state.json 유지)")

    return {
        "skipped": False,
        "mode": current_mode,
        "alerts_sent": alerts_sent,
        "state_changed": state_changed,
    }


def _has_meaningful_change(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """단순 현재가/시각 변동이 아닌, 실제 보유 구성·최고가·방어선·판정·이력의 변화를 감지한다."""
    if before.get("mode") != after.get("mode"):
        return True
    if len(before.get("history", [])) != len(after.get("history", [])):
        return True

    pos_keys = ("qty", "avg_price", "peak_price", "floor_price", "breakeven_armed", "trailing_armed", "verdict")
    b_pos = before.get("positions", {})
    a_pos = after.get("positions", {})
    if set(b_pos.keys()) != set(a_pos.keys()):
        return True
    for code, a_item in a_pos.items():
        b_item = b_pos.get(code, {})
        if any(b_item.get(k) != a_item.get(k) for k in pos_keys):
            return True

    ent_keys = ("verdict",)
    b_ent = before.get("entries", {})
    a_ent = after.get("entries", {})
    if set(b_ent.keys()) != set(a_ent.keys()):
        return True
    for code, a_item in a_ent.items():
        b_item = b_ent.get(code, {})
        if any(b_item.get(k) != a_item.get(k) for k in ent_keys):
            return True

    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="국내 주식 10분 감시 및 이익 보존 알림 봇")
    parser.add_argument(
        "--force",
        action="store_true",
        help="운영 시간(08:00~20:00) 및 휴장일 제한을 무시하고 즉시 1회 점검 실행 (테스트용)",
    )
    args = parser.parse_args()
    run_watch_cycle(force_hours=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
