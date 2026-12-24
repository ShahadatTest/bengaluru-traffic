"""Static checks on viewer/index.html that do not need a browser."""

from pathlib import Path

HTML = (Path(__file__).parents[1] / "viewer" / "index.html").read_text(encoding="utf-8")


def test_title_and_label_say_it_is_a_simulation():
    assert "<title>ORR Traffic 3D simulation</title>" in HTML
    assert 'id="sim-note"' in HTML
    assert "Simulation with synthetic demand, not live traffic" in HTML


def test_phone_layout_does_not_hide_the_simulation_label():
    phone = HTML.split("@media (max-width: 760px)", 1)[1]
    hidden = [line for line in phone.splitlines() if "display: none" in line]
    assert hidden and all("sim-note" not in line for line in hidden)
