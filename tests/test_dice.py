import pytest

from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import ValidationFailed


def test_same_seed_same_rolls_and_index_matters():
    a, b = DiceRoller("s3cret", 4), DiceRoller("s3cret", 4)
    ra = [a.roll("1d20+3", f"x{i}").total for i in range(5)]
    assert ra == [b.roll("1d20+3", f"x{i}").total for i in range(5)]
    assert [DiceRoller("other", 4).roll("4d100", "r").dice] != [DiceRoller("s3cret", 4).roll("4d100", "r").dice]
    assert len({tuple(DiceRoller("s", t).roll("4d100", "r").dice) for t in range(5)}) > 1  # le tour change le tirage


def test_roll_fields_and_modifier():
    r = DiceRoller("s", 1).roll("2d6+3", "dégâts épée")
    assert r.roll_id == "r0" and len(r.dice) == 2 and r.total == sum(r.dice) + 3 and r.modifier == 3
    assert r.expression == "2d6+3" and r.reason == "dégâts épée" and r.mode == "normal"
    assert DiceRoller("s", 1).roll("1d8-1", "r").total == DiceRoller("s", 1).roll("1d8", "r").total - 1


def test_advantage_and_disadvantage():
    for t in range(30):
        adv = DiceRoller("s", t).roll("1d20+2 adv", "r")
        dis = DiceRoller("s", t).roll("1d20+2 dis", "r")
        assert len(adv.dice) == 2 and adv.kept == [max(adv.dice)] and adv.total == max(adv.dice) + 2 and adv.mode == "adv"
        assert dis.kept == [min(dis.dice)] and dis.mode == "dis" and dis.dice == adv.dice


@pytest.mark.parametrize("bad", ["", "d20", "1d1", "0d6", "101d6", "1d1001", "1d20 adv extra", "2d20 adv", "1d6 adv",
                                 "1d20+99999", "1d20; DROP", "1d20 +3", "١d20", "1e3", None])
def test_invalid_expressions(bad):
    with pytest.raises(ValidationFailed):
        DiceRoller("s", 1).roll(bad, "r")


def test_seed_never_exposed_and_next_turn_resets_journal():
    r = DiceRoller("TOP-SECRET-SEED", 1)
    roll = r.roll("1d20", "r")
    assert "TOP-SECRET-SEED" not in repr(r) and "TOP-SECRET-SEED" not in str(roll.event_data())
    r.next_turn(2)
    assert r.rolls == [] and r.roll("1d20", "r").roll_id == "r0"


def test_distribution_is_plausible():
    r = DiceRoller("dist", 0)
    vals = [DiceRoller("dist", t).roll("1d6", "r").total for t in range(600)]
    assert set(vals) == {1, 2, 3, 4, 5, 6} and all(60 < vals.count(v) < 150 for v in range(1, 7))


def test_reason_required_unique_and_roll_cap():
    from rpg_gm_agents.dice import MAX_ROLLS_PER_TURN
    r = DiceRoller("s", 1)
    with pytest.raises(ValidationFailed):
        r.roll("1d20")  # raison obligatoire
    with pytest.raises(ValidationFailed):
        r.roll("1d20", "   ")
    r.roll("1d20", "attack")
    with pytest.raises(ValidationFailed) as e:
        r.roll("1d20", "attack")  # pas de relance « pour choisir le meilleur »
    assert e.value.reason == "duplicate_roll_reason"
    for i in range(MAX_ROLLS_PER_TURN - 1):
        r.roll("1d20", f"save {i}")
    with pytest.raises(ValidationFailed) as e:
        r.roll("1d20", "one more")
    assert e.value.reason == "too_many_rolls"


def test_natural_and_crit_flags():
    seen = set()
    for t in range(400):
        x = DiceRoller("crit", t).roll("1d20+5", "a")
        assert x.natural == x.kept[0] and x.total == x.natural + 5
        assert x.crit == {20: "crit", 1: "fumble"}.get(x.natural)
        seen.add(x.crit)
    assert seen == {None, "crit", "fumble"}
    assert DiceRoller("s", 1).roll("2d6", "a").natural is None
