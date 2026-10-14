import pytest

from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import ValidationFailed


def test_same_seed_same_rolls_and_index_matters():
    a, b = DiceRoller("s3cret", 4), DiceRoller("s3cret", 4)
    ra = [a.roll("1d20+3", "x").total for _ in range(5)]
    assert ra == [b.roll("1d20+3").total for _ in range(5)]
    assert [DiceRoller("other", 4).roll("4d100").dice] != [DiceRoller("s3cret", 4).roll("4d100").dice]
    assert len({tuple(DiceRoller("s", t).roll("4d100").dice) for t in range(5)}) > 1  # le tour change le tirage


def test_roll_fields_and_modifier():
    r = DiceRoller("s", 1).roll("2d6+3", "dégâts épée")
    assert r.roll_id == "r0" and len(r.dice) == 2 and r.total == sum(r.dice) + 3 and r.modifier == 3
    assert r.expression == "2d6+3" and r.reason == "dégâts épée" and r.mode == "normal"
    assert DiceRoller("s", 1).roll("1d8-1").total == DiceRoller("s", 1).roll("1d8").total - 1


def test_advantage_and_disadvantage():
    for t in range(30):
        adv = DiceRoller("s", t).roll("1d20+2 adv")
        dis = DiceRoller("s", t).roll("1d20+2 dis")
        assert len(adv.dice) == 2 and adv.kept == [max(adv.dice)] and adv.total == max(adv.dice) + 2 and adv.mode == "adv"
        assert dis.kept == [min(dis.dice)] and dis.mode == "dis" and dis.dice == adv.dice


@pytest.mark.parametrize("bad", ["", "d20", "1d1", "0d6", "101d6", "1d1001", "1d20 adv extra", "2d20 adv", "1d6 adv",
                                 "1d20+99999", "1d20; DROP", "1d20 +3", "١d20", "1e3", None])
def test_invalid_expressions(bad):
    with pytest.raises(ValidationFailed):
        DiceRoller("s", 1).roll(bad)


def test_seed_never_exposed_and_next_turn_resets_journal():
    r = DiceRoller("TOP-SECRET-SEED", 1)
    roll = r.roll("1d20")
    assert "TOP-SECRET-SEED" not in repr(r) and "TOP-SECRET-SEED" not in str(roll.event_data())
    r.next_turn(2)
    assert r.rolls == [] and r.roll("1d20").roll_id == "r0"


def test_distribution_is_plausible():
    r = DiceRoller("dist", 0)
    vals = [DiceRoller("dist", t).roll("1d6").total for t in range(600)]
    assert set(vals) == {1, 2, 3, 4, 5, 6} and all(60 < vals.count(v) < 150 for v in range(1, 7))
