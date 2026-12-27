from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Order:
    source: str
    ext_id: str
    title: str
    text: str
    url: str
    budget: int | None = None
    currency: str = "RUB"
    category: str | None = None
    published: datetime | None = None
