"""Each loan is settled by its own payments, and every payment has a loan."""
import io
from datetime import date, timedelta

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import (
    Business, DisbursementBatch, DisbursementItem, InvestmentCase, LoanRepayment, PaymentScheduleEntry, RepaymentBatch,
)
from app.scripts import link_repayments_to_loans

client = TestClient(app)
TODAY = date.today()


@pytest.fixture
def startup():
    """make(loans, payments): a startup with JOD loans {number: (instalments, all_flagged_paid)}.
    Instalments are 100 (90 principal + 10 interest), a month apart, three already due."""
    res = client.post("/auth/login/", json={"email": "admin@finnpact.jo", "password": "Admin123!"}).json()
    made = []

    class Startup:
        headers = {"Authorization": f"Bearer {res['access_token']}"}

        def __init__(self, name, loans, payments=()):
            with SessionLocal() as db:
                biz = Business(branch_id=1, name=name)
                db.add(biz)
                db.flush()
                case = InvestmentCase(branch_id=1, business_id=biz.id, company_name=name, currency="EUR",
                                      investment_amount=5000, forex_rate=0.8)
                db.add(case)
                db.flush()
                for k, (number, (count, closed)) in enumerate(loans.items()):
                    for i in range(count):
                        db.add(PaymentScheduleEntry(
                            case_id=case.id, loan_number=number, currency="JOD", amount=100,
                            principal_amount=90, interest_amount=10, paid=closed,
                            due_date=TODAY + timedelta(days=30 * (i - 2) + k)))
                for number, jod in payments:
                    db.add(LoanRepayment(branch_id=1, business_id=biz.id, case_id=case.id, loan_number=number,
                                         payment_date=TODAY, amount=jod / 0.8, amount_jod=jod,
                                         exchange_rate=0.8, status="completed"))
                paid_out = DisbursementBatch(branch_id=1, program_id=1, title="Loan disbursement (test)",
                                             status="processed", payment_date=TODAY - timedelta(days=90))
                db.add(paid_out)
                db.flush()
                db.add(DisbursementItem(batch_id=paid_out.id, business_id=biz.id, amount=1000, amount_jod=800,
                                        is_included=True))
                db.commit()
                self.batch_id = paid_out.id
                self.name, self.id, self.case_id = name, biz.id, case.id
            made.append(self)

        def ledger(self):
            return client.get(f"/api/repayments/1/startup/{self.id}/ledger/", headers=self.headers).json()

        def loan(self, number):
            return next(x for x in self.ledger()["loans"] if x["loan_number"] == number)

        def overview(self):
            return client.get(f"/api/repayments/1/loans-overview/?business_id={self.id}",
                              headers=self.headers).json()["results"][0]

        def pay(self, **body):
            return client.post("/api/repayments/1/", headers=self.headers, json={
                "business_id": self.id, "payment_date": str(TODAY), "amount": 125, "exchange_rate": 0.8, **body})

        def numbers(self):
            with SessionLocal() as db:
                return [r.loan_number for r in db.query(LoanRepayment).filter_by(
                    business_id=self.id).order_by(LoanRepayment.id)]

    yield Startup
    with SessionLocal() as db:
        for s in made:
            db.query(DisbursementItem).filter_by(batch_id=s.batch_id).delete()
            db.query(DisbursementBatch).filter_by(id=s.batch_id).delete()
            batches = {r.batch_id for r in db.query(LoanRepayment).filter_by(business_id=s.id) if r.batch_id}
            db.query(LoanRepayment).filter_by(business_id=s.id).delete()
            db.query(RepaymentBatch).filter(RepaymentBatch.id.in_(batches)).delete()
            db.query(PaymentScheduleEntry).filter_by(case_id=s.case_id).delete()
            db.query(Business).filter_by(id=s.id).update({"name": "deleted test startup"})
            db.query(InvestmentCase).filter_by(id=s.case_id).update({"investment_amount": 0})
        db.commit()


def test_a_recorded_payment_updates_the_arrears_panel(startup):
    s = startup("One Loan Ltd", {"9001": (6, False)}, [("9001", 100)])
    assert (s.loan("9001")["arrears"], s.loan("9001")["instalments_paid"]) == (200, 1)
    assert s.pay().status_code == 200                      # no loan given: there is only one
    assert s.numbers() == ["9001", "9001"]
    loan = s.loan("9001")
    assert (loan["scheduled_due_to_date"], loan["paid_to_date"], loan["arrears"]) == (300, 200, 100)
    assert loan["instalments_paid"] == 2 and loan["next_due_date"] == str(TODAY)


def test_a_payment_without_a_loan_number_is_still_counted(startup):
    s = startup("Unlinked Ltd", {"9001": (6, False)}, [("9001", 100), ("", 200)])
    assert s.loan("9001")["paid_to_date"] == 300 and s.loan("9001")["arrears"] == 0


def test_a_shortfall_from_rounding_stays_in_arrears_but_counts_as_paid(startup):
    s = startup("Rounding Ltd", {"9001": (6, False)}, [("9001", 299.46)])
    assert (s.loan("9001")["arrears"], s.loan("9001")["instalments_paid"]) == (0.54, 3)


def test_restructured_loan_leaves_only_the_new_loans_balance(startup):
    s = startup("Restructured Ltd", {"9008": (6, True), "9009": (8, False)}, [("9008", 250), ("9009", 150)])
    for figures in (s.ledger(), s.overview()):
        assert figures["outstanding_incl_charges_jod"] == 800 - 150
    led = s.ledger()
    assert led["principal_collected_eur"] + led["charges_collected_eur"] == led["total_repaid_eur"] == 500
    assert led["charges_collected_eur"] == 50              # 10% of each instalment is interest
    assert led["monthly"][-1]["closing_incl_charges_jod"] == 650
    assert (s.loan("9008")["arrears"], s.loan("9009")["arrears"]) == (0, 50)   # two due by today


def test_loan_must_be_chosen_when_there_are_several(startup):
    s = startup("Two Loans Ltd", {"9008": (6, True), "9009": (8, False)})
    res = s.pay()
    assert res.status_code == 422 and "9008, 9009" in res.json()["detail"]
    assert s.pay(loan_number="7777").status_code == 422
    assert s.numbers() == []
    created = s.pay(loan_number="9009").json()
    assert created["loan_number"] == "9009"
    moved = client.put(f"/api/repayments/1/{created['id']}/", headers=s.headers, json={"loan_number": "9008"})
    assert moved.json()["loan_number"] == "9008"
    assert [x["closed"] for x in s.overview()["loans"]] == [True, False]


def _upload(s, path, header, rows):
    wb = openpyxl.Workbook()
    for row in [header, *rows]:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return client.post(f"/api/repayments/1/{path}", headers=s.headers,
                       files={"file": ("p.xlsx", buf.getvalue())}).json()


def test_import_excel_sets_the_loan(startup):
    one = startup("Import Single Ltd", {"9001": (6, False)})
    two = startup("Import Double Ltd", {"9008": (6, True), "9009": (8, False)})
    header = ["Startup / Business Name *", "Payment Date *", "Amount (EUR) *", "FX Rate (EUR/JOD)",
              "Payment Method", "Reference / Receipt #", "Principal Portion (EUR)", "Notes", "Loan #"]
    row = lambda s, loan: [s.name, str(TODAY), 125, 0.8, "Cash", "", None, "", loan]
    res = _upload(one, "import/", header, [row(one, None), row(two, None), row(two, 9009.0)])
    assert res["imported_count"] == 2
    assert len(res["errors"]) == 1 and "more than one loan" in res["errors"][0]
    assert one.numbers() == ["9001"] and two.numbers() == ["9009"]
    # the sheet we hand out names the loan being repaid
    book = openpyxl.load_workbook(io.BytesIO(client.get(
        "/api/repayments/1/import-template/", headers=one.headers).content))
    filled = {r[0]: r[8] for r in book.active.iter_rows(min_row=5, values_only=True)}
    assert filled[one.name] == "9001" and filled[two.name] == "9009"


def test_batch_upload_sets_the_loan_or_reports_the_row(startup):
    two = startup("Batch Double Ltd", {"9008": (6, True), "9009": (8, False)})
    res = _upload(two, "batches/upload/", ["Startup", "Loan #", "Date of repayment", "Amount (JOD)"], [
        [two.name, "9009 (top-up)", str(TODAY), 100], [two.name, "", str(TODAY), 100]])
    assert two.numbers() == ["9009"]
    assert "more than one loan" in res["unmatched"][0]["reason"]


def test_link_script_only_fills_blank_loan_numbers(startup, capsys):
    s = startup("Backfill Ltd", {"9008": (6, True), "9009": (8, False)}, [("9008", 100), ("", 100)])
    link_repayments_to_loans.main(apply=False)
    assert s.numbers() == ["9008", ""]
    link_repayments_to_loans.main(apply=True)
    assert s.numbers() == ["9008", "9009"]


def test_upfront_fee_on_the_schedule_counts_in_the_statement(startup):
    s = startup("Upfront Fee Ltd", {"9001": (6, False)}, [("9001", 100)])
    with SessionLocal() as db:
        db.add(PaymentScheduleEntry(case_id=s.case_id, loan_number="9001", currency="JOD", amount=40,
                                    principal_amount=0, fee_amount=40, due_date=TODAY - timedelta(days=90)))
        db.add(LoanRepayment(branch_id=1, business_id=s.id, case_id=s.case_id, loan_number="9001",
                             payment_date=TODAY - timedelta(days=90), amount=50, amount_jod=40,
                             exchange_rate=0.8, status="completed", entry_type="fee"))
        db.commit()
    led, row = s.ledger(), s.overview()
    assert led["outstanding_incl_charges_jod"] == row["outstanding_incl_charges_jod"] == 500
    assert led["total_repaid_eur"] == row["total_repaid_eur"] == 175
    assert led["principal_collected_eur"] + led["charges_collected_eur"] == 175


def test_new_payments_use_the_rate_of_the_startups_latest_payment(startup):
    s = startup("Rate Ltd", {"9001": (6, False)})
    assert s.overview()["repayment_rate"] == 0.8           # no payment yet: the loan's own rate
    with SessionLocal() as db:
        db.query(InvestmentCase).filter_by(id=s.case_id).update({"forex_rate": 1.0})
        db.commit()
    assert s.overview()["repayment_rate"] == 0.826446      # nor a loan rate: the statements' 1.21
    assert s.pay(amount=713.9, exchange_rate=0.82644628).json()["amount_jod"] == 590
    assert s.overview()["repayment_rate"] == 0.826446
    assert s.pay(amount=713.9, exchange_rate=None).json()["amount_jod"] == 590
    header = ["Startup / Business Name *", "Payment Date *", "Amount (EUR) *", "FX Rate (EUR/JOD)",
              "Payment Method", "Reference / Receipt #", "Principal Portion (EUR)", "Notes", "Loan #"]
    res = _upload(s, "import/", header, [[s.name, str(TODAY), 713.9, None, "Cash", "", None, "", ""]])
    assert res["imported_count"] == 1
    assert s.loan("9001")["paid_to_date"] == 3 * 590


def test_editing_a_payment_keeps_the_jod_received(startup):
    s = startup("Edit Ltd", {"9001": (6, False)}, [("9001", 100)])
    with SessionLocal() as db:                             # stored rate does not reproduce the JOD
        db.query(LoanRepayment).filter_by(business_id=s.id).update({"exchange_rate": 0.76})
        db.commit()
        rid = db.query(LoanRepayment).filter_by(business_id=s.id).one().id
    edit = lambda **body: client.put(f"/api/repayments/1/{rid}/", headers=s.headers, json=body).json()["amount_jod"]
    assert edit(amount=125, exchange_rate=0.76, notes="corrected note") == 100
    assert edit(amount=250, exchange_rate=0.76) == 200
    assert edit(amount=250, exchange_rate=0.5) == 125
