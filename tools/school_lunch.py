"""School lunch menu, parsed from a Palmia restaurant page."""

import logging
from datetime import date, datetime
from typing import Any

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field

from config import get_config
from registry import tool

from ._http import HTTP

log = logging.getLogger(__name__)

_MEAL_KEYS = {"lounas": "lunch", "kasvislounas": "vegetarian"}


def _text(node: Tag | None) -> str:
    return node.get_text(" ", strip=True) if node is not None else ""


def _parse_meal(node: Tag) -> dict[str, Any]:
    diets = [_text(d) for d in node.select("strong.diet-character")]
    sides = [_text(s) for s in node.select("span.aromi-menu-day-meal-name")]
    return {
        "name": _text(node.select_one("strong.aromi-menu-day-meal-name")),
        "sides": [s for s in sides if s],
        "diets": list(dict.fromkeys(d for d in diets if d)),
    }


def _parse_menu(html: str) -> dict[date, dict[str, Any]]:
    """``{day: {"lunch": meal, "vegetarian": meal}}`` for every listed day."""
    soup = BeautifulSoup(html, "html.parser")
    menu: dict[date, dict[str, Any]] = {}
    for week in ("this", "next"):
        for node in soup.select(
            f".menu-content .aromi-{week}-week.aromi-menu-language-fi .aromi-menu-day"
        ):
            # "Maanantai 1.12.2025"
            heading = _text(node.select_one("h2.aromi-menu-day-name"))
            try:
                day = datetime.strptime(heading.split()[-1], "%d.%m.%Y").date()
            except ValueError, IndexError:
                log.warning("school_lunch: unreadable day heading %r", heading)
                continue
            meals: dict[str, Any] = {}
            for meal in node.select(".aromi-menu-day-meal"):
                category = _text(meal.select_one(".aromi-menu-meal-category")).lower()
                if category in _MEAL_KEYS:
                    meals[_MEAL_KEYS[category]] = _parse_meal(meal)
            menu[day] = meals
    return menu


class _SchoolLunchArgs(BaseModel):
    day: date | None = Field(
        default=None, description="Day to look up, YYYY-MM-DD. Defaults to today."
    )


@tool(
    description=(
        "Get the school lunch menu (main and vegetarian option) for a day. The "
        "page lists this week and usually the next one."
    ),
    args=_SchoolLunchArgs,
    parallel_safe=True,
    configured=lambda cfg: bool(cfg.school_lunch_url),
)
def school_lunch(day: date | None = None) -> dict[str, Any]:
    cfg = get_config()
    if not cfg.school_lunch_url:
        raise ValueError("school_lunch_url is not configured")
    wanted = day or datetime.now().astimezone().date()
    resp = HTTP.get(cfg.school_lunch_url, follow_redirects=True)
    resp.raise_for_status()
    menu = _parse_menu(resp.text)
    log.info("school_lunch day=%s listed_days=%d", wanted, len(menu))
    if not menu:
        # An empty page in term time usually means the page layout changed.
        log.warning("school_lunch: no days found on the menu page")
    result: dict[str, Any] = {
        "school": cfg.school_lunch_name,
        "date": wanted.isoformat(),
        "available": bool(menu.get(wanted)),
    }
    if menu.get(wanted):
        result |= menu[wanted]
    else:
        result["note"] = "No lunch listed for this day."
        result["listed_days"] = [d.isoformat() for d in sorted(menu)]
    return result
