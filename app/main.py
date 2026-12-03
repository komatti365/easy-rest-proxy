import hmac
import json
import logging
import os
import traceback
import asyncio
from datetime import datetime
from typing import Any, Dict, Optional
from contextlib import asynccontextmanager
from urllib.parse import quote_plus

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status, Path
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import String, Text, DateTime, select, delete as sql_delete, func, and_, or_, text, inspect
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.exc import IntegrityError
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

def _read_secret_or_env(env_name: str, file_env_name: str, default: Optional[str] = None) -> Optional[str]:
    file_path = os.getenv(file_env_name)
    if file_path and os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            val = f.read().strip()
            if val:
                return val
    val = os.getenv(env_name)
    if val is not None:
        val = val.strip()
        if val:
            return val
    return default

# Configuration
PROXY_API_KEY = _read_secret_or_env("PROXY_API_KEY", "PROXY_API_KEY_FILE")
PROXY_READONLY_API_KEY = _read_secret_or_env("PROXY_READONLY_API_KEY", "PROXY_READONLY_API_KEY_FILE")

DATABASE_URL = os.getenv("DATABASE_URL")
DB_USER = _read_secret_or_env("DB_USER", "DB_USER_FILE", "restdb_user")
DB_PASSWORD = _read_secret_or_env("DB_PASSWORD", "DB_PASSWORD_FILE", "")
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "3306")
DB_NAME = _read_secret_or_env("DB_NAME", "DB_NAME_FILE", "restdb_proxy")

# Build database URL if not provided
if not DATABASE_URL:
    DATABASE_URL = (
        f"mysql+aiomysql://{quote_plus(DB_USER or '')}:{quote_plus(DB_PASSWORD or '')}"
        f"@{DB_HOST}:{DB_PORT}/{quote_plus(DB_NAME or '')}"
    )

# SQLAlchemy setup
engine = create_async_engine(DATABASE_URL, echo=False, future=True, pool_pre_ping=True)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Security limits
MAX_QUERY_DEPTH = 10
MAX_PAGE_LIMIT = 1000
MAX_BULK_INSERT = 500
MAX_REGEX_LENGTH = 256
READONLY_AUDIT_COLUMNS = frozenset({"id", "created_at", "updated_at"})


# SQLAlchemy 2.0 Base Class
class Base(DeclarativeBase):
    pass


# Models
class Queue(Base):
    __tablename__ = "queue"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False)
    priority: Mapped[bool] = mapped_column(default=False, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class RequestModel(Base):
    __tablename__ = "requests"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class Quote(Base):
    __tablename__ = "quote"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False)
    liveId: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    quotedAt: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class Config(Base):
    __tablename__ = "config"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    value: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=func.now(), onupdate=func.now(), nullable=False)


class NowPlaying(Base):
    __tablename__ = "nowplaying"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    duration: Mapped[Optional[int]] = mapped_column(nullable=True)
    remainingTime: Mapped[Optional[int]] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=func.now(), onupdate=func.now(), nullable=False)


class VideoInfoCache(Base):
    __tablename__ = "video_info_cache"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class PickupQueue(Base):
    __tablename__ = "pickup_queue"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False)
    priority: Mapped[bool] = mapped_column(default=False, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class BackupQueue(Base):
    __tablename__ = "backup_queue"
    
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    videoId: Mapped[str] = mapped_column(String(255), nullable=False)
    priority: Mapped[bool] = mapped_column(default=False, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    thumbnailUrl: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class BotNotification(Base):
    __tablename__ = "bot_notifications"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    eventType: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)


class DiscordGuildSetting(Base):
    __tablename__ = "discord_guild_settings"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    guildId: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    extraRequestChannels: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    logRoutes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=func.now(), onupdate=func.now(), nullable=False)


# Pydantic models
class QueueItem(BaseModel):
    videoId: str
    priority: Optional[bool] = False


# Lifespan context manager for FastAPI
MAX_DB_INIT_RETRIES = int(os.getenv("DB_INIT_RETRIES", "10"))
DB_INIT_RETRY_DELAY = float(os.getenv("DB_INIT_RETRY_DELAY", "3"))

async def migrate_database(conn):
    """queue, requests, quote, pickup_queue, backup_queue テーブルに title と thumbnailUrl カラムがあるか確認し、なければ追加する"""
    def check_and_add_columns(connection):
        inspector = inspect(connection)
        for table_name in ["queue", "requests", "quote", "pickup_queue", "backup_queue"]:
            if not inspector.has_table(table_name):
                continue
            
            columns = [col["name"] for col in inspector.get_columns(table_name)]
            
            if "title" not in columns:
                logger.info(f"Adding column 'title' to table '{table_name}'")
                connection.execute(text(f"ALTER TABLE `{table_name}` ADD COLUMN `title` VARCHAR(1024) NULL"))
                
            if "thumbnailUrl" not in columns:
                logger.info(f"Adding column 'thumbnailUrl' to table '{table_name}'")
                connection.execute(text(f"ALTER TABLE `{table_name}` ADD COLUMN `thumbnailUrl` VARCHAR(1024) NULL"))

    try:
        await conn.run_sync(check_and_add_columns)
    except Exception as e:
        logger.warning(f"Failed to migrate tables: {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Database initialization and cleanup on startup/shutdown."""
    logger.info(f"Attempting to connect to database at {DB_HOST}:{DB_PORT}/{DB_NAME}")
    for attempt in range(1, MAX_DB_INIT_RETRIES + 1):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                # 自動マイグレーションの実行
                await migrate_database(conn)
            logger.info("Database tables created/verified/migrated successfully")
            break
        except Exception as e:
            logger.warning(
                f"Database initialization attempt {attempt}/{MAX_DB_INIT_RETRIES} failed: {e}"
            )
            logger.debug(f"Startup error details:\n{traceback.format_exc()}")
            if attempt == MAX_DB_INIT_RETRIES:
                logger.error(
                    "Database initialization failed after maximum retries. Aborting startup."
                )
                raise
            await asyncio.sleep(DB_INIT_RETRY_DELAY)
            
    yield
    
    # Shutdown
    logger.info("Shutting down database engine...")
    await engine.dispose()


# FastAPI app
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").lower() == "true"
app = FastAPI(
    title="restdb.io compatibility proxy (MariaDB backend)",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)

# CORS setup with ALLOWED_ORIGINS environment variable support (disabled by default)
ALLOWED_ORIGINS = [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "").split(",") if origin.strip()]
if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False if "*" in ALLOWED_ORIGINS else True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        allow_headers=["Content-Type", "x-apikey", "X-HTTP-Method-Override"],
    )


@app.middleware("http")
async def http_method_override_middleware(request: Request, call_next):
    """Support X-HTTP-Method-Override header to override HTTP methods."""
    method_override = request.headers.get("x-http-method-override")
    if method_override and request.method == "POST":
        method_override = method_override.upper()
        if method_override in ("PUT", "PATCH", "DELETE"):
            request.scope["method"] = method_override
            logger.info(f"Method overridden to {method_override} via X-HTTP-Method-Override")

    response = await call_next(request)
    return response


# Dependency: get database session
async def get_session() -> AsyncSession:
    async with async_session() as session:
        yield session


# API key check (Fail-Closed + constant-time comparison + header-only)
async def check_api_key(
    request: Request,
    x_apikey: Optional[str] = Header(None),
):
    if not PROXY_API_KEY and not PROXY_READONLY_API_KEY:
        logger.error("API authentication is not configured (PROXY_API_KEY is unset). Denying request.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication is not configured",
        )

    if not x_apikey:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing API key",
        )

    # 1. マスターキー(PROXY_API_KEY)が一致すれば、すべてのメソッドを許可
    if PROXY_API_KEY and hmac.compare_digest(x_apikey, PROXY_API_KEY):
        return

    # 2. 読み取り専用キー(PROXY_READONLY_API_KEY)が一致し、メソッドがGET/HEAD/OPTIONSの場合のみ許可
    if PROXY_READONLY_API_KEY and hmac.compare_digest(x_apikey, PROXY_READONLY_API_KEY):
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Write operations are not allowed with a read-only API key",
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid or missing API key",
    )


# Utility: Parse MongoDB-like query
def parse_mongodb_query(q_str: Optional[str]) -> Dict[str, Any]:
    """Parse MongoDB-like query from JSON string. Raises 400 on malformed JSON."""
    if not q_str:
        return {}
    try:
        parsed = json.loads(q_str)
    except json.JSONDecodeError as e:
        logger.warning(f"Failed to parse query: {e}")
        raise HTTPException(status_code=400, detail="Invalid JSON in query parameter 'q'")
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Query parameter 'q' must be a JSON object")
    return parsed


# Utility: Parse header options (h parameter)
def parse_header_options(h_str: Optional[str]) -> Dict[str, Any]:
    """Parse header options: {$orderby, $fields, $max, $skip}"""
    if not h_str:
        return {}
    try:
        parsed = json.loads(h_str)
    except json.JSONDecodeError as e:
        logger.warning(f"Failed to parse header options: {e}")
        raise HTTPException(status_code=400, detail="Invalid JSON in parameter 'h'")
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Parameter 'h' must be a JSON object")
    return parsed


def _get_valid_column(model, field_name: str):
    """Return SQLAlchemy column attribute only if it is a real table column."""
    mapped_field_name = "id" if field_name == "_id" else field_name
    if mapped_field_name not in model.__table__.columns:
        return None
    return getattr(model, mapped_field_name, None)


# Utility: Build ORM filter from MongoDB query
def build_filter(query: Dict[str, Any], model, depth: int = 0) -> Any:
    """Convert MongoDB-like query to SQLAlchemy filter with depth and column validation."""
    if depth > MAX_QUERY_DEPTH:
        raise HTTPException(status_code=400, detail="Query nesting depth limit exceeded")
    if not isinstance(query, dict):
        raise HTTPException(status_code=400, detail="Invalid query structure")

    filters = []
    for field_name, condition in query.items():
        # Handle logical operators
        if field_name == "$or" and isinstance(condition, list):
            or_filters = []
            for sub_query in condition:
                sub_filter = build_filter(sub_query, model, depth + 1)
                if sub_filter is not None:
                    or_filters.append(sub_filter)
            if or_filters:
                filters.append(or_(*or_filters))
            continue

        if field_name == "$and" and isinstance(condition, list):
            and_filters = []
            for sub_query in condition:
                sub_filter = build_filter(sub_query, model, depth + 1)
                if sub_filter is not None:
                    and_filters.append(sub_filter)
            if and_filters:
                filters.append(and_(*and_filters))
            continue

        field = _get_valid_column(model, field_name)
        if field is None:
            continue

        if isinstance(condition, dict):
            # MongoDB operators
            if "$eq" in condition:
                filters.append(field == condition["$eq"])
            if "$gt" in condition:
                filters.append(field > condition["$gt"])
            if "$lt" in condition:
                filters.append(field < condition["$lt"])
            if "$gte" in condition:
                filters.append(field >= condition["$gte"])
            if "$lte" in condition:
                filters.append(field <= condition["$lte"])
            if "$in" in condition and isinstance(condition["$in"], list):
                filters.append(field.in_(condition["$in"]))
            if "$nin" in condition and isinstance(condition["$nin"], list):
                filters.append(~field.in_(condition["$nin"]))
            if "$ne" in condition:
                filters.append(field != condition["$ne"])
            if "$regex" in condition:
                regex_val = condition["$regex"]
                if not isinstance(regex_val, str) or len(regex_val) > MAX_REGEX_LENGTH:
                    raise HTTPException(status_code=400, detail="Invalid or overly long $regex pattern")
                filters.append(field.regexp_match(regex_val))
        else:
            # Direct equality
            filters.append(field == condition)

    return and_(*filters) if filters else None


# Health check
@app.get("/health")
async def health_check(session: AsyncSession = Depends(get_session)):
    """Health check endpoint - no API key required."""
    try:
        await session.execute(select(1))
        return {"status": "ok", "database": "connected"}
    except Exception:
        logger.exception("Health check failed")
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=500,
            content={"status": "error", "database": "failed", "error": "Internal server error"}
        )


# ============================================================
# Generic REST API endpoints for collections (queue, requests)
# ============================================================

def get_model_by_collection(collection: str):
    """Return the model class for a collection name dynamically from SQLAlchemy models."""
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        if getattr(cls, "__tablename__", None) == collection:
            return cls
    return None


@app.get("/rest/_meta")
async def get_meta(_: Any = Depends(check_api_key)):
    """GET /rest/_meta - Get database metadata."""
    try:
        return {
            "collections": [
                "queue",
                "requests",
                "quote",
                "config",
                "nowplaying",
                "video_info_cache",
                "pickup_queue",
                "backup_queue",
                "bot_notifications",
                "discord_guild_settings",
            ],
            "version": "1.0",
            "backend": "MariaDB",
        }
    except Exception as e:
        logger.error(f"Error in GET /rest/_meta: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/rest/{collection}")
@app.get("/{collection}")
async def get_collection(
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    q: Optional[str] = None,
    h: Optional[str] = None,
    sort: Optional[str] = None,
    dir: Optional[int] = None,
    skip: Optional[int] = None,
    max: Optional[int] = None,
    metafields: Optional[bool] = None,
    totals: Optional[bool] = None,
    count: Optional[bool] = None,
    apikey: Optional[str] = None,
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """GET /rest/<collection> - Get list with optional MongoDB query and header options."""
    try:
        # 予約語の除外チェック
        if collection in {"health", "docs", "redoc", "openapi.json", "rest", "_meta"}:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")

        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        # Parse query and options
        query_obj = parse_mongodb_query(q)
        options_obj = parse_header_options(h)
        
        # Merge individual query parameters into options_obj
        if sort is not None:
            direction = dir if dir is not None else 1
            options_obj["$orderby"] = {sort: direction}
        elif dir is not None and "$orderby" in options_obj:
            for k in options_obj["$orderby"]:
                options_obj["$orderby"][k] = dir
                
        if skip is not None:
            options_obj["$skip"] = skip
            
        if max is not None:
            options_obj["$max"] = max
            
        if metafields is not None:
            options_obj["$metafields"] = metafields
            
        is_totals = totals or False
        is_count = count or False
        
        logger.debug(f"GET /rest/{collection}: q={query_obj}, h={options_obj}")
        
        # Determine total count if totals option is enabled
        total_count = 0
        if is_totals:
            count_stmt = select(func.count()).select_from(model)
            if query_obj:
                filter_clause = build_filter(query_obj, model)
                if filter_clause is not None:
                    count_stmt = count_stmt.where(filter_clause)
            count_result = await session.execute(count_stmt)
            total_count = count_result.scalar() or 0
            
            # If only count is requested, return early
            if is_count:
                return {
                    "data": [],
                    "totals": {
                        "count": total_count
                    }
                }
        
        # Build base query
        stmt = select(model)
        
        # Apply filters
        if query_obj:
            filter_clause = build_filter(query_obj, model)
            if filter_clause is not None:
                stmt = stmt.where(filter_clause)
        
        # Apply ordering (from $orderby in options)
        orderby = options_obj.get("$orderby", {})
        if isinstance(orderby, dict):
            for field_name, direction in orderby.items():
                field = _get_valid_column(model, field_name)
                if field is not None:
                    if direction == -1:
                        stmt = stmt.order_by(field.desc())
                    else:
                        stmt = stmt.order_by(field.asc())

        # Apply paging (enforce safe bounds; avoid shadowing built-in max() with query param 'max')
        try:
            raw_skip = int(options_obj.get("$skip", 0) or 0)
            skip_val = raw_skip if raw_skip >= 0 else 0
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid $skip value")
        try:
            raw_limit = options_obj.get("$max", MAX_PAGE_LIMIT)
            limit_val = int(raw_limit) if raw_limit is not None else MAX_PAGE_LIMIT
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid $max value")
        if limit_val <= 0 or limit_val > MAX_PAGE_LIMIT:
            limit_val = MAX_PAGE_LIMIT
        if skip_val:
            stmt = stmt.offset(skip_val)
        stmt = stmt.limit(limit_val)
        
        result = await session.execute(stmt)
        rows = result.scalars().all()
        
        # Build response with $fields filtering
        fields = options_obj.get("$fields", {})
        # Map _id in fields to id
        if "_id" in fields:
            fields["id"] = fields.pop("_id")
            
        include_metafields = options_obj.get("$metafields", False)
        
        items = []
        for row in rows:
            obj = {"_id": str(row.id)}
            for col in row.__table__.columns:
                if col.name != "id":
                    if not fields or col.name in fields:
                        obj[col.name] = getattr(row, col.name)
            
            if include_metafields:
                created_val = getattr(row, "created_at", None) or getattr(row, "quotedAt", None)
                if created_val and isinstance(created_val, datetime):
                    obj["_created"] = created_val.isoformat() + "Z"
                
                changed_val = getattr(row, "updated_at", None) or created_val
                if changed_val and isinstance(changed_val, datetime):
                    obj["_changed"] = changed_val.isoformat() + "Z"
                    
                obj["_version"] = 0
                
            items.append(obj)
            
        if is_totals:
            return {
                "data": items,
                "totals": {
                    "total": total_count,
                    "count": len(items),
                    "skip": skip_val,
                    "max": limit_val
                }
            }
        
        return items
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in GET /rest/{collection}: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="Internal database error")


@app.get("/rest/{collection}/{item_id}")
@app.get("/{collection}/{item_id}")
async def get_collection_item(
    item_id: str,
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    metafields: Optional[bool] = None,
    apikey: Optional[str] = None,
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """GET /rest/<collection>/ID - Get single document by ID."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        if not item_id.isdigit():
            raise HTTPException(status_code=400, detail=f"Invalid item ID: {item_id}. ID must be an integer.")
        
        stmt = select(model).where(model.id == int(item_id))
        result = await session.execute(stmt)
        row = result.scalars().first()
        
        if not row:
            raise HTTPException(status_code=404, detail=f"Document not found: {item_id}")
        
        obj = {"_id": str(row.id)}
        for col in row.__table__.columns:
            if col.name != "id":
                obj[col.name] = getattr(row, col.name)
                
        if metafields:
            created_val = getattr(row, "created_at", None) or getattr(row, "quotedAt", None)
            if created_val and isinstance(created_val, datetime):
                obj["_created"] = created_val.isoformat() + "Z"
            
            changed_val = getattr(row, "updated_at", None) or created_val
            if changed_val and isinstance(changed_val, datetime):
                obj["_changed"] = changed_val.isoformat() + "Z"
                
            obj["_version"] = 0
            
        return obj
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in GET /rest/{collection}/{item_id}: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="Internal database error")


@app.post("/rest/{collection}", status_code=201)
@app.post("/{collection}", status_code=201)
async def post_collection(
    request: Request,
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """POST /rest/<collection> - Create one or more documents."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        body = await request.json()
        if isinstance(body, list):
            if len(body) > MAX_BULK_INSERT:
                raise HTTPException(status_code=400, detail=f"Bulk insert limit exceeded (max {MAX_BULK_INSERT})")
            items = body
        elif isinstance(body, dict):
            items = [body]
        else:
            raise HTTPException(status_code=400, detail="Request body must be a JSON object or array of objects")

        db_items = []
        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="Each item must be a JSON object")
            # Filter only valid writable columns
            kwargs = {}
            for col in model.__table__.columns:
                if col.name not in READONLY_AUDIT_COLUMNS and col.name in item:
                    val = item[col.name]
                    if isinstance(col.type, DateTime) and isinstance(val, str):
                        try:
                            dt = datetime.fromisoformat(val.replace('Z', '+00:00'))
                            val = dt.replace(tzinfo=None)
                        except ValueError:
                            raise HTTPException(status_code=400, detail=f"Invalid datetime format for '{col.name}'")
                    kwargs[col.name] = val
            db_item = model(**kwargs)
            session.add(db_item)
            db_items.append(db_item)
        
        await session.commit()
        for db_item in db_items:
            await session.refresh(db_item)
        
        # Return created items with IDs
        created = []
        for db_item in db_items:
            obj = {"_id": str(db_item.id)}
            for col in db_item.__table__.columns:
                if col.name != "id":
                    obj[col.name] = getattr(db_item, col.name)
            
            # Add metafields by default for newly created items
            created_val = getattr(db_item, "created_at", None) or getattr(db_item, "quotedAt", None)
            if created_val and isinstance(created_val, datetime):
                obj["_created"] = created_val.isoformat() + "Z"
            
            changed_val = getattr(db_item, "updated_at", None) or created_val
            if changed_val and isinstance(changed_val, datetime):
                obj["_changed"] = changed_val.isoformat() + "Z"
                
            obj["_version"] = 0
            
            created.append(obj)
        
        if isinstance(body, list):
            return created
        else:
            return created[0] if created else {}
    except IntegrityError as e:
        logger.warning(f"Integrity error in POST /rest/{collection}: {e}")
        await session.rollback()
        raise HTTPException(status_code=400, detail="Database integrity error (missing required field or duplicate)")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in POST /rest/{collection}: {e}\n{traceback.format_exc()}")
        await session.rollback()
        raise HTTPException(status_code=500, detail="Internal database error")


@app.put("/rest/{collection}/{item_id}")
@app.put("/{collection}/{item_id}")
async def put_collection_item(
    item_id: str,
    request: Request,
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """PUT /rest/<collection>/ID - Update (replace) entire document."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        if not item_id.isdigit():
            raise HTTPException(status_code=400, detail=f"Invalid item ID: {item_id}. ID must be an integer.")
        
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")

        stmt = select(model).where(model.id == int(item_id))
        result = await session.execute(stmt)
        db_item = result.scalars().first()

        if not db_item:
            raise HTTPException(status_code=404, detail=f"Document not found: {item_id}")

        # Update writable fields
        for col in model.__table__.columns:
            if col.name not in READONLY_AUDIT_COLUMNS and col.name in body:
                val = body[col.name]
                if isinstance(col.type, DateTime) and isinstance(val, str):
                    try:
                        dt = datetime.fromisoformat(val.replace('Z', '+00:00'))
                        val = dt.replace(tzinfo=None)
                    except ValueError:
                        raise HTTPException(status_code=400, detail=f"Invalid datetime format for '{col.name}'")
                setattr(db_item, col.name, val)
        
        await session.commit()
        await session.refresh(db_item)
        
        obj = {"_id": str(db_item.id)}
        for col in db_item.__table__.columns:
            if col.name != "id":
                obj[col.name] = getattr(db_item, col.name)
                
        # Add metafields
        created_val = getattr(db_item, "created_at", None) or getattr(db_item, "quotedAt", None)
        if created_val and isinstance(created_val, datetime):
            obj["_created"] = created_val.isoformat() + "Z"
        
        changed_val = getattr(db_item, "updated_at", None) or created_val
        if changed_val and isinstance(changed_val, datetime):
            obj["_changed"] = changed_val.isoformat() + "Z"
            
        obj["_version"] = 0
        
        return obj
    except IntegrityError as e:
        logger.warning(f"Integrity error in PUT /rest/{collection}/{item_id}: {e}")
        await session.rollback()
        raise HTTPException(status_code=400, detail="Database integrity error")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in PUT /rest/{collection}/{item_id}: {e}\n{traceback.format_exc()}")
        await session.rollback()
        raise HTTPException(status_code=500, detail="Internal database error")


@app.patch("/rest/{collection}/{item_id}")
@app.patch("/{collection}/{item_id}")
async def patch_collection_item(
    item_id: str,
    request: Request,
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """PATCH /rest/<collection>/ID - Partial update."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        if not item_id.isdigit():
            raise HTTPException(status_code=400, detail=f"Invalid item ID: {item_id}. ID must be an integer.")
        
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")

        stmt = select(model).where(model.id == int(item_id))
        result = await session.execute(stmt)
        db_item = result.scalars().first()

        if not db_item:
            raise HTTPException(status_code=404, detail=f"Document not found: {item_id}")

        # Update only provided writable fields
        col_map = {col.name: col for col in db_item.__table__.columns}
        for key, value in body.items():
            if key in col_map and key not in READONLY_AUDIT_COLUMNS:
                col = col_map[key]
                if isinstance(col.type, DateTime) and isinstance(value, str):
                    try:
                        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
                        value = dt.replace(tzinfo=None)
                    except ValueError:
                        raise HTTPException(status_code=400, detail=f"Invalid datetime format for '{key}'")
                setattr(db_item, key, value)
        
        await session.commit()
        await session.refresh(db_item)
        
        obj = {"_id": str(db_item.id)}
        for col in db_item.__table__.columns:
            if col.name != "id":
                obj[col.name] = getattr(db_item, col.name)
                
        # Add metafields
        created_val = getattr(db_item, "created_at", None) or getattr(db_item, "quotedAt", None)
        if created_val and isinstance(created_val, datetime):
            obj["_created"] = created_val.isoformat() + "Z"
        
        changed_val = getattr(db_item, "updated_at", None) or created_val
        if changed_val and isinstance(changed_val, datetime):
            obj["_changed"] = changed_val.isoformat() + "Z"
            
        obj["_version"] = 0
        
        return obj
    except IntegrityError as e:
        logger.warning(f"Integrity error in PATCH /rest/{collection}/{item_id}: {e}")
        await session.rollback()
        raise HTTPException(status_code=400, detail="Database integrity error")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in PATCH /rest/{collection}/{item_id}: {e}\n{traceback.format_exc()}")
        await session.rollback()
        raise HTTPException(status_code=500, detail="Internal database error")


@app.delete("/rest/{collection}/*")
@app.delete("/{collection}/*")
async def delete_collection_bulk(
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    q: Optional[str] = None,
    request: Request = None,
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """DELETE /rest/<collection>/* - Delete multiple documents (by IDs or query)."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        deleted_count = 0
        
        # Delete by query
        if q:
            query_obj = parse_mongodb_query(q)
            stmt = select(model)
            if query_obj:
                filter_clause = build_filter(query_obj, model)
                if filter_clause is not None:
                    stmt = stmt.where(filter_clause)
            result = await session.execute(stmt)
            rows = result.scalars().all()
            for row in rows:
                await session.delete(row)
            deleted_count = len(rows)

        # Delete by ID list in body
        else:
            try:
                body_bytes = await request.body()
                if not body_bytes:
                    raise HTTPException(
                        status_code=400, 
                        detail="Delete body is empty. To delete all items, a query must be provided."
                    )
                
                body = json.loads(body_bytes)
                if isinstance(body, list):
                    valid_ids = []
                    for item_id in body:
                        try:
                            valid_ids.append(int(item_id))
                        except ValueError:
                            raise HTTPException(
                                status_code=400, 
                                detail=f"Invalid ID format in list: {item_id}"
                            )
                    
                    if valid_ids:
                        stmt = sql_delete(model).where(model.id.in_(valid_ids))
                        result = await session.execute(stmt)
                        deleted_count = result.rowcount
                else:
                    raise HTTPException(
                        status_code=400, 
                        detail="Request body must be a list of IDs for bulk delete."
                    )
            except json.JSONDecodeError:
                raise HTTPException(
                    status_code=400, 
                    detail="Invalid JSON in request body."
                )
        
        await session.commit()
        return {"deleted": deleted_count}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in DELETE /rest/{collection}/*: {e}\n{traceback.format_exc()}")
        await session.rollback()
        raise HTTPException(status_code=500, detail="Internal database error")


@app.delete("/rest/{collection}/{item_id}")
@app.delete("/{collection}/{item_id}")
async def delete_collection_item(
    item_id: str,
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    q: Optional[str] = None,
    request: Request = None,
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """DELETE /rest/<collection>/ID - Delete single document."""
    try:
        if item_id == "*":
            return await delete_collection_bulk(collection, q=q, request=request, _=_, session=session)

        if not item_id.isdigit():
            raise HTTPException(status_code=400, detail=f"Invalid item ID: {item_id}. ID must be an integer.")

        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        stmt = sql_delete(model).where(model.id == int(item_id))
        await session.execute(stmt)
        await session.commit()
        return {"deleted": item_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in DELETE /rest/{collection}/{item_id}: {e}\n{traceback.format_exc()}")
        await session.rollback()
        raise HTTPException(status_code=500, detail="Internal database error")


@app.get("/rest/{collection}/_meta")
async def get_collection_meta(
    collection: str = Path(..., pattern="^[a-zA-Z0-9_-]+$"),
    _: Any = Depends(check_api_key),
    session: AsyncSession = Depends(get_session),
):
    """GET /rest/<collection>/_meta - Get collection metadata."""
    try:
        model = get_model_by_collection(collection)
        if not model:
            raise HTTPException(status_code=404, detail=f"Collection '{collection}' not found")
        
        # Count documents
        stmt = select(func.count()).select_from(model)
        result = await session.execute(stmt)
        count = result.scalar()
        
        # Get field information
        fields = []
        for col in model.__table__.columns:
            fields.append({
                "name": col.name,
                "type": str(col.type),
                "nullable": col.nullable,
                "primary_key": col.primary_key,
            })
        
        return {
            "collection": collection,
            "count": count,
            "fields": fields,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in GET /rest/{collection}/_meta: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="Internal server error")



