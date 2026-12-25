import hashlib
import hmac
import json
import re
import uuid

from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.limits import reset as reset_limits
from app.main import app
from app.models import Opportunity

client = TestClient(app)


def live_notice_id() -> int:
    db = SessionLocal()
    try:
        row = Opportunity(
            source_key="test",
            external_id=f"test-{uuid.uuid4().hex[:10]}",
            source_url="https://example.com/bid",
            state="TX",
            city_or_agency="City of Test",
            category="Cleaning & Janitorial",
            title_raw="Office nightly cleaning",
            title_clean="Office nightly cleaning",
            deadline_at=datetime.utcnow() + timedelta(days=21),
            deadline_text="Jan 1, 2027",
            summary_plain="Clean one small office two nights a week.",
            fit_score=80,
            contact_email="buyer@city.example",
            contact_phone="512-555-0100",
            bid_email_draft="Subject: Bid\n\nHello buyer@city.example\nCall 512-555-0100\nMore secret lines",
            status="active",
            ai_status="ok",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def test_home_hides_expired_sample():
    page = client.get("/")
    assert page.status_code == 200
    assert "Expired sample" not in page.text
    assert "purchasing@" not in page.text
    assert "Replace the library" not in page.text
    assert "Nightly cleaning for a small county office" not in page.text
    assert "Florida" in page.text
    assert "Texas" in page.text
    texas = client.get("/?state=TX")
    assert texas.status_code == 200
    assert "Texas" in texas.text


def test_sitemap_lists_real_bids():
    page = client.get("/sitemap.xml")
    assert page.status_code == 200
    assert "sample" not in page.text
    item_id = live_notice_id()
    listed = client.get("/sitemap.xml")
    assert f"/opportunities/{item_id}" in listed.text


def test_paywall_then_member_unlock(monkeypatch):
    reset_limits()
    monkeypatch.setattr("app.main.send_mail", lambda *args, **kwargs: "smtp-not-configured")
    item_id = live_notice_id()
    locked = client.get(f"/opportunities/{item_id}")
    assert "Original posting" not in locked.text
    assert "Unlock for $" in locked.text

    page = client.post("/login", data={"email": "owner@example.com"})
    token = re.search(r"/auth/verify\?token=([^\"']+)", page.text).group(1)
    assert client.get(f"/auth/verify?token={token}", follow_redirects=False).status_code == 303

    client.post("/admin/login", data={"password": "replace-me"})
    user_id = re.search(r"/admin/members/(\d+)", client.get("/admin?tab=members").text)
    assert user_id
    client.post(f"/admin/members/{user_id.group(1)}", data={"status": "active"})
    opened = client.get(f"/opportunities/{item_id}")
    assert "Original posting" in opened.text


def test_paypal_webhook_rejects_missing_signature():
    denied = client.post("/webhooks/paypal", content=b"{}")
    assert denied.status_code == 400


def test_webhook_rejects_bad_signature():
    body = json.dumps({"data": {"id": "1", "attributes": {"user_email": "a@b.com", "status": "active"}}}).encode()
    denied = client.post("/webhooks/lemonsqueezy", content=body, headers={"x-signature": "nope"})
    assert denied.status_code == 400
    secret = "replace-me"
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    # The example secret is treated as unset, so a valid-looking signature still waits for a real secret.
    waiting = client.post("/webhooks/lemonsqueezy", content=body, headers={"x-signature": signature})
    assert waiting.status_code == 400


def test_login_rejects_consecutive_dots(monkeypatch):
    reset_limits()
    sent = []
    monkeypatch.setattr("app.main.send_mail", lambda *args, **kwargs: sent.append(args) or "sent")
    page = client.post("/login", data={"email": "greg.or.y..br.ownlee@gmail.com"})
    assert page.status_code == 200
    assert "Enter a real email address" in page.text
    assert sent == []


def test_login_reuses_link_within_fifteen_minutes(monkeypatch):
    reset_limits()
    sent = []
    monkeypatch.setattr("app.main.send_mail", lambda *args, **kwargs: sent.append(1) or "smtp-not-configured")
    email = f"reuse-{uuid.uuid4().hex[:12]}@example.com"
    first = client.post("/login", data={"email": email})
    second = client.post("/login", data={"email": email})
    assert len(sent) == 1
    assert first.text.count("/auth/verify?token=") >= 1
    assert second.text.count("/auth/verify?token=") >= 1


def test_login_gmail_dots_reuse_the_same_mailbox(monkeypatch):
    reset_limits()
    sent = []
    monkeypatch.setattr("app.main.send_mail", lambda *args, **kwargs: sent.append(args[0]) or "smtp-not-configured")
    first = client.post("/login", data={"email": "ovil.i.bir9.3.0@gmail.com"})
    second = client.post("/login", data={"email": "ovilibir930@gmail.com"})
    assert sent == ["ovilibir930@gmail.com"]
    assert first.text.count("/auth/verify?token=") >= 1
    assert second.text.count("/auth/verify?token=") >= 1


def test_login_ip_limit(monkeypatch):
    reset_limits()
    monkeypatch.setattr("app.main.send_mail", lambda *args, **kwargs: "smtp-not-configured")
    for index in range(5):
        page = client.post("/login", data={"email": f"limit{index}@example.com"})
        assert "Too many sign-in attempts" not in page.text
    blocked = client.post("/login", data={"email": "limit5@example.com"})
    assert "Too many sign-in attempts" in blocked.text
