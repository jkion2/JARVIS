"""Weather via Open-Meteo (https://open-meteo.com): free, no API key, no account.

Returns a compact plain-text summary rather than raw JSON: small models summarise short,
labelled text far more reliably than nested JSON, and it costs fewer tokens.
"""

from typing import Any

from pydantic import BaseModel, Field

from jarvis.skills import Skill

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"

# WMO weather interpretation codes, as used by Open-Meteo.
WMO_CODES = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "freezing drizzle", 57: "heavy freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "heavy freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers",
    85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm with hail",
}  # fmt: skip


def describe(code: int | None) -> str:
    return WMO_CODES.get(code, f"code {code}") if code is not None else "unknown"


class WeatherParams(BaseModel):
    location: str | None = Field(
        default=None, description="City name. Omit for the user's home location."
    )
    days: int = Field(default=1, ge=1, le=7, description="Days of forecast, starting today.")


class GetWeather(Skill):
    name = "get_weather"
    description = (
        "Get current weather and the daily forecast (temperatures, rain chance). "
        "Use for weather, temperature, rain/umbrella and what-to-wear questions."
    )
    Params = WeatherParams

    async def run(self, params: WeatherParams) -> str:
        s = self.ctx.settings
        if params.location:
            place = await self._geocode(params.location)
            if place is None:
                return f"Error: couldn't find a place called {params.location!r}."
            name, lat, lon = place
        else:
            name, lat, lon = s.home_name, s.home_latitude, s.home_longitude

        unit = "F" if s.temperature_unit == "fahrenheit" else "C"
        resp = await self.ctx.http.get(
            FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max,sunrise,sunset",
                "temperature_unit": s.temperature_unit,
                "wind_speed_unit": "mph" if unit == "F" else "kmh",
                "timezone": s.timezone,
                "forecast_days": params.days,
            },
        )
        resp.raise_for_status()
        return format_forecast(name, resp.json(), unit)

    async def _geocode(self, query: str) -> tuple[str, float, float] | None:
        resp = await self.ctx.http.get(GEOCODE_URL, params={"name": query, "count": 1})
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if not results:
            return None
        r = results[0]
        label = ", ".join(p for p in (r.get("name"), r.get("admin1"), r.get("country")) if p)
        return label, r["latitude"], r["longitude"]


def format_forecast(place: str, data: dict[str, Any], unit: str) -> str:
    cur = data["current"]
    wind_unit = "mph" if unit == "F" else "km/h"
    lines = [
        f"Weather for {place}:",
        f"Now: {describe(cur.get('weather_code'))}, {cur['temperature_2m']:.0f}°{unit} "
        f"(feels {cur['apparent_temperature']:.0f}°{unit}), "
        f"humidity {cur['relative_humidity_2m']}%, wind {cur['wind_speed_10m']:.0f} {wind_unit}",
    ]
    d = data["daily"]
    for i, day in enumerate(d["time"]):
        rain = d["precipitation_probability_max"][i]
        high, low = d["temperature_2m_max"][i], d["temperature_2m_min"][i]
        lines.append(
            f"{day}: {describe(d['weather_code'][i])}, "
            f"high {high:.0f}°{unit} / low {low:.0f}°{unit}, "
            f"rain chance {rain if rain is not None else '?'}%, "
            f"sunrise {d['sunrise'][i][-5:]}, sunset {d['sunset'][i][-5:]}"
        )
    return "\n".join(lines)
