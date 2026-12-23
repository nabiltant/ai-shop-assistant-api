import os

# Tests never read the developer's real .env
os.environ["APP_ENV_FILE"] = ""

import httpx  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _static_fx(monkeypatch):
    """Tests never hit the network for exchange rates: every fetch fails -> the static table."""
    from app.core import fx

    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    monkeypatch.setattr(fx, "_transport", httpx.MockTransport(boom))
    fx.reset()
    yield
    fx.reset()


@pytest.fixture(autouse=True)
def _fresh_markets():
    """Market caches / 'table missing' flags / onboarding dedupe are process state: every test starts clean."""
    from app.agent import hermes_budget, onboard
    from app.core import markets, page_cards

    markets.reset()
    onboard.reset()
    hermes_budget.reset()
    page_cards.reset()
    yield
    markets.reset()
    onboard.reset()
    hermes_budget.reset()
