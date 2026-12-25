import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Enum, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from payflow.models.base import Base

USER_ROLES = ("admin", "support", "customer")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email"),
        CheckConstraint("email = lower(email)", name="users_email_lowercase"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    email: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Enum(*USER_ROLES, name="user_role"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
