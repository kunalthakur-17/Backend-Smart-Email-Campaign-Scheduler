from datetime import datetime, timezone
import os
from pathlib import Path
import random

# Configure isolated SQLite + eager Celery + console email provider BEFORE importing app
TEST_DB_PATH = Path(__file__).parent / "test_email_scheduler.db"
if TEST_DB_PATH.exists():
    TEST_DB_PATH.unlink()

os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH}"
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "true"
os.environ["EMAIL_PROVIDER"] = "console"
os.environ["JWT_SECRET_KEY"] = "test-secret-key-for-pytest-only-32bytes-minimum"
os.environ["VERIFY_EMAIL_MX_ON_IMPORT"] = "false"

from fastapi.testclient import TestClient  # noqa: E402
import pytest  # noqa: E402

from app.core.security import create_unsubscribe_token  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.services.random_delay import generate_random_schedule  # noqa: E402


@pytest.fixture(autouse=True)
def reset_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client


def _register_and_auth(client: TestClient, email: str = "kunalthakur306@gmail.com") -> dict[str, str]:
    resp = client.post(
        "/auth/register",
        json={"name": "Kunal Thakur", "email": email, "password": "Password123!"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_random_delay_schedule_accumulates_intervals():
    anchor = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    rng = random.Random(42)
    schedule = generate_random_schedule(
        count=5,
        min_delay_seconds=30,
        max_delay_seconds=120,
        start_time=anchor,
        rng=rng,
    )
    assert len(schedule) == 5
    prev_time = anchor
    for interval, scheduled_at in schedule:
        assert 30 <= interval <= 120
        assert (scheduled_at - prev_time).total_seconds() == interval
        prev_time = scheduled_at


def test_auth_and_csv_import_with_validation(client: TestClient):
    headers = _register_and_auth(client)

    group_resp = client.post(
        "/contacts/groups",
        json={"name": "Job Applicants", "description": "Software devs"},
        headers=headers,
    )
    assert group_resp.status_code == 201
    group_id = group_resp.json()["id"]

    csv_content = (
        "name,email\n"
        "Rahul,rahul@example.com\n"
        "Amit,amit@example.com\n"
        "Duplicate,rahul@example.com\n"
        "Bad Email,not-an-email\n"
    )
    import_resp = client.post(
        "/contacts/import",
        headers=headers,
        data={"group_id": str(group_id), "consent_status": "true"},
        files={"file": ("contacts.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert import_resp.status_code == 200, import_resp.text
    data = import_resp.json()
    assert data["imported_count"] == 2
    assert data["duplicate_count"] == 1
    assert data["invalid_count"] == 1
    assert data["invalid_records"][0]["email"] == "not-an-email"


def test_campaign_start_sends_and_logs(client: TestClient):
    headers = _register_and_auth(client)
    group_id = client.post(
        "/contacts/groups", json={"name": "Tech List"}, headers=headers
    ).json()["id"]

    client.post(
        "/contacts",
        json={"name": "Rahul", "email": "rahul@example.com", "group_ids": [group_id]},
        headers=headers,
    )
    client.post(
        "/contacts",
        json={"name": "Priya", "email": "priya@example.com", "group_ids": [group_id]},
        headers=headers,
    )

    camp_resp = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Developer Opportunity",
            "group_id": group_id,
            "sender_email": "kunalthakur306@gmail.com",
            "sender_name": "Kunal Thakur",
            "subject": "Hello {{name}} - Software Role",
            "body_html": "<p>Hello {{name}}, we have an exciting role for you.</p>",
            "min_delay_seconds": 30,
            "max_delay_seconds": 60,
        },
    )
    assert camp_resp.status_code == 201, camp_resp.text
    camp_id = camp_resp.json()["id"]

    start_resp = client.post(f"/campaigns/{camp_id}/start", headers=headers)
    assert start_resp.status_code == 200, start_resp.text
    started = start_resp.json()
    assert started["status"] == "completed"
    assert started["stats"]["total_recipients"] == 2
    assert started["stats"]["sent"] == 2

    logs_resp = client.get(f"/campaigns/{camp_id}/logs", headers=headers)
    assert logs_resp.status_code == 200
    logs = logs_resp.json()
    assert len(logs) == 2
    assert all(log["scheduled_status"] == "sent" for log in logs)
    assert all(log["provider"] == "console" for log in logs)
    assert all(30 <= log["delay_seconds"] <= 60 for log in logs)


def test_pause_resume_cancel_and_unsubscribe(client: TestClient):
    headers = _register_and_auth(client)
    client.post(
        "/contacts",
        json={"name": "Neha", "email": "neha@example.com", "consent_status": True},
        headers=headers,
    )

    # Unsubscribe Neha via signed token
    me = client.get("/auth/me", headers=headers).json()
    unsub_token = create_unsubscribe_token(me["id"], "neha@example.com")
    unsub_resp = client.get(f"/emails/unsubscribe?token={unsub_token}")
    assert unsub_resp.status_code == 200
    assert "unsubscribed" in unsub_resp.text.lower()

    # Add Rohit who stays subscribed
    client.post(
        "/contacts",
        json={"name": "Rohit", "email": "rohit@example.com", "consent_status": True},
        headers=headers,
    )

    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Pause Cancel Check",
            "sender_email": "kunalthakur306@gmail.com",
            "subject": "Hi {{name}}",
            "body_html": "<p>Update for {{name}}</p>",
            "min_delay_seconds": 10,
            "max_delay_seconds": 20,
        },
    ).json()["id"]

    # Cancel directly from draft
    cancel_resp = client.post(f"/campaigns/{camp_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # Quick test email endpoint
    test_resp = client.post(
        "/emails/test",
        headers=headers,
        json={
            "to_email": "rohit@example.com",
            "sender_email": "kunalthakur306@gmail.com",
            "subject": "Test {{name}}",
            "body_html": "<p>Hello {{name}}</p>",
            "sample_name": "Rohit",
        },
    )
    assert test_resp.status_code == 200
    assert test_resp.json()["status"] == "sent"


def test_pause_and_resume_lifecycle(client: TestClient, monkeypatch):
    from app.services import scheduler_service

    # Prevent eager task execution during start so we can inspect paused -> resumed states
    monkeypatch.setattr(scheduler_service, "_enqueue_scheduled_emails", lambda db, rows: None)

    headers = _register_and_auth(client, email="pausecheck@example.com")
    client.post(
        "/contacts",
        json={"name": "Amit", "email": "amit@example.com", "consent_status": True},
        headers=headers,
    )
    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Deferred Campaign",
            "sender_email": "kunalthakur306@gmail.com",
            "subject": "Hi {{name}}",
            "body_html": "<p>Hello {{name}}</p>",
            "min_delay_seconds": 30,
            "max_delay_seconds": 90,
        },
    ).json()["id"]

    start_resp = client.post(f"/campaigns/{camp_id}/start", headers=headers)
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "running"
    assert start_resp.json()["stats"]["pending"] == 1

    pause_resp = client.post(f"/campaigns/{camp_id}/pause", headers=headers)
    assert pause_resp.status_code == 200
    assert pause_resp.json()["status"] == "paused"

    resume_resp = client.post(f"/campaigns/{camp_id}/resume", headers=headers)
    assert resume_resp.status_code == 200
    assert resume_resp.json()["status"] == "running"


def test_sender_profiles_easy_switch_and_secret_masking(client: TestClient):
    headers = _register_and_auth(client, email="founder@example.com")

    # Registration auto-creates a primary sender profile
    list_resp = client.get("/senders", headers=headers)
    assert list_resp.status_code == 200
    senders = list_resp.json()
    assert len(senders) == 1
    assert senders[0]["sender_email"] == "founder@example.com"
    assert senders[0]["is_default"] is True

    # Add a new sender profile with an App Password and make it default
    create_resp = client.post(
        "/senders",
        headers=headers,
        json={
            "label": "Hiring Team",
            "sender_name": "Hiring Team",
            "sender_email": "hiring@example.com",
            "provider": "console",
            "smtp_password": "super-secret-app-password",
            "is_default": True,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    created_sender = create_resp.json()
    assert created_sender["sender_email"] == "hiring@example.com"
    assert created_sender["is_default"] is True
    assert created_sender["has_smtp_password"] is True
    assert "smtp_password" not in created_sender
    assert "api_key" not in created_sender

    # Update sender email easily
    patch_resp = client.patch(
        f"/senders/{created_sender['id']}",
        headers=headers,
        json={"sender_email": "talent@example.com"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["sender_email"] == "talent@example.com"
    # Existing password remains intact when omitted from PATCH
    assert patch_resp.json()["has_smtp_password"] is True

    # Creating a campaign without sender_email picks up the active default sender
    camp_resp = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Auto Default Sender Campaign",
            "subject": "Hello {{name}}",
            "body_html": "<p>Hi {{name}}</p>",
            "min_delay_seconds": 5,
            "max_delay_seconds": 10,
        },
    )
    assert camp_resp.status_code == 201, camp_resp.text
    assert camp_resp.json()["sender_email"] == "talent@example.com"
    assert camp_resp.json()["sender_profile_id"] == created_sender["id"]

    # Switch default back to the first sender profile
    switch_resp = client.post(f"/senders/{senders[0]['id']}/set-default", headers=headers)
    assert switch_resp.status_code == 200
    assert switch_resp.json()["is_default"] is True


def test_csv_import_email_only_with_and_without_header(client: TestClient):
    headers = _register_and_auth(client, email="csvonly@example.com")

    # 1. Email-only CSV WITH header (no name column)
    with_header = "email\nalice@example.com\nbob@example.com\n"
    r1 = client.post(
        "/contacts/import",
        headers=headers,
        files={"file": ("emails.csv", with_header.encode("utf-8"), "text/csv")},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["imported_count"] == 2
    assert r1.json()["contacts"][0]["name"] == ""

    # 2. Email-only CSV WITHOUT header (single email per line, including 1-line file)
    no_header = "charlie@example.com\ndave@example.com\nbad-email\n"
    r2 = client.post(
        "/contacts/import",
        headers=headers,
        files={"file": ("plain_emails.csv", no_header.encode("utf-8"), "text/csv")},
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["imported_count"] == 2
    assert d2["invalid_count"] == 1
    assert d2["invalid_records"][0]["row"] == 3
    assert d2["invalid_records"][0]["email"] == "bad-email"


def test_campaign_and_test_email_attachments(client: TestClient, monkeypatch):
    from app.services.email_service import ConsoleMockProvider, EmailSendResult

    captured_attachments: list[list[str]] = []
    orig_send = ConsoleMockProvider.send_email

    def spy_send(self, **kwargs):
        atts = kwargs.get("attachments") or []
        captured_attachments.append([a.filename for a in atts])
        return orig_send(self, **kwargs)

    monkeypatch.setattr(ConsoleMockProvider, "send_email", spy_send)

    headers = _register_and_auth(client, email="attach@example.com")
    client.post(
        "/contacts",
        json={"name": "Hiring Manager", "email": "hr@example.com", "consent_status": True},
        headers=headers,
    )

    upload_resp = client.post(
        "/campaigns/attachments",
        headers=headers,
        files=[
            ("files", ("Kunal_Resume.pdf", b"%PDF-1.4 sample resume bytes", "application/pdf")),
            ("files", ("Cover_Letter.txt", b"Dear Hiring Team", "text/plain")),
        ],
    )
    assert upload_resp.status_code == 201, upload_resp.text
    uploaded = upload_resp.json()
    assert len(uploaded) == 2
    att_ids = [item["id"] for item in uploaded]

    # Delete second attachment
    del_resp = client.delete(f"/campaigns/attachments/{att_ids[1]}", headers=headers)
    assert del_resp.status_code == 204
    remaining_ids = [att_ids[0]]

    # Test email with attachment
    test_resp = client.post(
        "/emails/test",
        headers=headers,
        json={
            "to_email": "hr@example.com",
            "subject": "Application",
            "body_html": "<p>Please find my resume attached.</p>",
            "attachment_ids": remaining_ids,
        },
    )
    assert test_resp.status_code == 200
    assert captured_attachments[-1] == ["Kunal_Resume.pdf"]

    # Campaign with attachment
    camp_resp = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Job Outreach",
            "subject": "Software Engineer Role",
            "body_html": "<p>Hi {{name}}, resume attached.</p>",
            "min_delay_seconds": 1,
            "max_delay_seconds": 2,
            "attachment_ids": remaining_ids,
        },
    )
    assert camp_resp.status_code == 201, camp_resp.text
    camp = camp_resp.json()
    assert len(camp["attachments"]) == 1
    assert camp["attachments"][0]["filename"] == "Kunal_Resume.pdf"

    start_resp = client.post(f"/campaigns/{camp['id']}/start", headers=headers)
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "completed"
    assert captured_attachments[-1] == ["Kunal_Resume.pdf"]


def test_import_and_cleanup_remove_duplicates_and_fake_emails(client: TestClient, monkeypatch):
    from app.services import email_validation

    headers = _register_and_auth(client, email="cleanlist@example.com")

    csv_content = (
        "alice@company.com\n"
        "ALICE@COMPANY.COM\n"
        "bob@company.com\n"
        "throwaway@mailinator.com\n"
        "someone@fake.com\n"
        "noreply@company.com\n"
        "not-an-email\n"
    )
    resp = client.post(
        "/contacts/import",
        headers=headers,
        files={"file": ("leads.csv", csv_content.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["imported_count"] == 2
    assert data["duplicate_count"] == 1
    assert data["invalid_count"] == 4

    # Add a disposable email manually, then run cleanup
    client.post(
        "/contacts",
        headers=headers,
        json={"name": "Disposable", "email": "temp@yopmail.com", "consent_status": True},
    )
    cleanup_resp = client.post("/contacts/cleanup", headers=headers)
    assert cleanup_resp.status_code == 200, cleanup_resp.text
    cleaned = cleanup_resp.json()
    assert cleaned["removed_fake_or_invalid"] == 1
    assert cleaned["remaining_count"] == 2

    export_resp = client.get("/contacts/export?format=csv", headers=headers)
    assert export_resp.status_code == 200
    assert "original_cleaned_emails.csv" in export_resp.headers.get("content-disposition", "")
    exported_text = export_resp.text
    assert "alice@company.com" in exported_text
    assert "bob@company.com" in exported_text
    assert "mailinator.com" not in exported_text
    assert "yopmail.com" not in exported_text

    import io
    from openpyxl import load_workbook

    xlsx_resp = client.get("/contacts/export?format=xlsx", headers=headers)
    assert xlsx_resp.status_code == 200
    assert "original_cleaned_emails.xlsx" in xlsx_resp.headers.get("content-disposition", "")
    wb = load_workbook(io.BytesIO(xlsx_resp.content))
    ws = wb.active
    exported_cells = [row[0] for row in ws.iter_rows(values_only=True)]
    assert "alice@company.com" in exported_cells
    assert "bob@company.com" in exported_cells
    assert "mailinator.com" not in str(exported_cells)

    # Verify MX check rejects non-existent domains when enabled
    monkeypatch.setattr(
        email_validation,
        "check_domain_deliverability",
        lambda domain, cache=None: "Fake or non-existent domain (NXDOMAIN)"
        if domain == "ghostdomain12345.com"
        else None,
    )
    normalized, reason = email_validation.validate_contact_email(
        "user@ghostdomain12345.com", verify_mx=True
    )
    assert normalized is None
    assert "NXDOMAIN" in reason


def test_email_cleaner_sheet_check_save_group_and_delete_all(client: TestClient):
    headers = _register_and_auth(client, email="cleaner@example.com")

    sheet_csv = (
        "name,email\n"
        "Priya,priya@company.com\n"
        "Priya Dup,priya@company.com\n"
        "Fake,fake@mailinator.com\n"
        "Rohan,rohan@company.com\n"
    )
    check_resp = client.post(
        "/contacts/check-sheet",
        headers=headers,
        files={"file": ("sheet.csv", sheet_csv.encode("utf-8"), "text/csv")},
    )
    assert check_resp.status_code == 200, check_resp.text
    checked = check_resp.json()
    assert checked["total_rows"] == 4
    assert checked["original_count"] == 2
    assert checked["duplicate_count"] == 1
    assert checked["fake_count"] == 1

    # Confirm check-sheet did not save contacts yet
    assert client.get("/contacts", headers=headers).json() == []

    # Export custom cleaned list as CSV and XLSX
    custom_payload = {
        "contacts": [{"name": x["name"], "email": x["email"]} for x in checked["original_emails"]]
    }
    csv_dl = client.post("/contacts/export-custom?format=csv", headers=headers, json=custom_payload)
    assert csv_dl.status_code == 200
    assert "priya@company.com" in csv_dl.text

    xlsx_dl = client.post("/contacts/export-custom?format=xlsx", headers=headers, json=custom_payload)
    assert xlsx_dl.status_code == 200
    assert "original_cleaned_emails.xlsx" in xlsx_dl.headers.get("content-disposition", "")

    # Save verified original emails and create a new group
    save_resp = client.post(
        "/contacts/save-clean",
        headers=headers,
        json={
            "group_name": "Verified Tech HR",
            "consent_status": True,
            "contacts": custom_payload["contacts"],
        },
    )
    assert save_resp.status_code == 200, save_resp.text
    saved = save_resp.json()
    assert saved["group_name"] == "Verified Tech HR"
    assert saved["created_count"] == 2
    assert len(client.get("/contacts", headers=headers).json()) == 2

    # Delete every email
    del_all_resp = client.delete("/contacts", headers=headers)
    assert del_all_resp.status_code == 200
    assert del_all_resp.json()["deleted_count"] == 2
    assert client.get("/contacts", headers=headers).json() == []


def test_company_finder_extracts_and_prioritizes_public_emails(client: TestClient, monkeypatch):
    from app.services import company_finder

    html_sample = """
    <html>
      <body>
        <img src="logo@2x.png" />
        <a href="/careers">Careers</a>
        <a href="mailto:hello@acmetech.in">Contact</a>
        <p>Hiring inquiries: careers@acmetech.in or noreply@acmetech.in</p>
      </body>
    </html>
    """
    emails, links = company_finder.extract_public_emails_from_html(html_sample)
    assert "careers@acmetech.in" in emails
    assert "hello@acmetech.in" in emails
    assert emails[0] == "careers@acmetech.in"
    assert all("noreply@" not in e for e in emails)
    assert "/careers" in links

    async def fake_github(_client, city, keyword, limit):
        return [
            company_finder._RawCompany(
                name="Gamma AI Labs",
                website="https://gammaai.io",
                emails=["jobs@gammaai.io"],
                source="GitHub",
            )
        ]

    async def fake_wikidata(_client, city, limit):
        return [
            company_finder._RawCompany(
                name="Acme Tech Pvt Ltd",
                website="https://acmetech.in",
                emails=[],
                source="Wikidata",
            )
        ]

    async def fake_osm(_client, city, keyword, limit):
        return [
            company_finder._RawCompany(
                name="Acme Tech",
                website="https://www.acmetech.in",
                emails=[],
                source="OpenStreetMap",
            ),
            company_finder._RawCompany(
                name="Beta Soft Systems",
                website="https://betasoft.in",
                emails=["hr@betasoft.in"],
                source="OpenStreetMap",
            ),
        ]

    async def fake_enrich(_client, _sem, comp, city, hunter_key):
        emails = comp.emails or (["careers@acmetech.in"] if "acme" in comp.name.lower() else [])
        return company_finder.DiscoveredCompany(
            company_name=comp.name,
            city=city,
            website=comp.website,
            domain=company_finder._extract_domain(comp.website),
            emails=emails,
            primary_email=emails[0] if emails else None,
            source=comp.source,
        )

    monkeypatch.setattr(company_finder, "_fetch_github_tech_orgs", fake_github)
    monkeypatch.setattr(company_finder, "_fetch_wikidata_companies", fake_wikidata)
    monkeypatch.setattr(company_finder, "_fetch_osm_companies", fake_osm)
    monkeypatch.setattr(company_finder, "_enrich_company_from_website", fake_enrich)

    headers = _register_and_auth(client, email="finder@example.com")
    resp = client.post(
        "/companies/search",
        headers=headers,
        json={"city": "Pune", "keyword": "software", "limit": None},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # Deduplicated gammaai.io + acmetech.in + betasoft.in = 3 companies
    assert data["total_found"] == 3
    assert data["with_emails_count"] == 3
    assert data["companies"][0]["primary_email"] == "careers@acmetech.in"
    assert data["companies"][1]["primary_email"] == "hr@betasoft.in"
    assert data["companies"][2]["primary_email"] == "jobs@gammaai.io"


def test_campaign_scheduled_start_date_and_time(client: TestClient, monkeypatch):
    from datetime import timedelta
    from app.services import scheduler_service

    monkeypatch.setattr(scheduler_service, "_enqueue_scheduled_emails", lambda db, rows: None)

    headers = _register_and_auth(client, email="future@example.com")
    client.post(
        "/contacts",
        json={"name": "Aman", "email": "aman@company.com", "consent_status": True},
        headers=headers,
    )

    future_start = datetime.now(timezone.utc) + timedelta(days=2, hours=3)
    camp_resp = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Future Date Campaign",
            "subject": "Scheduled Hi {{name}}",
            "body_html": "<p>Hello {{name}}</p>",
            "min_delay_seconds": 30,
            "max_delay_seconds": 60,
            "scheduled_start_at": future_start.isoformat(),
        },
    )
    assert camp_resp.status_code == 201, camp_resp.text
    camp = camp_resp.json()
    assert camp["scheduled_start_at"] is not None

    start_resp = client.post(f"/campaigns/{camp['id']}/start", headers=headers)
    assert start_resp.status_code == 200
    logs = client.get(f"/campaigns/{camp['id']}/logs", headers=headers).json()
    assert len(logs) == 1
    scheduled_at = datetime.fromisoformat(logs[0]["scheduled_at"].replace("Z", "+00:00"))
    if scheduled_at.tzinfo is None:
        scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
    assert scheduled_at >= future_start + timedelta(seconds=29)


def test_hiring_email_scanner_cfemail_and_scan_websites(client: TestClient, monkeypatch):
    from app.services import company_finder

    # Verify Cloudflare data-cfemail hex decoding (key=0x41 -> "hr@acme.io")
    raw_addr = "hr@acme.io"
    key = 0x41
    encoded_hex = f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in raw_addr)
    cf_html = f'<a href="/cdn-cgi/l/email-protection" data-cfemail="{encoded_hex}">Email</a>'
    extracted, _ = company_finder.extract_public_emails_from_html(cf_html)
    assert extracted == ["hr@acme.io"]
    assert company_finder.is_hiring_email("careers@zoho.com") is True
    assert company_finder.is_hiring_email("jobs@razorpay.com") is True
    assert company_finder.is_hiring_email("info@company.com") is False

    async def fake_enrich(_client, _sem, comp, city, hunter_key):
        if "zoho" in comp.website:
            emails = ["careers@zoho.com", "info@zoho.com"]
        else:
            emails = ["info@exampledev.com"]
        hiring = [e for e in emails if company_finder.is_hiring_email(e)]
        return company_finder.DiscoveredCompany(
            company_name=comp.name,
            city=city,
            website=comp.website,
            domain=company_finder._extract_domain(comp.website),
            emails=emails,
            hiring_emails=hiring,
            primary_email=emails[0],
            source=comp.source,
        )

    monkeypatch.setattr(company_finder, "_enrich_company_from_website", fake_enrich)

    headers = _register_and_auth(client, email="hiringscan@example.com")
    resp = client.post(
        "/companies/scan-websites",
        headers=headers,
        json={"websites": ["zoho.com", "exampledev.com"], "hiring_only": True},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total_found"] == 2
    assert data["with_hiring_emails_count"] == 1
    assert data["companies"][0]["primary_email"] == "careers@zoho.com"
    assert data["companies"][1]["primary_email"] is None


def test_restart_completed_campaign_all_and_retry_unsent(client: TestClient):
    from app.database import SessionLocal
    from app.models import ScheduledEmail

    headers = _register_and_auth(client, email="restart@example.com")
    client.post(
        "/contacts",
        json={"name": "Dev", "email": "dev@company.com", "consent_status": True},
        headers=headers,
    )
    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Restartable Campaign",
            "subject": "Hello {{name}}",
            "body_html": "<p>Hi {{name}}</p>",
            "min_delay_seconds": 1,
            "max_delay_seconds": 2,
        },
    ).json()["id"]

    start_resp = client.post(f"/campaigns/{camp_id}/start", headers=headers)
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "completed"
    assert start_resp.json()["completed_at"] is not None

    # Restart full campaign (mode=all)
    restart_resp = client.post(f"/campaigns/{camp_id}/restart?mode=all", headers=headers)
    assert restart_resp.status_code == 200, restart_resp.text
    assert restart_resp.json()["status"] == "completed"
    assert restart_resp.json()["stats"]["sent"] == 1

    # Simulate a failed item and test mode=retry_unsuccessful
    db = SessionLocal()
    row = db.query(ScheduledEmail).filter(ScheduledEmail.campaign_id == camp_id).first()
    row.status = "failed"
    db.commit()
    db.close()

    retry_resp = client.post(
        f"/campaigns/{camp_id}/restart?mode=retry_unsuccessful", headers=headers
    )
    assert retry_resp.status_code == 200, retry_resp.text
    assert retry_resp.json()["status"] == "completed"
    assert retry_resp.json()["stats"]["sent"] == 1


def test_edit_completed_campaign_email_and_add_attachment_before_restart(client: TestClient):
    from app.database import SessionLocal
    from app.models import Campaign

    headers = _register_and_auth(client, email="editlogs@example.com")
    client.post(
        "/contacts",
        json={"name": "Dev", "email": "dev2@company.com", "consent_status": True},
        headers=headers,
    )
    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Forgot Resume Campaign",
            "subject": "Initial Subject",
            "body_html": "<p>Initial message</p>",
            "min_delay_seconds": 1,
            "max_delay_seconds": 2,
        },
    ).json()["id"]

    start_resp = client.post(f"/campaigns/{camp_id}/start", headers=headers)
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "completed"
    assert start_resp.json()["attachments"] == []

    # Upload forgotten attachment and patch the completed campaign
    upload_resp = client.post(
        "/campaigns/attachments",
        headers=headers,
        files={"files": ("resume.pdf", b"%PDF-1.4 fake resume content", "application/pdf")},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    att_id = upload_resp.json()[0]["id"]

    patch_resp = client.patch(
        f"/campaigns/{camp_id}",
        headers=headers,
        json={
            "subject": "Updated Subject With Resume",
            "body_html": "<p>Please find my resume attached.</p>",
            "attachment_ids": [att_id],
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patched = patch_resp.json()
    assert patched["subject"] == "Updated Subject With Resume"
    assert patched["body_html"] == "<p>Please find my resume attached.</p>"
    assert len(patched["attachments"]) == 1
    assert patched["attachments"][0]["filename"] == "resume.pdf"

    # Restart campaign with updated content and attachment
    restart_resp = client.post(f"/campaigns/{camp_id}/restart?mode=all", headers=headers)
    assert restart_resp.status_code == 200, restart_resp.text
    assert restart_resp.json()["status"] == "completed"
    assert restart_resp.json()["stats"]["sent"] == 1

    # Verify running campaigns cannot be edited until paused
    db = SessionLocal()
    camp = db.get(Campaign, camp_id)
    camp.status = "running"
    db.commit()
    db.close()

    running_patch = client.patch(
        f"/campaigns/{camp_id}",
        headers=headers,
        json={"subject": "Should fail while running"},
    )
    assert running_patch.status_code == 400


def test_delete_group_also_deletes_group_emails_from_all_contacts(client: TestClient):
    headers = _register_and_auth(client, email="groupdel@example.com")

    grp_a = client.post(
        "/contacts/groups", json={"name": "Group To Delete"}, headers=headers
    ).json()["id"]
    grp_b = client.post(
        "/contacts/groups", json={"name": "Group To Keep"}, headers=headers
    ).json()["id"]

    client.post(
        "/contacts",
        json={"name": "A1", "email": "a1@company.com", "group_ids": [grp_a]},
        headers=headers,
    )
    client.post(
        "/contacts",
        json={"name": "A2", "email": "a2@company.com", "group_ids": [grp_a]},
        headers=headers,
    )
    client.post(
        "/contacts",
        json={"name": "Keep", "email": "keep@company.com", "group_ids": [grp_b]},
        headers=headers,
    )

    assert len(client.get("/contacts", headers=headers).json()) == 3

    del_resp = client.delete(f"/contacts/groups/{grp_a}", headers=headers)
    assert del_resp.status_code == 204, del_resp.text

    remaining = client.get("/contacts", headers=headers).json()
    remaining_emails = {c["email"] for c in remaining}
    assert remaining_emails == {"keep@company.com"}


def test_edit_campaign_sending_date_and_group_and_clear(client: TestClient):
    from datetime import datetime, timedelta, timezone

    headers = _register_and_auth(client, email="editdate@example.com")
    grp1 = client.post("/contacts/groups", json={"name": "Batch 1"}, headers=headers).json()["id"]
    grp2 = client.post("/contacts/groups", json={"name": "Batch 2"}, headers=headers).json()["id"]
    client.post(
        "/contacts",
        json={"name": "C1", "email": "c1@company.com", "group_ids": [grp1]},
        headers=headers,
    )
    client.post(
        "/contacts",
        json={"name": "C2", "email": "c2@company.com", "group_ids": [grp2]},
        headers=headers,
    )

    future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Date & Group Campaign",
            "group_id": grp1,
            "subject": "Hi",
            "body_html": "<p>Hi</p>",
            "scheduled_start_at": future_dt,
            "min_delay_seconds": 1,
            "max_delay_seconds": 2,
        },
    ).json()["id"]

    # Switch group to grp2 and update scheduled_start_at to a new future date
    new_dt = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    upd = client.patch(
        f"/campaigns/{camp_id}",
        headers=headers,
        json={"group_id": grp2, "scheduled_start_at": new_dt},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["group_id"] == grp2
    assert upd.json()["group_name"] == "Batch 2"
    assert upd.json()["scheduled_start_at"] is not None

    # Clear both group_id (All Contacts) and scheduled_start_at (Send immediately)
    cleared = client.patch(
        f"/campaigns/{camp_id}",
        headers=headers,
        json={"group_id": None, "scheduled_start_at": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["group_id"] is None
    assert cleared.json()["group_name"] is None
    assert cleared.json()["scheduled_start_at"] is None


def test_pause_update_and_resume_preserves_future_schedule(client: TestClient, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.services import scheduler_service

    monkeypatch.setattr(scheduler_service, "_enqueue_scheduled_emails", lambda db, rows: None)

    headers = _register_and_auth(client, email="syncfuture@example.com")
    client.post(
        "/contacts",
        json={"name": "Future", "email": "future@company.com", "consent_status": True},
        headers=headers,
    )

    future_dt = datetime.now(timezone.utc) + timedelta(days=10)
    camp_id = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Future Campaign",
            "subject": "Old Template Subject",
            "body_html": "<p>Old Template Body</p>",
            "scheduled_start_at": future_dt.isoformat(),
            "min_delay_seconds": 5,
            "max_delay_seconds": 10,
        },
    ).json()["id"]

    start_resp = client.post(f"/campaigns/{camp_id}/start", headers=headers)
    assert start_resp.status_code == 200
    assert start_resp.json()["status"] == "running"
    assert start_resp.json()["stats"]["pending"] == 1

    # Pause, update content (like template sync), and resume
    assert client.post(f"/campaigns/{camp_id}/pause", headers=headers).status_code == 200
    patch_resp = client.patch(
        f"/campaigns/{camp_id}",
        headers=headers,
        json={"subject": "New Template Subject", "body_html": "<p>New Template Body</p>"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["subject"] == "New Template Subject"

    resume_resp = client.post(f"/campaigns/{camp_id}/resume", headers=headers)
    assert resume_resp.status_code == 200
    logs = client.get(f"/campaigns/{camp_id}/logs", headers=headers).json()
    assert len(logs) == 1
    scheduled_at = datetime.fromisoformat(logs[0]["scheduled_at"].replace("Z", "+00:00"))
    if scheduled_at.tzinfo is None:
        scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
    assert scheduled_at >= future_dt - timedelta(seconds=2)


def test_reusable_template_attachment_cloned_across_campaigns_and_survives_delete(
    client: TestClient,
):
    headers = _register_and_auth(client, email="tplattach@example.com")

    upload_resp = client.post(
        "/campaigns/attachments",
        headers=headers,
        files={"files": ("portfolio.pdf", b"%PDF-1.4 template file", "application/pdf")},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    att_id = upload_resp.json()[0]["id"]

    c1 = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Camp 1",
            "subject": "S1",
            "body_html": "<p>B1</p>",
            "attachment_ids": [att_id],
        },
    ).json()
    c2 = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Camp 2",
            "subject": "S2",
            "body_html": "<p>B2</p>",
            "attachment_ids": [att_id],
        },
    ).json()

    assert len(c1["attachments"]) == 1
    assert len(c2["attachments"]) == 1
    assert c1["attachments"][0]["id"] != c2["attachments"][0]["id"]

    # Deleting Camp 1 must leave Camp 2's attachment and the template source intact
    assert client.delete(f"/campaigns/{c1['id']}", headers=headers).status_code == 204
    c2_after = client.get(f"/campaigns/{c2['id']}", headers=headers).json()
    assert len(c2_after["attachments"]) == 1
    assert c2_after["attachments"][0]["filename"] == "portfolio.pdf"

    # Re-attaching the same template attachment id to Camp 3 must still work
    c3 = client.post(
        "/campaigns",
        headers=headers,
        json={
            "name": "Camp 3",
            "subject": "S3",
            "body_html": "<p>B3</p>",
            "attachment_ids": [att_id],
        },
    )
    assert c3.status_code == 201, c3.text
    assert c3.json()["attachments"][0]["filename"] == "portfolio.pdf"














