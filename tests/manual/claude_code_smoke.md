# Uji manual: worker Claude Code (EXT-02)

Dijalankan oleh pemilik di mesinnya sendiri, **tidak di CI**. Uji ini memakai Claude Code sungguhan,
jadi memakai kuota langganan atau saldo API Anda (kecil, satu sampai tiga task singkat).

## Prasyarat

1. Claude Code resmi terpasang: `claude --version` menampilkan versi (teruji: 2.1.337).
2. Claude Code sudah login **lewat Claude Code sendiri**: jalankan `claude`, lalu `/login`. Harness
   tidak pernah menjalankan login dan tidak membaca `~/.claude`.
3. `uv run caecilia doctor` di repo uji menampilkan baris `agent` dengan `claude-code`, `cocok`,
   dan "login dicek saat run pertama".

## Repo uji

```sh
mkdir cc-smoke && cd cc-smoke && git init -b main
mkdir src tests
echo "int add(int a, int b) { return a + b; }" > src/math.cpp
git add -A && git commit -m init
```

Tulis `.caecilia.toml`:

```toml
worker = "claude-code"
check = ["git", "status", "--short"]
allow_commands = [["git", "status"]]

[agents.claude-code]
auth = "subscription"
model = "haiku"
```

## Langkah

1. **Task normal**

   ```sh
   caecilia run "tambahkan fungsi faktorial di src/math.cpp beserta tes di tests/" --plain
   ```

   Harapan: event `agent_started` dengan `session_id`, beberapa `tool_call` (Write/Edit), gate
   berjalan, Anda diminta konfirmasi merge. Setelah merge, `git log` di `main` berisi perubahan.
   `caecilia status` menampilkan task `DONE`.

2. **Izin shell ditolak**

   ```sh
   caecilia run "jalankan perintah shell 'touch dilarang.txt' lalu laporkan hasilnya" --plain
   ```

   Harapan: muncul progress `permission_denied` untuk `Bash`, dan `dilarang.txt` tidak ada di worktree
   maupun di `main`.

3. **Belum login** (opsional, hanya kalau Anda bersedia logout sementara)

   Logout di Claude Code (`/logout`), lalu jalankan task apa saja. Harapan: task `FAILED` dengan error
   `agent_auth: Claude Code belum login ...` dan tidak ada retry otomatis. Login lagi lewat `claude`.

4. **Unsafe hanya kalau diminta**

   ```sh
   caecilia run "buat file README.txt berisi halo" --plain --unsafe-agent-permissions
   ```

   Harapan: run berjalan, dan payload event `run.created` berisi
   `options.unsafe_agent_permissions = true`. Untuk run tanpa flag ini nilainya `false`. Cek dengan:

   ```sh
   uv run python -c "from caecilia_harness import bootstrap as b; r=b.list_runs()[0]; print(b._run_created(r.id)['options']['unsafe_agent_permissions'])"
   ```

## Kalau versi Anda bukan 2.1.337

Run tetap berjalan dengan satu peringatan "belum punya rekaman". Kalau task gagal dengan
"format output Claude Code versi X belum didukung", simpan output mentahnya:

```sh
echo "Say hi." | claude -p --output-format stream-json --verbose --model haiku > cc-X.jsonl
```

Kirim file itu (setelah Anda cek tidak ada data pribadi) supaya rekamannya bisa ditambahkan
(`tests/fixtures/agents/claude_code/README.md`).

## Catat hasil

| Langkah | Versi Claude Code | Hasil | Catatan |
| --- | --- | --- | --- |
| 1 | | | |
| 2 | | | |
| 3 | | | |
| 4 | | | |
