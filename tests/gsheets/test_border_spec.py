"""Tests for the compact border spec parser used by format_sheet_range."""

import pytest

from core.utils import UserInputError
from gsheets.sheets_validation_tools import BORDER_STYLES, parse_border_spec

ALL_SIDES = ["top", "bottom", "left", "right", "innerHorizontal", "innerVertical"]


@pytest.mark.parametrize(
    "side,api_side",
    [
        ("top", "top"),
        ("bottom", "bottom"),
        ("left", "left"),
        ("right", "right"),
        ("inner_horizontal", "innerHorizontal"),
        ("inner_vertical", "innerVertical"),
    ],
)
def test_each_single_side(side, api_side):
    result = parse_border_spec(f"{side}:solid")
    assert result == {api_side: {"style": "SOLID"}}


@pytest.mark.parametrize("style,api_style", list(BORDER_STYLES.items()))
def test_each_style(style, api_style):
    assert parse_border_spec(f"top:{style}") == {"top": {"style": api_style}}


def test_outer_shorthand():
    result = parse_border_spec("outer:solid_medium")
    assert set(result) == {"top", "bottom", "left", "right"}
    assert all(v == {"style": "SOLID_MEDIUM"} for v in result.values())


def test_inner_shorthand():
    result = parse_border_spec("inner:dotted")
    assert result == {
        "innerHorizontal": {"style": "DOTTED"},
        "innerVertical": {"style": "DOTTED"},
    }


def test_all_shorthand():
    result = parse_border_spec("all:dashed")
    assert set(result) == set(ALL_SIDES)
    assert all(v["style"] == "DASHED" for v in result.values())


def test_none_shorthand_clears_every_side():
    result = parse_border_spec("none")
    assert set(result) == set(ALL_SIDES)
    assert all(v == {"style": "NONE"} for v in result.values())


def test_style_defaults_to_solid():
    assert parse_border_spec("bottom") == {"bottom": {"style": "SOLID"}}


def test_color_with_and_without_hash():
    result = parse_border_spec("top:solid:#FF0000,bottom:double:0000ff")
    assert result["top"]["colorStyle"]["rgbColor"] == {"red": 1.0, "green": 0.0, "blue": 0.0}
    assert result["bottom"]["colorStyle"]["rgbColor"] == {"red": 0.0, "green": 0.0, "blue": 1.0}
    assert result["bottom"]["style"] == "DOUBLE"


def test_combined_example_from_plan():
    result = parse_border_spec("outer:solid_medium,inner:dotted:#999999")
    for side in ("top", "bottom", "left", "right"):
        assert result[side] == {"style": "SOLID_MEDIUM"}
    for side in ("innerHorizontal", "innerVertical"):
        assert result[side]["style"] == "DOTTED"
        assert result[side]["colorStyle"]["rgbColor"]["red"] == pytest.approx(0x99 / 255)


def test_later_items_override_earlier():
    result = parse_border_spec("all:solid, top:double")
    assert result["top"] == {"style": "DOUBLE"}
    assert result["bottom"] == {"style": "SOLID"}


def test_case_and_whitespace_insensitive():
    assert parse_border_spec("  TOP : Solid_Thick ") == {"top": {"style": "SOLID_THICK"}}


def test_side_none_style():
    assert parse_border_spec("left:none") == {"left": {"style": "NONE"}}


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "   ",
        ",",
        "middle:solid",
        "top:wavy",
        "top:solid:#12",
        "top:solid:#GGGGGG",
        "top:solid:#000000:extra",
        "none:solid",
        "top:none:#000000",
    ],
)
def test_bad_input(spec):
    with pytest.raises(UserInputError):
        parse_border_spec(spec)


def test_non_string_rejected():
    with pytest.raises(UserInputError):
        parse_border_spec(None)  # type: ignore[arg-type]
