"""Journal schema is additive, checksum-manifested and protected from empty repair."""
from sqlalchemy import ForeignKeyConstraint

from lumen.models.chat_infrastructure import ChatEnvironmentGeneration, ChatRuntimeEnvironment
from lumen.scripts.migrate import MIGRATIONS, _statements, load_manifest
from lumen.scripts.schema_repair import RECREATABLE_EMPTY


def test_generation_journal_migration_and_metadata_preserve_durable_identity():
    migration = next(item for item in load_manifest() if item.logical_id == "032-environment-generation-journal")
    statements = _statements(MIGRATIONS / migration.relative_path)
    assert len(statements) == 2
    assert all(statement.startswith("CREATE TABLE IF NOT EXISTS ") for statement in statements)
    environment, generation = statements
    assert "PRIMARY KEY (deployment_id, pool_name)" in environment
    assert "PRIMARY KEY (deployment_id, pool_name, generation)" in generation
    assert "UNIQUE KEY uq_environment_generation_key (deployment_id, pool_name, idempotency_key)" in generation
    assert "REFERENCES chat_runtime_pools (id) ON DELETE RESTRICT" in environment
    assert "REFERENCES chat_runtime_environments (deployment_id, pool_name) ON DELETE RESTRICT" in generation
    for model in (ChatRuntimeEnvironment, ChatEnvironmentGeneration):
        table = model.__table__
        assert table.name not in RECREATABLE_EMPTY
        assert all(column.name in statements[0] + statements[1] for column in table.columns)
    assert [column.name for column in ChatRuntimeEnvironment.__table__.primary_key.columns] == [
        "deployment_id", "pool_name",
    ]
    assert [column.name for column in ChatEnvironmentGeneration.__table__.primary_key.columns] == [
        "deployment_id", "pool_name", "generation",
    ]
    assert any(
        isinstance(constraint, ForeignKeyConstraint) and constraint.ondelete == "RESTRICT"
        for constraint in ChatEnvironmentGeneration.__table__.constraints
    )
    assert not any(
        word in column.name
        for table in (ChatRuntimeEnvironment.__table__, ChatEnvironmentGeneration.__table__)
        for column in table.columns
        for word in ("password", "token", "credential", "kubeconfig", "payload", "message")
    )
