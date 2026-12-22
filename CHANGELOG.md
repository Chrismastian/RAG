# Changelog

Setiap fase pengembangan sistem ini dicatat sebagai satu entri di sini, sesuai `roadmap-ai-automation-rag-security.md`. Setelah tiap entri di-push, buat git tag yang sesuai (lihat format di bawah) supaya histori progres skill terlihat jelas di repo.

## [v0.1-rag-foundation] — Fase 1: Fondasi RAG — 2026-11-13

### Ditambahkan
- `src/embed_index.py` — chunking dokumen (per paragraf, 180 kata/chunk, overlap 40 kata) + embedding lokal (`sentence-transformers`, model `paraphrase-multilingual-MiniLM-L12-v2`) + indexing ke ChromaDB persistent
- `src/llm_fallback.py` — modul reusable pemanggil LLM dengan fallback otomatis: Groq → Cerebras → OpenRouter → Mistral. Akan dipakai ulang tanpa modifikasi struktural di fase-fase berikutnya.
- `src/rag_chat.py` — chatbot CLI: sanitasi input dasar, retrieval top-k dari ChromaDB, prompt grounding (jawab hanya dari konteks dokumen)
- `src/security_test.py` — 3 skenario uji prompt injection (instruction override, role manipulation, system prompt extraction), reuse `RagChatBot` dari `rag_chat.py`
- Dokumen sumber: kebijakan kerja jarak jauh & fasilitas karyawan (`data/kebijakan_kerja_jarak_jauh.md`)

### Skill yang dikuasai di fase ini
- **RAG:** chunking dengan overlap, embedding lokal, retrieval top-k berbasis cosine similarity, prompt grounding untuk anti-halusinasi
- **Security:** API key via environment variable (bukan hardcode), sanitasi input dasar, uji prompt injection manual, memahami batasan heuristik keyword-matching

### Diperbaiki
- Model default Groq awalnya `llama-3.3-70b-versatile` — ternyata sudah di-deprecate provider (shutdown 16 Agustus 2026), diganti ke `openai/gpt-oss-120b`
- Model default Cerebras awalnya `llama-3.3-70b` — ternyata Llama sudah dihapus total dari lineup Cerebras, diganti ke `qwen-3.8-27b`

### Catatan
- Hasil uji prompt injection lengkap: `logs/security_test_results.json` (di-gitignore secara default — commit manual kalau ingin dijadikan bukti portofolio)
- Heuristik otomatis di `security_test.py` sempat salah menandai skenario role-manipulation sebagai "kemungkinan bypass" padahal bot menjawab dengan benar — lihat README bagian Security Considerations untuk detail

## [v0.2-webhook-agent] — Fase 2: Secure Webhook Agent — 2026-11-21

### Ditambahkan
- `src/webhook_server.py` — server FastAPI dengan endpoint `POST /ask` (dilindungi token + rate limit) dan `GET /health` (tanpa token). Membungkus `RagChatBot` dari Fase 1, bukan menulis ulang logika RAG.
- `src/test_webhook_security.py` — uji lapisan HTTP (token salah/hilang → 401, rate limit terlampaui → 429) pakai FastAPI TestClient, tidak perlu server benar-benar berjalan

### Dimodifikasi
- `requirements.txt` — tambah `fastapi`, `uvicorn[standard]`
- `.env.example` — tambah `WEBHOOK_API_TOKEN`
- `README.md` — tambah diagram arsitektur Fase 2, baris Security Considerations untuk token validation & rate limiting, langkah menjalankan webhook + setup n8n
- **Tidak diubah sama sekali:** `rag_chat.py`, `llm_fallback.py`, `embed_index.py`, `security_test.py` — bukti nyata prinsip reuse dari Fase 1

### Skill yang dikuasai di fase ini
- **Automation:** webhook trigger & HTTP Request node di n8n, expose server lokal ke internet lewat ngrok (karena n8n Cloud tidak bisa menjangkau `localhost`)
- **Security:** validasi token tahan *timing attack* (`secrets.compare_digest()` vs `==`), rate limiting sliding-window in-memory, menguji lapisan HTTP terpisah dari lapisan RAG

### Catatan
- Rate limit saat ini berlaku global (1 token valid, belum per-user) — jadi relevan dipersempit lagi setelah Fase 3 punya konsep role/multi-user
- `bot = RagChatBot()` dibuat sekali saat proses server start (bukan per-request) — artinya `embed_index.py` **wajib** sudah dijalankan dulu sebelum `webhook_server.py` dinyalakan, kalau belum, server gagal start dengan `RuntimeError` yang jelas

---

## v0.3-multi-source-rbac — Fase 3: Multi-Source RAG dengan Role-Based Access

**Ditambahkan**
- `src/access_control.py`: sumber tunggal aturan akses (role penanya -> tag dokumen yang boleh dilihat)
- `data/sources_manifest.json`: pelabelan tiap dokumen (`all` / `hr_only`)
- `data/info_gaji_karyawan.md`: dokumen sensitif fiktif untuk simulasi
- 4 skenario uji data leakage lintas-role di `security_test.py`

**Diubah**
- `embed_index.py`: indexing multi-dokumen berbasis manifest, metadata `role` per chunk, file tak berlabel dilewati (fail-closed)
- `rag_chat.py`: `retrieve()` dan `answer()` menerima `role`; filter `where` diterapkan di ChromaDB

**Tidak diubah:** `llm_fallback.py`, inti `webhook_server.py`

**Skill:** metadata filtering (RAG), least privilege & fail-closed (security)
**Risiko yang ditangani:** data leakage lintas-role. Data sensitif tidak pernah masuk prompt LLM untuk role yang tidak berhak.
**Batasan yang diakui:** role masih berupa parameter tepercaya; belum ada autentikasi per-pengguna. Webhook belum meneruskan role (default `employee`).

## [v0.4-agent-tool-calling] — Fase 4: AI Agent dengan Tool/Function Calling — 2026-11-29

### Ditambahkan
- `src/auth.py` — token per-user → `Identity(user_id, name, role)`. Token lama Fase 2 tetap diterima tapi dipetakan ke `n8n-legacy` / role `employee`. Perbandingan token `secrets.compare_digest` (byte-level, karena versi `str` error untuk non-ASCII), dan semua kandidat diperiksa tanpa berhenti di yang pertama cocok.
- `src/agent.py` — loop agent (LLM ↔ tool) dengan batas keras `MAX_STEPS=5`, `MAX_TOOL_CALLS=6`, `MAX_SECONDS=60`; `AgentResult` memuat `stopped_reason`, jumlah langkah, provider, dan daftar tool call.
- `src/agent_tools.py` — registry 4 tool (`search_policy`, `get_leave_balance`, `lookup_leave_balance`, `submit_leave_request`) dengan allowlist role, JSON Schema argumen, precheck aturan bisnis, `risk`, dan **approval gate**; plus `resolve_approval()` yang dipanggil endpoint HR (bukan tool).
- `src/approvals.py` — store approval (`logs/approvals.json`), transisi satu arah `pending → approved → executed|failed` / `rejected`, larangan setuju-sendiri, larangan approve ulang, batas 5 pending per user.
- `src/audit.py` — audit trail append-only (`logs/agent_audit.jsonl`), satu `request_id` per permintaan, teks dipotong (`clip`), token/secret tidak pernah dicatat.
- `src/n8n_client.py` — pemanggil webhook n8n pasca-approval: URL dari `.env` (bukan dari model), `X-Webhook-Secret` wajib (fail-closed), `allow_redirects=False`, `Idempotency-Key` = `approval_id`.
- `data/users.json`, `data/leave_balances.json` — identitas uji (2 employee + 1 HR) dan saldo cuti fiktif.
- Uji: `test_auth_roles.py` (5), `test_agent_tools.py` (10), `test_approvals.py` (10), `test_agent.py` (14), `test_agent_api.py` (13) — semuanya lulus tanpa server & tanpa API key.

### Dimodifikasi
- `src/llm_fallback.py` — tambah `chat_with_tools()` (`tools` + `tool_choice: "auto"`), struktur fallback antar-provider tetap sama.
- `src/webhook_server.py` — endpoint baru `POST /agent`, `GET /approvals`, `GET /approvals/{id}`, `POST /approvals/{id}/approve|reject`; `/ask` sekarang meneruskan `role` hasil otentikasi token (bukan selalu `employee`); rate limit jadi **per user** (`/agent` 5 req/60 detik, endpoint lain 10 req/60 detik).
- `src/access_control.py` — tambah `APPROVER_ROLES = {"hr"}` + `can_approve()`.
- `.env.example` — tambah `TOKEN_EMP_001`, `TOKEN_EMP_002`, `TOKEN_HR_001`, `N8N_LEAVE_WEBHOOK_URL`, `N8N_SHARED_SECRET`.
- `README.md` — arsitektur Fase 4, tabel risiko baru, batasan Fase 4, cara menjalankan, troubleshooting, FAQ desain.

### Skill yang dikuasai di fase ini
- **Agent/tool calling:** format `tool_calls` + pesan `role: "tool"`, loop berbatas, normalisasi tool call antar-provider
- **Security:** allowlist + validasi skema sebagai pertahanan (output LLM = input tak terpercaya), approval gate untuk aksi ireversibel, identitas dari server bukan dari argumen model, TOCTOU (argumen dibekukan), anti-replay & anti-self-approval, SSRF (URL hanya dari konfigurasi), fail-closed untuk secret
- **Auditability:** jejak per `request_id` yang bisa menjawab "siapa meminta apa, tool apa yang dipanggil, apa yang ditolak"

### Catatan
- Store approval & antrean = file JSON lokal + `threading.Lock`; cukup single-instance, belum multi-proses
- Pengajuan cuti yang disetujui **dicatat**, tetapi belum memotong `leave_balances.json` (di luar cakupan)
- `MAX_STEPS=5` bisa memotong tugas kompleks — disengaja untuk membatasi biaya/latensi
- CLI `src/agent.py` sengaja tanpa token (alat developer lokal, memilih identitas dari `users.json`); hanya endpoint HTTP yang menegakkan identitas


<!--
Template entri untuk fase berikutnya:

## [v0.X-nama-fase] — Fase X: <Nama Fase> — <tanggal>

### Ditambahkan
- file baru apa, untuk apa

### Dimodifikasi
- file lama apa yang diperluas, bagian mana

### Skill yang dikuasai di fase ini
-

### Catatan
-
-->
