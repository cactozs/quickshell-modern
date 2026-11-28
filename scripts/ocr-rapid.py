#!/usr/bin/env python3
"""Local RapidOCR adapter for the region OCR pipeline.

The script is intentionally a separate process: RapidOCR and ONNX Runtime are
optional, heavy dependencies, and a crash in the neural engine must never take
the Tesseract fallback down with it.  It prints one JSON document on stdout;
diagnostics and model download messages go to stderr.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import re
import sys
from pathlib import Path

# Keep the optional dependency importable only when the adapter is called.
try:
    import cv2
    import numpy as np
    from rapidocr import ModelType, OCRVersion, RapidOCR
except Exception as error:  # pragma: no cover - exercised on machines without the venv
    cv2 = None
    np = None
    RapidOCR = None
    IMPORT_ERROR = error
else:
    IMPORT_ERROR = None


CODE_MARKERS = re.compile(
    r"(://|=>|->|&&|\|\||==|!=|>=|<=|\{|\}|\[|\]|</|/>|"
    r"\b(?:const|let|var|def|class|function|return|import|from|#include|"
    r"SELECT|INSERT|UPDATE|DELETE|pub|fn|impl)\b|"
    r"^\s*[A-Za-z_]\w*\s*=\s*[^=]|;\s*$)",
    re.MULTILINE,
)
CYRILLIC = re.compile(r"[\u0400-\u04ff]")
LATIN = re.compile(r"[A-Za-z]")
ESTONIAN = re.compile(r"[õäöüšžÕÄÖÜŠŽ]")


def is_code_like(text: str) -> bool:
    return bool(CODE_MARKERS.search(text))


def script_flags(text: str) -> tuple[bool, bool, bool]:
    return bool(CYRILLIC.search(text)), bool(LATIN.search(text)), bool(ESTONIAN.search(text))


def _median(values: list[float], fallback: float = 1.0) -> float:
    if not values:
        return fallback
    values = sorted(values)
    return values[len(values) // 2] or fallback


def reconstruct(result) -> str:
    """Turn RapidOCR boxes into text while keeping line breaks and indentation.

    The detector may return one box per line or one box per word.  Grouping by
    the top edge is more reliable than grouping by the centre: line boxes on
    screenshots overlap vertically by a few pixels, and centre-based grouping
    happily merges two neighbouring lines.
    """
    boxes = getattr(result, "boxes", None)
    texts = getattr(result, "txts", None) or ()
    if boxes is None or len(boxes) == 0:
        return ""

    entries: list[dict] = []
    for box, text in zip(boxes, texts):
        if not text:
            continue
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        entries.append({
            "text": text,
            "left": min(xs),
            "right": max(xs),
            "top": min(ys),
            "bottom": max(ys),
        })
    if not entries:
        return ""

    height = _median([entry["bottom"] - entry["top"] for entry in entries])
    entries.sort(key=lambda entry: (entry["top"], entry["left"]))

    lines: list[list[dict]] = []
    for entry in entries:
        if lines:
            line_top = _median([item["top"] for item in lines[-1]])
            if abs(entry["top"] - line_top) <= 0.5 * height:
                lines[-1].append(entry)
                continue
        lines.append([entry])

    # The first line is the left margin.  Only code-like blocks get the leading
    # offset restored; adding it to ordinary prose produces stray spaces.
    raw_lines = [" ".join(item["text"] for item in sorted(line, key=lambda item: item["left"])) for line in lines]
    code_like = is_code_like("\n".join(raw_lines))
    char_widths = [
        (max(item["right"] for item in line) - min(item["left"] for item in line)) / max(len(raw), 1)
        for line, raw in zip(lines, raw_lines)
        if len(raw) >= 4
    ]
    char_width = _median(char_widths, height * 0.55)
    base_left = min(item["left"] for line in lines for item in line) if lines else 0.0

    raw_indents: list[int] = []
    if code_like and len(lines) > 1:
        for line in lines:
            left = min(item["left"] for item in line)
            raw_indents.append(max(0, min(40, round((left - base_left) / char_width))))
    indent_unit = 4 if raw_indents and max(raw_indents) >= 4 else 2

    rendered: list[str] = []
    previous_bottom: float | None = None
    for index, (line, raw) in enumerate(zip(lines, raw_lines)):
        if previous_bottom is not None and line[0]["top"] - previous_bottom > 1.3 * height:
            rendered.append("")
        previous_bottom = max(item["bottom"] for item in line)

        ordered = sorted(line, key=lambda item: item["left"])
        parts: list[str] = []
        previous = None
        for item in ordered:
            if previous is not None:
                parts.append(" ")
            parts.append(item["text"])
            previous = item
        text = "".join(parts).rstrip()

        indent = 0
        if raw_indents:
            indent = raw_indents[index]
            if indent >= 2:
                indent = round(indent / indent_unit) * indent_unit
        rendered.append(" " * indent + text)

    while rendered and rendered[-1] == "":
        rendered.pop()
    while rendered and rendered[0] == "":
        rendered.pop(0)
    return "\n".join(rendered)


def build_engines(languages: set[str]) -> list[tuple[str, dict]]:
    """Return (name, params) pairs for the requested languages.

    PP-OCRv6 has the strongest Latin/English recognition, but no official
    Russian model.  PP-OCRv5 `eslav` covers Cyrillic and is also the only
    practical option for mixed Russian/Latin text.  Estonian is Latin, so the
    v6 model is the better choice there.
    """
    wants_cyrillic = not languages or bool(languages & {"rus", "cyrillic", "eslav"})
    wants_latin = not languages or bool(languages & {"eng", "est", "latin"})

    engines: list[tuple[str, dict]] = []
    if wants_cyrillic:
        engines.append(("eslav", {
            "Det.ocr_version": OCRVersion.PPOCRV6,
            "Det.model_type": ModelType.SMALL,
            "Det.lang_type": "en",
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": ModelType.MOBILE,
            "Rec.lang_type": "eslav",
        }))
    if wants_latin:
        engines.append(("latin", {
            "Det.ocr_version": OCRVersion.PPOCRV6,
            "Det.model_type": ModelType.SMALL,
            "Det.lang_type": "en",
            "Rec.ocr_version": OCRVersion.PPOCRV6,
            "Rec.model_type": ModelType.SMALL,
            "Rec.lang_type": "en",
        }))
    return engines


def candidate_record(name: str, scale: float, text: str, result) -> dict:
    scores = [float(score) for score in (getattr(result, "scores", None) or ())]
    cyrillic, latin, estonian = script_flags(text)
    return {
        "engine": name,
        "scale": scale,
        "text": text,
        "confidence": round(sum(scores) / len(scores), 4) if scores else 0.0,
        "min_confidence": round(min(scores), 4) if scores else 0.0,
        "chars": len(re.sub(r"\s+", "", text)),
        "code_like": is_code_like(text),
        "cyrillic": cyrillic,
        "latin": latin,
        "estonian": estonian,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="cropped region image")
    parser.add_argument("languages", nargs="?", default="rus+est+eng", help="Tesseract-style language list")
    parser.add_argument("--max-scale", type=float, default=2.0, help="also try this scale for small crops")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if IMPORT_ERROR is not None:
        print(json.dumps({"error": f"RapidOCR is unavailable: {IMPORT_ERROR}", "candidates": []}))
        return 3
    if not args.image.is_file():
        print(json.dumps({"error": f"image not found: {args.image}", "candidates": []}))
        return 1

    languages = {part.strip().lower() for part in re.split(r"[+,]", args.languages) if part.strip()}
    engines = build_engines(languages)

    # RapidOCR logs through the root logger and may write download progress to
    # stdout on some versions.  Keep stdout clean for the JSON contract.
    logging.getLogger().setLevel(logging.ERROR)
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)

    image = cv2.imread(str(args.image), cv2.IMREAD_COLOR)
    if image is None:
        print(json.dumps({"error": f"could not read image: {args.image}", "candidates": []}))
        return 1

    height, width = image.shape[:2]
    scales = [1.0]
    if args.max_scale > 1.0 and (width < 520 or height < 140):
        scales.append(args.max_scale)

    records: list[dict] = []
    errors: list[str] = []
    for name, params in engines:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                engine = RapidOCR(params=params)
        except Exception as error:  # pragma: no cover - model download failures
            errors.append(f"{name}: {error}")
            continue
        for scale in scales:
            try:
                frame = image
                if scale != 1.0:
                    frame = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                with contextlib.redirect_stdout(sys.stderr):
                    result = engine(frame, use_cls=False)
                text = reconstruct(result)
                if text:
                    records.append(candidate_record(name, scale, text, result))
            except Exception as error:  # pragma: no cover - defensive
                errors.append(f"{name}@{scale}: {error}")

    payload = {"version": 1, "candidates": records}
    if errors:
        payload["errors"] = errors
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
