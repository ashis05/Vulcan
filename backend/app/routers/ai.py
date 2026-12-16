"""AI routes — auth → quota → storage fetch → Gemini structured output → log → respond."""

import time
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status

from app.core import quotas
from app.core.auth import get_current_user
from app.core.config import settings
from app.schemas import (
    ActiveProgram,
    AnalyzeFoodRequest,
    AnalyzePhysiqueRequest,
    FoodEstimate,
    GenerateProgramRequest,
    PhysiqueAnalysis,
    ProgramPayload,
)
from app.services import (
    ai_log,
    gemini,
    program_context,
    program_materialize,
    prompts,
    supabase_admin,
)

router = APIRouter(prefix="/ai", tags=["ai"])

FOOD_FEATURE = "food"
PROGRAM_FEATURE = "program"
PHYSIQUE_FEATURE = "physique"
REFUSAL_MESSAGE = (
    "Couldn't read that photo. Try better lighting, less clutter, and a top-down shot."
)
PHYSIQUE_REFUSAL_MESSAGE = (
    "Couldn't read those photos. Try even lighting, a plain background, and a clear full-body or "
    "torso framing."
)


def _quota_exceeded(feature: str, resets_at: str, retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={"error": "quota_exceeded", "feature": feature, "resets_at": resets_at},
        headers={"Retry-After": str(retry_after)},
    )


def _check_attempts(user_id: str, feature: str, limit: int) -> None:
    """Count this attempt before any work; failures are refundable, attempts are not."""
    if not quotas.register_attempt(user_id, feature, limit):
        raise _quota_exceeded(feature, quotas.quota_resets_at(), 3600)


def _reserve_window(user_id: str, feature: str, days: int, usage_day: date) -> None:
    allowed, last_used = quotas.reserve_once_per_days(user_id, feature, days, usage_day)
    if not allowed:
        raise _quota_exceeded(
            feature, quotas.window_resets_at(last_used or usage_day, days), 86400
        )


@router.post("/analyze-food", response_model=FoodEstimate)
async def analyze_food(
    payload: AnalyzeFoodRequest,
    user_id: str = Depends(get_current_user),
) -> FoodEstimate:
    if not supabase_admin.owns_photo_path(user_id, payload.photo_path):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Photo path does not belong to this user.",
        )

    usage_day = quotas.pacific_today()
    if not quotas.increment_usage(user_id, FOOD_FEATURE, settings.quota_food_per_day):
        raise _quota_exceeded(FOOD_FEATURE, quotas.quota_resets_at(), 3600)

    started = time.monotonic()
    # A failed call (bad photo, Gemini down, storage error) gives the turn back.
    try:
        _check_attempts(user_id, FOOD_FEATURE, settings.attempts_food_per_day)
        try:
            image, mime = await supabase_admin.download_food_photo(payload.photo_path)
            analysis = await gemini.analyze_food_image(image, mime, payload.hint)
        except gemini.GeminiRefusal as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, FOOD_FEATURE, "refused", latency_ms=latency, error=str(exc))
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, REFUSAL_MESSAGE) from exc
        except gemini.GeminiRateLimited as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, FOOD_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"error": "rate_limited", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "60"},
            ) from exc
        except gemini.GeminiUnavailable as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, FOOD_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error": "ai_busy", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "15"},
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — Gemini/parse/network all degrade the same way
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, FOOD_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "The estimate failed. Please retry."
            ) from exc
    except BaseException:
        quotas.release_usage(user_id, FOOD_FEATURE, usage_day)
        raise

    latency = int((time.monotonic() - started) * 1000)
    ai_log.log_call(
        user_id,
        FOOD_FEATURE,
        "ok",
        model=analysis.model,
        prompt_tokens=analysis.prompt_tokens,
        output_tokens=analysis.output_tokens,
        latency_ms=latency,
    )
    return analysis.estimate


@router.post("/generate-program", response_model=ProgramPayload)
async def generate_program(
    payload: GenerateProgramRequest,
    user_id: str = Depends(get_current_user),
) -> ProgramPayload:
    usage_day = quotas.pacific_today()
    _reserve_window(user_id, PROGRAM_FEATURE, settings.quota_program_per_days, usage_day)

    started = time.monotonic()
    # A failed call gives the weekly use back; the attempt still counts.
    try:
        _check_attempts(user_id, PROGRAM_FEATURE, settings.attempts_program_per_day)
        try:
            context = program_context.build_program_context(user_id)
            focus_areas = payload.focus_areas or program_context.latest_focus_areas(user_id)
            generation = await gemini.generate_program(
                context, focus_areas=focus_areas, notes=payload.notes
            )
            program_materialize.save_program(
                user_id,
                generation.program.model_dump(),
                goal_snapshot=context.get("profile"),
                rationale=generation.program.rationale,
                prompt_version=prompts.PROGRAM_PROMPT_VERSION,
            )
        except gemini.GeminiRefusal as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PROGRAM_FEATURE, "refused", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Couldn't generate a program. Please retry.",
            ) from exc
        except gemini.GeminiRateLimited as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PROGRAM_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"error": "rate_limited", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "60"},
            ) from exc
        except gemini.GeminiUnavailable as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PROGRAM_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error": "ai_busy", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "15"},
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — Gemini/parse/DB all degrade the same way
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PROGRAM_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "The program generation failed. Please retry."
            ) from exc
    except BaseException:
        quotas.release_usage(user_id, PROGRAM_FEATURE, usage_day)
        raise

    latency = int((time.monotonic() - started) * 1000)
    ai_log.log_call(
        user_id,
        PROGRAM_FEATURE,
        "ok",
        model=generation.model,
        prompt_tokens=generation.prompt_tokens,
        output_tokens=generation.output_tokens,
        latency_ms=latency,
    )
    return generation.program


@router.get("/program/active", response_model=ActiveProgram)
async def active_program(user_id: str = Depends(get_current_user)) -> ActiveProgram:
    record = program_materialize.get_active_program(user_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "no_active_program"},
        )
    return ActiveProgram(
        id=record["id"],
        status=record["status"],
        rationale=record.get("rationale"),
        prompt_version=record.get("prompt_version"),
        created_at=record["created_at"],
        program=ProgramPayload.model_validate(record["payload"]),
    )


@router.post("/analyze-physique", response_model=PhysiqueAnalysis)
async def analyze_physique(
    payload: AnalyzePhysiqueRequest,
    user_id: str = Depends(get_current_user),
) -> PhysiqueAnalysis:
    paths = list(payload.photo_paths)
    if payload.compare_to:
        paths.append(payload.compare_to)
    for path in paths:
        if not supabase_admin.owns_photo_path(user_id, path):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Photo path does not belong to this user.",
            )

    usage_day = quotas.pacific_today()
    _reserve_window(user_id, PHYSIQUE_FEATURE, settings.quota_physique_per_days, usage_day)

    started = time.monotonic()
    # A failed call gives the weekly use back; the attempt still counts.
    try:
        _check_attempts(user_id, PHYSIQUE_FEATURE, settings.attempts_physique_per_day)
        try:
            images = [await supabase_admin.download_progress_photo(path) for path in payload.photo_paths]
            compare_note = None
            if payload.compare_to:
                compare = await supabase_admin.download_progress_photo(payload.compare_to)
                images.append(compare)
                compare_note = "The last photo is from an earlier check-in — note visible progress."
            result = await gemini.analyze_physique_images(images, compare_note=compare_note)
        except gemini.GeminiRefusal as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PHYSIQUE_FEATURE, "refused", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, PHYSIQUE_REFUSAL_MESSAGE
            ) from exc
        except gemini.GeminiRateLimited as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PHYSIQUE_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"error": "rate_limited", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "60"},
            ) from exc
        except gemini.GeminiUnavailable as exc:
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PHYSIQUE_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error": "ai_busy", "resets_at": quotas.quota_resets_at()},
                headers={"Retry-After": "15"},
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — Gemini/parse/storage all degrade the same way
            latency = int((time.monotonic() - started) * 1000)
            ai_log.log_call(user_id, PHYSIQUE_FEATURE, "error", latency_ms=latency, error=str(exc))
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, "The analysis failed. Please retry."
            ) from exc
    except BaseException:
        quotas.release_usage(user_id, PHYSIQUE_FEATURE, usage_day)
        raise

    latency = int((time.monotonic() - started) * 1000)
    ai_log.log_call(
        user_id,
        PHYSIQUE_FEATURE,
        "ok",
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        output_tokens=result.output_tokens,
        latency_ms=latency,
    )
    return result.analysis
