# 23. Quota Telemetry User-Agent Gating, Endpoint Affinity, and Transparent Cached Telemetry

Date: 2026-12-01

## Status

Accepted (Amends ADR 0005 and ADR 0021; aligns with ADR 0015)

## Context

Investigasi empiris terhadap anomali `agy-switch quota --format list` (hilangnya tampilan kuota `weekly` dan membekunya kuota seluruh akun non-aktif di angka lama `8%–18%`) mengungkap rantai kegagalan empat lapis pada jalur telemetri `QuotaClient`, `PreInvocation` hook, dan formatter CLI:

1. **User-Agent Version Gating di `daily-cloudcode-pa.googleapis.com`**:
   Mulai 2026-12-01 ~04:03 UTC, endpoint `https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary` menerapkan *User-Agent gating*. Permintaan dengan header lama `User-Agent: Antigravity/2.5.5` tetap mendapat respons **HTTP 200 OK**, tetapi grup `"Gemini Models"` (beserta bucket `gemini-5h` dan `gemini-weekly`) dihilangkan sepenuhnya dan hanya menyisakan `"Claude and GPT models"`. Header berformat `antigravity/hub/2.24.0` (atau `antigravity/cli/1.5.18`) mengembalikan grup `"Gemini Models"` lengkap. Dengan rencana penghentian penuh model non-Gemini di Antigravity bulan ini (selaras dengan ADR-0015), *User-Agent gating* di masa depan dapat pula menghasilkan respons HTTP 200 dengan `"groups": []` (kosong total).
2. **Silent Empty-Parse Failure & Hook Ping-Pong**:
   Karena HTTP status adalah 200 OK dan parser Gemini-eksklusif (`parse_quota_response()`) hanya mengekstrak grup Gemini, hasil parse menjadi `{}` tanpa menyetel `last_error` maupun mencetak peringatan ke `stderr`. Kegagalan ini berubah menjadi `"Fetch failed"` generik, memicu fallback cache permanen, dan menyebabkan `PreInvocation` hook (`hook.py`) melakukan rotasi bolak-balik (*ping-pong*) berulang kali berdasarkan cache usang.
3. **Cache Poisoning via Cross-Environment Fallback (`cloudcode-pa`)**:
   Saat terjadi timeout/5xx sesaat pada `daily-cloudcode-pa`, fallback default ke `https://cloudcode-pa.googleapis.com` mengembalikan kuota **100% sintetis** (`reset_time = now+5h` dan `now+7d`) bagi akun yang beroperasi di lingkungan `daily-cloudcode-pa`, sehingga meracuni `last_known_quota.json` dan menyesatkan `RotationEngine`.
4. **Opaque `(Cached)` Rendering (Keterbatasan ADR-0005)**:
   Formatter CLI (`formatters.py`) langsung mengembalikan `"{quota}% (Cached)"` saat `cached=True`, menyembunyikan rincian bucket `[5h | wk]` sekaligus menyembunyikan usia data (`cached_at`), sehingga data yang sudah kedaluwarsa berjam-jam tampak identik dengan cache segar.

## Decision

Kami menetapkan lima pilar penguatan telemetri, ketahanan hook, dan transparansi kuota:

### 1. Configurable `User-Agent` Default (`antigravity/hub/2.24.0`)
- Memperbarui header default `QuotaClient` ke konstanta `DEFAULT_QUOTA_USER_AGENT = "antigravity/hub/2.24.0"`.
- Menyediakan override tanpa ubah kode melalui environment variable `AGY_QUOTA_USER_AGENT` (selaras dengan pola `AGY_CLOUD_CODE_ENDPOINT` di `resolve_quota_endpoint()`), menjaga nol overhead subprocess pada jalur *Fast Telemetry* maupun `PreInvocation` hook.

### 2. Same-Environment Endpoint Affinity (Disable Default Cross-Env Fallback)
- Menonaktifkan fallback otomatis lintas-lingkungan dari `daily-cloudcode-pa` ke `cloudcode-pa.googleapis.com` secara default (`fallback_quota_endpoint=None`).
- Fallback tetap tersedia secara *opt-in* eksplisit lewat parameter konstruktor `fallback_quota_endpoint` atau environment variable `AGY_FALLBACK_CLOUD_CODE_ENDPOINT`.
- Jika endpoint primer mengalami gangguan sesaat, `QuotaClient` gagal secara jujur agar pipeline jatuh ke cache lokal (`last_known_quota.json`) alih-alih menerima angka 100% sintetis lintas-lingkungan.

### 3. Explicit Quota Gating Drift Detection (`error_type = "schema"`)
- Ketika endpoint mengembalikan HTTP 200 JSON valid namun tidak mengandung grup Gemini yang dapat diparsing — baik ketika `"Gemini Models"` absen dari daftar grup maupun ketika `"groups"` kosong (`[]`) pasca-depresiasi model non-Gemini — `QuotaClient.fetch_quota()` wajib mengklasifikasikannya secara eksplisit sebagai **Quota Gating Drift**:
  - Menyetel `last_error_type = "schema"` (eksplisit non-auth agar **tidak pernah** memicu *Auth Quarantine* palsu terhadap token OAuth valid).
  - Menyetel `last_error` yang deskriptif (menyebut hilangnya grup `"Gemini Models"` dan indikasi *User-Agent/API gating*) serta mencetak peringatan ke `stderr` yang menyertakan petunjuk override `AGY_QUOTA_USER_AGENT`.

### 4. Systemic Fail-Open on `schema` Drift in Hook & Pre-Flight Auth Gate (Amends ADR-0021)
- Karena *Quota Gating Drift* merupakan perubahan kontrak upstream yang memengaruhi seluruh akun secara seragam (bukan kegagalan akun tunggal):
  - **`PreInvocation` hook (`hook.py`)**: Saat active probe mengembalikan `error_type == "schema"`, hook wajib segera **fail-open dan mempertahankan akun aktif** (melewati Tier 3 standby probing dan rotasi, mencegah *ping-pong* berbasis cache usang).
  - ***Pre-Flight Auth Gate* (`probe_account_auth`)**: Saat probe mengembalikan `error_type == "schema"`, gate wajib **fail-open dengan peringatan** (`ok=True, fail_open=True, error_type="schema"`), sehingga manual `agy-switch switch <alias>` tetap beroperasi tanpa terblokir drift upstream.

### 5. Transparent Cached Telemetry & Minimal CLI Surface (Amends ADR-0005 Decision #6)
- Memperluas tampilan mode `(Cached)` di `formatters.py` secara *backward-compatible*:
  - Tetap merender rincian bucket `[5h: ... | wk: ...]` beserta countdown masing-masing (termasuk `(expired)` jika `reset_time` bucket telah lewat dan `(in ...)` jika masih di masa depan) apabila data `buckets` tersedia pada entri cache.
  - Menampilkan usia cache relatif berdasarkan *Account-Level Cache Freshness* (`cached_at`) selaras gaya ringkas `format_countdown()` (`<1m ago`, `15m ago`, `8h 30m ago`, `2d 3h ago`), misalnya:
    `18% [5h: 100% (expired) | wk: 18% (in 2d 5h)] (Cached, 8h 30m ago)`.
  - Tetap fallback mulus ke `"{quota}% (Cached)"` apabila baik `buckets` maupun `cached_at` tidak tersedia.
- Permukaan CLI tetap minimal sesuai ADR-0005 (`--format list` saja, tanpa menambah shorthand flag `--list`).

## Considered Options & Rejected Alternatives

- **Dynamic Runtime Detection via `agy --version` Subprocess**: Ditolak karena menambah latensi subprocess/I/O pada setiap pemanggilan *Fast Telemetry* dan `PreInvocation` hook serta menciptakan ketergantungan pada binary CLI eksternal.
- **Mempertahankan Default Fallback ke `cloudcode-pa.googleapis.com`**: Ditolak karena secara empiris mengembalikan kuota 100% sintetis untuk akun `daily-cloudcode-pa`, merusak akurasi cache dan keputusan `RotationEngine`.
- **Memperlakukan `error_type = "schema"` Seperti Network Error Biasa di `hook.py`**: Ditolak karena tetap jatuh ke Tier 3 saat cache akun aktif `< threshold` dan memicu rotasi *ping-pong* sia-sia.
- **Menghilangkan Countdown Bucket atau Tetap Memakai `"{quota}% (Cached)"` Polos**: Ditolak karena menyembunyikan informasi kuota `weekly`, menyamarkan bucket `5h` yang sudah reset (`expired`), dan menutupi staleness data dari operator.
- **Menambah Alias Flag `--list` pada `quota`/`list`**: Ditolak untuk menjaga kontrak CLI tetap ringkas dan satu jalan sesuai ADR-0005.

## Consequences

**Positif:**
- Mengembalikan telemetri live `5h` dan `weekly` untuk seluruh akun di `daily-cloudcode-pa.googleapis.com`.
- Menghilangkan *cache poisoning* 100% sintetis dari endpoint produksi yang tidak sepadan.
- Perubahan *User-Agent gating* Google di masa depan (termasuk saat `groups: []` pasca-pensiunnya model non-Gemini) langsung terdeteksi secara eksplisit di percobaan pertama, dapat dimitigasi instan via `AGY_QUOTA_USER_AGENT`, tidak memicu *Auth Quarantine* palsu, dan tidak memicu *switch storm* di `PreInvocation` hook.
- Operator langsung melihat kuota `weekly`, status reset per bucket (`expired` vs `in ...`), sekaligus usia data cache saat fallback terjadi.

**Negatif / Mitigasi:**
- *Pengguna yang Memang Mengandalkan Fallback ke `cloudcode-pa`*: Tetap didukung via opt-in `AGY_FALLBACK_CLOUD_CODE_ENDPOINT` atau argumen eksplisit `fallback_quota_endpoint`.
- *Kontrak Unit Test Lama pada `fallback_quota_endpoint` & Format `(Cached)`*: Perlu pembaruan selektif pada test suite untuk mencerminkan default baru dan format cached yang diperkaya sambil menjaga kompatibilitas payload minimal tanpa `buckets`/`cached_at`.
