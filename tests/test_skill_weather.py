import httpx

from jarvis.skills import SkillContext
from jarvis.skills.builtin.weather import GetWeather, WeatherParams

FORECAST = {
    "current": {
        "temperature_2m": 78.4,
        "apparent_temperature": 81.2,
        "relative_humidity_2m": 70,
        "weather_code": 2,
        "wind_speed_10m": 9.6,
    },
    "daily": {
        "time": ["2026-12-02"],
        "weather_code": [61],
        "temperature_2m_max": [82.1],
        "temperature_2m_min": [64.9],
        "precipitation_probability_max": [60],
        "sunrise": ["2026-12-02T07:04"],
        "sunset": ["2026-12-02T17:29"],
    },
}


async def test_home_weather(ctx: SkillContext, http_handler) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=FORECAST)

    http_handler["fn"] = handler
    result = await GetWeather(ctx).run(WeatherParams())

    assert seen[0].url.params["latitude"] == "28.5384"
    assert seen[0].url.params["timezone"] == "America/New_York"
    assert "Weather for Orlando, FL" in result
    assert "partly cloudy, 78°F (feels 81°F)" in result
    assert "light rain, high 82°F / low 65°F, rain chance 60%" in result
    assert "sunset 17:29" in result


async def test_other_city_is_geocoded(ctx: SkillContext, http_handler) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if "geocoding" in req.url.host:
            return httpx.Response(
                200,
                json={"results": [{"name": "Tampa", "admin1": "Florida", "country": "United States",
                                   "latitude": 27.95, "longitude": -82.46}]},
            )  # fmt: skip
        assert req.url.params["latitude"] == "27.95"
        return httpx.Response(200, json=FORECAST)

    http_handler["fn"] = handler
    result = await GetWeather(ctx).run(WeatherParams(location="Tampa"))
    assert result.startswith("Weather for Tampa, Florida, United States")


async def test_unknown_city(ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = lambda req: httpx.Response(200, json={})
    result = await GetWeather(ctx).run(WeatherParams(location="Atlantis"))
    assert result.startswith("Error: couldn't find")
