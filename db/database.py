import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv

load_dotenv()

# Accept either the standard name or the Render-dashboard name
DATABASE_URL = (
    os.getenv("DATABASE_URL") or
    os.getenv("Quantara_DB") or
    "postgresql://localhost/quantara"
)

# Render provides postgres:// but SQLAlchemy needs postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# 13 Dec 2026: a query on a dropped connection waited forever (the collector sat 28 minutes in one query, nothing in the
# logs). On Postgres: TCP keepalives notice a dead connection within about a minute, and every transaction gets a limit —
# a statement over 5 minutes, or a lock wait over 1 minute, fails with an error the collector logs and moves past.
_pg = DATABASE_URL.startswith("postgresql")
engine = create_engine(DATABASE_URL, pool_pre_ping=True,
                       connect_args={"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
                                     "keepalives_count": 3, "connect_timeout": 20} if _pg else {})
if _pg:
    from sqlalchemy import event

    @event.listens_for(engine, "begin")
    def _limits(conn):
        conn.exec_driver_sql(f"SET LOCAL statement_timeout = '{int(os.getenv('DB_STATEMENT_TIMEOUT_S', '300'))}s'")
        conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{int(os.getenv('DB_LOCK_TIMEOUT_S', '60'))}s'")

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
Base = declarative_base()
