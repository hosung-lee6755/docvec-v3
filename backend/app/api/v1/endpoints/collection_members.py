"""컬렉션 멤버 초대·조회·제거 엔드포인트.

collections.py가 800줄을 넘어 분리했다. 경로와 동작은 그대로이며, collections.py가 이 라우터를 포함하고
이름도 다시 내보내므로 기존 import 경로(`collections.invite_member` 등)도 계속 쓸 수 있다.
"""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import get_current_user
from app.api.v1.permissions import check_collection_access
from app.db.models.collection import Collection
from app.db.models.collection_member import CollectionMember
from app.db.models.user import User
from app.db.session import get_db
from app.services.audit import log_audit

member_router = APIRouter()


class MemberInvite(BaseModel):
    email: str
    role: Literal["viewer", "editor"] = "viewer"


@member_router.post("/{collection_id}/invite")
async def invite_member(
    collection_id: UUID,
    data: MemberInvite,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    collection = await db.scalar(select(Collection).where(Collection.id == collection_id))
    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")
    if str(collection.created_by) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Access denied")

    invitee = await db.scalar(select(User).where(User.email == data.email))
    if not invitee:
        raise HTTPException(status_code=404, detail="가입된 사용자만 초대할 수 있습니다")
    if str(invitee.id) == str(current_user.id):
        raise HTTPException(status_code=400, detail="자기 자신은 초대할 수 없습니다")

    membership = await db.scalar(
        select(CollectionMember).where(
            CollectionMember.collection_id == collection_id,
            CollectionMember.user_id == str(invitee.id),
        )
    )
    if membership:
        membership.role = data.role
    else:
        db.add(CollectionMember(
            collection_id=str(collection_id),
            user_id=str(invitee.id),
            role=data.role,
            invited_by=str(current_user.id),
        ))
    # 프로젝트 초대와 같은 형식으로 남긴다. 프로젝트 컬렉션의 공유는 그 컬렉션만 열어 주므로, 누가 어디에
    # 초대했는지 추적할 때 프로젝트 초대와 구분할 수 있어야 한다(2026-12-03)
    log_audit(
        db, str(current_user.id), "collection.member_invite", "collection", str(collection_id),
        detail={"invitee_email": invitee.email, "role": data.role,
                "project_id": str(collection.project_id) if collection.project_id else None},
    )
    await db.commit()
    return {"message": "초대되었습니다", "email": invitee.email, "role": data.role}


@member_router.get("/{collection_id}/members")
async def list_members(
    collection_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    collection = await check_collection_access(db, collection_id, current_user, min_role="viewer")

    owner = await db.scalar(select(User).where(User.id == collection.created_by))
    rows = (
        await db.execute(
            select(CollectionMember, User)
            .join(User, User.id == CollectionMember.user_id)
            .where(CollectionMember.collection_id == collection_id)
        )
    ).all()

    members = []
    if owner:
        members.append({
            "user_id": owner.id, "email": owner.email, "username": owner.username, "department": owner.department,
            "role": "owner", "created_at": collection.created_at,
        })
    for member, user in rows:
        members.append({
            "user_id": user.id, "email": user.email, "username": user.username, "department": user.department,
            "role": member.role, "created_at": member.created_at,
        })
    return {"items": members}


@member_router.delete("/{collection_id}/members/{user_id}")
async def remove_member(
    collection_id: UUID,
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    collection = await db.scalar(select(Collection).where(Collection.id == collection_id))
    if not collection:
        raise HTTPException(status_code=404, detail="Collection not found")
    if str(collection.created_by) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Access denied")
    if str(user_id) == str(collection.created_by):
        raise HTTPException(status_code=400, detail="소유자는 제거할 수 없습니다")

    await db.execute(
        delete(CollectionMember).where(
            CollectionMember.collection_id == collection_id,
            CollectionMember.user_id == str(user_id),
        )
    )
    log_audit(
        db, str(current_user.id), "collection.member_remove", "collection", str(collection_id),
        detail={"removed_user_id": str(user_id)},
    )
    await db.commit()
    return {"message": "멤버가 제거되었습니다"}
