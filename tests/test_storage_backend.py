from pathlib import Path

from backend.storage import PolyEdgeStore


def test_explicit_db_path_overrides_database_url(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/polyedge")
    monkeypatch.setenv("POSTGRES_URL", "postgresql://user:pass@localhost:5432/polyedge")
    store = PolyEdgeStore(tmp_path / "isolated.db")
    assert store.backend == "sqlite"
    assert store.db_path == tmp_path / "isolated.db"


def test_default_store_selects_postgres_lazily_when_env_set(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/polyedge")
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    store = PolyEdgeStore()
    assert store.backend == "postgres"
    assert store._schema_ready is False
    assert store._format_sql("SELECT * FROM subscribers WHERE id = ? AND tier = ?") == (
        "SELECT * FROM subscribers WHERE id = %s AND tier = %s"
    )
