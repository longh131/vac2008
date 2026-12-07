from datetime import datetime, timedelta

IP_LIMIT = 5
IP_WINDOW = timedelta(hours=1)
EMAIL_WINDOW = timedelta(minutes=15)

_ip_hits: dict[str, list[datetime]] = {}
_recent_links: dict[str, tuple[str, datetime]] = {}


def client_ip(request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded[:80]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def too_many_from_ip(ip: str) -> bool:
    now = datetime.utcnow()
    hits = [stamp for stamp in _ip_hits.get(ip, []) if now - stamp < IP_WINDOW]
    if len(hits) >= IP_LIMIT:
        _ip_hits[ip] = hits
        return True
    hits.append(now)
    _ip_hits[ip] = hits
    return False


def remember_link(email: str, token: str) -> None:
    _recent_links[email] = (token, datetime.utcnow())


def reset() -> None:
    _ip_hits.clear()
    _recent_links.clear()


def reuse_link(email: str) -> str | None:
    row = _recent_links.get(email)
    if not row:
        return None
    token, stamp = row
    if datetime.utcnow() - stamp >= EMAIL_WINDOW:
        _recent_links.pop(email, None)
        return None
    return token
