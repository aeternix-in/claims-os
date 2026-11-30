"""Where on the page a value was read (29 Nov architecture, section 7: every field keeps its page and box).

Word boxes come from the text layer (poppler's `pdftotext -bbox`, already needed for OCR) or from Tesseract for
scans and photos. Boxes are stored normalised to 0..1 of the page, top-left origin, so any rendering size works.
A field's box is the union of the consecutive words that spell its value; no match, no box (never a guess).
"""
from __future__ import annotations

import html
import io
import os
import re
import subprocess
import tempfile

Word = tuple[str, float, float, float, float]          # text, x0, y0, x1, y1 (0..1)


def pdf_words(data: bytes) -> list[list[Word]]:
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.pdf")
        open(src, "wb").write(data)
        try:
            out = subprocess.run(["pdftotext", "-bbox", src, "-"], capture_output=True, timeout=60, check=True).stdout.decode("utf-8", "replace")
        except (subprocess.SubprocessError, FileNotFoundError):
            return []
    pages: list[list[Word]] = []
    for pm in re.finditer(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', out, re.S):
        w, h = float(pm.group(1)), float(pm.group(2))
        pages.append([(html.unescape(m.group(5)), float(m.group(1)) / w, float(m.group(2)) / h, float(m.group(3)) / w, float(m.group(4)) / h)
                      for m in re.finditer(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', pm.group(3))])
    return pages


def image_words(img) -> list[Word]:
    import pytesseract
    d = pytesseract.image_to_data(img, lang="eng", output_type=pytesseract.Output.DICT)
    W, H = img.size
    return [(t, d["left"][i] / W, d["top"][i] / H, (d["left"][i] + d["width"][i]) / W, (d["top"][i] + d["height"][i]) / H)
            for i, t in enumerate(d["text"]) if t.strip() and float(d["conf"][i]) >= 0]


def _tok(s: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t]


def locate(words: list[Word], value: str, before: str | None = None) -> list[float] | None:
    """Box of the value on the page. The same value can appear twice (a date at the top and as the admission date):
    `before` is the text just before the value where the reader found it, and the occurrence preceded by those
    words wins; otherwise the first."""
    if before:
        prev = _tok(before)[-3:]
        if prev:
            hits = _all(words, value)
            for idx in hits:
                ahead = [t for w in words[max(0, idx[0] - 4):idx[0]] for t in _tok(w[0])][-len(prev):]
                if ahead == prev:
                    return _union([words[i] for i in idx])
    return _first(words, value)


def _all(words: list[Word], value: str) -> list[list[int]]:
    want = _tok(value)
    flat = [(t, i) for i, w in enumerate(words) for t in _tok(w[0])]
    n = len(want)
    out = []
    for s in range(len(flat) - n + 1) if want else []:
        if [t for t, _ in flat[s:s + n]] == want:
            out.append(sorted({i for _, i in flat[s:s + n]}))
    return out


def _first(words: list[Word], value: str) -> list[float] | None:
    want = _tok(value)
    if not want or not words:
        return None
    flat: list[tuple[str, int]] = []              # (token, word index)
    for i, w in enumerate(words):
        for t in _tok(w[0]):
            flat.append((t, i))
    n = len(want)
    for s in range(len(flat) - n + 1):
        if [t for t, _ in flat[s:s + n]] == want:
            idx = sorted({i for _, i in flat[s:s + n]})
            sel = [words[i] for i in idx]
            return _union(sel)
    # values normalised by the reader ("81,300" -> "81300", "Rs 81,300"): match on letters and digits only
    target = "".join(want)
    for i in range(len(words)):
        acc = ""
        for j in range(i, min(i + 6, len(words))):
            acc += "".join(_tok(words[j][0]))
            if acc == target or (j == i and acc.endswith(target) and len(target) >= 4 and not acc[: -len(target)].isdigit()):
                return _union(words[i:j + 1])
            if not target.startswith(acc):
                break
    return None


def _union(sel: list[Word]) -> list[float]:
    return [round(min(w[1] for w in sel), 4), round(min(w[2] for w in sel), 4),
            round(max(w[3] for w in sel), 4), round(max(w[4] for w in sel), 4)]


def render_page(data: bytes, mime: str, page: int, dpi: int = 110) -> bytes:
    """One page as PNG for the console (PDF via pdftoppm; images returned as PNG)."""
    if mime == "application/pdf" or data[:5] == b"%PDF-":
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.pdf")
            open(src, "wb").write(data)
            subprocess.run(["pdftoppm", "-r", str(dpi), "-f", str(page), "-l", str(page), "-png", "-singlefile", src,
                            os.path.join(td, "p")], check=True, capture_output=True, timeout=60)
            return open(os.path.join(td, "p.png"), "rb").read()
    from PIL import Image
    out = io.BytesIO()
    Image.open(io.BytesIO(data)).save(out, "PNG")
    return out.getvalue()


def mask_words(words: list[Word], id_proof: bool = False) -> list[Word]:
    """Word boxes are stored, so they get the same Aadhaar rule as page text: an ID card keeps no numbers at all;
    elsewhere a 4+4+4 digit run that is a valid Aadhaar (and not a UTR / claim reference) keeps only its last four."""
    from .privacy import REF_WORDS, verhoeff_ok
    out = list(words)
    for i in range(len(out) - 2):
        a, b, c = (out[i][0], out[i + 1][0], out[i + 2][0])
        if all(re.fullmatch(r"\d{4}", x) for x in (a, b, c)) and a[0] in "23456789" and verhoeff_ok(a + b + c):
            before = " ".join(w[0] for w in out[max(0, i - 4):i])
            if id_proof or not REF_WORDS.search(before):
                out[i] = ("XXXX",) + out[i][1:]
                out[i + 1] = ("XXXX",) + out[i + 1][1:]
    if id_proof:
        out = [(re.sub(r"\d", "X", w[0]),) + w[1:] if re.search(r"\d{4}", w[0]) else w for w in out]
    return out
