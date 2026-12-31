"""Answer explicit city forecasts without sending the question to a provider."""

import json
import re
from datetime import datetime, timedelta

import aiohttp

# City centres from Natural Earth 1:10m Populated Places (public domain).
_CITIES = {
    "宁波": (29.882, 121.548),
    "杭州": (30.252, 120.168),
    "温州": (28.022, 120.648),
    "绍兴": (30.002, 120.568),
    "金华": (29.120, 119.650),
    "嘉兴": (30.772, 120.748),
    "湖州": (30.872, 120.098),
    "衢州": (28.970, 118.870),
    "丽水": (28.450, 119.900),
    "北京": (39.931, 116.386),
    "天津": (39.132, 117.198),
    "上海": (31.218, 121.435),
    "南京": (32.052, 118.778),
    "苏州": (31.302, 120.618),
    "无锡": (31.582, 120.298),
    "合肥": (31.852, 117.278),
    "福州": (26.082, 119.298),
    "厦门": (24.452, 118.078),
    "南昌": (28.682, 115.878),
    "济南": (36.677, 116.993),
    "青岛": (36.092, 120.328),
    "郑州": (34.757, 113.663),
    "武汉": (30.582, 114.268),
    "长沙": (28.202, 112.968),
    "广州": (23.147, 113.323),
    "深圳": (22.554, 114.120),
    "南宁": (22.822, 108.318),
    "海口": (20.050, 110.320),
    "重庆": (29.567, 106.593),
    "成都": (30.672, 104.068),
    "贵阳": (26.582, 106.718),
    "昆明": (25.072, 102.678),
    "拉萨": (29.645, 91.100),
    "西安": (34.277, 108.893),
    "兰州": (36.058, 103.790),
    "西宁": (36.622, 101.768),
    "银川": (38.470, 106.271),
    "乌鲁木齐": (43.807, 87.573),
    "石家庄": (38.052, 114.478),
    "太原": (37.877, 112.543),
    "呼和浩特": (40.822, 111.658),
    "沈阳": (41.807, 123.448),
    "长春": (43.867, 125.338),
    "哈尔滨": (45.752, 126.648),
}
_WMO = {
    0: "晴",
    1: "少云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "毛毛雨",
    53: "中等毛毛雨",
    55: "较强毛毛雨",
    56: "轻微冻毛毛雨",
    57: "较强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴小冰雹",
    99: "雷暴伴大冰雹",
}
_QUESTION = re.compile(
    r"(?:天气(?:预报|情况)?(?:怎么样|如何|咋样|怎样|好不好|好吗)?"
    r"|气温(?:如何|怎么样|多少度?)?|多少度|会不会下雨|会?下雨吗)[呢呀啊]?[？?。！!]*$"
)
_WHEN = r"今天|今日|现在|明天|明日|今明(?:两[天日])?|今天和明天"
_PLACE = re.compile(
    r"(?:(?:请问|请|帮我|麻烦)[，,]?)?(?:查询|查一下|查下|查查|查|看看|看一下|告诉我)?"
    rf"({_WHEN})?({'|'.join(_CITIES)})市?({_WHEN})?的?"
)
_SCOPE = "目前只能查部分国内城市今天、明天或今明两天的天气。请写一个城市名，例如“宁波明天天气”。"
FORECAST_CREDIT = "天气数据由 Open-Meteo 提供，已整理成中文。\nhttps://open-meteo.com/ CC BY 4.0 https://creativecommons.org/licenses/by/4.0/"


def _number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("Invalid forecast value")
    return value


def _condition(code):
    if type(code) is not int:
        raise ValueError("Invalid weather code")
    return _WMO[code]


def _report(data, city, days, now):
    current = data["current"]
    stamp = datetime.fromisoformat(current["time"])
    if data["timezone"] != "Asia/Shanghai" or stamp.tzinfo is not None:
        raise ValueError("Unexpected forecast timezone")
    age = now - stamp.replace(tzinfo=now.tzinfo)
    if stamp.date() != now.date() or not timedelta() <= age <= timedelta(minutes=30):
        raise ValueError("Forecast outside freshness window")
    lines = [f"{city}天气（北京时间）"]
    if 0 in days:
        temp = _number(current["temperature_2m"], -100, 70)
        condition = _condition(current["weather_code"])
        lines.append(f"{stamp:%H:%M} 预计{condition}，气温 {temp:g}°C。")
    daily = data["daily"]
    for i in days:
        date = now.date() + timedelta(days=i)
        if daily["time"][i] != date.isoformat():
            raise ValueError("Unexpected forecast date")
        low = _number(daily["temperature_2m_min"][i], -100, 70)
        high = _number(daily["temperature_2m_max"][i], low, 70)
        rain = _number(daily["precipitation_probability_max"][i], 0, 100)
        condition = _condition(daily["weather_code"][i])
        day = "明天" if i else "今天"
        lines.append(
            f"{day}（{date:%m-%d}）{condition}，{low:g}～{high:g}°C，单小时降水概率最高 {rain:g}%。"
        )
    return "\n".join([*lines, FORECAST_CREDIT])


async def weather_answer(services, text, now) -> str | None:
    """Return a Beijing-time forecast, or None for unrelated questions."""
    text = text.strip().replace(" ", "")
    question = _QUESTION.search(text)
    if not question:
        return None
    place = _PLACE.fullmatch(text[: question.start()]) if len(text) <= 40 else None
    if not place:
        return None if question[0].startswith("多少度") else _SCOPE
    before, city, after = place.groups()
    if before and after:
        return _SCOPE
    when = before or after or "今天"
    if when.startswith("今明") or when == "今天和明天":
        days = (0, 1)
    else:
        days = (1,) if when.startswith("明") else (0,)
    lat, lon = _CITIES[city]
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,weather_code"
        "&daily=weather_code,temperature_2m_min,temperature_2m_max,precipitation_probability_max"
        f"&timezone=Asia%2FShanghai&start_date={now.date()}&end_date={now.date() + timedelta(days=1)}"
    )
    try:
        raw = await services.fetch(url, ttl=300)
        return _report(json.loads(raw), city, days, now)
    except (aiohttp.ClientError, OSError, ValueError, KeyError, IndexError, TypeError):
        return f"暂时无法确认{city}的最新天气，请稍后再试。"
