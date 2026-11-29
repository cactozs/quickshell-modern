#!/usr/bin/env python3
"""Region OCR pipeline: crop -> preprocessing -> Tesseract + RapidOCR -> text.

usage: ocr-pipeline.py <image> <crop-geometry> <languages>

The crop geometry is ImageMagick syntax (WxH+X+Y) in screenshot pixels.  The
recognized text is written to stdout without a trailing newline.

Exit codes:
    0  text found
    1  pipeline error (missing tool, unreadable image, ...)
    2  no text recognized

Tesseract is the dependable fallback for ordinary prose, low-contrast text and
blurred screenshots.  RapidOCR is used as a second opinion and is preferred for
code and URLs, where Tesseract tends to turn `&` into `8`, `?` into `g` and
`https://` into `https://` with a stray space.  Both engines are local; no image
or text leaves the machine.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent.parent
RAPID_SCRIPT = ROOT / "scripts" / "ocr-rapid.py"
RAPID_PYTHON = ROOT / ".venv-ocr" / "bin" / "python"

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
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]")

PREPROCESS = {
    "gray": ["-colorspace", "Gray"],
    "norm": ["-colorspace", "Gray", "-normalize"],
    "inv": ["-colorspace", "Gray", "-negate", "-normalize"],
    "thr": ["-colorspace", "Gray", "-normalize", "-threshold", "50%"],
    "sharp": ["-colorspace", "Gray", "-normalize", "-sharpen", "0x1"],
    "color": [],
}
PSMS = (6, 7, 11)


@dataclass
class Word:
    left: int
    top: int
    width: int
    height: int
    confidence: float
    text: str


@dataclass(eq=False)
class Candidate:
    source: str
    engine: str
    text: str
    confidence: float  # 0..1
    mass: float
    chars: int
    code_like: bool
    cyrillic: bool
    latin: bool
    estonian: bool
    meta: dict = field(default_factory=dict)


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}")


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def debug(message: str) -> None:
    if DEBUG:
        print(f"ocr: {message}", file=sys.stderr)


def is_code_like(text: str) -> bool:
    return bool(CODE_MARKERS.search(text))


def script_flags(text: str) -> tuple[bool, bool, bool]:
    return bool(CYRILLIC.search(text)), bool(LATIN.search(text)), bool(ESTONIAN.search(text))


def clean_text(text: str) -> str:
    """Remove control characters and trailing blank lines, never trim content."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    text = CONTROL.sub("", text)
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    while lines and lines[0] == "":
        lines.pop(0)
    return "\n".join(lines)


def repair_code_text(text: str) -> str:
    if "://" not in text:
        return text
    # Tesseract often misreads 'q' as 'g' in URL query params.
    repaired = re.sub(r"([?&])g=", r"\1q=", text)
    return repaired


def make_candidate(source: str, engine: str, text: str, confidence: float, mass: float,
                   meta: dict | None = None) -> Candidate:
    text = clean_text(text)
    if is_code_like(text):
        text = repair_code_text(text)
    cyrillic, latin, estonian = script_flags(text)
    return Candidate(
        source=source,
        engine=engine,
        text=text,
        confidence=confidence,
        mass=mass,
        chars=len(re.sub(r"\s+", "", text)),
        code_like=is_code_like(text),
        cyrillic=cyrillic,
        latin=latin,
        estonian=estonian,
        meta=meta or {},
    )


def parse_tsv(tsv: str) -> Candidate | None:
    groups: dict[tuple[int, int, int], list[Word]] = {}
    for row in tsv.splitlines():
        fields = row.split("\t")
        if len(fields) < 12 or fields[0] != "5" or not fields[11].strip():
            continue
        try:
            key = (int(fields[2]), int(fields[3]), int(fields[4]))
            word = Word(int(fields[6]), int(fields[7]), int(fields[8]), int(fields[9]),
                        float(fields[10]), fields[11].strip())
        except ValueError:
            continue
        if word.confidence >= 0:
            groups.setdefault(key, []).append(word)
    if not groups:
        return None

    lines: list[dict] = []
    for group in groups.values():
        group.sort(key=lambda word: word.left)
        lines.append({
            "top": min(word.top for word in group),
            "bottom": max(word.top + word.height for word in group),
            "left": group[0].left,
            "right": max(word.left + word.width for word in group),
            "words": group,
            "raw": " ".join(word.text for word in group),
        })
    lines.sort(key=lambda line: (line["top"], line["left"]))
    raw_text = "\n".join(line["raw"] for line in lines)
    code_like = is_code_like(raw_text)

    line_height = median(max(1, line["bottom"] - line["top"]) for line in lines)
    char_widths = [
        (line["right"] - line["left"]) / max(len(line["raw"]), 1)
        for line in lines
        if len(line["raw"]) >= 4
    ]
    char_width = median(char_widths) if char_widths else line_height * 0.55
    base_left = min(line["left"] for line in lines)

    rendered: list[str] = []
    previous_bottom: int | None = None
    for line in lines:
        if previous_bottom is not None and line["top"] - previous_bottom > 1.4 * line_height:
            rendered.append("")
        previous_bottom = line["bottom"]
        text = line["raw"].rstrip()
        indent = 0
        if code_like and len(lines) > 1 and char_width > 0:
            indent = max(0, min(40, round((line["left"] - base_left) / char_width)))
        rendered.append(" " * indent + text)

    text = clean_text("\n".join(rendered))
    confidences = [word.confidence for line in lines for word in line["words"]]
    confidence = sum(confidences) / len(confidences) / 100.0 if confidences else 0.0
    mass = sum(word.confidence / 100.0 * len(word.text) for line in lines for word in line["words"])
    return make_candidate("tesseract", "tesseract", text, confidence, mass, {"lines": len(lines)})


def crop_image(image: Path, geometry: str, margin: int, work: Path) -> tuple[Path, int, int]:
    probe = subprocess.run(
        ["magick", str(image), "-format", "%w %h", "info:"],
        text=True, capture_output=True, check=False,
    )
    if probe.returncode != 0:
        raise RuntimeError(probe.stderr.strip() or f"could not read {image}")
    try:
        canvas_w, canvas_h = (int(value) for value in probe.stdout.split())
    except ValueError as error:
        raise RuntimeError(f"could not read image size: {probe.stdout!r}") from error

    match = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geometry.strip())
    if not match:
        raise RuntimeError(f"invalid crop geometry: {geometry!r}")
    width, height, x, y = (int(value) for value in match.groups())
    width += 2 * margin
    height += 2 * margin
    x -= margin
    y -= margin
    if x < 0:
        width += x
        x = 0
    if y < 0:
        height += y
        y = 0
    if x + width > canvas_w:
        width = canvas_w - x
    if y + height > canvas_h:
        height = canvas_h - y
    if width < 1 or height < 1:
        raise RuntimeError(f"crop geometry is outside the image: {geometry!r}")

    target = work / "crop.png"
    result = subprocess.run(
        ["magick", str(image), "-crop", f"{width}x{height}+{x}+{y}", "+repage",
         "-alpha", "remove", "-alpha", "off", str(target)],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "could not crop the image")
    return target, width, height


def prepare_variants(crop: Path, work: Path, scale: int, border: int) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for name, filters in PREPROCESS.items():
        target = work / f"{name}.png"
        command = [
            "magick", str(crop), "-alpha", "remove", "-alpha", "off",
            "-filter", "Lanczos", "-resize", f"{scale}%",
            *filters,
            "-bordercolor", "white", "-border", str(border),
            "-depth", "8", str(target),
        ]
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        if result.returncode == 0 and target.is_file():
            paths[name] = target
        else:
            debug(f"preprocess {name} failed: {result.stderr.strip()}")
    return paths


def start_tesseract(variants: dict[str, Path], languages: str, work: Path) -> list[tuple[str, subprocess.Popen, Path, Path, object, object]]:
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    processes: list[tuple[str, subprocess.Popen, Path, Path, object, object]] = []
    for name, path in variants.items():
        for psm in PSMS:
            source = f"tesseract:{name}:{psm}"
            out_path = work / f"{name}-{psm}.tsv"
            err_path = work / f"{name}-{psm}.err"
            out_file = out_path.open("wb")
            err_file = err_path.open("wb")
            try:
                process = subprocess.Popen(
                    ["tesseract", str(path), "stdout", "-l", languages, "--psm", str(psm),
                     "--oem", "1", "--dpi", "300", "tsv"],
                    stdout=out_file, stderr=err_file, env=env,
                )
            except OSError:
                out_file.close()
                err_file.close()
                raise
            processes.append((source, process, out_path, err_path, out_file, err_file))
    return processes


def collect_tesseract(processes: list[tuple[str, subprocess.Popen, Path, Path, object, object]]) -> list[Candidate]:
    candidates: list[Candidate] = []
    for source, process, out_path, err_path, out_file, err_file in processes:
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            debug(f"{source} timed out")
        finally:
            out_file.close()
            err_file.close()
        if process.returncode != 0:
            debug(f"{source} failed: {err_path.read_text(errors='replace').strip()[:200]}")
            continue
        candidate = parse_tsv(out_path.read_text(errors="replace"))
        if candidate is not None:
            candidate.source = source
            candidate.meta["variant"] = source.split(":")[1]
            candidate.meta["psm"] = source.rsplit(":", 1)[1]
            candidates.append(candidate)
    return candidates


def start_rapid(crop: Path, languages: str) -> subprocess.Popen | None:
    if env_flag("QS_OCR_DISABLE_RAPID"):
        debug("RapidOCR disabled by QS_OCR_DISABLE_RAPID")
        return None
    if not RAPID_PYTHON.is_file() or not RAPID_SCRIPT.is_file():
        debug("RapidOCR is not installed; using Tesseract only")
        return None
    home = ROOT / ".cache" / "ocr" / "home"
    cache = ROOT / ".cache" / "ocr" / "xdg"
    home.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["XDG_CACHE_HOME"] = str(cache)
    env["PYTHONUNBUFFERED"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    return subprocess.Popen(
        [str(RAPID_PYTHON), str(RAPID_SCRIPT), str(crop), languages],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )


def collect_rapid(process: subprocess.Popen | None) -> list[Candidate]:
    if process is None:
        return []
    try:
        stdout, stderr = process.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        debug("RapidOCR timed out")
        return []
    if process.returncode not in (0, 3):
        debug(f"RapidOCR failed ({process.returncode}): {stderr.strip()[:300]}")
        return []
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        debug(f"RapidOCR returned invalid JSON: {stdout[:200]!r}")
        return []
    if payload.get("errors"):
        debug("RapidOCR: " + "; ".join(str(error) for error in payload["errors"])[:300])
    candidates: list[Candidate] = []
    for item in payload.get("candidates", []):
        text = clean_text(str(item.get("text", "")))
        if not text:
            continue
        confidence = float(item.get("confidence", 0.0))
        chars = len(re.sub(r"\s+", "", text))
        candidate = make_candidate(
            f"rapid:{item.get('engine', '?')}:{item.get('scale', 1)}x",
            "rapid",
            text,
            confidence,
            confidence * max(chars, 1),
            {"scale": item.get("scale", 1), "min_confidence": item.get("min_confidence", 0.0)},
        )
        candidates.append(candidate)
    return candidates


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def layout_penalty(candidate: Candidate) -> float:
    lines = [line for line in candidate.text.split("\n") if line.strip()]
    if not candidate.code_like:
        # Tesseract sometimes splits one visual line into one word per line.
        # Keep the layout together unless the text is genuinely a vertical list.
        if len(lines) >= 3:
            words = len(re.findall(r"\S+", candidate.text))
            if words / len(lines) < 2.5:
                return 0.82
        return 1.0

    penalty = 1.0
    indents = [len(line) - len(line.lstrip(" ")) for line in lines]
    nonzero = [indent for indent in indents if indent > 0]
    if nonzero:
        unit = 4 if max(nonzero) >= 4 else 2
        consistency = sum(1 for indent in nonzero if indent % unit == 0) / len(nonzero)
        penalty *= 0.80 + 0.20 * consistency
    double_spaces = sum(1 for line in lines if "  " in line.strip())
    if double_spaces:
        penalty *= max(0.80, 1.0 - 0.05 * double_spaces)
    for quote in ("'", '"'):
        if candidate.text.count(quote) % 2:
            penalty *= 0.90
    return penalty


def candidate_score(candidate: Candidate, candidates: list[Candidate], languages: set[str]) -> float:
    own = normalized(candidate.text)
    similarities = []
    for other in candidates:
        if other is candidate or other.source == candidate.source:
            continue
        similarities.append(SequenceMatcher(None, own, normalized(other.text)).ratio())
    agreement = max(similarities) if similarities else 0.0
    score = candidate.mass * (0.70 + 0.30 * agreement) * layout_penalty(candidate)

    junk = len(CONTROL.findall(candidate.text))
    if junk:
        score *= max(0.35, 1.0 - 2.0 * junk / max(candidate.chars, 1))
    artifacts = len(re.findall(r"[!?.,;:]{2,}| {2,}|\s[!?.,;:]", candidate.text))
    if artifacts and candidate.engine == "rapid":
        score *= max(0.75, 1.0 - 0.03 * artifacts)
    if candidate.code_like:
        score *= 1.10 if candidate.engine == "rapid" else 0.90
        if candidate.source.startswith("eng:") and candidate.latin and not candidate.cyrillic:
            score *= 1.12
    else:
        score *= 1.08 if candidate.engine == "tesseract" else 1.00
        if candidate.engine == "rapid" and candidate.confidence >= 0.985:
            score *= 1.05
    if candidate.estonian and "est" in languages:
        score *= 1.15
    if candidate.cyrillic and "rus" in languages:
        score *= 1.05
    # Penalize obvious script mismatches: Cyrillic-only output for a Latin/Est
    # word is a common Tesseract failure mode when rus+est+eng are enabled.
    if candidate.cyrillic and not candidate.latin and ("est" in languages or "eng" in languages):
        has_latin_peer = any(
            other.latin and not other.cyrillic and other.confidence >= 0.90
            for other in candidates if other is not candidate
        )
        if has_latin_peer:
            score *= 0.55
    if candidate.latin and not candidate.cyrillic and "rus" in languages and not ("eng" in languages or "est" in languages):
        has_cyrillic_peer = any(
            other.cyrillic and not other.latin and other.confidence >= 0.90
            for other in candidates if other is not candidate
        )
        if has_cyrillic_peer:
            score *= 0.70
    return score


def choose(candidates: list[Candidate], languages: set[str]) -> Candidate | None:
    if not candidates:
        return None
    scores = {candidate: candidate_score(candidate, candidates, languages) for candidate in candidates}
    if DEBUG:
        for candidate in candidates:
            print(
                f"score {candidate.source:<28} {scores[candidate]:.2f} "
                f"penalty={layout_penalty(candidate):.2f}",
                file=sys.stderr,
            )
    usable = [candidate for candidate in candidates if candidate.chars >= MIN_CHARS]
    if not usable:
        return None

    code = [candidate for candidate in usable if candidate.code_like and candidate.chars >= 2]
    if code:
        rapid = [
            candidate for candidate in code
            if candidate.engine == "rapid" and candidate.confidence >= 0.60
        ]
        if rapid:
            # Prefer the engine that matches the script of the text: the v6
            # Latin model is much better for English/Estonian code, while the
            # eslav model is required as soon as Cyrillic appears.
            if "rus" in languages:
                cyrillic = [candidate for candidate in rapid if candidate.cyrillic]
                if cyrillic:
                    rapid = cyrillic
            latin = [candidate for candidate in rapid if not candidate.cyrillic]
            pool = latin or rapid
            return max(pool, key=lambda candidate: scores[candidate])
        return max(code, key=lambda candidate: scores[candidate])

    # Tesseract is still the default for ordinary prose because its language
    # models keep spacing and diacritics stable.  RapidOCR may win when it is
    # clearly more confident or scores higher after layout/script penalties.
    tesseract = [
        candidate for candidate in usable
        if candidate.engine == "tesseract" and candidate.confidence >= 0.70 and candidate.chars >= 2
    ]
    rapid = [
        candidate for candidate in usable
        if candidate.engine == "rapid" and candidate.confidence >= 0.70 and candidate.chars >= 2
    ]
    if tesseract and rapid:
        best_t = max(tesseract, key=lambda candidate: scores[candidate])
        best_r = max(rapid, key=lambda candidate: scores[candidate])
        if scores[best_r] > scores[best_t] * 1.08 or (
            best_r.confidence >= 0.99 and scores[best_r] >= scores[best_t] * 0.99
        ):
            return best_r
        return best_t
    if tesseract:
        return max(tesseract, key=lambda candidate: scores[candidate])
    return max(usable, key=lambda candidate: scores[candidate])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="screenshot")
    parser.add_argument("geometry", help="crop geometry, WxH+X+Y")
    parser.add_argument("languages", nargs="?", default="rus+est+eng", help="Tesseract-style language list")
    return parser.parse_args()


def main() -> int:
    global DEBUG, MIN_CHARS
    args = parse_args()
    DEBUG = env_flag("QS_OCR_DEBUG")
    MIN_CHARS = env_int("QS_OCR_MIN_CHARS", 1)
    scale = env_int("QS_OCR_SCALE", 200)
    border = env_int("QS_OCR_BORDER", 20)
    margin = env_int("QS_OCR_MARGIN", 6)
    min_confidence = env_int("QS_OCR_MIN_CONF", 40)

    if not args.image.is_file():
        print(f"OCR: image not found: {args.image}", file=sys.stderr)
        return 1
    missing = [tool for tool in ("magick", "tesseract") if shutil.which(tool) is None]
    if missing:
        print(f"OCR: missing required tool(s): {', '.join(missing)}", file=sys.stderr)
        return 1

    languages = {part.strip().lower() for part in re.split(r"[+,]", args.languages) if part.strip()}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="quickshell-ocr-") as directory:
        work = Path(directory)
        try:
            crop, _, _ = crop_image(args.image, args.geometry, margin, work)
        except RuntimeError as error:
            print(f"OCR: {error}", file=sys.stderr)
            return 1

        variants = prepare_variants(crop, work, scale, border)
        if not variants:
            print("OCR: could not prepare the image", file=sys.stderr)
            return 1

        rapid_process = start_rapid(crop, args.languages)
        tesseract_processes = start_tesseract(variants, args.languages, work)
        tesseract_candidates = collect_tesseract(tesseract_processes)
        rapid_candidates = collect_rapid(rapid_process)
        candidates = tesseract_candidates + rapid_candidates

        # Short Latin words are a common Tesseract failure mode when Russian is
        # enabled: "Tere" becomes "Теге".  If every candidate is Cyrillic-only
        # and the text is short, retry Tesseract with Latin-script languages so
        # the scorer can compare both scripts.
        if "rus" in languages and languages.intersection({"est", "eng"}):
            confident = [c for c in candidates if c.confidence * 100 >= min_confidence]
            pool = confident or candidates
            if pool and all(c.cyrillic and not c.latin for c in pool):
                max_chars = max((c.chars for c in pool), default=0)
                if max_chars <= 12:
                    latin_langs = "+".join(l for l in ("est", "eng") if l in languages)
                    debug(f"retrying with latin-only languages: {latin_langs}")
                    extra = collect_tesseract(start_tesseract(variants, latin_langs, work))
                    original_code_like = any(c.code_like for c in pool)
                    for candidate in extra:
                        if candidate.confidence < 0.60:
                            continue
                        if candidate.code_like and not original_code_like:
                            continue
                        candidate.source = f"latin:{candidate.source}"
                        candidates.append(candidate)

        # Extra language packs can degrade Tesseract on ASCII-heavy code/URLs.
        # When the plausible candidates are code-like Latin text, give an
        # English-only pass a chance to recover symbols like & and ?.
        if "eng" in languages and len(languages) > 1:
            confident = [c for c in candidates if c.confidence * 100 >= min_confidence]
            pool = confident or candidates
            if pool and all(c.code_like and c.latin and not c.cyrillic for c in pool):
                debug("retrying with eng-only for code-like latin text")
                extra = collect_tesseract(start_tesseract(variants, "eng", work))
                for candidate in extra:
                    if candidate.confidence < 0.60:
                        continue
                    candidate.source = f"eng:{candidate.source}"
                    candidates.append(candidate)

        if DEBUG:
            for candidate in candidates:
                print(
                    f"candidate {candidate.source:<28} conf={candidate.confidence:.3f} "
                    f"chars={candidate.chars:<4} code={int(candidate.code_like)} "
                    f"text={candidate.text[:80]!r}",
                    file=sys.stderr,
                )

        if not candidates:
            print("OCR: no OCR engine produced output", file=sys.stderr)
            return 1

        # Low-confidence candidates are only a last resort.  They are never
        # assigned a score of zero: that old behaviour made a confidently wrong
        # candidate win by default.
        confident = [candidate for candidate in candidates if candidate.confidence * 100 >= min_confidence]
        best = choose(confident or candidates, languages)
        if best is None:
            debug("no candidate met the minimum character count")
            return 2

        if DEBUG:
            elapsed = time.monotonic() - started
            print(f"selected {best.source} conf={best.confidence:.3f} in {elapsed:.2f}s", file=sys.stderr)

        if not best.text.strip():
            return 2
        sys.stdout.write(best.text)
        return 0


DEBUG = False
MIN_CHARS = 1

if __name__ == "__main__":
    raise SystemExit(main())
