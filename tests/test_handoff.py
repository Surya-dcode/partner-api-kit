from pathlib import Path

from partner_api_kit import handoff
from partner_api_kit.webhooks import verify

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "HANDOFF.md"


def test_checked_in_handoff_doc_is_current():
    assert DOC.read_text() == handoff.generate(), "Run: partner-api-kit handoff"


def test_every_sample_in_the_doc_equals_a_live_response():
    """Parse the doc, send its requests (as written) to a fresh app, compare the answers."""
    text = DOC.read_text()
    samples = handoff.parse_samples(text)
    assert len(samples) == sum(1 for kind, _, _ in handoff.SCENARIO if kind == "sample")
    run = handoff.run_scenario(requests={n: s["request"] for n, s in samples.items()})
    for name, sample in samples.items():
        live = run.samples[name]
        assert live.status == sample["status"], name
        assert live.response == sample["response"], name
        assert live.response_headers == sample["response_headers"], name
    delivery = handoff.parse_delivery(text)
    assert run.deliveries[-1] == delivery


def test_doc_delivery_verifies_with_the_doc_secret():
    text = DOC.read_text()
    delivery = handoff.parse_delivery(text)
    secret = text.split("signed with the demo secret `")[1].split("`")[0]
    header = delivery["headers"]["Webhook-Signature"]
    t = int(header.split(",")[0][2:])
    verify(secret, header, delivery["body"].encode(), now=t)


def test_doc_lists_every_error_code_and_has_no_real_keys():
    from partner_api_kit.errors import ERRORS

    text = DOC.read_text()
    for code in ERRORS:
        assert f"`{code}`" in text
    assert "pak_" not in text.replace("pak_<key id>_<secret>", "").replace("`pak_` plus", "")
