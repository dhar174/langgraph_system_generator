"""Decide whether to publish the rendered repository diagram."""

from __future__ import annotations

import argparse
from decimal import Decimal, DecimalException
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

SVG = "{http://www.w3.org/2000/svg}"
GEOMETRY_ATTRIBUTES = {SVG + "g": "transform", SVG + "circle": "r", SVG + "path": "d"}
COORDINATE_TOLERANCE = Decimal("1e-9")
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
NUMBER_TOKEN = re.compile(f"({NUMBER})")
TRANSLATION = re.compile(rf"translate\(\s*{NUMBER}(?:\s*,\s*|\s+){NUMBER}\s*\)")


def _same_geometry(attribute: str, before: str, after: str) -> bool:
    if attribute == "transform" and not (
        TRANSLATION.fullmatch(before) and TRANSLATION.fullmatch(after)
    ):
        return False

    old_parts = NUMBER_TOKEN.split(before)
    new_parts = NUMBER_TOKEN.split(after)
    # Keep path commands, separators and units exact. Only numeric values can drift.
    if len(old_parts) < 3 or old_parts[::2] != new_parts[::2]:
        return False
    try:
        return all(
            abs(Decimal(old) - Decimal(new)) <= COORDINATE_TOLERANCE
            for old, new in zip(old_parts[1::2], new_parts[1::2])
        )
    except DecimalException:
        return False


def _same_element(before: ET.Element, after: ET.Element) -> bool:
    if (
        before.tag != after.tag
        or before.text != after.text
        or before.tail != after.tail
        or before.attrib.keys() != after.attrib.keys()
        or len(before) != len(after)
    ):
        return False

    geometry = GEOMETRY_ATTRIBUTES.get(before.tag)
    return all(
        value == after.attrib[key]
        or (key == geometry and _same_geometry(key, value, after.attrib[key]))
        for key, value in before.attrib.items()
    ) and all(_same_element(old, new) for old, new in zip(before, after))


def equivalent_svg(before: bytes, after: bytes) -> bool:
    """Compare SVG structure and tolerate roundoff only in emitted geometry."""
    if before == after:
        return True

    try:
        roots = [
            ET.fromstring(
                content,
                parser=ET.XMLParser(
                    target=ET.TreeBuilder(insert_comments=True, insert_pis=True)
                ),
            )
            for content in (before, after)
        ]
    except ET.ParseError:
        # If comparison is impossible, preserve the byte-level change.
        return False
    return _same_element(*roots)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rendered", type=Path, help="New SVG. Read the baseline from stdin.")
    args = parser.parse_args()
    unchanged = equivalent_svg(sys.stdin.buffer.read(), args.rendered.read_bytes())
    print("changed=false" if unchanged else "changed=true")


if __name__ == "__main__":
    main()
