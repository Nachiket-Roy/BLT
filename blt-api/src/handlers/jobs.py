"""User-owned jobs API handlers."""

import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from libs.api_key import require_scope, SCOPE_WRITE_JOBS
from libs.db import get_db_safe
from libs.db_errors import database_error_response
from libs.user_context import get_request_user_id
from models import Job
from utils import error_response, json_response, paginated_response, parse_json_body, parse_pagination_params


logger = logging.getLogger(__name__)

_INTERNAL_JOB_FIELDS = {"created_by_user_id"}
_JOB_CREATE_REQUIRED = {"title", "description"}
_JOB_CREATE_FIELDS = {
    "title",
    "description",
    "company_name",
    "location",
    "url",
    "apply_url",
    "job_type",
    "salary_range",
    "status",
    "is_active",
    "expires_at",
}
_JOB_UPDATE_FIELDS = _JOB_CREATE_FIELDS - {"title"}
_JOB_STATUSES = {"draft", "open", "closed"}
_JOB_TYPES = {"full-time", "part-time", "contract", "internship", "other"}


def _utc_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    normalized = str(value).strip().replace("Z", "+00:00")
    if "T" not in normalized and "+" not in normalized:
        normalized = normalized.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _is_expired(expires_at: Optional[str]) -> bool:
    if not expires_at:
        return False
    parsed = _parse_datetime(expires_at)
    if parsed is None:
        return False
    now = _parse_datetime(_utc_now()) or datetime.now(timezone.utc)
    return parsed <= now


def _is_job_public(job: Dict[str, Any]) -> bool:
    if not job.get("is_active", 1):
        return False
    if job.get("status", "open") != "open":
        return False
    if _is_expired(job.get("expires_at")):
        return False
    return True


def _serialize_public_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if k not in _INTERNAL_JOB_FIELDS}


def _normalize_bool(value: Any, field: str) -> int:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return 1 if value else 0


def _validate_job_payload(body: Dict[str, Any], *, partial: bool = False) -> Dict[str, Any]:
    if not partial:
        missing = sorted(field for field in _JOB_CREATE_REQUIRED if not body.get(field))
        if missing:
            raise ValueError("Missing required fields: " + ", ".join(missing))

    allowed = _JOB_UPDATE_FIELDS if partial else _JOB_CREATE_FIELDS
    forbidden = sorted(set(body) - allowed)
    if forbidden:
        raise ValueError("The following fields are not allowed: " + ", ".join(forbidden))

    updates: Dict[str, Any] = {}
    for field, value in body.items():
        if field not in allowed:
            continue

        if field in {"title", "description", "company_name", "location", "url", "apply_url", "job_type", "salary_range", "status", "expires_at"}:
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{field} must be a string or null")
            if isinstance(value, str):
                value = value.strip()

        if field in {"title", "description"} and not value:
            raise ValueError(f"{field} is required")

        if field == "status" and value is not None and value not in _JOB_STATUSES:
            raise ValueError("status must be one of: " + ", ".join(sorted(_JOB_STATUSES)))

        if field == "job_type" and value is not None and value not in _JOB_TYPES:
            raise ValueError("job_type must be one of: " + ", ".join(sorted(_JOB_TYPES)))

        if field == "is_active":
            value = _normalize_bool(value, field)

        if field == "expires_at" and value:
            parsed_val = _parse_datetime(value)
            if parsed_val is None:
                raise ValueError("expires_at must be an ISO datetime")
            value = _format_datetime(parsed_val)

        updates[field] = value

    if partial and not updates:
        raise ValueError("No valid fields to update")

    if not partial:
        updates.setdefault("status", "open")
        updates.setdefault("is_active", 1)
        updates.setdefault("views", 0)

    return updates


async def handle_jobs(
    request: Any,
    env: Any,
    path_params: Dict[str, str],
    query_params: Dict[str, str],
    path: str,
) -> Any:
    """Handle user-owned jobs routes under /v2/jobs."""
    method = str(request.method).upper()
    user_id = get_request_user_id(request)
    is_public_read = (
        method == "GET"
        and (
            path.endswith("/public")
            or path.endswith("/stats")
            or "id" in path_params
        )
    )
    if not is_public_read and user_id is None:
        return error_response("User API key required", status=401)

    try:
        db = await get_db_safe(env)
    except Exception as exc:
        logger.error("Database connection error in jobs handler: %s", str(exc))
        return error_response("Database connection failed", status=503)

    try:
        if path.endswith("/stats") and method == "GET":
            return await _job_stats(db, user_id)

        if path.endswith("/view") and method == "POST":
            return await _view_job(db, path_params.get("id", ""), user_id)

        if "id" in path_params:
            return await _job_detail_or_update(db, request, method, path_params["id"], user_id)

        if method == "POST":
            err = require_scope(request, SCOPE_WRITE_JOBS)
            if err:
                return err
            body = await parse_json_body(request)
            if not body:
                return error_response("Request body is required", status=400)
            try:
                fields = _validate_job_payload(body, partial=False)
            except ValueError as exc:
                return error_response(str(exc), status=400)
            job = await Job.create(db, created_by_user_id=user_id, **fields)
            return json_response({"success": True, "message": "Job created successfully", "data": job}, status=201)

        if method != "GET":
            return error_response("Method Not Allowed", status=405, headers={"Allow": "GET, POST, PATCH"})

        page, per_page = parse_pagination_params(query_params)
        if path.endswith("/public"):
            now = _utc_now()
            queryset = (
                Job.objects(db)
                .filter(is_active=1)
                .filter(status="open")
                .filter(expires_at__julianday_gt_or_null=now)
            )
            status = query_params.get("status", "").strip()
            if status:
                if status != "open":
                    return error_response("Public job listings only support status 'open'", status=400)
                queryset = queryset.filter(status="open")
            total = await queryset.count()
            jobs = await queryset.order_by("-created").paginate(page, per_page).all()
            return paginated_response([_serialize_public_job(j) for j in jobs], page=page, per_page=per_page, total=total)

        if user_id is None:
            return error_response("User API key required", status=401)

        queryset = Job.objects(db).filter(created_by_user_id=user_id)
        status = query_params.get("status", "").strip()
        if status:
            if status not in _JOB_STATUSES:
                return error_response("Invalid status", status=400)
            queryset = queryset.filter(status=status)
        total = await queryset.count()
        jobs = await queryset.order_by("-created").paginate(page, per_page).all()
        return paginated_response(jobs, page=page, per_page=per_page, total=total)
    except Exception as exc:
        mapped_response = database_error_response(exc)
        if mapped_response is not None:
            logger.warning("Handled jobs database error: %s", str(exc))
            return mapped_response
        logger.error("Unexpected jobs handler error: %s", str(exc))
        return error_response("An internal error occurred", status=500)


async def _job_detail_or_update(db: Any, request: Any, method: str, job_id_str: str, user_id: Optional[int]) -> Any:
    if not job_id_str.isdigit():
        return error_response("Invalid job ID", status=400)
    job_id = int(job_id_str)

    if method == "GET":
        if user_id is not None:
            job = await Job.objects(db).get(id=job_id, created_by_user_id=user_id)
            if job:
                return json_response({"success": True, "data": job})

        now = _utc_now()
        job = await Job.objects(db).filter(is_active=1).get(
            id=job_id,
            status="open",
            expires_at__julianday_gt_or_null=now,
        )
        if not job or not _is_job_public(job):
            return error_response("Job not found", status=404)
        return json_response({"success": True, "data": _serialize_public_job(job)})

    if user_id is None:
        return error_response("User API key required", status=401)

    if method != "PATCH":
        return error_response("Method Not Allowed", status=405, headers={"Allow": "GET, PATCH"})

    job = await Job.objects(db).get(id=job_id, created_by_user_id=user_id)
    if not job:
        return error_response("Job not found", status=404)

    err = require_scope(request, SCOPE_WRITE_JOBS)
    if err:
        return err

    body = await parse_json_body(request)
    if not body:
        return error_response("Request body is required", status=400)
    try:
        updates = _validate_job_payload(body, partial=True)
    except ValueError as exc:
        return error_response(str(exc), status=400)

    await Job.objects(db).filter(id=job_id, created_by_user_id=user_id).update(**updates)
    updated = await Job.objects(db).get(id=job_id, created_by_user_id=user_id)
    return json_response({"success": True, "message": "Job updated successfully", "data": updated})


async def _view_job(db: Any, job_id_str: str, user_id: Optional[int]) -> Any:
    if not job_id_str.isdigit():
        return error_response("Invalid job ID", status=400)
    job_id = int(job_id_str)
    job = await Job.objects(db).get(id=job_id, created_by_user_id=user_id)
    if not job:
        return error_response("Job not found", status=404)

    views = int(job.get("views") or 0) + 1
    await Job.objects(db).filter(id=job_id, created_by_user_id=user_id).update(views=views)
    job["views"] = views
    return json_response({"success": True, "message": "Job view recorded", "data": {"id": job_id, "views": views}})


async def _job_stats(db: Any, user_id: Optional[int]) -> Any:
    if user_id is not None:
        total = await Job.objects(db).filter(created_by_user_id=user_id).count()
        active = await Job.objects(db).filter(created_by_user_id=user_id, is_active=1).count()
        open_jobs = await Job.objects(db).filter(created_by_user_id=user_id, status="open").count()
        closed = await Job.objects(db).filter(created_by_user_id=user_id, status="closed").count()
    else:
        # Anonymous /v2/jobs/stats only exposes currently open, non-expired public jobs,
        # so closed_jobs is always 0 and total_jobs == active_jobs == open_jobs.
        now = _utc_now()
        open_jobs = (
            await Job.objects(db)
            .filter(is_active=1)
            .filter(status="open")
            .filter(expires_at__julianday_gt_or_null=now)
            .count()
        )
        total = open_jobs
        active = open_jobs
        closed = 0
    return json_response({
        "success": True,
        "data": {
            "total_jobs": total,
            "active_jobs": active,
            "open_jobs": open_jobs,
            "closed_jobs": closed,
        },
    })
