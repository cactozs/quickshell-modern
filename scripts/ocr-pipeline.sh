#!/usr/bin/env bash
# Region OCR pipeline: crop -> preprocess variants -> Tesseract candidates -> best text.
#
# usage: ocr-pipeline.sh <image> <crop-geometry> <languages>
#
# <crop-geometry> is ImageMagick syntax (WxH+X+Y) in screenshot pixels. The
# recognized text is printed on stdout.
#
# exit codes:
#   0  text found
#   1  pipeline error (missing tool, unreadable image, ...)
#   2  no text recognized
#
# The region is recognized with several preprocessing variants and several page
# segmentation modes; the candidate with the highest confidence mass wins. A
# single Tesseract pass can be confidently wrong on screenshots (dark themes,
# low contrast, glyphs cut by the selection), so the ensemble is what makes the
# result reliable.
set -uo pipefail

image=${1:-}
geometry=${2:-}
languages=${3:-}

if [[ -z $image || -z $geometry || -z $languages ]]; then
    printf 'usage: %s <image> <crop-geometry> <languages>\n' "${0##*/}" >&2
    exit 1
fi

for tool in magick tesseract; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf '%s is required for OCR\n' "$tool" >&2
        exit 1
    fi
done

# Tunables. The defaults are the values measured on a synthetic screenshot
# corpus (light/dark themes, 10-20px type, low contrast, blur, noise).
scale=${QS_OCR_SCALE:-175}
border=${QS_OCR_BORDER:-20}
margin=${QS_OCR_MARGIN:-6}
min_conf=${QS_OCR_MIN_CONF:-55}
min_chars=${QS_OCR_MIN_CHARS:-8}
debug=${QS_OCR_DEBUG:-0}

case $scale$border$margin$min_conf$min_chars in
    *[!0-9]*)
        printf 'QS_OCR_SCALE, QS_OCR_BORDER, QS_OCR_MARGIN, QS_OCR_MIN_CONF and QS_OCR_MIN_CHARS must be integers\n' >&2
        exit 1
        ;;
esac

tmp=$(mktemp -d) || {
    printf 'could not create a temporary directory\n' >&2
    exit 1
}
trap 'rm -rf "$tmp"' EXIT

# --- crop -------------------------------------------------------------------
# The selection is expanded by a few pixels: a glyph that the user cut in half
# stays half cut forever, and losing the first or last character is by far the
# most common OCR mistake.
read -r canvas_w canvas_h <<<"$(magick "$image" -format '%w %h' info: 2>/dev/null)"
if [[ -z ${canvas_w:-} || -z ${canvas_h:-} ]]; then
    printf 'could not read the image %s\n' "$image" >&2
    exit 1
fi

geometry=$(awk -v g="$geometry" -v m="$margin" -v cw="$canvas_w" -v ch="$canvas_h" 'BEGIN {
    split(g, p, "+")
    split(p[1], s, "x")
    w = s[1] + 2 * m
    h = s[2] + 2 * m
    x = p[2] - m
    y = p[3] - m
    if (x < 0) { w += x; x = 0 }
    if (y < 0) { h += y; y = 0 }
    if (x + w > cw) w = cw - x
    if (y + h > ch) h = ch - y
    if (w < 1 || h < 1) exit 1
    printf "%dx%d+%d+%d", w, h, x, y
}') || {
    printf 'invalid crop geometry %s\n' "$geometry" >&2
    exit 1
}

magick "$image" -crop "$geometry" +repage "$tmp/crop.png" 2>/dev/null || {
    printf 'could not crop the image\n' >&2
    exit 1
}

# --- preprocessing variants --------------------------------------------------
# Every variant starts from the crop: Tesseract expects dark text on a light
# background, so the inverted variant carries the dark themes, and the plain
# one carries the rest.
resize=(-resize "${scale}%" -bordercolor white -border "$border")
magick "$tmp/crop.png" -colorspace Gray "${resize[@]}" "$tmp/gray.png" 2>/dev/null
magick "$tmp/crop.png" -colorspace Gray -normalize "${resize[@]}" "$tmp/norm.png" 2>/dev/null
magick "$tmp/crop.png" -colorspace Gray -negate -normalize "${resize[@]}" "$tmp/inv.png" 2>/dev/null
magick "$tmp/crop.png" -colorspace Gray -normalize "${resize[@]}" -threshold 50% "$tmp/thr.png" 2>/dev/null
magick "$tmp/crop.png" -colorspace Gray -normalize "${resize[@]}" -sharpen 0x1 "$tmp/sharp.png" 2>/dev/null
magick "$tmp/crop.png" "${resize[@]}" "$tmp/color.png" 2>/dev/null

# --- OCR candidates ----------------------------------------------------------
# PSM 6 fits a text block, PSM 11 fits sparse text such as menus and labels.
# Candidates run in parallel; OMP_THREAD_LIMIT keeps Tesseract from spawning
# one OpenMP thread per core for every candidate at once.
export OMP_THREAD_LIMIT=1
candidates="gray:6 norm:6 inv:6 thr:6 sharp:6 color:6 gray:11 norm:11 inv:11"

for candidate in $candidates; do
    name=${candidate%%:*}
    psm=${candidate##*:}
    tesseract "$tmp/$name.png" stdout -l "$languages" --psm "$psm" --oem 1 --dpi 300 \
        tsv >"$tmp/$name-$psm.tsv" 2>"$tmp/$name-$psm.err" &
done
wait

# --- pick the best candidate -------------------------------------------------
# The score is the confidence mass (confidence * word length summed over all
# words). The average confidence alone is a bad metric: a candidate that only
# recognized the first half of the region is very confident about what it did
# read, so the average hides the truncation while the mass exposes it.
best=""
best_score=-1
best_file=""
produced=0

for candidate in $candidates; do
    name=${candidate%%:*}
    psm=${candidate##*:}
    tsv="$tmp/$name-$psm.tsv"
    [[ -s $tsv ]] || continue
    produced=1

    read -r score chars mean <<<"$(awk -F'\t' -v floor="$min_conf" '
        $1 == 5 && $11 >= 0 {
            n += length($12)
            csum += $11
            wsum += $11 * length($12)
            count++
        }
        END {
            mean = count ? csum / count : 0
            s = (count && mean >= floor) ? wsum : 0
            printf "%.4f %d %.2f", s, n, mean
        }' "$tsv")"

    (( chars >= min_chars )) || continue
    if awk -v s="$score" -v b="$best_score" 'BEGIN { exit !(s > b) }'; then
        best_score=$score
        best="$name:$psm"
        best_file=$tsv
    fi

    if [[ $debug == 1 ]]; then
        printf 'candidate %-10s score=%-12s chars=%-5s mean=%s\n' \
            "$candidate" "$score" "$chars" "$mean" >&2
    fi
done

if (( produced == 0 )); then
    for errors in "$tmp"/*.err; do
        [[ -s $errors ]] && cat "$errors" >&2
    done
    printf 'tesseract produced no output\n' >&2
    exit 1
fi

if [[ -z $best ]]; then
    exit 2
fi

# --- text --------------------------------------------------------------------
# The winning TSV already carries every word, its line and its confidence, so
# the text is rebuilt from it instead of running Tesseract a second time.
awk -F'\t' '
    $1 == 5 && $12 != "" {
        key = $3 "/" $4 "/" $5
        if (key != prev) {
            if (prev != "") print line
            line = ""
            prev = key
        }
        line = (line == "" ? $12 : line " " $12)
    }
    END {
        if (prev != "") print line
    }' "$best_file"

exit 0
