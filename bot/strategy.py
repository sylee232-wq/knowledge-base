"""보유 주식 이익 보존(본절 보호 + 트레일링 스탑) 및 무보유(0주) 시 매수 시점 판정 엔진.

설계 원칙 (progress_log.md 교훈 반영):
1. 순수 함수 구조: I/O, 네트워크, 전역 상태에 의존하지 않아 100% 단위 테스트가 가능합니다.
2. 매매(주문 실행) 기능은 절대 포함하지 않으며, 오직 판정(상태 코드·근거·가이드 가격)만 산출합니다.
3. 보유 종목 목적: '반드시 손해보지 않고 항상 일정 수준의 이익을 유지'
   - 매수 후 아직 보호 구간(`protect_activate_pct`, 기본 +2.0%)에 도달하지 못한 상태에서 하락하면 타이트한 초기 방어선(`tight_stop_loss_pct`, 기본 -2.5%)에서 즉시 방어 알림(STOP_LOSS)을 보냅니다.
   - 한 번이라도 +2.0% 이상 올라 본절 보호(`breakeven_armed`)가 켜지면 최소 수익 바닥선(`breakeven_floor_pct`, 기본 +0.5%, 수수료·세금 초과) 아래로 내려갈 때 즉시 본절 사수 매도 알림(PROTECT_PROFIT)을 냅니다.
   - 한 번이라도 +4.0%(`trailing_activate_pct`) 이상 오르면 최고점(`peak_price`)을 계속 추적하며, 최고점 대비 -2.0%(`trailing_drop_pct`) 이상 밀릴 때 이익 확정 매도 알림(TRAILING_TAKE_PROFIT)을 냅니다.
   - 목표 수익률(`target_take_profit_pct`, 기본 +12.0%) 도달 시 목표 익절 알림(TARGET_TAKE_PROFIT)을 내고 최고점 추적을 병행합니다.
4. 보유 주식이 0주일 때: 관심 종목(watchlist)의 20일 고점 대비 눌림목 + RSI 과매도/회복 + 단기 반등(5일 저점 대비 반등 또는 MA5 회복) 조합으로 매수 시점(WAIT / BUY_WATCH / BUY_SIGNAL)을 판정합니다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping

from fetch_stocks import TechnicalIndicators

HoldingVerdict = Literal[
    "HOLD",
    "PROTECTED_HOLD",
    "TRAILING_HOLD",
    "TARGET_TAKE_PROFIT",
    "TRAILING_TAKE_PROFIT",
    "PROTECT_PROFIT",
    "STOP_LOSS",
]

EntryVerdict = Literal[
    "WAIT",
    "BUY_WATCH",
    "BUY_SIGNAL",
]


@dataclass(frozen=True)
class HoldingRules:
    fee_tax_buffer_pct: float = 0.3
    tight_stop_loss_pct: float = -2.5
    tight_stop_recover_pct: float = -1.5
    protect_activate_pct: float = 2.0
    breakeven_floor_pct: float = 0.5
    trailing_activate_pct: float = 4.0
    trailing_drop_pct: float = 2.0
    trailing_min_profit_pct: float = 2.0
    target_take_profit_pct: float = 12.0

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> "HoldingRules":
        d = d or {}
        return cls(
            fee_tax_buffer_pct=float(d.get("fee_tax_buffer_pct", 0.3)),
            tight_stop_loss_pct=float(d.get("tight_stop_loss_pct", -2.5)),
            tight_stop_recover_pct=float(d.get("tight_stop_recover_pct", -1.5)),
            protect_activate_pct=float(d.get("protect_activate_pct", 2.0)),
            breakeven_floor_pct=float(d.get("breakeven_floor_pct", 0.5)),
            trailing_activate_pct=float(d.get("trailing_activate_pct", 4.0)),
            trailing_drop_pct=float(d.get("trailing_drop_pct", 2.0)),
            trailing_min_profit_pct=float(d.get("trailing_min_profit_pct", 2.0)),
            target_take_profit_pct=float(d.get("target_take_profit_pct", 12.0)),
        )


@dataclass(frozen=True)
class EntryRules:
    lookback_days: int = 20
    pullback_min_pct: float = -4.0
    pullback_max_pct: float = -18.0
    rsi_period: int = 14
    rsi_buy_max: float = 42.0
    rsi_watch_max: float = 50.0
    ma_short: int = 5
    ma_long: int = 20
    rebound_from_low_pct: float = 1.0

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> "EntryRules":
        d = d or {}
        return cls(
            lookback_days=int(d.get("lookback_days", 20)),
            pullback_min_pct=float(d.get("pullback_min_pct", -4.0)),
            pullback_max_pct=float(d.get("pullback_max_pct", -18.0)),
            rsi_period=int(d.get("rsi_period", 14)),
            rsi_buy_max=float(d.get("rsi_buy_max", 42.0)),
            rsi_watch_max=float(d.get("rsi_watch_max", 50.0)),
            ma_short=int(d.get("ma_short", 5)),
            ma_long=int(d.get("ma_long", 20)),
            rebound_from_low_pct=float(d.get("rebound_from_low_pct", 1.0)),
        )


@dataclass(frozen=True)
class HoldingDecision:
    verdict: HoldingVerdict
    return_pct: float
    net_return_pct: float
    peak_price: int
    peak_return_pct: float
    drop_from_peak_pct: float
    floor_price: int
    breakeven_armed: bool
    trailing_armed: bool
    reason: str
    should_notify: bool


@dataclass(frozen=True)
class EntryDecision:
    verdict: EntryVerdict
    score: int
    reason: str
    should_notify: bool


URGENT_HOLDING_VERDICTS: frozenset[str] = frozenset(
    {
        "STOP_LOSS",
        "PROTECT_PROFIT",
        "TRAILING_TAKE_PROFIT",
        "TARGET_TAKE_PROFIT",
    }
)


def calc_return_pct(price: float, avg_price: float) -> float:
    if avg_price <= 0:
        raise ValueError(f"평단가는 0보다 커야 합니다: {avg_price}")
    return round(((price - avg_price) / avg_price) * 100.0, 2)


def evaluate_holding(
    *,
    price: int,
    avg_price: float,
    prev_state: Mapping[str, Any] | None,
    rules: HoldingRules,
) -> HoldingDecision:
    """보유 종목의 현재가·평단가·직전 추적 상태를 바탕으로 이익 보존 판정을 수행한다."""
    prev_state = prev_state or {}
    prev_verdict: str | None = prev_state.get("verdict")

    # 평단가 또는 수량이 바뀐 새 포지션이면 최고가 추적 초기화
    prev_avg = prev_state.get("avg_price")
    if prev_avg is not None and float(prev_avg) != float(avg_price):
        prev_peak = price
        prev_breakeven_armed = False
        prev_trailing_armed = False
        prev_verdict = None
    else:
        prev_peak = int(prev_state.get("peak_price") or price)
        prev_breakeven_armed = bool(prev_state.get("breakeven_armed", False))
        prev_trailing_armed = bool(prev_state.get("trailing_armed", False))

    peak_price = max(prev_peak, price)
    ret_pct = calc_return_pct(price, avg_price)
    net_ret_pct = round(ret_pct - rules.fee_tax_buffer_pct, 2)
    peak_ret_pct = calc_return_pct(peak_price, avg_price)
    drop_from_peak_pct = round(((price - peak_price) / peak_price) * 100.0, 2) if peak_price > 0 else 0.0

    breakeven_armed = prev_breakeven_armed or (peak_ret_pct >= rules.protect_activate_pct)
    trailing_armed = prev_trailing_armed or (peak_ret_pct >= rules.trailing_activate_pct)

    # 현재 보호 바닥가(Floor Price) 산출
    if trailing_armed:
        trail_stop_price = round(peak_price * (1.0 - rules.trailing_drop_pct / 100.0))
        min_profit_price = round(avg_price * (1.0 + rules.trailing_min_profit_pct / 100.0))
        floor_price = max(trail_stop_price, min_profit_price)
    elif breakeven_armed:
        floor_price = round(avg_price * (1.0 + rules.breakeven_floor_pct / 100.0))
    else:
        floor_price = round(avg_price * (1.0 + rules.tight_stop_loss_pct / 100.0))

    # 판정 우선순위 결정
    verdict: HoldingVerdict
    reason: str

    # 1. 초기 손실 방어 (아직 본절 보호가 켜지기 전 손절선 이탈 또는 이미 손절 상태에서 회복 전)
    if ret_pct <= rules.tight_stop_loss_pct or (
        prev_verdict == "STOP_LOSS" and ret_pct <= rules.tight_stop_recover_pct
    ):
        verdict = "STOP_LOSS"
        reason = (
            f"원금 보호 방어선({rules.tight_stop_loss_pct:+.1f}%) 이탈 "
            f"(현재 수익률 {ret_pct:+.2f}%, 수수료 반영 {net_ret_pct:+.2f}%)"
        )
    # 2. 본절 보호가 켜진 상태에서 수익률이 최소 보장 바닥선(예: +0.5%) 이하로 밀림 → 절대 손실 금지 경보
    elif breakeven_armed and ret_pct <= rules.breakeven_floor_pct:
        verdict = "PROTECT_PROFIT"
        reason = (
            f"본절 사수 경보: 최고 +{peak_ret_pct:.2f}% 달성 후 최소 이익선(+{rules.breakeven_floor_pct:.1f}%) 위협 "
            f"(현재 {ret_pct:+.2f}% / 방어가 {floor_price:,}원)"
        )
    # 3. 트레일링 스탑이 켜진 상태에서 고점 대비 허용 하락폭(-2.0%) 이상 하락 또는 최소 트레일링 수익선 위협
    elif trailing_armed and (
        abs(drop_from_peak_pct) >= rules.trailing_drop_pct or ret_pct <= rules.trailing_min_profit_pct
    ):
        verdict = "TRAILING_TAKE_PROFIT"
        reason = (
            f"트레일링 익절 시점: 최고가 {peak_price:,}원(+{peak_ret_pct:.2f}%) 대비 {drop_from_peak_pct:.2f}% 하락 "
            f"(현재 수익률 {ret_pct:+.2f}% 확정 권고)"
        )
    # 4. 목표 수익률(+12%) 이상 구간 진입/유지
    elif ret_pct >= rules.target_take_profit_pct:
        verdict = "TARGET_TAKE_PROFIT"
        reason = (
            f"목표 수익률(+{rules.target_take_profit_pct:.1f}%) 달성! "
            f"(현재 {ret_pct:+.2f}%, 최고가 {peak_price:,}원 / 트레일링 방어가 {floor_price:,}원)"
        )
    # 5. 트레일링 추적 중 안정 보유
    elif trailing_armed:
        verdict = "TRAILING_HOLD"
        reason = (
            f"이익 추적 보유 중: 최고가 {peak_price:,}원(+{peak_ret_pct:.2f}%) 추적, "
            f"방어가 {floor_price:,}원 이상 이익 잠금 상태"
        )
    # 6. 본절 보호 활성화 상태 보유
    elif breakeven_armed:
        verdict = "PROTECTED_HOLD"
        reason = (
            f"본절 보호 활성화: 최소 +{rules.breakeven_floor_pct:.1f}%({floor_price:,}원) 이익 보존 확보"
        )
    # 7. 일반 보유
    else:
        verdict = "HOLD"
        reason = (
            f"보유 관찰 중 (본절 보호 활성화 +{rules.protect_activate_pct:.1f}% 전, "
            f"초기 방어선 {floor_price:,}원)"
        )

    # 알림 발송 조건:
    # - 직전 판정과 달라졌을 때 발송
    # - 최초 실행(prev_verdict is None)일 때는 긴급 매도/방어 판정(STOP_LOSS, PROTECT_PROFIT 등)이면 즉시 알리고, 평온한 HOLD 계열이면 상태만 기록
    if prev_verdict is None:
        should_notify = verdict in URGENT_HOLDING_VERDICTS
    else:
        should_notify = verdict != prev_verdict

    return HoldingDecision(
        verdict=verdict,
        return_pct=ret_pct,
        net_return_pct=net_ret_pct,
        peak_price=peak_price,
        peak_return_pct=peak_ret_pct,
        drop_from_peak_pct=drop_from_peak_pct,
        floor_price=floor_price,
        breakeven_armed=breakeven_armed,
        trailing_armed=trailing_armed,
        reason=reason,
        should_notify=should_notify,
    )


def evaluate_entry(
    *,
    price: int,
    change_pct: float,
    ind: TechnicalIndicators,
    prev_state: Mapping[str, Any] | None,
    rules: EntryRules,
) -> EntryDecision:
    """보유 주식이 0주일 때 관심 종목의 매수 시점(눌림목 + 과매도 회복 + 반등 확인)을 판정한다."""
    prev_verdict: str | None = (prev_state or {}).get("verdict")

    pullback = ind.pullback_from_high_pct
    rebound = ind.rebound_from_low_pct
    rsi = ind.rsi
    ma_s = ind.ma_short
    ma_l = ind.ma_long

    # 지표 데이터가 부족하면 관망
    if pullback is None or rsi is None:
        verdict: EntryVerdict = "WAIT"
        should_notify = prev_verdict is not None and prev_verdict != verdict
        return EntryDecision(
            verdict=verdict,
            score=0,
            reason="일봉 기술적 지표 데이터 부족으로 관망",
            should_notify=should_notify,
        )

    # 조건 점수화 (총 3대 핵심 축)
    # 1) 적정 눌림목 구간: 최근 20일 고점 대비 -4% ~ -18% 조정 (너무 깊은 폭락인 -18% 초과는 떨어지는 칼날 방지를 위해 주의)
    in_pullback_zone = rules.pullback_max_pct <= pullback <= rules.pullback_min_pct
    too_deep_crash = pullback < rules.pullback_max_pct

    # 2) RSI 메리트 구간
    rsi_strong = rsi <= rules.rsi_buy_max
    rsi_watch = rsi <= rules.rsi_watch_max

    # 3) 반등 확인 신호 (떨어지는 중이 아니라 바닥을 찍고 돌아서는지 확인 → 손실 방지 핵심!)
    rebound_confirmed = (
        (rebound is not None and rebound >= rules.rebound_from_low_pct and change_pct >= 0.0)
        or (ma_s is not None and price >= ma_s and change_pct > 0.0)
    )
    trend_healthy = ma_s is not None and ma_l is not None and (ma_s >= ma_l * 0.97)

    score = 0
    reasons: list[str] = []

    if in_pullback_zone:
        score += 1
        reasons.append(f"{rules.lookback_days}일 고점 대비 {pullback:.1f}% 눌림목")
    elif too_deep_crash:
        reasons.append(f"고점 대비 과도한 급락({pullback:.1f}%) 주의")

    if rsi_strong:
        score += 1
        reasons.append(f"RSI {rsi:.1f} 저평가(≤{rules.rsi_buy_max:.0f})")
    elif rsi_watch:
        reasons.append(f"RSI {rsi:.1f} 중립하단")

    if rebound_confirmed:
        score += 1
        reasons.append(f"단기 저점 대비 +{rebound or 0.0:.1f}% 반등 확인")

    # 최종 매수 시점 판정
    if not too_deep_crash and in_pullback_zone and rsi_watch and rebound_confirmed and (rsi_strong or trend_healthy):
        verdict = "BUY_SIGNAL"
        summary = "매수 적기 포착: " + " + ".join(reasons)
    elif not too_deep_crash and ((in_pullback_zone and rsi_watch) or (rsi_strong and rebound_confirmed)):
        verdict = "BUY_WATCH"
        summary = "매수 관심(분할 진입 대기): " + (" + ".join(reasons) or "조정 구간 진입")
    else:
        verdict = "WAIT"
        summary = (
            f"관망 (고점대비 {pullback:+.1f}%, RSI {rsi:.1f}"
            + (f", MA{rules.ma_short} {ma_s:,.0f}원)" if ma_s else ")")
        )

    if prev_verdict is None:
        # 최초 감시 시작 시에는 BUY_SIGNAL일 때만 즉시 알림, WAIT/BUY_WATCH는 상태만 기록
        should_notify = verdict == "BUY_SIGNAL"
    else:
        should_notify = verdict != prev_verdict

    return EntryDecision(
        verdict=verdict,
        score=score,
        reason=summary,
        should_notify=should_notify,
    )
