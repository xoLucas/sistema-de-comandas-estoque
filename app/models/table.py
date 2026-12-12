from datetime import datetime
from sqlalchemy import Integer, String, Boolean, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Table(Base):
    __tablename__ = "tables"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    status: Mapped[str] = mapped_column(String(20), default="vazia", nullable=False)
    is_balcao: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    balcao_number: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    orders = relationship("Order", back_populates="table")

    @property
    def label(self) -> str:
        """Return the display label, preferring the custom name when set."""
        if self.is_balcao:
            if self.name:
                return self.name
            number = self.balcao_number or 1
            return "Balcão" if number == 1 else f"Balcão {number}"
        if self.name:
            return self.name
        return f"Mesa {self.number}"
