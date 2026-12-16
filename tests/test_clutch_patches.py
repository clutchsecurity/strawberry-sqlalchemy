"""Tests for the behaviour Clutch's fork adds on top of upstream."""

from typing import Any, Optional

import pytest
import strawberry
from sqlalchemy import Column, ForeignKey, Integer, String
from sqlalchemy.ext.asyncio.engine import AsyncEngine
from sqlalchemy.orm import relationship
from strawberry.annotation import StrawberryAnnotation
from strawberry.types.arguments import StrawberryArgument
from strawberry.types.base import get_object_definition
from strawberry_sqlalchemy_mapper import StrawberrySQLAlchemyMapper
from strawberry_sqlalchemy_mapper.loader import StrawberrySQLAlchemyLoader


@pytest.fixture
def department_and_employee_tables(base: Any):
    class Department(base):
        __tablename__ = "department"
        id = Column(Integer, autoincrement=True, primary_key=True)
        name = Column(String, nullable=False, doc="The department's name")
        employees = relationship("Employee", back_populates="department")

    class Employee(base):
        __tablename__ = "employee"
        id = Column(Integer, autoincrement=True, primary_key=True)
        name = Column(String, nullable=False)
        department_id = Column(Integer, ForeignKey("department.id"))
        department = relationship("Department", back_populates="employees")

    return Department, Employee


def _inner_filter_argument() -> StrawberryArgument:
    return StrawberryArgument(
        python_name="inner_filter",
        graphql_name="innerFilter",
        type_annotation=StrawberryAnnotation(Optional[str]),
        default=None,
    )


def _graphql_argument_names(schema: strawberry.Schema, type_name: str, field_name: str):
    graphql_type = schema._schema.get_type(type_name)
    return list(graphql_type.fields[field_name].args)


def test_generated_resolvers_do_not_expose_kwargs(department_and_employee_tables):
    department_table, employee_table = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(department_table)
    class Department: ...

    @mapper.type(employee_table)
    class Employee: ...

    @strawberry.type
    class Query:
        @strawberry.field
        def departments(self) -> list[Department]:
            return []

    mapper.finalize()
    schema = strawberry.Schema(query=Query)

    assert _graphql_argument_names(schema, "Department", "employees") == [
        "first",
        "after",
        "last",
        "before",
    ]
    assert _graphql_argument_names(schema, "Employee", "department") == []


@pytest.mark.asyncio
async def test_arguments_attached_to_generated_fields_reach_their_resolvers(
    base: Any,
    async_engine: AsyncEngine,
    async_sessionmaker,
    department_and_employee_tables,
):
    department_table, employee_table = department_and_employee_tables
    async with async_engine.begin() as conn:
        await conn.run_sync(base.metadata.create_all)
    mapper = StrawberrySQLAlchemyMapper()

    global Department, Employee
    try:

        @mapper.type(department_table)
        class Department: ...

        @mapper.type(employee_table)
        class Employee: ...

        @strawberry.type
        class Query:
            @strawberry.field
            async def employee(self, id: strawberry.ID) -> Employee:
                async with async_sessionmaker() as session:
                    return await session.get(employee_table, int(id))

        mapper.finalize()
        for type_, field_name in ((Department, "employees"), (Employee, "department")):
            field = get_object_definition(type_, strict=True).get_field(field_name)
            field.base_resolver.arguments = [_inner_filter_argument()]
        schema = strawberry.Schema(query=Query)

        assert _graphql_argument_names(schema, "Department", "employees") == ["innerFilter"]
        assert _graphql_argument_names(schema, "Employee", "department") == ["innerFilter"]

        async with async_sessionmaker(expire_on_commit=False) as session:
            department = department_table(name="Engineering")
            employee1 = employee_table(name="Employee 1", department=department)
            employee2 = employee_table(name="Employee 2", department=department)
            session.add_all([department, employee1, employee2])
            await session.commit()

        result = await schema.execute(
            """
            query GetEmployee($id: ID!) {
              employee(id: $id) {
                name
                department(innerFilter: "x") {
                  name
                  employees(innerFilter: "y") {
                    edges { node { name } }
                  }
                }
              }
            }
            """,
            variable_values={"id": employee1.id},
            context_value={
                "sqlalchemy_loader": StrawberrySQLAlchemyLoader(
                    async_bind_factory=async_sessionmaker
                )
            },
        )

        assert result.errors is None
        assert result.data == {
            "employee": {
                "name": "Employee 1",
                "department": {
                    "name": "Engineering",
                    "employees": {
                        "edges": [
                            {"node": {"name": "Employee 1"}},
                            {"node": {"name": "Employee 2"}},
                        ]
                    },
                },
            }
        }
    finally:
        del Department, Employee
