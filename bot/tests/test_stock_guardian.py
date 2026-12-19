"""국내 주식 이익 보존 & 매수 시점 감시 봇 종합 단위 테스트 (표준 unittest 기반)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

# requests가 없는 로컬 샌드박스에서도 테스트할 수 있도록 더미 모듈 주입
if "requests" not in sys.modules:
    sys.modules["requests"] = mock.MagicMock()

BOT_DIR = Path(__file__).resolve().parents[1]
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

from fetch_stocks import (  # noqa: E402
    KST,
    DailyBar,
    DomesticQuote,
    compute_indicators,
    is_market_operating,
    parse_fchart_xml,
    parse_naver_realtime,
)
from stock_watcher import load_state, run_watch_cycle  # noqa: E402
from strategy import EntryRules, HoldingRules, evaluate_entry, evaluate_holding  # noqa: E402


def _make_quote(code: str = "005930", name: str = "삼성전자", price: int = 200000, chg: float = 1.0) -> DomesticQuote:
    return DomesticQuote(
        code=code,
        name=name,
        market="KOSPI",
        price=price,
        change_pct=chg,
        open_price=price - 1000,
        high_price=price + 1000,
        low_price=price - 2000,
        traded_at=datetime(2026, 12, 21, 10, 0, tzinfo=KST),
        market_status="OPEN",
        session="regularMarket",
        tradable=True,
        volume=1000000,
    )


class TestMarketHours(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = {"market_hours": {"start": "08:00", "end": "20:00", "weekdays_only": True}}
        self.hols = {date(2026, 12, 25)}

    def test_operating_hours_boundaries(self) -> None:
        # 월요일 07:59 -> 미운영
        ok, _ = is_market_operating(datetime(2026, 12, 21, 7, 59, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertFalse(ok)

        # 월요일 08:00 -> 프리마켓 시작 (운영)
        ok, _ = is_market_operating(datetime(2026, 12, 21, 8, 0, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertTrue(ok)

        # 월요일 20:00 -> 애프터마켓 종료 정각 (운영)
        ok, _ = is_market_operating(datetime(2026, 12, 21, 20, 0, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertTrue(ok)

        # 월요일 20:01 -> 미운영
        ok, _ = is_market_operating(datetime(2026, 12, 21, 20, 1, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertFalse(ok)

    def test_weekend_and_holiday_blocked(self) -> None:
        # 토요일 10:00 -> 미운영
        ok, _ = is_market_operating(datetime(2026, 12, 19, 10, 0, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertFalse(ok)

        # 성탄절(금요일) 10:00 -> 휴장일 미운영
        ok, _ = is_market_operating(datetime(2026, 12, 25, 10, 0, tzinfo=KST), config=self.cfg, holidays=self.hols)
        self.assertFalse(ok)


class TestNaverParsers(unittest.TestCase):
    def test_after_market_over_price_selected(self) -> None:
        sample = {
            "datas": [
                {
                    "itemCode": "005930",
                    "stockName": "삼성전자",
                    "stockExchangeType": {"name": "KOSPI"},
                    "closePriceRaw": "180000",
                    "fluctuationsRatioRaw": "0.50",
                    "localTradedAt": "2026-12-21T15:30:00+09:00",
                    "marketStatus": "CLOSE",
                    "tradeStopType": {"code": "1"},
                    "tradableStatus": "tradable",
                    "overMarketPriceInfo": {
                        "tradingSessionType": "AFTER_MARKET",
                        "overMarketStatus": "OPEN",
                        "overPrice": "182,500",
                        "fluctuationsRatio": "1.89",
                        "localTradedAt": "2026-12-21T18:10:00+09:00",
                    },
                }
            ]
        }
        q = parse_naver_realtime(sample)
        self.assertEqual(q.price, 182500)
        self.assertAlmostEqual(q.change_pct, 1.89)
        self.assertEqual(q.session, "AFTER_MARKET")

    def test_fchart_xml_and_indicators(self) -> None:
        xml_lines = ['<protocol><chartdata symbol="005930">']
        start = date(2026, 11, 1)
        # 25일간 100,000 -> 110,000 상승 후 100,000 조정 시뮬레이션
        prices = [100000 + i * 1000 for i in range(11)] + [110000 - i * 800 for i in range(1, 16)]
        for idx, p in enumerate(prices):
            d = (start + timedelta(days=idx)).strftime("%Y%m%d")
            xml_lines.append(f'<item data="{d}|{p}|{p+500}|{p-500}|{p}|100000" />')
        xml_lines.append("</chartdata></protocol>")

        bars = parse_fchart_xml("\n".join(xml_lines))
        self.assertEqual(len(bars), len(prices))
        ind = compute_indicators(bars, current_price=99500, current_day=start + timedelta(days=40))
        self.assertIsNotNone(ind.rsi)
        self.assertIsNotNone(ind.ma_short)
        self.assertIsNotNone(ind.ma_long)
        self.assertLess(ind.pullback_from_high_pct, -5.0)


class TestHoldingProtectionStrategy(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = HoldingRules()  # protect +2%, floor +0.5%, trailing +4% / drop -2%, tight stop -2.5%

    def test_breakeven_lock_prevents_loss(self) -> None:
        avg = 100000
        # 1) +2.5% 상승 -> PROTECTED_HOLD (본절 보호 활성화)
        d1 = evaluate_holding(price=102500, avg_price=avg, prev_state=None, rules=self.rules)
        self.assertEqual(d1.verdict, "PROTECTED_HOLD")
        self.assertTrue(d1.breakeven_armed)
        self.assertEqual(d1.floor_price, 100500)

        prev = {
            "avg_price": avg,
            "peak_price": d1.peak_price,
            "breakeven_armed": d1.breakeven_armed,
            "trailing_armed": d1.trailing_armed,
            "verdict": d1.verdict,
        }

        # 2) 가격이 100,400원(+0.4%)으로 밀리면 손실 나기 전에 즉시 PROTECT_PROFIT 알림!
        d2 = evaluate_holding(price=100400, avg_price=avg, prev_state=prev, rules=self.rules)
        self.assertEqual(d2.verdict, "PROTECT_PROFIT")
        self.assertTrue(d2.should_notify)

    def test_trailing_stop_locks_in_profit(self) -> None:
        avg = 100000
        # 1) +8.0% (108,000원) 상승 -> TRAILING_HOLD
        d1 = evaluate_holding(price=108000, avg_price=avg, prev_state=None, rules=self.rules)
        self.assertEqual(d1.verdict, "TRAILING_HOLD")
        self.assertTrue(d1.trailing_armed)

        prev = {
            "avg_price": avg,
            "peak_price": d1.peak_price,
            "breakeven_armed": d1.breakeven_armed,
            "trailing_armed": d1.trailing_armed,
            "verdict": d1.verdict,
        }

        # 2) 최고가 108,000원 대비 -2.2% 하락한 105,600원(+5.6% 이익 구간) 도달 -> TRAILING_TAKE_PROFIT 알림
        d2 = evaluate_holding(price=105600, avg_price=avg, prev_state=prev, rules=self.rules)
        self.assertEqual(d2.verdict, "TRAILING_TAKE_PROFIT")
        self.assertTrue(d2.should_notify)


class TestWatcherCycleAndZeroHoldingMode(unittest.TestCase):
    def _build_bars_for_buy_signal(self) -> list[DailyBar]:
        start = date(2026, 11, 1)
        # 고점 110,000원에서 97,000원까지 연속 하락해 RSI 과매도 & 눌림목 형성
        prices = [110000 - i * 650 for i in range(21)]
        return [
            DailyBar(
                day=start + timedelta(days=i),
                open=p,
                high=p + 300,
                low=p - 500,
                close=p,
                volume=500000,
            )
            for i, p in enumerate(prices)
        ]

    def test_alert_only_on_change_and_retry_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            state_path = tmp_dir / "state.json"
            hol_path = tmp_dir / "holidays.json"

            cfg_path.write_text(
                json.dumps(
                    {
                        "market_hours": {"start": "08:00", "end": "20:00", "weekdays_only": True},
                        "holdings": [{"code": "005930", "name": "삼성전자", "qty": 10, "avg_price": 100000}],
                        "watchlist": [{"code": "005930", "name": "삼성전자"}],
                        "rules": {},
                    }
                ),
                encoding="utf-8",
            )
            hol_path.write_text(json.dumps({"dates": []}), encoding="utf-8")

            sent_messages: list[str] = []

            # 1차: 평온한 HOLD (+1.0%) -> 최초 등록 시 긴급 상태가 아니므로 알림 0건, 상태는 기록됨
            res1 = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 0, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=lambda c: _make_quote(c, price=101000),
                notifier=lambda msg: (sent_messages.append(msg) or True, "sent"),
            )
            self.assertEqual(res1["alerts_sent"], 0)
            self.assertTrue(res1["state_changed"])

            # 2차: 여전히 HOLD이며 최고가(101,000원) 미갱신(100,800원) -> 판정·최고가·방어선 모두 변화 없으므로 알림 0건, state_changed False
            res2 = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 10, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=lambda c: _make_quote(c, price=100800),
                notifier=lambda msg: (sent_messages.append(msg) or True, "sent"),
            )
            self.assertEqual(res2["alerts_sent"], 0)
            self.assertFalse(res2["state_changed"])

            # 3차: +2.5% 상승(PROTECTED_HOLD 전이)이나 네트워크 오류로 텔레그램 실패 -> 직전 verdict(HOLD) 유지!
            res3 = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 20, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=lambda c: _make_quote(c, price=102500),
                notifier=lambda msg: (False, "network_down"),
            )
            self.assertEqual(res3["alerts_sent"], 0)
            st3 = load_state(state_path)
            self.assertEqual(st3["positions"]["005930"]["verdict"], "HOLD")

            # 4차: 다음 10분 주기 정상 복구 -> 누락 없이 PROTECTED_HOLD 알림 1건 발송!
            res4 = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 30, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=lambda c: _make_quote(c, price=102500),
                notifier=lambda msg: (sent_messages.append(msg) or True, "sent"),
            )
            self.assertEqual(res4["alerts_sent"], 1)
            self.assertIn("HOLD(보유) → PROTECTED_HOLD(보유)", sent_messages[-1])
            st4 = load_state(state_path)
            self.assertEqual(st4["positions"]["005930"]["verdict"], "PROTECTED_HOLD")

            # 5차: 보유 수량을 0으로 변경 -> 자동으로 ENTRY_HUNT(매수 시점 포착) 모드 전환 & 청산 이력 기록!
            cfg_path.write_text(
                json.dumps(
                    {
                        "market_hours": {"start": "08:00", "end": "20:00", "weekdays_only": True},
                        "holdings": [{"code": "005930", "name": "삼성전자", "qty": 0, "avg_price": 0}],
                        "watchlist": [{"code": "005930", "name": "삼성전자"}],
                        "rules": {},
                    }
                ),
                encoding="utf-8",
            )
            bars = self._build_bars_for_buy_signal()
            # 저점(96,500) 대비 반등한 99,000원(+1.5%) 시세 제공 -> BUY_SIGNAL 포착 알림!
            res5 = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 40, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=lambda c: DomesticQuote(
                    code=c,
                    name="삼성전자",
                    market="KOSPI",
                    price=99000,
                    change_pct=1.5,
                    open_price=97500,
                    high_price=99200,
                    low_price=96500,
                    traded_at=datetime(2026, 12, 21, 10, 40, tzinfo=KST),
                    market_status="OPEN",
                    session="regularMarket",
                    tradable=True,
                    volume=2000000,
                ),
                bars_fetcher=lambda c: bars,
                notifier=lambda msg: (sent_messages.append(msg) or True, "sent"),
            )
            self.assertEqual(res5["mode"], "ENTRY_HUNT")
            self.assertEqual(res5["alerts_sent"], 1)
            self.assertIn("최초감시 → BUY_SIGNAL(매수)", sent_messages[-1])
            st5 = load_state(state_path)
            self.assertEqual(st5["mode"], "ENTRY_HUNT")
            self.assertEqual(st5["positions"]["005930"]["verdict"], "CLOSED")
            self.assertEqual(st5["entries"]["005930"]["verdict"], "BUY_SIGNAL")
            events = [h["event"] for h in st5["history"]]
            self.assertIn("MODE_CHANGED", events)
            self.assertIn("POSITION_CLOSED", events)
            self.assertIn("ENTRY_VERDICT_CHANGED", events)

    def test_simultaneous_holding_and_watchlist_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            state_path = tmp_dir / "state.json"
            hol_path = tmp_dir / "holidays.json"

            cfg_path.write_text(
                json.dumps(
                    {
                        "watch_entry_while_holding": True,
                        "market_hours": {"start": "08:00", "end": "20:00", "weekdays_only": True},
                        "holdings": [{"code": "005930", "name": "삼성전자", "qty": 10, "avg_price": 100000}],
                        "watchlist": [
                            {"code": "005930", "name": "삼성전자"},
                            {"code": "000660", "name": "SK하이닉스"},
                        ],
                        "rules": {},
                    }
                ),
                encoding="utf-8",
            )
            hol_path.write_text(json.dumps({"dates": []}), encoding="utf-8")

            bars = self._build_bars_for_buy_signal()
            sent_messages: list[str] = []

            def fake_quote(code: str) -> DomesticQuote:
                if code == "005930":
                    return _make_quote("005930", "삼성전자", price=101000)
                return DomesticQuote(
                    code=code,
                    name="SK하이닉스",
                    market="KOSPI",
                    price=99000,
                    change_pct=1.5,
                    open_price=97500,
                    high_price=99200,
                    low_price=96500,
                    traded_at=datetime(2026, 12, 21, 10, 0, tzinfo=KST),
                    market_status="OPEN",
                    session="regularMarket",
                    tradable=True,
                    volume=2000000,
                )

            res = run_watch_cycle(
                now=datetime(2026, 12, 21, 10, 0, tzinfo=KST),
                config_path=cfg_path,
                state_path=state_path,
                holidays_path=hol_path,
                quote_fetcher=fake_quote,
                bars_fetcher=lambda c: bars,
                notifier=lambda msg: (sent_messages.append(msg) or True, "sent"),
            )

            self.assertEqual(res["mode"], "HOLDING_AND_ENTRY")
            self.assertEqual(res["alerts_sent"], 1)
            st = load_state(state_path)
            # 보유 중인 삼성전자는 positions에서만 감시되고 entries에는 중복 감시되지 않음
            self.assertIn("005930", st["positions"])
            self.assertNotIn("005930", st["entries"])
            # 미보유 관심 종목인 SK하이닉스는 entries에서 매수 시점이 포착됨
            self.assertEqual(st["entries"]["000660"]["verdict"], "BUY_SIGNAL")
            self.assertIn("SK하이닉스", sent_messages[0])
            self.assertIn("BUY_SIGNAL(매수)", sent_messages[0])


if __name__ == "__main__":
    unittest.main()
