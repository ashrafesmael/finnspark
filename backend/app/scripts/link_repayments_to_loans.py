"""Fill in the loan number on repayments recorded without one.

Only the loan number is written: amounts, dates and everything else in the
ledger stay as they are, and no row is added or removed. A startup with several
loans gets its current one (the loan that replaced the restructured one).

    python3 -m app.scripts.link_repayments_to_loans            # show, change nothing
    python3 -m app.scripts.link_repayments_to_loans --apply
"""
import sys

from sqlalchemy import or_

from app.database import SessionLocal
from app.models import LoanRepayment, PaymentScheduleEntry
from app.routers.repayments import _loans_of, _payment_loan


def main(apply: bool):
    db = SessionLocal()
    linked = 0
    rows = db.query(LoanRepayment).filter(or_(
        LoanRepayment.loan_number.is_(None), LoanRepayment.loan_number == "")).order_by(
        LoanRepayment.business_id, LoanRepayment.payment_date).all()
    for r in rows:
        loans = _loans_of(db.query(PaymentScheduleEntry).filter(
            PaymentScheduleEntry.case_id == r.case_id).all()) if r.case_id else {}
        number = _payment_loan("", loans) if loans else ""
        print(f"#{r.id} {r.payment_date} {r.amount_jod:>9.2f} JOD {r.business.name:36} "
              f"-> {number or 'no loan schedule, left blank'}   {(r.notes or '')[:60]}")
        if number:
            r.loan_number = number
            linked += 1
    if apply:
        db.commit()
    else:
        db.rollback()
    print(f"{linked} of {len(rows)} {'linked' if apply else 'would be linked (nothing changed)'}")


if __name__ == "__main__":
    main("--apply" in sys.argv[1:])
