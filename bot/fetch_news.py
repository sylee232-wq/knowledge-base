import json
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

import requests

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def get_keyword_news() -> dict[str, list[dict]]:
    config = load_config()
    keywords = config.get("news_keywords", [])
    limit = int(config.get("news_limit", 3))
    news_by_keyword: dict[str, list[dict]] = {}

    for keyword in keywords:
        url = (
            f"https://news.google.com/rss/search?"
            f"q={quote(keyword)}&hl=ko&gl=KR&ceid=KR:ko"
        )
        try:
            res = requests.get(url, timeout=10)
            res.raise_for_status()
            root = ET.fromstring(res.text)
            items = []
            for item in root.findall(".//item")[:limit]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                if title and link:
                    items.append({"title": title, "link": link})
            news_by_keyword[keyword] = items
        except Exception as e:
            news_by_keyword[keyword] = [{"title": f"⚠️ 뉴스 조회 실패: {e}", "link": ""}]

    return news_by_keyword


if __name__ == "__main__":
    print("=== 📰 키워드 최신 뉴스 ===")
    for kw, articles in get_keyword_news().items():
        print(f"\n[{kw}]")
        for idx, art in enumerate(articles, 1):
            print(f"  {idx}. {art['title']}")
