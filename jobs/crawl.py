import time
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import enrich
from app.models import CrawlRun, Opportunity
from app.services import text_hash
from sources.austin import attach_contact
from sources.austin import fetch as fetch_austin
from sources.florida import fetch as fetch_florida
from sources.florida import fetch_by_id as fetch_florida_id
from sources.types import RawNotice

UA = "VendorAccessClub/1.0 (+https://vac2008.com; public procurement summary)"
# Public listing floor for a 1–10 person shop. Below this stays hidden.
FIT_MIN = 50
PICK_PER_SOURCE = 40
TOO_BIG = (
    "statewide", "prequalification", "design-build", "design build",
    "staff augmentation", "lobbyist", "aircraft", "million",
)
SMB_WORDS = (
    "hvac", "plumb", "janitor", "custod", "landscape", "mowing", "lawn",
    "clean", "roof", "electrical", "repair", "maintenance", "pest",
    "supply", "supplies", "delivery", "paint", "floor", "door",
)
TRADE_RESCUE = (
    "hvac", "plumb", "janitor", "custod", "mowing", "lawn", "door",
    "paint", "roof", "electrical",
)


def too_big(notice: RawNotice) -> bool:
    blob = f"{notice.title} {notice.description}".lower()
    return any(word in blob for word in TOO_BIG)


def notice_from_row(row: Opportunity) -> RawNotice:
    return RawNotice(
        source_key=row.source_key,
        external_id=row.external_id,
        source_url=row.source_url,
        state=row.state,
        agency=row.city_or_agency,
        title=row.title_raw or row.title_clean,
        description=row.raw_text or row.summary_plain or "",
        deadline_at=row.deadline_at,
        deadline_text=row.deadline_text or "",
        contact_name=row.contact_name or "",
        contact_email=row.contact_email or "",
        contact_phone=row.contact_phone or "",
    )


def rescue_hidden(db: Session, run: CrawlRun) -> None:
    """Re-score hidden trade jobs the model marked too low for a small shop."""
    now = datetime.utcnow()
    rows = db.scalars(select(Opportunity).where(
        Opportunity.status == "hidden",
        Opportunity.source_key != "seed",
    )).all()
    rescued = 0
    for row in rows:
        if rescued >= 12:
            break
        if row.deadline_at and row.deadline_at < now:
            continue
        blob = f"{row.title_raw} {row.title_clean} {row.summary_plain}".lower()
        if any(word in blob for word in TOO_BIG):
            continue
        if not any(word in blob for word in TRADE_RESCUE):
            continue
        if row.fit_score >= FIT_MIN:
            row.status = "active"
            row.updated_at = now
            rescued += 1
            continue
        card = enrich(notice_from_row(row))
        row.fit_score = card["fit_score"]
        row.fit_reason = card["fit_reason"]
        row.summary_plain = card["summary_plain"]
        row.category = card["category"]
        row.ai_status = card["ai_status"]
        row.updated_at = now
        if card["fit_score"] >= FIT_MIN:
            row.status = "active"
            rescued += 1
        run.updated += 1
        time.sleep(0.4)
    db.commit()


def rank(notices: list[RawNotice], limit: int) -> list[RawNotice]:
    def score(notice: RawNotice) -> int:
        blob = f"{notice.title} {notice.description}".lower()
        return sum(1 for word in SMB_WORDS if word in blob)

    ordered = sorted(notices, key=score, reverse=True)
    return ordered[:limit]


def save_notice(db: Session, notice: RawNotice, run: CrawlRun) -> None:
    blob = f"{notice.title}\n{notice.agency}\n{notice.description}"
    digest = text_hash(blob)
    existing = db.scalar(select(Opportunity).where(
        Opportunity.source_key == notice.source_key,
        Opportunity.external_id == notice.external_id,
    ))
    if too_big(notice) and not notice.closed:
        if existing and existing.status == "active":
            existing.status = "hidden"
            existing.updated_at = datetime.utcnow()
            run.updated += 1
        return
    if existing and existing.raw_hash == digest and existing.ai_status == "ok":
        existing.deadline_at = notice.deadline_at
        existing.deadline_text = notice.deadline_text
        if notice.contact_name:
            existing.contact_name = notice.contact_name[:200]
        if notice.contact_email:
            existing.contact_email = notice.contact_email[:200]
        if notice.contact_phone:
            existing.contact_phone = notice.contact_phone[:80]
        existing.updated_at = datetime.utcnow()
        if notice.closed or (notice.deadline_at and notice.deadline_at < datetime.utcnow() and existing.status == "active"):
            existing.status = "expired"
        if notice.facts and notice.facts not in (existing.summary_plain or ""):
            existing.summary_plain = f"{existing.summary_plain.rstrip()}\n\n{notice.facts}"
        past_due = bool(notice.deadline_at and notice.deadline_at < datetime.utcnow())
        if existing.status == "active" and existing.fit_score < FIT_MIN:
            existing.status = "hidden"
        elif (
            existing.status == "hidden"
            and existing.fit_score >= FIT_MIN
            and not past_due
            and not notice.closed
        ):
            existing.status = "active"
        run.updated += 1
        return
    card = enrich(notice)
    if card["ai_status"] == "ok":
        run.ai_ok += 1
    else:
        run.ai_failed += 1
    email = notice.contact_email
    phone = notice.contact_phone
    status = "active"
    if notice.closed or (notice.deadline_at and notice.deadline_at.date() < datetime.utcnow().date()):
        status = "expired"
    elif too_big(notice) or card["fit_score"] < FIT_MIN:
        status = "hidden"
    summary = card["summary_plain"]
    if notice.facts and notice.facts not in summary:
        summary = f"{summary.rstrip()}\n\n{notice.facts}"
    values = dict(
        source_url=notice.source_url,
        state=notice.state,
        city_or_agency=notice.agency,
        category=card["category"],
        title_raw=notice.title[:500],
        title_clean=card["title_clean"],
        estimated_budget=card["estimated_budget"],
        deadline_at=notice.deadline_at,
        deadline_text=notice.deadline_text[:120],
        summary_plain=summary,
        fit_score=card["fit_score"],
        fit_reason=card["fit_reason"],
        contact_name=notice.contact_name[:200],
        contact_email=email[:200],
        contact_phone=phone[:80],
        bid_email_draft=card["bid_email_draft"],
        raw_text=blob[:8000],
        raw_hash=digest,
        status=status,
        ai_status=card["ai_status"],
        updated_at=datetime.utcnow(),
    )
    if existing:
        for key, value in values.items():
            setattr(existing, key, value)
        run.updated += 1
        return
    db.add(Opportunity(source_key=notice.source_key, external_id=notice.external_id[:120], published_at=datetime.utcnow(), **values))
    run.inserted += 1


def run_crawl(db: Session) -> CrawlRun:
    fresh = db.scalar(select(CrawlRun).where(
        CrawlRun.finished_at.is_(None),
        CrawlRun.started_at >= datetime.utcnow() - timedelta(minutes=20),
    ))
    if fresh:
        return fresh
    run = CrawlRun(started_at=datetime.utcnow())
    db.add(run)
    db.commit()
    errors = []
    try:
        with httpx.Client(headers={"User-Agent": UA, "Accept": "application/json,text/html"}, follow_redirects=True) as client:
            for fetcher in (fetch_florida, fetch_austin):
                notices, error = fetcher(client)
                if error:
                    errors.append(error)
                if fetcher is fetch_florida:
                    seen = {notice.external_id for notice in notices}
                    stale_ids = db.scalars(select(Opportunity.external_id).where(
                        Opportunity.source_key == "fl_vbs",
                        Opportunity.status == "active",
                    )).all()
                    for external_id in list(stale_ids)[:20]:
                        if external_id in seen:
                            continue
                        time.sleep(1)
                        extra, detail_error = fetch_florida_id(client, external_id)
                        if detail_error:
                            errors.append(detail_error)
                        elif extra:
                            notices.append(extra)
                for notice in notices:
                    if notice.closed or too_big(notice):
                        save_notice(db, notice, run)
                db.commit()
                picked = rank(
                    [notice for notice in notices if not notice.closed and not too_big(notice)],
                    PICK_PER_SOURCE,
                )
                run.found += len(picked)
                for notice in picked:
                    if notice.source_key == "austin_tx":
                        attach_contact(client, notice)
                    save_notice(db, notice, run)
                    db.commit()
                    time.sleep(1.2)
    except Exception as exc:
        errors.append(str(exc))
    from app.services import retire_expired

    retire_expired(db)
    rescue_hidden(db, run)
    run.error = "\n".join(errors)[:4000]
    run.finished_at = datetime.utcnow()
    db.commit()
    return run


def main() -> None:
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        run = run_crawl(db)
        print(f"crawl {run.id}: found={run.found} inserted={run.inserted} updated={run.updated} error={run.error}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
