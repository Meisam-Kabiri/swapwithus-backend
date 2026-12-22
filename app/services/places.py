"""Countries and cities a listing can be in.

A listing stores its country as an ISO 3166-1 code ("CH") and its city as the GeoNames name
("Zürich"). The cities are in app/data/cities.sqlite3 (GeoNames, CC BY 4.0), built by
scripts/data/build_city_list.py. It's read straight from the file, not loaded into memory.
"""

import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from app.data.countries import COUNTRY_CODES

CITIES_FILE = Path(__file__).resolve().parents[1] / "data" / "cities.sqlite3"
VALID_COUNTRY_CODES = frozenset(COUNTRY_CODES.values())

# Letters that don't split into "base letter + accent", so the accent strip below misses them
_LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d", "ı": "i", "ß": "ss"})


def fold(text: str) -> str:
    """The form two spellings are compared in: "Saint-Étienne" and "saint etienne" are equal."""
    text = unicodedata.normalize("NFKD", text.casefold().translate(_LETTERS))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[-'’.`,]", " ", text)
    return " ".join(text.split())


def _query(sql: str, params: tuple) -> list[tuple]:
    """Run a read-only query on the city list. Opens the file for each query and closes it."""
    with closing(sqlite3.connect(f"file:{CITIES_FILE}?mode=ro", uri=True)) as db:
        return db.execute(sql, params).fetchall()


def country_code(country: str) -> str | None:
    """"CH" for "CH", "ch" or (for now) "Switzerland". None if it isn't a country.

    Names are still accepted while the frontend switches from saving names to saving codes.
    """
    country = country.strip()
    if country.upper() in VALID_COUNTRY_CODES:
        return country.upper()
    return COUNTRY_CODES.get(country)


def city_name(code: str, city: str) -> str | None:
    """The correct spelling of a city in a country, or None if there's no such city.

    "zurich", "Zuerich" and "Zürich" in CH all give "Zürich", and "Wien" in AT gives "Vienna".
    Two places with one name: the real name beats another city's other spelling, then the
    bigger place wins. A country with no cities in the list (Antarctica, small islands) can't
    be checked, so its city is kept as typed.
    """
    found = _query(
        "SELECT name FROM cities WHERE country = ? AND folded = ? "
        "ORDER BY is_main DESC, population DESC LIMIT 1",
        (code, fold(city)),
    )
    if found:
        return found[0][0]
    has_cities = _query("SELECT 1 FROM cities WHERE country = ? LIMIT 1", (code,))
    return None if has_cities else (" ".join(city.split()) or None)


def suggest_cities(code: str, typed: str, limit: int = 10) -> list[str]:
    """Cities in a country starting with what was typed.

    An exact match first, then biggest first. A city found through another spelling
    ("munchen" -> Munich, from München) counts a tenth of its size, so a big city still beats
    a small town ("Münchenbernsdorf"), but an odd spelling of a far city doesn't push out
    real names. Nothing typed: the country's biggest cities.
    """
    typed = fold(typed)
    if not typed:
        rows = _query(
            "SELECT name FROM cities WHERE country = ? AND is_main = 1 "
            "GROUP BY name ORDER BY MAX(population) DESC LIMIT ?",
            (code, limit),
        )
        return [name for (name,) in rows]
    rows = _query(
        # folded >= 'zur' AND folded < 'zur' + highest character = "starts with zur", using the index
        "SELECT name FROM cities "
        "WHERE country = ? AND folded >= ? AND folded < ? "
        "GROUP BY name "
        "ORDER BY MAX(folded = ?) DESC, MAX(population * (1 + 9 * is_main)) DESC LIMIT ?",
        (code, typed, typed + "\U0010ffff", typed, limit),
    )
    return [name for (name,) in rows]


def place_error(country: str | None, city: str | None) -> tuple[str | None, str | None, str | None]:
    """Check a listing's country and city.

    Returns (country code, city spelling, None) when both are fine,
    or (None, None, message) for a 422.
    """
    code = country_code(country or "")
    if code is None:
        return None, None, f"'{country}' isn't a country we know. Pick one from the list."
    name = city_name(code, city or "")
    if name is None:
        return None, None, f"We don't know a city called '{city}' in this country. Pick one from the list."
    return code, name, None
