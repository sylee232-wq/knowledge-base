import requests


def get_seoul_weather():
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": 37.5665,
        "longitude": 126.9780,
        "current_weather": True,
        "daily": "temperature_2m_max,temperature_2m_min",
        "timezone": "Asia/Seoul",
    }
    res = requests.get(url, params=params, timeout=10)
    res.raise_for_status()
    data = res.json()

    current = data["current_weather"]["temperature"]
    t_max = data["daily"]["temperature_2m_max"][0]
    t_min = data["daily"]["temperature_2m_min"][0]
    return current, t_min, t_max


def get_usd_krw():
    url = "https://api.frankfurter.app/latest?from=USD&to=KRW"
    res = requests.get(url, timeout=10)
    res.raise_for_status()
    data = res.json()
    return data["date"], data["rates"]["KRW"]


if __name__ == "__main__":
    current, t_min, t_max = get_seoul_weather()
    rate_date, krw = get_usd_krw()

    print("=== ☀️ 오늘의 브리핑 ===")
    print(f"서울 날씨: 현재 {current}°C (최저 {t_min}°C / 최고 {t_max}°C)")
    print(f"원/달러 환율 ({rate_date} 기준): 1 USD = {krw:,.2f} KRW")
