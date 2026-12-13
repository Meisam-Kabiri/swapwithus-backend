"""City suggestions for the "City" box of the listing forms."""

from fastapi import APIRouter, HTTPException, Query, Request

from app.middleware.rate_limit import limiter
from app.services.places import country_code, suggest_cities

router = APIRouter()


@router.get("/places/cities")
@limiter.limit("120/minute")  # one call per typed letter
async def city_suggestions(
    request: Request,
    country: str = Query(..., description="Country code, e.g. CH"),
    q: str = Query("", max_length=100, description="What the user typed so far; empty = biggest cities"),
    limit: int = Query(10, ge=1, le=20),
):
    """Cities in the country that start with what was typed, biggest first.

    GET /api/places/cities?country=CH&q=zur -> {"cities": ["Zürich", ...]}
    GET /api/places/cities?country=CH       -> the biggest cities, for when the box is opened
    """
    code = country_code(country)
    if code is None:
        raise HTTPException(422, f"'{country}' isn't a country we know")
    return {"cities": suggest_cities(code, q, limit)}
