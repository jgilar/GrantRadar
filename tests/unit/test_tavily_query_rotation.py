"""Tests de la selección de queries Tavily con cap diario + rotación."""

from grant_radar.crawler.tavily import select_queries_for_run

QUERIES = [f"q{i}" for i in range(10)]


def test_no_cap_returns_all() -> None:
    assert select_queries_for_run(QUERIES, None, day_index=5) == QUERIES


def test_cap_above_len_returns_all() -> None:
    assert select_queries_for_run(QUERIES, 20, day_index=5) == QUERIES


def test_cap_applied() -> None:
    result = select_queries_for_run(QUERIES, 4, day_index=0)
    assert result == ["q0", "q1", "q2", "q3"]


def test_rotation_shifts_window_by_day() -> None:
    day0 = select_queries_for_run(QUERIES, 4, day_index=0)
    day1 = select_queries_for_run(QUERIES, 4, day_index=1)
    assert day1 == ["q1", "q2", "q3", "q4"]
    assert day0 != day1


def test_rotation_covers_all_queries_over_cycle() -> None:
    seen: set[str] = set()
    for day in range(len(QUERIES)):
        seen.update(select_queries_for_run(QUERIES, 4, day_index=day))
    assert seen == set(QUERIES)


def test_rotation_wraps_around() -> None:
    result = select_queries_for_run(QUERIES, 4, day_index=8)
    assert result == ["q8", "q9", "q0", "q1"]
