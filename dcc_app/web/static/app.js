"use strict";
const $ = (id) => document.getElementById(id);

let settings = {};
let currentVideo = null;
let activeDownloadJob = null;
let ytQueue = [];
let lastLibraryVideos = [];
let lastVideos = [];
let claudeApplied = false;
const tl = { duration: 0, inPt: 0, outPt: 0, pos: 0, peaks: [] };

/* ------------------------------------------------------------ utilities */
function log(msg) {
  const panel = $("log-panel");
  const div = document.createElement("div");
  div.textContent = msg;
  panel.appendChild(div);
  while (panel.children.length > 400) panel.removeChild(panel.firstChild);
  panel.scrollTop = panel.scrollHeight;
}
function toast(msg, type = "info") {
  let wrap = document.getElementById("toasts");
  if (!wrap) { wrap = document.createElement("div"); wrap.id = "toasts"; wrap.className = "toasts"; document.body.appendChild(wrap); }
  const t = document.createElement("div");
  t.className = "toast toast-" + type;
  t.textContent = String(msg);
  wrap.appendChild(t);
  setTimeout(() => { t.classList.add("toast-out"); setTimeout(() => t.remove(), 350); }, 5200);
}
// Route any remaining legacy alert() calls through the toast UI (no native popups)
window.alert = (m) => toast(String(m), "info");

async function updateStatusBar() {
  try {
    const st = await api("/api/status");
    const t = st.tools || {};
    const toolsOk = t.ffmpeg && t.ffprobe && t.yt_dlp;
    const chipT = $("chip-tools");
    if (chipT) {
      chipT.textContent = toolsOk ? "✓ Tools ready" : "⚠ Tools missing — check sidebar";
      chipT.classList.toggle("chip-warn", !toolsOk);
    }
    const chipF = $("chip-feed");
    if (chipF) chipF.textContent = st.podcast && st.podcast.server_running ? "● Podcast feed on (8765)" : "○ Podcast feed off";
    const chipJ = $("chip-jobs");
    if (chipJ && st.jobs) {
      const j = st.jobs;
      if (j.running > 0) {
        chipJ.textContent = `⚙ Jobs • ${j.running} running`;
        chipJ.classList.remove("chip-warn");
        chipJ.title = (j.messages || []).join("\n") || "Background job running — click to view activity log";
      } else if (j.failed_24h > 0) {
        chipJ.textContent = `⚠ Jobs • ${j.failed_24h} failed (24h)`;
        chipJ.classList.add("chip-warn");
        chipJ.title = "A recent background job failed — click to view the activity log";
      } else {
        chipJ.textContent = "Jobs • idle";
        chipJ.classList.remove("chip-warn");
        chipJ.title = "No background jobs running";
      }
    }
    try { await refreshStorage(); } catch (_) {}
    try {
      const nx = await api("/api/premieres/next");
      const chipP = $("chip-premiere");
      if (chipP) {
        const d = nx.next_premiere_at ? new Date(nx.next_premiere_at) : null;
        chipP.textContent = d && !isNaN(d)
          ? "Next premiere " + d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })
          : "No premieres scheduled";
      }
    } catch (_) {}
  } catch (_) {}
}
if ($("chip-premiere")) $("chip-premiere").addEventListener("click", () => showPage("youtube"));
if ($("chip-jobs")) $("chip-jobs").addEventListener("click", () => {
  const lp = $("log-panel");
  if (lp) lp.scrollIntoView({ behavior: "smooth", block: "center" });
});
if ($("chip-storage")) $("chip-storage").addEventListener("click", () => { showPage("settings"); refreshStorage(); });

/* PWA install: show the sidebar button only when the browser offers to
   install LCCM Publisher as a standalone app (no tab needed afterwards). */
let deferredInstallPrompt = null;
const isStandaloneApp = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  deferredInstallPrompt = e;
  const b = $("install-app-btn");
  if (b && !isStandaloneApp) b.hidden = false;
});
window.addEventListener("appinstalled", () => {
  deferredInstallPrompt = null;
  const b = $("install-app-btn");
  if (b) b.hidden = true;
  log("LCCM Publisher installed as an app ✓ — open it from the Start menu or desktop shortcut, no browser tab needed.");
  toast("Installed ✓ — launch LCCM Publisher from your apps, no tab needed.", "success");
});
if ($("install-app-btn")) $("install-app-btn").addEventListener("click", async () => {
  if (isStandaloneApp) return;
  if (!deferredInstallPrompt) {
    alert("To install: in Edge/Chrome click the install icon in the address bar, or open the browser menu (⋯) → Apps → “Install LCCM Publisher”. The app then opens in its own window — keep this app server running on this PC.");
    return;
  }
  deferredInstallPrompt.prompt();
  await deferredInstallPrompt.userChoice.catch(() => null);
  deferredInstallPrompt = null;
  $("install-app-btn").hidden = true;
});
document.querySelectorAll(".preset-btn").forEach((b) => b.addEventListener("click", () => {
  $("llm-base").value = b.dataset.base;
  $("llm-model").value = b.dataset.model;
  $("llm-enabled").checked = true;
  toast("Preset applied: " + b.textContent + " — click “Save show settings” to keep it.", "success");
}));
document.querySelectorAll("[data-goto]").forEach((b) => b.addEventListener("click", () => showPage(b.dataset.goto)));

function renderStorage(s) {
  const chipS = $("chip-storage");
  if (chipS) {
    const pend = (s.pending || []).length;
    chipS.textContent = `Storage • ${fmtSize(s.total_bytes || 0)}`;
    chipS.title = `App data ${fmtSize(s.total_bytes || 0)} • ${fmtSize(s.free_bytes || 0)} free on this drive`
      + (pend ? ` • ${pend} file(s) scheduled for deletion` : "") + " — click for details";
    chipS.classList.toggle("chip-warn", (s.free_bytes || 0) > 0 && s.free_bytes < 1e9);
  }
  const sumEl = $("storage-summary");
  if (sumEl) {
    const a = s.areas || {};
    const part = (key, label) => a[key] ? `${label} ${fmtSize(a[key])}` : null;
    const parts = [
      part("downloads", "Downloads:"), part("podcast_feed", "Podcast episodes/feed:"),
      part("exports", "Exports:"), part("cache", "Cache:"), part("thumbnails", "Thumbnails:"),
      part("models", "Whisper models:"), part("spotify_shots", "Spotify shots:"),
      part("youtube_shots", "YouTube shots:"), part("(root files)", "DB/settings:"),
    ].filter(Boolean);
    sumEl.innerHTML = `<b>Total ${fmtSize(s.total_bytes || 0)}</b> · Free on drive <b>${fmtSize(s.free_bytes || 0)}</b><br>` + parts.join(" · ");
  }
  const pendEl = $("storage-pending");
  if (pendEl) {
    pendEl.innerHTML = "";
    if (!(s.pending || []).length) {
      pendEl.innerHTML = '<p class="hint" style="margin:0">No scheduled file deletions.</p>';
    }
    (s.pending || []).forEach((p) => {
      const row = document.createElement("div");
      row.className = "row";
      row.style.marginBottom = "6px";
      const isEp = p.kind === "episode_media";
      const when = p.due_at ? new Date(p.due_at) : null;
      const whenTxt = when && !isNaN(when) ? when.toLocaleString() : (p.due_at || "");
      const lab = document.createElement("span");
      lab.textContent = `${isEp ? "Published episode file" : "Downloaded video file"}: ${p.label || p.name} (${fmtSize(p.size_bytes || 0)}) — delete ${whenTxt}`;
      const btn = document.createElement("button");
      btn.textContent = isEp ? "Postpone 3 days" : "Cancel deletion";
      btn.title = isEp ? "Keep the local copy 3 more days (it stays Published on Spotify either way)."
                       : "Keep the file (it stays out of the Fetch list; the file remains in the downloads folder).";
      btn.addEventListener("click", async () => {
        const r = await api(`/api/storage/pending/${p.id}/cancel`, { method: "POST", body: {} })
          .catch((e) => { alert(e.message); return null; });
        if (r) { renderStorage(r.storage); log(r.action === "postponed" ? "Episode file deletion postponed." : "File deletion cancelled."); }
      });
      row.append(lab, btn);
      pendEl.appendChild(row);
    });
  }
}
async function refreshStorage() {
  const s = await api("/api/storage").catch(() => null);
  if (s) renderStorage(s);
  return s;
}
if ($("storage-purge-btn")) $("storage-purge-btn").addEventListener("click", async () => {
  const r = await api("/api/storage/purge", { method: "POST", body: {} }).catch((e) => { alert(e.message); return null; });
  if (r) {
    renderStorage(r.storage);
    log(`Storage sweep: ${(r.result.purged || []).length} due file(s) deleted.`);
    await refreshEpisodes();
  }
});

function showFetchError(msg) {
  const box = $("fetch-error");
  if (!box) return;
  $("fetch-error-text").textContent = msg;
  box.hidden = false;
}
function hideFetchError() {
  const box = $("fetch-error");
  if (box) box.hidden = true;
}
if ($("fetch-error-close")) $("fetch-error-close").addEventListener("click", hideFetchError);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: { "Content-Type": "application/json" },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}
function fmtTime(sec) {
  sec = Math.max(0, sec || 0);
  const ms = Math.round(sec * 1000);
  const p = (n, l = 2) => String(n).padStart(l, "0");
  return `${p(Math.floor(ms / 3600000))}:${p(Math.floor(ms / 60000) % 60)}:${p(Math.floor(ms / 1000) % 60)}.${p(ms % 1000, 3)}`;
}
function fmtDur(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(s)}` : `${m}:${p(s)}`;
}
function fmtSize(bytes) {
  if (!bytes) return "—";
  const mb = bytes / 1048576;
  return mb >= 1024 ? (mb / 1024).toFixed(2) + " GB" : mb.toFixed(1) + " MB";
}
function parseTime(text) {
  const parts = String(text || "").trim().split(":").map(Number);
  if (parts.some((n) => Number.isNaN(n))) throw new Error(`Cannot parse time “${text}” (use HH:MM:SS)`);
  if (parts.length === 1) return parts[0];
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  throw new Error(`Cannot parse time “${text}” (use HH:MM:SS)`);
}
async function copyText(text, what) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
  }
  log(`${what} copied to clipboard.`);
}
function pollJob(jobId, progressEl) {
  return new Promise((resolve, reject) => {
    let lastMsg = "";
    let consecutiveFailures = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api(`/api/jobs/${jobId}`);
        consecutiveFailures = 0;
        if (progressEl) {
          progressEl.value = job.progress;
          const lab = document.getElementById(progressEl.id + "-label");
          if (lab) lab.textContent = job.progress + "%";
        }
        if (job.message && job.message !== lastMsg) { lastMsg = job.message; log(job.message); }
        if (job.status === "done") { clearInterval(timer); resolve(job.result); }
        else if (job.status === "failed") { clearInterval(timer); reject(new Error(job.error || "Job failed")); }
      } catch (e) {
        // Transient disconnect (e.g. server restarting): the job keeps
        // running server-side — keep polling instead of failing the UI.
        consecutiveFailures += 1;
        if (consecutiveFailures >= 45) { clearInterval(timer); reject(e); }
      }
    }, 700);
  });
}

function showTitles(titles, containerId, onPick) {
  const panel = $(containerId);
  panel.innerHTML = "";
  if (!titles || !titles.length) { panel.innerHTML = '<span class="hint">No title suggestions produced.</span>'; return; }
  titles.forEach((t) => {
    const b = document.createElement("button");
    b.textContent = t;
    b.addEventListener("click", () => onPick(t));
    panel.appendChild(b);
  });
  const wrap = $("titles-panel");
  if (wrap && containerId === "titles-list") wrap.hidden = false;
}
async function persistWhisperSettings() {
  const updates = { whisper_model: $("whisper-model-select").value, transcribe_on_export: $("transcribe-check").checked };
  try { settings = await api("/api/settings", { method: "POST", body: updates }); } catch (_) {}
}

["title-edit", "desc-edit"].forEach((id) => {
  const el = $(id);
  if (el) el.addEventListener("input", () => { claudeApplied = false; });
});

/* ------------------------------------------------------------ navigation */
function showPage(name) {
  document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${name}`));
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.page === name));
  if (name === "podcast") { refreshPodcastStatus(); refreshEpisodes(); }
  if (name === "youtube") refreshYouTubeQueue();
  if (name === "review") requestAnimationFrame(drawTimeline);
}
document.querySelectorAll(".nav-btn").forEach((b) => b.addEventListener("click", () => showPage(b.dataset.page)));

/* ------------------------------------------------------------ fetch page */
async function saveCookieSettingsFromFetchPage() {
  settings.page_url = $("page-url").value.trim();
  settings.cookie_source = $("cookie-source").value;
  settings.cookies_file = $("cookies-file").value.trim();
  settings.cookie_profile = $("cookie-profile").value.trim();
  settings.scan_days = Number(($("scan-days") || {}).value || 7);
  settings.auto_fetch_enabled = ($("auto-fetch-check") || {}).checked !== false;
  await api("/api/settings", { method: "POST", body: {
    page_url: settings.page_url, cookie_source: settings.cookie_source,
    cookie_profile: settings.cookie_profile, cookies_file: settings.cookies_file,
    scan_days: settings.scan_days, auto_fetch_enabled: settings.auto_fetch_enabled } });
}
$("church-profile-btn").addEventListener("click", async () => {
  $("cookie-source").value = "chrome";
  $("cookie-profile").value = "Profile 4";
  await saveCookieSettingsFromFetchPage();
  log("Cookie source set to Chrome profile “Profile 4” (Life in Christ). If Chrome shows a DPAPI decrypt error, export cookies.txt from that profile instead (see README).");
});
function renderVideos(videos) {
  lastVideos = videos || [];
  lastLibraryVideos = lastVideos;
  const grid = $("library-grid");
  if (!grid) return;
  const q = (($("library-filter") || {}).value || "").trim().toLowerCase();
  const list = (videos || []).filter(v => !q || (v.title || "").toLowerCase().includes(q));
  grid.innerHTML = "";
  const empty = $("library-empty");
  if (empty) {
    empty.hidden = list.length > 0;
    empty.textContent = (videos || []).length
      ? "No videos match your filter."
      : "No videos yet — scan above or paste a link, then Download.";
  }
  for (const v of list) {
    const downloaded = !!v.local_path;
    const card = document.createElement("div"); card.className = "video-card";
    const img = document.createElement("img");
    img.className = "thumb"; img.loading = "lazy"; img.alt = "";
    const thumbSrc = downloaded ? `/api/videos/${v.id}/thumbnail` : (v.thumbnail_url || "");
    if (thumbSrc) {
      img.src = thumbSrc;
      img.addEventListener("error", () => { img.style.display = "none"; });
    } else {
      img.style.display = "none";
    }
    const body = document.createElement("div"); body.className = "vc-body";
    const topRow = document.createElement("div"); topRow.className = "vc-top";
    if (downloaded) {
      const b = document.createElement("span");
      b.className = "status-pill st-scheduled"; b.textContent = "Downloaded";
      topRow.appendChild(b);
    } else {
      const lab = document.createElement("label"); lab.className = "check";
      const chk = document.createElement("input");
      chk.type = "checkbox"; chk.value = v.id; chk.className = "found-check";
      const txt = document.createElement("span"); txt.textContent = "Download";
      lab.append(chk, txt);
      topRow.appendChild(lab);
    }
    const title = document.createElement("div"); title.className = "vc-title"; title.textContent = v.title || "(untitled)";
    const meta = document.createElement("div"); meta.className = "vc-meta";
    meta.textContent = downloaded
      ? `${fmtDur(v.duration_seconds)} · ${fmtSize(v.file_size)} · ${v.status || ""}`
      : `${fmtDur(v.duration_seconds)}${v.upload_date ? " · " + v.upload_date : ""}`;
    const actions = document.createElement("div"); actions.className = "vc-actions";
    if (!downloaded) {
      const dlBtn = document.createElement("button");
      dlBtn.textContent = "Download"; dlBtn.className = "primary";
      dlBtn.addEventListener("click", () => downloadSingle(v, dlBtn));
      const rmBtn = document.createElement("button");
      rmBtn.textContent = "Remove";
      rmBtn.addEventListener("click", async () => {
        await api(`/api/videos/${v.id}`, { method: "DELETE" });
        refreshLists(); log("Removed from list.");
      });
      actions.append(dlBtn, rmBtn);
    } else {
      const ytBtn = document.createElement("button");
      ytBtn.className = "primary";
      const mine = ytQueue.filter(s => Number(s.video_id) === Number(v.id));
      const slot = mine.filter(s => ["uploading", "scheduled", "published"].includes(s.status))
        .sort((a, b) => String(b.premiere_at).localeCompare(String(a.premiere_at)))[0];
      const lastSlot = [...mine].sort((a, b) => String(b.premiere_at).localeCompare(String(a.premiere_at)))[0];
      if (slot) {
        ytBtn.disabled = true;
        if (slot.status === "uploading") ytBtn.textContent = "Uploading…";
        else if (slot.status === "published") ytBtn.textContent = "On YouTube";
        else {
          const d = new Date(slot.premiere_at);
          ytBtn.textContent = "Premiere " + (isNaN(d) ? "" : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }));
        }
        ytBtn.title = "Already queued/scheduled" + (slot.premiere_at ? ": " + slot.premiere_at : "");
      } else if (lastSlot) {
        ytBtn.textContent = "Retry to YouTube";
        ytBtn.title = `Last attempt ${lastSlot.premiere_at || ""} ended as ${lastSlot.status || ""} — click to retry`;
      } else {
        ytBtn.textContent = "Post to YouTube";
      }
      ytBtn.addEventListener("click", () => postToYouTube(v, ytBtn));
      const btn = document.createElement("button");
      btn.textContent = "Proceed to review"; btn.className = "primary";
      btn.addEventListener("click", () => openReview(v.id));
      const del = document.createElement("button");
      del.textContent = "Remove";
      del.title = "Remove from the library; the downloaded file is deleted in 2 days (cancel anytime in Settings → Storage)";
      del.addEventListener("click", async () => {
        if (!confirm(`Remove “${v.title}” from the library list? Its downloaded file will be deleted in 2 days (cancel in Settings → Storage).`)) return;
        const r = await api(`/api/videos/${v.id}`, { method: "DELETE" });
        refreshLists(); refreshStorage();
        log(r.file_deletion_scheduled ? "Removed from library; file scheduled for deletion in 2 days." : "Removed from library list.");
      });
      const delFile = document.createElement("button");
      delFile.textContent = "Delete file in 2 days"; delFile.className = "danger";
      delFile.title = "Remove from the library and delete the downloaded file in 2 days (cancel in Settings → Storage)";
      delFile.addEventListener("click", async () => {
        if (!confirm(`Remove “${v.title}” and delete its downloaded file in 2 days? (Scheduled — cancel anytime in Settings → Storage.)`)) return;
        const r = await api(`/api/videos/${v.id}?file=1`, { method: "DELETE" });
        refreshLists(); refreshStorage();
        log(r.file_deletion_scheduled ? "File scheduled for deletion in 2 days." : "Video removed from library.");
      });
      actions.append(ytBtn, btn, del, delFile);
    }
    body.append(topRow, title, meta, actions);
    card.append(img, body);
    grid.appendChild(card);
  }
}
async function downloadSingle(v, btnEl) {
  hideFetchError();
  if (btnEl) btnEl.disabled = true;
  try {
    const { job_id } = await api("/api/downloads", { method: "POST", body: { video_ids: [v.id] } });
    activeDownloadJob = job_id;
    const cancelBtn = $("cancel-download-btn"); if (cancelBtn) cancelBtn.disabled = false;
    await pollJob(job_id, $("fetch-progress"));
    log(`Downloaded: ${v.title}`);
    await refreshLists();
  } catch (e) {
    log("Download failed: " + e.message); showFetchError(e.message);
    if (btnEl) btnEl.disabled = false;
  } finally {
    const cancelBtn = $("cancel-download-btn"); if (cancelBtn) cancelBtn.disabled = true;
    activeDownloadJob = null;
  }
}
if ($("library-filter")) $("library-filter").addEventListener("input", () => renderVideos(lastVideos));

function next7pmText() {
  const now = new Date();
  const c = new Date(now); c.setHours(19, 0, 0, 0);
  if (c.getTime() < now.getTime() + 3600 * 1000) c.setDate(c.getDate() + 1);
  return c.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}
async function postToYouTube(v, btnEl) {
  let when = next7pmText();
  try {
    const nx = await api("/api/premieres/next");
    if (nx.next_premiere_at) {
      const d = new Date(nx.next_premiere_at);
      when = d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    }
  } catch (_) {}
  if (!confirm(`Post this exact video to YouTube as a Premiere on ${when}?\n(one premiere per day at 7:00 PM)\n\n${v.title}`)) return;
  hideFetchError();
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Uploading…"; }
  let ok = false;
  try {
    const { job_id } = await api(`/api/videos/${v.id}/youtube`, { method: "POST", body: { publish: true } });
    const result = await pollJob(job_id, $("fetch-progress"));
    ok = true;
    log("YouTube Premiere scheduled: " + (result.url || ""));
    if (result.url) window.open(result.url, "_blank");
    else alert("YouTube upload done.");
  } catch (e) {
    log("YouTube upload failed: " + e.message);
    showFetchError(e.message);
  } finally {
    await refreshLists().catch(() => {});
    await refreshYouTubeQueue().catch(() => {});
    if (btnEl && !ok) btnEl.disabled = false;  // success: stays disabled via queue state
  }
}
async function refreshLists() {
  const [all, queueData] = await Promise.all([
    api("/api/videos"),
    api("/api/youtube/queue").catch(() => ({ queue: [] }))]);
  ytQueue = queueData.queue || [];
  renderVideos(all);
}
$("scan-btn").addEventListener("click", async () => {
  $("scan-btn").disabled = true;
  hideFetchError();
  try {
    await saveCookieSettingsFromFetchPage();
    const { job_id } = await api("/api/scan", { method: "POST", body: {
      page_url: $("page-url").value.trim(), limit: Number($("scan-limit").value || 30),
      days: Number(($("scan-days") || {}).value || 7) } });
    const result = await pollJob(job_id, $("fetch-progress"));
    log(`Scan complete: ${result.count} video(s) listed.`);
    await refreshLists();
    if (!result.count) showFetchError("The scan returned no videos. Try pasting a single video/live link below.");
  } catch (e) { log("Scan failed: " + e.message); showFetchError(e.message); }
  finally { $("scan-btn").disabled = false; }
});
$("fetch-info-btn").addEventListener("click", async () => {
  const url = $("single-url").value.trim();
  if (!url) { showFetchError("Paste a Facebook video or live link first."); return; }
  $("fetch-info-btn").disabled = true;
  hideFetchError();
  try {
    await saveCookieSettingsFromFetchPage();
    const { job_id } = await api("/api/videos/info", { method: "POST", body: { url } });
    const video = await pollJob(job_id, $("fetch-progress"));
    log(`Added: ${video.title} (${fmtDur(video.duration_seconds)})`);
    await refreshLists();
  } catch (e) { log("Could not read that video: " + e.message); showFetchError(e.message); }
  finally { $("fetch-info-btn").disabled = false; }
});
$("clear-found-btn").addEventListener("click", async () => {
  hideFetchError();
  try {
    const r = await api("/api/videos/clear-discovered", { method: "POST", body: {} });
    log(`Cleared ${r.cleared} not-downloaded video(s) from the found list (library untouched).`);
    await refreshLists();
  } catch (e) { showFetchError(e.message); }
});
$("download-btn").addEventListener("click", async () => {
  const ids = [...document.querySelectorAll(".found-check:checked")].map((c) => Number(c.value));
  if (!ids.length) { showFetchError("Tick at least one video in the “Videos found” list first."); return; }
  $("download-btn").disabled = true; $("cancel-download-btn").disabled = false;
  hideFetchError();
  try {
    const { job_id } = await api("/api/downloads", { method: "POST", body: { video_ids: ids } });
    activeDownloadJob = job_id;
    const result = await pollJob(job_id, $("fetch-progress"));
    log(`Downloaded ${result.count} video(s).`);
    await refreshLists();
  } catch (e) { log("Download problem: " + e.message); showFetchError(e.message); await refreshLists(); }
  finally {
    $("download-btn").disabled = false; $("cancel-download-btn").disabled = true; activeDownloadJob = null;
  }
});
$("cancel-download-btn").addEventListener("click", async () => {
  if (activeDownloadJob) { await api(`/api/jobs/${activeDownloadJob}/cancel`, { method: "POST", body: {} }); log("Cancel requested…"); }
});
$("open-downloads-btn").addEventListener("click", () => api("/api/open-folder", { method: "POST", body: { target: "downloads" } }).catch((e) => showFetchError(e.message)));

/* ------------------------------------------------------------ review page */
const player = $("player");
const canvas = $("timeline");
const ctx = canvas.getContext("2d");

/* Trim is a separate step before Export: changing IN/OUT or trim mode
   invalidates the rendered trim, so Export can't use a stale file. */
let lastTrim = null;
function invalidateTrim() {
  lastTrim = null;
  if ($("export-btn")) $("export-btn").disabled = true;
  if ($("trim-state")) $("trim-state").textContent = "Not trimmed yet — set IN/OUT, then click Trim.";
}
function syncTrimInputs() {
  $("in-edit").value = fmtTime(tl.inPt);
  $("out-edit").value = fmtTime(tl.outPt);
  $("trimmed-label").innerHTML = `<b>Selected: ${fmtDur(tl.outPt - tl.inPt)}</b>`;
}
function clampTrim(a, b) {
  if (tl.duration > 0) { a = Math.max(0, Math.min(a, tl.duration)); b = Math.max(0, Math.min(b, tl.duration)); }
  if (b - a < 0.5) { if (b >= tl.duration) a = Math.max(0, b - 0.5); else b = a + 0.5; }
  return [a, b];
}
function setTrim(a, b) { [tl.inPt, tl.outPt] = clampTrim(a, b); invalidateTrim(); syncTrimInputs(); drawTimeline(); }
document.querySelectorAll('input[name="trim-mode"]').forEach((r) => r.addEventListener("change", invalidateTrim));

function plotRect() {
  const w = canvas.clientWidth || 900, h = canvas.clientHeight || 118;
  return { x: 28, y: 18, w: w - 56, h: h - 44 };
}
function timeToX(t) { const r = plotRect(); return tl.duration > 0 ? r.x + (t / tl.duration) * r.w : r.x; }
function xToTime(px) {
  const r = plotRect();
  return tl.duration > 0 ? Math.max(0, Math.min(tl.duration, ((px - r.x) / r.w) * tl.duration)) : 0;
}
function niceStep(dur) {
  for (const s of [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]) if (dur / s <= 10) return s;
  return 3600;
}
function drawTimeline() {
  const dpr = window.devicePixelRatio || 1;
  const cw = canvas.clientWidth, ch = canvas.clientHeight;
  if (!cw) return;
  if (canvas.width !== Math.round(cw * dpr) || canvas.height !== Math.round(ch * dpr)) {
    canvas.width = Math.round(cw * dpr); canvas.height = Math.round(ch * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cw, ch);
  const r = plotRect(), mid = r.y + r.h / 2;
  ctx.fillStyle = "#26332e"; ctx.fillRect(r.x, r.y, r.w, r.h);
  const inX = timeToX(tl.inPt), outX = timeToX(tl.outPt);
  if (tl.peaks && tl.peaks.length) {
    const step = r.w / tl.peaks.length;
    tl.peaks.forEach((peak, i) => {
      const bx = r.x + i * step;
      const amp = Math.max(1.5, Math.sqrt(Math.min(peak, 1)) * (r.h / 2 - 4));
      ctx.strokeStyle = bx >= inX && bx <= outX ? "#e9b44c" : "#7d8f83";
      ctx.lineWidth = 1.4;
      ctx.beginPath(); ctx.moveTo(bx, mid - amp); ctx.lineTo(bx, mid + amp); ctx.stroke();
    });
  } else {
    ctx.fillStyle = "#8a97a8"; ctx.font = "12px Segoe UI";
    ctx.fillText(tl.duration > 0 ? "Loading waveform…" : "No video loaded", r.x + 8, mid + 4);
  }
  if (tl.duration > 0) {
    ctx.fillStyle = "rgba(242,182,61,0.10)"; ctx.fillRect(inX, r.y, outX - inX, r.h);
    ctx.fillStyle = "rgba(0,0,0,0.35)";
    ctx.fillRect(r.x, r.y, Math.max(0, inX - r.x), r.h);
    ctx.fillRect(outX, r.y, Math.max(0, r.x + r.w - outX), r.h);
  }
  ctx.font = "bold 10px Segoe UI";
  for (const [hx, color, label] of [[inX, "#3fa46a", "IN"], [outX, "#e0655a", "OUT"]]) {
    ctx.fillStyle = color; ctx.fillRect(hx - 3, r.y - 6, 6, r.h + 6);
    const lx = Math.max(r.x, Math.min(hx - 10, r.x + r.w - 26));
    ctx.fillText(label, lx, r.y - 9);
  }
  if (tl.duration > 0) {
    const px = timeToX(tl.pos);
    ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(px, r.y - 2); ctx.lineTo(px, r.y + r.h + 2); ctx.stroke();
    ctx.fillStyle = "#ffffff"; ctx.beginPath(); ctx.arc(px, r.y - 2, 4, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#9db3a4"; ctx.font = "11px Segoe UI";
    const step = niceStep(tl.duration);
    for (let t = 0; t <= tl.duration + 0.001; t += step) {
      const tx = timeToX(t);
      ctx.fillRect(tx, r.y + r.h, 1, 5);
      const lx = Math.max(r.x, Math.min(tx - 14, r.x + r.w - 52));
      ctx.fillText(fmtTime(t).slice(0, 8), lx, r.y + r.h + 18);
    }
  }
}
let dragMode = null, moveOffset = 0, moveStartIn = 0, moveStartOut = 0;
function canvasX(e) { const rect = canvas.getBoundingClientRect(); return e.clientX - rect.left; }
canvas.addEventListener("pointerdown", (e) => {
  if (!tl.duration) return;
  canvas.setPointerCapture(e.pointerId);
  const px = canvasX(e), t = xToTime(px);
  const inX = timeToX(tl.inPt), outX = timeToX(tl.outPt);
  if (Math.abs(px - inX) <= 12) dragMode = "in";
  else if (Math.abs(px - outX) <= 12) dragMode = "out";
  else if (t >= tl.inPt && t <= tl.outPt) {
    dragMode = "move"; moveOffset = t - tl.inPt; moveStartIn = tl.inPt; moveStartOut = tl.outPt;
  } else { dragMode = "seek"; seekTo(t); }
});
canvas.addEventListener("pointermove", (e) => {
  if (!dragMode) return;
  const t = xToTime(canvasX(e));
  if (dragMode === "in") setTrim(Math.min(t, tl.outPt - 0.5), tl.outPt);
  else if (dragMode === "out") setTrim(tl.inPt, Math.max(t, tl.inPt + 0.5));
  else if (dragMode === "move") {
    const len = moveStartOut - moveStartIn;
    const ni = Math.max(0, Math.min(t - moveOffset, tl.duration - len));
    setTrim(ni, ni + len);
  } else if (dragMode === "seek") seekTo(t);
});
canvas.addEventListener("pointerup", () => { dragMode = null; });
canvas.addEventListener("pointercancel", () => { dragMode = null; });
new ResizeObserver(drawTimeline).observe(canvas);

function seekTo(t) { tl.pos = t; player.currentTime = t; drawTimeline(); }
function setTrimAtPlayhead(which) {
  const pos = player.currentTime || tl.pos;
  if (which === "in") setTrim(Math.min(pos, tl.outPt - 0.5), tl.outPt);
  else setTrim(tl.inPt, Math.max(pos, tl.inPt + 0.5));
}
$("set-in-btn").addEventListener("click", () => setTrimAtPlayhead("in"));
$("set-out-btn").addEventListener("click", () => setTrimAtPlayhead("out"));
function applyTimeEdits() {
  try { setTrim(parseTime($("in-edit").value), parseTime($("out-edit").value)); }
  catch (e) { alert(e.message); syncTrimInputs(); }
}
$("in-edit").addEventListener("change", applyTimeEdits);
$("out-edit").addEventListener("change", applyTimeEdits);

player.addEventListener("loadedmetadata", () => {
  if (player.duration && Number.isFinite(player.duration)) {
    tl.duration = player.duration;
    if (!tl.outPt || tl.outPt > tl.duration) setTrim(tl.inPt || 0, tl.duration);
  }
  $("seek-slider").max = player.duration || 0;
  drawTimeline();
});
player.addEventListener("timeupdate", () => {
  tl.pos = player.currentTime || 0;
  if (document.activeElement !== $("seek-slider")) $("seek-slider").value = tl.pos;
  $("time-label").textContent = `${fmtTime(tl.pos)} / ${fmtTime(tl.duration)}`;
  if ($("loop-check").checked && !player.paused && tl.pos >= tl.outPt) player.currentTime = tl.inPt;
  drawTimeline();
});
player.addEventListener("play", () => { $("play-btn").textContent = "⏸ Pause"; });
player.addEventListener("pause", () => { $("play-btn").textContent = "▶ Play"; });
$("play-btn").addEventListener("click", () => { player.paused ? player.play() : player.pause(); });
$("seek-slider").addEventListener("input", (e) => seekTo(Number(e.target.value)));
$("speed-select").addEventListener("change", (e) => { player.playbackRate = Number(e.target.value); });
document.addEventListener("keydown", (e) => {
  if (!$("page-review").classList.contains("active")) return;
  const tag = (document.activeElement || {}).tagName;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(tag)) return;
  if (e.key.toLowerCase() === "i") setTrimAtPlayhead("in");
  else if (e.key.toLowerCase() === "o") setTrimAtPlayhead("out");
  else if (e.code === "Space" && tag !== "BUTTON") { e.preventDefault(); player.paused ? player.play() : player.pause(); }
});

async function openReview(id) {
  const v = await api(`/api/videos/${id}`);
  if (!v || !v.local_path) { alert("Download this video first (page 1)."); return; }
  currentVideo = v;
  showPage("review");
  $("review-placeholder").hidden = true;
  const nr = $("now-reviewing"); nr.hidden = false;
  nr.innerHTML = "";
  nr.append(document.createTextNode("Now reviewing: "));
  const b = document.createElement("b"); b.textContent = v.title || "(untitled)"; nr.append(b);
  nr.append(document.createTextNode(` — ${v.local_path}`));
  tl.peaks = []; tl.pos = 0; tl.inPt = 0; tl.duration = Number(v.duration_seconds || 0); tl.outPt = tl.duration;
  player.src = `/api/videos/${v.id}/stream`;
  player.load();
  if (tl.duration) { $("seek-slider").max = tl.duration; setTrim(0, tl.duration); }
  $("time-label").textContent = `${fmtTime(0)} / ${fmtTime(tl.duration)}`;
  $("title-edit").value = v.title || "";
  $("desc-edit").value = `${v.title}\n\nMessage from Life in Christ San Pablo.\n\nWatch the full message on Facebook: ${v.url}\n`;
  $("tags-edit").value = "Life in Christ San Pablo, preaching, worship";
  $("export-result").textContent = "";
  claudeApplied = false;
  drawTimeline();
  try {
    const wf = await api(`/api/videos/${v.id}/waveform`);
    if (wf.duration && !tl.duration) { tl.duration = wf.duration; setTrim(0, wf.duration); }
    if (wf.peaks) { tl.peaks = wf.peaks; drawTimeline(); log("Waveform loaded from cache."); return; }
  } catch (_) { /* fall through to job */ }
  log("Analyzing audio waveform (long videos can take a minute)…");
  try {
    const { job_id } = await api(`/api/videos/${v.id}/waveform`, { method: "POST", body: {} });
    const result = await pollJob(job_id, $("export-progress"));
    tl.peaks = result.peaks || [];
    if (result.duration) tl.duration = result.duration;
    drawTimeline();
  } catch (e) { log("Waveform unavailable: " + e.message); }
}

function youtubePackText() {
  return [
    "YOUTUBE / LIFESTREAM UPLOAD PACK", "================================", "",
    "SUGGESTED TITLE", $("title-edit").value.trim(), "",
    "DESCRIPTION", $("desc-edit").value.trim(), "",
    "TAGS", $("tags-edit").value.trim(), "",
    `Source (Facebook): ${currentVideo ? currentVideo.url : ""}`,
    `Trimmed segment: ${fmtTime(tl.inPt)} - ${fmtTime(tl.outPt)}`, "",
    "Steps: open Lifestream (or youtube.com/upload), upload the .mp4 next to this file,",
    "then paste the title, description and tags above.",
  ].join("\n");
}
$("open-podcast-folder-btn").addEventListener("click", () =>
  api("/api/open-folder", { method: "POST", body: { target: "podcast_episodes" } }).catch((e) => alert(e.message)));

/* Step 1 — Trim: renders the selected range, transcribes it, and generates
   title/description suggestions. Creates no episode. */
$("trim-btn").addEventListener("click", async () => {
  if (!currentVideo) { alert("Download a video on page 1 and click Review first."); return; }
  const inPt = tl.inPt, outPt = tl.outPt;
  if (outPt - inPt < 1) { alert("Selected range is too short (minimum 1 second)."); return; }
  const accurate = $("accurate-radio").checked;
  if (!accurate && !confirm("Fast copy starts at the nearest keyframe, which can be several seconds before your In point. Continue?")) return;
  const replacePath = lastTrim ? lastTrim.path : "";
  $("trim-btn").disabled = true;
  $("export-btn").disabled = true;
  $("trim-state").textContent = "Trimming + transcribing…";
  try {
    await persistWhisperSettings();
    const { job_id } = await api(`/api/videos/${currentVideo.id}/trim`, { method: "POST", body: {
      in_point: inPt, out_point: outPt, accurate,
      title: $("title-edit").value.trim() || currentVideo.title || "",
      replace_path: replacePath,
      transcribe: $("transcribe-check").checked, whisper_model: $("whisper-model-select").value,
    } });
    const result = await pollJob(job_id, $("export-progress"));
    lastTrim = { path: result.trimmed_path, inPt, outPt, accurate, videoId: currentVideo.id };
    $("export-btn").disabled = false;
    $("trim-state").textContent = `Trimmed ✓ ${result.filename} (${fmtDur(result.duration_seconds)}) — pick a generated title/description suggestion, then Export.`;
    $("export-result").textContent = "";
    log("Trim complete: " + result.trimmed_path);
    if (result.transcript_txt) log("Transcript saved: " + result.transcript_txt);
    const aiT = result.ai_title || result.claude_title || "";
    const aiD = result.ai_description || result.claude_description || "";
    const pickTrimTitle = (t) => {
      $("title-edit").value = t;
      if (t === aiT && aiD) $("desc-edit").value = aiD;
      claudeApplied = (t === aiT);
      log("Title set to suggestion: " + t);
    };
    if (aiT) {
      const cl = $("claude-desc-preview");
      if (cl) { cl.textContent = aiD; cl.hidden = !aiD; }
      showTitles([aiT, ...(result.titles || []).filter(x => x !== aiT)], "titles-list", pickTrimTitle);
    } else if (result.titles && result.titles.length) {
      showTitles(result.titles, "titles-list", pickTrimTitle);
    } else if ($("transcribe-check").checked) {
      log("Transcription finished but no title suggestions were produced — edit the title manually.");
    }
  } catch (e) {
    log("Trim failed: " + e.message); alert(e.message);
    $("trim-state").textContent = `Trim failed: ${e.message}`;
  } finally { $("trim-btn").disabled = false; }
});

/* Step 2 — Export: creates the episode from the trimmed file.
   Publishing is step 3, separately on the Podcast page. */
$("export-btn").addEventListener("click", async () => {
  if (!currentVideo) { alert("Download a video on page 1 and click Review first."); return; }
  const title = $("title-edit").value.trim();
  if (!title) { alert("Enter a video/episode title first."); return; }
  const wantVideo = false; // Review is podcast-only now; exact-video YouTube posting lives on the Fetch page
  const wantAudio = $("include-audio-check").checked;
  if (!wantVideo && !wantAudio) { alert("Tick Podcast MP3 first."); return; }
  const accurate = $("accurate-radio").checked;
  if (!lastTrim || lastTrim.videoId !== currentVideo.id ||
      Math.abs(lastTrim.inPt - tl.inPt) > 0.01 || Math.abs(lastTrim.outPt - tl.outPt) > 0.01 ||
      lastTrim.accurate !== accurate) {
    alert("Click “1 · Trim” first — Export uses the trimmed file, and changing IN/OUT or trim mode requires a new trim.");
    return;
  }
  $("export-btn").disabled = true;
  $("export-result").textContent = "Exporting…";
  try {
    const { job_id } = await api("/api/exports", { method: "POST", body: {
      video_id: currentVideo.id, title,
      description: $("desc-edit").value.trim(), tags: $("tags-edit").value.trim(),
      episode_number: Number($("episode-spin").value || 0), explicit: $("explicit-check").checked,
      in_point: tl.inPt, out_point: tl.outPt, accurate,
      loudnorm: $("loudnorm-check").checked, bitrate: $("bitrate-select").value,
      want_video: wantVideo, want_audio: wantAudio, media_type: "video",
      pretrimmed_path: lastTrim.path,
      transcribe: false, whisper_model: $("whisper-model-select").value, // already transcribed in the Trim step
    } });
    const summary = await pollJob(job_id, $("export-progress"));
    const parts = [];
    if (summary.video_path) parts.push("Video: " + summary.video_path);
    const mediaPath = summary.media_path || summary.mp3_path;
    if (mediaPath) parts.push("Podcast video ready: " + mediaPath);
    $("export-result").textContent = "Done.  " + parts.join("  ·  ");
    log(`Export complete (feed episodes: ${summary.feed_episodes}).`);
    if (summary.transcript_txt) log("Transcript saved: " + summary.transcript_txt);
    const aiT = summary.ai_title || summary.claude_title || "";
    const aiD = summary.ai_description || summary.claude_description || "";
    // Picking a suggestion after export updates the just-created episode
    // (still unpublished) — publishing happens later on the Podcast page.
    const pickExportedTitle = async (t, isAi) => {
      $("title-edit").value = t;
      if (isAi && aiD) $("desc-edit").value = aiD;
      claudeApplied = isAi;
      log("Title set to suggestion: " + t);
      const epId = summary.episode && summary.episode.id;
      if (epId) {
        try {
          const body = { title: t };
          if (isAi && aiD) body.description = aiD;
          await api(`/api/episodes/${epId}/metadata`, { method: "POST", body });
          if (summary.episode) summary.episode.title = t;
          log("Episode title updated — publish it from the Podcast page when ready.");
          await refreshEpisodes();
        } catch (e) { alert("Title saved in the form, but episode update failed: " + e.message); }
      }
    };
    if (aiT) {
      const cl = $("claude-desc-preview");
      if (cl) { cl.textContent = aiD; cl.hidden = !aiD; }
      showTitles([aiT, ...(summary.titles || []).filter(x => x !== aiT)], "titles-list", (t) => pickExportedTitle(t, t === aiT));
    } else if (summary.titles && summary.titles.length) {
      showTitles(summary.titles, "titles-list", (t) => pickExportedTitle(t, false));
    }
    persistWhisperSettings();
    await refreshLists(); await refreshEpisodes();
    // The trim is consumed by this export — prevent exporting it twice.
    lastTrim = null;
    $("trim-state").textContent = "Exported ✓ — update the title if needed (suggestion above or Edit title on the Podcast page), then publish there. Trim again for another episode.";
    if (wantAudio) toast("Episode exported — publish from the Podcast page", "success");
  } catch (e) {
    log("Export failed: " + e.message); alert(e.message);
  } finally { if (lastTrim) $("export-btn").disabled = false; }
});

/* Transcription + title/description generation now happen inside the Trim step (see trim-btn handler above). */
$("whisper-model-select").addEventListener("change", persistWhisperSettings);
$("transcribe-check").addEventListener("change", persistWhisperSettings);

/* ------------------------------------------------------------ podcast page */
function fillPodcastForm() {
  $("pod-title").value = settings.podcast_title || "";
  $("pod-author").value = settings.podcast_author || "";
  $("pod-desc").value = settings.podcast_description || "";
  $("pod-site").value = settings.podcast_website || "";
  $("pod-lang").value = settings.podcast_language || "en-PH";
  $("pod-cat").value = settings.podcast_category || "";
  $("pod-subcat").value = settings.podcast_subcategory || "";
  $("pod-image").value = settings.podcast_image_url || "";
  $("pod-explicit").checked = !!settings.podcast_explicit;
  $("server-port").value = settings.server_port || 8765;
}
async function refreshPodcastStatus() {
  try {
    const st = await api("/api/status");
    settings = st.settings;
    const p = st.podcast;
    $("server-status").textContent = `Feed server: ${p.server_running ? "running" : "stopped"} — ${p.local_feed_url}`;
    $("server-toggle-btn").textContent = p.server_running ? "Stop feed server" : "Start feed server";
    $("local-feed-url").value = p.local_feed_url;
    if (p.public_feed_url) $("public-feed-url").value = p.public_feed_url;
    else if (!p.tunnel_running) $("public-feed-url").value = "";
    $("tunnel-btn").textContent = p.tunnel_running ? "Stop tunnel" : "Start FREE Cloudflare tunnel";
    $("tunnel-status").textContent = p.tunnel_running
      ? (p.public_feed_url ? `Public feed (free quick tunnel): ${p.public_feed_url} — note: hostname changes if the tunnel restarts.`
                           : "Cloudflare Tunnel: starting… (DNS can take ~30 s after the URL appears)")
      : "Cloudflare Tunnel: not running (local URL only works on this PC).";
    return st;
  } catch (e) { return null; }
}
async function refreshEpisodes() {
  const eps = await api("/api/episodes").catch(() => []);
  const body = document.querySelector("#episodes-table tbody");
  body.innerHTML = "";
  for (const ep of eps) {
    const tr = document.createElement("tr");
    const tdT = document.createElement("td"); tdT.textContent = ep.title;
    if (ep.media_type === "video") {
      const b = document.createElement("span");
      b.className = "status-pill st-scheduled"; b.style.marginLeft = "8px"; b.textContent = "Video";
      tdT.appendChild(b);
    }
    if (ep.file_deleted_at) {
      const b2 = document.createElement("span");
      b2.className = "status-pill st-draft"; b2.style.marginLeft = "8px"; b2.textContent = "File removed";
      b2.title = `Local media file deleted ${String(ep.file_deleted_at).slice(0, 19).replace("T", " ")} (storage cleanup — the episode stays Published on Spotify).`;
      tdT.appendChild(b2);
    }
    const tdP = document.createElement("td"); tdP.textContent = (ep.pub_date || "").slice(0, 19).replace("T", " ");
    const tdD = document.createElement("td"); tdD.textContent = fmtDur(ep.duration_seconds);
    const tdS = document.createElement("td"); tdS.textContent = fmtSize(ep.file_size);
    const tdAct = document.createElement("td");
    const actRow = document.createElement("div"); actRow.className = "row";
    const upBtn = document.createElement("button");
    const spStatus = ep.spotify_status || "";
    if (spStatus === "published") {
      upBtn.textContent = "Published ✓"; upBtn.disabled = true;
      upBtn.title = ep.spotify_url ? `Already published on Spotify: ${ep.spotify_url}` : "Already published on Spotify.";
    } else if (spStatus === "publishing") {
      upBtn.textContent = "Publishing…"; upBtn.disabled = true; upBtn.className = "primary";
      upBtn.title = "Upload in progress…";
    } else {
      upBtn.textContent = spStatus === "failed" ? "Retry upload" : "Upload to Spotify";
      upBtn.className = "primary";
      upBtn.title = "Upload this episode’s trimmed video to your Spotify show.";
      upBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`Upload “${ep.title}” to Spotify now?`)) return;
        upBtn.disabled = true; upBtn.textContent = "Publishing…";
        try {
          const { job_id } = await api(`/api/episodes/${ep.id}/spotify-publish`, { method: "POST", body: { publish: true } });
          const result = await pollJob(job_id, $("podcast-progress"));
          if (result.published) toast("Published to Spotify ✓", "success");
          else toast("Spotify upload finished — see activity log", "info");
          log("Spotify: " + JSON.stringify(result));
        } catch (err) {
          log("Spotify upload failed: " + err.message);
          alert(err.message);
        } finally {
          await refreshEpisodes(); await refreshPodcastStatus();
        }
      });
    }
    if (spStatus !== "published" && spStatus !== "publishing") {
      const editBtn = document.createElement("button");
      editBtn.textContent = "Edit title";
      editBtn.title = "Update this episode title before publishing (suggested titles are on the Review page).";
      editBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const t = prompt("Episode title (you can still change it before publishing):", ep.title);
        if (t === null) return;
        const nt = t.trim();
        if (!nt || nt === ep.title) return;
        try {
          await api(`/api/episodes/${ep.id}/metadata`, { method: "POST", body: { title: nt } });
          log("Episode title updated: " + nt);
          await refreshEpisodes();
        } catch (err) { alert(err.message); }
      });
      actRow.appendChild(editBtn);
    }
    actRow.appendChild(upBtn);
    const delBtn = document.createElement("button");
    delBtn.textContent = "Delete"; delBtn.className = "danger";
    delBtn.title = "Delete this produced episode (local record + media file). This does not delete anything already published on Spotify/YouTube.";
    delBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`Delete produced episode “${ep.title}”? Its media file in the feed folder will also be deleted. (Anything already published on Spotify/YouTube is not affected.)`)) return;
      await api(`/api/episodes/${ep.id}`, { method: "DELETE" });
      log("Episode deleted: " + ep.title);
      await refreshEpisodes(); await refreshPodcastStatus();
    });
    actRow.appendChild(delBtn);
    tdAct.appendChild(actRow);
    const tdSp = document.createElement("td");
    const stMap = {
      published: ["Published", "st-published"], scheduled: ["Scheduled", "st-scheduled"],
      publishing: ["Publishing…", "st-uploading"], failed: ["Failed", "st-failed"],
      draft: ["Draft", "st-draft"], "": ["Not uploaded", "st-draft"],
    };
    const [stLabel, stClass] = stMap[ep.spotify_status || ""] || [ep.spotify_status || "Not uploaded", "st-draft"];
    const pill = document.createElement("span");
    pill.className = "status-pill " + stClass;
    pill.textContent = stLabel;
    if (ep.spotify_url) pill.title = ep.spotify_url;
    tdSp.appendChild(pill);
    tr.append(tdT, tdP, tdD, tdS, tdSp, tdAct);
    body.appendChild(tr);
  }
}
$("save-show-btn").addEventListener("click", async () => {
  const updates = {
    podcast_title: $("pod-title").value.trim(), podcast_author: $("pod-author").value.trim(),
    podcast_description: $("pod-desc").value.trim(), podcast_website: $("pod-site").value.trim(),
    podcast_language: $("pod-lang").value, podcast_category: $("pod-cat").value.trim(),
    podcast_subcategory: $("pod-subcat").value.trim(), podcast_image_url: $("pod-image").value.trim(),
    podcast_explicit: $("pod-explicit").checked, server_port: Number($("server-port").value || 8765),
    duckduckgo_enabled: $("ddg-enabled").checked,
    llm_enabled: $("llm-enabled").checked, llm_api_key: $("llm-key").value.trim(),
    llm_model: $("llm-model").value.trim() || "gpt-4o-mini",
    llm_base_url: $("llm-base").value.trim() || "https://api.openai.com/v1",
  };
  try {
    settings = await api("/api/settings", { method: "POST", body: updates });
    log("Show settings saved and podcast.xml rebuilt.");
    await refreshPodcastStatus(); await refreshEpisodes();
    alert("Show settings saved and feed rebuilt.");
  } catch (e) { alert(e.message); }
});
$("server-toggle-btn").addEventListener("click", async () => {
  try {
    const st = await api("/api/status");
    const running = st.podcast.server_running;
    if (!running) {
      await api("/api/settings", { method: "POST", body: { server_port: Number($("server-port").value || 8765) } });
      await api("/api/podcast/server/start", { method: "POST", body: {} });
      log("Feed server started.");
    } else {
      await api("/api/podcast/server/stop", { method: "POST", body: {} });
      log("Feed server stopped.");
    }
    await refreshPodcastStatus();
  } catch (e) { alert(e.message); }
});
$("tunnel-btn").addEventListener("click", async () => {
  try {
    const st = await api("/api/status");
    if (st.podcast.tunnel_running) {
      await api("/api/podcast/tunnel/stop", { method: "POST", body: {} });
      log("Cloudflare tunnel stopped. Feed now uses the local URL.");
    } else {
      $("tunnel-btn").disabled = true;
      await api("/api/podcast/tunnel/start", { method: "POST", body: {} });
      log("Tunnel starting… poll in a few seconds for the public URL.");
      for (let i = 0; i < 20; i++) {
        await new Promise((r) => setTimeout(r, 3000));
        const s = await refreshPodcastStatus();
        if (s && s.podcast.public_feed_url) break;
        $("tunnel-btn").disabled = false;
      }
    }
    await refreshPodcastStatus();
  } catch (e) { alert(e.message); }
  finally { $("tunnel-btn").disabled = false; }
});
$("copy-local-btn").addEventListener("click", () => copyText($("local-feed-url").value, "Local feed URL"));
$("copy-public-btn").addEventListener("click", () => copyText($("public-feed-url").value, "Public feed URL"));
$("copy-install-btn").addEventListener("click", () => copyText("winget install --id Cloudflare.cloudflared", "Install command"));
$("open-feed-folder-btn").addEventListener("click", () =>
  api("/api/open-folder", { method: "POST", body: { target: "feed" } }).catch((e) => alert(e.message)));
$("rebuild-feed-btn").addEventListener("click", async () => {
  const r = await api("/api/feed/rebuild", { method: "POST", body: {} }).catch((e) => { alert(e.message); return null; });
  if (r) { log(`Rebuilt podcast.xml with ${r.episodes} episode(s).`); await refreshEpisodes(); }
});
/* Per-episode Upload/Delete live in the episodes table rows (see refreshEpisodes) — no selection step. */
$("clear-log-btn").addEventListener("click", () => { $("log-panel").innerHTML = ""; });
/* Transcription + titles now happen at export time (Review page), so no per-episode transcribe button is needed here. */

/* ------------------------------------------------------------ init */
async function refreshYouTubeQueue() {
  try {
    const { queue } = await api("/api/youtube/queue");
    ytQueue = queue || [];
    const body = document.querySelector("#youtube-queue-table tbody");
    if (!body) return;
    body.innerHTML = "";
    const empty = $("youtube-queue-empty");
    if (empty) empty.hidden = ytQueue.length > 0;
    for (const s of ytQueue) {
      const tr = document.createElement("tr");
      const tdT = document.createElement("td");
      tdT.textContent = s.title || s.video_title || ("Video #" + s.video_id);
      const tdS = document.createElement("td");
      const d = s.premiere_at ? new Date(s.premiere_at) : null;
      tdS.textContent = d && !isNaN(d)
        ? d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })
        : "—";
      const tdSt = document.createElement("td");
      const pill = document.createElement("span");
      pill.className = "status-pill st-" + (s.status || "uploading");
      pill.textContent = s.status || "uploading";
      tdSt.appendChild(pill);
      const tdL = document.createElement("td");
      const actRow = document.createElement("div"); actRow.className = "row";
      if (s.youtube_url) {
        const a = document.createElement("a");
        a.href = s.youtube_url; a.target = "_blank"; a.rel = "noopener";
        a.className = "btn-link primary"; a.textContent = "▶ Watch";
        a.title = "Watch on YouTube (opens in a new tab)";
        actRow.appendChild(a);
      }
      if ((s.status === "failed" || s.status === "draft") && Number(s.video_id) > 0) {
        const rb = document.createElement("button");
        rb.textContent = "Retry"; rb.className = "primary";
        rb.addEventListener("click", () => postToYouTube({ id: s.video_id, title: s.title || s.video_title || "" }, rb));
        actRow.appendChild(rb);
        const cb = document.createElement("button");
        cb.textContent = "Clear"; cb.className = "danger";
        cb.addEventListener("click", async () => {
          if (!confirm("Remove this failed/draft entry from the YouTube queue? (This does not delete anything on YouTube.)")) return;
          try {
            await api(`/api/youtube/queue/${s.id}`, { method: "DELETE" });
            log("Queue entry cleared.");
          } catch (e) { alert(e.message); }
          await refreshYouTubeQueue(); await refreshLists();
        });
        actRow.appendChild(cb);
      }
      if (!actRow.children.length) actRow.textContent = "—";
      tdL.appendChild(actRow);
      tr.append(tdT, tdS, tdSt, tdL);
      body.appendChild(tr);
    }
  } catch (e) {
    log("YouTube queue load failed: " + e.message);
  }
}
if ($("refresh-youtube-btn")) $("refresh-youtube-btn").addEventListener("click", refreshYouTubeQueue);

if ($("save-scan-settings-btn")) $("save-scan-settings-btn").addEventListener("click", async () => {
  await saveCookieSettingsFromFetchPage();
  toast("Scan settings saved.", "success");
  log("Scan settings saved.");
});

async function init() {
  const _h = (location.hash || "").replace("#", "");
  if (["fetch", "review", "podcast", "youtube", "settings"].includes(_h)) showPage(_h);
  if ("serviceWorker" in navigator) {
    try { await navigator.serviceWorker.register("/sw.js"); } catch (_) { /* optional */ }
  }
  try {
    const st = await api("/api/status");
    settings = st.settings;
    const t = st.tools;
    const mark = (ok, opt) => ok ? "✓" : (opt ? "— optional" : "✗ missing");
    $("tool-status").textContent =
      `ffmpeg ${mark(t.ffmpeg)} · ffprobe ${mark(t.ffprobe)} · yt-dlp ${mark(t.yt_dlp)} · cloudflared ${mark(t.cloudflared, true)}`;
    if (!t.ffmpeg || !t.yt_dlp) log("Warning: ffmpeg/yt-dlp may be missing — see the sidebar tool status.");
    $("page-url").value = settings.page_url || $("page-url").value;
    $("cookie-source").value = settings.cookie_source || "none";
    $("cookie-profile").value = settings.cookie_profile || "";
    $("cookies-file").value = settings.cookies_file || "";
    if ($("scan-days")) $("scan-days").value = settings.scan_days || 7;
    if ($("auto-fetch-check")) $("auto-fetch-check").checked = settings.auto_fetch_enabled !== false;
    $("bitrate-select").value = settings.mp3_bitrate || "128k";
    $("whisper-model-select").value = settings.whisper_model || "small";
    $("transcribe-check").checked = settings.transcribe_on_export !== false;
    $("ddg-enabled").checked = settings.duckduckgo_enabled !== false;
    $("llm-enabled").checked = !!settings.llm_enabled;
    $("llm-key").value = settings.llm_api_key || "";
    $("llm-model").value = settings.llm_model || "gpt-4o-mini";
    $("llm-base").value = settings.llm_base_url || "https://api.openai.com/v1";
    $("loudnorm-check").checked = settings.loudnorm !== false;
    $("accurate-radio").checked = settings.accurate_trim !== false;
    $("fast-radio").checked = !settings.accurate_trim;
    fillPodcastForm();
    if (st.podcast.server_running) log(`Podcast feed server running at ${st.podcast.local_feed_url}`);
  } catch (e) {
    log("Could not reach the app server: " + e.message);
  }
  await refreshLists().catch(() => {});
  await refreshEpisodes().catch(() => {});
  await refreshPodcastStatus().catch(() => {});
  await refreshYouTubeQueue().catch(() => {});
  setInterval(() => {
    if ($("page-podcast").classList.contains("active")) refreshPodcastStatus();
    if ($("page-youtube").classList.contains("active")) refreshYouTubeQueue();
  }, 5000);
  updateStatusBar();
  setInterval(updateStatusBar, 30000);
  log("Ready. Page 1: scan or paste a Facebook link. Page 3: start the tunnel for Spotify.");
}
init();
