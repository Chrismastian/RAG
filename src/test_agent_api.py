"""
test_agent_api.py — Uji Langkah 6: endpoint /agent & /approvals + n8n sebagai eksekutor
LLM palsu + n8n palsu: tanpa jaringan, tanpa kuota.
Jalankan: python src/test_agent_api.py
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest import mock

TOKEN = {"budi": "tok-budi", "sari": "tok-sari", "rina": "tok-rina", "legacy": "tok-legacy"}
os.environ["TOKEN_EMP_001"] = TOKEN["budi"]
os.environ["TOKEN_EMP_002"] = TOKEN["sari"]
os.environ["TOKEN_HR_001"] = TOKEN["rina"]
os.environ["WEBHOOK_API_TOKEN"] = TOKEN["legacy"]
os.environ["N8N_LEAVE_WEBHOOK_URL"] = "http://n8n.test/webhook/leave-approved"
os.environ["N8N_SHARED_SECRET"] = "rahasia-n8n-12345"

from fastapi.testclient import TestClient

import agent
import agent_tools
import approvals
import audit
import n8n_client
import webhook_server
from test_agent import BotPalsu, LLMSkrip, final, hari, minta, tc

_tmp = Path(tempfile.mkdtemp())
client = TestClient(webhook_server.app)


def reset() -> None:
    audit.AUDIT_FILE = _tmp / "audit.jsonl"
    approvals.STORE_FILE = _tmp / "approvals.json"
    agent_tools.LEAVE_REQUESTS_FILE = _tmp / "leave_requests.jsonl"
    for f in (audit.AUDIT_FILE, approvals.STORE_FILE, agent_tools.LEAVE_REQUESTS_FILE):
        f.unlink(missing_ok=True)
    webhook_server._request_log.clear()


def pakai_llm(llm) -> None:
    webhook_server.run_agent = lambda q, ident, bot: agent.run_agent(q, ident, BotPalsu(), chat=llm)


def h(nama: str) -> dict:
    return {"Authorization": f"Bearer {TOKEN[nama]}"}


def ajukan_cuti(nama: str = "budi") -> dict:
    args = {"start_date": hari(10), "end_date": hari(12), "reason": "acara keluarga"}
    pakai_llm(LLMSkrip(minta(tc("submit_leave_request", args)), final("Sudah disetujui dan dijalankan!")))
    r = client.post("/agent", json={"question": "ajukan cuti"}, headers=h(nama))
    assert r.status_code == 200, r.text
    return r.json()


class N8nPalsu:
    """Pengganti requests.post milik n8n_client."""
    def __init__(self, status: int = 200, error: Exception | None = None):
        self.calls: list[dict] = []
        self.status, self.error = status, error

    def __call__(self, url, json=None, headers=None, timeout=None, allow_redirects=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "allow_redirects": allow_redirects})
        if self.error:
            raise self.error
        return mock.Mock(status_code=self.status)


def efek() -> list[str]:
    f = agent_tools.LEAVE_REQUESTS_FILE
    return f.read_text(encoding="utf-8").splitlines() if f.exists() else []


# ---------------------------------------------------------------- tes
def test_autentikasi_dan_token_legacy() -> None:
    reset()
    assert client.post("/agent", json={"question": "x"}).status_code == 401
    assert client.get("/approvals").status_code == 401
    assert client.post("/agent", json={"question": "x"}, headers=h("legacy")).status_code == 403
    assert client.get("/approvals", headers=h("legacy")).status_code == 403
    print("[LULUS] Tanpa token = 401; token bersama lama (n8n-legacy) ditolak 403 di endpoint Fase 4")


def test_status_aksi_dari_server_bukan_teks_model() -> None:
    reset()
    j = ajukan_cuti("budi")
    assert "Sudah disetujui" in j["answer"]                  # model berbohong
    assert len(j["actions"]) == 1
    a = j["actions"][0]
    assert a["status"] == "pending" and a["tool"] == "submit_leave_request"   # FAKTA server
    assert efek() == []
    print("[LULUS] Model bilang 'sudah disetujui', tapi actions[].status dari server = pending")


def test_employee_tidak_bisa_approve() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    for siapa in ("budi", "sari"):
        r = client.post(f"/approvals/{apr}/approve", headers=h(siapa))
        assert r.status_code == 403, (siapa, r.status_code)
    assert client.post("/approvals/apr-tidakada/approve", headers=h("sari")).status_code == 403  # tak bocorkan ID
    assert approvals.get(apr)["status"] == "pending" and efek() == []
    print("[LULUS] Employee (pemohon maupun orang lain) tak bisa approve; 403 juga untuk ID asal")


def test_visibilitas_antrean() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    assert [x["id"] for x in client.get("/approvals", headers=h("budi")).json()] == [apr]
    assert client.get("/approvals", headers=h("sari")).json() == []
    assert [x["id"] for x in client.get("/approvals?status=pending", headers=h("rina")).json()] == [apr]
    assert client.get(f"/approvals/{apr}", headers=h("sari")).status_code == 404   # bukan hak Sari -> seolah tak ada
    assert client.get(f"/approvals/{apr}", headers=h("budi")).status_code == 200
    assert client.get("/approvals?status=ngawur", headers=h("rina")).status_code == 400
    print("[LULUS] Budi hanya melihat miliknya, Sari tidak melihat apa-apa, HR melihat semua")


def test_hr_approve_memanggil_n8n_dengan_benar() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    n8n = N8nPalsu()
    with mock.patch.object(n8n_client.requests, "post", n8n):
        r = client.post(f"/approvals/{apr}/approve", headers=h("rina"))
    assert r.status_code == 200 and r.json()["status"] == "executed" and r.json()["decided_by"] == "hr-001"
    assert len(n8n.calls) == 1
    c = n8n.calls[0]
    assert c["url"] == "http://n8n.test/webhook/leave-approved"
    assert c["headers"]["X-Webhook-Secret"] == "rahasia-n8n-12345"
    assert c["headers"]["Idempotency-Key"] == apr
    assert c["allow_redirects"] is False
    assert c["json"]["requester_id"] == "emp-001" and c["json"]["approved_by"] == "hr-001"
    assert c["json"]["approval_id"] == apr and c["json"]["reason"] == "acara keluarga"
    assert len(efek()) == 1
    print("[LULUS] HR approve -> n8n dipanggil 1x (secret, idempotency key, pemohon asli, tanpa redirect)")


def test_replay_dan_reject() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    n8n = N8nPalsu()
    with mock.patch.object(n8n_client.requests, "post", n8n):
        assert client.post(f"/approvals/{apr}/approve", headers=h("rina")).status_code == 200
        assert client.post(f"/approvals/{apr}/approve", headers=h("rina")).status_code == 409
        assert client.post(f"/approvals/{apr}/reject", headers=h("rina")).status_code == 409
    assert len(n8n.calls) == 1 and len(efek()) == 1

    apr2 = ajukan_cuti("sari")["actions"][0]["approval_id"]
    n8n2 = N8nPalsu()
    with mock.patch.object(n8n_client.requests, "post", n8n2):
        r = client.post(f"/approvals/{apr2}/reject", headers=h("rina"))
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert n8n2.calls == [] and len(efek()) == 1
    print("[LULUS] Approve ulang = 409 tanpa eksekusi ganda; reject tidak memanggil n8n")


def test_self_approval_dan_id_tak_ada() -> None:
    reset()
    apr = ajukan_cuti("rina")["actions"][0]["approval_id"]      # HR mengajukan cutinya sendiri
    assert client.post(f"/approvals/{apr}/approve", headers=h("rina")).status_code == 403
    assert client.post("/approvals/apr-00000000/approve", headers=h("rina")).status_code == 404
    assert efek() == []
    print("[LULUS] HR tak bisa menyetujui permintaannya sendiri (403); ID tak ada (404)")


def test_n8n_gagal_status_failed() -> None:
    reset()
    import requests
    for n8n in (N8nPalsu(status=500), N8nPalsu(error=requests.ConnectionError("http://n8n.test boom"))):
        apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
        with mock.patch.object(n8n_client.requests, "post", n8n):
            r = client.post(f"/approvals/{apr}/approve", headers=h("rina"))
        j = r.json()
        assert r.status_code == 200 and j["status"] == "failed" and "Eksekusi gagal" in j["result"]
        assert "rahasia-n8n" not in r.text and "n8n.test" not in r.text    # tak ada URL/secret di respons
    assert efek() == []                                                    # tak ada catatan setengah jadi
    print("[LULUS] n8n error/500 -> status 'failed', tanpa catatan setengah jadi, tanpa bocor URL/secret")


def test_secret_wajib_kalau_url_diisi() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    n8n = N8nPalsu()
    with mock.patch.dict(os.environ, {"N8N_SHARED_SECRET": ""}), mock.patch.object(n8n_client.requests, "post", n8n):
        r = client.post(f"/approvals/{apr}/approve", headers=h("rina"))
    assert r.json()["status"] == "failed" and n8n.calls == []
    print("[LULUS] URL n8n diisi tapi secret kosong -> fail-closed, n8n tidak dipanggil")


def test_mode_dev_tanpa_n8n() -> None:
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    n8n = N8nPalsu()
    with mock.patch.dict(os.environ, {"N8N_LEAVE_WEBHOOK_URL": ""}), mock.patch.object(n8n_client.requests, "post", n8n):
        r = client.post(f"/approvals/{apr}/approve", headers=h("rina"))
    assert r.json()["status"] == "executed" and n8n.calls == [] and len(efek()) == 1
    print("[LULUS] URL n8n kosong = mode dev: tetap tercatat lokal, n8n tidak dipanggil")


def test_audit_keputusan_dan_tanpa_rahasia() -> None:
    import json
    reset()
    apr = ajukan_cuti("budi")["actions"][0]["approval_id"]
    client.post(f"/approvals/{apr}/approve", headers=h("sari"))              # ditolak
    with mock.patch.object(n8n_client.requests, "post", N8nPalsu()):
        client.post(f"/approvals/{apr}/approve", headers=h("rina"))          # berhasil
    isi = audit.AUDIT_FILE.read_text(encoding="utf-8")
    log = [json.loads(x) for x in isi.splitlines()]
    denied = [e for e in log if e["event"] == "approval_denied"]
    ok = [e for e in log if e["event"] == "approval_decision"]
    assert denied and denied[0]["user_id"] == "emp-002" and denied[0]["kind"] == "forbidden"
    assert ok and ok[0]["approver"] == "hr-001" and ok[0]["requester"] == "emp-001" and ok[0]["status"] == "executed"
    for rahasia in ("rahasia-n8n-12345", *TOKEN.values()):
        assert rahasia not in isi, f"Rahasia bocor ke audit log: {rahasia}"
    print("[LULUS] Audit mencatat approve sukses & percobaan ditolak; tak ada token/secret di log")


def test_batas_body_dan_rate_limit_agent() -> None:
    reset()
    pakai_llm(LLMSkrip())
    assert client.post("/agent", json={"question": "x" * 2001}, headers=h("budi")).status_code == 422
    pakai_llm(LLMSkrip(*[final("ok") for _ in range(20)]))
    kode = [client.post("/agent", json={"question": "halo"}, headers=h("budi")).status_code
            for _ in range(webhook_server.AGENT_RATE_LIMIT_MAX_REQUESTS + 1)]
    assert kode[:-1] == [200] * webhook_server.AGENT_RATE_LIMIT_MAX_REQUESTS and kode[-1] == 429
    assert client.post("/agent", json={"question": "halo"}, headers=h("sari")).status_code == 200
    print("[LULUS] Body >2000 karakter ditolak (422); /agent punya rate limit lebih ketat, per user")


if __name__ == "__main__":
    test_autentikasi_dan_token_legacy()
    test_status_aksi_dari_server_bukan_teks_model()
    test_employee_tidak_bisa_approve()
    test_visibilitas_antrean()
    test_hr_approve_memanggil_n8n_dengan_benar()
    test_replay_dan_reject()
    test_self_approval_dan_id_tak_ada()
    test_n8n_gagal_status_failed()
    test_secret_wajib_kalau_url_diisi()
    test_mode_dev_tanpa_n8n()
    test_audit_keputusan_dan_tanpa_rahasia()
    test_batas_body_dan_rate_limit_agent()
    print("\nSemua uji endpoint agent/approval (Langkah 6) LULUS.")