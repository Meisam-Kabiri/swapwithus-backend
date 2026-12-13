"""Build app/data/cities.sqlite3, the list of real cities a listing can be in.

Source: GeoNames (https://www.geonames.org), licence CC BY 4.0, through the `geonamescache`
package, which bundles GeoNames' "cities1000" file: every place with at least 1000 people.

Only needed when the list should be refreshed. Run it in any Python with the package:

    pip install geonamescache
    python scripts/data/build_city_list.py

One row per spelling of a city:
    country  spelling (folded)  name         population  is_main
    CH       zurich             Zürich       415367      1
    AT       wien               Vienna       1691468     0    <- other spelling of Vienna
Other spellings are kept only for bigger places (München, Wien, Göteborg...), in Latin letters,
so a typed "Wien" is recognised as "Vienna" without making the file huge.
"""

import os
import sqlite3
import sys
import unicodedata
from pathlib import Path

import geonamescache

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from app.services.places import CITIES_FILE, fold  # noqa: E402

MIN_POPULATION = 1000
OTHER_SPELLINGS_FROM_POPULATION = 50_000


def _is_latin(text: str) -> bool:
    return all(not ch.isalpha() or "LATIN" in unicodedata.name(ch, "") for ch in text)


def _other_spellings(city: dict) -> list[str]:
    if city["population"] < OTHER_SPELLINGS_FROM_POPULATION:
        return []
    return [
        name.strip()
        for name in city.get("alternatenames", [])
        # Skip airport codes (ZRH)
        if len(name.strip()) >= 3 and not name.isupper() and _is_latin(name)
    ]


def main() -> None:
    cities = geonamescache.GeonamesCache(min_city_population=MIN_POPULATION).get_cities()
    rows = set()
    for c in cities.values():
        if not c["countrycode"]:
            continue
        rows.add((c["countrycode"], fold(c["name"]), c["name"], c["population"], 1))
        for other in _other_spellings(c):
            rows.add((c["countrycode"], fold(other), c["name"], c["population"], 0))

    out = Path(CITIES_FILE)
    out.unlink(missing_ok=True)
    db = sqlite3.connect(out)
    db.execute(
        "CREATE TABLE cities (country TEXT, folded TEXT, name TEXT, population INTEGER, is_main INTEGER)"
    )
    db.executemany("INSERT INTO cities VALUES (?, ?, ?, ?, ?)", sorted(rows))
    db.execute("CREATE INDEX cities_lookup ON cities (country, folded)")
    db.commit()
    db.execute("VACUUM")
    db.close()
    print(f"{len(cities)} cities ({len(rows)} spellings) written to {out}")


if __name__ == "__main__":
    main()
