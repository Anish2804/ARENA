from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base
from app.config.settings import settings

if settings.DATABASE_URL.startswith("sqlite"):
    # Used by the test-suite; SQLite serialises writes so give it a generous lock timeout.
    engine = create_async_engine(
        settings.DATABASE_URL, echo=False, connect_args={"timeout": 30}
    )
else:
    engine = create_async_engine(
        settings.DATABASE_URL,
        echo=False,
        pool_pre_ping=True,
        pool_recycle=300,
        # Sized for the API + the embedded worker pool (WORKER_CONCURRENCY workers).
        pool_size=max(5, min(settings.WORKER_CONCURRENCY, 20)),
        max_overflow=10,
    )
AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)

Base = declarative_base()

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
