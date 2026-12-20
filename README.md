# No-Wick Telegram Alert Bot

Ada dua bot, keduanya memakai strategi dari `NO WICK STRATEGY.docx`:

| Bot | File jalan | Sumber data | Tempat |
|---|---|---|---|
| Bot Cloud | `bot_cloud.py` | OANDA | cloud gratisan |
| Bot MT5 | `bot_mt5.py` | MetaTrader 5 | laptop Windows |

Setiap bot punya bot Telegram sendiri (token beda), file `.env` sendiri, dan file state sendiri. Jadi on/off dan watchlist tiap bot terpisah.

## Sinyal

- Bullish: `close > open` dan `open == low` (tidak ada wick bawah).
- Bearish: `close < open` dan `open == high` (tidak ada wick atas).
- Hanya candle yang sudah close yang dicek. Timeframe default `M15`.
- No Trading Zone: 15:00-19:00 New York. Sinyal di dalam zona dilewati (`SKIP_NO_TRADE_ZONE=true`).
- Saat masuk No Trading Zone, bot yang ON mengirim alert sekali per hari.

## Perintah Telegram

Kirim ke chat bot. Hanya diterima dari `TELEGRAM_CHAT_ID`.

- `/on` - aktifkan alert.
- `/off` - matikan alert. Bot tetap membaca candle, jadi saat `/on` tidak ada alert lama.
- `/status` - cek status ON/OFF, sumber, offset jam server (bot MT5), timeframe, zona, watchlist.
- `/watchlist` - lihat daftar pair.
- `/add EUR/USD` - tambah pair ke watchlist.
- `/remove EUR/USD` - hapus pair dari watchlist.
- `/help` - daftar perintah.

Watchlist awal diambil dari `PAIRS` di file `.env`. Setelah diubah lewat Telegram, watchlist disimpan di file state dan dipakai saat bot start. Hapus file state untuk kembali ke `PAIRS`.

## 1. Siapkan dua bot Telegram

1. Chat `@BotFather`, buat bot pertama (misal `NoWick Cloud`), simpan token.
2. Buat bot kedua (misal `NoWick MT5`), simpan token.
3. Kirim satu pesan ke masing-masing bot.
4. Buka `https://api.telegram.org/bot<TOKEN>/getUpdates`, ambil `chat.id`.
5. Token bot pertama dipakai di `.env.cloud`, token bot kedua di `.env.mt5`.

Token harus beda karena tiap bot membaca perintah Telegram sendiri. Kalau dua bot pakai token yang sama, Telegram menolak salah satunya.

## 2. Bot Cloud (OANDA, untuk cloud gratisan)

1. Buat akun OANDA practice, lalu buat API token di menu API Access.
2. Copy `.env.cloud.example` jadi `.env.cloud`, isi token Telegram bot cloud, `TELEGRAM_CHAT_ID`, dan `OANDA_API_TOKEN`.
3. Pindahkan file ini ke cloud (EthioDeploy paket gratis tanpa kartu: Background Worker tidak tidur).
   File yang dibutuhkan: `no_wick_bot.py`, `bot_cloud.py`, `.env.cloud`, `requirements.txt`.
4. Di panel, jalankan `pip install -r requirements.txt`.
5. Isi file env (`DATABASE_URL` wajib, karena cloud menghapus file tiap deploy).
6. Tes pesan: `python bot_cloud.py --test-telegram`
7. Tes baca data tanpa kirim: `python bot_cloud.py --once --dry-run`
8. Jalankan sebagai Background Worker dengan perintah `python bot_cloud.py`.

`DATABASE_URL` berisi alamat database yang disediakan paket cloud. Bot simpan on/off dan watchlist di database, bukan di file. Tanpa `DATABASE_URL`, bot pakai file lokal, tapi isinya bisa hilang tiap deploy.

## 3. Bot MT5 (laptop Windows)

1. Install Python 3.10+ dan MetaTrader 5. Buka MT5, login, pastikan pair ada di Market Watch.
2. `pip install -r requirements.txt`
3. Copy `.env.mt5.example` jadi `.env.mt5`, isi token Telegram bot MT5 dan `TELEGRAM_CHAT_ID`.
4. Tes pesan: `python bot_mt5.py --test-telegram`
5. Tes baca data tanpa kirim: `python bot_mt5.py --once --dry-run`
6. Jalankan: `python bot_mt5.py`

Kalau nama simbol broker berakhiran (misal `EURUSD.a`), isi `MT5_SYMBOL_SUFFIX=.a`.

Offset jam server MT5 dideteksi otomatis. Bot membandingkan jam tick terakhir MT5 dengan jam UTC laptop, lalu menyimpan hasilnya di state. Jadi tidak perlu ganti offset saat musim panas atau musim dingin. Exness memakai GMT+0, tetapi deteksi ini tetap jalan untuk broker lain.

Saat market tutup, tick terakhir tidak bergerak. Bot memakai offset terakhir yang tersimpan (atau UTC+0 sementara jika belum ada). Saat market buka lagi, offset diperbarui sendiri. Offset yang dipakai bisa dilihat lewat `/status` di bot MT5.

## State di database (untuk cloud)

Cloud gratis sering menghapus file tiap deploy. Bot cloud pakai database bila `DATABASE_URL` di-set, atau bila ada variabel `PGHOST`, `PGDATABASE`, `PGUSER`, dan `PGPASSWORD`.

Tabel yang dipakai dibuat otomatis: `bot_state (id, data)`. ID selalu 1.

Lokasi file state lokal tetap dipakai untuk bot MT5, karena di laptop file tidak hilang.
## Catatan

- On/off disimpan di file state, jadi tetap berlaku setelah bot restart.
- Kalau dua bot ON bersamaan, alert sinyal bisa datang dua kali (dari bot cloud dan bot MT5). Data MT5 dan OANDA bisa beda tipis, jadi sinyal juga bisa beda.
- OANDA practice gratis. Cek ketersediaan OANDA di Indonesia sebelum dipakai.
- Timeframe bisa diganti lewat `TIMEFRAME` di file `.env`: `M15`, `M30`, `H1`, `H4`, atau `D1`.
- File state: `state_cloud.json` dan `state_mt5.json`. Bot cloud pakai database kalau `DATABASE_URL` di-set.
- Bot cloud butuh `psycopg[binary]` untuk database. Sudah ada di `requirements.txt`.
