import json
from pathlib import Path

import yfinance as yf

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def get_stock_quotes() -> list[dict]:
    config = load_config()
    results = []

    for item in config.get("stocks", []):
        name = item["name"]
        symbol = item["symbol"]
        currency = item.get("currency", "USD")

        try:
            hist = yf.Ticker(symbol).history(period="5d")
            if len(hist) < 2:
                raise ValueError("거래 데이터 부족")

            prev_close = float(hist["Close"].iloc[-2])
            last_close = float(hist["Close"].iloc[-1])
            change_pct = ((last_close - prev_close) / prev_close) * 100

            if change_pct > 0:
                icon = "📈"
            elif change_pct < 0:
                icon = "📉"
            else:
                icon = "➖"

            price_str = f"{last_close:,.0f}원" if currency == "KRW" else f"${last_close:,.2f}"
            results.append(
                {
                    "name": name,
                    "symbol": symbol,
                    "text": f"{icon} **{name}** ({symbol}): {price_str} ({change_pct:+.2f}%)",
                }
            )
        except Exception as e:
            results.append(
                {
                    "name": name,
                    "symbol": symbol,
                    "text": f"⚠️ **{name}** ({symbol}): 조회 실패 (`{e}`)",
                }
            )

    return results


if __name__ == "__main__":
    print("=== 📈 관심 주식 시세 ===")
    for stock in get_stock_quotes():
        print(stock["text"])
