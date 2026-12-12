from __future__ import annotations

from sqlalchemy import URL, create_engine
from sqlalchemy.orm import sessionmaker

from .config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER

def mysql_url(database: str | None) -> URL:
    # 账号密码使用原值传给驱动，避免 @、:、/ 等被解析为 URL 分隔符。
    return URL.create(
        "mysql+pymysql", username=DB_USER, password=DB_PASSWORD,
        host=DB_HOST, port=DB_PORT, database=database, query={"charset": "utf8mb4"},
    )


DATABASE_URL = mysql_url(DB_NAME)

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=3600,
    pool_size=10,
    max_overflow=20,
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
