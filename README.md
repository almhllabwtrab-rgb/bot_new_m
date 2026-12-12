# بوت Conquerors: Golden Age (Telegram + WebApp + ADB)

## ملاحظات مهمة قبل البدء
- **القوالب (templates):** الملفات التي يولّدها `generate_fallback_templates.py` مجرد صور بديلة تمنع الأخطاء، ولن تطابق واجهة اللعبة. لكي يعمل التنفيذ فعليًا يجب قصّ قوالب حقيقية من لقطات شاشة جهازك بالأداة `crop_templates.py` (الخطوة 6).
- **إحداثيات الـ presets تقديرية:** عدّلها بحسب واجهة لعبتك باستخدام `--preview` ثم `--custom`.
- **الجهاز:** البوت يتحكم بجهاز/محاكي عبر ADB. على السحابة لا يوجد جهاز، لذلك يجب أن يكون المحاكي/الهاتف متاحًا عبر الشبكة (`DEVICE_SERIAL=ip:port`).
- **حساب واحد لكل جهاز:** الجلسات تُنفَّذ واحدة تلو الأخرى على الجهاز نفسه، ولا يبدّل البوت حسابات اللعبة.
- قد تمنع شروط خدمة اللعبة (IGG) الأتمتة، واستخدامك على مسؤوليتك.
- اسم حزمة اللعبة الافتراضي: `com.igg.android.conquerors`.

## 1) تجهيز المشروع في VS Code
1. أنشئ مجلدًا باسم `conquerors-bot` وافتحه: **File → Open Folder**.
2. أنشئ الملفات بنفس الأسماء والمحتوى: `main.py`, `generate_fallback_templates.py`, `crop_templates.py`, `requirements.txt`, `Procfile`, `Dockerfile`, `.gitignore`, `.dockerignore`, `.env.example`, `.github/workflows/ci.yml`.
3. افتح الطرفية: **Terminal → New Terminal**.

## 2) تثبيت الحزم
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

## 3) تثبيت ADB
حمّل Android platform-tools وضع مساره في `ADB_PATH` إن لم يكن ضمن PATH. جرّب: `adb devices` (يجب أن يظهر جهازك بحالة `device`).

## 4) الإعداد (فقط التوكن والمعرّفات)
احصل على التوكن من @BotFather، ومعرّفك من الأمر `/id` في البوت (أو @userinfobot).

**الطريقة أ: متغيرات البيئة**
```bash
# Windows (PowerShell)
$env:TELEGRAM_TOKEN="123456:ABC"; $env:ADMIN_IDS="111111111"; $env:NOTIFY_CHAT_ID="111111111"; $env:ALLOWED_USER_IDS="111111111"

# Linux / macOS
export TELEGRAM_TOKEN="123456:ABC" ADMIN_IDS="111111111" NOTIFY_CHAT_ID="111111111" ALLOWED_USER_IDS="111111111"
```
**الطريقة ب: `config.json`** (يُنشأ تلقائيًا عند أول تشغيل). عدّل `telegram_token` و`notify_chat_id` و`allowed_user_ids` و`admin_ids`. متغيرات البيئة تتقدم على الملف.

> إذا تُركت `admin_ids` و`allowed_user_ids` فارغتين فلن يستطيع أحد استخدام البوت.

## 5) توليد القوالب البديلة والتحقق
```bash
python generate_fallback_templates.py
python main.py --check
```

## 6) قصّ القوالب الحقيقية
افتح اللعبة على الشاشة المطلوبة ثم:
```bash
python crop_templates.py --adb --preview          # يرسم المربعات على لقطة (templates/_preview.png)
python crop_templates.py --adb --only close_x     # قص قالب واحد
python crop_templates.py --image screen.png       # قص كل الـ presets من لقطة
python crop_templates.py --adb --custom my_btn 0.5 0.8 0.2 0.06   # قص مخصص: NAME CX CY BW BH
python crop_templates.py --list                   # عرض كل الأسماء
```
الإحداثيات من 0.0 إلى 1.0 (CX,CY مركز المربع، BW,BH عرضه وارتفاعه). كل قالب يُقص من الشاشة الصحيحة له (مثلًا `daily_quests_tab` من شاشة المهام). **مهام الأسطر** `quest_*` اقصّ كلًا منها من سطره في قائمة المهام اليومية بـ `--custom`.

## 7) التشغيل والاختبار
```bash
python main.py
```
- في تيليجرام: `/start` ثم `/newcode 30 123456789 اسم القلعة` (مشرف) ثم `/redeem الكود`.
- `/panel` للأزرار، `/run`, `/stop`, `/shot`, `/status`.
- اختبار اللوحة محليًا من المتصفح: فعّل `WEBAPP_DEV_MODE=1` وافتح `http://localhost:8080/?uid=معرّفك`.
- في تيليجرام تحتاج رابط **https** في `WEBAPP_URL` لظهور زر لوحة الإعدادات.
- الفحص الصحي: `http://localhost:8080/health`.

## 8) النشر 24/7
1. ارفع المشروع إلى GitHub (الملفان `config.json` و`hq_platform.db` مستثنيان في `.gitignore`).
2. استخدم منصة تدعم Docker (Railway / Render / Fly.io / VPS) واختر النشر عبر `Dockerfile`، أو `Procfile` إن كانت المنصة تثبّت ADB.
3. أضف متغيرات البيئة من `.env.example`. اجعل `WEBAPP_URL` رابط تطبيقك https. مسار الفحص الصحي: `/health`.
4. شغّل **نسخة واحدة فقط** (تشغيل نسختين يسبب خطأ 409 في تيليجرام).
5. قاعدة البيانات `hq_platform.db` ملف محلي: على السحابة أضف **Volume** دائم وإلا ستُمسح عند إعادة النشر.
6. ضبط `DEVICE_SERIAL=ip:port` لجهاز/محاكي يمكن الوصول إليه من السحابة، ورفع القوالب الحقيقية (`templates/` و`template_ref` في `config.json`) مع المشروع.

## تخصيص خطوات المهام
خطوات كل مهمة معرّفة في `DEFAULT_QUEST_FLOWS` داخل `main.py` ويمكن استبدالها من `config.json` تحت المفتاح `quest_flows` (أنواع الخطوات: `tap`, `scroll_find`, `tap_xy`, `wait`, `close`, `key`, `if`). خيارات أخرى: `map_rounds`, `map_attack_mode` (auto/x4/single), `collect_resources`, `building_positions`.
