import pytest

from dadi_cart.precheck import forced_clarification


@pytest.mark.parametrize(
    "transcript",
    [
        "Haan theek, nahi rehne do",
        "Chaar nahi yaar, do",
        "Do packet, mera matlab ek packet",
        "Actually teen chahiye",
    ],
)
def test_precheck_forces_corrections_to_clarify(transcript: str) -> None:
    result = forced_clarification(transcript)
    assert result is not None
    assert result.needs_clarification is True


def test_precheck_leaves_plain_exclusion_for_semantic_parser() -> None:
    assert forced_clarification("Namak mat bhejna") is None
