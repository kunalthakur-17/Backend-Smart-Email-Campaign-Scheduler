import asyncio
from dataclasses import dataclass, field
import logging
import re
from urllib.parse import urljoin, urlparse

import httpx

from app.config import get_settings
from app.schemas.company_finder import (
    CompanySearchResponse,
    DiscoveredCompany,
)
from app.services.email_validation import validate_contact_email

logger = logging.getLogger(__name__)

API_USER_AGENT = "MailFlowScheduler/1.0 (Tech Company Public Contact Finder)"
WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
HREF_REGEX = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)

IGNORED_EMAIL_DOMAINS = {
    "sentry.io",
    "wixpress.com",
    "wix.com",
    "squarespace.com",
    "wordpress.com",
    "cloudflare.com",
    "schema.org",
    "w3.org",
    "example.com",
    "domain.com",
    "email.com",
    "github.com",
    "users.noreply.github.com",
}
IGNORED_ASSET_TLDS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
PRIORITY_PREFIXES = (
    "careers",
    "career",
    "jobs",
    "job",
    "hr",
    "hiring",
    "talent",
    "recruit",
    "recruiting",
    "recruitment",
    "people",
    "resume",
    "cv",
    "internship",
    "internships",
    "contact",
    "hello",
    "info",
)
HIRING_PREFIXES = (
    "careers",
    "career",
    "jobs",
    "job",
    "hr",
    "hiring",
    "talent",
    "recruit",
    "recruiting",
    "recruitment",
    "people",
    "resume",
    "cv",
    "internship",
    "internships",
)
CF_EMAIL_REGEX = re.compile(r'data-cfemail=["\']([0-9a-fA-F]+)["\']')


@dataclass
class _RawCompany:
    name: str
    website: str | None = None
    emails: list[str] = field(default_factory=list)
    source: str = "OpenStreetMap"


def _normalize_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if not parsed.netloc or "." not in parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path or ''}".rstrip("/")


def _extract_domain(url: str | None) -> str | None:
    if not url:
        return None
    netloc = urlparse(url).netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc or None


def is_hiring_email(email: str) -> bool:
    local = email.split("@")[0].lower()
    return any(local == p or local.startswith(p) for p in HIRING_PREFIXES)


def _decode_cfemail(hex_str: str) -> str | None:
    try:
        key = int(hex_str[:2], 16)
        chars = [
            chr(int(hex_str[i : i + 2], 16) ^ key)
            for i in range(2, len(hex_str), 2)
        ]
        return "".join(chars)
    except Exception:
        return None


def _score_email(email: str) -> tuple[int, str]:
    local = email.split("@")[0].lower()
    for idx, prefix in enumerate(PRIORITY_PREFIXES):
        if local == prefix or local.startswith(prefix):
            return (idx, email)
    return (len(PRIORITY_PREFIXES) + 1, email)


def extract_public_emails_from_html(html_text: str) -> tuple[list[str], list[str]]:
    """Extract clean business emails and relevant contact/careers links from HTML."""
    found_emails: set[str] = set()
    candidate_links: list[str] = []

    for cf_hex in CF_EMAIL_REGEX.findall(html_text):
        decoded = _decode_cfemail(cf_hex)
        if decoded:
            normalized, _ = validate_contact_email(decoded, verify_mx=False)
            if normalized and normalized.partition("@")[2] not in IGNORED_EMAIL_DOMAINS:
                found_emails.add(normalized)

    for match in EMAIL_REGEX.findall(html_text):
        lower = match.lower().strip(".,;:")
        if lower.endswith(IGNORED_ASSET_TLDS):
            continue
        domain = lower.partition("@")[2]
        if domain in IGNORED_EMAIL_DOMAINS:
            continue
        normalized, _ = validate_contact_email(lower, verify_mx=False)
        if normalized:
            found_emails.add(normalized)

    for href in HREF_REGEX.findall(html_text):
        href_lower = href.lower().strip()
        if href_lower.startswith("mailto:"):
            raw_addr = href_lower[7:].split("?")[0].strip()
            normalized, _ = validate_contact_email(raw_addr, verify_mx=False)
            if normalized and normalized.partition("@")[2] not in IGNORED_EMAIL_DOMAINS:
                found_emails.add(normalized)
        elif any(
            k in href_lower
            for k in (
                "/career",
                "/careers",
                "/job",
                "/jobs",
                "/hiring",
                "/join-us",
                "/work-with-us",
                "/contact",
                "contact-us",
                "/about",
            )
        ):
            if not href_lower.startswith(("javascript:", "tel:", "#")):
                candidate_links.append(href.strip())

    sorted_emails = sorted(found_emails, key=_score_email)
    return sorted_emails, candidate_links


def _pick_largest_bbox(nom_results: list[dict]) -> list[str] | None:
    best_bbox = None
    best_area = -1.0
    for item in nom_results:
        bbox = item.get("boundingbox")
        if not bbox or len(bbox) != 4:
            continue
        try:
            south, north, west, east = (float(x) for x in bbox)
            area = abs(north - south) * abs(east - west)
            if area > best_area:
                best_area = area
                best_bbox = bbox
        except ValueError:
            continue
    return best_bbox


async def _fetch_osm_companies(
    client: httpx.AsyncClient, city: str, keyword: str, limit: int | None
) -> list[_RawCompany]:
    results: list[_RawCompany] = []
    try:
        nom_resp = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": city, "format": "json", "limit": 5},
            headers={"User-Agent": API_USER_AGENT},
            timeout=8.0,
        )
        if nom_resp.status_code != 200:
            return []
        nom_data = nom_resp.json()
        bbox = _pick_largest_bbox(nom_data or [])
        if not bbox:
            return []
        south, north, west, east = bbox

        kw_clean = re.sub(r"[^a-zA-Z0-9\s]", "", keyword).strip()
        tech_regex = (
            f"{kw_clean}|tech|software|digital|labs|systems|solutions|cloud|data|ai|cyber|infotech|technologies|soft"
            if kw_clean
            else "tech|software|digital|labs|systems|solutions|cloud|data|ai|cyber|infotech|technologies|soft"
        )
        osm_cap = (limit * 2) if limit is not None else 250
        overpass_query = f"""
        [out:json][timeout:12];
        (
          node["office"~"it|software|telecommunication|research"]({south},{west},{north},{east});
          way["office"~"it|software|telecommunication|research"]({south},{west},{north},{east});
          node["name"~"{tech_regex}",i]["website"]({south},{west},{north},{east});
          way["name"~"{tech_regex}",i]["website"]({south},{west},{north},{east});
          node["name"~"{tech_regex}",i]["contact:website"]({south},{west},{north},{east});
          way["name"~"{tech_regex}",i]["contact:website"]({south},{west},{north},{east});
        );
        out center {osm_cap};
        """
        ov_resp = await client.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": overpass_query},
            headers={"User-Agent": API_USER_AGENT},
            timeout=14.0,
        )
        if ov_resp.status_code != 200:
            return []
        elements = ov_resp.json().get("elements", [])
        for el in elements:
            tags = el.get("tags") or {}
            name = (tags.get("name") or "").strip()
            if not name:
                continue
            website = _normalize_url(
                tags.get("website") or tags.get("contact:website") or tags.get("url")
            )
            raw_email = (tags.get("email") or tags.get("contact:email") or "").strip()
            emails: list[str] = []
            if raw_email:
                norm, _ = validate_contact_email(raw_email, verify_mx=False)
                if norm:
                    emails.append(norm)
            if website or emails:
                results.append(
                    _RawCompany(
                        name=name,
                        website=website,
                        emails=emails,
                        source="OpenStreetMap",
                    )
                )
    except Exception as exc:
        logger.warning("OSM Overpass lookup skipped for city=%s: %s", city, exc)
    return results


async def _fetch_wikidata_companies(
    client: httpx.AsyncClient, city: str, limit: int | None
) -> list[_RawCompany]:
    results: list[_RawCompany] = []
    try:
        search_resp = await client.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "search": city,
                "language": "en",
                "format": "json",
                "limit": 3,
            },
            headers={"User-Agent": API_USER_AGENT},
            timeout=8.0,
        )
        if search_resp.status_code != 200:
            return []
        hits = search_resp.json().get("search") or []
        if not hits:
            return []

        city_qids = " ".join(f"wd:{h['id']}" for h in hits[:2])
        wikidata_cap = (limit * 2) if limit is not None else 200
        sparql = f"""
        SELECT DISTINCT ?companyLabel ?website ?email WHERE {{
          VALUES ?city {{ {city_qids} }}
          ?company (wdt:P159|wdt:P131) ?loc .
          ?loc wdt:P131* ?city .
          {{
            ?company wdt:P31/wdt:P279* wd:Q1058914 .
          }} UNION {{
            ?company wdt:P452 ?ind .
            VALUES ?ind {{ wd:Q11661 wd:Q638608 wd:Q18388277 wd:Q880371 wd:Q7397 }}
          }}
          OPTIONAL {{ ?company wdt:P856 ?website . }}
          OPTIONAL {{ ?company wdt:P968 ?email . }}
          FILTER(BOUND(?website) || BOUND(?email))
          SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
        }}
        LIMIT {wikidata_cap}
        """
        sp_resp = await client.get(
            "https://query.wikidata.org/sparql",
            params={"query": sparql, "format": "json"},
            headers={"User-Agent": API_USER_AGENT, "Accept": "application/sparql-results+json"},
            timeout=10.0,
        )
        if sp_resp.status_code != 200:
            return []
        bindings = sp_resp.json().get("results", {}).get("bindings", [])
        for row in bindings:
            name = row.get("companyLabel", {}).get("value", "").strip()
            if not name or name.startswith("Q"):
                continue
            website = _normalize_url(row.get("website", {}).get("value"))
            raw_email = row.get("email", {}).get("value", "").replace("mailto:", "").strip()
            emails: list[str] = []
            if raw_email:
                norm, _ = validate_contact_email(raw_email, verify_mx=False)
                if norm:
                    emails.append(norm)
            results.append(
                _RawCompany(
                    name=name,
                    website=website,
                    emails=emails,
                    source="Wikidata",
                )
            )
    except Exception as exc:
        logger.warning("Wikidata lookup skipped for city=%s: %s", city, exc)
    return results


async def _fetch_github_tech_orgs(
    client: httpx.AsyncClient, city: str, keyword: str, limit: int | None
) -> list[_RawCompany]:
    """Discover software/tech organizations in the city via GitHub Organizations search."""
    results: list[_RawCompany] = []
    try:
        per_page = min(limit * 2, 50) if limit is not None else 50
        query = f'location:"{city}" type:org'
        if keyword and keyword.lower() not in {"software", "tech", "it"}:
            query = f'{keyword} {query}'

        resp = await client.get(
            "https://api.github.com/search/users",
            params={"q": query, "per_page": per_page},
            headers={"User-Agent": API_USER_AGENT, "Accept": "application/vnd.github+json"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        items = resp.json().get("items") or []
        if not items:
            return []

        sem = asyncio.Semaphore(12)

        async def _read_org_profile(item: dict) -> _RawCompany | None:
            login = item.get("login")
            if not login:
                return None
            async with sem:
                try:
                    prof = await client.get(
                        f"https://github.com/{login}",
                        headers=WEB_HEADERS,
                        follow_redirects=True,
                        timeout=3.5,
                    )
                    if prof.status_code != 200:
                        return None
                    html = prof.text[:150000]
                    # Extract org display name
                    name_match = re.search(r"<title>([^<·]+)", html)
                    org_name = (
                        name_match.group(1).strip() if name_match else login
                    )
                    # Extract public website link from org header
                    website = None
                    for url_match in re.findall(
                        r'itemprop=["\']url["\'][^>]*href=["\']([^"\']+)["\']|'
                        r'href=["\']([^"\']+)["\'][^>]*itemprop=["\']url["\']',
                        html,
                        flags=re.IGNORECASE,
                    ):
                        candidate = url_match[0] or url_match[1]
                        norm_u = _normalize_url(candidate)
                        if norm_u and "github.com" not in norm_u:
                            website = norm_u
                            break
                    emails, _ = extract_public_emails_from_html(html)
                    if not website and not emails:
                        return None
                    return _RawCompany(
                        name=org_name,
                        website=website,
                        emails=emails,
                        source="GitHub",
                    )
                except Exception:
                    return None

        org_rows = await asyncio.gather(*[_read_org_profile(it) for it in items])
        results = [r for r in org_rows if r is not None]
    except Exception as exc:
        logger.warning("GitHub org lookup skipped for city=%s: %s", city, exc)
    return results


async def _enrich_company_from_website(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    company: _RawCompany,
    city: str,
    hunter_api_key: str,
) -> DiscoveredCompany:
    domain = _extract_domain(company.website)
    emails_set: set[str] = set(company.emails)
    careers_url: str | None = None

    async with sem:
        if company.website:
            try:
                resp = await client.get(
                    company.website,
                    headers=WEB_HEADERS,
                    follow_redirects=True,
                    timeout=3.5,
                )
                if resp.status_code == 200 and "text/html" in resp.headers.get("content-type", ""):
                    page_emails, links = extract_public_emails_from_html(resp.text[:250000])
                    emails_set.update(page_emails)

                    # Always scan hiring/contact subpages if we haven't found a hiring email yet
                    has_hiring_already = any(is_hiring_email(e) for e in emails_set)
                    if not has_hiring_already:
                        seen_urls: set[str] = {company.website, str(resp.url)}
                        hiring_targets: list[str] = []
                        other_targets: list[str] = []
                        for raw_link in links:
                            resolved = urljoin(str(resp.url), raw_link)
                            if _extract_domain(resolved) == domain and resolved not in seen_urls:
                                seen_urls.add(resolved)
                                if any(
                                    k in resolved.lower()
                                    for k in ("career", "job", "hiring", "join-us", "work-with-us")
                                ):
                                    careers_url = careers_url or resolved
                                    hiring_targets.append(resolved)
                                else:
                                    other_targets.append(resolved)

                        extra_targets = [*hiring_targets[:2], *other_targets[:1]]
                        if domain:
                            for fallback_path in ("/careers", "/jobs", "/contact"):
                                fallback_url = f"https://{domain}{fallback_path}"
                                if fallback_url not in seen_urls and len(extra_targets) < 3:
                                    extra_targets.append(fallback_url)

                        async def _fetch_sub(url: str) -> list[str]:
                            try:
                                sr = await client.get(
                                    url,
                                    headers=WEB_HEADERS,
                                    follow_redirects=True,
                                    timeout=2.5,
                                )
                                if sr.status_code == 200 and "text/html" in sr.headers.get(
                                    "content-type", ""
                                ):
                                    sub_emails, _ = extract_public_emails_from_html(
                                        sr.text[:250000]
                                    )
                                    return sub_emails
                            except Exception:
                                pass
                            return []

                        sub_results = await asyncio.gather(
                            *[_fetch_sub(u) for u in extra_targets[:3]]
                        )
                        for sub_list in sub_results:
                            emails_set.update(sub_list)
            except Exception:
                pass

        # Optional Hunter.io Domain Search enrichment if key is configured
        if hunter_api_key and domain and not emails_set:
            try:
                h_resp = await client.get(
                    "https://api.hunter.io/v2/domain-search",
                    params={"domain": domain, "api_key": hunter_api_key, "limit": 5},
                    timeout=3.5,
                )
                if h_resp.status_code == 200:
                    for item in h_resp.json().get("data", {}).get("emails", []):
                        addr = item.get("value")
                        if addr:
                            norm, _ = validate_contact_email(addr, verify_mx=False)
                            if norm:
                                emails_set.add(norm)
            except Exception:
                pass

    sorted_emails = sorted(emails_set, key=_score_email)
    hiring_list = [e for e in sorted_emails if is_hiring_email(e)]
    return DiscoveredCompany(
        company_name=company.name,
        city=city.strip(),
        website=company.website,
        domain=domain,
        emails=sorted_emails,
        hiring_emails=hiring_list,
        primary_email=sorted_emails[0] if sorted_emails else None,
        source=company.source,
        careers_url=careers_url,
    )


def _finalize_search_response(
    enriched: list[DiscoveredCompany],
    *,
    city: str,
    keyword: str,
    hiring_only: bool,
) -> CompanySearchResponse:
    results: list[DiscoveredCompany] = []
    for comp in enriched:
        hiring_emails = comp.hiring_emails or [e for e in comp.emails if is_hiring_email(e)]
        if hiring_only:
            filtered_emails = hiring_emails
            primary = filtered_emails[0] if filtered_emails else None
        else:
            filtered_emails = comp.emails
            primary = comp.primary_email or (filtered_emails[0] if filtered_emails else None)

        results.append(
            DiscoveredCompany(
                company_name=comp.company_name,
                city=comp.city,
                website=comp.website,
                domain=comp.domain,
                emails=filtered_emails,
                hiring_emails=hiring_emails,
                primary_email=primary,
                source=comp.source,
                careers_url=comp.careers_url,
            )
        )

    enriched_sorted = sorted(
        results,
        key=lambda c: (
            0 if c.hiring_emails else (1 if c.primary_email else 2),
            c.company_name.lower(),
        ),
    )
    with_emails = sum(1 for c in enriched_sorted if c.primary_email)
    with_hiring = sum(1 for c in enriched_sorted if c.hiring_emails)
    return CompanySearchResponse(
        city=city,
        keyword=keyword,
        total_found=len(enriched_sorted),
        with_emails_count=with_emails,
        with_hiring_emails_count=with_hiring,
        companies=enriched_sorted,
    )


async def find_tech_companies_in_city(
    city: str,
    keyword: str = "software",
    limit: int | None = 20,
    hiring_only: bool = False,
) -> CompanySearchResponse:
    """Discover real tech companies in a city from open directories and extract public contact emails."""
    settings = get_settings()
    clean_city = city.strip()
    clean_keyword = keyword.strip() or "software"

    async with httpx.AsyncClient() as client:
        github_task = _fetch_github_tech_orgs(client, clean_city, clean_keyword, limit)
        wikidata_task = _fetch_wikidata_companies(client, clean_city, limit)
        osm_task = _fetch_osm_companies(client, clean_city, clean_keyword, limit)
        github_rows, wikidata_rows, osm_rows = await asyncio.gather(
            github_task, wikidata_task, osm_task
        )

        # Merge & deduplicate by domain or normalized company name
        merged: list[_RawCompany] = []
        seen_keys: set[str] = set()
        max_merged = limit if limit is not None else 150
        for row in [*github_rows, *wikidata_rows, *osm_rows]:
            dom = _extract_domain(row.website)
            key = dom or row.name.lower()
            if key in seen_keys:
                continue
            seen_keys.add(key)
            merged.append(row)
            if len(merged) >= max_merged:
                break

        sem = asyncio.Semaphore(25)

        async def _guarded(comp: _RawCompany) -> DiscoveredCompany:
            try:
                return await asyncio.wait_for(
                    _enrich_company_from_website(
                        client, sem, comp, clean_city, settings.HUNTER_API_KEY
                    ),
                    timeout=6.5,
                )
            except Exception:
                dom = _extract_domain(comp.website)
                sorted_fallback = sorted(comp.emails, key=_score_email)
                return DiscoveredCompany(
                    company_name=comp.name,
                    city=clean_city,
                    website=comp.website,
                    domain=dom,
                    emails=sorted_fallback,
                    primary_email=sorted_fallback[0] if sorted_fallback else None,
                    source=comp.source,
                )

        tasks = [asyncio.create_task(_guarded(comp)) for comp in merged]
        done, pending = await asyncio.wait(tasks, timeout=18.0)
        enriched: list[DiscoveredCompany] = []
        for t in done:
            try:
                enriched.append(t.result())
            except Exception:
                pass
        for t, comp in zip(tasks, merged):
            if t in pending:
                t.cancel()
                dom = _extract_domain(comp.website)
                sorted_fallback = sorted(comp.emails, key=_score_email)
                enriched.append(
                    DiscoveredCompany(
                        company_name=comp.name,
                        city=clean_city,
                        website=comp.website,
                        domain=dom,
                        emails=sorted_fallback,
                        hiring_emails=[e for e in sorted_fallback if is_hiring_email(e)],
                        primary_email=sorted_fallback[0] if sorted_fallback else None,
                        source=comp.source,
                    )
                )

    return _finalize_search_response(
        enriched,
        city=clean_city,
        keyword=clean_keyword,
        hiring_only=hiring_only,
    )


async def scan_company_websites(
    websites: list[str],
    hiring_only: bool = False,
) -> CompanySearchResponse:
    """Scan a user-supplied list of company websites/domains for hiring and contact emails."""
    settings = get_settings()
    merged: list[_RawCompany] = []
    seen_domains: set[str] = set()

    for raw in websites:
        norm_url = _normalize_url(raw)
        if not norm_url:
            continue
        dom = _extract_domain(norm_url)
        if not dom or dom in seen_domains:
            continue
        seen_domains.add(dom)
        label = dom.split(".")[0].replace("-", " ").title()
        merged.append(_RawCompany(name=label, website=norm_url, source="Website Scan"))

    if not merged:
        return CompanySearchResponse(
            city="Custom Websites",
            keyword="hiring",
            total_found=0,
            with_emails_count=0,
            with_hiring_emails_count=0,
            companies=[],
        )

    async with httpx.AsyncClient() as client:
        sem = asyncio.Semaphore(25)
        tasks = [
            asyncio.create_task(
                asyncio.wait_for(
                    _enrich_company_from_website(
                        client, sem, comp, "Custom Websites", settings.HUNTER_API_KEY
                    ),
                    timeout=7.0,
                )
            )
            for comp in merged
        ]
        done, pending = await asyncio.wait(tasks, timeout=20.0)
        enriched: list[DiscoveredCompany] = []
        for t in done:
            try:
                enriched.append(t.result())
            except Exception:
                pass
        for t, comp in zip(tasks, merged):
            if t in pending:
                t.cancel()
                dom = _extract_domain(comp.website)
                enriched.append(
                    DiscoveredCompany(
                        company_name=comp.name,
                        city="Custom Websites",
                        website=comp.website,
                        domain=dom,
                        source=comp.source,
                    )
                )

    return _finalize_search_response(
        enriched,
        city="Custom Websites",
        keyword="hiring",
        hiring_only=hiring_only,
    )
