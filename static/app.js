const STAGE_LIST = [
  { key: "upload", label: "Video Alındı" },
  { key: "inspect", label: "Kare & Ritim Analizi" },
  { key: "viral_decode", label: "Viral Mantık Çözümü" },
  { key: "script", label: "Özgün Senaryo" },
  { key: "assets", label: "Ses & Görseller" },
  { key: "compose", label: "Kurgu & Render" },
  { key: "ready", label: "İndirmeye Hazır" },
];

const STATUS_LABELS = {
  queued: "Sırada",
  processing: "İşleniyor",
  completed: "Hazır",
  failed: "Hata",
  awaiting_generation: "Analiz Hazır",
  needs_api_key: "API Anahtarı Gerekli",
};

const state = {
  jobs: new Map(),
  logs: new Map(),
  selectedFile: null,
  previewObjectUrl: "",
  activeJobId: null,
  modalJobId: null,
  modalVideoMode: "output",
  filter: "all",
  searchQuery: "",
  settings: {},
  me: {},
  confirmResolver: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString("tr-TR", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return iso;
  }
}

function formatDurationClock(totalSec) {
  const s = Math.max(0, Math.floor(totalSec));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function formatBytesMB(bytes) {
  if (!bytes) return "";
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function showToast(message, type = "info") {
  const container = $("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.2s ease";
    setTimeout(() => el.remove(), 220);
  }, 3200);
}

function confirmDialog(title, message, okLabel = "Sil") {
  return new Promise((resolve) => {
    state.confirmResolver = resolve;
    $("confirm-title").textContent = title;
    $("confirm-message").textContent = message;
    $("confirm-ok-btn").textContent = okLabel;
    $("confirm-modal").classList.remove("hidden");
  });
}

function closeConfirm(result) {
  $("confirm-modal").classList.add("hidden");
  if (state.confirmResolver) {
    state.confirmResolver(result);
    state.confirmResolver = null;
  }
}

$("confirm-cancel-btn").addEventListener("click", () => closeConfirm(false));
$("confirm-ok-btn").addEventListener("click", () => closeConfirm(true));

async function apiJson(url, opts = {}) {
  const res = await fetch(url, opts);
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Oturum süresi doldu");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || data.message || `HTTP ${res.status}`);
  }
  return data;
}

// ── SSE Connection ──────────────────────────────────────────────────────────

function connectSSE() {
  const pill = $("sse-pill");
  const txt = $("sse-text");
  const es = new EventSource("/api/events");

  es.onopen = () => {
    pill.classList.add("live");
    txt.textContent = "Canlı Bağlantı";
  };

  es.onerror = () => {
    pill.classList.remove("live");
    txt.textContent = "Bağlanıyor...";
  };

  es.addEventListener("snapshot", (ev) => {
    const data = JSON.parse(ev.data);
    state.jobs.clear();
    for (const j of data.jobs || []) {
      state.jobs.set(j.id, j);
    }
    if (data.settings) {
      updateSettingsUI(data.settings);
    }
    renderAll();
  });

  es.addEventListener("job_update", (ev) => {
    const job = JSON.parse(ev.data);
    const prev = state.jobs.get(job.id);
    state.jobs.set(job.id, job);
    state.activeJobId = job.id;
    renderAll();
    if (state.modalJobId === job.id) {
      renderModalJob(job);
    }
    if (prev && prev.status !== "completed" && job.status === "completed") {
      showToast(`"${job.title}" videosu üretildi ve indirmeye hazır!`, "ok");
    } else if (prev && prev.status !== "failed" && job.status === "failed") {
      showToast(`"${job.title}" işlenirken hata oluştu.`, "error");
    }
  });

  es.addEventListener("job_log", (ev) => {
    const entry = JSON.parse(ev.data);
    const list = state.logs.get(entry.job_id) || [];
    if (!list.some((x) => x.id === entry.id)) {
      list.push(entry);
      state.logs.set(entry.job_id, list);
    }
    if (state.activeJobId === entry.job_id) {
      renderLiveLogs(entry.job_id);
    }
    if (state.modalJobId === entry.job_id) {
      renderModalLogs(entry.job_id);
    }
  });

  es.addEventListener("job_deleted", (ev) => {
    const { id } = JSON.parse(ev.data);
    state.jobs.delete(id);
    state.logs.delete(id);
    if (state.activeJobId === id) state.activeJobId = null;
    if (state.modalJobId === id) closeDetailModal();
    renderAll();
  });
}

// ── Renderers ───────────────────────────────────────────────────────────────

function getSortedJobs() {
  return Array.from(state.jobs.values()).sort((a, b) =>
    (b.created_at || "").localeCompare(a.created_at || "")
  );
}

function pickLiveJob(jobs) {
  if (state.activeJobId && state.jobs.has(state.activeJobId)) {
    const cur = state.jobs.get(state.activeJobId);
    if (cur.status === "processing" || cur.status === "queued") return cur;
  }
  return jobs.find((j) => j.status === "processing" || j.status === "queued") || jobs[0] || null;
}

function renderStats(jobs) {
  const total = jobs.length;
  const completed = jobs.filter((j) => j.status === "completed").length;
  const active = jobs.filter((j) => j.status === "processing" || j.status === "queued").length;
  const failed = jobs.filter((j) => j.status === "failed").length;

  $("stat-total").textContent = String(total);
  $("stat-completed").textContent = String(completed);
  $("stat-active").textContent = String(active);
  $("stat-failed").textContent = String(failed);

  $("cnt-all").textContent = String(total);
  $("cnt-completed").textContent = String(completed);
  $("cnt-active").textContent = String(active);
  $("cnt-failed").textContent = String(failed);
}

function stageIconSvg(stateType, idx) {
  if (stateType === "done") {
    return `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><path d="M20 6 9 17l-5-5"/></svg>`;
  }
  if (stateType === "active") {
    return `<svg class="spin" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6"><path d="M21 12a9 9 0 1 1-6.22-8.56"/></svg>`;
  }
  if (stateType === "failed") {
    return `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><path d="m18 6-12 12M6 6l12 12"/></svg>`;
  }
  return String(idx + 1);
}

function updateLiveElapsed() {
  const jobs = getSortedJobs();
  const job = pickLiveJob(jobs);
  if (!job || !job.created_at) return;
  const startMs = Date.parse(job.created_at);
  const endMs =
    job.completed_at && job.status === "completed"
      ? Date.parse(job.completed_at)
      : job.status === "failed"
      ? Date.parse(job.updated_at || job.created_at)
      : Date.now();
  if (!Number.isNaN(startMs) && !Number.isNaN(endMs)) {
    $("live-elapsed").textContent = formatDurationClock((endMs - startMs) / 1000);
  }
}

setInterval(updateLiveElapsed, 1000);

function renderLiveTracker(jobs) {
  const job = pickLiveJob(jobs);
  if (!job) {
    $("live-empty").classList.remove("hidden");
    $("live-body").classList.add("hidden");
    $("live-job-badge").textContent = "Bekleniyor";
    return;
  }
  state.activeJobId = job.id;
  $("live-empty").classList.add("hidden");
  $("live-body").classList.remove("hidden");
  $("live-job-badge").textContent = STATUS_LABELS[job.status] || job.status;
  $("live-title").textContent = job.title || job.source_filename;
  $("live-subtitle").textContent = `${job.aspect_ratio} · ${job.source_filename} · ${
    job.analysis?.engine === "gemini" ? "Gemini AI" : "Yerel Motor"
  }`;
  $("live-pct").textContent = `${job.progress || 0}%`;
  $("live-progress-fill").style.width = `${job.progress || 0}%`;
  updateLiveElapsed();

  const currentIdx = STAGE_LIST.findIndex((s) => s.key === job.stage);
  $("stage-stepper").innerHTML = STAGE_LIST.map((s, idx) => {
    let cls = "stage-node";
    let iconState = "pending";
    if (job.status === "failed" && idx === currentIdx) {
      cls += " failed";
      iconState = "failed";
    } else if (job.status === "completed" || idx < currentIdx) {
      cls += " done";
      iconState = "done";
    } else if (idx === currentIdx) {
      cls += " active";
      iconState = "active";
    }
    return `
      <div class="${cls}">
        <span class="stage-icon">${stageIconSvg(iconState, idx)}</span>
        <span>${escapeHtml(s.label)}</span>
      </div>`;
  }).join("");

  if (!state.logs.has(job.id)) {
    fetchJobLogs(job.id);
  } else {
    renderLiveLogs(job.id);
  }
}

function renderLiveLogs(jobId) {
  const logs = state.logs.get(jobId) || [];
  const box = $("live-log-box");
  box.innerHTML = logs
    .map(
      (l) =>
        `<div class="log-line ${escapeHtml(l.level)}"><span class="log-time">[${formatTime(
          l.created_at
        )}]</span><span>${escapeHtml(l.message)}</span></div>`
    )
    .join("");
  box.scrollTop = box.scrollHeight;
}

async function fetchJobLogs(jobId) {
  try {
    const data = await apiJson(`/api/jobs/${jobId}`);
    state.jobs.set(jobId, data.job);
    state.logs.set(jobId, data.logs || []);
    if (state.activeJobId === jobId) renderLiveLogs(jobId);
    if (state.modalJobId === jobId) renderModalLogs(jobId);
  } catch {
    // ignore transient poll errors
  }
}

function renderJobsGrid(jobs) {
  const q = state.searchQuery.trim().toLowerCase();
  const filtered = jobs.filter((j) => {
    if (state.filter === "active") {
      if (j.status !== "processing" && j.status !== "queued") return false;
    } else if (state.filter !== "all" && j.status !== state.filter) {
      return false;
    }
    if (q) {
      const hay = `${j.title || ""} ${j.source_filename || ""} ${j.user_prompt || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    $("jobs-empty").classList.remove("hidden");
    $("jobs-grid").innerHTML = "";
    return;
  }
  $("jobs-empty").classList.add("hidden");

  $("jobs-grid").innerHTML = filtered
    .map((job) => {
      const thumbUrl = job.output_thumb_url || job.source_thumb_url;
      const thumbHtml = thumbUrl
        ? `<img src="${thumbUrl}" alt="${escapeHtml(job.title)}" loading="lazy" />`
        : `<div class="job-thumb-placeholder">${job.progress || 0}% İşleniyor</div>`;
      const engineBadge = job.analysis?.engine === "gemini" ? "Gemini AI" : "Yerel Motor";
      const dur = job.output_meta?.duration_sec || job.source_meta?.duration_sec || 0;
      const statusText = STATUS_LABELS[job.status] || job.status;
      const sizeStr = formatBytesMB(job.output_meta?.size_bytes || job.source_meta?.size_bytes);

      return `
        <article class="job-card">
          <div class="job-thumb-wrap" onclick="openDetailModal('${job.id}')">
            ${thumbHtml}
            <div class="job-play-overlay">
              <div class="play-circle">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><polygon points="6 4 20 12 6 20 6 4"/></svg>
              </div>
            </div>
            <span class="job-badge badge-${escapeHtml(job.status)}">${escapeHtml(statusText)} · ${job.progress || 0}%</span>
            ${dur ? `<span class="job-duration-pill">${dur}s</span>` : ""}
          </div>
          <div class="job-card-body">
            <h3 class="job-card-title">${escapeHtml(job.title)}</h3>
            <div class="job-meta-row">
              <span>${escapeHtml(job.aspect_ratio)}</span>
              <span>·</span>
              <span>${engineBadge}</span>
              ${sizeStr ? `<span>·</span><span>${sizeStr}</span>` : ""}
            </div>
            <div class="job-card-actions">
              <button class="btn-primary" type="button" onclick="openDetailModal('${job.id}')">${
                job.has_output ? "İzle &amp; İndir" : "Detaylar"
              }</button>
              ${
                job.has_source
                  ? `<button class="btn-ghost" type="button" onclick="createVariation('${job.id}')" title="Aynı referanstan tekrar etmeyen yeni bir video üret">Yeni Varyasyon</button>`
                  : ""
              }
              ${
                job.has_output
                  ? `<a class="btn-ghost" href="${job.download_url}" download title="MP4 İndir">İndir</a>`
                  : ""
              }
              <button class="btn-ghost danger-text" type="button" onclick="deleteJob('${job.id}')">Sil</button>
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

function renderAll() {
  const jobs = getSortedJobs();
  renderStats(jobs);
  renderLiveTracker(jobs);
  renderJobsGrid(jobs);
}

// ── Upload & Instant Local Video Preview ────────────────────────────────────

const dropzone = $("dropzone");
const fileInput = $("video-input");
const uploadForm = $("upload-form");

// Prevent browser from navigating to file:/// if user drops outside dropzone
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  if (!e.target?.closest?.("#upload-form")) {
    e.preventDefault();
  }
});

function setSelectedFile(file) {
  if (state.previewObjectUrl) {
    URL.revokeObjectURL(state.previewObjectUrl);
    state.previewObjectUrl = "";
  }
  state.selectedFile = file || null;
  $("upload-error")?.classList.add("hidden");
  const pv = $("local-preview-video");
  if (file) {
    try {
      state.previewObjectUrl = URL.createObjectURL(file);
      if (pv) pv.src = state.previewObjectUrl;
    } catch {
      // ignore local preview decoding issues; upload still proceeds
    }
    $("preview-file-name").textContent = file.name;
    $("preview-file-size").textContent = `${(file.size / (1024 * 1024)).toFixed(2)} MB · Yüklemeye hazır`;
    dropzone?.classList.add("hidden");
    $("selected-preview")?.classList.remove("hidden");
    showToast(`"${file.name}" seçildi. Başlatmak için "Videoyu Gönder" butonuna basın.`, "ok");
  } else {
    if (pv) {
      pv.removeAttribute("src");
      pv.load();
    }
    $("selected-preview")?.classList.add("hidden");
    dropzone?.classList.remove("hidden");
  }
}

fileInput?.addEventListener("click", () => {
  fileInput.value = "";
});

$("clear-file-btn")?.addEventListener("click", () => {
  if (fileInput) fileInput.value = "";
  setSelectedFile(null);
});

dropzone?.addEventListener("dragenter", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});

dropzone?.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});

dropzone?.addEventListener("dragleave", (e) => {
  if (!dropzone.contains(e.relatedTarget)) {
    dropzone.classList.remove("dragover");
  }
});

dropzone?.addEventListener("drop", (e) => {
  e.preventDefault();
  e.stopPropagation();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer?.files?.length) {
    setSelectedFile(e.dataTransfer.files[0]);
  }
});

uploadForm?.addEventListener("dragover", (e) => e.preventDefault());
uploadForm?.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone?.classList.remove("dragover");
  if (e.dataTransfer?.files?.length) {
    setSelectedFile(e.dataTransfer.files[0]);
  }
});

fileInput?.addEventListener("change", () => {
  if (fileInput.files?.length) {
    setSelectedFile(fileInput.files[0]);
  }
});

uploadForm?.addEventListener("submit", (e) => {
  e.preventDefault();
  const errBox = $("upload-error");
  errBox.classList.add("hidden");

  if (!state.selectedFile) {
    errBox.textContent = "Lütfen önce bir referans video dosyası seçin.";
    errBox.classList.remove("hidden");
    showToast("Önce bir video seçin.", "error");
    return;
  }

  const voice = $("voice-select").value;
  const language = voice.startsWith("en-") ? "en" : "tr";
  const fd = new FormData();
  fd.append("video", state.selectedFile);
  fd.append("user_prompt", $("prompt-input").value.trim());
  fd.append("aspect_ratio", $("aspect-select").value);
  fd.append("voice", voice);
  fd.append("language", language);
  fd.append("mode", $("mode-select").value);

  const submitBtn = $("submit-job-btn");
  const progWrap = $("upload-progress-wrap");
  const progFill = $("upload-progress-fill");
  const progPct = $("upload-progress-pct");
  const progLabel = $("upload-progress-label");

  submitBtn.disabled = true;
  progWrap.classList.remove("hidden");
  progFill.style.width = "0%";
  progPct.textContent = "0%";
  progLabel.textContent = "Video sunucuya aktarılıyor...";

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");

  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) {
      const pct = Math.round((ev.loaded / ev.total) * 100);
      progFill.style.width = `${pct}%`;
      progPct.textContent = `${pct}% (${formatBytesMB(ev.loaded)} / ${formatBytesMB(ev.total)})`;
    }
  };

  xhr.onload = () => {
    submitBtn.disabled = false;
    if (xhr.status === 401) {
      window.location.href = "/login";
      return;
    }
    let resp = {};
    try {
      resp = JSON.parse(xhr.responseText || "{}");
    } catch {
      resp = {};
    }
    if (xhr.status >= 200 && xhr.status < 300 && resp.job) {
      state.jobs.set(resp.job.id, resp.job);
      state.activeJobId = resp.job.id;
      setSelectedFile(null);
      if (fileInput) fileInput.value = "";
      $("prompt-input").value = "";
      progWrap.classList.add("hidden");
      showToast("Video yüklendi, canlı üretim başladı.", "ok");
      renderAll();
    } else {
      const msg = resp.error || `Video yüklenemedi (HTTP ${xhr.status}).`;
      errBox.textContent = msg;
      errBox.classList.remove("hidden");
      progWrap.classList.add("hidden");
      showToast(msg, "error");
    }
  };

  xhr.onerror = () => {
    submitBtn.disabled = false;
    progWrap.classList.add("hidden");
    errBox.textContent = "Yükleme sırasında ağ hatası oluştu.";
    errBox.classList.remove("hidden");
    showToast("Yükleme sırasında ağ hatası oluştu.", "error");
  };

  xhr.send(fd);
});

// ── Detail Modal ────────────────────────────────────────────────────────────

window.openDetailModal = async function (jobId) {
  state.modalJobId = jobId;
  state.modalVideoMode = "output";
  $("detail-modal").classList.remove("hidden");
  try {
    const data = await apiJson(`/api/jobs/${jobId}`);
    state.jobs.set(jobId, data.job);
    state.logs.set(jobId, data.logs || []);
    renderModalJob(data.job);
    renderModalLogs(jobId);
  } catch (err) {
    showToast(err.message, "error");
  }
};

function closeDetailModal() {
  state.modalJobId = null;
  const v = $("modal-video");
  v.pause();
  v.removeAttribute("src");
  v.removeAttribute("data-src");
  $("detail-modal").classList.add("hidden");
}

function updateModalPlayer(job) {
  const v = $("modal-video");
  const noVid = $("modal-no-video");
  const outBtn = $("show-output-video-btn");
  const srcBtn = $("show-source-video-btn");

  const useOutput = state.modalVideoMode === "output" && job.has_output;
  const url = useOutput ? job.output_url : job.source_url;
  outBtn.classList.toggle("active", state.modalVideoMode === "output");
  srcBtn.classList.toggle("active", state.modalVideoMode === "source");

  if (url) {
    noVid.classList.add("hidden");
    v.classList.remove("hidden");
    if (v.getAttribute("data-src") !== url) {
      v.setAttribute("data-src", url);
      v.src = url;
    }
  } else {
    v.pause();
    v.classList.add("hidden");
    noVid.classList.remove("hidden");
  }

  const dl = $("modal-download-link");
  if (job.has_output) {
    dl.href = job.download_url;
    dl.classList.remove("hidden");
  } else {
    dl.classList.add("hidden");
  }
}

window.copyScriptSummary = async function () {
  if (!state.modalJobId) return;
  const job = state.jobs.get(state.modalJobId);
  const sc = job?.script || {};
  const text = `${sc.title || ""}\n\n${(sc.hashtags || []).join(" ")}`.trim();
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Başlık ve etiketler panoya kopyalandı.", "ok");
  } catch {
    showToast("Kopyalama tarayıcı tarafından engellendi.", "error");
  }
};

function renderModalJob(job) {
  const meta = job.output_meta?.width ? job.output_meta : job.source_meta || {};
  const resText = meta.width ? `${meta.width}x${meta.height}` : job.aspect_ratio;
  const durText = meta.duration_sec ? `${meta.duration_sec} sn` : "";
  const sizeText = formatBytesMB(meta.size_bytes);

  $("modal-title").textContent = job.title || job.source_filename;
  $("modal-status-line").textContent = [
    `${STATUS_LABELS[job.status] || job.status} (%${job.progress || 0})`,
    resText,
    durText,
    sizeText,
  ]
    .filter(Boolean)
    .join(" · ");

  if (state.modalVideoMode === "output" && !job.has_output && job.has_source) {
    state.modalVideoMode = "source";
  }
  updateModalPlayer(job);

  const a = job.analysis || {};
  const palette = a.palette || job.source_meta?.palette || [];
  const framesHtml = (job.frames || [])
    .map((u) => `<img src="${u}" alt="Referans kare" loading="lazy" />`)
    .join("");
  const paletteHtml = palette
    .map(
      (hex) =>
        `<span class="swatch"><span class="swatch-dot" style="background:${escapeHtml(hex)}"></span>${escapeHtml(
          hex
        )}</span>`
    )
    .join("");

  $("tab-analysis").innerHTML = `
    <div class="info-block"><strong>Tespit Edilen Alan / Niş</strong><p>${escapeHtml(
      a.domain_topic || "-"
    )}</p></div>
    <div class="info-block"><strong>Referans Videodaki İçerik</strong><p>${escapeHtml(
      a.exact_subject || a.summary || "Analiz bekleniyor..."
    )}</p></div>
    <div class="info-block"><strong>Görsel Dil &amp; Format</strong><p>${escapeHtml(
      a.visual_format || a.visual_style || "-"
    )}</p></div>
    <div class="info-block"><strong>Viral Kanca &amp; Formül</strong><p>${escapeHtml(
      a.hook_strategy || "-"
    )}<br/><span style="color:var(--text-secondary)">${escapeHtml(a.viral_formula || "")}</span></p></div>
    <div class="info-block"><strong>Tempo &amp; Önerilen Özgün Yapı</strong><p>${escapeHtml(
      a.pacing_style || "-"
    )}<br/><span style="color:var(--text-secondary)">${escapeHtml(a.recommended_structure || "")}</span></p></div>
    ${paletteHtml ? `<div class="info-block"><strong>Renk Kimliği</strong><div class="palette-row">${paletteHtml}</div></div>` : ""}
    ${framesHtml ? `<div class="info-block"><strong>İncelenen Referans Kareler</strong><div class="frames-strip">${framesHtml}</div></div>` : ""}
  `;

  const sc = job.script || {};
  const scenesHtml = (sc.scenes || [])
    .map(
      (s, i) => `
      <div class="info-block">
        <strong>Sahne ${i + 1} · ${escapeHtml(s.on_screen_caption || "")}</strong>
        <p>${escapeHtml(s.narration || "")}</p>
      </div>`
    )
    .join("");
  $("tab-script").innerHTML = `
    <div class="info-block">
      <div class="info-block-head">
        <strong>Başlık, Seçilen Alt Konu &amp; Etiketler</strong>
        ${sc.title ? `<button class="btn-mini" type="button" onclick="copyScriptSummary()">Kopyala</button>` : ""}
      </div>
      <p>${escapeHtml(sc.title || "-")}${
    sc.sub_topic ? `<br/><span style="color:#a5b4fc">Alt konu: ${escapeHtml(sc.sub_topic)}</span>` : ""
  }<br/><span style="color:#67e8f9">${escapeHtml(
    (sc.hashtags || []).join(" ")
  )}</span></p>
    </div>
    ${scenesHtml || '<p class="muted-text">Henüz senaryo oluşturulmadı.</p>'}
  `;

  $("rerun-prompt").value = job.user_prompt || "";
  $("rerun-aspect").value = job.aspect_ratio || "9:16";
  $("rerun-voice").value = job.voice || "tr-TR-AhmetNeural";
}

function renderModalLogs(jobId) {
  const logs = state.logs.get(jobId) || [];
  $("tab-logs").innerHTML = `<div class="log-console" style="height:360px">${logs
    .map(
      (l) =>
        `<div class="log-line ${escapeHtml(l.level)}"><span class="log-time">[${formatTime(
          l.created_at
        )}]</span><span>${escapeHtml(l.message)}</span></div>`
    )
    .join("")}</div>`;
}

window.createVariation = async function (jobId) {
  try {
    const res = await apiJson(`/api/jobs/${jobId}/variation`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (res.job) {
      state.jobs.set(res.job.id, res.job);
      state.activeJobId = res.job.id;
      renderAll();
      showToast("Aynı referanstan tekrar etmeyen yeni varyasyon başlatıldı!", "ok");
    }
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.deleteJob = async function (jobId) {
  const job = state.jobs.get(jobId);
  const ok = await confirmDialog(
    "Videoyu Sil",
    `"${job?.title || jobId}" kaydı ve ilişkili tüm medya dosyaları kalıcı olarak silinsin mi?`,
    "Evet, Sil"
  );
  if (!ok) return;
  try {
    await apiJson(`/api/jobs/${jobId}`, { method: "DELETE" });
    state.jobs.delete(jobId);
    showToast("Video kaydı silindi.", "ok");
    renderAll();
  } catch (err) {
    showToast(err.message, "error");
  }
};

// ── Event Wiring ────────────────────────────────────────────────────────────

$("live-detail-btn").addEventListener("click", () => {
  if (state.activeJobId) openDetailModal(state.activeJobId);
});
$("close-detail-btn").addEventListener("click", closeDetailModal);
$("show-output-video-btn").addEventListener("click", () => {
  if (!state.modalJobId) return;
  state.modalVideoMode = "output";
  updateModalPlayer(state.jobs.get(state.modalJobId));
});
$("show-source-video-btn").addEventListener("click", () => {
  if (!state.modalJobId) return;
  state.modalVideoMode = "source";
  updateModalPlayer(state.jobs.get(state.modalJobId));
});

$("modal-variation-btn")?.addEventListener("click", async () => {
  if (!state.modalJobId) return;
  const targetId = state.modalJobId;
  closeDetailModal();
  await window.createVariation(targetId);
});

$("modal-retry-btn").addEventListener("click", () => {
  document.querySelector('[data-tab="rerun"]').click();
});

$("rerun-submit-btn").addEventListener("click", async () => {
  if (!state.modalJobId) return;
  const voice = $("rerun-voice").value;
  try {
    await apiJson(`/api/jobs/${state.modalJobId}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        user_prompt: $("rerun-prompt").value.trim(),
        aspect_ratio: $("rerun-aspect").value,
        voice,
        language: voice.startsWith("en-") ? "en" : "tr",
        mode: "auto",
      }),
    });
    showToast("Yeni ayarlarla üretim kuyruğa alındı.", "ok");
    closeDetailModal();
  } catch (err) {
    showToast(err.message, "error");
  }
});

$("search-input").addEventListener("input", (e) => {
  state.searchQuery = e.target.value || "";
  renderJobsGrid(getSortedJobs());
});

document.querySelectorAll(".filter-btn[data-filter]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".filter-btn[data-filter]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.filter = btn.dataset.filter;
    renderJobsGrid(getSortedJobs());
  });
});

document.querySelectorAll(".tab-btn[data-tab]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn[data-tab]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.tab;
    ["analysis", "script", "logs", "rerun"].forEach((t) => {
      $(`tab-${t}`).classList.toggle("hidden", t !== target);
    });
  });
});

// Close modals via Escape or clicking backdrop
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (!$("confirm-modal").classList.contains("hidden")) closeConfirm(false);
    else if (!$("detail-modal").classList.contains("hidden")) closeDetailModal();
    else if (!$("settings-modal").classList.contains("hidden")) $("settings-modal").classList.add("hidden");
  }
});

["detail-modal", "settings-modal", "confirm-modal"].forEach((id) => {
  $(id).addEventListener("click", (e) => {
    if (e.target === $(id)) {
      if (id === "detail-modal") closeDetailModal();
      else if (id === "settings-modal") $(id).classList.add("hidden");
      else closeConfirm(false);
    }
  });
});

// ── Settings & Logout ───────────────────────────────────────────────────────

function updateSettingsUI(settings) {
  state.settings = settings;
  $("api-key-banner")?.classList.toggle("hidden", Boolean(settings.has_gemini_key));
  $("engine-pill").textContent = settings.has_gemini_key
    ? `Gemini AI · ${settings.gemini_model}`
    : "API Anahtarı Gerekli";
  $("gemini-key-status").textContent = settings.has_gemini_key
    ? `Kayıtlı anahtar: ${settings.gemini_key_masked}`
    : "Henüz Gemini API anahtarı girilmedi (Gerçek video izleme için zorunlu).";
  if (settings.gemini_model) $("gemini-model-select").value = settings.gemini_model;
  if (settings.video_engine && $("video-engine-select")) {
    $("video-engine-select").value = settings.video_engine;
  }
  if (settings.veo_model && $("veo-model-select")) {
    $("veo-model-select").value = settings.veo_model;
  }
  $("ai-images-check").checked = settings.use_ai_images !== false;
}

async function openSettingsModal() {
  $("settings-modal").classList.remove("hidden");
  $("settings-feedback").classList.add("hidden");
  $("pw-feedback").classList.add("hidden");
  try {
    const me = await apiJson("/api/me");
    state.me = me;
    updateSettingsUI(me.settings || {});
    const localUrl = `${window.location.protocol}//localhost:${me.port}`;
    const lanUrl = `http://${me.lan_ip}:${me.port}`;
    $("server-info-box").innerHTML = `
      <div><strong>Yerel Link:</strong> ${escapeHtml(localUrl)}</div>
      <div><strong>Ağ (LAN) Linki:</strong> ${escapeHtml(lanUrl)}</div>
      <div><strong>Çalışma Süresi:</strong> ${me.uptime_sec} sn</div>
      <div><strong>Otomatik Başlatma:</strong> Watchdog + Windows Başlangıç servisi aktif</div>
    `;
  } catch (err) {
    showToast(err.message, "error");
  }
}

$("open-settings-btn").addEventListener("click", openSettingsModal);
$("banner-open-settings-btn")?.addEventListener("click", openSettingsModal);
$("engine-pill").addEventListener("click", openSettingsModal);
$("close-settings-btn").addEventListener("click", () => $("settings-modal").classList.add("hidden"));

$("test-gemini-btn").addEventListener("click", async () => {
  const fb = $("settings-feedback");
  fb.className = "feedback-msg";
  fb.textContent = "Bağlantı test ediliyor...";
  fb.classList.remove("hidden");
  try {
    const res = await apiJson("/api/settings/test-gemini", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ gemini_api_key: $("gemini-key-input").value.trim() }),
    });
    fb.className = "feedback-msg ok";
    fb.textContent = res.message;
  } catch (err) {
    fb.className = "feedback-msg error";
    fb.textContent = err.message;
  }
});

$("save-settings-btn").addEventListener("click", async () => {
  const fb = $("settings-feedback");
  try {
    const payload = {
      gemini_model: $("gemini-model-select").value,
      video_engine: $("video-engine-select")?.value || "auto",
      veo_model: $("veo-model-select")?.value || "veo-2.0-generate-001",
      use_ai_images: $("ai-images-check").checked,
    };
    const keyVal = $("gemini-key-input").value.trim();
    if (keyVal) payload.gemini_api_key = keyVal;
    const res = await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("gemini-key-input").value = "";
    updateSettingsUI(res.settings || {});
    fb.className = "feedback-msg ok";
    fb.textContent = "Ayarlar kaydedildi.";
    fb.classList.remove("hidden");
    showToast("Ayarlar güncellendi.", "ok");
  } catch (err) {
    fb.className = "feedback-msg error";
    fb.textContent = err.message;
    fb.classList.remove("hidden");
  }
});

$("change-pw-btn").addEventListener("click", async () => {
  const fb = $("pw-feedback");
  try {
    const res = await apiJson("/api/settings/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        current_password: $("cur-pw-input").value,
        new_password: $("new-pw-input").value,
      }),
    });
    $("cur-pw-input").value = "";
    $("new-pw-input").value = "";
    fb.className = "feedback-msg ok";
    fb.textContent = res.message;
    fb.classList.remove("hidden");
    showToast("Panel şifresi güncellendi.", "ok");
  } catch (err) {
    fb.className = "feedback-msg error";
    fb.textContent = err.message;
    fb.classList.remove("hidden");
  }
});

$("logout-btn").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST" });
  window.location.href = "/login";
});

connectSSE();
