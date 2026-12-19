import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from fetch_data import get_seoul_weather, get_usd_krw

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT_DIR / "reports"


def build_report() -> tuple[str, str]:
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%Y-%m-%d %H:%M KST")

    try:
        current, t_min, t_max = get_seoul_weather()
        weather_line = f"현재 **{current}°C** (최저 {t_min}°C / 최고 {t_max}°C)"
    except Exception as e:
        weather_line = f"⚠️ 날씨 조회 실패: `{e}`"

    try:
        rate_date, krw = get_usd_krw()
        rate_line = f"**1 USD = {krw:,.2f} KRW** ({rate_date} 기준)"
    except Exception as e:
        rate_line = f"⚠️ 환율 조회 실패: `{e}`"

    content = f"""---
date: {today}
tags: [자동리포트, 날씨, 환율]
status: auto
---

# {today} 일일 브리핑

> 생성 시각: {time_str}

| 항목 | 내용 |
|------|------|
| ☀️ 서울 날씨 | {weather_line} |
| 💵 원/달러 환율 | {rate_line} |
"""
    return today, content


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("ℹ️ 텔레그램 Secrets가 설정되지 않아 알림 발송을 건너뜁니다.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    res = requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=10)
    res.raise_for_status()
    print("📨 텔레그램 알림 발송 완료!")


def main():
    REPORTS_DIR.mkdir(exist_ok=True)
    today, content = build_report()
    output_path = REPORTS_DIR / f"{today}-daily-briefing.md"
    output_path.write_text(content, encoding="utf-8")
    print(f"✅ 리포트 생성 완료: {output_path}")
    send_telegram(content)


if __name__ == "__main__":
    main()
