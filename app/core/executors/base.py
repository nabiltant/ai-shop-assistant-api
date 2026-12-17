from dataclasses import dataclass, field
from typing import Any


@dataclass
class TaskSpec:
    """One unit of research work: provider x task_type, for a query (discover) or a product URL."""

    task_type: str
    provider: dict  # row from public.providers
    query: str | None = None
    url: str | None = None
    product_id: str | None = None
    offer_id: str | None = None
    country: str | None = None
    currency: str = "EUR"
    session_key: str = ""
    agent_task_id: str | None = None  # row in public.agent_tasks (None for background refreshes)
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecResult:
    data: dict
    executor: str  # cache | api_anything | hermes
    tier: int | None = None
    used_proxy: bool = False
    tokens: int = 0


class Unavailable(Exception):
    """This executor can't handle the task -> try the next one in the ladder."""


class Blocked(Exception):
    """The site blocked us (CAPTCHA / anti-bot). We never try to bypass it."""
