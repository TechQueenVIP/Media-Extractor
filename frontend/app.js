let currentMediaData = null;
let jobActive = false;

const $ = (id) => document.getElementById(id);
const IS_LOCAL = /^(localhost|127\.0\.0\.1|\[::1\])$/i.test(window.location.hostname);
const API_BASE = IS_LOCAL ? '' : String(window.UME_API_BASE || '').replace(/\/+$/, '');

function apiUrl(path) {
  if (/^https?:\/\//i.test(path)) return path;
  return `${API_BASE}${path}`;
}

const ICONS = {
  external: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>',
  film: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m10 9 5 3-5 3V9Z"/></svg>'
};

const STAGE_LABELS = {
  INITIALIZING: 'Starting',
  RESOLVING_STREAMS: 'Resolving streams',
  DOWNLOADING: 'Downloading',
  PROCESSING: 'Processing',
  TAGGING_METADATA: 'Tagging file',
  COMPLETE: 'Complete',
  FAILED: 'Failed'
};

function formatTime(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const secs = s % 60;
  return `${hrs.toString().padStart(2, '0')}:${mins.toString().padStart(2, '0')}:${secs.toString().padStart(2, '0')}`;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
}

function describeError(err) {
  const msg = String(err?.message || err || '');
  if (/failed to fetch|networkerror|load failed/i.test(msg)) {
    return 'Cannot reach the server. It may be offline or starting up — try again in a moment.';
  }
  return msg || 'Something went wrong.';
}

function showLookupError(message) {
  const el = $('lookupError');
  el.textContent = message || 'Could not inspect that link.';
  el.classList.remove('hidden');
}

function clearLookupError() {
  $('lookupError').classList.add('hidden');
  $('lookupError').textContent = '';
}

function setBusy(busy) {
  jobActive = busy;
  document.querySelectorAll('#videoOptions .tile, .tile[data-type="audio"]').forEach((btn) => {
    btn.disabled = busy;
  });
}

window.addEventListener('focus', async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (text && text.includes('youtu') && !$('urlInput').value) {
      $('urlInput').value = text;
      inspectUrl(text);
    }
  } catch (_) {}
});

$('pasteBtn').addEventListener('click', async () => {
  try {
    const text = await navigator.clipboard.readText();
    $('urlInput').value = text;
    inspectUrl(text);
  } catch (err) {
    showLookupError('Clipboard permission was denied. Paste the link manually.');
  }
});

$('inspectBtn').addEventListener('click', () => {
  const url = $('urlInput').value.trim();
  if (url) inspectUrl(url);
});

$('urlInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    const url = e.target.value.trim();
    if (url) inspectUrl(url);
  }
});

async function inspectUrl(url) {
  const spinner = $('inspectSpinner');
  const btn = $('inspectBtn');
  clearLookupError();
  spinner.classList.remove('hidden');
  btn.disabled = true;

  try {
    const res = await fetch(apiUrl('/api/v1/extract'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url })
    });
    if (!res.ok) {
      let detail = 'Failed to inspect link';
      try { detail = (await res.json()).detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    currentMediaData = await res.json();
    renderMediaView(currentMediaData);
  } catch (err) {
    showLookupError(describeError(err));
  } finally {
    spinner.classList.add('hidden');
    btn.disabled = false;
  }
}

function renderMediaView(data) {
  $('mediaCard').classList.remove('hidden');
  $('lookupError').classList.add('hidden');

  const thumb = $('mediaThumbnail');
  const thumbWrap = thumb.closest('.thumb-wrap');
  if (data.thumbnail) {
    thumb.src = data.thumbnail;
    thumb.style.visibility = 'visible';
    thumbWrap.style.display = '';
  } else {
    thumb.removeAttribute('src');
    thumb.style.visibility = 'hidden';
    thumbWrap.style.display = 'none';
  }

  $('mediaTitle').textContent = data.title || 'Untitled media';
  $('mediaAuthor').textContent = data.uploader || 'Unknown creator';
  const duration = Number(data.duration) || 0;
  $('mediaDuration').textContent = duration > 0 ? formatTime(duration) : '—';

  // Trim controls
  const trimToggle = $('trimToggle');
  const trimSliders = $('trimSliders');
  const startRange = $('startRange');
  const endRange = $('endRange');
  const maxSeconds = Math.max(1, Math.floor(duration) || 1);
  trimToggle.checked = false;
  trimSliders.classList.add('hidden');
  startRange.max = maxSeconds;
  endRange.max = maxSeconds;
  startRange.value = 0;
  endRange.value = maxSeconds;
  updateTrimLabels();

  trimToggle.onchange = () => {
    trimSliders.classList.toggle('hidden', !trimToggle.checked);
  };
  startRange.oninput = () => {
    if (parseInt(startRange.value, 10) >= parseInt(endRange.value, 10)) {
      startRange.value = Math.max(0, parseInt(endRange.value, 10) - 1);
    }
    updateTrimLabels();
  };
  endRange.oninput = () => {
    if (parseInt(endRange.value, 10) <= parseInt(startRange.value, 10)) {
      endRange.value = Math.min(maxSeconds, parseInt(startRange.value, 10) + 1);
    }
    updateTrimLabels();
  };

  // Reset job state
  $('progressContainer').classList.add('hidden');
  $('progressContainer').classList.remove('is-failed', 'is-complete');
  $('downloadContainer').classList.add('hidden');
  setBusy(false);

  // Video options
  const videoContainer = $('videoOptions');
  videoContainer.innerHTML = '';

  const direct = Array.isArray(data.direct_video) ? data.direct_video : [];
  const muxed = Array.isArray(data.muxed_video) ? data.muxed_video : [];

  direct.forEach((v) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tile tile--direct';
    btn.title = 'Opens the direct stream in a new tab';
    btn.innerHTML = `
      <span class="tile-icon" aria-hidden="true">${ICONS.external}</span>
      <span class="tile-text">
        <span class="tile-title">${escapeHtml(v.resolution || 'Video')} · Direct</span>
        <span class="tile-sub">Opens stream</span>
      </span>`;
    btn.addEventListener('click', () => window.open(v.direct_url, '_blank', 'noopener'));
    videoContainer.appendChild(btn);
  });

  muxed.forEach((v) => {
    const res = v.resolution;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tile';
    btn.title = `Download ${res} MP4`;
    btn.innerHTML = `
      <span class="tile-icon" aria-hidden="true">${ICONS.film}</span>
      <span class="tile-text">
        <span class="tile-title">${escapeHtml(res)} · MP4</span>
        <span class="tile-sub">${res === '2160p' ? '4K · muxed' : res === '1080p' ? 'Full HD · muxed' : 'Video · muxed'}</span>
      </span>`;
    btn.addEventListener('click', () => triggerJob({ target_format: 'mp4', resolution: res }));
    videoContainer.appendChild(btn);
  });

  if (!direct.length && !muxed.length) {
    const empty = document.createElement('p');
    empty.className = 'tile-empty';
    empty.textContent = 'No video formats found';
    videoContainer.appendChild(empty);
  }
}

function updateTrimLabels() {
  $('lblStart').textContent = formatTime($('startRange').value);
  $('lblEnd').textContent = formatTime($('endRange').value);
}

document.querySelectorAll('.tile[data-type="audio"]').forEach((btn) => {
  btn.addEventListener('click', () => triggerJob({
    target_format: btn.dataset.format,
    bitrate: btn.dataset.bitrate || '320k'
  }));
});

async function triggerJob(options) {
  if (jobActive || !currentMediaData) return;

  const trimEnabled = $('trimToggle').checked;
  const targetFormat = options.target_format || 'mp3';
  const payload = {
    url: $('urlInput').value.trim(),
    target_format: targetFormat,
    bitrate: options.bitrate || '320k',
    resolution: options.resolution || null,
    title: currentMediaData.title || 'Media',
    artist: currentMediaData.uploader || 'Artist',
    thumbnail: currentMediaData.thumbnail || null,
    trim: {
      enabled: trimEnabled,
      start: trimEnabled ? formatTime($('startRange').value) : null,
      end: trimEnabled ? formatTime($('endRange').value) : null
    }
  };

  const progressContainer = $('progressContainer');
  const downloadContainer = $('downloadContainer');
  const stage = $('progressStage');
  const percent = $('progressPercent');
  const bar = $('progressBar');
  const progressError = $('progressError');

  downloadContainer.classList.add('hidden');
  progressContainer.classList.remove('hidden', 'is-failed', 'is-complete');
  progressError.classList.add('hidden');
  progressError.textContent = '';
  stage.textContent = STAGE_LABELS.INITIALIZING;
  percent.textContent = '0%';
  bar.style.width = '0%';
  $('resultMeta').textContent = 'Your download is prepared';
  setBusy(true);

  try {
    const res = await fetch(apiUrl('/api/v1/jobs'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!res.ok) {
      let detail = 'Failed to start job';
      try { detail = (await res.json()).detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    const { job_id } = await res.json();
    listenToEvents(job_id);
  } catch (err) {
    setBusy(false);
    showJobFailure(describeError(err));
  }
}

function showJobFailure(message) {
  const progressContainer = $('progressContainer');
  const errorEl = $('progressError');
  $('downloadContainer').classList.add('hidden');
  progressContainer.classList.remove('hidden', 'is-complete');
  progressContainer.classList.add('is-failed');
  $('progressStage').textContent = STAGE_LABELS.FAILED;
  $('progressPercent').textContent = '0%';
  $('progressBar').style.width = '0%';
  const msg = message || 'Something went wrong.';
  errorEl.textContent = msg;
  errorEl.title = msg;
  errorEl.classList.remove('hidden');
}

function listenToEvents(jobId) {
  const evtSource = new EventSource(apiUrl(`/api/v1/jobs/${jobId}/events`));
  const progressContainer = $('progressContainer');
  const stage = $('progressStage');
  const percent = $('progressPercent');
  const bar = $('progressBar');
  const downloadContainer = $('downloadContainer');
  const finalBtn = $('finalDownloadBtn');

  let finished = false;

  const handleEvent = (e) => {
    let data;
    try { data = JSON.parse(e.data); } catch (_) { return; }
    const stageName = data.stage || '';
    const pct = Number.isFinite(Number(data.percent)) ? Number(data.percent) : 0;
    stage.textContent = STAGE_LABELS[stageName] || stageName.replaceAll('_', ' ').toLowerCase();
    percent.textContent = `${pct}%`;
    bar.style.width = `${pct}%`;

    if (stageName === 'COMPLETE') {
      finished = true;
      evtSource.close();
      progressContainer.classList.remove('is-failed');
      progressContainer.classList.add('is-complete');
      downloadContainer.classList.remove('hidden');
      finalBtn.href = apiUrl(data.download_url);
      finalBtn.setAttribute('download', '');
      setBusy(false);
    } else if (stageName === 'FAILED') {
      finished = true;
      evtSource.close();
      setBusy(false);
      showJobFailure(data.error || 'Something went wrong.');
    }
  };

  evtSource.onmessage = handleEvent;
  evtSource.addEventListener('progress', handleEvent);

  evtSource.onerror = () => {
    evtSource.close();
    if (!finished) {
      setBusy(false);
      showJobFailure('Connection lost. Please try again.');
    }
  };
}
