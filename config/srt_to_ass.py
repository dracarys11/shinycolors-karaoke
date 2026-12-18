#!/usr/bin/env python3
"""Convert a bilingual Japanese/Chinese SRT to a styled ASS sidecar.

SRT remains the content and timing source. This converter adds only ASS styles,
preserving each subtitle line and cue. ASS timestamps are quantized to centiseconds.
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STYLE = PROJECT_ROOT / "config/subtitle_style_default.json"
ASS_STYLE_FORMAT = (
    "Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
    "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
)
ASS_EVENT_FORMAT = "Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"


@dataclass(frozen=True)
class Cue:
    index: int
    start_ms: int
    end_ms: int
    lines: tuple[str, ...]
    japanese_lines: int | None = None


def parse_time(value: str) -> int:
    match = re.fullmatch(r"(\d{2,}):(\d{2}):(\d{2})[,\.](\d{1,3})", value.strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {value!r}")
    hours, minutes, seconds, fraction = match.groups()
    milliseconds = int(fraction.ljust(3, "0")[:3])
    return (((int(hours) * 60 + int(minutes)) * 60) + int(seconds)) * 1000 + milliseconds


def to_centiseconds(milliseconds: int) -> int:
    return (milliseconds + 5) // 10


def format_ass_time(milliseconds: int) -> str:
    centiseconds = to_centiseconds(milliseconds)
    hours, rem = divmod(centiseconds, 360_000)
    minutes, rem = divmod(rem, 6_000)
    seconds, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{cs:02}"


def parse_srt_text(text: str) -> list[Cue]:
    cues: list[Cue] = []
    blocks = [part for part in re.split(r"\n\s*\n", text.strip()) if part.strip()]
    for expected, block in enumerate(blocks, 1):
        lines = block.splitlines()
        if len(lines) < 3 or not lines[1].count("-->") == 1:
            raise ValueError(f"Malformed SRT cue near block {expected}: {block[:100]!r}")
        try:
            index = int(lines[0].strip())
        except ValueError as exc:
            raise ValueError(f"Non-numeric SRT cue index: {lines[0]!r}") from exc
        if index != expected:
            raise ValueError(f"SRT numbering must be continuous; expected {expected}, found {index}")
        start_text, end_text = (part.strip() for part in lines[1].split("-->"))
        start_ms, end_ms = parse_time(start_text), parse_time(end_text)
        if end_ms <= start_ms:
            raise ValueError(f"Cue {index} has non-positive duration")
        body_lines = tuple(line.rstrip() for line in lines[2:])
        if not any(body_lines):
            raise ValueError(f"Cue {index} has no subtitle text")
        cues.append(Cue(index, start_ms, end_ms, body_lines))
    for left, right in zip(cues, cues[1:]):
        if right.start_ms < left.end_ms:
            raise ValueError(f"SRT cues {left.index} and {right.index} overlap")
    return cues


def choose_line_style(line: str, style: dict) -> str:
    detection = style["line_detection"]
    kana_count = sum("\u3040" <= char <= "\u30ff" for char in line)
    cjk_count = sum(
        "\u3040" <= char <= "\u30ff" or "\u3400" <= char <= "\u9fff"
        for char in line
    )
    ratio = kana_count / max(1, cjk_count)
    return "JP" if kana_count >= detection["kana_count_min"] and ratio >= detection["kana_ratio_min"] else "CN"


def choose_line_styles(lines: tuple[str, ...], style: dict) -> list[str]:
    # Project SRT convention groups all Japanese lines first, then the same number
    # of Chinese lines. This avoids misclassifying a Chinese translation that quotes
    # a Japanese title/name containing kana.
    if len(lines) >= 2 and len(lines) % 2 == 0:
        midpoint = len(lines) // 2
        return ["JP"] * midpoint + ["CN"] * midpoint
    return [choose_line_style(line, style) for line in lines]


def escape_ass_text(line: str) -> str:
    return line.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def format_line(line: str, style_name: str, style: dict, cue_override: dict | None = None) -> str:
    text = escape_ass_text(line)
    if style_name == "CN":
        for symbol, symbol_font in style.get("symbol_fallbacks", {}).items():
            escaped_symbol = escape_ass_text(symbol)
            if escaped_symbol in text:
                text = text.replace(
                    escaped_symbol,
                    "{\\fn" + symbol_font + "}" + escaped_symbol + "{\\fn" + style["styles"]["CN"]["font_name"] + "}",
                )
    commands = ["\\r" + style_name]
    if cue_override:
        font_size = cue_override.get("font_size_by_style", {}).get(style_name)
        if font_size is not None:
            commands.append(f"\\fs{font_size}")
        outline = cue_override.get("outline")
        if outline is not None:
            commands.append(f"\\bord{outline}")
    return "{" + "".join(commands) + "}" + text


def find_cue_layout_override(cue: Cue, style: dict) -> dict | None:
    matches = []
    for override in style.get("cue_layout_overrides", []):
        match = override["match"]
        if (
            cue.start_ms == match["start_ms"]
            and cue.end_ms == match["end_ms"]
            and len(cue.lines) == match["line_count"]
            and cue.lines[0] == match["first_line"]
        ):
            matches.append(override)
    if len(matches) > 1:
        raise ValueError(f"Cue {cue.index} matches multiple layout overrides")
    if not matches:
        return None
    override = matches[0]
    if sorted(override["line_order"]) != list(range(len(cue.lines))):
        raise ValueError(f"Layout override {override['id']} has an invalid line_order")
    return override


def build_ass(cues: list[Cue], style: dict, title: str = "Shiny Colors Japanese-Chinese subtitles") -> str:
    resolution = style["resolution"]
    rows = [
        "[Script Info]",
        f"Title: {title}",
        "ScriptType: v4.00+",
        f"PlayResX: {resolution['width']}",
        f"PlayResY: {resolution['height']}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        f"Format: {ASS_STYLE_FORMAT}",
    ]
    for name in ("JP", "CN"):
        item = style["styles"][name]
        rows.append(
            "Style: {name},{font},{size},{primary},&H000000FF,{outline_colour},{back_colour},"
            "0,0,0,0,100,100,0,0,1,{outline},{shadow},{alignment},{margin_l},{margin_r},{margin_v},1".format(
                name=name,
                font=item["font_name"],
                size=item["font_size"],
                primary=item["primary_color"],
                outline_colour=item["outline_color"],
                back_colour=item["back_color"],
                outline=item["outline"],
                shadow=item["shadow"],
                alignment=item["alignment"],
                margin_l=item["margin_l"],
                margin_r=item["margin_r"],
                margin_v=item["margin_v"],
            )
        )
    rows.extend(("", "[Events]", f"Format: {ASS_EVENT_FORMAT}"))
    for cue in cues:
        start_ass = format_ass_time(cue.start_ms)
        end_ass = format_ass_time(cue.end_ms)
        if to_centiseconds(cue.end_ms) <= to_centiseconds(cue.start_ms):
            raise ValueError(f"Cue {cue.index} collapses after ASS centisecond conversion")
        if cue.japanese_lines is None:
            line_styles = choose_line_styles(cue.lines, style)
        else:
            line_styles = ["JP"] * cue.japanese_lines + ["CN"] * (len(cue.lines) - cue.japanese_lines)
        cue_override = find_cue_layout_override(cue, style)
        if cue_override:
            order = cue_override["line_order"]
            visual_lines = [cue.lines[index] for index in order]
            visual_styles = [line_styles[index] for index in order]
        else:
            visual_lines, visual_styles = cue.lines, line_styles
        lines = [
            format_line(line, line_style, style, cue_override)
            for line, line_style in zip(visual_lines, visual_styles)
        ]
        event_text = r"\N".join(lines)
        rows.append(f"Dialogue: 0,{start_ass},{end_ass},JP,,0,0,0,,{event_text}")
    return "\n".join(rows) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_srt", type=Path)
    parser.add_argument("output_ass", type=Path)
    parser.add_argument("--style", type=Path, default=DEFAULT_STYLE)
    args = parser.parse_args()

    style = json.loads(args.style.read_text(encoding="utf-8"))
    cues = parse_srt_text(args.input_srt.read_text(encoding="utf-8-sig"))
    args.output_ass.parent.mkdir(parents=True, exist_ok=True)
    args.output_ass.write_text(build_ass(cues, style, args.input_srt.stem), encoding="utf-8-sig")
    print(json.dumps({"input": str(args.input_srt), "output": str(args.output_ass), "cues": len(cues), "font_families": [style["styles"]["JP"]["font_name"], style["styles"]["CN"]["font_name"]], "srt_authoritative": True}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
