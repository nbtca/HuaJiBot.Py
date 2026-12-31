import json
from datetime import datetime
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from huaji_port.huaji.services import TZ, Services
from huaji_port.huaji.weather import weather_answer

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 31, 10, 39, tzinfo=TZ)


@pytest.fixture
def forecast():
    return {
        "timezone": "Asia/Shanghai",
        "current": {
            "time": "2026-12-31T10:30",
            "temperature_2m": 11,
            "weather_code": 3,
        },
        "daily": {
            "time": ["2026-12-31", "2027-01-01"],
            "weather_code": [51, 0],
            "temperature_2m_min": [6.3, -1.4],
            "temperature_2m_max": [12.3, 6.3],
            "precipitation_probability_max": [51, 0],
        },
    }


@pytest.fixture
def services(forecast):
    service = Services({})
    service.download = AsyncMock(return_value=json.dumps(forecast).encode())
    return service


async def test_today_uses_city_coordinates_and_credits_the_forecast(services):
    reply = await weather_answer(services, "今天宁波的天气怎么样？", NOW)
    assert "宁波" in reply and "北京时间" in reply
    assert "10:30" in reply and "阴" in reply and "11°C" in reply
    assert "今天" in reply and "毛毛雨" in reply and "6.3～12.3°C" in reply
    assert "51%" in reply and "明天" not in reply
    assert "https://open-meteo.com" in reply and "CC BY 4.0" in reply
    assert len(reply) < 300
    url = urlsplit(services.download.await_args.args[0])
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "api.open-meteo.com",
        "/v1/forecast",
    )
    query = parse_qs(url.query)
    assert abs(float(query["latitude"][0]) - 29.88) < 0.05
    assert abs(float(query["longitude"][0]) - 121.55) < 0.05
    assert query["timezone"] == ["Asia/Shanghai"]
    assert "宁波" not in str(query)


async def test_today_and_tomorrow_share_one_download_across_new_year(services):
    both = await weather_answer(services, "宁波市今明两日天气", NOW)
    tomorrow = await weather_answer(services, "请问，明天宁波会下雨吗？", NOW)
    assert "今天" in both and "明天" in both and "12.3°C" in both and "-1.4" in both
    assert "明天" in tomorrow and "晴" in tomorrow and "0%" in tomorrow
    assert "今天" not in tomorrow and "10:30" not in tomorrow
    services.download.assert_awaited_once()


@pytest.mark.parametrize(
    "text",
    ["北京现在天气如何", "杭州市的天气", "查一下上海明天气温多少度", "广州今天多少度"],
)
async def test_common_cities_do_not_require_a_geocoding_request(services, text):
    answer = await weather_answer(services, text, NOW)
    assert "open-meteo.com" in answer
    services.download.assert_awaited_once()


@pytest.mark.parametrize(
    "text",
    [
        "你好",
        "天气预报的原理是什么？",
        "帮我写一首关于天气的诗",
        "今天天气不错",
        "水的沸点是多少度？",
        "直角多少度",
    ],
)
async def test_unrelated_questions_are_left_for_the_model(services, text):
    assert await weather_answer(services, text, NOW) is None
    services.download.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "今天天气怎么样",
        "宁波和北京天气",
        "后天宁波天气",
        "巴黎天气",
        "张三在群123456问宁波天气",
        "宁波" * 50 + "天气",
    ],
)
async def test_request_requires_one_known_city_and_supported_dates(services, text):
    answer = await weather_answer(services, text, NOW)
    assert "城市" in answer and "明天" in answer
    services.download.assert_not_awaited()


@pytest.mark.parametrize(
    "stamp", ["2026-12-31T09:45", "2026-12-31T11:00", "2026-12-30T10:30"]
)
async def test_rejects_stale_or_future_conditions(services, forecast, stamp):
    forecast["current"]["time"] = stamp
    services.download.return_value = json.dumps(forecast).encode()
    reply = await weather_answer(services, "宁波天气", NOW)
    assert "稍后" in reply and "°C" not in reply


@pytest.mark.parametrize(
    ("key", "values"),
    [
        ("time", ["2026-12-30", "2026-12-31"]),
        ("weather_code", [999, 3]),
        ("weather_code", [False, 3]),
        ("temperature_2m_min", [20, 0]),
        ("temperature_2m_max", [float("nan"), 0]),
        ("precipitation_probability_max", [None, 99]),
    ],
)
async def test_malformed_forecast_does_not_become_a_weather_report(
    services, forecast, key, values
):
    forecast["daily"][key] = values
    services.download.return_value = json.dumps(forecast).encode()
    reply = await weather_answer(services, "宁波天气", NOW)
    assert "稍后" in reply and "°C" not in reply


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientError()])
async def test_failed_download_explains_unavailability(services, error):
    services.download.side_effect = error
    reply = await weather_answer(services, "宁波天气", NOW)
    assert "稍后" in reply and "°C" not in reply
