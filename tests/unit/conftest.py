import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from alembic.config import Config
from alembic import command
import os

@pytest.fixture(scope="session")
def db_engine():
    # Use file-based SQLite to avoid multi-thread/static-pool :memory: issues
    db_url = "sqlite:///test_unit.db"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    
    # Run Migrations
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")
    
    yield engine
    
    command.downgrade(alembic_cfg, "base")
    engine.dispose()
    if os.path.exists("test_unit.db"):
        os.remove("test_unit.db")

@pytest.fixture
def db_session(db_engine):
    Session = sessionmaker(bind=db_engine)
    session = Session()
    yield session
    session.rollback()
    session.close()
