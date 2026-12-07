"""
n8n_client.py — Fase 4: n8n sebagai EKSEKUTOR aksi yang sudah disetujui
-----------------------------------------------------------------------
Arah panggilan: server ini -> n8n (webhook). URL tujuan berasal dari .env (konfigurasi
tepercaya), TIDAK PERNAH dari model atau dari input pengguna -- jadi bukan celah SSRF.

  N8N_LEAVE_WEBHOOK_URL : kosong = mode dev (tanpa n8n, hanya catatan lokal)
  N8N_SHARED_SECRET     : dikirim di header X-Webhook-Secret; n8n memverifikasinya
"""

from __future__ import annotations

import logging
import os

import requests

logger = logging.getLogger("n8n_client")


class N8nError(Exception):
    """Gagal memanggil n8n. Pesannya aman ditampilkan (tanpa URL/secret)."""


def send_leave_approved(payload: dict, timeout: int = 10) -> bool:
    """True = terkirim ke n8n; False = n8n tidak dikonfigurasi (mode dev). Gagal -> N8nError."""
    url = os.environ.get("N8N_LEAVE_WEBHOOK_URL", "").strip()
    if not url:
        logger.info("N8N_LEAVE_WEBHOOK_URL kosong: lewati n8n (mode dev)")
        return False

    secret = os.environ.get("N8N_SHARED_SECRET", "").strip()
    if not secret:
        # Fail-closed: jangan pernah memanggil n8n tanpa autentikasi.
        raise N8nError("N8N_SHARED_SECRET belum diisi")

    try:
        resp = requests.post(
            url,
            json=payload,
            headers={
                "X-Webhook-Secret": secret,
                "Idempotency-Key": str(payload.get("approval_id", "")),  # n8n bisa deduplikasi
            },
            timeout=timeout,
            allow_redirects=False,       # jangan ikuti redirect: secret bisa terbawa ke host lain
        )
    except requests.RequestException as exc:
        # Hanya nama jenis error -- pesan aslinya bisa memuat URL.
        raise N8nError(f"n8n tidak terjangkau ({type(exc).__name__})") from exc

    if not 200 <= resp.status_code < 300:
        raise N8nError(f"n8n membalas HTTP {resp.status_code}")
    return True