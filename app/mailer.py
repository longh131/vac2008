import hashlib
import re
import smtplib
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Setting

settings = get_settings()

LOCAL_OK = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
DOMAIN_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="vac2008-unsub")


def unsub_token(user_id: int) -> str:
    return signer().dumps({"uid": user_id})


def read_unsub_token(token: str) -> int | None:
    try:
        data = signer().loads(token, max_age=60 * 60 * 24 * 180)
    except (BadSignature, SignatureExpired):
        return None
    try:
        return int(data["uid"])
    except (KeyError, TypeError, ValueError):
        return None


def canonical_email(value: str) -> str:
    email = (value or "").strip().lower()
    if email.count("@") != 1:
        return email
    local, domain = email.split("@")
    if domain in {"gmail.com", "googlemail.com"}:
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def valid_login_email(value: str) -> bool:
    email = (value or "").strip()
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    if not local or not domain or len(local) > 64:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    if not LOCAL_OK.fullmatch(local):
        return False
    labels = domain.lower().split(".")
    if len(labels) < 2 or any(not label or not DOMAIN_LABEL.fullmatch(label) for label in labels):
        return False
    if len(labels[-1]) < 2:
        return False
    return True


def block_key(email: str) -> str:
    digest = hashlib.sha256(canonical_email(email).encode()).hexdigest()
    return f"mb:{digest}"


def is_blocked(db: Session, email: str) -> bool:
    return db.get(Setting, block_key(email)) is not None


def block_email(db: Session, email: str, reason: str) -> None:
    key = block_key(email)
    value = f"{email.strip().lower()}\n{reason[:400]}"
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))


def smtp_code(exc: BaseException) -> int | None:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        for item in exc.recipients.values():
            if item:
                return int(item[0])
        return None
    if isinstance(exc, smtplib.SMTPResponseException):
        return int(exc.smtp_code)
    return None


def classify_smtp(code: int | None) -> str:
    if code is None:
        return "error"
    if code in {450, 451, 452}:
        return "tempfail"
    if 500 <= code <= 599:
        return "blocked"
    return "error"


def _build_message(to: str, subject: str, body: str, extra_headers: dict[str, str] | None = None) -> EmailMessage:
    from_addr = settings.smtp_from or settings.smtp_user or f"contact@{settings.domain}"
    message = EmailMessage()
    message["From"] = formataddr(("Vendor Access Club", from_addr))
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=settings.domain)
    message["Reply-To"] = from_addr
    for key, value in (extra_headers or {}).items():
        message[key] = value
    message.set_content(body, charset="utf-8", cte="8bit")
    return message


def _send_once(message: EmailMessage) -> None:
    smtp = smtplib.SMTP_SSL(settings.smtp_host, int(settings.smtp_port), timeout=20)
    try:
        if settings.configured(settings.smtp_user):
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(message)
    finally:
        smtp.quit()


def send_mail(to: str, subject: str, body: str, extra_headers: dict[str, str] | None = None) -> str:
    if not settings.smtp_host or int(settings.smtp_port) != 465:
        return "smtp-not-configured"
    message = _build_message(to, subject, body, extra_headers)
    last = "error"
    for attempt in range(2):
        try:
            _send_once(message)
            return "sent"
        except Exception as exc:
            last = classify_smtp(smtp_code(exc))
            if last != "tempfail" or attempt:
                return last
            time.sleep(2)
    return last
