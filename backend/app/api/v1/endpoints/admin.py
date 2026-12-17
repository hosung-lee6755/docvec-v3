import csv
import hmac
import io
import json
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import get_current_user, require_admin
from app.db.models.audit_log import AuditLog
from app.db.models.llm_usage_log import LLMUsageLog
from app.db.models.user import User
from app.db.session import get_db
from app.core.config import settings
from app.services import metrics
from app.services.audit import log_audit

router = APIRouter()


_EXPORT_MAX_ROWS = 5000
# 스프레드시트가 칸 맨 앞의 이 글자를 수식으로 실행하지 못하게 작은따옴표를 붙인다.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_MAX_EXCLUDED_ACTIONS = 20


def _audit_filters(
    user_id: UUID | None,
    action: str | None,
    resource_type: str | None,
    from_date: datetime | None,
    to_date: datetime | None,
    exclude_action: list[str] | None,
) -> list:
    filters = []
    if user_id is not None:
        filters.append(AuditLog.user_id == str(user_id))
    if action is not None:
        filters.append(AuditLog.action == action)
    if resource_type is not None:
        filters.append(AuditLog.resource_type == resource_type)
    if from_date is not None:
        filters.append(AuditLog.created_at >= from_date)
    if to_date is not None:
        filters.append(AuditLog.created_at <= to_date)
    if exclude_action:
        filters.append(AuditLog.action.notin_(exclude_action))
    return filters


async def _actor_names(db: AsyncSession, rows: list[AuditLog]) -> dict[str, tuple[str, str]]:
    """기록에 남은 사용자 ID를 이름·이메일로 바꾼다. 삭제된 사용자나 로그인 실패는 빈 채로 둔다."""
    user_ids = {row.user_id for row in rows if row.user_id}
    if not user_ids:
        return {}
    found = (await db.execute(select(User.id, User.username, User.email).where(User.id.in_(user_ids)))).all()
    return {str(user_id): (username, email) for user_id, username, email in found}


def _actor_of(actors: dict[str, tuple[str, str]], row: AuditLog) -> tuple[str | None, str | None]:
    if not row.user_id:
        return None, None
    return actors.get(str(row.user_id), (None, None))


@router.get("/admin/audit-logs")
async def list_audit_logs(
    user_id: UUID | None = None,
    action: str | None = None,
    resource_type: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = Query(50, gt=0, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    # 기존 호출이 위치 인자로 부르므로 새 파라미터는 맨 뒤에 둔다
    exclude_action: Annotated[list[str] | None, Query(max_length=_MAX_EXCLUDED_ACTIONS)] = None,
):
    require_admin(current_user)

    filters = _audit_filters(user_id, action, resource_type, from_date, to_date, exclude_action)

    total = await db.scalar(select(func.count(AuditLog.id)).where(*filters)) or 0
    rows = (
        await db.scalars(
            select(AuditLog)
            .where(*filters)
            .order_by(AuditLog.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    actors = await _actor_names(db, rows)

    items = []
    for row in rows:
        username, email = _actor_of(actors, row)
        items.append({
            "id": str(row.id),
            "user_id": str(row.user_id) if row.user_id else None,
            "username": username,
            "email": email,
            "action": row.action,
            "resource_type": row.resource_type,
            "resource_id": row.resource_id,
            "detail": row.detail,
            "ip_address": row.ip_address,
            "created_at": row.created_at,
        })
    return {"total": total, "items": items}


def _csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    # 앞의 공백을 걷어낸 뒤 수식으로 읽는 도구가 있어, 공백 뒤의 위험 글자도 같이 막는다
    return f"'{text}" if text.lstrip().startswith(_CSV_FORMULA_PREFIXES) or text.startswith(_CSV_FORMULA_PREFIXES) else text


@router.get("/admin/audit-logs/export")
async def export_audit_logs(
    user_id: UUID | None = None,
    action: str | None = None,
    resource_type: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    exclude_action: Annotated[list[str] | None, Query(max_length=_MAX_EXCLUDED_ACTIONS)] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """같은 조건의 감사 로그를 CSV로 내려받는다(최대 5000건, 최신순). 내려받은 사실도 감사 기록에 남긴다."""
    require_admin(current_user)

    filters = _audit_filters(user_id, action, resource_type, from_date, to_date, exclude_action)
    rows = (
        await db.scalars(
            select(AuditLog).where(*filters).order_by(AuditLog.created_at.desc()).limit(_EXPORT_MAX_ROWS)
        )
    ).all()
    actors = await _actor_names(db, rows)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["시각", "사용자", "이메일", "액션", "리소스 유형", "리소스 ID", "IP", "상세"])
    for row in rows:
        username, email = _actor_of(actors, row)
        detail = json.dumps(row.detail, ensure_ascii=False) if row.detail else ""
        writer.writerow([
            _csv_cell(row.created_at.isoformat() if row.created_at else ""), _csv_cell(username), _csv_cell(email),
            _csv_cell(row.action), _csv_cell(row.resource_type), _csv_cell(row.resource_id),
            _csv_cell(row.ip_address), _csv_cell(detail),
        ])

    # 어떤 조각을 내려받았는지 알 수 있도록 조건도 남긴다
    applied = {"user_id": str(user_id) if user_id else None, "action": action, "resource_type": resource_type,
               "from_date": from_date.isoformat() if from_date else None,
               "to_date": to_date.isoformat() if to_date else None, "exclude_action": exclude_action}
    log_audit(db, str(current_user.id), "audit_log.export", "audit_log", None,
              detail={"rows": len(rows), "truncated": len(rows) >= _EXPORT_MAX_ROWS,
                      "filters": {key: value for key, value in applied.items() if value}})
    await db.commit()

    # 엑셀이 한글을 깨뜨리지 않도록 BOM을 붙인다
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit-logs.csv"'},
    )


@router.get("/admin/usage")
async def get_usage_summary(
    project_id: UUID | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_admin(current_user)

    filters = []
    if project_id is not None:
        filters.append(LLMUsageLog.project_id == str(project_id))
    if from_date is not None:
        filters.append(LLMUsageLog.created_at >= from_date)
    if to_date is not None:
        filters.append(LLMUsageLog.created_at <= to_date)

    summary_row = (
        await db.execute(
            select(
                func.count(LLMUsageLog.id),
                func.coalesce(func.sum(LLMUsageLog.input_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.output_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.estimated_cost_usd), 0),
            ).where(*filters)
        )
    ).one()
    total_requests, total_input_tokens, total_output_tokens, total_cost_usd = summary_row

    by_model_rows = (
        await db.execute(
            select(
                LLMUsageLog.provider,
                LLMUsageLog.model_key,
                func.count(LLMUsageLog.id),
                func.coalesce(func.sum(LLMUsageLog.input_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.output_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.estimated_cost_usd), 0),
            )
            .where(*filters)
            .group_by(LLMUsageLog.provider, LLMUsageLog.model_key)
            .order_by(func.sum(LLMUsageLog.estimated_cost_usd).desc())
        )
    ).all()

    by_user_rows = (
        await db.execute(
            select(
                LLMUsageLog.user_id,
                User.username,
                func.count(LLMUsageLog.id),
                func.coalesce(func.sum(LLMUsageLog.input_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.output_tokens), 0),
                func.coalesce(func.sum(LLMUsageLog.estimated_cost_usd), 0),
            )
            .join(User, User.id == LLMUsageLog.user_id)
            .where(*filters)
            .group_by(LLMUsageLog.user_id, User.username)
            .order_by(func.sum(LLMUsageLog.estimated_cost_usd).desc())
        )
    ).all()

    return {
        "summary": {
            "total_requests": total_requests,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_cost_usd": float(total_cost_usd),
        },
        "by_model": [
            {
                "provider": provider,
                "model_key": model_key,
                "requests": requests,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": float(cost_usd),
            }
            for provider, model_key, requests, input_tokens, output_tokens, cost_usd in by_model_rows
        ],
        "by_user": [
            {
                "user_id": str(user_id),
                "username": username,
                "requests": requests,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": float(cost_usd),
            }
            for user_id, username, requests, input_tokens, output_tokens, cost_usd in by_user_rows
        ],
    }


async def _authorize_metrics(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
    db: AsyncSession = Depends(get_db),
) -> None:
    """지표는 관리자 계정이나 수집기 전용 토큰(METRICS_TOKEN)으로만 읽는다. 수집기는 로그인을 하지
    못하므로 고정 토큰을 따로 둔다. 토큰을 설정하지 않으면 관리자 계정만 읽을 수 있다."""
    if credentials is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    token = settings.metrics_token
    if token and hmac.compare_digest(credentials.credentials.encode(), token.encode()):
        return
    require_admin(await get_current_user(credentials, db, request))


@router.get("/admin/metrics", response_class=PlainTextResponse)
async def get_metrics(
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_authorize_metrics),
):
    """모니터링 지표를 Prometheus 텍스트 형식으로 돌려준다(전체 점검 2-8)."""
    return PlainTextResponse(metrics.render(await metrics.collect(db)), media_type=metrics.CONTENT_TYPE)
