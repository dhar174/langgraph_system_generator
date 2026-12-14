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
ARC_ARGUMENTS = re.compile(r"[Aa]([^AaCcHhLlMmQqSsTtVvZz]*)")
ARC_SEPARATOR = re.compile(r"[\s,]+")


class _SvgTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__(insert_comments=True, insert_pis=True)
        self.depth = 0
        self.document_nodes: list[tuple[str, ...]] = []

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        if self.depth == 0:
            self.document_nodes.append(("root",))
        self.depth += 1
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        self.depth -= 1
        return super().end(tag)

    def comment(self, text: str) -> ET.Element:
        if self.depth == 0:
            self.document_nodes.append(("comment", text))
        return super().comment(text)

    def pi(self, target: str, text: str | None = None) -> ET.Element:
        if self.depth == 0:
            self.document_nodes.append(("pi", target, text or ""))
        return super().pi(target, text)


def _has_separated_arc_arguments(path: str) -> bool:
    for arguments in ARC_ARGUMENTS.findall(path):
        tokens = ARC_SEPARATOR.split(arguments.strip())
        if (
            len(tokens) % 7
            or any(not NUMBER_TOKEN.fullmatch(token) for token in tokens)
            or any(flag not in {"0", "1"} for flag in tokens[3::7] + tokens[4::7])
        ):
            return False
    return True


def _same_geometry(attribute: str, before: str, after: str) -> bool:
    if attribute == "transform" and not (
        TRANSLATION.fullmatch(before) and TRANSLATION.fullmatch(after)
    ):
        return False

    # Arc flags can be packed with each other or with the next coordinate.
    if attribute == "d" and not (
        _has_separated_arc_arguments(before) and _has_separated_arc_arguments(after)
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

    old_builder, new_builder = _SvgTreeBuilder(), _SvgTreeBuilder()
    try:
        old_root = ET.fromstring(before, parser=ET.XMLParser(target=old_builder))
        new_root = ET.fromstring(after, parser=ET.XMLParser(target=new_builder))
    except ET.ParseError:
        # If comparison is impossible, preserve the byte-level change.
        return False

    return old_builder.document_nodes == new_builder.document_nodes and _same_element(
        old_root, new_root
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rendered", type=Path, help="New SVG. Read the baseline from stdin.")
    args = parser.parse_args()
    unchanged = equivalent_svg(sys.stdin.buffer.read(), args.rendered.read_bytes())
    print("changed=false" if unchanged else "changed=true")


if __name__ == "__main__":
    main()
