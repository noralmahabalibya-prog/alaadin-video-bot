# بوت تيليجرام لتحميل الفيديوهات 🎬

بوت تيليجرام بواجهة عربية يحمّل الفيديوهات من **X (تويتر)** و**تيك توك (بدون علامة مائية)** و**إنستغرام** و**ثريدز (Threads)** و**يوتيوب** (ويدعم أيضاً فيسبوك وريديت)، ويرسلها للمستخدم داخل تيليجرام.

- FastAPI + Webhook (يرد على تيليجرام فوراً ويعالج التحميل في الخلفية).
- `yt-dlp` + `ffmpeg` لاختيار MP4 بصيغة H.264/AAC مع `faststart`، وضغط تلقائي إذا تجاوز الحجم 49 ميغابايت.
- حد أقصى تحميلين في نفس الوقت (`asyncio.Semaphore(2)`) حتى لا تنفد ذاكرة Render المجانية (512MB).
- إذا حجب تيك توك طلبات yt-dlp (يحدث أحياناً من عناوين الاستضافة برمز 403)، يستخدم البوت مصدراً احتياطياً عاماً (tikwm) يجلب نسخة تيك توك بدون علامة مائية.
- حماية من روابط الشبكات الداخلية (SSRF): يقبل فقط نطاقات المنصات المدعومة التي تشير لعناوين عامة.
- يسجّل الـ Webhook تلقائياً عند التشغيل إذا كان `TELEGRAM_BOT_TOKEN` و`RENDER_EXTERNAL_URL` (أو `WEBHOOK_URL`) موجودين.

## متغيرات البيئة

| المتغير | الوصف |
|---|---|
| `TELEGRAM_BOT_TOKEN` | توكن البوت من [@BotFather](https://t.me/BotFather) (سري) |
| `WEBHOOK_SECRET` | سر يتحقق منه البوت في ترويسة `X-Telegram-Bot-Api-Secret-Token` (يولّده Render تلقائياً) |
| `WEBHOOK_URL` | اختياري: رابط الخدمة العام إذا لم تكن على Render |
| `RENDER_EXTERNAL_URL` | يضبطه Render تلقائياً |
| `ADMIN_USER_ID` | معرّف (أو معرّفات مفصولة بفاصلة) مشرف البوت لأوامر `/admin` و`/stats` و`/broadcast` وغيرها |
| `FORCE_SUB_CHANNEL` | اختياري: قناة الاشتراك الإجباري مثل `@mychannel` (يجب أن يكون البوت مشرفاً فيها) |
| `SPONSOR_TEXT` | اختياري: نص إعلاني يظهر تحت كل فيديو |
| `DATA_DB_PATH` | اختياري: مسار قاعدة SQLite (افتراضياً `/tmp/tg_video_bot.sqlite3`) |
| `PORT` | يضبطه Render تلقائياً (افتراضياً 10000) |

## النشر على Render

1. أنشئ البوت عند @BotFather وانسخ التوكن.
2. ارفع هذا المجلد إلى مستودع GitHub.
3. في Render: **New → Blueprint** واختر المستودع (سيقرأ `render.yaml`)، أو **New → Web Service** بنوع Docker وخطة Free مع Health Check Path = `/healthz`.
4. أدخل `TELEGRAM_BOT_TOKEN` عند الطلب.
5. بعد النشر افتح `https://<service>.onrender.com/healthz` وتتأكد أنها ترجع `{"ok": true, "service": "tg-video-bot"}`.

ملاحظة: خطة Render المجانية تُدخل الخدمة في وضع السكون بعد فترة خمول، وأول طلب بعدها قد يتأخر حتى تستيقظ الخدمة.

## التشغيل محلياً

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# يحتاج ffmpeg مثبتاً على النظام
uvicorn app:app --host 0.0.0.0 --port 10000
```
(بدون `TELEGRAM_BOT_TOKEN` يعمل خادم الصحة فقط ولا يسجّل Webhook.)

## الاستخدام

- `/start` أو `/help`: رسالة الترحيب.
- أرسل أي رابط فيديو، ويرد البوت بالفيديو.

## أوامر المشرف

- `/myid`: يعرض معرّفك الرقمي (للجميع).
- `/admin`: لوحة التحكم. `/stats`: الإحصائيات.
- `/setchannel @channel` و`/clearchannel`: الاشتراك الإجباري.
- `/setad <النص>` و`/clearad`: الإعلان تحت الفيديو.
- `/broadcast <النص>`: رسالة لكل المستخدمين.

ملاحظة: قاعدة البيانات على خطة Render المجانية مؤقتة وتُمسح عند إعادة النشر أو السكون، لذلك استخدم `FORCE_SUB_CHANNEL` و`SPONSOR_TEXT` كقيم ثابتة.
