from collections.abc import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from core.config import get_settings

settings = get_settings()

# Build async URL
_raw = settings.DATABASE_URL

def _make_async_url(url: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return url.replace(prefix, "postgresql+psycopg://", 1)
    return url.replace("+asyncpg", "+psycopg")

_db_url = _make_async_url(_raw)

engine = create_async_engine(
    _db_url,
    pool_pre_ping=True,
    pool_recycle=300,
    pool_size=settings.DATABASE_POOL_SIZE,
    max_overflow=settings.DATABASE_MAX_OVERFLOW,
    echo=settings.DEBUG,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db() -> None:
    """Initialize PostGIS extension, ORM tables, and SQL migrations."""
    import sqlalchemy

    from db.migrations.runner import run_migrations
    from db.migrations.versions import _0001_alert_summaries as m0001_alert_summaries
    from db.migrations.versions import _0002_subscriptions as m0002_subscriptions
    from db.migrations.versions import _0003_daily_briefings as m0003_daily_briefings

    # Import model modules so Base.metadata knows about ORM tables.
    import models.disaster  # noqa: F401
    import models.auth      # noqa: F401

    async with engine.begin() as conn:
        await conn.execute(sqlalchemy.text("CREATE EXTENSION IF NOT EXISTS postgis;"))
        await conn.execute(sqlalchemy.text('CREATE EXTENSION IF NOT EXISTS "uuid-ossp";'))
        await conn.run_sync(Base.metadata.create_all)
        await run_migrations(
            conn,
            [
                ("0001_alert_summaries", m0001_alert_summaries.upgrade),
                ("0002_subscriptions", m0002_subscriptions.upgrade),
                ("0003_daily_briefings", m0003_daily_briefings.upgrade),
            ],
        )
