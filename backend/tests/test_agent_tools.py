from __future__ import annotations

import uuid
from datetime import date

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import (
    ComplaintStatus,
    EquipmentDocumentType,
    TechnicianAssignmentStatus,
    WorkOrderStatus,
)
from app.models.service_record import ServiceRecord
from app.services.agent.sources import SourceCollector
from app.services.agent.tools import build_readonly_tools
from app.services.rag import retrieval as retrieval_module
from tests.agent_support import (
    create_ready_document,
    fake_embeddings,
    invoke_tool,
    tool_by_name,
)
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


@pytest.fixture(autouse=True)
def deterministic_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        retrieval_module,
        "get_embedding_service",
        fake_embeddings,
    )


def _tools(session: AsyncSession, actor):
    return build_readonly_tools(session, actor, SourceCollector())


async def test_customer_equipment_tool_uses_trusted_identity(
    db_session: AsyncSession,
) -> None:
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    await create_equipment(db_session, customer_b.customer)

    result = await invoke_tool(
        _tools(db_session, actor_for(customer_a)),
        "get_customer_equipment",
        {},
    )

    assert result["count"] == 1
    assert result["items"][0]["equipment_id"] == str(equipment_a.id)

    schema = tool_by_name(
        _tools(db_session, actor_for(customer_a)),
        "get_customer_equipment",
    ).args_schema
    assert "customer_id" not in schema.model_fields


async def test_customer_equipment_tool_is_customer_only(
    db_session: AsyncSession,
) -> None:
    technician = await create_technician(db_session)
    result = await invoke_tool(
        _tools(db_session, actor_for(technician)),
        "get_customer_equipment",
        {},
    )
    assert result["error"]["code"] == "not_available"


async def test_equipment_details_enforces_authorization(
    db_session: AsyncSession,
) -> None:
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    equipment_b = await create_equipment(db_session, customer_b.customer)
    tools = _tools(db_session, actor_for(customer_a))

    own = await invoke_tool(
        tools,
        "get_equipment_details",
        {"equipment_id": str(equipment_a.id)},
    )
    assert own["equipment"]["equipment_id"] == str(equipment_a.id)

    foreign = await invoke_tool(
        tools,
        "get_equipment_details",
        {"equipment_id": str(equipment_b.id)},
    )
    assert foreign["error"]["code"] == "not_found"


async def test_technician_equipment_access_follows_assignments(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    other_equipment = await create_equipment(
        db_session,
        customer.customer,
        manufacturer="Fronius",
        model="Symo",
    )
    technician = await create_technician(db_session)
    complaint = await create_complaint(
        db_session,
        customer.customer,
        equipment=equipment,
        status=ComplaintStatus.APPROVED,
        admin=admin,
    )
    work_order = await create_work_order(
        db_session,
        complaint,
        status=WorkOrderStatus.ASSIGNED,
        admin=admin,
    )
    await create_assignment(
        db_session,
        work_order,
        technician.technician,
        status=TechnicianAssignmentStatus.ACCEPTED,
    )
    tools = _tools(db_session, actor_for(technician))

    assigned = await invoke_tool(
        tools,
        "get_equipment_details",
        {"equipment_id": str(equipment.id)},
    )
    assert assigned["equipment"]["equipment_id"] == str(equipment.id)

    unrelated = await invoke_tool(
        tools,
        "get_equipment_details",
        {"equipment_id": str(other_equipment.id)},
    )
    assert unrelated["error"]["code"] == "not_found"


async def test_work_order_tool_scopes_by_actor(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    equipment_b = await create_equipment(
        db_session,
        customer_b.customer,
        manufacturer="Fronius",
        model="Symo",
    )
    complaint_a = await create_complaint(
        db_session,
        customer_a.customer,
        equipment=equipment_a,
        status=ComplaintStatus.APPROVED,
        admin=admin,
    )
    work_order_a = await create_work_order(
        db_session,
        complaint_a,
        status=WorkOrderStatus.ASSIGNED,
        admin=admin,
    )
    complaint_b = await create_complaint(
        db_session,
        customer_b.customer,
        equipment=equipment_b,
        status=ComplaintStatus.APPROVED,
        admin=admin,
    )
    await create_work_order(
        db_session,
        complaint_b,
        status=WorkOrderStatus.ASSIGNED,
        admin=admin,
    )

    customer_result = await invoke_tool(
        _tools(db_session, actor_for(customer_a)),
        "get_authorized_work_orders",
        {},
    )
    assert [item["work_order_id"] for item in customer_result["items"]] == [
        str(work_order_a.id)
    ]

    technician = await create_technician(db_session)
    await create_assignment(
        db_session,
        work_order_a,
        technician.technician,
        status=TechnicianAssignmentStatus.ACCEPTED,
    )
    technician_result = await invoke_tool(
        _tools(db_session, actor_for(technician)),
        "get_authorized_work_orders",
        {},
    )
    assert [item["work_order_id"] for item in technician_result["items"]] == [
        str(work_order_a.id)
    ]


async def test_service_history_tool_enforces_equipment_scope(
    db_session: AsyncSession,
) -> None:
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    equipment_b = await create_equipment(
        db_session,
        customer_b.customer,
        manufacturer="Fronius",
        model="Symo",
    )
    technician = await create_technician(db_session)
    db_session.add(
        ServiceRecord(
            equipment_id=equipment_a.id,
            technician_id=technician.technician.id,
            service_date=date.today(),
            work_performed="Replaced the DC surge protection module.",
        )
    )
    await db_session.flush()

    own = await invoke_tool(
        _tools(db_session, actor_for(customer_a)),
        "search_service_history",
        {"equipment_id": str(equipment_a.id)},
    )
    assert own["count"] == 1
    assert own["items"][0]["equipment_id"] == str(equipment_a.id)

    foreign = await invoke_tool(
        _tools(db_session, actor_for(customer_a)),
        "search_service_history",
        {"equipment_id": str(equipment_b.id)},
    )
    assert foreign["error"]["code"] == "not_found"


async def test_knowledge_search_collects_grounded_sources(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    document, chunk = await create_ready_document(
        db_session,
        admin=admin,
        customer=customer,
        equipment=equipment,
        title="SolarMax inverter manual",
        content="To clear error E02, reset the DC isolator and restart.",
        document_type=EquipmentDocumentType.TROUBLESHOOTING_GUIDE,
        page_start=12,
        page_end=12,
    )
    collector = SourceCollector()
    tools = build_readonly_tools(
        db_session,
        actor_for(customer),
        collector,
    )

    result = await invoke_tool(
        tools,
        "search_equipment_knowledge",
        {"query": "error E02 reset", "equipment_id": str(equipment.id)},
    )

    assert result["count"] == 1
    assert result["results"][0]["document_title"] == "SolarMax inverter manual"
    assert "storage_uri" not in result["results"][0]
    assert len(collector.sources) == 1
    source = collector.sources[0]
    assert source.document_id == document.id
    assert source.chunk_id == chunk.id
    assert source.page_start == 12
    assert source.equipment_id == equipment.id


async def test_knowledge_search_cannot_escape_customer_scope(
    db_session: AsyncSession,
) -> None:
    admin = await create_admin(db_session)
    customer_a = await create_customer(db_session)
    customer_b = await create_customer(db_session)
    equipment_a = await create_equipment(db_session, customer_a.customer)
    equipment_b = await create_equipment(
        db_session,
        customer_b.customer,
        manufacturer="Fronius",
        model="Symo",
    )
    await create_ready_document(
        db_session,
        admin=admin,
        customer=customer_a,
        equipment=equipment_a,
        title="Customer A manual",
        content="Battery reset procedure for customer A.",
    )
    await create_ready_document(
        db_session,
        admin=admin,
        customer=customer_b,
        equipment=equipment_b,
        title="Customer B manual",
        content="Battery reset procedure for customer B.",
    )
    collector = SourceCollector()
    tools = build_readonly_tools(
        db_session,
        actor_for(customer_a),
        collector,
    )

    result = await invoke_tool(
        tools,
        "search_equipment_knowledge",
        {"query": "battery reset", "equipment_id": str(equipment_b.id)},
    )
    assert result["error"]["code"] == "not_found"
    assert collector.sources == []


async def test_tool_schemas_reject_unknown_arguments(
    db_session: AsyncSession,
) -> None:
    customer = await create_customer(db_session)
    equipment = await create_equipment(db_session, customer.customer)
    tools = _tools(db_session, actor_for(customer))

    with pytest.raises(ValidationError):
        await invoke_tool(
            tools,
            "get_equipment_details",
            {
                "equipment_id": str(equipment.id),
                "customer_id": str(uuid.uuid4()),
            },
        )

    with pytest.raises(ValidationError):
        await invoke_tool(
            tools,
            "search_equipment_knowledge",
            {"query": "   "},
        )
