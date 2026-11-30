"""Privacy guardrails (29 Nov architecture, section 18).

- Aadhaar numbers are masked to the last 4 digits in every page text the engine stores, and on page images
  before they go to a model. The number is never stored as text.
- Logs carry ids, never names, numbers or page text: a logging filter masks identifiers and drops the
  DETAIL part of database errors (which repeats row values).
- Error strings the engine stores (bridge errors, gateway errors) go through `scrub_error`.

Original files are kept byte-for-byte in private storage (they are the evidence); see README for the
open decision on storing a redacted copy of ID proofs instead.
"""
from __future__ import annotations

import io
import logging
import re

# Verhoeff: every Aadhaar ends in a Verhoeff check digit; a random 12-digit number passes 1 time in 10.
_VD = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6], [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
       [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1], [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
       [8, 7, 6, 5, 9, 3, 2, 1, 0, 4], [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_VP = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2], [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
       [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1], [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def verhoeff_ok(num: str) -> bool:
    c = 0
    for i, d in enumerate(reversed(num)):
        c = _VD[c][_VP[i % 8][int(d)]]
    return c == 0


AADHAAR_RX = re.compile(r"(?<![\w-])([2-9]\d{3})[ -]?(\d{4})[ -]?(\d{4})(?![\w-])")
# words that mark a 12-digit number as a payment or claim reference, never an Aadhaar
REF_WORDS = re.compile(r"(utr|rrn|ref(erence)?|txn|transaction|neft|imps|rtgs|cheque|chq|claim|ccn|al|bill)"
                       r"\W{0,4}(no|num(ber)?|id)?\.?\W{0,6}$", re.I)
AADHAAR_CONTEXT = re.compile(r"aadhaa?r|unique identification|\buidai\b|\bvid\b", re.I)


def mask_aadhaar(text: str, *, id_proof: bool = False) -> tuple[str, int]:
    """Mask Aadhaar numbers to XXXX XXXX 1234. On an ID proof (or a page that says Aadhaar) any 12-digit
    group is masked even if OCR broke the checksum. Payment references are left alone."""
    if not text:
        return text, 0
    strict = not (id_proof or AADHAAR_CONTEXT.search(text))
    n = 0

    def sub(m):
        nonlocal n
        digits = "".join(m.groups())
        if REF_WORDS.search(text[max(0, m.start() - 24):m.start()]):
            return m.group(0)
        if strict and not verhoeff_ok(digits):
            return m.group(0)
        n += 1
        return f"XXXX XXXX {m.group(3)}"
    return AADHAAR_RX.sub(sub, text), n


def redact_aadhaar_image(data: bytes, mime: str = "image/png") -> tuple[bytes, int]:
    """Black out the first 8 digits of any Aadhaar-shaped number on a page image (word boxes from Tesseract).
    Returns (png bytes, boxes drawn). On any error returns the input unchanged with -1 (caller decides)."""
    try:
        import pytesseract
        from PIL import Image, ImageDraw
        img = Image.open(io.BytesIO(data)).convert("RGB")
        d = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        words = [(d["text"][i].strip(), d["left"][i], d["top"][i], d["width"][i], d["height"][i],
                  (d["block_num"][i], d["par_num"][i], d["line_num"][i])) for i in range(len(d["text"])) if d["text"][i].strip()]
        boxes = []
        for i in range(len(words) - 2):
            a, b, c = words[i], words[i + 1], words[i + 2]
            if a[5] == b[5] == c[5] and all(re.fullmatch(r"\d{4}", w[0]) for w in (a, b, c)) and a[0][0] in "23456789":
                boxes += [a, b]
        for w in words:                    # also unspaced 12-digit tokens
            if re.fullmatch(r"[2-9]\d{11}", w[0]):
                boxes.append((w[0], w[1], w[2], int(w[3] * 8 / 12), w[4], w[5]))
        if not boxes:
            return data, 0
        draw = ImageDraw.Draw(img)
        for _, x, y, wd, ht, _ in boxes:
            draw.rectangle([x - 2, y - 2, x + wd + 2, y + ht + 2], fill="black")
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue(), len(boxes)
    except Exception:
        return data, -1


# ---------------------------------------------------------------- logs
_PHONE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")


def scrub(text: str) -> str:
    if not text:
        return text
    text = re.split(r"\n?DETAIL:", text, maxsplit=1)[0]      # database errors repeat the failing row's values
    text, _ = mask_aadhaar(text)
    text = _PHONE.sub("[phone]", text)
    text = _EMAIL.sub("[email]", text)
    return _PAN.sub("[pan]", text)


def scrub_error(e: BaseException | str) -> str:
    s = e if isinstance(e, str) else f"{type(e).__name__}: {e}"
    return scrub(s)[:500]


class ScrubFilter(logging.Filter):
    """Attached to every handler: messages and exception text are scrubbed before they are written."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg, record.args = scrub(msg), ()
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = scrub("".join(logging.Formatter().formatException(record.exc_info)))
            record.exc_info = None
        return True


def install_log_filter() -> None:
    f = ScrubFilter()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "aeternix", "aeternix.bridge"):
        lg = logging.getLogger(name)
        lg.addFilter(f)
        for h in lg.handlers:
            h.addFilter(f)
