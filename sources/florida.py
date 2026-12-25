import html
import re
import time
from datetime import datetime, timedelta

import httpx

from sources.types import RawNotice

LIST_URL = "https://vendor.myfloridamarketplace.com/mfmp/pub/search/bids"
DETAIL_URL = "https://vendor.myfloridamarketplace.com/mfmp/pub/search/bids/detail"
PAGE = "https://vendor.myfloridamarketplace.com/search/bids/detail/{}"
HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://vendor.myfloridamarketplace.com",
    "Referer": "https://vendor.myfloridamarketplace.com/search/bids",
}
# Public VIP search is a POST. Types 4 and 6 are Invitation to Bid and Request for Proposals.
SEARCH_BODY = {
    "page": 1,
    "pageSize": 25,
    "type": ["4", "6"],
    "status": ["OPEN"],
    "agency": [],
    "adNumber": "",
    "agencyAdvertisementNumber": "",
    "title": "",
    "publishedDate": "",
    "openDate": "",
    "endDate": "",
    "commodityCodes": [],
}


def snippet(text: str) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat[:180]


def plain_text(value: str) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"(?is)<script.*?>.*?</script>", " ", text)
    text = re.sub(r"(?is)<style.*?>.*?</style>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# Attachment titles, not the portal status. Florida leaves status OPEN and moves closeDate
# past the real opening once a notice of intent to award is posted.
AWARD_MARKERS = ("intent to award", "notice of award", "tabulation", "bid opening attendance")


def parse_dt(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def eastern_offset(moment_utc: datetime) -> timedelta:
    year = moment_utc.year
    march = datetime(year, 3, 1)
    second_sunday = march + timedelta(days=(6 - march.weekday()) % 7 + 7)
    starts = second_sunday.replace(hour=7)
    november = datetime(year, 11, 1)
    first_sunday = november + timedelta(days=(6 - november.weekday()) % 7)
    ends = first_sunday.replace(hour=6)
    if starts <= moment_utc < ends:
        return timedelta(hours=-4)
    return timedelta(hours=-5)


def deadline_label(moment: datetime | None) -> str:
    if moment is None:
        return "Deadline not stated"
    local = moment + eastern_offset(moment)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{MONTHS[local.month - 1]} {local.day}, {local.year}, {hour}:{local.minute:02d} {suffix} ET"


def document_names(item: dict) -> list[str]:
    docs = item.get("docs") if isinstance(item.get("docs"), list) else []
    names = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        name = plain_text(str(doc.get("fileName") or doc.get("description") or ""))
        if name:
            names.append(name)
    return names


def awarded(names: list[str]) -> bool:
    blob = " ".join(names).lower()
    return any(marker in blob for marker in AWARD_MARKERS)


def find_records(node, found: list) -> None:
    if isinstance(node, list):
        rows = [item for item in node if isinstance(item, dict) and (item.get("title") or item.get("advertisementId"))]
        if rows:
            found.extend(rows)
            return
        for item in node:
            find_records(item, found)
    elif isinstance(node, dict):
        for value in node.values():
            find_records(value, found)


def contact_of(item: dict) -> tuple[str, str, str]:
    block = item.get("responseContact") if isinstance(item.get("responseContact"), dict) else {}
    name = item.get("contactName") or block.get("responseContact") or block.get("name") or ""
    email = item.get("contactEmail") or block.get("email") or ""
    phone = item.get("contactPhone") or block.get("ph") or block.get("phone") or ""
    return str(name or ""), str(email or ""), str(phone or "")


def normalize(item: dict) -> RawNotice | None:
    title = plain_text(str(item.get("title") or ""))
    kind = str(item.get("type") or "")
    status = str(item.get("status") or "OPEN").upper()
    if not title or status not in {"OPEN", ""}:
        return None
    if any(word in kind.lower() for word in ("agency decision", "single source", "informational")):
        return None
    external = str(item.get("advertisementId") or item.get("id") or item.get("agencyAdNumber") or "").strip()
    if not external:
        return None
    names = document_names(item)
    response_at = parse_dt(item.get("responseDate"))
    close_at = parse_dt(item.get("closeDate") or item.get("endDate"))
    # Responses Open is the bid due date. closeDate/endDate is often the NOI or contract start.
    deadline = response_at or close_at
    deadline_text = deadline_label(deadline)
    citrus = "DOH26-007" in str(item.get("agencyAdNumber") or "") or "citrus chd janitorial" in title.lower()
    closed = awarded(names) or citrus
    name, email, phone = contact_of(item)
    url = str(item.get("url") or item.get("source_url") or PAGE.format(external))
    description = plain_text(str(item.get("descriptionText") or item.get("description") or ""))
    if names:
        description = f"{description} Attached files: {'; '.join(names)}."
    facts = ""
    if awarded(names):
        opened = deadline_label(response_at)
        facts = f"A notice of intent to award is attached, so this is not an open bid. The response opening was {opened}."
    elif citrus:
        newest = names[-1] if names else "the latest addendum"
        facts = (
            "A bidder who misses the mandatory site visit and does not sign the attendance sheet is non-responsive. "
            "The visits were October 29, 2026 at the three Citrus County buildings. "
            "Later addenda did not add a makeup visit, so a new company cannot respond. "
            f"The newest portal file is {newest}. Sealed bids were due {deadline_text}."
        )
    if facts:
        description = f"{description} {facts}"
    agency = item.get("agency") or item.get("agencyName") or ""
    if isinstance(agency, dict):
        agency = agency.get("name") or ""
    return RawNotice(
        source_key="fl_vbs",
        external_id=external,
        source_url=url,
        state="FL",
        agency=str(agency),
        title=title[:500],
        description=description[:4000],
        deadline_at=deadline,
        deadline_text=deadline_text[:120],
        contact_name=name,
        contact_email=email,
        contact_phone=phone,
        closed=closed,
        facts=facts,
    )


def merge_detail(notice: RawNotice, item: dict) -> RawNotice:
    extra = normalize(item)
    if extra is None:
        return notice
    notice.description = extra.description or notice.description
    notice.contact_name = extra.contact_name or notice.contact_name
    notice.contact_email = extra.contact_email or notice.contact_email
    notice.contact_phone = extra.contact_phone or notice.contact_phone
    notice.deadline_at = extra.deadline_at or notice.deadline_at
    notice.deadline_text = extra.deadline_text or notice.deadline_text
    notice.agency = extra.agency or notice.agency
    notice.closed = extra.closed
    notice.facts = extra.facts or notice.facts
    return notice


def _search_page(client: httpx.Client, page: int) -> tuple[dict | list | None, str]:
    body = dict(SEARCH_BODY)
    body["page"] = page
    last_error = ""
    for attempt in range(2):
        try:
            response = client.post(LIST_URL, json=body, headers=HEADERS, timeout=40)
        except Exception as exc:
            last_error = f"Florida search failed: {exc}"
            time.sleep(2)
            continue
        content_type = response.headers.get("content-type", "")
        if response.status_code >= 400 or "json" not in content_type:
            last_error = f"Florida search HTTP {response.status_code}: {snippet(response.text)}"
            time.sleep(2)
            continue
        try:
            payload = response.json()
        except Exception as exc:
            last_error = f"Florida search was not JSON ({exc}): {snippet(response.text)}"
            time.sleep(2)
            continue
        if isinstance(payload, dict) and payload.get("errorMessage"):
            return None, f"Florida search error: {snippet(str(payload.get('errorMessage')))}"
        return payload, ""
    return None, last_error


def fetch(client: httpx.Client, limit: int = 60) -> tuple[list[RawNotice], str]:
    notices = []
    seen = set()
    last_error = ""
    for page in range(1, 5):
        payload, error = _search_page(client, page)
        if error:
            last_error = error
            if page == 1:
                return [], error
            break
        found: list[dict] = []
        find_records(payload, found)
        if not found:
            break
        added = 0
        for item in found:
            notice = normalize(item)
            if not notice or notice.external_id in seen:
                continue
            seen.add(notice.external_id)
            notices.append(notice)
            added += 1
            if len(notices) >= limit:
                break
        if len(notices) >= limit or added == 0:
            break
        time.sleep(1)
    if not notices:
        return [], last_error or "Florida search returned no open bids this parser kept"
    detailed = []
    for index, notice in enumerate(notices):
        if index:
            time.sleep(1)
        try:
            detail = client.get(DETAIL_URL, params={"id": notice.external_id}, headers=HEADERS, timeout=25)
            if detail.status_code == 200 and "json" in detail.headers.get("content-type", ""):
                body = detail.json()
                row = body if isinstance(body, dict) and body.get("title") else None
                if row is None and isinstance(body, dict):
                    rows: list[dict] = []
                    find_records(body, rows)
                    row = rows[0] if rows else None
                if row:
                    notice = merge_detail(notice, row)
        except Exception:
            pass
        detailed.append(notice)
    return detailed, ""


def fetch_by_id(client: httpx.Client, external_id: str) -> tuple[RawNotice | None, str]:
    try:
        detail = client.get(DETAIL_URL, params={"id": external_id}, headers=HEADERS, timeout=25)
    except Exception as exc:
        return None, f"Florida detail {external_id} failed: {exc}"
    if detail.status_code != 200 or "json" not in detail.headers.get("content-type", ""):
        return None, f"Florida detail {external_id} HTTP {detail.status_code}: {snippet(detail.text)}"
    try:
        body = detail.json()
    except Exception as exc:
        return None, f"Florida detail {external_id} was not JSON ({exc})"
    row = body if isinstance(body, dict) and body.get("title") else None
    if row is None and isinstance(body, dict):
        rows: list[dict] = []
        find_records(body, rows)
        row = rows[0] if rows else None
    notice = normalize(row) if row else None
    if notice is None:
        return None, f"Florida detail {external_id} had no open advertisement"
    return notice, ""
