"""Test setup.

Unit tests need nothing. Database tests need a disposable Postgres with pgvector:
    TEST_DATABASE_URL=postgresql+psycopg://kavya:kavya@localhost:5432/kavya_test pytest
They are skipped when TEST_DATABASE_URL is not set. The test database is wiped.
"""
import os
import tempfile

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")
if TEST_DB:
    os.environ["DATABASE_URL"] = TEST_DB
os.environ.setdefault("SECRET_KEY", "test-secret-key")
_tmp = tempfile.mkdtemp()
os.environ.setdefault("MEDIA_DIR", os.path.join(_tmp, "media"))
os.environ.setdefault("PRIVATE_DIR", os.path.join(_tmp, "private"))
os.environ["EMBED_MODEL"] = ""  # keyword search in tests


@pytest.fixture(scope="session")
def engine():
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    from sqlalchemy import create_engine, text

    from app.models import Base
    eng = create_engine(TEST_DB)
    with eng.begin() as c:
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def s(engine):
    from sqlalchemy.orm import Session
    conn = engine.connect()
    trans = conn.begin()
    session = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    trans.rollback()
    conn.close()


@pytest.fixture
def make_tenant(s):
    from app.models import Tenant

    def _make(name="T", playbook="solar", **settings):
        t = Tenant(name=name, industry=playbook, playbook=playbook, settings={"autonomy": "semi", **settings})
        s.add(t)
        s.flush()
        return t
    return _make
