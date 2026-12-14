"""Tests for suppressing diagram publication when only coordinates drift."""

import pytest

from scripts.compare_diagram_svg import equivalent_svg

BASE = b"""<svg xmlns="http://www.w3.org/2000/svg" width="1000">
<g transform="translate(401.9235242228887, 620.1730014296144)">
<circle r="63.85414407441988" fill="white"/>
<path id="CircleText--1" d="M 0 68.85414407441988 A 68.85414407441988 68.85414407441988 0 0 1 0 -68.85414407441988"/>
<text>api</text>
</g>
</svg>"""


def test_suppresses_observed_geometry_drift() -> None:
    regenerated = (
        BASE.replace(b"401.9235242228887, 620.1730014296144", b"401.9235242228893, 620.1730014296146")
        .replace(b"63.85414407441988", b"63.85414407441989")
        .replace(b"68.85414407441988", b"68.85414407441989")
    )
    assert regenerated != BASE
    assert equivalent_svg(BASE, regenerated)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"401.9235242228887", b"401.9235252228887"),
        (b'circle r="63.85414407441988"', b'circle r="64"'),
        (b"M 0 68.85414407441988", b"M 0 69"),
        (b" 0 0 1 0 ", b" 0 1 1 0 "),
        (b'width="1000"', b'width="1001"'),
        (b'fill="white"', b'fill="black"'),
        (b"id=\"CircleText--1\"", b"id=\"CircleText--2\""),
        (b"<text>api</text>", b"<text>notebook</text>"),
        (b"<text>api</text>", b"<text>api</text><text>notebook</text>"),
        (b"</g>", b"<!--annotation--></g>"),
    ],
)
def test_preserves_substantive_diagram_changes(before: bytes, after: bytes) -> None:
    assert before in BASE
    assert not equivalent_svg(BASE, BASE.replace(before, after, 1))


def test_preserves_document_stylesheet_changes() -> None:
    before = b'<?xml-stylesheet type="text/css" href="light.css"?>' + BASE
    after = before.replace(b"light.css", b"dark.css")
    assert not equivalent_svg(before, after)


def test_preserves_compact_arc_flag_changes() -> None:
    # The arc selects different flags and an x endpoint of .5 vs 1.5.
    before = BASE.replace(b"0 0 1 0 -68.85414407441988", b"0 01.5 -68.85414407441988")
    after = before.replace(b"01.5", b"001.5")
    assert before != after
    assert not equivalent_svg(before, after)
