import pytest

from scripts.rotation import pick_index, slot_number_from_publish_at

SLOTS = "18:00,23:30"


@pytest.mark.parametrize("n", range(2, 9))
@pytest.mark.parametrize("salt", ["thumb", "ending"])
def test_rounds_are_complete_and_never_repeat(n, salt):
    for first in (0, n * 1000, 1_479_834 // n * n):  # also where real slot numbers are
        picks = [pick_index(n, first + i, salt) for i in range(200)]
        assert all(a != b for a, b in zip(picks, picks[1:]))
        for start in range(0, 200 - n, n):
            assert sorted(picks[start : start + n]) == list(range(n))


def test_single_item_and_salt():
    assert {pick_index(1, slot, "thumb") for slot in range(20)} == {0}
    with pytest.raises(ValueError):
        pick_index(0, 1, "thumb")
    assert [pick_index(5, i, "a") for i in range(40)] != [pick_index(5, i, "b") for i in range(40)]


def test_slots_are_consecutive_across_midnight():
    times = [
        "2026-12-31T12:30:00Z", "2026-12-31T18:00:00Z",  # 18:00 and 23:30 IST
        "2027-01-01T12:30:00Z", "2027-01-01T18:00:00Z", "2027-01-02T12:30:00Z",
    ]
    numbers = [slot_number_from_publish_at(t, SLOTS) for t in times]
    assert numbers == list(range(numbers[0], numbers[0] + 5))


@pytest.mark.parametrize("publish_at, same_as", [
    ("2027-01-01T12:45:00Z", "2027-01-01T12:30:00Z"),  # within 20 minutes
    ("2027-01-01T10:00:00Z", "2027-01-01T12:30:00Z"),  # nearest
    ("2027-01-01T18:40:00Z", "2027-01-01T18:00:00Z"),  # 00:10 IST belongs to the day before
    ("2027-01-01T18:00:00+05:30", "2027-01-01T12:30:00Z"),
])
def test_nearest_slot(publish_at, same_as):
    assert slot_number_from_publish_at(publish_at, SLOTS) == slot_number_from_publish_at(same_as, SLOTS)


@pytest.mark.parametrize("publish_at, slots", [
    ("", SLOTS), (None, SLOTS), ("soon", SLOTS), ("2027-01-01T12:30:00Z", ""),
    ("2027-01-01T12:30:00Z", None), ("2027-01-01T12:30:00Z", "late"),
])
def test_no_match_returns_none(publish_at, slots):
    assert slot_number_from_publish_at(publish_at, slots) is None
