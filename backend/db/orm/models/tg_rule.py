from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, Text, func
from sqlalchemy.sql.expression import true

from db.orm.base import Base


class TgNotificationRule(Base):
    __tablename__ = "tg_notification_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tg_id = Column(BigInteger, index=True, nullable=False)
    queue_id = Column(Integer, nullable=False)
    event = Column(Text, nullable=False)  # "off" | "on"
    lead_minutes = Column(Integer, nullable=False)  # 0..1440
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
