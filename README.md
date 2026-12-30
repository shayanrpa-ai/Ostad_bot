# Unfold News Bot (v5 — Telegram-Only, Video Support, 2-Agent Free AI)

نسخه سبک و آماده استقرار **`@Unfold_News`** برای اجرای سریع و رایگان روی یک **مخزن عمومی (Public) گیت‌هاب** با معماری ۲-ایجنتی (**Groq + Gemini**) و منابع تماماً تلگرامی.

## تغییرات کلیدی نسخه ۵
- **منابع تماماً تلگرامی (`rss_feeds: []`):** ۱۳ کانال عمومی و فعال تلگرام (`filter_mode: "all"`, `enabled: true`):
  - `TelNews_Magazine`, `FieldReports`, `persian_trend_official`, `iran_jahan_darlahze`, `FlightRadar247`, `OSINTdefender`, `ClashReport`, `Middle_East_Spectator`
  - **جدید:** `drtel`, `iran_efsha_news`, `Guard_newz`, `TahlilZamane`, `nabe_saman`
- **پشتیبانی مستقیم ویدیوی کوتاه:** استخراج URL مستقیم `<video src>` / `<source src>` از `t.me/s/` (با حذف استیکر/انیمیشن ایموجی) و ارسال با `sendVideo` (`supports_streaming: True`، کپشن حداکثر ۱۰۲۴ کاراکتر) با fallback خودکار به `sendPhoto` و سپس `sendMessage`.
- **حواشی روز و پست‌های فان + صحیح‌نویسی بی‌طرف:**
  - `is_news: true` برای اخبار واقعی، حواشی ترند روز و پست‌های وایرال/فان باکیفیت.
  - `is_news: false` فقط برای اسپم، تبلیغ، قرعه‌کشی، لینک رفرال، پست یک‌کلمه‌ای، توهین خالص یا تبلیغ متقابل کانال («عضو شید / فوروارد کنید»).
  - بازنویسی فارسی تمیز و بی‌طرف با حذف شعارها، جهت‌گیری، ایموجی، پرچم، هشتگ، آیدی و لینک.
- **معماری ۲-ایجنتی حفظ‌شده:**
  - **Agent 1 (`Groq`):** رتبه‌بندی مرحله اول با حذف `<think>...</think>` و `backfill` خودکار (fallback به Gemini و سپس ترتیب زمانی).
  - **Agent 2 (`Gemini`):** دروازه‌بان و بازنویس فارسی (fallback به Groq در خطای `429`).

## راه‌اندازی روی GitHub (Public Repo)
1. یک مخزن **Public** جدید بسازید و محتوای این پوشه را آپلود یا push کنید.
2. از مسیر **Settings → Secrets and variables → Actions** این ۳ سکرت را ثبت کنید:
   - `TELEGRAM_BOT_TOKEN`
   - `GEMINI_API_KEY`
   - `GROQ_API_KEY`
3. در تب **Actions** گزینه **Run workflow** (`workflow_dispatch`) را اجرا کنید.
