from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver
from email_validator import EmailNotValidError, validate_email

DISPOSABLE_OR_FAKE_DOMAINS = {
    "mailinator.com",
    "yopmail.com",
    "guerrillamail.com",
    "guerrillamail.org",
    "guerrillamail.net",
    "sharklasers.com",
    "tempmail.com",
    "temp-mail.org",
    "temp-mail.io",
    "10minutemail.com",
    "10minutemail.net",
    "throwawaymail.com",
    "trashmail.com",
    "getnada.com",
    "dispostable.com",
    "fakeinbox.com",
    "maildrop.cc",
    "mintemail.com",
    "mohmal.com",
    "mytemp.email",
    "emailondeck.com",
    "burnermail.io",
    "mailnesia.com",
    "spamgourmet.com",
    "test.com",
    "fake.com",
    "dummy.com",
    "invalid.com",
    "asdf.com",
    "qwerty.com",
    "noemail.com",
    "none.com",
    "na.com",
    "localhost",
    "localdomain",
}

RESERVED_TLDS = (".test", ".invalid", ".local", ".localhost", ".example")

FAKE_LOCAL_PARTS = {
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "nobody",
    "null",
    "void",
    "fake",
    "dummy",
}


def check_domain_deliverability(
    domain: str,
    cache: dict[str, str | None] | None = None,
) -> str | None:
    """
    Verify that a domain has valid mail DNS records (MX or fallback A record).

    Returns None if deliverable (or if DNS is unreachable/timed out),
    or an error reason string if the domain definitively does not exist or rejects mail.
    """
    domain_lower = domain.lower().strip(".")
    if cache is not None and domain_lower in cache:
        return cache[domain_lower]

    resolver = dns.resolver.Resolver()
    resolver.timeout = 1.2
    resolver.lifetime = 1.2

    reason: str | None = None
    try:
        answers = resolver.resolve(domain_lower, "MX")
        exchanges = [str(rdata.exchange).strip() for rdata in answers]
        if not exchanges or all(ex == "." for ex in exchanges):
            reason = "Domain does not accept email (null MX record)"
    except dns.resolver.NXDOMAIN:
        reason = "Fake or non-existent domain (NXDOMAIN)"
    except (dns.resolver.NoAnswer, dns.resolver.YXDOMAIN):
        try:
            resolver.resolve(domain_lower, "A")
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            reason = "Domain has no mail server (no MX/A record)"
        except (dns.exception.Timeout, dns.resolver.NoNameservers):
            reason = None
    except (dns.exception.Timeout, dns.resolver.NoNameservers):
        # Network/DNS unavailable — don't falsely reject valid addresses.
        reason = None
    except Exception:
        reason = None

    if cache is not None:
        cache[domain_lower] = reason
    return reason


def prewarm_domain_cache(
    emails: list[str],
    *,
    verify_mx: bool = True,
) -> dict[str, str | None]:
    """Validate unique domains concurrently so large CSV/XLSX imports stay fast."""
    cache: dict[str, str | None] = {}
    if not verify_mx or not emails:
        return cache

    unique_domains: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        cleaned = (raw or "").strip().lower()
        if "@" not in cleaned:
            continue
        domain = cleaned.partition("@")[2].strip(".")
        if (
            not domain
            or domain in seen
            or domain in DISPOSABLE_OR_FAKE_DOMAINS
            or domain.endswith(RESERVED_TLDS)
            or domain in {"example.com", "example.org", "example.net"}
        ):
            continue
        seen.add(domain)
        unique_domains.append(domain)

    if not unique_domains:
        return cache

    with ThreadPoolExecutor(max_workers=25) as pool:
        results = list(
            pool.map(lambda d: (d, check_domain_deliverability(d, cache=None)), unique_domains)
        )
    for domain, reason in results:
        cache[domain] = reason
    return cache


def validate_contact_email(
    raw_email: str,
    *,
    verify_mx: bool = True,
    domain_cache: dict[str, str | None] | None = None,
) -> tuple[str | None, str | None]:
    """
    Validate syntax, block disposable/fake domains & dummy addresses, and optionally verify DNS MX.

    Returns (normalized_email, None) if accepted, or (None, reason) if rejected.
    """
    cleaned = (raw_email or "").strip()
    if not cleaned:
        return None, "Missing email value"

    try:
        validated = validate_email(cleaned, check_deliverability=False)
        normalized = validated.normalized.lower()
    except EmailNotValidError as exc:
        return None, str(exc)

    local_part, _, domain = normalized.partition("@")
    if domain in DISPOSABLE_OR_FAKE_DOMAINS or domain.endswith(RESERVED_TLDS):
        return None, f"Fake or disposable email domain ({domain})"

    if local_part in FAKE_LOCAL_PARTS:
        return None, f"Non-personal or dummy address ({local_part}@)"

    if verify_mx:
        if domain in {"example.com", "example.org", "example.net"}:
            return None, f"Reserved placeholder domain ({domain})"
        mx_reason = check_domain_deliverability(domain, cache=domain_cache)
        if mx_reason is not None:
            return None, mx_reason

    return normalized, None
