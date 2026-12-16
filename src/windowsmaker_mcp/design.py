"""Typed screen specifications, documented InTouch XML and approximate SVG previews.

XML mapping: installed XMLImportUserGuide.pdf, revision 9/19/2011 (InTouch 10.5),
pages 31-46, 49, 55-61, 105-106, 111-112. No binary .win editing.
Window type, frame, title bar, close button and size controls: guide p. 39.
User input links: pp. 73-77. Discrete fill colour: pp. 84-85. Visibility: pp. 106-107.
Discrete value display: p. 112.

InTouch 2017 Update 3 ships the same guide as "Guide to Creating InTouch Windows
Programmatically" (12/2018, 102 pages): same command-file commands and same XML
elements (compared 2026-12-06). Pages below are from that edition:
TextInfo / Font (any installed font family): pp. 23-24. ArchestrA Symbols
(<ArchestrASymbol>, SymbolReference, Dimension, Title, Flip, Rotation,
StringReplace, CustomPropertyOverride, AnimationLinks): pp. 48-51 (length/enum
bounds cross-checked against ReadefFromXML.dll). Discrete text colour: p. 66.
Disable: p. 81.
"""
from __future__ import annotations

import re
from typing import Any, Literal
import xml.etree.ElementTree as ET
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .common import HEX_COLOR_RE, check_cp1252, check_text, crlf, has_control_chars

Color = str
COLOR_PATTERN = HEX_COLOR_RE.pattern
# Largest WindowViewer area accepted for a generated window (8K).
MAX_SCREEN_WIDTH, MAX_SCREEN_HEIGHT = 7680, 4320
# InTouch expressions in animation links (link editors accept up to 1023 characters).
MAX_EXPRESSION = 1023
# Valid InTouch tag name (up to 32 chars, optional SuperTag '\') with optional .DotField.
TAG_PATTERN = r"^[A-Za-z_$#@][A-Za-z0-9_$\-#@]*(?:\\[A-Za-z0-9_$\-#@]+)*(?:\.[A-Za-z][A-Za-z0-9_]{0,31})?$"
_TAG_RE = re.compile(TAG_PATTERN)
_INTOUCH_PREFIX_RE = re.compile(r"^intouch:", re.IGNORECASE)
_NON_TAG_LITERALS = frozenset({"true", "false", "on", "off"})

# Verified against InTouch 2017 ReadefFromXML.dll (CreateXMLArchestrASymbol / FillArchestrASymbolFromXML)
# and XMLImportUserGuide.pdf (12/2018) pp. 48-51.
ARCHESTRA_FLIP_VALUES: dict[str, Literal["None", "Horizontal", "Vertical"]] = {
    "none": "None",
    "horizontal": "Horizontal",
    "vertical": "Vertical",
}
ARCHESTRA_ROTATIONS = (0, 90, 180, 270)
MAX_ARCHESTRA_CP_LEN = 1023
MAX_ARCHESTRA_STRING_REPLACE_LEN = 131
MAX_ARCHESTRA_SYMBOL_REF_LEN = 255
DEFAULT_ARCHESTRA_PREVIEW_WIDTH = 160
DEFAULT_ARCHESTRA_PREVIEW_HEIGHT = 90


def expression(value: str, what: str = "expression") -> str:
    return check_text(value, what, MAX_EXPRESSION)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FillWhen(StrictModel):
    """Discrete fill colour link: on_color while the expression is true, off_color otherwise."""
    expression: str
    on_color: Color = Field(default="#00A000", pattern=COLOR_PATTERN)
    off_color: Color = Field(default="#C00000", pattern=COLOR_PATTERN)

    @field_validator("expression")
    @classmethod
    def _expression(cls, value):
        return expression(value)


class TextColorWhen(FillWhen):
    """Discrete text colour link: on_color while the expression is true, off_color otherwise."""
    on_color: Color = Field(default="#FFFFFF", pattern=COLOR_PATTERN)
    off_color: Color = Field(default="#000000", pattern=COLOR_PATTERN)


class LineColorWhen(FillWhen):
    """Discrete line/border colour link: on_color while the expression is true, off_color otherwise."""
    on_color: Color = Field(default="#FFFFFF", pattern=COLOR_PATTERN)
    off_color: Color = Field(default="#000000", pattern=COLOR_PATTERN)


# A font family name as WindowMaker lists it (it must be installed where the window is imported).
FONT_PATTERN = r"^[A-Za-z][A-Za-z0-9 _\-]{0,30}[A-Za-z0-9_]$"


class UserInput(StrictModel):
    """Operator input into the object's tag. The input type follows the object's value_type."""
    message: str = Field(min_length=1, max_length=131)
    min: float | None = None
    max: float | None = None

    @field_validator("message")
    @classmethod
    def _message(cls, value):
        return check_text(value, "input message", 131)


class CustomPropertyOverride(StrictModel):
    """Override for an existing custom property on an ArchestrA Symbol (guide pp. 50-51)."""
    name: str = Field(min_length=1, max_length=MAX_ARCHESTRA_CP_LEN)
    value: str = Field(min_length=1, max_length=MAX_ARCHESTRA_CP_LEN)
    is_constant: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, value):
        return check_text(value, "custom property name", MAX_ARCHESTRA_CP_LEN)

    @field_validator("value")
    @classmethod
    def _value(cls, value):
        return check_text(value, "custom property override value", MAX_ARCHESTRA_CP_LEN)


class Graphic(StrictModel):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    kind: Literal["rectangle", "ellipse", "text", "button", "line", "polygon", "polyline", "archestra_symbol"]
    x: int = Field(ge=0, le=32000)
    y: int = Field(ge=0, le=32000)
    width: int | None = Field(default=None, gt=0, le=32000)
    height: int | None = Field(default=None, gt=0, le=32000)
    points: list[tuple[int, int]] | None = None
    stroke_width: int = Field(default=1, ge=1, le=20)
    text: str = Field(default="", max_length=1024)
    fill: Color = Field(default="#FFFFFF", pattern=COLOR_PATTERN)
    stroke: Color = Field(default="#64748B", pattern=COLOR_PATTERN)
    text_color: Color = Field(default="#172033", pattern=COLOR_PATTERN)
    font: str = Field(default="Arial", pattern=FONT_PATTERN)
    font_size: int = Field(default=14, ge=6, le=96)
    bold: bool = False
    align: Literal["Left", "Center", "Right"] = "Left"
    # ArchestrA Symbol fields (XMLImportUserGuide.pdf pp. 48-51; kind == "archestra_symbol" only).
    symbol_reference: str | None = Field(default=None, min_length=1, max_length=MAX_ARCHESTRA_SYMBOL_REF_LEN)
    title: str | None = Field(default=None, min_length=1, max_length=131)
    flip: Literal["None", "Horizontal", "Vertical"] | None = None
    rotation: Literal[0, 90, 180, 270] | None = None
    string_replaces: dict[str, str] | None = None
    custom_property_overrides: list[CustomPropertyOverride] | None = None
    # Read-only value display: restrict to a tag (or tag.dotfield), never arbitrary control scripts.
    tag: str | None = Field(default=None, pattern=TAG_PATTERN)
    value_type: Literal["analog", "string", "discrete"] = "analog"
    show_window: str | None = Field(default=None, min_length=1, max_length=32)
    hide_window: str | None = Field(default=None, min_length=1, max_length=32)
    on_left_up: str = Field(default="", max_length=32000)
    # Discrete expression: the object is shown only while it is true.
    visible_when: str | None = None
    fill_when: FillWhen | None = None
    line_when: LineColorWhen | None = None
    # Discrete text colour (text and buttons), e.g. white text on a selected row.
    text_color_when: TextColorWhen | None = None
    # Discrete expression: while it is true the object's touch link does not respond (WindowMaker greys a button).
    disabled_when: str | None = None
    # Static runtime tooltip (InTouch Link 483, max 130 CP1252 chars).
    tooltip: str | None = Field(default=None, max_length=130)
    # Operator writes the object's tag (text objects only).
    input: UserInput | None = None

    @field_validator("flip", mode="before")
    @classmethod
    def _normalize_flip(cls, value: Any):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("flip must be one of None, 'None', 'Horizontal', or 'Vertical'")
        canonical = ARCHESTRA_FLIP_VALUES.get(value.strip().casefold())
        if canonical is None:
            raise ValueError(
                f"Invalid flip {value!r}: ReadefFromXML.dll / XMLImportUserGuide.pdf only supports "
                "'None', 'Horizontal', or 'Vertical'"
            )
        return canonical

    @field_validator("custom_property_overrides", mode="before")
    @classmethod
    def _normalize_custom_property_overrides(cls, value: Any):
        if value is None:
            return None
        if isinstance(value, dict):
            normalized: list[dict[str, Any]] = []
            for prop_name, spec in value.items():
                if isinstance(spec, dict):
                    if "name" in spec and spec["name"] != prop_name:
                        raise ValueError(
                            f"CustomPropertyOverride dict key {prop_name!r} conflicts with name {spec['name']!r}"
                        )
                    item = {"name": prop_name, **spec}
                else:
                    item = {"name": prop_name, "value": spec, "is_constant": False}
                normalized.append(item)
            return normalized
        return value

    @model_validator(mode="before")
    @classmethod
    def _derive_vector_bounds(cls, data):
        if isinstance(data, dict) and data.get("kind") in ("line", "polygon", "polyline") and data.get("points"):
            pts = data["points"]
            if isinstance(pts, (list, tuple)) and len(pts) >= 2 and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in pts):
                try:
                    xs = [int(p[0]) for p in pts]
                    ys = [int(p[1]) for p in pts]
                except (TypeError, ValueError):
                    return data
                data = dict(data)
                data.setdefault("x", min(xs))
                data.setdefault("y", min(ys))
                data.setdefault("width", max(1, max(xs) - min(xs)))
                data.setdefault("height", max(1, max(ys) - min(ys)))
        return data

    @field_validator("tag")
    @classmethod
    def _tag_length(cls, value):
        if value is not None and len(value.split(".", 1)[0]) > 32:
            raise ValueError("Tag name must be at most 32 characters")
        return value

    @field_validator("visible_when")
    @classmethod
    def _visible(cls, value):
        return None if value is None else expression(value, "visible_when")

    @field_validator("disabled_when")
    @classmethod
    def _disabled(cls, value):
        return None if value is None else expression(value, "disabled_when")

    def is_touch(self) -> bool:
        """True if the object reacts to the operator: click script, navigation, input, button, or ArchestrA symbol."""
        return bool(
            self.on_left_up
            or self.show_window
            or self.hide_window
            or self.input
            or self.kind in ("button", "archestra_symbol")
        )

    def has_animation_links(self) -> bool:
        """True if this object emits an <AnimationLinks> element in WindowMaker XML."""
        return bool(
            self.tag
            or self.input
            or self.visible_when
            or self.fill_when
            or self.line_when
            or self.text_color_when
            or self.disabled_when
            or self.show_window
            or self.hide_window
            or self.on_left_up
        )

    @model_validator(mode="after")
    def compatible_links(self):
        is_archestra = self.kind == "archestra_symbol"
        archestra_only_fields = (
            ("symbol_reference", self.symbol_reference),
            ("title", self.title),
            ("flip", self.flip),
            ("rotation", self.rotation),
            ("string_replaces", self.string_replaces),
            ("custom_property_overrides", self.custom_property_overrides),
        )
        if is_archestra:
            if not self.symbol_reference:
                raise ValueError("archestra_symbol requires symbol_reference (Galaxy symbol name)")
            check_text(self.symbol_reference, "symbol_reference", MAX_ARCHESTRA_SYMBOL_REF_LEN)
            if self.symbol_reference.startswith("$"):
                raise ValueError(
                    f"Template symbols ({self.symbol_reference!r}) are not supported by WindowMaker XML import "
                    "(XMLImportUserGuide.pdf p. 48); specify a Graphic Toolbox or Instance symbol reference"
                )
            if self.title is not None:
                check_text(self.title, "symbol title", 131)
            if self.tooltip is not None:
                raise ValueError("tooltip is not permitted on archestra_symbol (XMLImportUserGuide.pdf p. 49)")
            if self.string_replaces is not None:
                for find_text, replace_text in self.string_replaces.items():
                    check_text(find_text, "string_replaces key", MAX_ARCHESTRA_STRING_REPLACE_LEN)
                    check_text(replace_text, "string_replaces value", MAX_ARCHESTRA_STRING_REPLACE_LEN)
                    if find_text == replace_text:
                        raise ValueError(
                            f"string_replaces find and replace text cannot be identical ({find_text!r})"
                        )
            if self.custom_property_overrides is not None:
                seen_cp: set[str] = set()
                for cp in self.custom_property_overrides:
                    key = cp.name.casefold()
                    if key in seen_cp:
                        raise ValueError(f"Duplicate custom_property_overrides entry: {cp.name!r}")
                    seen_cp.add(key)
        else:
            if self.width is None or self.height is None:
                raise ValueError(f"{self.kind} objects require both width and height")
            bad_fields = [fname for fname, val in archestra_only_fields if val is not None]
            if bad_fields:
                raise ValueError(f"{', '.join(bad_fields)} is only valid for archestra_symbol objects")

        if self.kind in ("line", "polygon", "polyline"):
            min_pts = 3 if self.kind == "polygon" else 2
            if self.kind == "line" and self.points is not None and len(self.points) != 2:
                raise ValueError("A line object requires exactly 2 points")
            if self.kind in ("polygon", "polyline"):
                if not self.points or len(self.points) < min_pts:
                    raise ValueError(f"A {self.kind} object requires at least {min_pts} points")
            if self.points is not None:
                for px, py in self.points:
                    if not (0 <= px <= 32000 and 0 <= py <= 32000):
                        raise ValueError("Vector points must be between 0 and 32000")
        elif self.points is not None:
            raise ValueError("points is only valid for line, polygon, or polyline objects")
        if self.tag and self.kind != "text":
            raise ValueError("A value display tag requires a text object")
        if self.fill_when and self.kind not in ("rectangle", "ellipse", "polygon"):
            raise ValueError("fill_when requires a rectangle, ellipse, or polygon")
        if self.line_when and self.kind not in ("rectangle", "ellipse", "line", "polygon", "polyline"):
            raise ValueError("line_when requires a rectangle, ellipse, line, polygon, or polyline")
        if self.text_color_when and self.kind not in ("text", "button"):
            raise ValueError("text_color_when requires a text or a button")
        if self.disabled_when and not self.is_touch():
            raise ValueError("disabled_when requires an object the operator can touch "
                             "(button, click script, navigation, input, or archestra_symbol)")
        if self.input:
            if self.kind != "text" or not self.tag:
                raise ValueError("input requires a text object with a tag")
            if self.on_left_up:
                raise ValueError("Use either input or a click script on one object, not both")
            ranged = self.input.min is not None or self.input.max is not None
            if self.value_type == "analog":
                if self.input.min is None or self.input.max is None or self.input.min >= self.input.max:
                    raise ValueError("Analog input needs min < max")
            elif ranged:
                raise ValueError("min/max only apply to analog input")
        if (self.show_window or self.hide_window) and self.kind not in ("button", "archestra_symbol"):
            raise ValueError("Navigation requires a button or an archestra_symbol")
        if self.kind == "text" and not self.text:
            raise ValueError("Text objects need text (use # for a value display)")
        # InTouch accepts a touch push-button action on buttons, rectangles, and ArchestrA symbols.
        if self.on_left_up and self.kind not in ("button", "rectangle", "archestra_symbol"):
            raise ValueError("A click script requires a button or a rectangle (or an archestra_symbol)")
        if self.on_left_up and (self.show_window or self.hide_window):
            raise ValueError("Use a navigation link or a click script, not both")
        if self.show_window and self.hide_window and self.show_window.casefold() == self.hide_window.casefold():
            raise ValueError("A button cannot show and hide the same window")
        for value, what in ((self.text, "text"), (self.show_window or "", "show_window"),
                            (self.hide_window or "", "hide_window"), (self.on_left_up, "on_left_up"),
                            (self.tooltip or "", "tooltip")):
            if has_control_chars(value):
                raise ValueError("XML control characters are not permitted")
            check_cp1252(value, what)
        return self

    def custom_property_tags(self) -> list[str]:
        """Extract tag references from non-constant ArchestrA CustomPropertyOverride entries."""
        if not self.custom_property_overrides:
            return []
        found: list[str] = []
        seen: set[str] = set()
        for cp in self.custom_property_overrides:
            if cp.is_constant:
                continue
            candidate = _INTOUCH_PREFIX_RE.sub("", cp.value.strip())
            if (
                candidate
                and candidate.casefold() not in _NON_TAG_LITERALS
                and _TAG_RE.fullmatch(candidate)
                and len(candidate.split(".", 1)[0]) <= 32
            ):
                key = candidate.casefold()
                if key not in seen:
                    seen.add(key)
                    found.append(candidate)
        return found

    def expressions(self) -> list[dict]:
        """Tag expressions this object evaluates at runtime (resolved by WindowMaker on import)."""
        found = []
        if self.tag:
            found.append({"object": self.id, "link": f"{self.value_type} value display", "expression": self.tag})
        if self.input:
            found.append({"object": self.id, "link": f"{self.value_type} user input", "expression": self.tag})
        if self.visible_when:
            found.append({"object": self.id, "link": "visibility", "expression": self.visible_when})
        if self.fill_when:
            found.append({"object": self.id, "link": "discrete fill colour", "expression": self.fill_when.expression})
        if self.line_when:
            found.append({"object": self.id, "link": "discrete line colour", "expression": self.line_when.expression})
        if self.text_color_when:
            found.append({"object": self.id, "link": "discrete text colour", "expression": self.text_color_when.expression})
        if self.disabled_when:
            found.append({"object": self.id, "link": "disable", "expression": self.disabled_when})
        if self.custom_property_overrides:
            for cp in self.custom_property_overrides:
                if not cp.is_constant:
                    found.append({
                        "object": self.id,
                        "link": f"custom property ({cp.name})",
                        "expression": cp.value,
                    })
        return found


class Screen(StrictModel):
    title: str = Field(min_length=1, max_length=32)
    comment: str = Field(default="Generated by windowsmaker-mcp", max_length=255)
    width: int = Field(default=1024, ge=40, le=MAX_SCREEN_WIDTH)
    height: int = Field(default=768, ge=40, le=MAX_SCREEN_HEIGHT)
    # Replace closes the windows it overlaps; Overlay and Popup open on top of them
    # (a Popup stays on top until it is closed).
    window_type: Literal["Replace", "Overlay", "Popup"] = "Replace"
    # Top-left corner of the window in WindowViewer.
    left: int = Field(default=0, ge=0, le=MAX_SCREEN_WIDTH)
    top: int = Field(default=0, ge=0, le=MAX_SCREEN_HEIGHT)
    frame_style: Literal["None", "Single", "Double"] = "None"
    title_bar: bool = False
    close_button: bool = False
    size_controls: bool = False
    background: Color = Field(default="#EDF1F5", pattern=COLOR_PATTERN)
    objects: list[Graphic] = Field(default_factory=list, max_length=2000)
    on_show: str = Field(default="", max_length=32000)
    on_hide: str = Field(default="", max_length=32000)
    while_showing: str = Field(default="", max_length=32000)
    script_frequency_ms: int = Field(default=1000, ge=1, le=360000)

    @model_validator(mode="after")
    def check_layout(self):
        if self.title != self.title.strip() or any(ord(c) < 32 for c in self.title):
            raise ValueError("Window title cannot contain control characters or edge whitespace")
        check_cp1252(self.title, "Window title")
        if has_control_chars(self.comment, ""):
            raise ValueError("Window comment cannot contain control characters")
        check_cp1252(self.comment, "Window comment")
        if self.window_type == "Replace" and (self.width < 320 or self.height < 240):
            raise ValueError("Replace windows must be at least 320x240; use Overlay or Popup for small windows")
        if self.left + self.width > MAX_SCREEN_WIDTH or self.top + self.height > MAX_SCREEN_HEIGHT:
            raise ValueError("Window position places it beyond the largest supported screen")
        if self.close_button and not self.title_bar:
            raise ValueError("A close button requires a title bar")
        if (self.title_bar or self.size_controls) and self.frame_style == "None":
            raise ValueError("A title bar or size controls require a Single or Double frame")
        for script, what in ((self.on_show, "on_show"), (self.on_hide, "on_hide"), (self.while_showing, "while_showing")):
            if has_control_chars(script):
                raise ValueError('Invalid script control character')
            check_cp1252(script, what)
        ids = set()
        xml_titles = set()
        for obj in self.objects:
            if obj.id.casefold() in ids:
                raise ValueError(f"Duplicate object id: {obj.id}")
            ids.add(obj.id.casefold())
            xml_title = obj.title or obj.id
            if xml_title.casefold() in xml_titles:
                raise ValueError(f"Duplicate XML object title: {xml_title}")
            xml_titles.add(xml_title.casefold())
            exceeds_x = (obj.x + obj.width > self.width) if obj.width is not None else (obj.x >= self.width)
            exceeds_y = (obj.y + obj.height > self.height) if obj.height is not None else (obj.y >= self.height)
            if exceeds_x or exceeds_y:
                raise ValueError(f"Object outside the screen: {obj.id}")
            if obj.hide_window and obj.hide_window.casefold() == self.title.casefold():
                # The guide drops a Hide Window link when its window does not exist yet at
                # import time, and the window being imported is not saved yet.
                raise ValueError(f"{obj.id}: a window cannot hide itself through a link; "
                                 "use the title bar close button or a click script")
        return self

    def target_windows(self) -> list[str]:
        """Other windows that this screen's buttons or symbols show or hide; they must already exist."""
        seen = {}
        for obj in self.objects:
            for name in (obj.show_window, obj.hide_window):
                if name:
                    seen.setdefault(name.casefold(), name)
        return sorted(seen.values(), key=str.casefold)

    def expressions(self) -> list[dict]:
        return [e for obj in self.objects for e in obj.expressions()]

    def required_tags(self) -> list[str]:
        """Sorted unique tag references from value displays and non-constant ArchestrA custom properties."""
        seen: dict[str, str] = {}
        for obj in self.objects:
            if obj.tag:
                seen.setdefault(obj.tag.casefold(), obj.tag)
            for tag_ref in obj.custom_property_tags():
                seen.setdefault(tag_ref.casefold(), tag_ref)
        return sorted(seen.values(), key=str.casefold)

    def archestra_symbols(self) -> list[str]:
        """Sorted unique ArchestrA SymbolReference names embedded on this screen."""
        seen: dict[str, str] = {}
        for obj in self.objects:
            if obj.kind == "archestra_symbol" and obj.symbol_reference:
                seen.setdefault(obj.symbol_reference.casefold(), obj.symbol_reference)
        return sorted(seen.values(), key=str.casefold)

    def collect_refs(self) -> dict[str, list]:
        """Collect tags, expressions, target windows, and ArchestrA symbols referenced by this screen."""
        return {
            "required_tags": self.required_tags(),
            "expressions": self.expressions(),
            "required_windows": self.target_windows(),
            "archestra_symbols": self.archestra_symbols(),
        }

    def has_dependencies(self) -> bool:
        """True if importing needs an application: tags, expressions, scripts, ArchestrA symbols, or navigation."""
        return bool(
            self.expressions()
            or self.target_windows()
            or self.archestra_symbols()
            or any(o.on_left_up for o in self.objects)
            or self.on_show
            or self.on_hide
            or self.while_showing
        )


# ---------------------------------------------------------------------------- revisions

def upsert_objects(screen: Screen, objects: list[Graphic], remove_ids: list[str] | None = None) -> Screen:
    """Replace objects by id (or append new ones) and remove others; returns a new validated screen."""
    mapping = {obj.id.casefold(): obj.model_dump() for obj in screen.objects}
    for identity in remove_ids or []:
        key = identity.casefold()
        if key not in mapping:
            raise ValueError(f'Object not found: {identity}')
        del mapping[key]
    if len({obj.id.casefold() for obj in objects}) != len(objects):
        raise ValueError('Duplicate ids in update')
    mapping.update({obj.id.casefold(): obj.model_dump() for obj in objects})
    return Screen.model_validate({**screen.model_dump(), 'objects': list(mapping.values())})


def repeat_grid(screen: Screen, prototype: Graphic, rows: int, columns: int,
                gap_x: int = 12, gap_y: int = 12) -> Screen:
    """Append rows x columns copies of prototype; ids get _<n> and {n} in text becomes the 1-based index."""
    if not 1 <= rows <= 50 or not 1 <= columns <= 50 or rows * columns > 500 or min(gap_x, gap_y) < 0:
        raise ValueError('Invalid grid dimensions or gaps')
    if prototype.width is None or prototype.height is None:
        raise ValueError('repeat_grid requires explicit width and height on prototype')
    spec = screen.model_dump()
    for row in range(rows):
        for col in range(columns):
            index = row * columns + col + 1
            obj = prototype.model_dump()
            obj.update(id=f'{prototype.id}_{index}', x=prototype.x + col * (prototype.width + gap_x),
                       y=prototype.y + row * (prototype.height + gap_y), text=prototype.text.replace('{n}', str(index)))
            if prototype.title is not None:
                obj['title'] = f'{prototype.title}_{index}'
            spec['objects'].append(obj)
    return Screen.model_validate(spec)


def with_window_scripts(screen: Screen, on_show: str = '', on_hide: str = '', while_showing: str = '',
                        frequency_ms: int = 1000) -> Screen:
    return Screen.model_validate({**screen.model_dump(), 'on_show': on_show, 'on_hide': on_hide,
                                  'while_showing': while_showing, 'script_frequency_ms': frequency_ms})


# ---------------------------------------------------------------------------- XML

def element(parent, name, value=None):
    child = ET.SubElement(parent, name)
    if value is not None:
        child.text = str(value)
    return child


def color(parent, name, value):
    node = element(parent, name)
    for index, channel in enumerate("RGB"):
        element(node, channel, int(value[1 + index * 2:3 + index * 2], 16))


def dimension(parent, x, y, width=None, height=None):
    node = element(parent, "Dimension")
    element(node, "Left", x)
    element(node, "Top", y)
    if width is not None:
        element(node, "Width", width)
    if height is not None:
        element(node, "Height", height)


def _append_animation_links(node: ET.Element, obj: Graphic) -> None:
    if not obj.has_animation_links():
        return
    links = element(node, "AnimationLinks")
    if obj.tag:
        link = element(links, f"ValueDisplay{obj.value_type.title()}")
        element(link, "Expression", obj.tag)
    if obj.input:
        kind = obj.value_type.title()
        link = element(links, f"UserInput{kind}")
        element(link, "Message", obj.input.message)
        element(link, "Expression", obj.tag)
        if obj.value_type == "analog":
            element(link, "MinAnalogValue", obj.input.min)
            element(link, "MaxAnalogValue", obj.input.max)
        elif obj.value_type == "string":
            element(link, "EchoCharacters", "true")
    if obj.fill_when:
        link = element(links, "FillColorDiscrete")
        element(link, "Expression", obj.fill_when.expression)
        color(link, "OnColor", obj.fill_when.on_color)
        color(link, "OffColor", obj.fill_when.off_color)
    if obj.line_when:
        link = element(links, "LineColorDiscrete")
        element(link, "Expression", obj.line_when.expression)
        color(link, "OnColor", obj.line_when.on_color)
        color(link, "OffColor", obj.line_when.off_color)
    if obj.text_color_when:
        link = element(links, "TextColorDiscrete")
        element(link, "Expression", obj.text_color_when.expression)
        color(link, "OnColor", obj.text_color_when.on_color)
        color(link, "OffColor", obj.text_color_when.off_color)
    if obj.visible_when:
        link = element(links, "Visibility")
        element(link, "Expression", obj.visible_when)
        element(link, "State", "On")
    if obj.disabled_when:
        link = element(links, "Disable")
        element(link, "Expression", obj.disabled_when)
        element(link, "State", "On")
    if obj.show_window:
        link = element(links, "ButtonShowWindow")
        element(link, "WindowName", obj.show_window)
    if obj.hide_window:
        link = element(links, "ButtonHideWindow")
        element(link, "WindowName", obj.hide_window)
    if obj.on_left_up:
        actions = element(links, "ButtonActionScripts")
        element(actions, "OnLeftUp", crlf(obj.on_left_up))


def window_xml(screen: Screen) -> bytes:
    root = ET.Element("InTouchWindow", Version="1")
    element(root, "Title", screen.title)
    element(root, "Comment", screen.comment)
    dimension(root, screen.left, screen.top, screen.width, screen.height)
    color(root, "BackgroundColor", screen.background)
    element(root, "WindowStyle", screen.window_type)
    element(root, "FrameStyle", screen.frame_style)
    element(root, "TitleBar", str(screen.title_bar).lower())
    element(root, "CloseButton", str(screen.close_button).lower())
    element(root, "SizeControls", str(screen.size_controls).lower())
    if screen.on_show:
        element(root, 'ScriptOnShow', crlf(screen.on_show))
    if screen.on_hide:
        element(root, 'ScriptOnHide', crlf(screen.on_hide))
    if screen.while_showing:
        script = element(root, 'ScriptWhileShowing')
        element(script, 'Text', crlf(screen.while_showing))
        element(script, 'Frequency', screen.script_frequency_ms)
    objects = element(root, "ObjectList")
    for obj in screen.objects:
        if obj.kind == "archestra_symbol":
            # Exact element schema from XMLImportUserGuide.pdf (12/2018) pp. 48-51
            # verified against ReadefFromXML.dll (CreateXMLArchestrASymbol).
            node = element(objects, "ArchestrASymbol")
            element(node, "Title", obj.title or obj.id)
            dimension(node, obj.x, obj.y, obj.width, obj.height)
            if obj.flip is not None:
                element(node, "Flip", obj.flip)
            if obj.rotation is not None:
                element(node, "Rotation", obj.rotation)
            element(node, "SymbolReference", obj.symbol_reference)
            _append_animation_links(node, obj)
            for find_text, replace_text in (obj.string_replaces or {}).items():
                sr = element(node, "StringReplace")
                element(sr, "Find", find_text)
                element(sr, "Replace", replace_text)
            for cp in obj.custom_property_overrides or ():
                cpo = element(node, "CustomPropertyOverride")
                element(cpo, "CustomPropertyName", cp.name)
                element(cpo, "OverrideValue", cp.value)
                element(cpo, "IsConstant", "true" if cp.is_constant else "false")
            continue

        node = element(objects, obj.kind.title())
        element(node, "Title", obj.id)
        dimension(node, obj.x, obj.y, obj.width, obj.height)
        if obj.kind in ("rectangle", "ellipse", "line", "polygon", "polyline"):
            if obj.kind in ("rectangle", "ellipse", "polygon"):
                color(node, "FillColor", obj.fill)
            pen = element(node, "Pen")
            color(pen, "PenColor", obj.stroke)
            element(pen, "PenWidth", obj.stroke_width)
            element(pen, "PenStyle", "Solid")
        else:
            element(node, "TextString", obj.text)
            info = element(node, "TextInfo")
            element(info, "Font", obj.font)
            element(info, "FontStyle", "Bold" if obj.bold else "Regular")
            element(info, "FontSize", obj.font_size)
            color(info, "TextColor", obj.text_color)
            element(info, "TextJustify", obj.align)
        _append_animation_links(node, obj)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


# Approximate classic window chrome for previews (not WindowMaker metrics).
FRAME_PX = {"None": 0, "Single": 1, "Double": 4}
TITLE_BAR_PX = 22
FONT = {"font-family": "Arial, sans-serif"}


def preview_svg(screen: Screen) -> str:
    border = FRAME_PX[screen.frame_style]
    bar = TITLE_BAR_PX if screen.title_bar else 0
    total_w, total_h = screen.width + 2 * border, screen.height + 2 * border + bar
    root = ET.Element("svg", xmlns="http://www.w3.org/2000/svg", width=str(total_w), height=str(total_h), viewBox=f"0 0 {total_w} {total_h}")
    if border:
        ET.SubElement(root, "rect", x=str(border / 2), y=str(border / 2), width=str(total_w - border), height=str(total_h - border), fill="#C0C0C0", stroke="#404040", **{"stroke-width": str(border)})
    if bar:
        chrome = ET.SubElement(root, "g", id="window_title_bar")
        ET.SubElement(chrome, "rect", x=str(border), y=str(border), width=str(screen.width), height=str(bar), fill="#1F3A68")
        caption = ET.SubElement(chrome, "text", x=str(border + 6), y=str(border + 15), fill="#FFFFFF", **FONT, **{"font-size": "12", "font-weight": "700"})
        caption.text = screen.title
        if screen.close_button:
            close = ET.SubElement(chrome, "text", x=str(border + screen.width - 6), y=str(border + 16), fill="#FFFFFF", **FONT, **{"font-size": "14", "text-anchor": "end"})
            close.text = "\u00d7"
    client = ET.SubElement(root, "g", id="window_client", transform=f"translate({border} {border + bar})")
    ET.SubElement(client, "rect", width=str(screen.width), height=str(screen.height), fill=screen.background)
    for obj in screen.objects:
        group = ET.SubElement(client, "g", id=obj.id)
        links = obj.expressions()
        if links:
            described = "; ".join(f"{e['link']}: {e['expression']}" for e in links)
            element(group, "title", f"{described} (preview only; no live values)")
        if obj.kind == "archestra_symbol":
            group.set("data-type", "ArchestrASymbol")
            w = obj.width if obj.width is not None else min(DEFAULT_ARCHESTRA_PREVIEW_WIDTH, max(40, screen.width - obj.x))
            h = obj.height if obj.height is not None else min(DEFAULT_ARCHESTRA_PREVIEW_HEIGHT, max(24, screen.height - obj.y))
            ET.SubElement(
                group,
                "rect",
                x=str(obj.x),
                y=str(obj.y),
                width=str(w),
                height=str(h),
                fill="#ECFDF5",
                stroke="#059669",
                **{"stroke-width": "1", "stroke-dasharray": "4,2"},
            )
            sub_label = next(
                (v for k, v in (obj.string_replaces or {}).items() if k.casefold() == "label" and v),
                None,
            )
            label_text = f"ArchestrA: {obj.symbol_reference}" + (f" ({sub_label})" if sub_label else "")
            font_size = max(9, min(14, h // 3 if h >= 18 else 9))
            lbl = ET.SubElement(
                group,
                "text",
                x=f"{obj.x + w / 2:.1f}",
                y=f"{obj.y + h / 2:.1f}",
                fill="#065F46",
                **{
                    "text-anchor": "middle",
                    "dominant-baseline": "central",
                    "font-family": "Arial, sans-serif",
                    "font-size": str(font_size),
                },
            )
            lbl.text = label_text
            continue
        if obj.kind in ("rectangle", "button"):
            ET.SubElement(group, "rect", x=str(obj.x), y=str(obj.y), width=str(obj.width), height=str(obj.height), fill=obj.fill if obj.kind == "rectangle" else "#E6E6E6", stroke=obj.stroke if obj.kind == "rectangle" else "#808080", **{"stroke-width": str(obj.stroke_width)})
        elif obj.kind == "ellipse":
            ET.SubElement(group, "ellipse", cx=str(obj.x + obj.width / 2), cy=str(obj.y + obj.height / 2), rx=str(obj.width / 2), ry=str(obj.height / 2), fill=obj.fill, stroke=obj.stroke, **{"stroke-width": str(obj.stroke_width)})
        elif obj.kind == "line":
            pts = obj.points or [(obj.x, obj.y), (obj.x + obj.width, obj.y + obj.height)]
            ET.SubElement(group, "line", x1=str(pts[0][0]), y1=str(pts[0][1]), x2=str(pts[1][0]), y2=str(pts[1][1]), stroke=obj.stroke, **{"stroke-width": str(obj.stroke_width)})
        elif obj.kind in ("polygon", "polyline"):
            pts_str = " ".join(f"{px},{py}" for px, py in (obj.points or []))
            ET.SubElement(group, obj.kind, points=pts_str, fill=obj.fill if obj.kind == "polygon" else "none", stroke=obj.stroke, **{"stroke-width": str(obj.stroke_width)})
        if obj.kind in ("text", "button"):
            anchor = {"Left": "start", "Center": "middle", "Right": "end"}[obj.align]
            x = obj.x + {"Left": 0, "Center": obj.width / 2, "Right": obj.width}[obj.align]
            text = ET.SubElement(group, "text", x=str(x), y=str(obj.y + min(obj.height * .75, obj.font_size * 1.3)), fill=obj.text_color, **{"font-family": f"{obj.font}, Arial, sans-serif", "font-size": str(obj.font_size * 96 / 72), "font-weight": "700" if obj.bold else "400", "text-anchor": anchor})
            text.text = obj.text
    return ET.tostring(root, encoding="unicode")


def pile_dashboard(title="MCP Estado Pilas", count=50) -> Screen:
    if not 1 <= count <= 50:
        raise ValueError("Pile count must be between 1 and 50")
    objects = [
        Graphic(id="header", kind="rectangle", x=0, y=0, width=1280, height=88, fill="#17263D", stroke="#17263D"),
        Graphic(id="heading", kind="text", x=28, y=18, width=750, height=42, text="Estado de pilas", font_size=24, bold=True, text_color="#FFFFFF"),
        Graphic(id="subtitle", kind="text", x=28, y=102, width=1200, height=30, text="Ejemplo sin conexión a datos de planta", font_size=12, text_color="#526177"),
    ]
    for i in range(count):
        col, row = i % 10, i // 10
        x, y = 28 + col * 123, 155 + row * 101
        objects.extend([
            Graphic(id=f"pile_{i+1}", kind="rectangle", x=x, y=y, width=115, height=89, fill="#FFFFFF", stroke="#C8D1DE"),
            Graphic(id=f"label_{i+1}", kind="text", x=x+9, y=y+9, width=97, height=23, text=f"PILA {i+1:02}", font_size=11, bold=True),
            Graphic(id=f"value_{i+1}", kind="text", x=x+9, y=y+34, width=97, height=33, text="--", font_size=20, text_color="#53657B"),
            Graphic(id=f"state_{i+1}", kind="text", x=x+9, y=y+66, width=97, height=18, text="Sin vincular", font_size=8, text_color="#53657B"),
        ])
    objects.append(Graphic(id="footer", kind="text", x=28, y=704, width=1200, height=25, text="Pantalla generada por MCP | Cada indicador puede vincularse a un tag existente", font_size=11, text_color="#526177"))
    return Screen(title=title, width=1280, height=768, objects=objects)


def popup_window(title: str, width: int = 400, height: int = 240, objects: list[Graphic] | None = None, *,
                 parent_width: int = 1280, parent_height: int = 768, resizable: bool = False) -> Screen:
    """A framed Popup with title bar and close button, centred over a parent screen."""
    if width > parent_width or height > parent_height:
        raise ValueError("The popup is larger than its parent screen")
    return Screen(title=title, width=width, height=height, window_type="Popup",
                  left=(parent_width - width) // 2, top=(parent_height - height) // 2,
                  frame_style="Single", title_bar=True, close_button=True,
                  size_controls=resizable, objects=objects or [])
