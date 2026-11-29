from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.customer import Customer
from app.models.enums import UserRole
from app.models.technician import Technician
from app.models.user import User


class RecipientResolutionError(Exception):
    """The event references missing or inconsistent recipient data."""


async def customer_user_id(
    session: AsyncSession,
    customer_id: uuid.UUID,
) -> uuid.UUID:
    user_id = await session.scalar(
        select(Customer.user_id).where(Customer.id == customer_id)
    )
    if user_id is None:
        raise RecipientResolutionError("The event customer no longer exists.")
    return user_id


async def technician_user_id(
    session: AsyncSession,
    technician_id: uuid.UUID,
) -> uuid.UUID:
    user_id = await session.scalar(
        select(Technician.user_id).where(Technician.id == technician_id)
    )
    if user_id is None:
        raise RecipientResolutionError("The event technician no longer exists.")
    return user_id


async def administrator_user_ids(
    session: AsyncSession,
    *,
    preferred_user_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Resolve an operational admin, or active admins when no owner is known."""

    if preferred_user_id is not None:
        user_id = await session.scalar(
            select(User.id).where(
                User.id == preferred_user_id,
                User.is_active.is_(True),
            )
        )
        if user_id is not None:
            return [user_id]
    ids = await session.scalars(
        select(User.id).where(
            User.role == UserRole.ADMIN,
            User.is_active.is_(True),
        )
    )
    return list(ids)


RecipientResolver = Callable[..., Awaitable[list[uuid.UUID]]]


__all__ = [
    "RecipientResolutionError",
    "administrator_user_ids",
    "customer_user_id",
    "technician_user_id",
]
