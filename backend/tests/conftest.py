from decimal import Decimal
from collections.abc import Generator
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 - register all SQLAlchemy models on Base.metadata
from app.core.config import settings
from app.core.jwt import create_access_token
from app.core.metrics import reset_metrics
from app.core.notification_crypto import generate_encryption_key
from app.core.rate_limit import reset_rate_limiters

if not settings.NOTIFICATION_ENCRYPTION_KEY:
    settings.NOTIFICATION_ENCRYPTION_KEY = generate_encryption_key()
from app.core.security import hash_password
from app.services.health_service import reset_worker_heartbeats
from app.database.base import Base
from app.database.dependencies import get_db
from app.main import app as fastapi_app
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.category import Category
from app.models.customer import Customer
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.models.user import User
from app.models.user_role import UserRole

@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


SQLALCHEMY_TEST_DATABASE_URL = "sqlite://"

engine = create_engine(
    SQLALCHEMY_TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


TestingSessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
)


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    reset_rate_limiters()
    reset_worker_heartbeats()
    reset_metrics()
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        reset_rate_limiters()
        reset_worker_heartbeats()
        reset_metrics()
        session.close()
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            Base.metadata.drop_all(bind=conn)
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


@pytest.fixture()
def client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db() -> Generator[Session, None, None]:
        yield db_session

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    with TestClient(fastapi_app) as test_client:
        yield test_client
    fastapi_app.dependency_overrides.clear()


@pytest.fixture(scope="session")
def pg_isolated_session_factory():
    """
    Session-scoped disposable PostgreSQL database with Alembic schema + triggers.
    Prevents multi-session concurrency tests from accumulating rows in persistent DB.
    """
    from tests.pg_isolation import ephemeral_pg_session_factory

    with ephemeral_pg_session_factory() as ctx:
        yield ctx


_DEFAULT_PASSWORD = "StrongPass123!"
_DEFAULT_PASSWORD_HASH = hash_password(_DEFAULT_PASSWORD)


@pytest.fixture()
def create_user(db_session: Session):
    def _create_user(
        *,
        email: str | None = None,
        password: str = _DEFAULT_PASSWORD,
        first_name: str = "Test",
        last_name: str = "User",
        is_active: bool = True,
    ) -> User:
        pw_hash = (
            _DEFAULT_PASSWORD_HASH
            if password == _DEFAULT_PASSWORD
            else hash_password(password)
        )
        user = User(
            first_name=first_name,
            last_name=last_name,
            email=email or f"user-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=pw_hash,
            is_active=is_active,
        )
        db_session.add(user)
        db_session.commit()
        db_session.refresh(user)
        return user

    return _create_user


@pytest.fixture()
def create_marketplace_admin(db_session: Session, create_user):
    def _create_admin(*, email: str | None = None) -> User:
        user = create_user(email=email)
        db_session.add(UserRole(user_id=user.id, role="MARKETPLACE_ADMIN"))
        db_session.commit()
        db_session.refresh(user)
        return user

    return _create_admin


@pytest.fixture()
def auth_headers():
    def _auth_headers(user: User) -> dict[str, str]:
        token = create_access_token(str(user.id))
        return {"Authorization": f"Bearer {token}"}

    return _auth_headers


@pytest.fixture()
def create_business_with_membership(db_session: Session):
    def _create_business(
        *,
        user: User,
        role: str = "owner",
        business_status: str = "active",
        approval_status: str = "approved",
        membership_status: str = "active",
        name: str = "Acme Commerce",
        slug: str | None = None,
    ) -> tuple[Business, BusinessMembership]:
        business = Business(
            name=name,
            slug=slug or f"biz-{uuid.uuid4().hex[:8]}",
            business_type="retail",
            status=business_status,
            approval_status=approval_status,
        )
        db_session.add(business)
        db_session.flush()

        membership = BusinessMembership(
            user_id=user.id,
            business_id=business.id,
            role=role,
            status=membership_status,
        )
        db_session.add(membership)
        db_session.commit()
        db_session.refresh(business)
        db_session.refresh(membership)
        return business, membership

    return _create_business


@pytest.fixture()
def create_store(db_session: Session):
    def _create_store(
        *,
        business: Business,
        name: str = "Main Store",
        slug: str | None = None,
        status: str = "active",
    ) -> Store:
        store = Store(
            business_id=business.id,
            name=name,
            slug=slug or f"store-{uuid.uuid4().hex[:8]}",
            status=status,
        )
        db_session.add(store)
        db_session.commit()
        db_session.refresh(store)
        return store

    return _create_store


@pytest.fixture()
def create_category(db_session: Session):
    def _create_category(
        *,
        business: Business,
        name: str = "Electronics",
        slug: str | None = None,
        status: str = "active",
    ) -> Category:
        category = Category(
            business_id=business.id,
            name=name,
            slug=slug or f"cat-{uuid.uuid4().hex[:8]}",
            status=status,
        )
        db_session.add(category)
        db_session.commit()
        db_session.refresh(category)
        return category

    return _create_category


@pytest.fixture()
def create_product(db_session: Session):
    def _create_product(
        *,
        business: Business,
        store: Store,
        name: str = "Sample Product",
        slug: str | None = None,
        description: str | None = None,
        brand: str | None = None,
        status: str = "draft",
        categories: list[Category] | None = None,
    ) -> Product:
        product = Product(
            business_id=business.id,
            store_id=store.id,
            name=name,
            slug=slug or f"prod-{uuid.uuid4().hex[:8]}",
            description=description,
            brand=brand,
            status=status,
            categories=categories or [],
        )
        db_session.add(product)
        db_session.commit()
        db_session.refresh(product)
        return product

    return _create_product


@pytest.fixture()
def create_variant(db_session: Session):
    def _create_variant(
        *,
        product: Product,
        name: str = "Standard",
        sku: str | None = None,
        price: Decimal = Decimal("499.00"),
        compare_at_price: Decimal | None = None,
        attributes: dict | None = None,
        status: str = "active",
    ) -> ProductVariant:
        variant = ProductVariant(
            product_id=product.id,
            name=name,
            sku=sku or f"SKU-{uuid.uuid4().hex[:8].upper()}",
            price=price,
            compare_at_price=compare_at_price,
            attributes=attributes or {},
            status=status,
        )
        db_session.add(variant)
        db_session.commit()
        db_session.refresh(variant)
        return variant

    return _create_variant


@pytest.fixture()
def create_customer(db_session: Session):
    def _create_customer(
        *,
        business: Business,
        first_name: str = "Jane",
        last_name: str = "Doe",
        email: str | None = None,
        phone: str | None = None,
        status: str = "active",
    ) -> Customer:
        customer = Customer(
            business_id=business.id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone=phone,
            status=status,
        )
        db_session.add(customer)
        db_session.commit()
        db_session.refresh(customer)
        return customer

    return _create_customer