"""Every screening sent to finnverify must carry a country."""
import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import config
from app.countries import COUNTRIES
from app.database import SessionLocal
from app.main import app
from app.models import Business, BusinessFounder, Document, ScreeningRecord
from app.routers import screening

client = TestClient(app)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A startup with two founders, and a stand-in for finnverify."""
    res = client.post("/auth/login/", json={"email": "admin@finnpact.jo", "password": "Admin123!"})
    data = res.json()
    branch = data["user"]["branches"][0]["id"]
    sent = []

    def finnverify(url, json, **kw):
        sent.append(json)
        stated = json.get("nationality") or json.get("country")
        country = stated or finnverify.on_document
        if not country:
            return httpx.Response(422, json={"detail": "Not screened: select the nationality"})
        return httpx.Response(200, json={
            "ok": True, "analysis_id": "a", "risk_level": "LOW", "country": country,
            "country_source": "partner" if stated else "document"})

    monkeypatch.setattr(config, "FINNVERIFY_API_KEY", "k", raising=False)
    monkeypatch.setattr(config, "MEDIA_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(screening.httpx, "post", finnverify)

    with SessionLocal() as db:
        biz = Business(branch_id=branch, name="Test Startup")
        biz.founders = [BusinessFounder(first_name="Jane", last_name="Smith"),
                        BusinessFounder(first_name="Omar", last_name="Ali"),
                        BusinessFounder(first_name="", last_name="")]   # unnamed: skipped
        db.add(biz)
        db.commit()
        biz_id, ids = biz.id, [f.id for f in biz.founders]

    def post(**body):
        return client.post(f"/api/screening/{branch}/{biz_id}/screen-now/", json=body,
                           headers={"Authorization": f"Bearer {data['access_token']}"})

    def upload(nationality):
        """An ID document for Jane (the first founder) that states `nationality`."""
        finnverify.on_document = nationality
        (tmp_path / "id.png").write_bytes(b"x")
        with SessionLocal() as db:
            db.add(Document(branch_id=branch, business_id=biz_id, name="Passport",
                            file_path="id.png", mime="image/png"))
            db.commit()

    post.upload = upload
    post.founders = lambda: client.get(f"/api/screening/{branch}/{biz_id}/founders/", headers={
        "Authorization": f"Bearer {data['access_token']}"}).json()
    yield post, ids, sent
    with SessionLocal() as db:
        db.query(Document).filter_by(business_id=biz_id).delete()
        db.query(ScreeningRecord).filter_by(business_id=biz_id).delete()
        db.delete(db.get(Business, biz_id))
        db.commit()


def test_each_founders_nationality_is_sent_and_remembered(env):
    post, (jane, omar, _), sent = env
    assert post(nationalities={jane: "Mauritius", omar: "Jordan"}).status_code == 200
    assert [(p["entity_name"], p["nationality"]) for p in sent] == [
        ("Jane Smith", "Mauritius"), ("Omar Ali", "Jordan")]
    # the next screening needs no answer, and a correction replaces the saved one
    assert post(nationalities={omar: "Lebanon"}).status_code == 200
    assert [p["nationality"] for p in sent[2:]] == ["Mauritius", "Lebanon"]


@pytest.mark.parametrize("omars", [None, "", "Narnia"])
def test_nothing_is_screened_until_every_founder_has_one(env, omars):
    post, (jane, omar, _), sent = env
    res = post(nationalities={jane: "Mauritius", **({omar: omars} if omars is not None else {})})
    assert res.status_code == 422 and "Omar Ali" in res.json()["detail"]
    assert sent == []


def test_startup_needs_its_country_of_registration(env):
    post, _, sent = env
    assert post(include_founders=False, include_business=True).status_code == 422
    assert sent == []
    assert post(include_founders=False, include_business=True, country="Jordan").status_code == 200
    assert sent[0]["country"] == "Jordan" and "nationality" not in sent[0]


def test_country_list_is_served():
    assert client.get("/api/screening/countries/").json() == COUNTRIES
    assert len(COUNTRIES) == len(set(COUNTRIES)) > 230


def test_nationality_is_read_from_the_id_document(env):
    post, (jane, omar, _), sent = env
    post.upload("Syria")
    body = post(nationalities={jane: "", omar: "Jordan"}).json()
    assert "nationality" not in sent[0] and sent[0]["require_country"] and sent[0]["document_b64"]
    assert body["results"][0]["payload"]["country_source"] == "document"
    assert [(f["name"], f["nationality"], f["document"]) for f in post.founders()] == [
        ("Jane Smith", "Syria", "Passport"), ("Omar Ali", "Jordan", None)]


def test_the_document_is_read_even_when_a_nationality_is_saved(env):
    post, (jane, omar, _), sent = env
    post(nationalities={jane: "Jordan", omar: "Jordan"})
    post.upload("Syria")
    post()
    assert "nationality" not in sent[2]
    assert post.founders()[0]["nationality"] == "Syria"


def test_staff_are_asked_when_the_document_cannot_be_used(env):
    post, (jane, omar, _), sent = env
    post.upload(None)
    first = post(nationalities={omar: "Jordan"}).json()["results"][0]
    assert first["status"] == "failed" and "select the nationality" in first["flags"][0]
    assert post.founders()[0]["nationality"] is None      # nothing is guessed
    again = post(nationalities={jane: "Syria"}).json()["results"][0]
    assert again["status"] == "completed" and sent[2]["nationality"] == "Syria"
