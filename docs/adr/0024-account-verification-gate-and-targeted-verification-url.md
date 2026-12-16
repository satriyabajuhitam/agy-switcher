# 24. Account Verification Gate Detection and Targeted Verification URL Normalization

Date: 2026-12-16

## Status

Accepted (Amends ADR 0021 and ADR 0023; aligns with ADR 0005 and ADR 0018)

## Context

Investigasi empiris terhadap error `HTTP Error 403: Forbidden` pada akun baru yang ditambahkan melalui `agy-switch login <alias>` mengungkap celah penanganan **Account Verification Gate** di seluruh jalur telemetri, autentikasi, dan panduan agent:

1. **Error Body HTTP 403 Dibuang Diam-Diam**:
   `QuotaClient.fetch_quota()` (`scripts/agy_switcher/telemetry.py`) memanggil `e.close()` pada `urllib.error.HTTPError` (403) tanpa membaca payload JSON dari CloudCode (`daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary`). Akibatnya, `google.rpc.ErrorInfo` dengan `reason: "VALIDATION_REQUIRED"` dan `metadata.validation_url` hilang sepenuhnya dan hanya tampil sebagai `Error / Unreachable (HTTP Error 403: Forbidden)`.
2. **Bug Multi-Account Browser pada `validation_url` Mentah dari Google**:
   Google mengembalikan `validation_url` berakhiran `&flowName=GlifWebSignIn&authuser` dengan parameter `authuser` **kosong**. Ketika pengguna atau agent menyalin URL mentah tersebut dan membukanya di browser yang sudah login ke beberapa akun Google, Google mengevaluasi akun default browser (`authuser=0`) yang sudah terverifikasi dan langsung mengarahkan ke halaman *"Authentication successful"* (`auth_success_gemini`) tanpa pernah menampilkan proses verifikasi bagi akun target.
3. **Panduan Remediasi yang Salah & Kesenjangan Pasca-Login**:
   - `agy-switch login <alias>` menyelesaikan login OAuth tanpa menguji apakah akun baru langsung tertahan *Account Verification Gate*.
   - *Pre-Flight Auth Gate* (`probe_account_auth`, ADR 0021) mencoba 1x `refresh_access_token()` yang sia-sia pada `403 VALIDATION_REQUIRED` (padahal token OAuth-nya valid) lalu menyarankan `agy-switch login <alias>`, begitu pula `PreInvocation` hook dan `agy-switch doctor`.
   - Di `run_quota_pipeline()`, akun yang sebelumnya memiliki cache di `last_known_quota.json` dapat menyembunyikan status `VALIDATION_REQUIRED` di balik tampilan `(Cached)`.
4. **Risiko Persistensi Token Sesi `plt=`**:
   Parameter `plt=...` pada `validation_url` adalah token continuation sesi Google yang berumur pendek dan berubah di setiap permintaan. Menyimpannya ke disk (`failover_state.json`, `watch.log`) atau mengirimnya ke layanan pihak ketiga (Telegram Bot API) berisiko menghasilkan tautan basi sekaligus membocorkan token sesi.

## Decision

Kami menetapkan enam keputusan arsitektural untuk deteksi **Account Verification Gate** dan pemancaran **Targeted Verification URL**:

### 1. Structured HTTP 403 `VALIDATION_REQUIRED` Parsing di `QuotaClient`
- Pada `urllib.error.HTTPError` dengan kode `403`, `QuotaClient.fetch_quota()` wajib membaca response body JSON secara terbatas/aman sebelum menutup stream, mengekstrak `google.rpc.ErrorInfo` dengan `reason == "VALIDATION_REQUIRED"` dan `metadata.validation_url` (dengan fallback aman ke `google.rpc.Help.links` apabila berhost `accounts.google.com`).
- Menyimpan metadata thread-isolated (`threading.local()`) berupa `last_error_reason = "VALIDATION_REQUIRED"` dan `last_validation_url`, sambil tetap mempertahankan `last_error_type = "auth"` agar jalur fail-closed dan rotasi failover eksisting tetap utuh.

### 2. Strict Allowlist & Deterministic `authuser` Binding (**Targeted Verification URL**)
- Menambahkan fungsi murni `normalize_validation_url(raw_url, email)` di `scripts/agy_switcher/telemetry.py`:
  - **Domain Allowlist**: Wajib menolak URL apa pun yang bukan skema `https` atau tidak memiliki host tepat `accounts.google.com` (mengembalikan `None` untuk mencegah phishing/open-redirect injection).
  - **Deterministic `authuser` Override**: Kapan pun *Token Identity* (email akun, ADR 0018) tersedia dan valid, selalu ikat/timpa parameter query `authuser` menjadi `authuser=<url-encoded email>` (baik saat `authuser` kosong, absen, maupun berisi indeks numerik seperti `0`) sembari mempertahankan seluruh parameter asli Google (`plt`, `continue`, `sarp`, `scc`, `flowName`).
  - Apabila *Token Identity* email tidak tersedia, URL yang lolos allowlist tetap dikembalikan apa adanya disertai catatan agar dibuka di jendela Incognito/Private Window.

### 3. Ephemeral Live-Only Lifecycle untuk `validation_url`
- `validation_url` bersifat **strictly ephemeral**: hanya dipancarkan langsung dari live probe ke output interaktif (`list --quota` / `quota` stdout & `--json`, `switch` error output, dan post-login output pada `login`).
- `validation_url` **dilarang keras** ditulis ke `cache/failover_state.json`, `cache/last_known_quota.json`, `watch.log`, maupun dikirim keluar melalui Telegram Bot API (`/quota` pada `api.py`).
- `cache/failover_state.json["auth_errors"][alias]` hanya menyimpan metadata aman `error_reason: "VALIDATION_REQUIRED"` (tanpa URL `plt=`).

### 4. Interactive Surfaces & Post-Login Verification Probe
- **`agy-switch list --quota` / `quota`** (`telemetry.py`, `formatters.py`, mengamandemen ADR 0023): Ketika live probe mengembalikan `VALIDATION_REQUIRED`, status **tidak boleh disembunyikan di balik fallback `(Cached)`**; baris kuota menampilkan `Verification Required (403)` dan footer menampilkan aksi verifikasi dengan *Targeted Verification URL* (serta field `error_reason` dan `validation_url` pada `--json`).
- **`agy-switch switch <alias>`** (*Pre-Flight Auth Gate*, mengamandemen ADR 0021): Saat probe awal mendeteksi `VALIDATION_REQUIRED`, gate **melewati panggilan `refresh_access_token()` yang sia-sia**, tetap **fail-closed** (`AccountAuthError`), mencatat `error_reason: "VALIDATION_REQUIRED"` ke `auth_errors`, dan menampilkan *Targeted Verification URL* alih-alih menyarankan `agy-switch login <alias>`.
- **`agy-switch login <alias>`** (`vault.py`, `cli.py`): Menjalankan 1x probe cepat pasca-login (timeout 2.0s, fail-open bila jaringan/offline); token OAuth tetap disimpan ke vault (exit `0`), namun apabila terdeteksi `VALIDATION_REQUIRED`, CLI segera menampilkan peringatan dan *Targeted Verification URL* agar operator dapat memverifikasi akun seketika.

### 5. Secondary Surfaces (`PreInvocation` Hook, `doctor`, Telegram `/quota`)
- **`PreInvocation` hook (`hook.py`)**: Tetap merotasi keluar dari akun aktif yang kena `VALIDATION_REQUIRED` ke akun standby sehat, mencatat `error_reason: "VALIDATION_REQUIRED"` di `failover_state.json` (tanpa URL), dan mengubah saran `ephemeralMessage` agar mengarahkan pengguna menjalankan `agy-switch list --quota` untuk mengambil link verifikasi fresh.
- **`agy-switch doctor` (Layer 2)**: Tetap melaporkan `[FAIL]` (aktif) / `[WARN]` (standby) untuk akun karantina dengan `error_reason == "VALIDATION_REQUIRED"`, dengan saran remediasi menjalankan `agy-switch list --quota` (bukan `agy-switch login`).
- **Telegram `/quota` (`api.py`)**: Menampilkan status `Verification Required` disertai saran menjalankan `agy-switch list --quota` secara lokal tanpa mengirimkan URL `plt=` melewati Telegram.

### 6. Agent Skill Contract (`skills/agy-switch/SKILL.md`)
- Menambahkan prosedur eksplisit untuk `403 VALIDATION_REQUIRED` di `skills/agy-switch/SKILL.md`: baris kuota akun sehat tetap menyembunyikan email sesuai aturan tampilan chat, namun khusus saat akun terkena *Account Verification Gate*, agent **wajib meneruskan *Targeted Verification URL* secara utuh dari output `agy-switch` (termasuk `authuser=<email>`)** dan menyarankan pengguna membukanya pada profil akun terkait atau jendela Incognito.

## Considered Options & Rejected Alternatives

- **Menyimpan `validation_url` di `cache/failover_state.json` agar bisa dibaca `doctor` / `status`**: Ditolak karena token `plt=` berumur pendek (cepat basi) dan merupakan continuation token sesi Google yang tidak boleh dipersistensikan di disk/log.
- **Menyalin `validation_url` Mentah Tanpa Memaksa `authuser=<email>`**: Ditolak karena Google mengirim `&authuser` kosong (atau berpotensi `authuser=0`), yang terbukti secara empiris menyebabkan browser multi-akun melompati verifikasi ke halaman sukses menggunakan akun default.
- **Menjalankan 1x `refresh_access_token()` pada `403 VALIDATION_REQUIRED` di *Pre-Flight Auth Gate***: Ditolak karena token OAuth tidak kedaluwarsa/dicabut, sehingga refresh hanya menambah latensi tanpa pernah menyelesaikan challenge verifikasi.
- **Tetap Memakai Fallback `(Cached)` Saat Live Probe Mengembalikan `VALIDATION_REQUIRED`**: Ditolak karena menyamarkan akun yang sudah diblokir Google sebagai akun berkondisi kuota lama yang seolah masih bisa digunakan.
- **Mengirim `validation_url` Langsung ke Chat Telegram `/quota`**: Ditolak demi menjaga kerahasiaan token continuation sesi `plt=` agar tidak melintasi server pihak ketiga.

## Consequences

**Positif:**
- Operator dan agent selalu menerima *Targeted Verification URL* yang akurat, fresh, tervalidasi domain `accounts.google.com`, dan terikat ke email akun target sejak momen `agy-switch login`, `list --quota`, maupun `switch`.
- Tidak ada kebocoran token `plt=` ke disk, audit log, maupun Telegram.
- Menghilangkan loop kebingungan antara `403 VALIDATION_REQUIRED` dengan token rusak (`agy-switch login` berulang tidak lagi disarankan untuk kasus verifikasi).

**Negatif / Mitigasi:**
- *Tambahan 1x HTTP probe singkat (maks 2.0s) di akhir `agy-switch login <alias>`*: Bersifat fail-open terhadap error jaringan/offline sehingga tidak pernah membatalkan penyimpanan token yang sudah berhasil diautentikasi.
- *Perlu pembaruan selektif pada test suite & delta spec (`triad-failover-integration`)*: Kontrak `Pre-Flight Auth Gate`, `QuotaClient`, `run_quota_pipeline`, `formatters`, `doctor`, dan `hook` akan disinkronkan secara aditif melalui delta specification sebelum implementasi.
