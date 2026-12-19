import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from fetch_data import get_seoul_weather, get_usd_krw
from fetch_stocks import get_stock_quotes
from fetch_news import get_keyword_news

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT_DIR / "reports"


def build_report() -> tuple[str, str, str]:
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%Y-%m-%d %H:%M KST")

    try:
        current, t_min, t_max = get_seoul_weather()
        weather_line = f"현재 {current}°C (최저 {t_min}°C / 최고 {t_max}°C)"
    except Exception as e:
        weather_line = f"⚠️ 날씨 조회 실패: {e}"

    try:
        rate_date, krw = get_usd_krw()
        rate_line = f"1 USD = {krw:,.2f} KRW ({rate_date} 기준)"
    except Exception as e:
        rate_line = f"⚠️ 환율 조회 실패: {e}"

    stocks = get_stock_quotes()
    news_by_kw = get_keyword_news()

    # 1) 마크다운 리포트 파일용
    stock_md = "\n".join(f"- {s['text']}" for s in stocks) or "- 등록된 종목 없음"
    news_md_parts = []
    for kw, articles in news_by_kw.items():
        lines = [f"### [{kw}]"]
        for art in articles:
            if art["link"]:
                lines.append(f"- [{art['title']}]({art['link']})")
            else:
                lines.append(f"- {art['title']}")
        news_md_parts.append("\n".join(lines))
    news_md = "\n\n".join(news_md_parts) or "- 등록된 키워드 없음"

    md_content = f"""---
date: {today}
tags: [자동리포트, 날씨, 환율, 주식, 뉴스]
status: auto
---

# {today} 종합 일일 브리핑

> 생성 시각: {time_str}

## ☀️ 날씨 & 💵 환율
| 항목 | 내용 |
|------|------|
| ☀️ 서울 날씨 | {weather_line} |
| 💵 원/달러 환율 | {rate_line} |

## 📈 관심 주식 시세
{stock_md}

## 📰 키워드 최신 뉴스
{news_md}
"""

    # 2) 텔레그램 발송용 (가독성 최적화)
    stock_tg = "\n".join(s["text"].replace("**", "") for s in stocks)
    news_tg_parts = []
    for kw, articles in news_by_kw.items():
        lines = [f"[{kw}]"]
        for idx, art in enumerate(articles, 1):
            lines.append(f"{idx}. {art['title']}")
        news_tg_parts.append("\n".join(lines))
    news_tg = "\n\n".join(news_tg_parts)

    tg_content = (
        f"🌅 {today} 종합 일일 브리핑 ({time_str})\n\n"
        f"☀️ 서울 날씨: {weather_line}\n"
        f"💵 원/달러 환율: {rate_line}\n\n"
        f"📈 관심 주식\n{stock_tg}\n\n"
        f"📰 주요 뉴스\n{news_tg}"
    )

    return today, md_content, tg_content


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("ℹ️ 텔레그램 Secrets가 설정되지 않아 알림 발송을 건너뜁니다.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    res = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        },
        timeout=10,
    )
    res.raise_for_status()
    print("📨 텔레그램 알림 발송 완료!")


def main():
    REPORTS_DIR.mkdir(exist_ok=True)
    today, md_content, tg_content = build_report()
    output_path = REPORTS_DIR / f"{today}-daily-briefing.md"
    output_path.write_text(md_content, encoding="utf-8")
    print(f"✅ 리포트 생성 완료: {output_path}")
    send_telegram(tg_content)


if __name__ == "__main__":
    main()
