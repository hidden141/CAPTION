# Caption Bot (multi-channel, button control)

Ek bot, kai channels. Har channel ki apni alag settings aur apna alag kaam.
Sab kuch inline buttons se control hota hai: /start dabao aur panel khul jayega.

## Render par deploy
1. Saari files GitHub repo (private) me daalo.
2. Render -> New + -> Web Service -> repo select.
3. Build: `pip install -r requirements.txt` | Start: `python bot.py`
4. Env: API_ID, API_HASH, BOT_TOKEN, ADMINS, MONGO_URI (zaroori, warna restart par settings ud jati hain), optional MAX_PARALLEL, BOT_TZ
5. Bot ko har channel me Admin banao (Post + Edit messages of others).
6. Bot ko private me /start karo.

## Kaise use karein
1. **➕ Add channel** dabao (ya channel ka koi post bot ko forward karo).
2. Channel chuno -> uski settings buttons se badlo.
3. **▶️ Run on old posts** se purane posts par lagao, ya **Auto new posts** ON rakho.
4. Home par **▶️ Run all active** = saare ON channels par ek saath, har channel apni settings ke hisaab se.

## Har channel ki settings (sab ON/OFF)
| Page | Features |
|---|---|
| Channel | ON/OFF, Auto new posts |
| 🧹 Clean | Saved texts hatao (text / poori line mode), Remove links, Remove @usernames |
| 🎨 Format & Link | Bold, Italic, Underline, Strikethrough, Quote, Monospace, Spoiler, Create link, Date, Clear formatting, Preview |
| 📝 Header / Footer | Caption ke upar / neeche text (Telegram formatting ke saath) |
| ⚙️ More | Backup ON/OFF, settings saare channels par copy, channel hatao |
| ♻️ Restore | Hataye hue original captions wapas |

Notes:
- Monospace ke saath Telegram koi aur formatting allow nahi karta, isliye Monospace ON karte hi baaki format OFF ho jate hain.
- Formatting poore caption par lagti hai. Header/Footer/Link/Date par nahi, unka apna format rehta hai.
- Date post ki date se banti hai (BOT_TZ timezone me), isliye dobara scan par duplicate nahi hoti.
- Dobara scan karne par header/footer/link/date duplicate nahi lagte.
- Telegram ka naya "Date" entity (reader ke locale me dikhne wali date) is Pyrogram version me nahi hai, isliye Date plain text line ki tarah lagti hai.

## Commands (optional)
/start, /menu - panel | /status | /stop - saari jobs roko | /cancel - input cancel
/clean [channel_id] [start_id] [end_id] - range ke saath clean (buttons me range nahi)
/restore [channel_id] [start_id] [end_id]
/addchannel [id/@username]

## Purane version se upgrade
Purani global texts/mode/autoclean/backup settings pehli baar start par apne aap har channel me copy ho jati hain.

## Limits
- Ek saath bahut saare posts: naye posts turant, parallel edit hote hain (WORKERS=64). Telegram khud edit speed limit karta hai, to 100 posts me kuch second lag sakte hain; bot FloodWait par khud ruk kar retry karta hai.
- Caption 1024 chars se lamba ho jaye (header/footer ke baad) to Telegram edit reject karta hai, wo post skip hota hai.
- Bot sirf unhi posts ko edit kar sakta hai jo uske channel me hain aur jinpar bot admin hai.
