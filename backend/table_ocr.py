"""Read ruled tables with stacked Mfg/Expiry and MRP/PTR/PTS/Qty columns.

Coordinates come from the photographed rules. Unsupported layouts return no
evidence. The original page and the model's answer are never edited here.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
from functools import lru_cache
from statistics import median

from PIL import Image, ImageFilter

from backend.validation import MONTH_YEAR


def _lines(image, x, radius):
    """Locate long, nearly horizontal rules crossing x, allowing camera tilt."""
    strip = image.crop((x-radius, 0, x+radius, image.height)).point(lambda v: 255 if v < 125 else 0)
    strip = strip.filter(ImageFilter.MaxFilter(3))
    offsets = int(radius * .15)
    hits = set()
    for dy in range(-offsets, offsets + 1):
        flat = strip.transform(strip.size, Image.Transform.AFFINE, (1, 0, 0, dy/radius, 1, -dy))
        scores = flat.resize((1, strip.height), Image.Resampling.BOX).tobytes()
        hits.update(y for y, score in enumerate(scores) if score >= 238)

    groups = []
    for y in sorted(hits):
        if not groups or y > groups[-1][-1] + 2:
            groups.append([])
        groups[-1].append(y)
    return [round((g[0]+g[-1])/2) for g in groups if len(g) < 10]


def _verticals(image):
    """Identify a 19-column layout with wide description and manufacturer cells."""
    transposed = image.transpose(Image.Transpose.TRANSPOSE)
    rows = []
    for y in range(40, image.height-40, 25):
        xs = _lines(transposed, y, 36)
        for start in range(len(xs) - 19):
            edges = xs[start:start+20]
            width = edges[-1] - edges[0]
            widths = [(b-a)/width*100 for a, b in zip(edges, edges[1:])]
            if (width > image.width * .45 and min(widths) > 1 and widths[2] > 9
                    and widths[5] > 9 and max(widths[6:]) < 8 and widths[0] < 4 and widths[4] < 4):
                rows.append((y, edges))
                break
    return rows


def _grid(image, rows):
    edges = rows[len(rows)//2][1]
    step = (edges[-1] - edges[0]) / 20
    middle = edges[8]
    low, high = rows[0][0] - step * 1.6, rows[-1][0] + step * 1.6
    ys = [y for y in _lines(image, middle, int(1.5*step)) if low < y < high]
    if not 2 <= len(ys) <= 40 or any(b-a < 9 or b-a > 60 for a, b in zip(ys, ys[1:])):
        return []
    columns = {int(middle+j*step): _lines(image, int(middle+j*step), int(step*1.5))
               for j in range(-10, 11)}

    def trace(y):
        # Follow each separator outwards. Limit jumps onto neighboring text.
        points = {middle: y}
        for sign in (-1, 1):
            last, slope = y, 0
            for j in range(1, 11):
                x = int(middle + step*sign*j)
                target = last + slope
                best = min(columns[x], key=lambda v: abs(v-target), default=target)
                if abs(best-target) > max(5, step*.15):
                    best = target
                slope = max(-step*.12, min(step*.12, best-last))
                points[x] = last = best
        return points

    @lru_cache(maxsize=20)
    def vertical(i):
        slope = median([(v[i]-u[i])/(t-s) for t, v in rows for s, u in rows if t > s] or [0])
        return slope, median([v[i]-slope*t for t, v in rows])

    def point(i, rule):
        slope, intercept = vertical(i)
        y = rule[middle]
        for _ in range(2):
            x = slope*y + intercept
            u, v = sorted(sorted(rule, key=lambda k: abs(k-x))[:2])
            y = rule[u] + (rule[v]-rule[u]) * (x-u)/(v-u)
        return slope*y + intercept, y

    def cell(i, top, bottom):
        tl, bl = point(i, top), point(i, bottom)
        tr, br = point(i+1, top), point(i+1, bottom)
        size = (int((tr[0]-tl[0])*4), int((bl[1]-tl[1])*4))
        if not (18 <= size[0] <= 1600 and 14 <= size[1] <= 300):
            raise ValueError("Unstable grid")
        crop = image.transform(size, Image.Transform.QUAD, tl+bl+br+tr, resample=Image.Resampling.BICUBIC)
        return crop.crop((9, 7, size[0]-8, size[1]-6)).point(lambda v: max(0, min(255, 2*v-55)))

    rules = [trace(y) for y in ys]
    return [{i: cell(i, top, bottom) for i in (6, 8, 9, 10, 11, 12)}
            for top, bottom in zip(rules, rules[1:])]


def _ocr(image, mode=6):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    result = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", str(mode), "tsv"],
                            input=buf.getvalue(), capture_output=True, timeout=15, check=True)
    for line in result.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        word = line.split("\t", 11)
        if len(word) == 12 and word[0] == "5":
            yield int(word[6])+int(word[8])/2, int(word[7])+int(word[9])/2, float(word[10]), word[11].strip()


def _read_cells(rows, fields):
    # Preserve physical row positions even when OCR skips an entire cell.
    end, bounds = 0, {}
    for field in fields:
        start = end + 44
        end = start + max(row[field].width for row in rows) + 44
        bounds[field] = (start, end-44)
    pitch = max(220, max(cell.height for row in rows for cell in row.values())+30)
    board = Image.new("L", (end, len(rows)*pitch), 255)
    for field, (x, _) in bounds.items():
        for j, row in enumerate(rows):
            board.paste(row[field], (x, j*pitch+20))
    result = [{} for _ in rows]
    for x, y, confidence, text in _ocr(board):
        for field, (left, right) in bounds.items():
            if left <= x < right:
                result[int(y//pitch)].setdefault(field, []).append((text, confidence))
                break
    return result


def _consistent(candidates):
    values = {value for value, confidence in candidates if confidence >= 20}
    if len(values) == 1 and (len(candidates) >= 2 or max(c for _, c in candidates) >= 70):
        return values.pop()
    return None


def _extract(rows):
    wide = _read_cells(rows, [6, 8, 9, 10, 11, 12])
    labels = {i: "".join(re.findall("[A-Z]", " ".join(w for w, conf in words if conf >= 45).upper()))
              for i, words in wide[0].items()}
    if (labels.get(11) != "QTY" or "EXP" not in labels.get(6, "") or "MFG" not in labels[6]
            or labels.get(8) != "MRP" or labels.get(9) != "PTR" or labels.get(10) != "PTS"):
        return []
    narrow = _read_cells(rows, [11, 6])
    # A tight pass removes traces of the vertical rules around the quantity.
    tight = _read_cells([{11: r[11].crop((8, 4, r[11].width-8, r[11].height))} for r in rows], [11])
    result = []
    for a, b, c in zip(wide[1:], narrow[1:], tight[1:]):
        quantities, expiries = [], []
        for row in (a, b, c):
            qty = row.get(11, [])
            if len(qty) == 1 and re.fullmatch(r"[0-9]{1,6}", qty[0][0]):
                quantities.append(qty[0])
            dates = row.get(6, [])
            if len(dates) == 2 and all(MONTH_YEAR.fullmatch(value) for value, _ in dates):
                expiries.append(dates[1])
        record = {"invoice_quantity": _consistent(quantities), "expiry_date": _consistent(expiries)}
        for i, key in [(8, "mrp"), (9, "ptr"), (10, "pts")]:
            values = a.get(i, [])
            if len(values) == 1 and values[0][1] >= 85 and re.fullmatch(r"[0-9]+\.[0-9]{2}", values[0][0]):
                record[key] = values[0][0]
        result.append({k: v for k, v in record.items() if v})
    return result


def read_table(path):
    """Optional local readings for a supported layout. Abstain on uncertain geometry."""
    if not shutil.which("tesseract"):
        return []
    try:
        with Image.open(path) as source:
            if source.width < 950 or source.width < source.height:
                return []
            image = source.convert("L")
        verticals = _verticals(image)
        if not verticals:
            return []
        rows = _grid(image, verticals)
        return _extract(rows) if rows else []
    except (ValueError, OSError, subprocess.SubprocessError):
        return []

