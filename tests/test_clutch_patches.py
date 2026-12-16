"""Tests for the behaviour Clutch's fork adds on top of upstream."""

from types import SimpleNamespace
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


@pytest.fixture
def noload_department_and_employee_tables(base: Any):
    class Department(base):
        __tablename__ = "department"
        id = Column(Integer, autoincrement=True, primary_key=True)
        employees = relationship("Employee", back_populates="department", lazy="noload")

    class Employee(base):
        __tablename__ = "employee"
        id = Column(Integer, autoincrement=True, primary_key=True)
        department_id = Column(Integer, ForeignKey("department.id"))
        department = relationship("Department", back_populates="employees", lazy="noload")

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


class _RecordingLoader:
    def __init__(self, loaded: object) -> None:
        self.loaded = loaded
        self.loaded_keys: list = []

    def loader_for(self, relationship):
        return self

    async def load(self, key, **kwargs):
        self.loaded_keys.append(key)
        return self.loaded


@pytest.mark.asyncio
async def test_unloaded_noload_list_relationship_resolves_without_the_loader(
    noload_department_and_employee_tables,
):
    department_table, _ = noload_department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()
    resolver = mapper.relationship_resolver_for(
        department_table.__mapper__.relationships["employees"]
    )
    loader = _RecordingLoader(loaded=["loaded employee"])

    related = await resolver(
        department_table(id=1),
        SimpleNamespace(context={"sqlalchemy_loader": loader}),
    )

    assert list(related) == []
    assert loader.loaded_keys == []


@pytest.mark.asyncio
async def test_unloaded_noload_scalar_relationship_without_a_value_uses_the_loader(
    noload_department_and_employee_tables,
):
    _, employee_table = noload_department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()
    resolver = mapper.relationship_resolver_for(
        employee_table.__mapper__.relationships["department"]
    )
    loader = _RecordingLoader(loaded="loaded department")

    related = await resolver(
        employee_table(id=1, department_id=7),
        SimpleNamespace(context={"sqlalchemy_loader": loader}),
    )

    assert related == "loaded department"
    assert loader.loaded_keys == [(7,)]


@pytest.mark.asyncio
async def test_unloaded_lazy_select_relationship_uses_the_loader(
    department_and_employee_tables,
):
    department_table, _ = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()
    resolver = mapper.relationship_resolver_for(
        department_table.__mapper__.relationships["employees"]
    )
    loader = _RecordingLoader(loaded=["loaded employee"])

    related = await resolver(
        department_table(id=1),
        SimpleNamespace(context={"sqlalchemy_loader": loader}),
    )

    assert related == ["loaded employee"]
    assert loader.loaded_keys == [(1,)]


def test_column_doc_becomes_field_description(department_and_employee_tables):
    department_table, employee_table = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(department_table)
    class Department: ...

    @mapper.type(employee_table)
    class Employee: ...

    mapper.finalize()

    department_definition = get_object_definition(Department, strict=True)
    assert department_definition.get_field("name").description == "The department's name"
    assert department_definition.get_field("id").description is None


def test_column_doc_does_not_replace_a_declared_field(department_and_employee_tables):
    department_table, employee_table = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(department_table)
    class Department:
        name: str = strawberry.field(description="Declared on the type")

    @mapper.type(employee_table)
    class Employee: ...

    mapper.finalize()

    department_definition = get_object_definition(Department, strict=True)
    assert department_definition.get_field("name").description == "Declared on the type"


def test_type_description(department_and_employee_tables):
    department_table, employee_table = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(department_table, description="A department")
    class Department: ...

    @mapper.type(employee_table, use_federation=True, description="An employee")
    class Employee: ...

    mapper.finalize()

    assert get_object_definition(Department, strict=True).description == "A department"
    assert get_object_definition(Employee, strict=True).description == "An employee"


def test_type_description_defaults_to_none(department_and_employee_tables):
    department_table, employee_table = department_and_employee_tables
    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(department_table)
    class Department: ...

    @mapper.type(employee_table)
    class Employee: ...

    mapper.finalize()

    assert get_object_definition(Department, strict=True).description is None


def test_interface_description(base: Any):
    class Person(base):
        __tablename__ = "person"
        id = Column(Integer, primary_key=True)
        type = Column(String(50))
        __mapper_args__ = {"polymorphic_identity": "person", "polymorphic_on": type}

    mapper = StrawberrySQLAlchemyMapper()

    @mapper.type(Person, make_interface=True, description="A person")
    class PersonInterface: ...

    mapper.finalize()

    assert get_object_definition(PersonInterface, strict=True).description == "A person"
