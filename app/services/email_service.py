from abc import ABC, abstractmethod
import base64
from dataclasses import dataclass, replace
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import html
import logging
import mimetypes
from pathlib import Path
import re
import smtplib
import uuid

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass
class AttachmentData:
    filename: str
    content_type: str
    content: bytes


@dataclass
class EmailSendResult:
    provider: str
    provider_message_id: str


def render_personalized_text(template: str, name: str, email: str, unsubscribe_url: str = "") -> str:
    """Replace supported {{name}}, {{email}}, and {{unsubscribe_url}} placeholders."""
    safe_name = name.strip() or "there"
    replacements = {
        "name": safe_name,
        "email": email.strip(),
        "unsubscribe_url": unsubscribe_url,
    }

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip().lower()
        return replacements.get(key, match.group(0))

    return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _replace, template)


def render_personalized_html(
    body_html: str,
    name: str,
    email: str,
    unsubscribe_url: str = "",
    append_unsubscribe_footer: bool = False,
) -> str:
    """Render HTML template with escaped variable substitutions and optional unsubscribe footer."""
    safe_name = html.escape(name.strip() or "there")
    safe_email = html.escape(email.strip())
    safe_unsub = html.escape(unsubscribe_url, quote=True)
    replacements = {
        "name": safe_name,
        "email": safe_email,
        "unsubscribe_url": safe_unsub,
    }

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip().lower()
        return replacements.get(key, match.group(0))

    rendered = re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _replace, body_html)
    if append_unsubscribe_footer and unsubscribe_url and "unsubscribe_url" not in body_html:
        rendered = (
            f"{rendered}"
            '<hr style="margin-top:24px;border:none;border-top:1px solid #e5e7eb;" />'
            '<p style="font-size:12px;color:#6b7280;font-family:sans-serif;">'
            f'If you no longer wish to receive these emails, <a href="{safe_unsub}">unsubscribe here</a>.'
            "</p>"
        )
    return rendered


class BaseEmailProvider(ABC):
    provider_name: str

    @abstractmethod
    def send_email(
        self,
        *,
        from_email: str,
        from_name: str,
        to_email: str,
        to_name: str,
        subject: str,
        html_body: str,
        idempotency_key: str | None = None,
        unsubscribe_url: str | None = None,
        attachments: list[AttachmentData] | None = None,
    ) -> EmailSendResult:
        """Send one email and return the provider's message ID."""


class GmailSMTPProvider(BaseEmailProvider):
    provider_name = "gmail_smtp"

    def __init__(
        self,
        settings: Settings,
        *,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        smtp_user: str | None = None,
        smtp_password: str | None = None,
    ) -> None:
        self.settings = settings
        self.smtp_host = smtp_host or settings.SMTP_HOST
        self.smtp_port = smtp_port or settings.SMTP_PORT
        self.smtp_user = (smtp_user if smtp_user is not None else settings.SMTP_USER).strip()
        self.smtp_password = (
            smtp_password if smtp_password is not None else settings.SMTP_PASSWORD
        ).strip()

    def send_email(
        self,
        *,
        from_email: str,
        from_name: str,
        to_email: str,
        to_name: str,
        subject: str,
        html_body: str,
        idempotency_key: str | None = None,
        unsubscribe_url: str | None = None,
        attachments: list[AttachmentData] | None = None,
    ) -> EmailSendResult:
        if not self.smtp_user or not self.smtp_password:
            raise RuntimeError(
                "Gmail SMTP credentials are not configured. Add your Gmail App Password "
                "in Email Provider Settings or backend/.env."
            )

        effective_from = from_email or self.settings.SMTP_FROM_EMAIL or self.smtp_user
        effective_name = from_name or self.settings.SMTP_FROM_NAME
        message = EmailMessage()
        message_id = make_msgid(domain=effective_from.split("@")[-1])
        message["Message-ID"] = message_id
        message["From"] = formataddr((effective_name, effective_from))
        message["To"] = formataddr((to_name, to_email)) if to_name else to_email
        message["Reply-To"] = effective_from
        message["Subject"] = subject
        if unsubscribe_url:
            message["List-Unsubscribe"] = f"<{unsubscribe_url}>"
        if idempotency_key:
            message["X-Idempotency-Key"] = idempotency_key

        plain_fallback = re.sub(r"<[^>]+>", " ", html_body)
        plain_fallback = re.sub(r"\s+", " ", plain_fallback).strip() or subject
        message.set_content(plain_fallback)
        message.add_alternative(html_body, subtype="html")

        for att in attachments or []:
            ctype = att.content_type or mimetypes.guess_type(att.filename)[0] or "application/octet-stream"
            maintype, _, subtype = ctype.partition("/")
            if not subtype:
                maintype, subtype = "application", "octet-stream"
            message.add_attachment(
                att.content,
                maintype=maintype,
                subtype=subtype,
                filename=att.filename,
            )

        with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30) as server:
            server.ehlo()
            if self.settings.SMTP_USE_TLS:
                server.starttls()
                server.ehlo()
            server.login(self.smtp_user, self.smtp_password)
            server.send_message(message)

        return EmailSendResult(provider=self.provider_name, provider_message_id=message_id)


class ResendProvider(BaseEmailProvider):
    provider_name = "resend"

    def __init__(self, settings: Settings, *, api_key: str | None = None) -> None:
        self.settings = settings
        self.api_key = (api_key if api_key is not None else settings.RESEND_API_KEY).strip()

    def send_email(
        self,
        *,
        from_email: str,
        from_name: str,
        to_email: str,
        to_name: str,
        subject: str,
        html_body: str,
        idempotency_key: str | None = None,
        unsubscribe_url: str | None = None,
        attachments: list[AttachmentData] | None = None,
    ) -> EmailSendResult:
        if not self.api_key:
            raise RuntimeError("RESEND_API_KEY is not configured in Sender Settings or backend/.env.")

        sender = (
            formataddr((from_name, from_email))
            if from_email and not from_email.endswith("@gmail.com")
            else self.settings.RESEND_FROM_EMAIL
        )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        payload: dict = {
            "from": sender,
            "to": [to_email],
            "subject": subject,
            "html": html_body,
        }
        if unsubscribe_url:
            payload["headers"] = {"List-Unsubscribe": f"<{unsubscribe_url}>"}
        if attachments:
            payload["attachments"] = [
                {
                    "filename": att.filename,
                    "content": base64.b64encode(att.content).decode("ascii"),
                }
                for att in attachments
            ]

        with httpx.Client(timeout=20.0) as client:
            response = client.post(
                "https://api.resend.com/emails",
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

        return EmailSendResult(
            provider=self.provider_name,
            provider_message_id=str(data.get("id", "")),
        )


class BrevoProvider(BaseEmailProvider):
    provider_name = "brevo"

    def __init__(self, settings: Settings, *, api_key: str | None = None) -> None:
        self.settings = settings
        self.api_key = (api_key if api_key is not None else settings.BREVO_API_KEY).strip()

    def send_email(
        self,
        *,
        from_email: str,
        from_name: str,
        to_email: str,
        to_name: str,
        subject: str,
        html_body: str,
        idempotency_key: str | None = None,
        unsubscribe_url: str | None = None,
        attachments: list[AttachmentData] | None = None,
    ) -> EmailSendResult:
        if not self.api_key:
            raise RuntimeError("BREVO_API_KEY is not configured in Sender Settings or backend/.env.")

        sender_email = from_email or self.settings.BREVO_FROM_EMAIL
        sender_name = from_name or self.settings.BREVO_FROM_NAME
        headers = {
            "api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload: dict = {
            "sender": {"name": sender_name, "email": sender_email},
            "to": [{"email": to_email, "name": to_name or to_email}],
            "subject": subject,
            "htmlContent": html_body,
        }
        if unsubscribe_url:
            payload["headers"] = {"List-Unsubscribe": f"<{unsubscribe_url}>"}
        if attachments:
            payload["attachment"] = [
                {
                    "name": att.filename,
                    "content": base64.b64encode(att.content).decode("ascii"),
                }
                for att in attachments
            ]

        with httpx.Client(timeout=20.0) as client:
            response = client.post(
                "https://api.brevo.com/v3/smtp/email",
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

        return EmailSendResult(
            provider=self.provider_name,
            provider_message_id=str(data.get("messageId", "")),
        )


class ConsoleMockProvider(BaseEmailProvider):
    provider_name = "console"

    def send_email(
        self,
        *,
        from_email: str,
        from_name: str,
        to_email: str,
        to_name: str,
        subject: str,
        html_body: str,
        idempotency_key: str | None = None,
        unsubscribe_url: str | None = None,
        attachments: list[AttachmentData] | None = None,
    ) -> EmailSendResult:
        message_id = f"<console-{uuid.uuid4()}@local>"
        logger.info(
            "ConsoleMockProvider sent email from=%s <%s> to=%s subject=%r attachments=%d id=%s",
            from_name,
            from_email,
            to_email,
            subject,
            len(attachments or []),
            message_id,
        )
        return EmailSendResult(provider=self.provider_name, provider_message_id=message_id)


def load_attachment_data(attachment_records) -> list[AttachmentData]:
    """Read stored CampaignAttachment rows into AttachmentData objects."""
    loaded: list[AttachmentData] = []
    for record in attachment_records:
        file_path = Path(record.storage_path)
        if file_path.is_file():
            loaded.append(
                AttachmentData(
                    filename=record.filename,
                    content_type=record.content_type,
                    content=file_path.read_bytes(),
                )
            )
    return loaded


def get_email_provider(
    provider_override: str | None = None,
    sender_profile=None,
) -> BaseEmailProvider:
    settings = get_settings()
    profile_provider = getattr(sender_profile, "provider", None)
    if provider_override:
        selected = provider_override.strip().lower()
    elif profile_provider and profile_provider != "env_default":
        selected = profile_provider.strip().lower()
    else:
        selected = (settings.EMAIL_PROVIDER or "gmail_smtp").strip().lower()

    if selected == "gmail_smtp":
        smtp_password = getattr(sender_profile, "smtp_password", "") or None
        smtp_user = getattr(sender_profile, "smtp_user", "") or None
        smtp_host = getattr(sender_profile, "smtp_host", "") or None
        smtp_port = getattr(sender_profile, "smtp_port", None)
        return GmailSMTPProvider(
            settings,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user if smtp_password else None,
            smtp_password=smtp_password,
        )
    if selected == "resend":
        api_key = getattr(sender_profile, "api_key", "") or None
        return ResendProvider(settings, api_key=api_key)
    if selected == "brevo":
        api_key = getattr(sender_profile, "api_key", "") or None
        return BrevoProvider(settings, api_key=api_key)
    if selected == "console":
        return ConsoleMockProvider()
    raise ValueError(f"Unsupported email provider: {selected}")
