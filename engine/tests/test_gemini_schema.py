"""Gemini refuses JSON-schema type lists; the gateway translates them before sending."""
from app.gateway import GeminiProvider
from app.tracking import LETTER_SCHEMA


def test_type_lists_become_nullable():
    out = GeminiProvider.gemini_schema(LETTER_SCHEMA)
    claimed = out["properties"]["claimed"]
    assert claimed == {"type": "number", "nullable": True}
    assert out["properties"]["utr"] == {"type": "string", "nullable": True}
    assert out["properties"]["kind"]["type"] == "string"
    assert out["properties"]["deductions"]["items"]["properties"]["amount"] == {"type": "number"}

    def no_lists(n):
        if isinstance(n, dict):
            assert not isinstance(n.get("type"), list)
            for v in n.values():
                no_lists(v)
        elif isinstance(n, list):
            for v in n:
                no_lists(v)
    no_lists(out)
    assert LETTER_SCHEMA["properties"]["claimed"]["type"] == ["number", "null"]   # the original is left alone
