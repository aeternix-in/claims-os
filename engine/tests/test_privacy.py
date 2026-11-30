"""Privacy guardrails: Aadhaar masking (text and image), log scrubbing. No network, no database."""
import io
import logging
import os

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

from app import privacy as pv  # noqa: E402
from app.intake import read_document  # noqa: E402


def test_valid_aadhaar_is_masked_to_last_four():
    t, n = pv.mask_aadhaar("Name: Ravi Kumar  Aadhaar: 4991 8802 3710  DOB 01/01/1980")
    assert n == 1 and "4991" not in t and "8802" not in t and "XXXX XXXX 3710" in t


def test_on_an_id_proof_any_twelve_digit_group_is_masked():
    # OCR misread one digit, so the checksum fails; on an ID proof it is masked anyway
    assert pv.mask_aadhaar("4991 8802 3711", id_proof=True)[1] == 1
    assert pv.mask_aadhaar("Unique Identification Authority of India 4991 8802 3711")[1] == 1
    assert pv.mask_aadhaar("number 4991 8802 3711")[1] == 0        # no context, bad checksum: not an Aadhaar


def test_payment_references_survive():
    for t in ["UTR 636201379845", "NEFT ref no: 499188023710", "Claim No. 499188023710"]:
        assert pv.mask_aadhaar(t, id_proof=True) == (t, 0)


def test_ingestion_never_keeps_the_number():
    r = read_document(b"Government of India\nAadhaar\nName: Ravi Kumar\n4991 8802 3710\n", "text/plain")
    assert "4991 8802" not in "\n".join(r.pages) and "XXXX XXXX 3710" in "\n".join(r.pages)


def test_scrub_drops_db_row_values_and_masks_identifiers():
    e = 'NotNullViolation: null value in column "x"\nDETAIL:  Failing row contains (Ravi Kumar, 9876543210, ...)'
    s = pv.scrub_error(e)
    assert "Ravi Kumar" not in s and "DETAIL" not in s and s.startswith("NotNullViolation")
    assert pv.scrub("call 9876543210 or a@b.in, PAN ABCDE1234F") == "call [phone] or [email], PAN [pan]"


def test_log_filter_scrubs_messages_and_tracebacks():
    buf = io.StringIO()
    lg = logging.getLogger("aeternix.test")
    h = logging.StreamHandler(buf)
    h.addFilter(pv.ScrubFilter())
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    lg.info("patient phone %s aadhaar %s", "9876543210", "4991 8802 3710")
    try:
        raise ValueError("bad row\nDETAIL: Failing row contains (Ravi Kumar)")
    except ValueError:
        lg.exception("bridge failed")
    out = buf.getvalue()
    assert "9876543210" not in out and "4991 8802" not in out and "Ravi Kumar" not in out
    lg.removeHandler(h)


def test_aadhaar_on_a_page_image_is_blacked_out():
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=48)
    except TypeError:
        import pytest
        pytest.skip("Pillow too old for a sized default font")
    img = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(img).text((40, 60), "4991 8802 3710", fill="black", font=font)
    buf = io.BytesIO(); img.save(buf, format="PNG")
    out, n = pv.redact_aadhaar_image(buf.getvalue())
    assert n >= 2
    import pytesseract
    seen = pytesseract.image_to_string(Image.open(io.BytesIO(out)))
    assert "4991" not in seen and "8802" not in seen and "3710" in seen
