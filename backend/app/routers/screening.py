"""AML screening of finnspark businesses and their founders via finnverify.

The manual "Screen now" action POSTs the business (and each founder) to the
finnverify machine-to-machine API on localhost; finnverify runs its full
screening (sanctions, PEP, adverse media, jurisdiction) and registers the
analysis, and the result (risk level, flags, report URL) is stored here against
the business.
"""
import logging
import os
import re
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..config import config
from ..countries import COUNTRIES
from ..database import get_db
from ..deps import require_branch_access
from ..models import Business, BusinessFounder, Document, ScreeningRecord

logger = logging.getLogger(__name__)
router = APIRouter(tags=["screening"])


class ScreenNowIn(BaseModel):
    include_founders: bool = True
    include_business: bool = False   # the entrepreneur is the screening subject;
                                     # the startup organization is optional
    country: str | None = None       # the organization's country of registration
    nationalities: dict[int, str] = {}   # founder id -> country name


def _founder_name(f: BusinessFounder) -> str:
    return f"{f.first_name or ''} {f.last_name or ''}".strip()


def _require_country(value: str | None, subject: str) -> str:
    """Refuse to screen without a country: finnverify could not check it."""
    if value not in COUNTRIES:
        raise HTTPException(status_code=422, detail=(
            f"{subject} is required before screening. "
            "If the page does not ask for it, refresh and try again."))
    return value


def _screen_one(db: Session, business: Business, subject_type: str, name: str,
                country: str | None, user_id: int | None,
                doc_path: str | None = None, doc_name: str | None = None) -> ScreeningRecord:
    """Screen one subject via finnverify and store the result. With no country,
    finnverify takes it from the ID document, or refuses if it cannot."""
    rec = ScreeningRecord(
        branch_id=business.branch_id, business_id=business.id,
        subject_type=subject_type, subject_name=name, status="queued",
        created_by_id=user_id)
    db.add(rec)
    db.flush()

    payload = {
        "entity_name": name,
        "entity_type": "organization" if subject_type == "business" else "individual",
        "reference": f"finnspark:{business.id}:{subject_type}",
        "callback_url": f"{config.PUBLIC_BASE_URL}/api/screening/{business.branch_id}/{business.id}/callback/",
        "callback_key": config.FINNVERIFY_API_KEY,
    }
    if country:
        payload["country" if subject_type == "business" else "nationality"] = country
    payload["require_country"] = True
    if doc_path and os.path.exists(doc_path):
        import base64
        with open(doc_path, "rb") as fh:
            payload["document_b64"] = base64.b64encode(fh.read()).decode()
        payload["document_filename"] = doc_name or os.path.basename(doc_path)

    try:
        r = httpx.post(
            f"{config.FINNVERIFY_API_URL}/integration/screen",
            json=payload,
            headers={"X-Portal-Key": config.FINNVERIFY_API_KEY},
            timeout=120.0,
        )
        data = r.json()
        if r.status_code != 200 or not data.get("ok"):
            raise RuntimeError(str(data.get("detail") or data)[:300])
        rec.analysis_id = data["analysis_id"]
        rec.risk_level = data["risk_level"]
        rec.risk_score = data.get("risk_score")
        rec.flags = data.get("flags") or []
        rec.report_url = data.get("report_url")
        rec.payload = {**(data.get("analysis") or {}), "country": data.get("country"),
                       "country_source": data.get("country_source")}
        rec.pdf_base64 = data.get("report_pdf_base64")
        rec.status = "completed"
        rec.screened_at = datetime.utcnow()
    except Exception as e:
        rec.status = "failed"
        logger.exception("screening failed for %s (%s)", name, subject_type)
        rec.flags = [f"Screening failed: {e}"]
    return rec


def _id_documents(db: Session, business: Business, founders: list) -> dict:
    """The uploaded document sent with each founder: one each, newest first.
    finnverify checks the name on it, so a mismatched one is never relied on."""
    docs = db.query(Document).filter(
        Document.business_id == business.id,
        Document.branch_id == business.branch_id,
    ).order_by(Document.created_at.desc()).all()
    docs = [d for d in docs if (d.mime or "").startswith(("image/", "application/pdf"))
            and os.path.exists(os.path.join(config.MEDIA_DIR, d.file_path))]
    return {f.id: d for f, d in zip(founders, docs)}


@router.get("/screening/countries/")
def screening_countries():
    return COUNTRIES


@router.get("/screening/{branch_id}/{business_id}/founders/")
def screening_founders(branch_id: int, business_id: int, ctx=Depends(require_branch_access())):
    """Who would be screened, their saved nationality and whether an ID will be read."""
    db: Session = ctx["db"]
    business = db.get(Business, business_id)
    if not business or business.branch_id != branch_id:
        raise HTTPException(status_code=404, detail="Business not found.")
    founders = [f for f in business.founders if _founder_name(f)]
    docs = _id_documents(db, business, founders)
    return [{"id": f.id, "name": _founder_name(f), "nationality": f.nationality,
             "document": docs[f.id].name if f.id in docs else None} for f in founders]


@router.post("/screening/{branch_id}/{business_id}/screen-now/")
def screen_now(branch_id: int, business_id: int, data: ScreenNowIn | None = None,
               ctx=Depends(require_branch_access())):
    """Manual 'Screen now': screen the business and (optionally) each founder via
    finnverify. Synchronous — returns the full results for immediate display."""
    db: Session = ctx["db"]
    user = ctx["user"]
    data = data or ScreenNowIn()

    if not config.FINNVERIFY_API_KEY:
        raise HTTPException(status_code=503,
                            detail="Screening integration is not configured (FINNVERIFY_API_KEY missing).")

    business = db.get(Business, business_id)
    if not business or business.branch_id != branch_id:
        raise HTTPException(status_code=404, detail="Business not found.")

    # every country is settled before the first (paid) screening starts
    founders = [f for f in business.founders if _founder_name(f)] if data.include_founders else []
    id_docs = _id_documents(db, business, founders)
    if data.include_business:
        _require_country(data.country, "The startup's country of registration")
    stated_by_staff = {}
    for f in founders:
        # An ID document is always read, unless staff answered because it could
        # not be used. The saved nationality only serves founders without one.
        stated = data.nationalities.get(f.id) or (None if f.id in id_docs else f.nationality)
        if stated or f.id not in id_docs:
            _require_country(stated, f"{_founder_name(f)}'s nationality")
        stated_by_staff[f.id] = stated
        f.nationality = stated or f.nationality

    records = []

    # the startup organization — optional (off by default)
    if data.include_business:
        records.append(_screen_one(db, business, "business", business.name, data.country, user.id))

    # the entrepreneur(s) — natural person screening (default). Any KYC identity
    # documents uploaded for the business are sent along for OCR + extraction,
    # which enriches finnverify's screening (DOB, nationality, ...).
    if data.include_founders:
        for f in founders:
            doc = id_docs.get(f.id)
            rec = _screen_one(
                db, business, "founder", _founder_name(f), stated_by_staff[f.id], user.id,
                doc_path=os.path.join(config.MEDIA_DIR, doc.file_path) if doc else None,
                doc_name=doc.name if doc else None)
            records.append(rec)
            if rec.status == "completed" and not stated_by_staff[f.id]:
                f.nationality = rec.payload["country"]   # read from the document

    db.commit()
    db.refresh(business)
    return {
        "ok": True,
        "business_id": business.id,
        "results": [_screening_ser(r) for r in records],
        "summary": {
            "highest_risk": _highest([r.risk_level for r in records]),
            "completed": sum(1 for r in records if r.status == "completed"),
            "failed": sum(1 for r in records if r.status == "failed"),
        },
    }


@router.get("/screening/{branch_id}/{business_id}/report/{record_id}/")
def screening_report_pdf(branch_id: int, business_id: int, record_id: int,
                         ctx=Depends(require_branch_access())):
    """The stored finnverify PDF report for one screening record."""
    db: Session = ctx["db"]
    from fastapi.responses import Response
    r = db.get(ScreeningRecord, record_id)
    if not r or r.branch_id != branch_id or r.business_id != business_id or not r.pdf_base64:
        raise HTTPException(status_code=404, detail="PDF report not found.")
    import base64
    pdf = base64.b64decode(r.pdf_base64)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", r.subject_name) or "screening"
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="screening_{safe}_{record_id}.pdf"'})


def _render_pages(record: ScreeningRecord) -> list:
    """Render the stored PDF report to per-page PNGs with poppler (pdftoppm).

    The browser's PDF plugin is unreliable inside iframes/embeds (a disabled
    plugin renders a dead frame), so pages are rasterised server-side and
    served as images - the same approach DevX uses. Pages are cached on disk,
    keyed by the report hash so a re-screen never serves a stale render.
    """
    import base64 as _b64
    import hashlib
    import subprocess
    import tempfile
    from pathlib import Path

    pdf = _b64.b64decode(record.pdf_base64)
    digest = hashlib.sha256(pdf).hexdigest()[:12]
    cache_dir = Path(config.MEDIA_DIR) / ".pages" / f"{record.id}-{digest}"
    pngs = sorted(cache_dir.glob("page-*.png"))
    if pngs:
        return pngs
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fscreen-") as tmp:
        pdf_path = Path(tmp) / "report.pdf"
        pdf_path.write_bytes(pdf)
        subprocess.run(
            ["pdftoppm", "-png", "-r", "110", str(pdf_path), str(cache_dir / "page")],
            check=True, timeout=60,
        )
    return sorted(cache_dir.glob("page-*.png"))


@router.get("/screening/{branch_id}/{business_id}/report/{record_id}/pages/")
def screening_report_page_count(branch_id: int, business_id: int, record_id: int,
                                ctx=Depends(require_branch_access())):
    db: Session = ctx["db"]
    r = db.get(ScreeningRecord, record_id)
    if not r or r.branch_id != branch_id or r.business_id != business_id or not r.pdf_base64:
        raise HTTPException(status_code=404, detail="PDF report not found.")
    return {"pages": len(_render_pages(r))}


@router.get("/screening/{branch_id}/{business_id}/report/{record_id}/pages/{page}/")
def screening_report_page(branch_id: int, business_id: int, record_id: int, page: int,
                          ctx=Depends(require_branch_access())):
    db: Session = ctx["db"]
    r = db.get(ScreeningRecord, record_id)
    if not r or r.branch_id != branch_id or r.business_id != business_id or not r.pdf_base64:
        raise HTTPException(status_code=404, detail="PDF report not found.")
    pages = _render_pages(r)
    if page < 1 or page > len(pages):
        raise HTTPException(status_code=404, detail="Page out of range.")
    from fastapi.responses import Response
    return Response(content=pages[page - 1].read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=86400"})


@router.get("/screening/{branch_id}/{business_id}/")
def screening_history(branch_id: int, business_id: int, ctx=Depends(require_branch_access())):
    db: Session = ctx["db"]
    rows = db.query(ScreeningRecord).filter(
        ScreeningRecord.branch_id == branch_id,
        ScreeningRecord.business_id == business_id,
    ).order_by(ScreeningRecord.created_at.desc()).limit(50).all()
    return {"results": [_screening_ser(r) for r in rows], "count": len(rows)}


RISK_ORDER = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}


def _highest(levels):
    levels = [l for l in levels if l]
    return max(levels, key=lambda l: RISK_ORDER.get(l, 0)) if levels else None


def _screening_ser(r: ScreeningRecord) -> dict:
    return {
        "id": r.id, "subject_type": r.subject_type, "subject_name": r.subject_name,
        "analysis_id": r.analysis_id, "risk_level": r.risk_level,
        "risk_score": r.risk_score, "flags": r.flags or [],
        "status": r.status, "report_url": r.report_url,
        "has_pdf": bool(r.pdf_base64),
        "payload": r.payload or {},
        "screened_at": r.screened_at.isoformat() if r.screened_at else None,
    }
