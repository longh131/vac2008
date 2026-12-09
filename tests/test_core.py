from datetime import datetime

from app.services import guess_category, is_member, preview_draft
from sources.austin import attach_contact, parse_listing
from sources.florida import find_records, normalize
from sources.types import RawNotice


def test_preview_hides_email():
    text = "Hello buyer@city.gov\nCall 512-555-0199 tomorrow\nMore secret lines"
    shown = preview_draft(text)
    assert "buyer@city.gov" not in shown
    assert "512-555-0199" not in shown
    assert "More secret" not in shown


def test_membership_window():
    assert is_member("active", None)
    assert is_member("canceled", datetime(2099, 1, 1))
    assert not is_member("past_due", datetime(2099, 1, 1))
    assert not is_member("canceled", datetime(2000, 1, 1))


def test_category():
    assert guess_category("nightly janitorial service") == "Cleaning & Janitorial"


def test_florida_nested_json():
    payload = {"page": {"content": [{
        "advertisementId": 42,
        "title": "Park restroom plumbing repair",
        "status": "OPEN",
        "type": "Invitation to Bid",
        "agency": "City of Gainesville",
        "closeDate": "2026-12-01T15:00:00Z",
        "descriptionText": "<p>Replace two flush valves.&nbsp;Today.</p>",
        "contactEmail": "bids@gainesville.example",
    }]}}
    found = []
    find_records(payload, found)
    notice = normalize(found[0])
    assert notice is not None
    assert notice.state == "FL"
    assert notice.external_id == "42"
    assert notice.contact_email == "bids@gainesville.example"
    assert notice.description == "Replace two flush valves. Today."


def test_florida_award_is_closed_even_when_portal_end_is_later():
    notice = normalize({
        "advertisementId": 16616,
        "title": "Bennett Lochinvar Boiler #2 Replacement",
        "status": "OPEN",
        "type": "Invitation to Bid",
        "closeDate": "2027-02-01T20:00:00.000+00:00",
        "responseDate": "2026-08-27T19:00:00.000+00:00",
        "docs": [{"fileName": "ITB-27-002B- Notice of Intent to Award.pdf"}],
    })
    assert notice.closed is True
    assert notice.deadline_at == datetime(2026, 8, 27, 19, 0)
    assert "Aug 27, 2026, 3:00 PM ET" in notice.facts


def test_florida_bid_due_is_response_date_not_portal_end():
    notice = normalize({
        "advertisementId": 99,
        "title": "Park restroom plumbing repair",
        "status": "OPEN",
        "type": "Invitation to Bid",
        "closeDate": "2026-12-28T20:30:00.000+00:00",
        "responseDate": "2026-12-14T19:30:00.000+00:00",
    })
    assert notice.closed is False
    assert notice.deadline_at == datetime(2026, 12, 14, 19, 30)
    assert notice.deadline_text == "Dec 14, 2026, 2:30 PM ET"


def test_florida_citrus_missed_site_visit_is_closed():
    notice = normalize({
        "advertisementId": 17277,
        "title": "Citrus CHD Janitorial Services",
        "status": "OPEN",
        "type": "Invitation to Bid",
        "agencyAdNumber": "DOH26-007",
        "closeDate": "2026-12-28T20:30:00.000+00:00",
        "responseDate": "2026-12-14T19:30:00.000+00:00",
        "docs": [{"fileName": "DOH26-007 ITB Addendum 5.pdf"}],
    })
    assert notice.closed is True
    assert notice.deadline_at == datetime(2026, 12, 14, 19, 30)
    assert notice.deadline_text == "Dec 14, 2026, 2:30 PM ET"
    assert "mandatory site visit" in notice.facts
    assert "makeup" in notice.facts
    assert "Addendum 5" in notice.facts


def test_austin_html():
    html = """
    <div class="well parent">
      <div class="td-space-left clearfix child">
        <strong><a href="solicitation_details.cfm?sid=142008">IFB 6100 CLMC1105</a></strong>
        <div>Due Date: <strong>12/03/2026 at  2PM</strong></div>
        <strong>Duct bank repair</strong>
        <br />Furnish labor and materials for a small duct bank repair.
      </div>
    </div>
    <div class="well parent">
      <div class="td-space-left clearfix child">
        <strong><a href="solicitation_details.cfm?sid=144241">RFQS 6100 CLMP397</a></strong>
        <div>Due Date: <strong>12/01/2026 at  2PM</strong></div>
        <strong>Staff augmentation</strong>
        <br />Staff augmentation for engineering.
      </div>
    </div>
    """
    rows = parse_listing(html)
    assert len(rows) == 2
    assert rows[0].state == "TX"
    assert rows[0].external_id == "IFB 6100 CLMC1105"
    assert rows[0].title == "Duct bank repair"
    assert rows[0].deadline_at == datetime(2026, 12, 3, 14, 0)
    assert "duct bank" in rows[0].description
    assert "sid=142008" in rows[0].source_url


def test_paypal_status_map():
    from app.paypal import membership_status

    assert membership_status("ACTIVE") == "active"
    assert membership_status("CANCELLED") == "canceled"
    assert membership_status("APPROVED") == "expired"


def test_austin_contact_block():
    from sources.types import RawNotice

    class Fake:
        status_code = 200
        text = """
        <th>Solicitation Specific<br> Questions:</th>
        <td>Jacqueline Nunez<br>(512) 978-1345<br>jackie.nunez@austintexas.gov</td>
        <td>Lisa Barney<br>smbrcompliancedocuments@austintexas.gov</td>
        """

        def get(self, url, timeout=25):
            return self

    notice = RawNotice("austin_tx", "IFB 1", "https://example.com/solicitation_details.cfm?sid=1", "TX", "City of Austin", "Gas monitors", "Lease detectors.", None, "Dec 1")
    attach_contact(Fake(), notice)
    assert notice.contact_name == "Jacqueline Nunez"
    assert notice.contact_email == "jackie.nunez@austintexas.gov"
    assert "978" in notice.contact_phone


def test_big_jobs_score_lower_than_repairs():
    from app.ai import fallback_card
    big = RawNotice("x", "1", "https://example.com", "FL", "State", "Statewide roof repair", "A statewide contract.", None, "Dec 1")
    small = RawNotice("x", "2", "https://example.com", "TX", "City", "Roof repair", "Local repair.", None, "Dec 1")
    assert fallback_card(big)["fit_score"] < fallback_card(small)["fit_score"]


def test_fallback_does_not_invent_budget():
    from app.ai import fallback_card
    notice = RawNotice("x", "1", "https://example.com", "TX", "City", "Mow three parks", "Local crew, no bond.", None, "Dec 1")
    card = fallback_card(notice)
    assert card["estimated_budget"] == "Not Disclosed"
    assert "[Your Company]" in card["bid_email_draft"]


def test_login_email_rejects_rfc_junk():
    from app.mailer import canonical_email, valid_login_email

    assert valid_login_email("owner@example.com")
    assert valid_login_email("pat.smith@poshmaid.com")
    assert not valid_login_email("greg.or.y..br.ownlee@gmail.com")
    assert not valid_login_email(".lead@gmail.com")
    assert not valid_login_email("trail.@gmail.com")
    assert not valid_login_email("nobody@localhost")
    assert not valid_login_email("a@" + "x" * 250 + ".com")
    assert canonical_email("ovil.i.bir9.3.0@gmail.com") == "ovilibir930@gmail.com"
    assert canonical_email("l.u.t.e.f.as.a.m.ud8.0@googlemail.com") == "lutefasamud80@gmail.com"
    assert canonical_email("owner+tag@gmail.com") == "owner@gmail.com"
    assert canonical_email("pat.smith@poshmaid.com") == "pat.smith@poshmaid.com"


def test_send_mail_refuses_non_ssl_port(monkeypatch):
    import app.mailer as mailer

    monkeypatch.setattr(mailer.settings, "smtp_host", "smtp.qiye.aliyun.com")
    monkeypatch.setattr(mailer.settings, "smtp_port", 587)
    assert mailer.send_mail("owner@example.com", "s", "b") == "smtp-not-configured"


def test_smtp_5xx_is_blocked_and_450_is_tempfail():
    from app.mailer import classify_smtp

    assert classify_smtp(552) == "blocked"
    assert classify_smtp(553) == "blocked"
    assert classify_smtp(554) == "blocked"
    assert classify_smtp(450) == "tempfail"
    assert classify_smtp(None) == "error"


def test_sign_in_headers_keep_url_intact():
    from app.mailer import _build_message

    link = "https://vac2008.com/auth/verify?token=" + ("Ab_12-" * 20)
    message = _build_message(
        "owner@example.com",
        "Your Vendor Access Club sign-in link",
        "Sign in with this link. It expires in 30 minutes.\n\n" + link + "\n",
        None,
    )
    raw = message.as_string()
    assert "Date:" in raw
    assert "Message-ID:" in raw
    assert "Reply-To:" in raw
    assert "Vendor Access Club" in raw
    assert link in raw
