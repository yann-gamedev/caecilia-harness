# Arsitektur v0.2

Ringkasan dari audit "Audit Arsitektur AI Orchestration Harness v0.2" (10 Nov 2026).
Status semua isi dokumen ini: **diterima untuk MVP**, sementara sampai pemilik menutup
`docs/decisions-open.md`.

Satu proses orchestrator memegang seluruh state dan kredensial. Worker menerima task, context pack
berversi, dan worktree; hasilnya diverifikasi ulang oleh integration gate sebelum menyentuh branch utama.

## Zona kepercayaan

| Zona | Isi | Dipercaya untuk | Tidak boleh |
| --- | --- | --- | --- |
| Z0 Orchestrator core | planner, scheduler, state store, policy, gate, credential broker | menulis DB, memegang API key, memutuskan merge | mengeksekusi output model secara langsung |
| Z1 Worker | native worker atau proses agent eksternal | mengubah file di worktree miliknya | menulis DB, membaca keychain, menyentuh worktree lain |
| Z2 Sandboxed exec | shell, build, tes | berjalan di dalam worktree; jaringan mati secara default | membaca `~`, SSH agent, kredensial |
| Z3 Input tak tepercaya | isi repo, output tool, MCP, web, plugin, output model | dibaca sebagai data berlabel asal-usul | dianggap instruksi atau persetujuan |

## Peta modul (`src/caecilia_harness/`)

| Package / modul | Tanggung jawab | Milestone |
| --- | --- | --- |
| `core` | model, port (Protocol), tabel state task, orchestrator, scheduler, policy | M1–M2 |
| `store` | skema SQLite, migrasi, append event, proyeksi, outbox, lease | M1 |
| `providers` | adapter model + registry kapabilitas; `fake` untuk tes | M1 |
| `workers` | implementasi `WorkerAdapter`: `native`, `fake`, agent eksternal (`workers/external`), dispatch preamble | M1, EXT |
| `workspace` | lifecycle git worktree, diff, exec runner ber-sandbox | M1 |
| `gate` | merge queue, rebase, pengecekan, contract diff | M1 (sederhana), M4 |
| `context` | context pack builder, pin, invalidasi | M3 |
| `extensions` | plugin host out-of-process, skills, MCP client | M6 |
| `security` | approval, keychain, redaksi, scrub env | M1+ |
| `interfaces` | CLI (Typer), TUI (Textual) | M1 (CLI), M7 (TUI) |
| `telemetry` | log terstruktur, event usage dan biaya | M1+ |
| `artifacts.py` | penyimpanan file content-addressed (sha256) di `CAECILIA_HOME/artifacts` | M1 |
| `planning` | format plan TOML (baca/tulis), planner LLM | M2 |
| `bootstrap.py` | merakit store, provider, worker, workspace, gate menjadi orchestrator siap pakai | M1 |
| `paths.py` | lokasi data runtime | M0 |

Aturan dependensi: `core` tidak bergantung pada package internal mana pun; adapter bergantung pada
`core`; `bootstrap.py` boleh mengimpor semuanya; `interfaces` mengimpor `bootstrap` dan tidak diimpor
siapa pun. Ditegakkan oleh import-linter (`pyproject.toml`) dan `tests/unit/test_scaffold.py`.

Data runtime berada di luar repo yang dikerjakan: `CAECILIA_HOME` (default `~/.caecilia`) berisi
`harness.db`, artefak, log worker, dan worktree.

## State machine task

Tabel yang berlaku adalah `src/caecilia_harness/core/states.py`.

| Dari | Ke | Syarat / pemicu |
| --- | --- | --- |
| PENDING | READY | semua blocker DONE, revisi graf terbaru |
| READY | LEASED | CAS lease berhasil dan slot worker + provider tersedia |
| LEASED | RUNNING | worker mengonfirmasi mulai |
| LEASED | READY | lease dilepas sebelum mulai (worker gagal start) |
| RUNNING | AWAITING_GATE | worker sukses; harness menangkap diff dari worktree |
| AWAITING_GATE | INTEGRATING | task sampai di kepala merge queue |
| INTEGRATING | DONE | gate lolos, fast-forward berhasil |
| INTEGRATING | REWORK | gate gagal dan masih ada sisa retry |
| INTEGRATING | NEEDS_HUMAN | konflik tidak bisa di-rebase otomatis |
| REWORK | READY | rework dijadwalkan bersama laporan gate |
| RUNNING, AWAITING_GATE | STALE | dokumen yang di-pin berubah revisi |
| STALE | READY, REWORK | jalankan ulang, atau rework dengan konteks baru |
| STALE | NEEDS_HUMAN | sudah 3 kali basi dalam satu run (M3, ADR-0014) |
| RUNNING | RETRY_WAIT | error sementara dan task idempoten |
| RETRY_WAIT | READY | waktu backoff habis |
| RUNNING | FAILED | error permanen atau retry habis |
| LEASED, RUNNING | RECOVERING | lease kedaluwarsa (crash) |
| RECOVERING | READY, NEEDS_HUMAN | aman dijalankan ulang / efek samping tidak diketahui |
| NEEDS_HUMAN | READY | manusia sudah membereskan masalah |
| semua non-terminal | CANCELLED | dibatalkan pengguna |

Terminal: DONE, FAILED, CANCELLED. `LEASED → READY` dan `NEEDS_HUMAN → READY` adalah tambahan dari
tabel audit, supaya worker yang gagal start dan masalah yang sudah dibereskan manusia punya jalur sah.

Sesi worker: `CREATED → ACTIVE ⇄ PAUSED → TERMINATED`. Pause hanya di batas step.

## Event

Envelope: `core/models.py::Event`. `seq` bersifat global (autoincrement SQLite); `stream_seq` per
stream dengan `UNIQUE(stream, stream_seq)`, sehingga append dengan `stream_seq` yang diharapkan
menjadi CAS. `idempotency_key` unik. Payload besar disimpan sebagai artefak dan dirujuk lewat `payload_ref`.

Tipe awal: `run.created`, `run.finished`, `task.created`, `task.state_changed`, `task.lease_acquired`,
`task.lease_released`, `task.lease_expired`, `task.context_stale`, `document.updated`,
`worker.started {..., dispatch_id}`, `worker.result {..., report, warnings}` (laporan terstruktur worker dan peringatan harness, EXT-04), `worker.log {log_ref, attempt}` (artefak output agent yang
sudah diredaksi, didaftarkan orchestrator per task), `worker.session {session_id, worker, attempt}`
(sesi agent eksternal; attempt berikutnya menerimanya di `ContextPack.resume_session`, EXT-02), `gate.started`, `gate.passed`, `gate.failed`,
`approval.requested`, `approval.decided`, `usage.recorded`, `graph.revised` (M2),
`run.budget_exceeded` (M2).

Durable vs ephemeral (ADR-0011): stream token tidak pernah masuk DB; yang masuk hanya ringkasan,
checkpoint, perubahan state, approval, dan usage.

Pengiriman: commit state terjadi tepat sekali dalam satu transaksi SQLite. Efek samping (spawn proses,
merge) lewat tabel `outbox` dan bersifat at-least-once dengan idempotency key.

## Kontrak `ModelEvent`

Semua provider memancarkan `ModelEvent` dengan bentuk `data` berikut. Stream selalu diakhiri tepat satu
event `done` atau `error`.

| `kind` | `data` |
| --- | --- |
| `text_delta` | `{"text": str}` |
| `tool_call` | `{"id": str, "name": str, "input": dict}` |
| `usage` | `{"input_tokens": int, "output_tokens": int}` |
| `done` | `{"stop_reason": "end_turn" \| "tool_use" \| "max_tokens" \| "cancelled"}` |
| `error` | `{"message": str, "retryable": bool}` |

## Storage

Skema: `src/caecilia_harness/store/schema.sql`. `context_pins` menggerakkan invalidasi: ketika
`documents.revision` naik, setiap task non-terminal yang mem-pin revisi lama mendapat `task.context_stale`.

## Port dan outbox (M1-10)

- `StateStore.append(events, expect=None, outbox=())`: item outbox masuk di transaksi yang sama dengan
  event-nya; `idempotency_key` outbox yang sudah ada diabaikan. Query: `get_task`, `list_tasks`,
  `pending_outbox`, `mark_outbox`, `register_artifact`. Tabel `outbox` dan `artifacts` adalah catatan
  pengiriman dan metadata, bukan state task, jadi ditulis di luar `append`.
- `Gate.check(diff, target_branch, before_merge=None)`: `before_merge(old, new)` ditunggu tepat sebelum
  branch target bergerak; orchestrator memakainya untuk mencatat `gate.merging`.
- `UserPrompter`: `ask_approval(action)` dan `confirm_merge(report)`; diimplementasikan di `interfaces`.
- Outbox `spawn_worker` (key `<task>:<attempt>:spawn_worker`) selalu memeriksa ulang state task
  (masih LEASED dengan attempt yang sama) sebelum membuat worktree dan menjalankan worker.
- Event tambahan: `gate.merging {old, new}`. Approval exec dicatat di stream `approval:<task>`.
- Konvensi error worker: `cancelled` → CANCELLED; awalan `transient` → RETRY_WAIT kalau task
  idempoten dan attempt masih tersisa; selain itu (`budget_exceeded:*`, `provider_error:*`, …) → FAILED.

## Lease dan recovery (M1-11)

- Satu penulis: `bootstrap` mengambil `WriterLock` pada `CAECILIA_HOME/harness.lock` sebelum membuka DB.
- Lease task (`leases`) dijaga dari event `task.lease_acquired` / `task.lease_released` /
  `task.lease_expired` di transaksi append yang sama. Holder = `<hostname>:<pid>:<boot_id>`.
  Heartbeat (`renew_lease`, tiap `ttl/3`) hanya memperbarui `expires_at`, tanpa event.
- Key outbox `spawn_worker` memuat revisi LEASED (`<task>:<attempt>:r<rev>:spawn_worker`), supaya
  lease baru setelah recovery tidak bertabrakan dengan item lama yang ditandai `cancelled`.
- Worktree: attempt 1 memakai `<task_id>`, attempt berikutnya `<task_id>-<attempt>`, karena worktree
  attempt yang crash dipertahankan untuk diperiksa.
- `Gate.branch_head(branch)` dipakai recovery untuk membandingkan target dengan `gate.merging {old, new}`.
- `Orchestrator.recover()` (async) dijalankan sebelum `resume()`; aturannya mengikuti tabel di
  `docs/prompts/11-lease-recovery.md`.

## Rencana run dan penjadwalan paralel (M2, ADR-0013)

### Format `plan.toml`

```toml
version = 1
goal = "Tambah endpoint /health dan halaman status"
target = "main"          # opsional; default branch aktif di repo
max_parallel = 2         # opsional; default 2 (keputusan D11)

[budget]                 # opsional; budget seluruh run
max_input_tokens = 2_000_000
max_output_tokens = 200_000

[[task]]
id = "api"               # [A-Za-z0-9_-]+, unik di dalam plan
title = "Endpoint /health"
instructions = """
Tambahkan endpoint GET /health yang mengembalikan {"status": "ok"}.
"""
acceptance = ["GET /health -> 200 dan body {\"status\": \"ok\"}"]
write_set = ["api/**", "tests/api/**"]
blocked_by = []
worker = "native"        # opsional; default dari CLI
idempotent = true        # opsional; default true

[task.budget]            # opsional; budget per task (sama dengan `Budget`)
max_steps = 40

[[task]]
id = "web"
title = "Halaman status"
instructions = "Tampilkan hasil /health di halaman status."
write_set = ["web/**"]
blocked_by = ["api"]
```

`TaskSpec.id` di DB = `<run_id>-<id plan>`; `blocked_by` di plan memakai id plan dan diterjemahkan saat
run dibuat. Perintah `caecilia run GOAL` tanpa `--plan` tetap membuat run satu task (write set `["**"]`).

### Graf, dependensi, dan base commit

- Stream `graph:<run_id>`; event `graph.revised {revision, tasks: [id...], edges: [[task, blocker]...]}`.
  Revisi 1 dicatat bersama `run.created`. Revisi berikutnya hanya saat run tidak sedang dieksekusi.
- PENDING → READY kalau semua blocker DONE. Blocker FAILED/CANCELLED → dependen CANCELLED.
  Blocker NEEDS_HUMAN → dependen tetap PENDING.
- Base commit task = head branch target saat spawn (dicatat di `worker.started.base_commit`).

### Write set

- Pola glob relatif repo dengan `/`: `*` (satu segmen), `**` (nol atau lebih segmen), `?`.
  Kosong = `["**"]`.
- Dua task boleh berjalan bersamaan hanya kalau setiap pasangan pola terbukti terpisah: prefix literal
  (segmen sebelum wildcard pertama) berbeda di suatu segmen. Selain itu dianggap beririsan → serial.
- Sebelum gate: semua file di `DiffArtifact.files_changed` wajib cocok dengan salah satu pola, kalau tidak
  `gate.failed` dengan `checks.write_set = false` dan daftar file pelanggar masuk handoff note.

### Scheduler dan slot

| Slot | Default | Dipegang selama |
| --- | --- | --- |
| `max_parallel` | 2 | task di LEASED/RUNNING (bukan saat menunggu gate) |
| provider | 2 per provider | satu request `stream()` ke model |
| exec | 2 | satu perintah `ExecRunner.run()` |
| merge | 1 | satu `Gate.check()` |

Pertanyaan ke pengguna (approval, konfirmasi merge) diserialkan dan tidak memblokir event loop.
CLI membaca jawaban lewat daemon thread, bukan `asyncio.to_thread`, supaya shutdown tidak menunggu
`input()` selesai setelah pembatalan. Pengecualian prompt 17 ini disetujui pemilik pada 2026-11-18.
Ctrl+C pertama meminta pembatalan halus; Ctrl+C kedua menghentikan run termasuk saat prompt menunggu.
Scheduler menjadwalkan ulang saat slot worker dilepas, meskipun driver masih menunggu gate.
Budget run terlampaui → tidak ada lease baru; run berhenti `needs_human` setelah task berjalan selesai.
Penghitung menjumlahkan seluruh `usage.recorded` task run dan dibangun ulang dari event saat resume.
M2 hanya menegakkan `max_input_tokens` dan `max_output_tokens` (batas sama persis masih diizinkan).
`run.budget_exceeded {used, limit}` dicatat sekali per run dengan idempotency key berbasis run;
`run.finished.reason` menyebut budget. Menaikkan budget setelah habis belum tersedia.

`--provider-slots` dan `--exec-slots` (minimal 1, default 2) disimpan dalam opsi run untuk resume.
`LimitedProvider` memegang semaphore bersama hanya selama konsumsi satu stream request, termasuk cleanup.
Konsumen yang berhenti membaca lebih awal wajib menutup stream dengan `aclose()` untuk pelepasan segera.
Exec mengambil slot setelah approval, tepat sebelum spawn; slot dilepas setelah proses selesai atau dibatalkan.
Pelanggaran write set menghasilkan `gate.failed` tanpa memanggil gate, setelah masuk INTEGRATING di slot merge.
Laporan memuat `checks.write_set=false`, pola yang berlaku, dan semua file pelanggar untuk handoff rework.
Daftar file diff memakai `--no-renames` agar pemindahan memeriksa sumber yang dihapus dan tujuan yang ditulis.
Perluasan cakupan prompt 18 ke `workspace/git_worktree.py` disetujui pemilik pada 2026-11-19.

## Worker agent eksternal dan efisiensi token (ADR-0018, ADR-0019)

Harness punya dua jenis worker dengan kontrak `WorkerAdapter` yang sama:

| Worker | Siapa menjalankan tool loop | Akses model | Status |
| --- | --- | --- | --- |
| `native` | Caecilia (`workers/native`) | API key lewat provider (DeepSeek; Gemini di prompt 23) | M1 |
| `claude-code` | Claude Code resmi, headless (`-p`, stream JSON) | login milik Claude Code: langganan atau API key | EXT-02 (teruji 2.1.337) |
| `codex`, `gemini-cli` | Codex CLI / Gemini CLI resmi, headless | login milik agent itu; langganan menunggu D14 | EXT-03 |

```
plan (planner, model kuat, sekali)
  └─ scheduler deterministik (tanpa token)
       └─ per task: worktree → preamble + konteks sempit → worker (native / agent CLI)
            └─ laporan ≤ 3 kalimat → diff dihitung harness → gate (check command) → merge
                 └─ question/blocked → NEEDS_HUMAN → caecilia answer → lanjut sesi yang sama
```

Aturan tetap:

- Harness tidak membaca, menyalin, atau menyimpan kredensial agent, dan tidak menjalankan login atas nama
  pengguna. Untuk `auth = "subscription"`, API key vendor dihapus dari env agent.
- Agent berjalan di worktree task dengan izin non-interaktif yang tidak melewati semua izin. Shell hanya
  untuk `allow_commands`; check command dijalankan gate, bukan dipercaya dari agent.
- Diff selalu dihitung harness dari worktree dan dicek terhadap write set.
- Koordinasi (jadwal, retry, gate, recovery) di kode. LLM dipakai untuk plan, task, dan (opsional) review.
- Agent luar boleh menjadi koordinator lewat `caecilia --json` dan `caecilia wait` (EXT-06), tanpa polling.

Dispatch preamble dan laporan akhir (EXT-04, `workers/dispatch.py`):

- Setiap worker (native, fake, agent eksternal) menerima pembuka prompt yang sama, berurutan:
  identitas (`task_id`, `dispatch_id` = `<task_id>:<attempt>:<revisi LEASED>`), aturan (hanya task
  ini, tanpa subagent, hanya file di write set, tanpa commit/push/merge), cara selesai (tepat satu
  laporan), cara bertanya (`status: question`), lalu instruksi, acceptance, dan check command gate.
  Isinya deterministik (tes snapshot) supaya bisa di-cache provider.
- Laporan: `{"dispatch_id", "status": done|failed|question|blocked, "summary" (≤ 3 kalimat / 600
  karakter, lebih panjang dipotong + peringatan), "files", "question", "notes_for_next"}`. Native
  memakai tool `submit_report` (dispatch id diisi worker); agent eksternal menaruhnya sebagai blok
  JSON terakhir di pesan akhirnya.
- `done` = sukses; status lain = gagal dengan `worker_reported_<status>` (alur `question` menyusul
  di EXT-05). Tanpa laporan = `no_report`, JSON rusak = `report_invalid`, `dispatch_id` lain =
  `stale_dispatch`. Orchestrator memeriksa ulang `dispatch_id` sebelum memakai hasil, jadi laporan
  attempt lama tidak bisa menyelesaikan attempt baru.
- `files` hanya informasi: diff dari worktree yang menentukan; perbedaannya dicatat di
  `worker.result.warnings`. `caecilia status` menampilkan `summary` laporan, bukan transkrip.

Adapter `claude-code` (`workers/external/claude_code.py`):

| Hal | Bentuk |
| --- | --- |
| Argv | `claude -p --output-format stream-json --verbose --permission-mode dontAsk --permission-prompts none --restricted --strict-mcp-config --tools <file tools[,Bash]> --allowedTools <file tools, Bash(prefix), Bash(prefix *)> [--model M] [--resume S] [extra_args]` |
| Prompt | lewat stdin; saat `--resume` hanya ringkasan rework (handoff notes sebagai data tak tepercaya) |
| Izin | file tool dibatasi ke worktree; Bash hanya kalau `allow_commands` ada; `extra_args` tidak boleh memuat flag izin/protokol; `--dangerously-skip-permissions` hanya dengan `caecilia run --unsafe-agent-permissions` (tercatat di `run.created.options`) |
| Event | `system/init` → progress durable `agent_started` + `session_id`; teks asisten → `log` (≤ 200 karakter); `tool_use`/`tool_result` → `tool_call`/`tool_result` (input tanpa isi file); `permission_denied` dan `rate_limit_event` ditolak → progress; `result` → `usage` durable + `WorkerResult`; tipe lain hanya di log mentah |
| Error | `agent_auth` (belum login), `agent_quota` (batas pakai; tidak di-retry), `agent_resume_failed` (sesi hilang → sesi baru otomatis), `agent_output_unsupported` (format versi X belum didukung), `agent_error:<subtype>` |
| Rekaman | `tests/fixtures/agents/claude_code/<versi>/*.jsonl`; versi tanpa rekaman → satu peringatan per worker |

## Konteks bersama (M3, ADR-0014)

| Bagian | Bentuk |
| --- | --- |
| Dokumen | `id` (mis. `contract:api`), `kind` (`contract`/`decision`/`note`/`spec`), `revision`, isi = artefak |
| Event dokumen | `document.created`, `document.updated` di stream `doc:<run_id>:<id>`, CAS revisi |
| Deklarasi di plan | `[[doc]]` (id, kind, file awal) dan `context = ["contract:api"]` per task |
| Pin | dicatat saat spawn di `context_pins` dan `worker.started.pins` |
| Invalidasi | `task.context_stale`; RUNNING → STALE → READY; AWAITING_GATE → STALE → REWORK; INTEGRATING dibiarkan |
| Usulan worker | `proposal.created` → validasi → approval → `proposal.applied` / `proposal.rejected` |
| Handoff | `task.handoff {summary, files_changed}` saat DONE; dikirim ke task dependen langsung |
| Batas context pack | 60.000 karakter (default), dipotong dengan penanda id + revisi |

Context pack tidak pernah memuat transkrip worker lain. Semua isi dokumen dan handoff dibungkus penanda
data tak tepercaya, karena isinya berasal dari output model.

## Aturan konkurensi

1. Satu penulis DB: orchestrator. Lease di-insert/CAS di dalam transaksi.
2. Slot (request LLM, exec, merge) hanya dipegang selama operasinya berjalan, tidak pernah sambil
   menunggu task anak (ADR-0010; mencegah deadlock spawn tree).
3. Task paralel wajib mendeklarasikan write set yang tidak beririsan (pola glob). Kalau beririsan → serial.
4. Merge queue serial: setiap kandidat di-rebase ke `main` terbaru dan dites ulang (ADR-0005).
5. Merge terjadi di integration worktree terpisah; ref `main` di-fast-forward paling akhir dengan
   `git update-ref <ref> <baru> <lama>` (CAS).
6. Setiap worker berjalan di process group sendiri; cancel = soft → terminate → kill.
7. Task non-idempoten yang crash masuk NEEDS_HUMAN, tidak pernah di-retry otomatis.

## Antarmuka: perintah global, TUI, dan GUI (ADR-0012, ADR-0015)

Caecilia Harness adalah aplikasi lokal: semua state, worktree, dan kredensial ada di mesin pengguna.
Cara pakainya seperti Claude Code / Gemini CLI: `caecilia` dipanggil dari terminal di folder proyek.

| Tahap | Frontend | Cara bicara ke core |
| --- | --- | --- |
| M1–M3 | Subcommand (`caecilia run/plan/status/graph/doc`) | Fungsi aplikasi di proses yang sama |
| CLI-01 | Perintah global di PATH + `.caecilia.toml` per proyek | — |
| CLI-02 | Sesi interaktif mode baris (`caecilia`) dan mode skrip (`caecilia -p`) | Fungsi aplikasi di proses yang sama |
| M7 | Control API lokal (M7-01) + Retro Dark TUI layar penuh (M7-02) | Control API + baca DB read-only |
| M8 | GUI desktop berjendela (pasti dibangun; teknologi = D13) | Control API yang sama; tidak ada perubahan di core |

Aturan: `interfaces/` hanya berisi parsing input, format tampilan, dan implementasi `UserPrompter`.
Semua logika yang dibutuhkan lebih dari satu frontend berada di luar `interfaces/` (mis. `bootstrap.py`).

### `.caecilia.toml` (konfigurasi proyek, CLI-01)

```toml
version = 1
check = "python -m pytest"        # perintah gate
worker = "native"                 # fake | native | claude-code | codex | gemini-cli (EXT)
provider = "deepseek"
model = "<nama model>"
max_parallel = 2
target = "main"                   # opsional
allow_commands = [["python", "-m", "pytest"], ["uv", "run", "pytest"]]   # hanya untuk mode non-interaktif
```

Prioritas nilai: opsi CLI → `.caecilia.toml` → default. Field tak dikenal ditolak. Tidak pernah berisi API key.

## Interaksi pengguna di M1

Karena hanya satu proses yang menulis DB, di M1 approval dan cancel dilakukan **di terminal yang
menjalankan `caecilia run`**: approval berupa prompt y/n, cancel lewat Ctrl+C (sekali = soft, dua kali
= hard). Proses lain hanya membaca (`caecilia status`). Perintah lintas proses (approve/cancel dari
terminal lain) menyusul di M7 lewat control API lokal, yang nanti juga dipakai GUI (ADR-0012).

## Serial vs paralel (hipotesis, wajib di-benchmark — backlog M2-B)

Waktu serial ≈ jumlah durasi semua task. Waktu paralel ≈ planning + critical path + jumlah waktu gate +
resolusi konflik. Paralel memakan lebih banyak token (setiap worker mendapat context pack sendiri).

Paralelkan hanya jika: ≥ 2 task READY, write set yang dideklarasikan tidak beririsan, setiap task
diperkirakan jauh lebih lama daripada satu siklus gate, dan budget token cukup untuk konteks ganda.
Selain itu jalankan serial.

Tes scheduler M2-03 membuktikan paralelisme lewat interval event yang bertumpuk dan konkurensi puncak 2,
bukan batas wall-clock 1,8 detik. Penyesuaian disetujui pemilik pada 2026-11-18 karena biaya Git dan gate
sungguhan bergantung pada mesin; angka performa tetap menjadi cakupan benchmark M2-B.
