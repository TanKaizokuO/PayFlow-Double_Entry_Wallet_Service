"""The load data is deterministic and cannot overdraw a wallet."""

from loadtest import seed_volume as seed


def test_plan_is_deterministic_and_valid() -> None:
    plan = list(seed.plan_transfers(7, users=5, count=500))

    assert plan == list(seed.plan_transfers(7, users=5, count=500))
    assert len({movement.id for movement in plan}) == len(plan)
    for movement in plan:
        assert movement.sender != movement.receiver
        assert {movement.sender, movement.receiver} <= set(range(1, 6))
        assert 1 <= movement.amount_minor <= seed.MAX_AMOUNT


def test_funding_covers_the_worst_case() -> None:
    assert seed.TRANSFERS * seed.MAX_AMOUNT <= seed.FUNDING
