# Rekaman output Claude Code (EXT-02)

Satu folder per versi Claude Code. Setiap `.jsonl` adalah output `stdout` dari
`claude -p --output-format stream-json --verbose ...`, satu objek JSON per baris.

## 2.1.337 (direkam 2026-12-05, Windows, model `haiku`)

| File | Asal | Isi |
| --- | --- | --- |
| `success.jsonl` | rekaman nyata | `--permission-mode dontAsk --permission-prompts none --restricted --strict-mcp-config --tools Read,Edit,Write,Glob,Grep,Bash --allowedTools ...,Bash(git status),Bash(git status *)`. Agent menulis `notes.txt`, menjalankan `git status` dan `git log` (yang terakhir diterima Claude Code sebagai read-only), lalu `printf >> notes.txt` **ditolak** (`permission_denied`) |
| `not_logged_in.jsonl` | rekaman nyata | `--bare` tanpa `ANTHROPIC_API_KEY`: `error = authentication_failed`, hasil "Not logged in · Please run /login", exit 1 |
| `resume_not_found.jsonl` | rekaman nyata | `--resume` dengan id sesi yang tidak ada: `startup_failure_reason = resume_target_not_found`, exit 1 |
| `usage_limit.jsonl` | **sintetis** | Dibuat tangan dari bentuk `not_logged_in.jsonl` (error `rate_limit`, `rate_limit_event` dengan status `rejected`, `api_error_status = 429`). Batas pemakaian tidak bisa dipicu dengan aman. Ganti dengan rekaman nyata kalau suatu saat ada |

## Redaksi

- Path worktree diganti `<WORKTREE>`. `tests/fixtures/fake_claude_cli.py` menggantinya kembali dengan
  cwd saat memutar ulang.
- `signature` blok thinking dikosongkan.
- Daftar pribadi di `system/init` dikosongkan (`slash_commands`, `skills`, `plugins`, `agents`,
  `mcp_servers`, `capabilities`), begitu juga `commands_changed`. `credential_expires_at` dihapus.
- Event `system` yang tidak dipakai adapter (`hook_*`, `thinking_tokens`, `ui_invalidate`) dibuang.
- Tidak ada API key, token, atau isi file kredensial di rekaman. Harness tidak pernah membacanya.

## Menambah versi baru

1. Jalankan langkah di `tests/manual/claude_code_smoke.md` dengan versi baru.
2. Simpan output yang sudah diredaksi ke `tests/fixtures/agents/claude_code/<versi>/`.
3. Tambahkan versinya ke `RECORDED_VERSIONS` di `workers/external/claude_code.py`, lalu jalankan
   `uv run pytest tests/unit/test_claude_code_adapter.py tests/contract`.
