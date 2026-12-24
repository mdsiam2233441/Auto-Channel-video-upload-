# Telegram Multi-Channel Video Upload Bot

Admin-only bot: send a video, tick channels, choose a thumbnail, upload. Posts have no "Forwarded from" label.
Publish only videos you own or have permission to republish.

## Architecture (all in Bot.py)
config → SQLite (settings, channels, thumbnails, jobs, job_targets = history) → menus →
one upload queue worker → admin-guarded handlers → restart recovery.

## Size limits (important)
| Case | Cloud Bot API | Local Bot API server |
|---|---|---|
| Post with no custom thumbnail (re-sent by file_id, no download) | works for large videos | works |
| Change the thumbnail (needs download + re-upload) | up to 20 MB | up to 2000 MB |

- With no custom thumbnail the video is not re-encoded or downloaded, so quality is unchanged.
- Above the limit, your picture is only sent as the video **cover**. The report says whether Telegram confirmed it.
- Telegram does not confirm that it used a thumbnail. Check the first post yourself.
- Videos sent as *File* are rejected. Send them as *Video*.
- **One-click batch:** forward any number of videos; 2 seconds after the last one a single panel appears.
  Tick channels (remembered for next time) and press **Upload All**. They post one by one in **serial number order** (read from the caption, then the file name;
  unnumbered videos go last). Forward one serial at a time. If one fails, later episodes wait for that channel.
  all selected channels at once. Use "One by One" for per-video channels, caption or thumbnail.

## 1. Create the bot
Open @BotFather → `/newbot` → choose a name and a username ending in `bot` → copy the token.
Get your numeric ID from @userinfobot (or message this bot with a wrong ADMIN_ID; it replies with your ID).

## 2. Add channels
1. Channel → Administrators → Add Admin → your bot → enable **Post Messages**. Private channels work too.
2. In the bot chat send `/admin`, press **➕ Add Channel**, then send `@username` or the `-100...` ID, or forward a post from that channel.
   The forward method is the easiest way to get a private channel's ID.
3. **📢 Channels** checks the permission of every channel.

## 3. Thumbnails
- Default: **🖼 Set Thumbnail** → send a JPEG (sending a normal photo is fine). **⚙️ Settings** turns it on or off.
- Custom: send a JPEG any time, or press 🖼 Thumbnail → Upload New on a job.
- Images are resized to max 320 px and under 200 KB automatically.

## 4. Run on Android (Termux, installed from F-Droid)
    pkg update && pkg install python python-pillow python-psutil nano
    termux-setup-storage
    mkdir ~/uploadbot && cd ~/uploadbot
    cp /sdcard/Download/Bot.py /sdcard/Download/requirements.txt .
    cp /sdcard/Download/.env.example .env     # or create .env with nano
    nano .env
    pip install python-telegram-bot==22.8
    termux-wake-lock
    python Bot.py
Python 3.11+ is required. Also turn off battery optimisation for Termux.
If the download saved `.env.example` under another name, just type the two lines into `nano .env`.

## 5. Deploy on hosting (Railway / Render / VPS)
- Upload Bot.py and requirements.txt to a **private** GitHub repo. Never commit `.env` or `data/`.
- Start command: `python Bot.py`. On Render use a *Background Worker*.
- Set BOT_TOKEN and ADMIN_ID as environment variables.
- Attach a persistent volume/disk and set DATA_DIR to it (e.g. `/data`), otherwise settings are lost on redeploy.
- Run only one instance per token.

## 6. Large files (optional Local Bot API server)
Run Telegram's `telegram-bot-api` server with `--local` (needs api_id and api_hash from my.telegram.org),
call `logOut` once on the cloud API, then set BOT_API_URL. The server and the bot must see the same
filesystem paths (same machine, or a shared volume mounted at the same path, including DATA_DIR).

## Status meanings
✅ Telegram confirmed · ❌ rejected (reason shown) · ❓ network timeout or restart: **check the channel**
and then pick the matching button, or you may post twice or skip one.

## Speed
Up to 25 sends per second across all channels; 1 per second per channel, or about 3 per second with
**⚙️ Settings → ⚡ Turbo** until Telegram answers "429, wait", after which that channel returns to 1 per second.
Turbo can make very large batches slower because of those waits. Fastest: No thumbnail.

## Admin Panel
Send `/admin` (or press Start). All features are buttons inside that message; there is no bottom keyboard.

## Live status
The progress message refreshes every 5 seconds: speed, time taken, estimated time left, CPU and RAM.
CPU/RAM are those of the machine running the bot (on hosting this may be the whole host, not your plan).
"N/A" means the system does not allow that reading. MB/s appears only when a file is really transferred
(thumbnail mode) and is measured after each transfer finishes.

## Refresh and RAM
🔄 Refresh updates the numbers at once and, with Turbo ON, lets slowed channels speed up again.
It cannot skip a wait Telegram has ordered. RAM shows the bot's own memory out of RAM_TOTAL_GB (default 3).
