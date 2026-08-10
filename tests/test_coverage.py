from relay_planner.coverage import coverage_grade


def test_user_defined_margin_colour_boundaries() -> None:
    assert coverage_grade(6.0) == "very_good"
    assert coverage_grade(5.999) == "good"
    assert coverage_grade(3.0) == "good"
    assert coverage_grade(2.999) == "caution"
    assert coverage_grade(0.001) == "caution"
    assert coverage_grade(0.0) == "disconnected"
    assert coverage_grade(-0.001) == "disconnected"
