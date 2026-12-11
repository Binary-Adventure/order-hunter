from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Order:
    source: str
    ext_id: str
    title: str
    text: str
    url: str
    budget_rub: int | None = None
    category: str | None = None
    published: datetime | None = None
