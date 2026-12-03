from pathlib import Path
from unittest.mock import Mock

import pytest
from esbn_to_mqtt import captcha_budget
from esbn_to_mqtt.captcha import CaptchaSolveError
from esbn_to_mqtt.captcha_budget import BudgetedCaptchaSolver

SOLVE_ARGS = {"website_url": "https://example.test", "site_key": "test-key"}


def test_failed_attempt_is_reserved_across_restarts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    path = tmp_path / "attempts.json"
    provider = Mock()
    provider.solve_recaptcha_v2.side_effect = CaptchaSolveError("mock timeout")
    now = Mock(return_value=100_000)
    monkeypatch.setattr(captcha_budget.time, "time", now)

    def start_worker() -> BudgetedCaptchaSolver:
        return BudgetedCaptchaSolver(provider, path, daily_limit=4, minimum_interval=3600)

    with pytest.raises(CaptchaSolveError, match="mock timeout"):
        start_worker().solve_recaptcha_v2(**SOLVE_ARGS)

    now.return_value += 3599
    with pytest.raises(CaptchaSolveError, match="interval"):
        start_worker().solve_recaptcha_v2(**SOLVE_ARGS)
    assert provider.solve_recaptcha_v2.call_count == 1

    now.return_value += 1
    with pytest.raises(CaptchaSolveError, match="mock timeout"):
        start_worker().solve_recaptcha_v2(**SOLVE_ARGS)
    assert provider.solve_recaptcha_v2.call_count == 2


def test_budget_uses_rolling_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "attempts.json"
    provider = Mock()
    now = Mock(return_value=100_000)
    monkeypatch.setattr(captcha_budget.time, "time", now)
    solver = BudgetedCaptchaSolver(provider, path, daily_limit=2, minimum_interval=3600)
    solver.solve_recaptcha_v2(**SOLVE_ARGS)
    now.return_value += 3600
    solver.solve_recaptcha_v2(**SOLVE_ARGS)
    now.return_value = 100_000 + 86_399
    with pytest.raises(CaptchaSolveError, match="rolling 24-hour"):
        solver.solve_recaptcha_v2(**SOLVE_ARGS)
    assert provider.solve_recaptcha_v2.call_count == 2

    now.return_value += 1
    solver.solve_recaptcha_v2(**SOLVE_ARGS)
    assert provider.solve_recaptcha_v2.call_count == 3


@pytest.mark.parametrize(("daily_limit", "ledger", "error"), [
    (0, "[]", "disabled"),
    (4, "{}", "cannot safely record"),
    (4, "[true]", "cannot safely record"),
    (4, "not json", "cannot safely record"),
])
def test_unavailable_budget_never_calls_provider(
    tmp_path: Path, daily_limit: int, ledger: str, error: str,
) -> None:
    path = tmp_path / "attempts.json"
    path.write_text(ledger, encoding="utf-8")
    provider = Mock()
    solver = BudgetedCaptchaSolver(provider, path, daily_limit=daily_limit, minimum_interval=3600)
    with pytest.raises(CaptchaSolveError, match=error):
        solver.solve_recaptcha_v2(**SOLVE_ARGS)
    provider.solve_recaptcha_v2.assert_not_called()
