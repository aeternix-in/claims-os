"""Word boxes: values located on the page, Aadhaar never stored in the boxes either."""
from app import boxes, intake
from tests.bundle import _pdf


def test_text_layer_fields_get_boxes():
    data = _pdf(["FINAL BILL", "Patient Name: Ravi Kumar", "UHID: UH300100", "Grand Total: Rs 81,300"])
    r = intake.read_document(data, "application/pdf")
    by = {f.name: f for f in r.fields}
    b = by["patient_name"].bbox
    assert b and 0 < b[0] < b[2] < 1 and 0 < b[1] < b[3] < 1
    assert by["uhid"].bbox[1] > b[1]                         # next line down
    assert by["total_amount"].bbox                            # "81300" matches the printed "81,300"


def test_locate_needs_the_whole_value_in_order():
    w = [("Ravi", .1, .1, .2, .12), ("Kumar", .21, .1, .3, .12), ("Sharma", .31, .1, .4, .12)]
    assert boxes.locate(w, "Ravi Kumar") == [.1, .1, .3, .12]
    assert boxes.locate(w, "Kumar Ravi") is None
    assert boxes.locate(w, "") is None


def test_aadhaar_masked_in_word_boxes():
    data = _pdf(["GOVERNMENT OF INDIA", "Aadhaar", "Name: Ravi Kumar", "4991 8802 3710"])
    r = intake.read_document(data, "application/pdf")
    text = " ".join(w[0] for page in r.words for w in page)
    assert "4991" not in text and "8802" not in text and "3710" not in text      # an ID card keeps no numbers
    data = _pdf(["DISCHARGE SUMMARY", "Patient Name: Ravi Kumar", "Aadhaar 4991 8802 3710", "UTR: 2345 6789 0124"])
    r = intake.read_document(data, "application/pdf")
    words = [w[0] for w in r.words[0]]
    assert "4991" not in words and "3710" in words            # last four kept
    assert "2345" in words                                     # a reference number after UTR is not an Aadhaar


def test_repeated_value_boxed_where_the_label_is():
    data = _pdf(["ADMISSION NOTE", "Date: 16/07/2026", "Patient Name: Anita Gupta", "Date of Admission: 16/07/2026"])
    r = intake.read_document(data, "application/pdf")
    adm = next(f for f in r.fields if f.name == "admission_date")
    name = next(f for f in r.fields if f.name == "patient_name")
    assert adm.bbox[1] > name.bbox[1]                           # the admission line, below the name, not the top date
