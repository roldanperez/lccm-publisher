# LCCM Publisher — Life in Christ San Pablo

![LCCM Publisher](share/01-cover.png)

**What this is, in one sentence:** a helper app for our church media team that takes our Facebook livestreams and preachings and publishes them to **YouTube** and **Spotify** automatically — so nobody misses a message.

It runs quietly on the church media computer. No terminal windows, no complicated steps.

**Follow Life in Christ San Pablo:**
📘 Facebook — <https://www.facebook.com/LifeInChristSanPablo> ·
📺 YouTube — <https://www.youtube.com/@lifeinchristsanpablo> ·
🎧 Spotify — <https://open.spotify.com/show/2kLjfd8FW6i3qin2Fcq3ot>

---

## What it does for us

1. **YouTube Premieres at 7:00 PM** — full Sunday services premiere on YouTube, one preaching every evening.
2. **Spotify podcast episodes** — trimmed preaching videos are published to our Spotify show, with the speaker's name in the title.
3. **Automatic fetching** — every 12 hours the app checks our Facebook page for new videos on its own. The team only reviews, trims, and presses publish.

## What it looks like

**Fetch videos from Facebook** — new videos appear here automatically every 12 hours.

![Fetch videos from Facebook](share/02-fetch.png)

**Review & Trim** — set the IN/OUT points on the waveform; Trim transcribes the audio and suggests the title and description.

![Review and Trim](share/05-review-trim.png)

**Podcast episodes on Spotify** — each episode shows its own status; “Published” means it is live on Spotify.

![Podcast page](share/03-podcast.png)

**YouTube premiere lineup** — one premiere per evening at 7:00 PM.

![YouTube premieres](share/04-youtube.png)

---

## The team's daily routine

1. **Open the app** (see “Install the app window” below — no browser tab needed).
2. **Fetch page:** new Facebook videos appear automatically, newest first. Click **Download** on each one you need.
3. **Post to YouTube** on a downloaded video → it premieres at the next free 7:00 PM slot. (One premiere per day — the app keeps the queue.)
4. **Proceed to review** on the preaching you want as a podcast:
   - Set the **IN** and **OUT** points (drag on the waveform, or press **I** / **O**).
   - Click **1 · Trim** — this renders the clip, transcribes the audio, and suggests a title + description.
   - Click a suggested title you like (or edit it yourself).
   - Click **2 · Export episode**.
5. **Podcast page:** change the title once more if you like (**Edit title**), then click that episode's **Upload to Spotify**.

That's it. The top of the app always shows handy pills: tools status, podcast feed, **Jobs** (anything running right now), **Storage** (how much disk space the app uses), and the **next premiere**.

## Install the app window (PWA)

So you don't have to open a browser tab every time:

1. Open the app once in **Microsoft Edge or Chrome** (the desktop shortcut does this).
2. Click the gold **⬇ Install app** button in the left sidebar — or the install icon in the browser's address bar.
3. LCCM Publisher now opens in its own window from the Start menu / desktop, like any normal app.

> Note: installing the app only creates the window. The app itself still runs on this media PC — keep the PC on (and the app running) for automatic fetching and uploads.

## Automatic cleanup (storage)

Videos are big files, so the app tidies up after itself:

- When you remove a video on the Fetch page, its file is deleted **2 days later**.
- When a podcast episode is published on Spotify, its local file is deleted **3 days later** (the episode stays live on Spotify).
- Changed your mind? **Settings → Storage management** lists everything scheduled, with a cancel/postpone button, plus a ready reckoner of disk usage.

## Running the app (media PC)

Just use the **LCCM Publisher** desktop shortcut. It starts silently — no black terminal window.

For the curious: the app is a small local web app (Python) running at `http://127.0.0.1:8766/` on this PC, plus the podcast feed at `http://127.0.0.1:8765/podcast.xml`. Everything — downloads, trimmed episodes, transcripts — lives in the project's `data\` folder.

## Good to know

- **Logins stay on this PC.** Facebook, YouTube, and Spotify sign-ins live in the signed-in browser profiles used by our scheduler tools. They are never uploaded anywhere.
- **Only our own church videos** should be downloaded and republished, following Facebook's rules.
- **The podcast is hosted by Spotify itself**, so trimmed MP4 video episodes are uploaded directly to Spotify for Creators — no separate audio file needed. The app also keeps a local podcast feed (archive) on the Podcast page under “Advanced”.
- **First transcription** downloads a Whisper model once (~75–490 MB depending on the model chosen in Settings), then works offline.
- **Keeping transcripts:** every trimmed preaching gets a text transcript saved next to it — useful for titles, subtitles, and searching past messages.

## If something goes wrong

| What you see | What to do |
|---|---|
| App doesn't open | Another copy may already be running. Check that only one is open; if stuck, restart the PC and try the shortcut again. |
| “Jobs • failed” pill turns red | Open the activity log (bottom of any page) — the last lines explain what failed. Usually: sign-in expired, or no internet. |
| Fetch shows no new videos | Automatic fetch runs every 12 hours. You can also press **Scan page for videos** anytime. Still nothing? A team admin may need to sign in to Facebook again in the scheduler browser. |
| Upload to Spotify says “not signed in” / hangs | Ask a media admin to sign in to Spotify for Creators in the shared scheduler browser profile, then click **Retry upload** on the episode. |
| Storage pill looks full | Settings → Storage management shows what's scheduled for deletion and lets you cancel/postpone. Old downloads can be removed from the Fetch page (files delete automatically 2 days later). |
| A premiere didn't go out | Check the **YouTube** page — failed entries have a **Retry** button. |

---

## For developers / maintainers

Source-run app (no installer currently): `run_app.bat` / desktop shortcut launches silently via `pythonw`. The Python backend (`dcc_app/webapp.py`, stdlib HTTP server on 127.0.0.1:8766; podcast RSS server on 8765) serves the static front-end (`dcc_app/web/static/` — installable PWA with manifest/service worker), runs background jobs (scan via yt-dlp + LifeStream Playwright profiles from the AI video scheduler project, downloads, trim/transcribe via FFmpeg + faster-whisper behind an automatic 12-hour scan scheduler, YouTube Studio Premiere automation, Spotify for Creators episode upload), stores data in SQLite (`data/app.db`), and manages storage via `dcc_app/storage_service.py` (2-day video file purge, 3-day published-episode purge, usage summary). Tests: `python tests/run_backend_tests.py` and `python tests/run_web_tests.py` (note: they exercise the real local data folder — run with care). Facebook share assets (cover, screenshots, captions): `share/`.
