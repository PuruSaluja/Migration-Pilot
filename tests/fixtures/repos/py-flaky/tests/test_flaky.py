"""Flaky on purpose (P2-16): fails in the second of the baseline's runs only. The count
lives in a git-ignored file, so it starts at zero in every fresh checkout."""

from pathlib import Path

COUNTER = Path(__file__).resolve().parents[1] / ".flaky-count"


def test_fails_on_the_second_run_only() -> None:
    runs = int(COUNTER.read_text()) + 1 if COUNTER.exists() else 1
    COUNTER.write_text(str(runs))
    assert runs != 2
