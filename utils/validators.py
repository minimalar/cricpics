"""Input parsing and schema validation utilities for player records and commands."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any

from config import (
    BATTING_POSITIONS,
    BOWLING_ARMS,
    BOWLING_STYLE_KEYS,
    SUPPORTED_FORMATS,
)

NumericRating = int | float


class ValidationError(ValueError):
    """Raised when player data or command caption fails validation."""


_COMMAND_PREFIX_RE = re.compile(r"^/addplayer(?:@\w+)?(?:\s+|$)", re.IGNORECASE)
_EDIT_PREFIX_RE = re.compile(r"^/editplayer(?:@\w+)?(?:\s+|$)", re.IGNORECASE)
_BATTING_KEY_RE = re.compile(
    r"^(?:no\.?\s*|pos(?:ition)?\.?\s*)?(\d+)$", re.IGNORECASE
)
_INLINE_BATTING_RE = re.compile(
    r"^(?:batting|pos(?:ition)?\.?|no\.?)\s*(\d+)$", re.IGNORECASE
)
_INLINE_BOWLING_RE = re.compile(r"^bowling\s+(.+)$", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_TOP_LEVEL_ALIASES: dict[str, str] = {
    "name": "name",
    "player": "name",
    "player name": "name",
    "format": "format",
    "cricket format": "format",
    "home ground": "home_ground",
    "homeground": "home_ground",
    "ground": "home_ground",
    "stadium": "home_ground",
    "bowling arm": "bowling_arm",
    "arm": "bowling_arm",
    "wicketkeeping": "wicketkeeping",
    "wicket-keeping": "wicketkeeping",
    "wicket keeping": "wicketkeeping",
    "wicketkeeper": "wicketkeeping",
    "wicket keeper": "wicketkeeping",
    "fielding": "fielding",
}

_SECTION_HEADERS: dict[str, str] = {
    "batting": "batting",
    "batting positions": "batting",
    "batting ratings": "batting",
    "bowling": "bowling",
    "bowling styles": "bowling",
    "bowling ratings": "bowling",
}

_BOWLING_STYLE_ALIASES: dict[str, str] = {
    "fast": "fast",
    "fast-medium": "fast-medium",
    "fast medium": "fast-medium",
    "medium": "medium",
    "medium-fast": "medium-fast",
    "medium fast": "medium-fast",
    "off-spin": "off-spin",
    "off spin": "off-spin",
    "leg-spin": "leg-spin",
    "leg spin": "leg-spin",
    "left-arm orthodox": "left-arm orthodox",
    "left arm orthodox": "left-arm orthodox",
    "orthodox": "left-arm orthodox",
    "chinaman": "chinaman",
    "left-arm chinaman": "chinaman",
    "left arm chinaman": "chinaman",
    "left-arm wrist spin": "chinaman",
    "left arm wrist spin": "chinaman",
    "left-arm wrist spin (chinaman)": "chinaman",
    "wrist spin": "chinaman",
}

_ARM_ALIASES: dict[str, str] = {
    "right-arm": "right-arm",
    "right arm": "right-arm",
    "right": "right-arm",
    "left-arm": "left-arm",
    "left arm": "left-arm",
    "left": "left-arm",
}


@dataclass(frozen=True)
class ParsedPlayerInput:
    """Validated player payload parsed from an admin `/addplayer` caption."""

    name: str
    format: str
    home_ground: str
    batting_positions: dict[str, NumericRating]
    bowling_arm: str
    bowling_styles: dict[str, NumericRating]
    wicketkeeping: NumericRating
    fielding: NumericRating

    def to_record(self, image_url: str) -> dict[str, Any]:
        """Convert parsed input and uploaded image URL to the canonical JSON record."""
        return {
            "name": self.name,
            "image": image_url,
            "home_ground": self.home_ground,
            "batting_positions": dict(self.batting_positions),
            "bowling": {
                "arm": self.bowling_arm,
                "styles": dict(self.bowling_styles),
            },
            "wicketkeeping": self.wicketkeeping,
            "fielding": self.fielding,
        }


@dataclass(frozen=True)
class ParsedPlayerPatch:
    """Validated partial update payload parsed from an admin `/editplayer` message."""

    name: str
    format: str
    new_name: str | None = None
    home_ground: str | None = None
    batting_positions: dict[str, NumericRating] = field(default_factory=dict)
    bowling_arm: str | None = None
    bowling_styles: dict[str, NumericRating] = field(default_factory=dict)
    wicketkeeping: NumericRating | None = None
    fielding: NumericRating | None = None

    @property
    def has_stat_changes(self) -> bool:
        return bool(
            self.new_name is not None
            or self.home_ground is not None
            or self.batting_positions
            or self.bowling_arm is not None
            or self.bowling_styles
            or self.wicketkeeping is not None
            or self.fielding is not None
        )

    def apply_to(
        self,
        existing: dict[str, Any],
        *,
        new_image_url: str | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Merge partial edits and optional new image URL onto an existing player record."""
        merged = copy.deepcopy(existing)
        changes: list[str] = []

        if self.new_name is not None:
            merged["name"] = self.new_name
            changes.append(f"Name -> {self.new_name}")

        if self.home_ground is not None:
            merged["home_ground"] = self.home_ground
            changes.append(f"Home Ground -> {self.home_ground}")

        if new_image_url is not None:
            merged["image"] = new_image_url
            changes.append("Image updated")

        if self.batting_positions:
            batting_map = dict(merged.get("batting_positions", {}))
            for pos, val in self.batting_positions.items():
                batting_map[pos] = val
            merged["batting_positions"] = {
                p: batting_map[p] for p in BATTING_POSITIONS
            }
            pos_summary = ", ".join(
                f"Pos {p}={self.batting_positions[p]}"
                for p in sorted(self.batting_positions, key=int)
            )
            changes.append(f"Batting ({pos_summary})")

        bowling_map = dict(merged.get("bowling", {}))
        styles_map = dict(bowling_map.get("styles", {}))
        if self.bowling_arm is not None:
            bowling_map["arm"] = self.bowling_arm
            changes.append(f"Bowling Arm -> {self.bowling_arm}")
        if self.bowling_styles:
            for style_key, val in self.bowling_styles.items():
                styles_map[style_key] = val
            bowling_map["styles"] = {
                s: styles_map[s] for s in BOWLING_STYLE_KEYS
            }
            style_summary = ", ".join(
                f"{k}={v}" for k, v in self.bowling_styles.items()
            )
            changes.append(f"Bowling ({style_summary})")
        else:
            bowling_map["styles"] = styles_map
        merged["bowling"] = bowling_map

        if self.wicketkeeping is not None:
            merged["wicketkeeping"] = self.wicketkeeping
            changes.append(f"Wicketkeeping={self.wicketkeeping}")

        if self.fielding is not None:
            merged["fielding"] = self.fielding
            changes.append(f"Fielding={self.fielding}")

        return validate_player_record(merged), changes


def normalize_name(name: str) -> str:
    """Collapse surrounding and repeated internal whitespace in a player name."""
    return " ".join(name.strip().split())


def canonical_name_key(name: str) -> str:
    """Return case-insensitive normalized key for player name comparison."""
    return normalize_name(name).casefold()


def normalize_format(fmt: str) -> str:
    """Validate and normalize a cricket format name (`odi`, `test`, `t20`, `ipl`)."""
    cleaned = fmt.strip().casefold()
    if cleaned not in SUPPORTED_FORMATS:
        valid = ", ".join(f.upper() for f in SUPPORTED_FORMATS)
        raise ValidationError(f"Invalid format '{fmt.strip()}'. Expected one of: {valid}.")
    return cleaned


def validate_player_name(raw_name: str) -> str:
    """Validate and normalize a player's display name."""
    if not isinstance(raw_name, str):
        raise ValidationError("Player name must be a string.")
    if _CONTROL_CHARS_RE.search(raw_name):
        raise ValidationError("Player name contains invalid control characters.")
    cleaned = normalize_name(raw_name)
    if len(cleaned) < 2 or len(cleaned) > 80:
        raise ValidationError("Player name must be between 2 and 80 characters.")
    if not any(ch.isalpha() for ch in cleaned):
        raise ValidationError("Player name must contain alphabetic characters.")
    return cleaned


def validate_home_ground(raw_ground: str) -> str:
    """Validate and normalize a player's home ground/stadium name."""
    if not isinstance(raw_ground, str):
        raise ValidationError("Home Ground must be text.")
    if _CONTROL_CHARS_RE.search(raw_ground):
        raise ValidationError("Home Ground contains invalid control characters.")
    cleaned = normalize_name(raw_ground)
    if len(cleaned) < 2 or len(cleaned) > 64:
        raise ValidationError("Home Ground must be between 2 and 64 characters.")
    if not any(ch.isalpha() for ch in cleaned):
        raise ValidationError("Home Ground must contain alphabetic characters.")
    return cleaned


def validate_bowling_arm(raw_arm: str) -> str:
    """Validate and normalize bowling arm to `'right-arm'` or `'left-arm'`."""
    if not isinstance(raw_arm, str):
        raise ValidationError("Bowling arm must be a string.")
    normalized_key = " ".join(raw_arm.strip().casefold().split())
    arm = _ARM_ALIASES.get(normalized_key)
    if arm is None or arm not in BOWLING_ARMS:
        raise ValidationError(
            f"Invalid Bowling Arm '{raw_arm.strip()}'. Must be 'Right-arm' or 'Left-arm'."
        )
    return arm


def validate_rating(value: Any, field_name: str) -> NumericRating:
    """Validate that a rating is numeric in [0, 100], rejecting booleans and NaN/Inf."""
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} must be a number between 0 and 100, not boolean.")
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValidationError(f"{field_name} cannot be empty.")
        try:
            num = float(stripped)
        except ValueError as exc:
            raise ValidationError(
                f"{field_name} must be a numeric value between 0 and 100 (got '{stripped}')."
            ) from exc
    else:
        raise ValidationError(f"{field_name} must be a numeric value between 0 and 100.")

    if not math.isfinite(num):
        raise ValidationError(f"{field_name} must be a finite number between 0 and 100.")
    if num < 0 or num > 100:
        raise ValidationError(f"{field_name} must be between 0 and 100 (got {value}).")

    if num.is_integer():
        return int(num)
    return round(num, 2)


def _normalize_key(raw_key: str) -> str:
    return " ".join(raw_key.strip().casefold().split())


def parse_addplayer_caption(caption: str) -> ParsedPlayerInput:
    """Parse and strictly validate a structured `/addplayer` Telegram photo caption."""
    if not caption or not caption.strip():
        raise ValidationError("Caption is empty. Please provide player details in the caption.")

    body = _COMMAND_PREFIX_RE.sub("", caption.strip(), count=1).strip()
    if not body:
        raise ValidationError(
            "No player fields found after /addplayer. Please include the full player template."
        )

    errors: list[str] = []
    top_fields: dict[str, str] = {}
    batting: dict[str, NumericRating] = {}
    bowling: dict[str, NumericRating] = {}
    section: str | None = None

    for line_no, raw_line in enumerate(body.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if ":" not in line:
            errors.append(f"Line {line_no}: expected 'Key: Value' format (got '{line}').")
            continue

        raw_key, raw_val = line.split(":", 1)
        key = _normalize_key(raw_key)
        val = raw_val.strip()

        if key in _SECTION_HEADERS and val == "":
            section = _SECTION_HEADERS[key]
            continue

        if key in _TOP_LEVEL_ALIASES:
            canonical_field = _TOP_LEVEL_ALIASES[key]
            section = None
            if canonical_field in top_fields:
                errors.append(f"Line {line_no}: duplicate field '{raw_key.strip()}'.")
            else:
                top_fields[canonical_field] = val
            continue

        if section == "batting":
            match = _BATTING_KEY_RE.match(key)
            if not match:
                errors.append(
                    f"Line {line_no}: invalid batting position '{raw_key.strip()}'. Expected 1 to 8."
                )
                continue
            pos = match.group(1)
            if pos not in BATTING_POSITIONS:
                errors.append(
                    f"Line {line_no}: unsupported batting position '{pos}'. Only positions 1 to 8 are supported."
                )
                continue
            if pos in batting:
                errors.append(f"Line {line_no}: duplicate batting position '{pos}'.")
                continue
            try:
                batting[pos] = validate_rating(val, f"Batting position {pos}")
            except ValidationError as exc:
                errors.append(str(exc))
            continue

        if section == "bowling":
            style_key = _BOWLING_STYLE_ALIASES.get(key)
            if style_key is None:
                errors.append(
                    f"Line {line_no}: unrecognized bowling style '{raw_key.strip()}'."
                )
                continue
            if style_key in bowling:
                errors.append(f"Line {line_no}: duplicate bowling style '{raw_key.strip()}'.")
                continue
            try:
                bowling[style_key] = validate_rating(val, f"Bowling ({style_key})")
            except ValidationError as exc:
                errors.append(str(exc))
            continue

        # Support top-level style or batting key only when unambiguous, otherwise flag clearly.
        errors.append(
            f"Line {line_no}: unrecognized field '{raw_key.strip()}' outside Batting/Bowling section."
        )

    # Validate required top-level fields
    validated_name = ""
    if "name" not in top_fields or not top_fields["name"]:
        errors.append("Missing required field: Name.")
    else:
        try:
            validated_name = validate_player_name(top_fields["name"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_format = ""
    if "format" not in top_fields or not top_fields["format"]:
        errors.append("Missing required field: Format (ODI, TEST, T20, or IPL).")
    else:
        try:
            validated_format = normalize_format(top_fields["format"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_ground = ""
    if "home_ground" not in top_fields or not top_fields["home_ground"]:
        errors.append("Missing required field: Home Ground.")
    else:
        try:
            validated_ground = validate_home_ground(top_fields["home_ground"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_arm = ""
    if "bowling_arm" not in top_fields or not top_fields["bowling_arm"]:
        errors.append("Missing required field: Bowling Arm (Right-arm or Left-arm).")
    else:
        try:
            validated_arm = validate_bowling_arm(top_fields["bowling_arm"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_wk: NumericRating = 0
    if "wicketkeeping" not in top_fields:
        errors.append("Missing required field: Wicketkeeping.")
    else:
        try:
            validated_wk = validate_rating(top_fields["wicketkeeping"], "Wicketkeeping")
        except ValidationError as exc:
            errors.append(str(exc))

    validated_fielding: NumericRating = 0
    if "fielding" not in top_fields:
        errors.append("Missing required field: Fielding.")
    else:
        try:
            validated_fielding = validate_rating(top_fields["fielding"], "Fielding")
        except ValidationError as exc:
            errors.append(str(exc))

    missing_positions = [pos for pos in BATTING_POSITIONS if pos not in batting]
    if missing_positions:
        errors.append(
            f"Missing batting position ratings for: {', '.join(missing_positions)}."
        )

    missing_styles = [style for style in BOWLING_STYLE_KEYS if style not in bowling]
    if missing_styles:
        errors.append(
            f"Missing bowling style ratings for: {', '.join(missing_styles)}."
        )

    if errors:
        raise ValidationError("\n".join(f"- {err}" for err in errors))

    ordered_batting = {pos: batting[pos] for pos in BATTING_POSITIONS}
    ordered_bowling = {style: bowling[style] for style in BOWLING_STYLE_KEYS}

    return ParsedPlayerInput(
        name=validated_name,
        format=validated_format,
        home_ground=validated_ground,
        batting_positions=ordered_batting,
        bowling_arm=validated_arm,
        bowling_styles=ordered_bowling,
        wicketkeeping=validated_wk,
        fielding=validated_fielding,
    )


def validate_player_record(record: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a full player JSON record matching the dataset schema."""
    if not isinstance(record, dict):
        raise ValidationError("Player record must be a JSON object.")

    name = validate_player_name(record.get("name", ""))
    image = record.get("image", "")
    if not isinstance(image, str):
        raise ValidationError("Player image URL must be a string.")
    image = image.strip()

    raw_ground = record.get("home_ground")
    home_ground = (
        validate_home_ground(str(raw_ground))
        if raw_ground is not None and str(raw_ground).strip()
        else "Wankhede"
    )

    raw_batting = record.get("batting_positions")
    if not isinstance(raw_batting, dict):
        raise ValidationError("'batting_positions' must be an object with keys 1 to 8.")
    batting_positions: dict[str, NumericRating] = {}
    for pos in BATTING_POSITIONS:
        if pos not in raw_batting:
            raise ValidationError(f"Missing batting position '{pos}' in record.")
        batting_positions[pos] = validate_rating(
            raw_batting[pos], f"batting_positions[{pos}]"
        )

    raw_bowling = record.get("bowling")
    if not isinstance(raw_bowling, dict):
        raise ValidationError("'bowling' must be an object with 'arm' and 'styles'.")
    arm = validate_bowling_arm(raw_bowling.get("arm", ""))

    raw_styles = raw_bowling.get("styles")
    if not isinstance(raw_styles, dict):
        raise ValidationError("'bowling.styles' must be an object.")
    styles: dict[str, NumericRating] = {}
    for style_key in BOWLING_STYLE_KEYS:
        if style_key not in raw_styles:
            raise ValidationError(f"Missing bowling style '{style_key}' in record.")
        styles[style_key] = validate_rating(
            raw_styles[style_key], f"bowling.styles[{style_key}]"
        )

    if "wicketkeeping" not in record:
        raise ValidationError("Missing 'wicketkeeping' field in record.")
    wicketkeeping = validate_rating(record["wicketkeeping"], "wicketkeeping")

    if "fielding" not in record:
        raise ValidationError("Missing 'fielding' field in record.")
    fielding = validate_rating(record["fielding"], "fielding")

    return {
        "name": name,
        "image": image,
        "home_ground": home_ground,
        "batting_positions": batting_positions,
        "bowling": {
            "arm": arm,
            "styles": styles,
        },
        "wicketkeeping": wicketkeeping,
        "fielding": fielding,
    }


def parse_editplayer_caption(text: str) -> ParsedPlayerPatch:
    """Parse and validate a partial `/editplayer` update payload."""
    if not text or not text.strip():
        raise ValidationError(
            "Update input is empty. Provide Name, Format, and the fields or photo to update."
        )

    body = _EDIT_PREFIX_RE.sub("", text.strip(), count=1).strip()
    if not body:
        raise ValidationError(
            "No fields found after /editplayer. Include Name, Format, and the fields to change."
        )

    edit_aliases = {
        **_TOP_LEVEL_ALIASES,
        "new name": "new_name",
        "rename": "new_name",
    }

    errors: list[str] = []
    top_fields: dict[str, str] = {}
    batting: dict[str, NumericRating] = {}
    bowling: dict[str, NumericRating] = {}
    section: str | None = None

    for line_no, raw_line in enumerate(body.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if ":" not in line:
            errors.append(f"Line {line_no}: expected 'Key: Value' format (got '{line}').")
            continue

        raw_key, raw_val = line.split(":", 1)
        key = _normalize_key(raw_key)
        val = raw_val.strip()

        if key in _SECTION_HEADERS and val == "":
            section = _SECTION_HEADERS[key]
            continue

        if key in edit_aliases:
            canonical_field = edit_aliases[key]
            section = None
            if canonical_field in top_fields:
                errors.append(f"Line {line_no}: duplicate field '{raw_key.strip()}'.")
            else:
                top_fields[canonical_field] = val
            continue

        # Allow explicit one-line prefixes anywhere, e.g. "Batting 3: 95" or "Bowling Medium: 30"
        inline_bat = _INLINE_BATTING_RE.match(key)
        if inline_bat:
            section = None
            pos = inline_bat.group(1)
            if pos not in BATTING_POSITIONS:
                errors.append(
                    f"Line {line_no}: unsupported batting position '{pos}'. Only positions 1 to 8 are supported."
                )
            elif pos in batting:
                errors.append(f"Line {line_no}: duplicate batting position '{pos}'.")
            else:
                try:
                    batting[pos] = validate_rating(val, f"Batting position {pos}")
                except ValidationError as exc:
                    errors.append(str(exc))
            continue

        inline_bowl = _INLINE_BOWLING_RE.match(key)
        if inline_bowl:
            section = None
            style_token = _normalize_key(inline_bowl.group(1))
            style_key = _BOWLING_STYLE_ALIASES.get(style_token)
            if style_key is None:
                errors.append(
                    f"Line {line_no}: unrecognized bowling style '{raw_key.strip()}'."
                )
            elif style_key in bowling:
                errors.append(f"Line {line_no}: duplicate bowling style '{raw_key.strip()}'.")
            else:
                try:
                    bowling[style_key] = validate_rating(val, f"Bowling ({style_key})")
                except ValidationError as exc:
                    errors.append(str(exc))
            continue

        if section == "batting":
            match = _BATTING_KEY_RE.match(key)
            if not match:
                errors.append(
                    f"Line {line_no}: invalid batting position '{raw_key.strip()}'. Expected 1 to 8."
                )
                continue
            pos = match.group(1)
            if pos not in BATTING_POSITIONS:
                errors.append(
                    f"Line {line_no}: unsupported batting position '{pos}'. Only positions 1 to 8 are supported."
                )
                continue
            if pos in batting:
                errors.append(f"Line {line_no}: duplicate batting position '{pos}'.")
                continue
            try:
                batting[pos] = validate_rating(val, f"Batting position {pos}")
            except ValidationError as exc:
                errors.append(str(exc))
            continue

        if section == "bowling":
            style_key = _BOWLING_STYLE_ALIASES.get(key)
            if style_key is None:
                errors.append(
                    f"Line {line_no}: unrecognized bowling style '{raw_key.strip()}'."
                )
                continue
            if style_key in bowling:
                errors.append(f"Line {line_no}: duplicate bowling style '{raw_key.strip()}'.")
                continue
            try:
                bowling[style_key] = validate_rating(val, f"Bowling ({style_key})")
            except ValidationError as exc:
                errors.append(str(exc))
            continue

        errors.append(
            f"Line {line_no}: unrecognized field '{raw_key.strip()}'."
        )

    validated_name = ""
    if "name" not in top_fields or not top_fields["name"]:
        errors.append("Missing required field: Name.")
    else:
        try:
            validated_name = validate_player_name(top_fields["name"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_format = ""
    if "format" not in top_fields or not top_fields["format"]:
        errors.append("Missing required field: Format (ODI, TEST, T20, or IPL).")
    else:
        try:
            validated_format = normalize_format(top_fields["format"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_new_name: str | None = None
    if "new_name" in top_fields:
        try:
            validated_new_name = validate_player_name(top_fields["new_name"])
        except ValidationError as exc:
            errors.append(f"New Name: {exc}")

    validated_arm: str | None = None
    if "bowling_arm" in top_fields:
        try:
            validated_arm = validate_bowling_arm(top_fields["bowling_arm"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_ground: str | None = None
    if "home_ground" in top_fields:
        try:
            validated_ground = validate_home_ground(top_fields["home_ground"])
        except ValidationError as exc:
            errors.append(str(exc))

    validated_wk: NumericRating | None = None
    if "wicketkeeping" in top_fields:
        try:
            validated_wk = validate_rating(top_fields["wicketkeeping"], "Wicketkeeping")
        except ValidationError as exc:
            errors.append(str(exc))

    validated_fielding: NumericRating | None = None
    if "fielding" in top_fields:
        try:
            validated_fielding = validate_rating(top_fields["fielding"], "Fielding")
        except ValidationError as exc:
            errors.append(str(exc))

    if errors:
        raise ValidationError("\n".join(f"- {err}" for err in errors))

    return ParsedPlayerPatch(
        name=validated_name,
        format=validated_format,
        new_name=validated_new_name,
        home_ground=validated_ground,
        batting_positions=batting,
        bowling_arm=validated_arm,
        bowling_styles=bowling,
        wicketkeeping=validated_wk,
        fielding=validated_fielding,
    )
