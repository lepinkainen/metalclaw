"""Day-ahead electricity prices from the ENTSO-E transparency platform."""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from config import get_config
from registry import tool

from ._http import fetch_private

log = logging.getLogger(__name__)

_API = "https://web-api.tp.entsoe.eu/api"
_RESOLUTION = re.compile(r"^PT(\d+)([HM])$")


def _parse_resolution(text: str) -> timedelta:
    m = _RESOLUTION.match(text.strip())
    if m is None:
        raise ValueError(f"unsupported price resolution {text!r}")
    amount = int(m.group(1))
    return timedelta(hours=amount) if m.group(2) == "H" else timedelta(minutes=amount)


def _parse_time(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC)


def _parse_prices(xml: bytes) -> dict[datetime, list[float]]:
    """``{UTC hour: [c/kWh, ...]}``; a quarter-hourly series gives four per hour."""
    root = ET.fromstring(xml)
    by_hour: dict[datetime, list[float]] = {}
    for period in root.iterfind(".//{*}TimeSeries/{*}Period"):
        start = _parse_time(period.findtext("{*}timeInterval/{*}start", ""))
        end = _parse_time(period.findtext("{*}timeInterval/{*}end", ""))
        step = _parse_resolution(period.findtext("{*}resolution", ""))
        points = {
            int(p.findtext("{*}position", "0")): float(
                p.findtext("{*}price.amount", "nan")
            )
            for p in period.iterfind("{*}Point")
        }
        price: float | None = None
        for position in range(1, int((end - start) / step) + 1):
            # A point equal to the one before it is left out of the document.
            price = points.get(position, price)
            if price is None:
                continue
            at = start + (position - 1) * step
            hour = at.replace(minute=0)
            by_hour.setdefault(hour, []).append(price / 10)  # EUR/MWh -> c/kWh
    return by_hour


def _cheapest_window(hours: list[tuple[datetime, float]], size: int) -> dict | None:
    windows = [
        hours[i : i + size]
        for i in range(len(hours) - size + 1)
        if hours[i + size - 1][0] - hours[i][0] == timedelta(hours=size - 1)
    ]
    if not windows:
        return None
    best = min(windows, key=lambda w: sum(p for _, p in w))
    return {
        "start": best[0][0].astimezone().strftime("%H:%M"),
        "end": (best[-1][0] + timedelta(hours=1)).astimezone().strftime("%H:%M"),
        "average": round(sum(p for _, p in best) / size, 2),
    }


class _ElectricityPricesArgs(BaseModel):
    day: Literal["today", "tomorrow"] = Field(
        default="today",
        description="Which day. Tomorrow's prices are published in the early afternoon.",
    )


@tool(
    description=(
        "Get hourly day-ahead electricity spot prices (c/kWh, VAT and transfer "
        "fees excluded) for today or tomorrow: average, cheapest and most "
        "expensive hour, and the cheapest 3-hour window."
    ),
    args=_ElectricityPricesArgs,
    parallel_safe=True,
    configured=lambda cfg: bool(cfg.entsoe_api_key),
)
def electricity_prices(day: Literal["today", "tomorrow"] = "today") -> dict[str, Any]:
    cfg = get_config()
    if not cfg.entsoe_api_key:
        raise ValueError("entsoe_api_key is not configured")
    date = datetime.now().astimezone().date() + timedelta(days=day == "tomorrow")
    start = datetime(date.year, date.month, date.day).astimezone()
    after = date + timedelta(days=1)
    end = datetime(after.year, after.month, after.day).astimezone()

    raw = fetch_private(
        _API,
        "electricity prices",
        params={
            "securityToken": cfg.entsoe_api_key,
            "documentType": "A44",
            "in_Domain": cfg.electricity_zone,
            "out_Domain": cfg.electricity_zone,
            "periodStart": start.astimezone(UTC).strftime("%Y%m%d%H%M"),
            "periodEnd": end.astimezone(UTC).strftime("%Y%m%d%H%M"),
        },
    )
    hours = sorted(
        (at, sum(prices) / len(prices))
        for at, prices in _parse_prices(raw).items()
        if start <= at < end
    )
    log.info("electricity_prices date=%s hours=%d", date, len(hours))
    if not hours:
        return {
            "date": date.isoformat(),
            "available": False,
            "note": "No prices published for this day yet.",
        }

    def _hour(item: tuple[datetime, float]) -> dict[str, Any]:
        return {
            "hour": item[0].astimezone().strftime("%H:%M"),
            "price": round(item[1], 2),
        }

    return {
        "date": date.isoformat(),
        "available": True,
        "unit": "c/kWh, VAT and transfer fees excluded",
        "average": round(sum(p for _, p in hours) / len(hours), 2),
        "cheapest_hour": _hour(min(hours, key=lambda h: h[1])),
        "most_expensive_hour": _hour(max(hours, key=lambda h: h[1])),
        "cheapest_3h_window": _cheapest_window(hours, 3),
        "hours": [_hour(h) for h in hours],
    }
