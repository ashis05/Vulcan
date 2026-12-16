"""Food catalog search — local `foods` (INDB + customs) plus packaged products.

Not an AI route: no quota, but auth is still required. Open Food Facts results
are proxied live (and are not persisted) so attribution stays simple.
"""

import re

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text

from app.core.auth import get_current_user
from app.core.rate_limit import RateLimiter
from app.db import create_db_engine
from app.schemas import FoodSearchResult
from app.services import openfoodfacts

router = APIRouter(prefix="/foods", tags=["foods"])

MAX_TOKENS = 8
# The app debounces typing by 300 ms, so normal use stays well below this.
search_limiter = RateLimiter(max_calls=60, window_seconds=60)


def _escape_like(token: str) -> str:
    """Match `%`, `_` and `\\` literally (backslash is Postgres's default LIKE escape)."""
    return re.sub(r"([\\%_])", r"\\\1", token)


def _build_local_match(query: str) -> tuple[str, dict[str, str]] | None:
    """Token-AND LIKE filter so multi-word queries match in any order.

    "chicken biryani" matches "Biryani, chicken" as well as "Chicken biryani".
    Returns (conditions, params), or None when there are no usable tokens. The
    column names are fixed; only the parameter count derives from the input.
    """
    tokens = [token for token in re.split(r"\s+", query.lower().strip()) if token][:MAX_TOKENS]
    if not tokens:
        return None
    conditions = " and ".join(f"lower(name) like :p{i}" for i in range(len(tokens)))
    params = {f"p{i}": f"%{_escape_like(token)}%" for i, token in enumerate(tokens)}
    return conditions, params


def _search_local(user_id: str, query: str, limit: int) -> list[dict]:
    match = _build_local_match(query)
    if match is None:
        return []
    conditions, params = match
    engine = create_db_engine()
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                select id::text as id, name, serving_description, kcal, protein_g, carbs_g, fat_g, source
                from public.foods
                where (user_id is null or user_id = cast(:user_id as uuid))
                  and {conditions}
                order by name
                limit :limit
                """
            ),
            {**params, "user_id": user_id, "limit": limit},
        ).all()
    return [dict(row._mapping) for row in rows]


@router.get("/search", response_model=list[FoodSearchResult])
async def search_foods(
    q: str = Query(min_length=2, max_length=80),
    limit: int = Query(default=12, ge=1, le=30),
    user_id: str = Depends(get_current_user),
) -> list[FoodSearchResult]:
    if not search_limiter.allow(user_id):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many searches. Try again in a minute.",
            headers={"Retry-After": "60"},
        )
    query = q.strip()
    local = await run_in_threadpool(_search_local, user_id, query, limit)
    if len(local) >= limit:
        return local

    try:
        remote = await openfoodfacts.search_products(query, limit - len(local))
    except Exception:  # noqa: BLE001 — a third-party outage must not break search
        remote = []

    return local + remote
