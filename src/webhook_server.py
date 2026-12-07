"""
webhook_server.py — Fase 2: Secure Webhook Agent
--------------------------------------------------
Membungkus RagChatBot (Fase 1) dengan lapisan HTTP supaya bisa dipanggil n8n:
  1. Validasi token (Bearer token, pakai secrets.compare_digest -- tahan timing attack)
  2. Rate limiting sederhana in-memory (sliding window per token)
  3. Panggil RagChatBot.answer() -- LOGIKA RAG DI FASE 1 TIDAK DIUBAH SAMA SEKALI

Jalankan server:
    uvicorn webhook_server:app --reload --port 8000

Lalu expose ke internet supaya n8n Cloud bisa menjangkau (n8n Cloud TIDAK BISA
reach localhost laptop kamu secara langsung):
    ngrok http 8000
    # atau deploy ke Render/Railway free tier untuk yang lebih permanen

Panggil endpoint:
    curl -X POST http://localhost:8000/ask \
      -H "Authorization: Bearer <isi WEBHOOK_API_TOKEN dari .env>" \
      -H "Content-Type: application/json" \
      -d '{"question": "Berapa tunjangan internet per bulan?"}'
"""

from __future__ import annotations


import time
from collections import defaultdict, deque

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Path   # Path di file ini = milik FastAPI
from pydantic import BaseModel, Field

import approvals
import audit
from agent import run_agent
from agent_tools import resolve_approval
from approvals import ApprovalError
from auth import LEGACY_USER_ID, Identity, authenticate
from rag_chat import RagChatBot

load_dotenv()



# Catatan desain: karena baru ada SATU token yang valid (belum multi-user/role
# seperti Fase 3), rate limit di bawah ini pada praktiknya berlaku global untuk
# semua pemanggil yang memakai token itu -- bukan per-user. Cukup untuk n8n
# sebagai satu-satunya pemanggil di fase ini.
RATE_LIMIT_MAX_REQUESTS = 10
RATE_LIMIT_WINDOW_SECONDS = 60
AGENT_RATE_LIMIT_MAX_REQUESTS = 5   # /agent bisa memicu sampai 5 panggilan LLM per request -> lebih ketat

app = FastAPI(title="RAG FAQ Bot Webhook — Fase 2")

# Dibuat SEKALI saat proses server start (load model embedding + koneksi ChromaDB
# berat), dipakai ulang di semua request berikutnya -- bukan dibuat ulang per-request.
# Perlu embed_index.py sudah pernah dijalankan sebelum server ini dinyalakan,
# kalau belum, RagChatBot() di bawah akan langsung raise RuntimeError saat start.
bot = RagChatBot()

# Rate limiter in-memory sederhana: {token: deque([timestamp, ...])}
# Batasan yang jujur diakui: reset kalau proses server di-restart, dan tidak
# sinkron kalau dijalankan sebagai multi-instance (butuh Redis untuk itu --
# di luar cakupan fase ini, cukup untuk portofolio single-instance).
_request_log: dict[str, deque[float]] = defaultdict(deque)


def _check_rate_limit(key: str, max_requests: int | None = None) -> bool:
    """True kalau request ini masih diizinkan; False kalau limit sudah terlampaui."""
    limit = RATE_LIMIT_MAX_REQUESTS if max_requests is None else max_requests
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW_SECONDS
    log = _request_log[key]

    while log and log[0] < window_start:
        log.popleft()

    if len(log) >= limit:
        return False

    log.append(now)
    return True


def _authenticate_request(authorization: str | None) -> Identity:
    """Header Authorization -> Identity yang ditentukan SERVER. Fail-closed."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Header 'Authorization: Bearer <token>' wajib ada")

    token = authorization[len("Bearer "):].strip()
    identity = authenticate(token)   # perbandingan constant-time ada di auth.py
    if identity is None:
        raise HTTPException(status_code=401, detail="Token tidak valid")
    return identity


class AskRequest(BaseModel):
    question: str


class AskResponse(BaseModel):
    answer: str
    provider: str | None
    warnings: list[str]

class AskResponse(BaseModel):
    answer: str
    role: str
    provider: str | None
    warnings: list[str]


@app.post("/ask", response_model=AskResponse)
def ask(payload: AskRequest, authorization: str | None = Header(default=None)):
    identity = _authenticate_request(authorization)

    # Rate limit sekarang PER USER (key = user_id), bukan global per-token.
    if not _check_rate_limit(identity.user_id):
        raise HTTPException(status_code=429, detail="Rate limit terlampaui, coba lagi nanti")

    # Role datang dari identity (hasil validasi token), BUKAN dari body request.
    result = bot.answer(payload.question, role=identity.role)

    return AskResponse(
        answer=result["answer"],
        role=identity.role,
        provider=result["provider"],
        warnings=result["warnings"],
    )


# ===========================================================================
# Fase 4: agent + approval
# ===========================================================================

def _named_user(authorization: str | None, bucket: str, limit: int | None = None) -> Identity:
    """
    Untuk endpoint Fase 4: wajib token PER-USER. Token bersama lama (n8n-legacy) hanya
    boleh ke /ask -- kalau tidak, semua orang di balik n8n akan terlihat sebagai SATU
    identitas, dan pengajuan/approval jadi tak bisa dipertanggungjawabkan ke siapa pun.
    """
    identity = _authenticate_request(authorization)
    if identity.user_id == LEGACY_USER_ID:
        raise HTTPException(status_code=403, detail="Endpoint ini membutuhkan token per-user")
    if not _check_rate_limit(f"{bucket}:{identity.user_id}", limit):
        raise HTTPException(status_code=429, detail="Rate limit terlampaui, coba lagi nanti")
    return identity


class AgentRequest(BaseModel):
    question: str = Field(max_length=2000)   # tolak body raksasa SEBELUM diproses


class ActionStatus(BaseModel):
    """FAKTA dari server (store approval), bukan klaim dari teks model."""
    approval_id: str
    tool: str
    status: str
    args: dict


class AgentResponse(BaseModel):
    request_id: str
    role: str
    answer: str                  # NARASI model: boleh keliru/bohong. Jangan dipakai sebagai bukti status aksi.
    stopped_reason: str
    actions: list[ActionStatus]  # tampilkan INI sebagai status aksi
    tool_calls: list[dict]
    provider: str | None
    warnings: list[str]


@app.post("/agent", response_model=AgentResponse)
def agent_endpoint(payload: AgentRequest, authorization: str | None = Header(default=None)):
    identity = _named_user(authorization, "agent", AGENT_RATE_LIMIT_MAX_REQUESTS)

    result = run_agent(payload.question, identity, bot)

    # Status diambil ULANG dari store approval pada saat respons dibuat.
    actions = []
    for approval_id in result.pending_approvals:
        rec = approvals.get(approval_id)
        if rec:
            actions.append(ActionStatus(approval_id=rec["id"], tool=rec["tool"],
                                        status=rec["status"], args=rec["args"]))

    return AgentResponse(
        request_id=result.request_id,
        role=identity.role,
        answer=result.answer,
        stopped_reason=result.stopped_reason,
        actions=actions,
        tool_calls=result.tool_calls,
        provider=result.provider,
        warnings=result.warnings,
    )


class ApprovalView(BaseModel):
    id: str
    status: str
    tool: str
    args: dict
    requester_id: str
    created_at: str
    decided_by: str | None
    decided_at: str | None
    result: str | None


def _view(rec: dict) -> ApprovalView:
    return ApprovalView(**{k: rec[k] for k in ApprovalView.model_fields})


_VALID_STATUS = {"pending", "approved", "rejected", "executed", "failed"}
_HTTP_BY_KIND = {"forbidden": 403, "not_found": 404, "conflict": 409, "limit": 429, "invalid": 400}


@app.get("/approvals", response_model=list[ApprovalView])
def list_approvals(status: str | None = None, authorization: str | None = Header(default=None)):
    identity = _named_user(authorization, "approvals")
    if status is not None and status not in _VALID_STATUS:
        raise HTTPException(status_code=400, detail=f"status harus salah satu dari {sorted(_VALID_STATUS)}")
    return [_view(r) for r in approvals.list_visible(identity, status)]


@app.get("/approvals/{approval_id}", response_model=ApprovalView)
def get_approval(approval_id: str = Path(max_length=40), authorization: str | None = Header(default=None)):
    identity = _named_user(authorization, "approvals")
    rec = approvals.get_visible(approval_id, identity)
    if rec is None:
        raise HTTPException(status_code=404, detail="Permintaan tidak ditemukan.")
    return _view(rec)


def _decide(approval_id: str, authorization: str | None, approve: bool) -> ApprovalView:
    identity = _named_user(authorization, "approvals")
    decision = "approve" if approve else "reject"
    request_id = audit.new_request_id()
    try:
        # Aturan ada di approvals.decide(): role, bukan-pemohon-sendiri, masih-pending.
        rec = resolve_approval(approval_id, identity, approve)
    except ApprovalError as exc:
        audit.log_event("approval_denied", request_id, approval_id=approval_id,
                        user_id=identity.user_id, role=identity.role,
                        decision=decision, kind=exc.kind, reason=str(exc))
        raise HTTPException(status_code=_HTTP_BY_KIND.get(exc.kind, 400), detail=str(exc))

    audit.log_event("approval_decision", request_id, approval_id=approval_id,
                    approver=identity.user_id, decision=decision,
                    requester=rec["requester_id"], status=rec["status"],
                    result=audit.clip(rec["result"], 200))
    return _view(rec)


@app.post("/approvals/{approval_id}/approve", response_model=ApprovalView)
def approve_request(approval_id: str = Path(max_length=40), authorization: str | None = Header(default=None)):
    return _decide(approval_id, authorization, True)


@app.post("/approvals/{approval_id}/reject", response_model=ApprovalView)
def reject_request(approval_id: str = Path(max_length=40), authorization: str | None = Header(default=None)):
    return _decide(approval_id, authorization, False)


@app.get("/health")
def health():
    """Endpoint ringan untuk cek server hidup, tidak butuh token (dipakai n8n/monitoring)."""
    return {"status": "ok"}
