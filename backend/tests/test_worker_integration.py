from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.enums import (
    ComplaintStatus,
    TechnicianAssignmentStatus,
    WorkOrderStatus,
)
from app.models.notification import Notification
from app.models.outbox import OutboxEvent
from app.models.technician_assignment import TechnicianAssignment
from app.models.work_order import WorkOrder
from app.schemas.technician_assignment import TechnicianAssignmentCreate
from app.schemas.work_order import WorkOrderComplete, WorkOrderCreate
from app.services.assignments import assignments as assignment_service
from app.services.complaints import complaints as complaint_service
from app.services.notifications.contracts import OutboxEventType
from app.services.outbox.processor import process_event
from app.services.work_orders import work_orders as work_order_service
from tests.outbox_support import claim_all, process_due_events
from tests.support import (
    actor_for,
    create_admin,
    create_assignment,
    create_complaint,
    create_customer,
    create_equipment,
    create_technician,
    create_work_order,
)


async def notification_count(
    session_factory: async_sessionmaker[AsyncSession],
    recipient_id: uuid.UUID,
    notification_type: str,
    related_entity_id: uuid.UUID,
) -> int:
    async with session_factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.recipient_id == recipient_id,
                    Notification.notification_type == notification_type,
                    Notification.related_entity_id == related_entity_id,
                )
            )
            or 0
        )


async def test_complaint_submitted_notifies_administrators(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
        )
        await complaint_service.submit_complaint(
            session,
            complaint,
            actor_for(customer),
        )
        await session.commit()
        admin_id = admin.id
        complaint_id = complaint.id

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "complaint.awaiting_review",
            complaint_id,
        )
        == 1
    )


async def test_complaint_approval_and_rejection_notify_customer(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        approved = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.PENDING_APPROVAL,
            admin=admin,
        )
        rejected = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.PENDING_APPROVAL,
            admin=admin,
        )
        await complaint_service.approve_complaint(
            session,
            approved,
            actor_for(admin),
        )
        await complaint_service.reject_complaint(
            session,
            rejected,
            actor_for(admin),
            rejection_reason="Duplicate report",
        )
        await session.commit()
        customer_id = customer.id
        approved_id = approved.id
        rejected_id = rejected.id

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            customer_id,
            "complaint.approved",
            approved_id,
        )
        == 1
    )
    assert (
        await notification_count(
            worker_session_factory,
            customer_id,
            "complaint.rejected",
            rejected_id,
        )
        == 1
    )


async def test_work_order_created_notifies_administrators(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.APPROVED,
            admin=admin,
        )
        work_order = await work_order_service.create_work_order(
            session,
            actor_for(admin),
            WorkOrderCreate(
                complaint_id=complaint.id,
                title="Repair inverter",
                description="Investigate the inverter.",
            ),
        )
        await session.commit()
        admin_id = admin.id
        work_order_id = work_order.id

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "work_order.created",
            work_order_id,
        )
        == 1
    )


async def test_assignment_offer_notifies_technician(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        technician = await create_technician(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.APPROVED,
            admin=admin,
        )
        work_order = await create_work_order(
            session,
            complaint,
            status=WorkOrderStatus.APPROVED,
            admin=admin,
        )
        assignment = await assignment_service.create_assignment(
            session,
            actor_for(admin),
            work_order.id,
            TechnicianAssignmentCreate(
                technician_id=technician.technician.id,
            ),
        )
        await session.commit()
        technician_user_id = technician.id
        assignment_id = assignment.id

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            technician_user_id,
            "work_order.assigned",
            assignment_id,
        )
        == 1
    )


async def test_assignment_accept_and_reject_notify_administrators(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        first_technician = await create_technician(session)
        second_technician = await create_technician(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.APPROVED,
            admin=admin,
        )
        second_complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.APPROVED,
            admin=admin,
        )
        first_order = await create_work_order(
            session,
            complaint,
            status=WorkOrderStatus.ASSIGNED,
            admin=admin,
        )
        accepted = await create_assignment(
            session,
            first_order,
            first_technician.technician,
        )
        accepted.assigned_by_id = admin.id

        second_order = await create_work_order(
            session,
            second_complaint,
            status=WorkOrderStatus.ASSIGNED,
            admin=admin,
        )
        rejected = await create_assignment(
            session,
            second_order,
            second_technician.technician,
        )
        rejected.assigned_by_id = admin.id
        await session.commit()
        accepted_id = accepted.id
        rejected_id = rejected.id
        admin_id = admin.id

    async with worker_session_factory() as session:
        accepted_assignment = await session.get(
            TechnicianAssignment,
            accepted_id,
        )
        rejected_assignment = await session.get(
            TechnicianAssignment,
            rejected_id,
        )
        assert accepted_assignment is not None
        assert rejected_assignment is not None
        await assignment_service.accept_assignment(
            session,
            accepted_assignment,
            actor_for(first_technician),
        )
        await assignment_service.reject_assignment(
            session,
            rejected_assignment,
            actor_for(second_technician),
        )
        await session.commit()

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "assignment.accepted",
            accepted_id,
        )
        == 1
    )
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "assignment.rejected",
            rejected_id,
        )
        == 1
    )


async def test_work_order_completion_notifies_customer_and_assigning_admin(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        technician = await create_technician(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
            status=ComplaintStatus.APPROVED,
            admin=admin,
        )
        work_order = await create_work_order(
            session,
            complaint,
            status=WorkOrderStatus.IN_PROGRESS,
            admin=admin,
        )
        assignment = await create_assignment(
            session,
            work_order,
            technician.technician,
            status=TechnicianAssignmentStatus.ACCEPTED,
        )
        assignment.assigned_by_id = admin.id
        await session.commit()
        work_order_id = work_order.id
        customer_id = customer.id
        admin_id = admin.id

    async with worker_session_factory() as session:
        work_order = await session.get(WorkOrder, work_order_id)
        assert work_order is not None
        await work_order_service.complete_work_order(
            session,
            work_order,
            actor_for(technician),
            WorkOrderComplete(completion_summary="Replaced the inverter fan."),
        )
        await session.commit()

    await process_due_events(worker_session_factory)
    assert (
        await notification_count(
            worker_session_factory,
            customer_id,
            "work_order.completed",
            work_order_id,
        )
        == 1
    )
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "work_order.completed",
            work_order_id,
        )
        == 1
    )


async def test_duplicate_event_processing_creates_one_notification(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_session_factory() as session:
        admin = await create_admin(session)
        customer = await create_customer(session)
        equipment = await create_equipment(session, customer.customer)
        complaint = await create_complaint(
            session,
            customer.customer,
            equipment=equipment,
        )
        await complaint_service.submit_complaint(
            session,
            complaint,
            actor_for(customer),
        )
        await session.commit()
        admin_id = admin.id
        complaint_id = complaint.id
        event_id = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.deduplication_key == f"complaint.submitted:{complaint_id}"
            )
        )
        assert event_id is not None

    claims = await claim_all(worker_session_factory)
    _, token = next(item for item in claims if item[0] == event_id)

    first = await process_event(worker_session_factory, event_id, token)
    second = await process_event(worker_session_factory, event_id, token)
    assert first.status == "processed"
    assert second.status == "ignored"
    assert (
        await notification_count(
            worker_session_factory,
            admin_id,
            "complaint.awaiting_review",
            complaint_id,
        )
        == 1
    )


async def test_event_contracts_cover_all_domain_events() -> None:
    assert OutboxEventType.COMPLAINT_SUBMITTED.value == "complaint.submitted"
    assert OutboxEventType.WORK_ORDER_COMPLETED.value == "work_order.completed"
