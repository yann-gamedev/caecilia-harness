# Keputusan terbuka

Keputusan milik Chris. Selama belum diputuskan, agent memakai **Default sementara**.
Setelah diputuskan: isi kolom "Keputusan", lalu bila perlu ubah ADR terkait.

| ID | Pertanyaan | Default sementara | Keputusan |
| --- | --- | --- | --- |
| D1 | Adapter agent eksternal (Claude Code, Codex) masuk MVP? | Tidak. Native worker dulu; eksternal di M5. | **Diperbarui 2026-11-24:** dimajukan sebagai EXT-01 s.d. EXT-06 (prompt 36–42), karena ini satu-satunya jalur sah memakai langganan. Lihat ADR-0018. |
| D2 | Provider model pertama untuk native worker | Belum dipilih. Prompt 14 (M1-14) terblokir; M1-01 s.d. M1-13 jalan dengan provider dan worker palsu. | **Diputuskan 2026-11-16:** DeepSeek, lewat API resminya dengan API key (ADR-0007). Dikerjakan di M1-14. |
| D3 | Bahasa implementasi | Python 3.12 (ADR-0001). | |
| D4 | Otonomi merge | Fast-forward ke branch utama minta konfirmasi; `--auto-merge` opsional. | |
| D5 | Default approval | `ask` untuk exec (ADR-0008). | |
| D6 | OS target MVP | Windows + Linux. Sandbox hanya Linux (bwrap); di Windows exec selalu `ask` kecuali `--unsafe-no-sandbox`. | |
| D7 | Lisensi dan distribusi | Belum dipilih; belum ada file LICENSE. Jangan publikasikan repo sebelum diputuskan. | **Diputuskan 2026-12-08:** belum ada lisensi; repo tetap private sampai pemilik memutuskan lain. |
| D8 | Nama produk | "Caecilia Harness". Hindari nama/logo DeepSeek, Claude Code, Anthropic, OpenAI. | |
| D9 | Multi-user di roadmap | Tidak (SQLite lokal, ADR-0002). | |
| D10 | Bentuk antarmuka | — | **Diputuskan 2026-11-11, diperbarui 2026-11-23:** perintah global `caecilia` (sesi interaktif + `-p` + subcommand), TUI (M7), lalu GUI desktop yang **pasti** dibangun (M8). Lihat ADR-0012 dan ADR-0015. |
| D11 | `max_parallel` default | 2 sampai benchmark M2-B (prompt 22) selesai; lalu ditetapkan dari data. | |
| D12 | Provider model kedua (Gemini) | Belum. Key Gemini sudah bisa disimpan, tetapi belum dipakai worker atau planner. Prompt 23 menunggu keputusan ini. | **Diputuskan 2026-12-08:** ditunda. Prompt 23 tetap menunggu. |
| D13 | Teknologi GUI desktop | Belum. Prompt 34 (M8-01) menyiapkan perbandingan Tauri / Electron / PySide6 dan spike; pemilik memilih setelahnya. | |
| D14 | Agent mana yang boleh dipakai dengan **langganan** lewat harness | Claude Code: boleh (login sendiri ke binary resmi, ADR-0018). Codex dan Gemini CLI: hanya `auth = "api-key"` sampai pemilik membaca terms masing-masing dan mengisi kolom ini. | **Diputuskan 2026-12-08:** Codex dan Gemini CLI hanya `auth = "api-key"` untuk sekarang; Claude Code tetap boleh langganan (ADR-0018). |
