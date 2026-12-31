# No-Wick Telegram Alert Bot (Cloud / OANDA)

Bot Telegram yang kirim alert sinyal "No Wick Strategy" dari data OANDA.
Jalan di cloud gratis EthioDeploy: Background Worker tidak tidur, tanpa kartu kredit, state disimpan di Postgres.

## Sinyal

- Bullish: `close > open` dan `open == low` (tidak ada wick bawah).
- Bearish: `close < open` dan `open == high` (tidak ada wick atas).
- Hanya candle yang sudah close yang dicek. Timeframe default `M15`.
- No Trading Zone: 15:00-19:00 New York. Sinyal di dalam zona dilewati (`SKIP_NO_TRADE_ZONE=true`).
- Saat masuk No Trading Zone, bot yang ON mengirim alert sekali per hari.
- Jam Trading: window yang bisa diset, default 19:00-22:00 WIB. Zona waktu jam trading bisa WIB atau NY (env `TRADING_HOURS_TZ`, default `WIB`). Bot mengirim alert saat jam trading mulai dan saat selesai, sekali per sesi. Set via env `TRADING_HOURS_START`/`TRADING_HOURS_END` atau perintah Telegram `/settrading 19:00 22:00 WIB` (atau `/settrading 19:00 22:00 NY`).
- Toleransi wick: `WICK_TOLERANCE_PIPS=0` artinya `open` harus sama persis dengan `low`/`high`.

## Multi-pengguna (1 bot untuk beberapa orang)

Satu bot Telegram bisa dipakai beberapa chat. Tiap pengguna punya setting sendiri: ON/OFF, watchlist, jam trading, dan mode sinyal. Data candle diambil sekali per siklus untuk semua pengguna, jadi pemakaian OANDA tidak bertambah walau pengguna banyak.

- Pengguna baru cukup kirim `/start` ke bot. Bot mencatat chat id-nya dan memberi setting default dari env.
- `TELEGRAM_CHAT_ID` adalah pemilik (owner). Setting lama (jika ada) dipindah ke owner sekali saat start.
- Isi `ALLOWED_CHAT_IDS` (pisah koma) untuk membatasi hanya chat tertentu yang boleh memakai bot. Kosong = siapa saja yang tahu nama bot bisa `/start`.
- Semua state pengguna disimpan di state yang sama (Postgres `bot_state` atau file state), dengan prefix `u:<chat_id>:`.
- State pengguna tidak bisa dipakai bersama dengan bot lain. Satu database untuk satu bot.

## Perintah Telegram

Kirim ke chat bot. Semua perintah hanya berlaku untuk chat pengirim.

- `/on` - aktifkan alert.
- `/off` - matikan alert. Bot tetap membaca candle, jadi saat `/on` tidak ada alert lama.
- `/status` - cek status ON/OFF, sumber, timeframe, zona, watchlist.
- `/watchlist` - lihat daftar pair.
- `/add EUR/USD` - tambah pair ke watchlist.
- `/remove EUR/USD` - hapus pair dari watchlist.
- `/trading` - lihat jam trading.
- `/settrading 19:00 22:00 WIB` - set jam trading (zona: `WIB` atau `NY`).
- `/mode` - lihat mode sinyal (24h atau trading hours).
- `/setmode 24h` / `/setmode trading` - set mode sinyal.
- `/help` - daftar perintah.

Watchlist awal diambil dari `PAIRS` di env. Setelah diubah lewat Telegram, watchlist disimpan di database dan dipakai saat bot start.

## Deploy ke EthioDeploy (gratis, tanpa kartu)

1. Buat bot Telegram lewat `@BotFather`, simpan token. Kirim `/start` ke bot itu.
2. Ambil `chat.id` dari `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. Buat akun OANDA practice, lalu buat API token di menu API Access.
4. Login ke `https://ethiodeploy.com/login` dengan GitHub. Izinkan repo `nowick-alert`.
5. Klik **New Project**, pilih repo `nowick-alert`.
6. Buka **Settings -> Build**, ubah **Service Type** jadi **Background Worker**.
   Start command biarkan kosong: EthioDeploy otomatis menjalankan `python main.py`.
7. Buka tab **Addons**, tambah **Postgres**. `DATABASE_URL` terisi otomatis ke project.
8. Buka tab **Environment Variables**, isi:
   - `TELEGRAM_BOT_TOKEN` = token bot Telegram cloud
   - `TELEGRAM_CHAT_ID` = chat id Anda (owner)
   - `ALLOWED_CHAT_IDS` = opsional, daftar chat id yang boleh memakai bot, pisah koma. Kosong = siapa saja bisa `/start`.
   - `OANDA_API_TOKEN` = token OANDA
   - `OANDA_ENV` = `practice` (atau `live`)
   - `TIMEFRAME` = `M15`
   - `WICK_TOLERANCE_PIPS` = `0`
   - `SL_PIPS` = `30.6`
   - `SKIP_NO_TRADE_ZONE` = `true`
   - `NO_TRADE_ZONE_START` = `15:00`
   - `NO_TRADE_ZONE_END` = `19:00`
   - `TRADING_HOURS_ALERT` = `true`
   - `TRADING_HOURS_START` = `19:00`
   - `TRADING_HOURS_END` = `22:00`
   - `TRADING_HOURS_TZ` = `WIB` (atau `NY`)
   - `SIGNALS_MODE` = `24h` (atau `trading_hours`)
   - `POLL_SECONDS` = `20`
   - `PAIRS` = opsional, contoh `CAD/JPY,USD/CHF,USD/JPY,AUD/USD,GBP/USD`
9. Klik **Deploy**. Cek log: harus ada `Cloud Bot mulai` dan `State disimpan di database`.
10. Setiap push ke branch `master` otomatis deploy ulang. State (on/off, watchlist, candle terakhir) tetap aman di Postgres.

Tabel database dibuat otomatis: `bot_state (id int primary key, data jsonb)`, id selalu 1.

## Tes lokal

```bash
pip install -r requirements.txt
copy .env.cloud.example .env.cloud   # isi token
python bot_cloud.py --test-telegram
python bot_cloud.py --once --dry-run
python bot_cloud.py
```

## Catatan

- File `.env.cloud` tidak ikut repo (ada di `.gitignore`).
- Tanpa `DATABASE_URL`, bot pakai file `state_cloud.json`, tapi isinya bisa hilang tiap deploy di cloud.
- `requirements.txt` hanya butuh `tzdata` dan `psycopg[binary]`.
- Timeframe bisa diganti lewat `TIMEFRAME`: `M15`, `M30`, `H1`, `H4`, atau `D1`.
- OANDA practice gratis. Cek ketersediaan OANDA di Indonesia sebelum dipakai.
- Bot MT5 lokal (Exness) tetap di laptop: file `bot_mt5.py`, `.env.mt5`, dan `README_MT5.local.md` tidak ikut repo ini.
