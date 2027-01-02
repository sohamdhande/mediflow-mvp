const $ = (id) => document.getElementById(id);

const state = {
  photos: [], // queued local files before session upload
  session: null, // active persisted ScanSession
  selectedGroupId: null,
  selectedPhotoId: null,
  photoVariant: 'enhanced',
  templates: [],
  activeTemplateId: null,
  suppliers: [],
  layouts: [],
  layoutChoices: [],
  gridScanTouched: false,
  editingItemId: null, // null when adding a new item
  editingSupplierId: null,
  maxPages: 40,
  maxFileBytes: 12 * 1024 * 1024,
  maxTotalBytes: 180 * 1024 * 1024,
  historyOffset: 0,
  historySeq: 0,
  username: null,
  isAdmin: false,
  persistentStorage: false,
  processing: null,
  uploading: false,
  evidenceSeq: 0,
  headerDrafts: new Map(),
  imagesPerRequest: 3,
  cameraStream: null,
  cameraFacing: 'environment',
  cameraPermission: 'unknown',
  deferredInstallPrompt: null,
};

const FIELDS = [
  ['blank', 'Leave blank'],
  ['header.supplier_name', 'Invoice · Supplier name'],
  ['header.supplier_gstin', 'Invoice · Supplier GSTIN'],
  ['header.invoice_number', 'Invoice · Invoice number'],
  ['header.invoice_date', 'Invoice · Invoice date'],
  ['header.due_date', 'Invoice · Payment due date'],
  ['header.buyer_name', 'Invoice · Buyer / company name'],
  ['header.buyer_gstin', 'Invoice · Buyer GSTIN'],
  ['header.buyer_code', 'Invoice · Customer code'],
  ['header.place_of_supply', 'Invoice · Place of supply'],
  ['header.order_number', 'Invoice · Order number'],
  ['header.irn', 'Invoice · IRN'],
  ['header.taxable_total', 'Invoice · Taxable total'],
  ['header.cgst_total', 'Invoice · CGST total'],
  ['header.sgst_total', 'Invoice · SGST total'],
  ['header.igst_total', 'Invoice · IGST total'],
  ['header.round_off', 'Invoice · Round off'],
  ['header.invoice_total', 'Invoice · Total invoice amount'],
  ['item.row_number', 'Medicine · Printed serial'],
  ['item.material_code', 'Medicine · Material / item code'],
  ['item.item_name', 'Medicine · Item name'],
  ['item.hsn_code', 'Medicine · HSN code'],
  ['item.pack', 'Medicine · Pack'],
  ['item.batch_number', 'Medicine · Batch number'],
  ['item.manufacturing_date', 'Medicine · Manufacturing date'],
  ['item.expiry_date', 'Medicine · Expiry date'],
  ['item.mrp', 'Medicine · MRP'],
  ['item.ptr', 'Medicine · PTR'],
  ['item.pts', 'Medicine · PTS'],
  ['item.purchase_rate', 'Medicine · Purchase rate'],
  ['item.billing_rate', 'Medicine · Billing rate'],
  ['item.discount_percent', 'Medicine · Discount %'],
  ['item.discount_amount', 'Medicine · Discount amount'],
  ['item.paid_quantity', 'Medicine · Paid quantity'],
  ['item.bonus_quantity', 'Medicine · Bonus quantity'],
  ['item.invoice_quantity', 'Medicine · Printed invoice quantity'],
  ['item.taxable_value', 'Medicine · Taxable value'],
  ['item.cgst_rate', 'Medicine · CGST rate'],
  ['item.cgst_amount', 'Medicine · CGST amount'],
  ['item.sgst_rate', 'Medicine · SGST rate'],
  ['item.sgst_amount', 'Medicine · SGST amount'],
  ['item.igst_rate', 'Medicine · IGST rate'],
  ['item.igst_amount', 'Medicine · IGST amount'],
  ['item.net_amount', 'Medicine · Net amount'],
  ['item.manufacturer_name', 'Medicine · Manufacturer name'],
  ['system.sequence', 'System · Generated serial number'],
  ['constant.value', 'Fixed value entered below'],
];

const HEADER_FIELDS = [
  ['supplier_name', 'Supplier name'], ['supplier_gstin', 'Supplier GSTIN'],
  ['invoice_number', 'Invoice number'], ['invoice_date', 'Invoice date'],
  ['due_date', 'Payment due date'], ['buyer_name', 'Buyer / company name'],
  ['buyer_gstin', 'Buyer GSTIN'], ['buyer_code', 'Customer code'],
  ['place_of_supply', 'Place of supply'], ['order_number', 'Order number'],
  ['taxable_total', 'Taxable total'], ['cgst_total', 'CGST total'],
  ['sgst_total', 'SGST total'], ['igst_total', 'IGST total'],
  ['round_off', 'Round off'], ['invoice_total', 'Invoice total'],
];

const ITEM_FIELDS = [
  ['source_page', 'Source page'], ['material_code', 'Material code'],
  ['item_name', 'Medicine name'], ['hsn_code', 'HSN code'],
  ['pack', 'Pack'], ['manufacturer_name', 'Manufacturer'],
  ['batch_number', 'Batch number'], ['manufacturing_date', 'Mfg date'],
  ['expiry_date', 'Expiry date'], ['mrp', 'MRP'], ['ptr', 'PTR'], ['pts', 'PTS'],
  ['purchase_rate', 'Purchase rate'], ['billing_rate', 'Billing rate'],
  ['discount_percent', 'Discount %'], ['discount_amount', 'Discount amount'],
  ['invoice_quantity', 'Printed qty'], ['paid_quantity', 'Paid qty'],
  ['bonus_quantity', 'Bonus qty'], ['taxable_value', 'Taxable value'],
  ['cgst_rate', 'CGST rate'], ['cgst_amount', 'CGST amt'],
  ['sgst_rate', 'SGST rate'], ['sgst_amount', 'SGST amt'],
  ['igst_rate', 'IGST rate'], ['igst_amount', 'IGST amt'],
  ['net_amount', 'Net amount'],
];

function toast(message, duration = 3500) {
  const el = $('toast');
  el.textContent = message;
  el.classList.add('show');
  window.clearTimeout(toast.timer);
  toast.timer = window.setTimeout(() => el.classList.remove('show'), duration);
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

async function apiFetch(url, options = {}, timeoutMs = 95000) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  let res;
  try {
    res = await fetch(url, {...options, signal: controller.signal});
  } catch (err) {
    if (err?.name === 'AbortError') {
      throw new Error('Request timed out. Check Scan history to see if it finished, or try again with fewer pages.');
    }
    throw err;
  } finally {
    window.clearTimeout(timer);
  }
  if (res.status === 401) {
    window.location.replace('/login');
    throw new Error('Authentication required.');
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch {}
  if (!res.ok) {
    const detail = Array.isArray(data?.detail) ? data.detail.map(e => e.msg).join(' ') : data?.detail;
    const error = new Error(detail || text.trim() || `Request failed (HTTP ${res.status}).`);
    error.status = res.status;
    throw error;
  }
  const method = String(options.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD' && state.username && window.MediFlowVault) {
    const skip = /^\/api\/(sync|auth)\//.test(url) || /\/(preview-export|ocr-results|process)(\?|$)/.test(url);
    if (!skip) window.MediFlowVault.scheduleSave(state.username, apiFetch, updateVaultStatus);
  }
  return data;
}

function statusTagClass(status) {
  if (status === 'verified' || status === 'approved' || status === 'exported' || status === 'succeeded') return 'tag-green';
  if (status === 'error' || status === 'failed') return 'tag-red';
  return 'tag-amber';
}

// --- Navigation & Mode UI ---

function navigate(view) {
  document.querySelectorAll('.view').forEach((el) => el.classList.toggle('active', el.id === `view-${view}`));
  document.querySelectorAll('.nav-item, .mobile-nav-item[data-view]').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  const titles = {scan: 'New scan', history: 'Scan history', suppliers: 'Supplier profiles', template: 'CSV templates'};
  $('crumbCurrent').textContent = titles[view] || 'Scanner';
  $('sidebar').classList.remove('open');
  if (view === 'history') loadHistory(0);
  if (view === 'suppliers') { loadSuppliers(); loadLayouts(); }
  if (view === 'template') loadTemplates();
  window.scrollTo({top: 0, behavior: 'smooth'});
}

function isStandalonePWA() {
  return window.matchMedia?.('(display-mode: standalone)').matches || window.navigator.standalone === true;
}

function isTouchDevice() {
  return window.matchMedia?.('(pointer: coarse)').matches || /Mobi|Android|iPhone|iPad/i.test(navigator.userAgent);
}

function isCameraMode() {
  return isStandalonePWA() || isTouchDevice();
}

function applyModeUI() {
  const mobileOrPwa = isCameraMode();
  document.body.classList.toggle('mode-pwa', mobileOrPwa);
  document.body.classList.toggle('mode-desktop', !mobileOrPwa);
  const title = $('uploadZoneTitle');
  const desc = $('uploadZoneDesc');
  const camBtn = $('cameraBtn');
  const galBtn = $('galleryBtn');
  const pill = $('cameraStatusPill');
  if (mobileOrPwa) {
    if (title) title.textContent = 'Add bill photos';
    if (desc) desc.textContent = 'JPG, PNG or WEBP · Multiple bills split automatically.';
    if (camBtn) { camBtn.classList.add('button-primary'); camBtn.classList.remove('button-secondary'); }
    if (galBtn) { galBtn.classList.add('button-secondary'); galBtn.classList.remove('button-primary'); galBtn.textContent = 'Gallery'; }
    if (pill) pill.hidden = false;
  } else {
    if (title) title.textContent = 'Drop images or choose a folder';
    if (desc) desc.textContent = 'JPG, PNG or WEBP · Bills split automatically.';
    if (camBtn) { camBtn.classList.remove('button-primary'); camBtn.classList.add('button-secondary'); }
    if (galBtn) { galBtn.classList.remove('button-secondary'); galBtn.classList.add('button-primary'); galBtn.textContent = '＋ Choose files'; }
    if (pill) pill.hidden = true;
  }
}

// --- Camera permission & live viewfinder ---

function updateCameraStatusUI() {
  const pill = $('cameraStatusPill');
  const text = $('cameraStatusText');
  if (!pill || !text) return;
  pill.classList.remove('ready', 'denied');
  if (state.cameraPermission === 'granted') { pill.classList.add('ready'); text.textContent = 'Camera ready'; }
  else if (state.cameraPermission === 'denied') { pill.classList.add('denied'); text.textContent = 'Camera blocked'; }
  else if (state.cameraPermission === 'unavailable') { text.textContent = 'Upload mode'; }
  else { text.textContent = 'Enable camera'; }
}

async function detectCameraPermission() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    state.cameraPermission = 'unavailable'; updateCameraStatusUI(); return;
  }
  if (navigator.permissions?.query) {
    try {
      const s = await navigator.permissions.query({name: 'camera'});
      state.cameraPermission = s.state;
      s.onchange = () => { state.cameraPermission = s.state; updateCameraStatusUI(); };
      updateCameraStatusUI(); return;
    } catch {}
  }
  state.cameraPermission = localStorage.getItem('mediflow_camera_granted') === '1' ? 'granted' : 'prompt';
  updateCameraStatusUI();
}

function showCameraPermissionModal(msg = '') {
  const errEl = $('cameraPermError');
  errEl.textContent = msg; errEl.hidden = !msg;
  $('cameraPermissionModal').hidden = false;
}

function hideCameraPermissionModal() { $('cameraPermissionModal').hidden = true; }

async function requestCameraPermission() {
  if (!navigator.mediaDevices?.getUserMedia) {
    state.cameraPermission = 'unavailable'; updateCameraStatusUI(); hideCameraPermissionModal(); return false;
  }
  const btn = $('enableCameraBtn'); btn.disabled = true; btn.textContent = 'Requesting access…';
  try {
    const stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: state.cameraFacing}}, audio: false});
    stream.getTracks().forEach((t) => t.stop());
    state.cameraPermission = 'granted';
    localStorage.setItem('mediflow_camera_granted', '1');
    sessionStorage.setItem('mediflow_camera_prompted', '1');
    updateCameraStatusUI(); hideCameraPermissionModal();
    toast('Camera enabled.');
    return true;
  } catch (err) {
    const denied = err?.name === 'NotAllowedError' || err?.name === 'PermissionDeniedError';
    state.cameraPermission = denied ? 'denied' : 'unavailable'; updateCameraStatusUI();
    showCameraPermissionModal(denied ? 'Camera blocked. Re-enable it in browser settings, or upload files.' : 'No camera detected. Use gallery/upload instead.');
    return false;
  } finally {
    btn.disabled = false; btn.textContent = 'Enable camera';
  }
}

function stopCameraStream() {
  if (state.cameraStream) { state.cameraStream.getTracks().forEach((t) => t.stop()); state.cameraStream = null; }
  const v = $('cameraVideo'); if (v) v.srcObject = null;
}

function openNativeCamera() {
  if (state.uploading || $('capturePhotoBtn').disabled) return;
  if (state.photos.length >= state.maxPages) return toast(`Maximum ${state.maxPages} pages per session.`);
  $('cameraInput').click();
}

async function openCameraViewfinder() {
  if (state.uploading) return;
  if (state.photos.length >= state.maxPages) return toast(`Maximum ${state.maxPages} pages per session.`);
  if (!navigator.mediaDevices?.getUserMedia) return openNativeCamera();
  stopCameraStream();
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: {
        facingMode: {ideal: state.cameraFacing},
        width: {ideal: 4096},
        height: {ideal: 3072},
      },
      audio: false,
    });
    if (state.uploading) { stream.getTracks().forEach(t=>t.stop()); return; }
    const track = stream.getVideoTracks()[0];
    // Ask hardware camera for continuous autofocus, exposure & white balance when supported.
    if (track?.getCapabilities && track?.applyConstraints) {
      const caps = track.getCapabilities();
      const adv = {};
      if (caps.focusMode?.includes?.('continuous')) adv.focusMode = 'continuous';
      if (caps.exposureMode?.includes?.('continuous')) adv.exposureMode = 'continuous';
      if (caps.whiteBalanceMode?.includes?.('continuous')) adv.whiteBalanceMode = 'continuous';
      if (Object.keys(adv).length) track.applyConstraints({advanced: [adv]}).catch(() => {});
    }
    state.cameraStream = stream;
    state.cameraPermission = 'granted'; localStorage.setItem('mediflow_camera_granted', '1'); updateCameraStatusUI();
    $('cameraVideo').srcObject = stream;
    $('cameraPageBadge').textContent = `${state.photos.length} / ${state.maxPages}`;
    $('cameraModal').hidden = false;
  } catch (err) {
    const denied = err?.name === 'NotAllowedError' || err?.name === 'PermissionDeniedError';
    if (denied) showCameraPermissionModal('Camera blocked. Allow permission in browser settings or upload files.');
    else openNativeCamera();
  }
}

function closeCameraViewfinder() { stopCameraStream(); $('cameraModal').hidden = true; }

async function focusCameraAt(event) {
  const track = state.cameraStream?.getVideoTracks?.()[0];
  if (!track?.getCapabilities || !track?.applyConstraints) return;
  const video = $('cameraVideo');
  const rect = video.getBoundingClientRect();
  const x = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
  const y = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
  const caps = track.getCapabilities();
  const adv = {};
  if (caps.pointsOfInterest) adv.pointsOfInterest = [{x, y}];
  if (caps.focusMode?.includes?.('single-shot')) adv.focusMode = 'single-shot';
  else if (caps.focusMode?.includes?.('continuous')) adv.focusMode = 'continuous';
  if (Object.keys(adv).length) {
    try { await track.applyConstraints({advanced: [adv]}); toast('Focused', 900); } catch {}
  }
}

async function captureFromViewfinder() {
  if (state.uploading || $('capturePhotoBtn').disabled) return;
  if (state.photos.length >= state.maxPages) return toast(`Maximum ${state.maxPages} pages.`);
  const video = $('cameraVideo');
  const track = state.cameraStream?.getVideoTracks?.()[0];
  const flash = $('cameraFlash');
  const shutterBtn = $('capturePhotoBtn');
  if (shutterBtn) shutterBtn.disabled = true;
  flash.classList.remove('active'); void flash.offsetWidth; flash.classList.add('active');

  const pushBlob = (blob, label) => {
    if (state.uploading) return;
    if (!blob) return toast('Capture failed. Try again or choose a photo.');
    if (blob.type && !['image/jpeg','image/png','image/webp'].includes(blob.type)) {
      return toast('This camera format is unsupported. Choose a JPG, PNG or WEBP photo.');
    }
    const error = queueError([...state.photos.map(p => p.file), blob]);
    if (error) return toast(error);
    const n = state.photos.length + 1;
    state.photos.push({file: new File([blob], `invoice-page-${n}.jpg`, {type: blob.type || 'image/jpeg'}), url: URL.createObjectURL(blob)});
    renderPhotos();
    $('cameraPageBadge').textContent = `${state.photos.length} / ${state.maxPages}`;
    toast(`Captured page ${n} (${label}).`, 1800);
  };

  try {
    // 1. Prefer hardware ImageCapture.takePhoto() for TRUE full-resolution camera-app clarity!
    if (typeof window.ImageCapture === 'function' && track) {
      try {
        const ic = new window.ImageCapture(track);
        const caps = ic.getPhotoCapabilities ? await ic.getPhotoCapabilities().catch(() => null) : null;
        const opts = {};
        if (caps?.imageWidth?.max) opts.imageWidth = caps.imageWidth.max;
        if (caps?.imageHeight?.max) opts.imageHeight = caps.imageHeight.max;
        const blob = await ic.takePhoto(opts);
        pushBlob(blob, 'full sensor HD');
        return;
      } catch {}
    }

    // 2. Fallback: highest-resolution video frame at JPEG quality 0.95 (no blurry 0.90 compression).
    if (!video.videoWidth) return toast('Wait until the camera preview is ready.');
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
    await new Promise((resolve) => {
      canvas.toBlob((blob) => {
        pushBlob(blob, `${canvas.width}×${canvas.height}`);
        resolve();
      }, 'image/jpeg', 0.95);
    });
  } finally {
    if (shutterBtn) shutterBtn.disabled = false;
  }
}

// --- Upload Queue ---

function queueError(files) {
  if (files.length > state.maxPages) return `Maximum ${state.maxPages} pages.`;
  const bad = files.find(f => !f.size || f.size > state.maxFileBytes);
  if (bad) return `${bad.name || 'Photo'} must be nonempty and at most ${formatBytes(state.maxFileBytes)}.`;
  if (files.reduce((sum,f) => sum + f.size, 0) > state.maxTotalBytes) return `Upload limit is ${formatBytes(state.maxTotalBytes)} per scan.`;
  return null;
}

function addPhotos(files) {
  if (state.uploading) return toast('Wait for this scan to finish.');
  const incoming = [...files];
  const accepted = incoming.filter((f) => ['image/jpeg','image/png','image/webp'].includes(f.type) || /\.(jpe?g|png|webp)$/i.test(f.name || ''));
  if (accepted.length !== incoming.length) toast('Only JPG, PNG and WEBP photographs are supported.');
  if (accepted.length > 1) {
    accepted.sort((a, b) => (a.webkitRelativePath || a.name || '').localeCompare(b.webkitRelativePath || b.name || '', undefined, {numeric: true, sensitivity: 'base'}));
  }
  let added = 0;
  let warning = accepted.length !== incoming.length ? 'Unsupported photos skipped.' : '';
  for (const file of accepted) {
    const error = queueError([...state.photos.map(p => p.file), file]);
    if (error) { warning = error; continue; }
    state.photos.push({file, url: URL.createObjectURL(file)});
    added += 1;
  }
  renderPhotos();
  if (added || warning) toast(`Added ${added} page${added === 1 ? '' : 's'}. ${warning}`);
}

function renderPhotos() {
  const count = state.photos.length;
  $('photoCounter').textContent = `${count} / ${state.maxPages} pages`;
  $('photoList').innerHTML = state.photos.map((p, i) => `
    <div class="photo-card">
      <img src="${p.url}" alt="Page ${i+1}">
      <div class="photo-controls">
        <button class="move-photo" aria-label="Move page ${i+1} earlier" data-move-photo="${i}" data-direction="-1" ${i === 0 ? 'disabled' : ''}>↑</button>
        <button class="move-photo" aria-label="Move page ${i+1} later" data-move-photo="${i}" data-direction="1" ${i === count-1 ? 'disabled' : ''}>↓</button>
        <button class="remove-photo" aria-label="Remove page ${i+1}" data-remove-photo="${i}">×</button>
      </div>
      <div class="photo-label">Page ${i+1} · ${escapeHtml(p.file.name)}</div>
    </div>`).join('');
  $('clearPhotos').disabled = count === 0 || state.uploading;
  $('photoList').inert = state.uploading;
  $('extractBtn').disabled = Boolean(state.processing) || state.uploading || ocrInstalling || count === 0;
  $('uploadOnlyBtn').disabled = Boolean(state.processing) || state.uploading || ocrInstalling || count === 0;
  $('extractHint').textContent = count ? `${count} photo${count === 1 ? '' : 's'} queued. Invoices from different suppliers will be separated automatically.` : 'Upload at least one photograph to begin.';
  $('step1').classList.toggle('done', count > 0 || Boolean(state.session));
}

// --- On-Device PaddleOCR Module (lazy-loaded) ---
let paddleMod = null;
let paddleVersion = null;
let loadingPaddle = null;
let ocrInstalling = false;
let setupController = null;

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

async function loadPaddleModule({refresh = false} = {}) {
  if (paddleMod && !refresh) return paddleMod;
  if (!loadingPaddle) {
    loadingPaddle = (async () => {
      // A cached, unversioned client can still point to a previous worker.
      const {version} = await apiFetch('/static/ocr-dist/runtime.json', {cache:'no-store'}, 15000);
      if (typeof version !== 'string' || !/^[0-9a-f]{16}$/.test(version)) {
        throw Error('Invalid OCR runtime version. Rebuild the OCR assets.');
      }
      if (paddleMod && paddleVersion === version) return paddleMod;
      const mod = await import(`/static/ocr-dist/paddle-client-${version}.js`);
      await paddleMod?.disposeOcrWorker();
      paddleVersion = version;
      paddleMod = mod;
      return mod;
    })().finally(() => { loadingPaddle = null; });
  }
  return loadingPaddle;
}

function isOcrPolicyError(message) {
  return /unsafe-eval|content security policy|code generation from strings/i.test(message || '');
}

function renderOcrStatus(status, errMsg = null) {
  const badge = $('ocrEngineBadge');
  const desc = $('ocrEngineDesc');
  const meta = $('ocrEngineMeta');
  const dlBtn = $('ocrDownloadBtn');
  const retryInitBtn = $('ocrRetryInitBtn');
  const chkBtn = $('ocrCheckUpdateBtn');
  const reBtn = $('ocrReinstallBtn');
  const delBtn = $('ocrDeleteBtn');
  const errEl = $('ocrEngineError');
  if (!badge) return;

  const rawError = errMsg || status?.initError || null;
  const policyBlocked = isOcrPolicyError(rawError);
  const displayErr = policyBlocked
    ? `Browser policy blocked OCR runtime ${paddleVersion || 'unknown'}. Retry to check for an update, or skip device OCR for this scan.`
    : rawError;
  $('ocrSettings').open = Boolean(displayErr || !status?.installed || status?.updateAvailable || status?.state === 'prediction_failed');
  errEl.hidden = !displayErr;
  if (retryInitBtn) retryInitBtn.textContent = policyBlocked ? 'Check for update and retry' : 'Retry initialization';
  if (displayErr) errEl.textContent = displayErr;

  if (!status) {
    badge.className = 'ocr-badge err';
    badge.textContent = 'Unavailable';
    dlBtn.hidden = false;
    dlBtn.textContent = 'Reload OCR module';
    desc.textContent = 'Server scanning remains available.';
    if (retryInitBtn) retryInitBtn.hidden = true;
    chkBtn.hidden = true;
    reBtn.hidden = true;
    delBtn.hidden = true;
    meta.hidden = true;
    return;
  }

  const totalMb = formatBytes(status.manifest?.totalBytes || 12718080);
  if (status.installed) {
    const isReady = status.state === 'ready' || Boolean(status.workerReady);
    const initFailed = status.state === 'init_failed' || Boolean(displayErr);
    if (isReady) {
      badge.className = 'ocr-badge ready';
      badge.textContent = 'OCR ready';
      desc.textContent = status.updateAvailable
        ? 'A newer OCR model version is available. Click Reinstall to update.'
        : 'Local recognition passed its test. Photos still upload for AI processing.';
    } else if (status.state === 'prediction_failed') {
      badge.className = 'ocr-badge err';
      badge.textContent = 'Page recognition failed';
      desc.textContent = 'Check the photo or retry local OCR. Models are still installed.';
    } else if (initFailed && status.state !== 'init_failed') {
      badge.className = 'ocr-badge warn';
      badge.textContent = 'Models installed';
      desc.textContent = 'Check the message below. Verify the stored files or reinstall if verification fails.';
    } else if (initFailed) {
      badge.className = 'ocr-badge err';
      badge.textContent = 'Initialization failed';
      desc.textContent = 'Models are still safely stored on this device. Retry initialization without re-downloading.';
    } else {
      badge.className = 'ocr-badge warn';
      badge.textContent = 'Models installed';
      desc.textContent = 'Models are stored on this device. Tap Retry initialization (or scan a bill) to start the OCR worker.';
    }
    meta.hidden = false;
    $('ocrMetaVersion').textContent = status.installedManifest?.modelVersion || status.manifest?.modelVersion || '—';
    $('ocrMetaLang').textContent = status.installedManifest?.language || 'en';
    $('ocrMetaStorage').textContent = formatBytes(status.storedBytes);
    $('ocrMetaLastInit').textContent = status.lastInitAt ? new Date(status.lastInitAt).toLocaleString() : 'Not initialized yet';
    dlBtn.hidden = true;
    if (retryInitBtn) retryInitBtn.hidden = isReady;
    chkBtn.hidden = false;
    reBtn.hidden = false;
    delBtn.hidden = false;
  } else {
    badge.className = status.corrupted ? 'ocr-badge err' : 'ocr-badge warn';
    badge.textContent = status.corrupted ? 'Repair needed' : 'Not downloaded';
    desc.textContent = status.reason
      ? `${status.reason} Download (${totalMb}) to store locally on this device.`
      : `Models use ${totalMb} on this device. First startup loads an additional 22 MB of runtime files before compression. Scans still upload photos for AI processing.`;
    meta.hidden = true;
    dlBtn.hidden = false;
    dlBtn.textContent = displayErr ? `Retry download (${totalMb})` : `Download models (${totalMb})`;
    if (retryInitBtn) retryInitBtn.hidden = true;
    chkBtn.hidden = true;
    reBtn.hidden = true;
    delBtn.hidden = !status.corrupted;
  }
}

function lockSetup(busy) {
  ocrInstalling = busy;
  document.querySelectorAll('.ocr-actions button:not(#ocrCancelBtn)').forEach(btn => {btn.disabled = busy || state.uploading;});
  $('ocrCancelBtn').hidden = !busy || !setupController;
  renderPhotos();
}

async function refreshOcrStatus() {
  try {
    const mod = await loadPaddleModule();
    const status = await mod.getOcrEngineStatus();
    if (!ocrInstalling) renderOcrStatus(status);
  } catch (err) {
    renderOcrStatus(null, `OCR module unavailable. Check the connection and sign-in, or ask the server administrator to build the OCR assets. ${err.message}`);
  }
}

async function setupOcr(action) {
  if (ocrInstalling || state.uploading) return;
  if (action === 'delete' && !confirm('Delete downloaded models from this device? Scanning will use server OCR.')) return;
  if (!paddleMod && $('ocrDownloadBtn').textContent === 'Reload OCR module') {
    if (state.photos.length || state.headerDrafts.size) return toast('Save your edits and photos before reloading the page.');
    location.reload();
    return;
  }
  $('ocrSettings').open = true;
  setupController = new AbortController();
  const {signal} = setupController;
  $('ocrCancelBtn').disabled = !['install','retry'].includes(action);
  lockSetup(true);
  const wrap = $('ocrProgressWrap');
  const badge = $('ocrEngineBadge');
  const text = $('ocrProgressText');
  const fill = $('ocrProgressFill');
  wrap.hidden = false;
  $('ocrEngineError').hidden = true;
  let phase = action === 'install' ? 'downloading' : action;
  const labels = {downloading:'Downloading models', verifying:'Verifying models', saving:'Saving models', installed:'Models saved',
    initializing:'Starting OCR', delete:'Removing models', verify:'Checking models', retry:'Starting OCR'};
  function onProgress(p) {
    phase = p.phase;
    badge.className = 'ocr-badge warn';
    badge.textContent = labels[phase];
    const transfer = phase === 'downloading';
    wrap.classList.toggle('starting', phase === 'initializing');
    fill.style.width = `${p.percent || 0}%`;
    text.textContent = transfer && p.totalBytes
      ? `${p.assetName} · ${formatBytes(p.loadedBytes)} of ${formatBytes(p.totalBytes)} (${p.percent}%)`
      : p.detail || labels[phase] + '…';
  }
  onProgress({phase, percent:0});
  try {
    const mod = await loadPaddleModule({refresh:action === 'retry'});
    signal.throwIfAborted();
    if (action === 'install') await mod.installOcrEngine({onProgress, signal});
    if (action === 'retry') await mod.ensureWorkerInitialized({onProgress, signal});
    if (action === 'delete') await mod.removeOcrEngine();
    if (action === 'verify') {
      const check = await mod.verifyStoredModels();
      if (!check.valid) throw Error(check.reason);
    }
    renderOcrStatus(await mod.getOcrEngineStatus());
    toast(action === 'delete' ? 'Models removed.' : action === 'verify' ? 'Stored model checksums match.' : 'Local OCR passed its recognition test.');
  } catch (err) {
    const status = await paddleMod?.getOcrEngineStatus().catch(() => null);
    const message = signal.aborted ? 'Setup cancelled.' : `${labels[phase]} failed. ${err.message}`;
    renderOcrStatus(status, message);
    toast(isOcrPolicyError(message) ? 'Models are saved. You can skip device OCR for this scan.' : message, 6000);
  } finally {
    wrap.hidden = true;
    setupController = null;
    lockSetup(false);
  }
}

// --- Session Creation & Pipeline ---

function setBusy(busy, label = 'Processing…') {
  $('extractBtn').disabled = busy || state.photos.length === 0;
  $('uploadOnlyBtn').disabled = busy || state.photos.length === 0;
  $('extractBtn').innerHTML = busy ? `<span class="spinner"></span> ${escapeHtml(label)}` : `<span>✦</span> Scan invoices <span>→</span>`;
}

function lockQueue(busy) {
  state.uploading = busy;
  $('useServerOcr').disabled = busy;
  $('gridScan').disabled = busy;
  for (const id of ['cameraBtn','galleryBtn','folderBtn','mobileQuickScan','cameraStatusPill']) $(id).disabled = busy;
  lockSetup(false);
  setBusy(busy);
}

async function processSavedScan(sid, mode = 'scan', report = '') {
  if (state.processing) return;
  state.processing = sid;
  renderSessionDashboard();
  const section = $('scanReport');
  const update = text => {
    if (state.session?.id === sid) section.textContent = [report, text].filter(Boolean).join(' ');
  };
  try {
    update('Scan saved. Preparing pages…');
    if (mode !== 'follow') {
      await apiFetch(`/api/sessions/${sid}/process?mode=${mode}`, {method:'POST'});
    }
    for (;;) {
      const job = await apiFetch(`/api/sessions/${sid}/progress`);
      if (job.status !== 'running') {
        const fresh = await apiFetch(`/api/sessions/${sid}`);
        if (state.session?.id === sid) openSession(fresh);
        if (state.username && window.MediFlowVault) {
          window.MediFlowVault.scheduleSave(state.username, apiFetch, updateVaultStatus);
        }
        if (job.error) throw Error(job.error);
        const summary = fresh.status === 'partial' ? 'Some batches need a retry.' :
          mode === 'group' ? 'Grouping complete.' : 'Processing complete. Check the invoice against the source.';
        update(summary);
        toast(summary);
        break;
      }
      update(({classifying:'Grouping invoices…',processing:'Extracting items…',completed:'Checking OCR evidence…'})[job.stage] || 'Processing photos…');
      await new Promise(resolve => setTimeout(resolve, 1200));
    }
  } catch (err) {
    update(`${err.message} The upload is saved. Reopen it from history to check progress.`);
    toast(err.message, 6000);
  } finally {
    state.processing = null;
    renderSessionDashboard();
  }
}

async function uploadSession(autoProcess) {
  if (state.uploading || state.processing || ocrInstalling || !state.photos.length) return;
  const queue = [...state.photos];
  const files = queue.map(p=>p.file);
  const error = queueError(files);
  if (error) return toast(error);
  lockQueue(true);
  let report = '';
  try {
    const skipLocal = $('useServerOcr').checked;
    setBusy(true, 'Uploading photos…');
    const form = new FormData();
    files.forEach((file, i) => form.append('files', file, file.name || `page-${i+1}.jpg`));
    form.append('auto_process', 'false');
    const signature = JSON.stringify(queue.map(p => p.url));
    if (state.uploadSignature !== signature) {
      state.uploadSignature = signature;
      state.uploadKey = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    }
    form.append('idempotency_key', state.uploadKey);
    const fresh = await apiFetch('/api/sessions', {method:'POST',body:form}, 600000);
    queue.forEach(p=>URL.revokeObjectURL(p.url));
    $('useServerOcr').checked = false;
    state.photos = [];
    state.uploadSignature = null;
    openSession(fresh);
    let results = null;
    try {
      const mod = skipLocal || fresh.groups.length ? null : await loadPaddleModule();
      if (mod && (await mod.getOcrEngineStatus()).installed) {
        setBusy(true, 'Starting local OCR…');
        const ocrStartedAt = Date.now();
        results = await mod.runLocalOcrOnQueue(files, {
          photos: fresh.photos,
          onPageProgress: ({current,total}) => {
            const done = Math.max(0, current - 1);
            let eta = '';
            if (done > 0 && total > done) {
              const secLeft = Math.max(1, Math.round(((Date.now() - ocrStartedAt) / done) * (total - done) / 1000));
              eta = ` · ~${secLeft}s left`;
            }
            setBusy(true, `Local OCR ${current}/${total}${eta}`);
          },
        });
        renderOcrStatus(await mod.getOcrEngineStatus());
      }
    } catch (err) {
      report = isOcrPolicyError(err.message)
        ? 'Browser policy blocked local OCR. '
        : `Device OCR unavailable. ${err.message} `;
      await refreshOcrStatus();
    }
    let saved = 0;
    if (results?.length && !fresh.groups.length) {
      setBusy(true, 'Saving OCR results…');
      try {
        const receipt = await apiFetch(`/api/sessions/${fresh.id}/ocr-results`, {
          method:'POST', headers:{'Content-Type':'application/json'},body:JSON.stringify({results}),
        });
        saved = receipt.saved;
      } catch (err) {
        if ([401,403,409].includes(err.status)) {
          $('scanReport').textContent = `Saved scan paused. ${err.message} Check the pages before resuming.`;
          throw err;
        }
        report += 'Local results could not be saved. ';
      }
    }
    report += `Local OCR saved for ${saved}/${files.length} pages. `;
    if (saved < files.length) report += 'Remaining invoice pages will use server OCR if available.';
    if (!fresh.groups.length || (autoProcess && ['grouped','partial'].includes(fresh.status))) {
      setBusy(true, 'Processing saved scan…');
      await processSavedScan(fresh.id, autoProcess ? ($('gridScan').checked ? 'grid' : 'scan') : 'group', report);
    } else {
      $('scanReport').textContent = 'Opened the existing scan.';
    }
  } catch (err) {
    toast(err.message, 6500);
  } finally {
    lockQueue(false);
    if (state.session) renderSessionDashboard();
  }
}

function openSession(session) {
  if (state.session?.id !== session.id) {
    state.selectedGroupId = state.selectedPhotoId = null;
    state.evidenceSeq++;
    $('step4').classList.remove('done');
    $('scanReport').textContent = '';
  }
  state.session = session;
  $('sessionDashboard').hidden = false;
  $('step1').classList.add('done');
  $('step2').classList.add('done');
  renderSessionDashboard();

  const firstInvoice = (session.groups || []).find((g) => !g.is_non_invoice) || (session.groups || [])[0];
  if (firstInvoice) {
    if (!state.selectedGroupId || !session.groups.some((g) => g.id === state.selectedGroupId)) {
      selectGroup(firstInvoice.id);
    } else {
      selectGroup(state.selectedGroupId);
    }
  } else {
    $('reviewSection').hidden = true;
  }
  $('sessionDashboard').scrollIntoView({behavior: 'smooth', block: 'start'});
}

function renderSessionDashboard() {
  const s = state.session;
  if (!s) return;
  $('sessionTitle').textContent = s.title || `Scan session ${s.id}`;
  const single = s.groups?.length === 1 && !s.groups[0].is_non_invoice;
  const created = s.created_at ? new Date(s.created_at).toLocaleString() : '';
  if (single) $('sessionTitle').textContent = `${s.photo_count} page${s.photo_count === 1 ? '' : 's'} scanned`;
  $('sessionMeta').textContent = [created, s.created_by].filter(Boolean).join(' · ');
  $('sessionKpis').hidden = single && !s.duplicate_uploads;
  $('groupsGrid').hidden = single;
  const groups = s.groups || [];
  const busy = Boolean(state.processing || state.uploading);
  $('reclassifySessionBtn').hidden = busy || groups.length > 0 || s.status === 'classifying';
  $('resumeScanBtn').hidden = busy || groups.length > 0;
  $('newGroupBtn').disabled = busy || !groups.length || ['processing','classifying'].includes(s.status);
  $('extractBtn').disabled = busy || ocrInstalling || !state.photos.length;
  $('uploadOnlyBtn').disabled = $('extractBtn').disabled;
  $('reviewSection').inert = state.processing === s.id;
  $('extractAllPendingBtn').disabled = busy || !groups.some(g => g.batches?.some(b => ['pending', 'failed'].includes(b.status)));
  $('extractAllPendingBtn').hidden = $('extractAllPendingBtn').disabled;
  $('newGroupBtn').hidden = single && s.photo_count === 1;
  const invGroups = groups.filter((g) => !g.is_non_invoice);
  const failedBatches = groups.reduce((acc, g) => acc + (g.counts?.failed_batches || 0), 0);

  $('sessionKpis').innerHTML = `
    <div class="kpi-card"><strong>${s.photo_count}</strong><span>Photos uploaded</span></div>
    <div class="kpi-card"><strong>${invGroups.length}</strong><span>Invoice groups</span></div>
    <div class="kpi-card ${s.duplicate_uploads ? 'kpi-warn' : ''}"><strong>${s.duplicate_uploads || 0}</strong><span>Duplicate uploads</span></div>
    <div class="kpi-card ${failedBatches ? 'kpi-err' : ''}"><strong>${failedBatches}</strong><span>Failed batches</span></div>
  `;

  $('groupsGrid').innerHTML = groups.map((g) => {
    const h = g.header || {};
    const active = g.id === state.selectedGroupId ? 'selected' : '';
    const pageSummary = (g.pages || []).map((p) => p.printed_page_number ? `${p.printed_page_number}${p.printed_total_pages ? '/' + p.printed_total_pages : ''}` : `#${p.page_order}`).join(', ') || 'No pages';
    return `
      <div class="card group-card ${active}" data-select-group="${g.id}">
        <div class="group-card-top">
          <div class="group-card-title">${escapeHtml(h.supplier_name || g.label)}</div>
          <span class="tag ${statusTagClass(g.status)}">${escapeHtml(g.status)}</span>
        </div>
        <div class="group-card-meta">
          <div>Invoice: <strong>${escapeHtml(h.invoice_number || 'Missing')}</strong></div>
          <div>GSTIN: ${escapeHtml(h.supplier_gstin || '—')}</div>
          <div>Pages: ${escapeHtml(pageSummary)} (${g.counts?.pages || 0})</div>
          <div>Items: ${g.counts?.items || 0} · Errors: ${g.counts?.errors || 0} · Reviews: ${g.counts?.reviews || 0}</div>
        </div>
        ${g.missing_pages?.length ? `<div class="group-warn-line">⚠ Missing page(s): ${g.missing_pages.join(', ')}</div>` : ''}
        ${g.duplicate_invoice_warning ? `<div class="group-warn-line">⚠ Possible duplicate of earlier invoice</div>` : ''}
        <div class="group-card-actions">
          <button class="button button-primary button-sm" data-select-group="${g.id}" type="button">Review</button>
          ${groups.length > 1 ? `<button class="button button-secondary button-sm" data-merge-from="${g.id}" type="button">Merge into…</button>` : ''}
        </div>
      </div>
    `;
  }).join('');
}

function getSelectedGroup() {
  if (!state.session) return null;
  return (state.session.groups || []).find((g) => g.id === state.selectedGroupId) || null;
}

function selectGroup(groupId) {
  state.selectedGroupId = groupId;
  const g = getSelectedGroup();
  if (!g) { $('reviewSection').hidden = true; return; }
  state.selectedPhotoId = g.pages?.[0]?.id || null;
  $('reviewSection').hidden = false;
  $('step3').classList.add('current');
  renderSessionDashboard();
  renderSelectedGroup();
}

function renderInvoiceLayouts(g) {
  const host = $('invoiceLayouts');
  const pages = (g.pages || []).filter(p => p.role === 'invoice_page' && !p.is_duplicate_of);
  const grids = pages.filter(p => p.identity?.layout);
  const qrPages = pages.filter(p => p.identity?.einvoice_qr);
  const corrected = pages.filter(p => p.identity?.quantity_repair);
  host.hidden = !(grids.length || qrPages.length || corrected.length || g.missing_pages?.length);
  host.innerHTML = '';
  if (g.missing_pages?.length) {
    host.innerHTML = '<p class="partial-notice">Partial invoice · Pages ' + g.missing_pages.map(escapeHtml).join(', ') +
      ' missing. Any export will be labelled PARTIAL and include only the scanned items.</p>';
  }
  for (const p of corrected) {
    const fix = p.identity.quantity_repair;
    host.innerHTML += '<p>Page ' + escapeHtml(p.page_order) + ', row ' + escapeHtml(fix.row) +
      ' · OCR and the printed totals support ' + escapeHtml(fix.quantity) + ' × ' + escapeHtml(fix.rate) +
      '. Initial reading was ' + escapeHtml(fix.old_qty) + ' × ' + escapeHtml(fix.old_rate) + '.</p>';
  }
  if (qrPages.length) {
    const qr = qrPages[0].identity.einvoice_qr;
    host.innerHTML += '<details><summary>QR details · Signature unchecked</summary><p class="muted small">' +
      [qr.invoice_number && g.header?.invoice_number && qr.invoice_number !== g.header.invoice_number
         ? 'QR number ' + qr.invoice_number + ' · Printed number kept as ' + g.header.invoice_number
         : qr.invoice_number, qr.invoice_date, qr.item_count ? qr.item_count + ' items' : '',
       qr.invoice_total ? 'QR total ₹' + qr.invoice_total : ''].filter(Boolean).map(escapeHtml).join(' · ') + '</p></details>';
  }
  const updates = (g.items || []).flatMap(item =>
    Object.entries(g.row_checks?.[item.id]?.applied || {}).map(([field, original]) =>
      `<p>${escapeHtml(field.replaceAll('_',' '))} · ${escapeHtml(original)} → ${escapeHtml(item[field])}</p>`));
  if (updates.length) host.innerHTML += '<details><summary>Focused checks · ' + updates.length +
    ' corrections</summary>' + updates.join('') + '</details>';
  if (['approved','exported','cancelled'].includes(g.status)) return;
  const names = {trade_unit:'Unit trade price (PTR and rate)', rate_pts:'Rate and PTS',
    gross:'Gross line amount', mfg_exp:'Mfg & Expiry dates (combined)',
    qty_free:'Paid + Free quantity (combined)', ignore:'Ignore column'};
  for (const page of grids) {
    const layout = page.identity.layout;
    const unresolvedSet = new Set(layout.unresolved || []);
    const count = unresolvedSet.size;
    const renderSelect = (title, index) => {
      const selected = unresolvedSet.has(index) ? null : layout.keys[index];
      const options = (g.layout_choices || []).map(key =>
        '<option value="' + escapeHtml(key) + '"' + (selected === key ? ' selected' : '') + '>' +
        escapeHtml(names[key] || key.replaceAll('_',' ')) + '</option>').join('');
      const sampleList = Array.isArray(layout.samples?.[index]) && layout.samples[index].length
        ? layout.samples[index]
        : (layout.sample?.[index] ? [layout.sample[index]] : []);
      const sampleText = sampleList.length ? sampleList.join(' · ') : 'Blank in sample rows';
      return '<label class="column-choice"><span>' + (index+1) + '. ' + escapeHtml(title || 'Untitled') +
        '<small>' + escapeHtml(sampleText) + '</small></span>' +
        '<select data-col-index="' + index + '" required><option value="">Choose field</option>' + options + '</select></label>';
    };
    const body = count
      ? layout.titles.map((t, i) => unresolvedSet.has(i) ? renderSelect(t, i) : '').join('')
        + (layout.titles.length > count
          ? `<details class="auto-mapped-cols"><summary>Auto-mapped columns (${layout.titles.length - count})</summary>`
            + layout.titles.map((t, i) => unresolvedSet.has(i) ? '' : renderSelect(t, i)).join('')
            + '</details>'
          : '')
      : layout.titles.map(renderSelect).join('');
    host.innerHTML += `<details ${count ? 'open' : ''}><summary>Page ${page.page_order} · ${count ?
      count + (count === 1 ? ' column to check' : ' columns to check') : layout.confirmed ? 'Confirmed columns' : 'Check column mapping'}</summary>
      <form data-layout-photo="${escapeHtml(page.id)}">
        <p class="muted small">${count ? 'Only the unsure column(s) are shown below with sample values. Auto-mapped columns stay collapsed.' : 'Match each heading to a field using sample values from the column. Changes apply to this page.'}</p>
        ${layout.section_totals?.length ? '<p>' + layout.section_totals.length + ' section subtotals excluded after matching quantities and amounts.</p>' : ''}
        ${body}
        <label class="layout-consent"${state.isAdmin ? '' : ' hidden'}><input type="checkbox" name="remember"> Remember for this GSTIN and identical headings on future scans</label>
        <button class="button button-secondary" type="submit">Apply columns</button>
      </form></details>`;
  }
}

function renderSelectedGroup() {
  const g = getSelectedGroup();
  if (!g) return;
  const h = {...g.header, ...state.headerDrafts.get(g.id)};
  const ocr = g.ocr_summary;
  const engines = [...new Set(Object.values(ocr?.engines_used || {}))].join(', ');
  $('ocrCoverage').textContent = ocr
    ? `OCR read ${ocr.pages_scanned}/${ocr.total_pages} invoice pages · ${ocr.bypassed_server_ocr} local · ${ocr.pages_scanned-ocr.bypassed_server_ocr} server.` +
      (engines ? ` Engines used · ${engines}.` : '') +
      (ocr.pages_scanned < ocr.total_pages ? ' Check unread pages manually.' : '')
    : 'No current OCR check for these pages.';
  $('reviewGroupTitle').textContent = h.supplier_name ? `${h.supplier_name}${h.invoice_number ? ' · ' + h.invoice_number : ''}` : g.label;
  const checkedPages = (g.pages || []).filter(p => p.preprocess_notes?.some(note => note.startsWith('Sale quantities'))).length;
  $('reviewGroupMeta').textContent = [
    h.invoice_date, h.invoice_total ? 'Invoice total ₹' + h.invoice_total : '',
    checkedPages ? `Discount table checked on ${checkedPages} page${checkedPages === 1 ? '' : 's'}.` : ''
  ].filter(Boolean).join(' · ');
  $('groupStatusTag').textContent = g.status;
  $('groupStatusTag').className = `tag ${statusTagClass(g.status)}`;
  const sm = g.supplier_memory;
  const smBadge = $('supplierMemoryBadge');
  if (smBadge) {
    if (!sm || sm.status === 'unknown') {
      smBadge.hidden = true;
    } else if (sm.status === 'known') {
      smBadge.hidden = false;
      smBadge.className = 'tag tag-green';
      smBadge.textContent = `Known supplier · ${sm.saved_layouts_count} layout${sm.saved_layouts_count === 1 ? '' : 's'}, ${sm.saved_codes_count} code${sm.saved_codes_count === 1 ? '' : 's'}`;
    } else if (sm.status === 'new') {
      smBadge.hidden = false;
      smBadge.className = 'tag tag-amber';
      smBadge.textContent = 'New supplier · saves on approve';
    } else if (sm.status === 'suggested') {
      smBadge.hidden = false;
      smBadge.className = 'tag tag-amber';
      smBadge.textContent = 'Possible saved supplier';
    }
  }
  const smBar = $('supplierSuggestionBar');
  if (smBar) {
    if (sm && sm.status === 'suggested' && sm.suggestion) {
      smBar.hidden = false;
      smBar.innerHTML = `<span>Possible match: <strong>${escapeHtml(sm.suggestion.name)}</strong> (${escapeHtml(sm.suggestion.gstin || 'no GSTIN')}). Use its saved template and item codes?</span><button class="button button-secondary button-sm" data-apply-supplier="${escapeHtml(sm.suggestion.supplier_id)}" type="button">Use saved settings</button>`;
    } else {
      smBar.hidden = true;
      smBar.innerHTML = '';
    }
  }
  const itemCount = (g.items || []).length;
  $('itemCountTag').textContent = `${itemCount} item${itemCount === 1 ? '' : 's'}`;
  const openIssues = (g.issues || []).filter((i) => !i.acknowledged);
  const groups = new Map();
  for (const issue of openIssues) {
    const topic = issue.code === 'MISSING_PAGES' ? 'Missing pages' :
      issue.item_id || issue.category === 'quantity' ? 'Medicine rows' :
      issue.category === 'financial' ? 'Invoice totals' :
      issue.category === 'completeness' ? 'Page checks' : 'Invoice details';
    if (!groups.has(topic)) groups.set(topic, []);
    groups.get(topic).push(issue);
  }
  $('issueCountTag').textContent = groups.size ? `${groups.size} area${groups.size === 1 ? '' : 's'} to check` : 'No open checks';
  $('issueCountTag').className = `tag ${openIssues.some(i => i.severity === 'error') ? 'tag-red' : openIssues.length ? 'tag-amber' : 'tag-green'}`;

  renderInvoiceLayouts(g);
  // Batch status strip with retry buttons
  const batches = g.batches || [];
  if (batches.some(b => b.status !== 'succeeded')) {
    $('batchStrip').hidden = false;
    $('batchStrip').innerHTML = `<div class="batch-row"><span class="muted small"><strong>Extraction batches:</strong></span>${batches.map((b) => `
      <span class="batch-pill ${statusTagClass(b.status)}">
        Batch #${b.batch_index + 1} (p.${(b.page_numbers || []).join(',')}) · ${b.status}
        ${b.status === 'failed' || b.status === 'pending' ? `<button class="batch-retry-btn" data-retry-batch="${b.id}" type="button">↻ Retry</button>` : ''}
      </span>
    `).join('')}</div>`;
  } else {
    $('batchStrip').hidden = true;
  }

  // Photo viewer
  renderPhotoViewer(g);

  // Header form
  $('headerFields').innerHTML = HEADER_FIELDS.map(([key, label]) => `
    <div class="field"><label for="header-${key}">${escapeHtml(label)}</label><input id="header-${key}" data-header-field="${key}" value="${escapeHtml(h[key] ?? '')}" placeholder="Not detected"></div>
  `).join('');

  $('warningsCard').hidden = !openIssues.length;
  const issueRow = iss => {
    const conflict = iss.code === 'OCR_AI_CONFLICT';
    const rowConflict = iss.code === 'OCR_ROW_CONFLICT' && Boolean(iss.item_id && iss.field);
    const ocrVal = rowConflict ? ocr?.row_evidence?.[iss.item_id]?.disputes?.[iss.field] : null;
    const aiVal = rowConflict ? g.items?.find(it => it.id === iss.item_id)?.[iss.field] : null;
    const shortNameFragment = Boolean(
      rowConflict && iss.field === 'item_name' && ocrVal && aiVal
      && String(ocrVal).trim().split(/\s+/).length === 1
      && String(aiVal).trim().split(/\s+/).length >= 3
    );
    const canEdit = !conflict && (iss.item_id || HEADER_FIELDS.some(([key]) => key === iss.field));
    const blocking = iss.requires_correction || conflict;
    const reread = g.row_checks?.[iss.item_id]?.values?.[iss.field];
    const crop = ocr?.row_evidence?.[iss.item_id] ?
      `<a class="row-source" href="/api/items/${iss.item_id}/source" target="_blank" rel="noopener">View printed row ↗</a>` : '';
    const keepOcrBtn = (rowConflict && ocrVal && !shortNameFragment)
      ? `<button type="button" class="button button-secondary button-sm" data-use-row-ocr="${escapeHtml(iss.item_id)}" data-field="${escapeHtml(iss.field)}" data-ocr-value="${escapeHtml(ocrVal)}" title="Replace with OCR: ${escapeHtml(ocrVal)}">Keep OCR</button>`
      : '';
    const ackLabel = rowConflict ? 'Keep AI' : 'Confirm';
    const ackTitle = (rowConflict && aiVal != null && aiVal !== '') ? ` title="Keep AI value: ${escapeHtml(aiVal)}"` : '';
    return `<div class="issue-row ${iss.severity}">
      <span class="tag ${blocking ? 'tag-red' : 'tag-amber'}">${blocking ? 'Fix' : 'Review'}</span>
      <span class="issue-msg">${escapeHtml(iss.message)}
        ${reread ? `<small>Focused read · ${escapeHtml(reread)}</small>` : ''}${crop}</span>
      ${canEdit ? `<button type="button" class="row-edit" data-edit-issue="${iss.id}">Edit</button>` : ''}
      ${iss.code === 'UNMAPPED_COLUMNS' ? '<button type="button" class="row-edit" data-map-columns>Match columns</button>' : ''}
      ${iss.code === 'MISSING_PAGES' ? '<button type="button" class="row-edit" data-rescan>Add missing page</button>' : ''}
      ${keepOcrBtn}
      ${conflict ? `<button type="button" class="button button-secondary button-sm" data-review-field="${escapeHtml(iss.field)}">Compare values</button>` :
        blocking ? '' : `<button class="button button-secondary button-sm" data-ack-issue="${iss.id}" type="button"${ackTitle}>${ackLabel}</button>`}
    </div>`;
  };
  $('warningList').innerHTML = [...groups].map(([topic, issues]) => {
    const body = issues.map(issueRow).join('');
    if (issues.length === 1) return body;
    return `<details class="review-topic"><summary>${topic} · ${issues.length} checks</summary>${body}</details>`;
  }).join('');

  // Items table
  $('itemRows').innerHTML = (g.items || []).map((it) => `
    <tr class="${it.is_duplicate_flag ? 'row-dup' : ''}">
      <td><button class="page-chip-btn" data-view-photo="${it.source_photo_id || ''}" type="button">p.${it.source_page || '?'}</button></td>
      <td><span class="tag ${statusTagClass(it.row_status)}">${it.row_status === 'verified' ? 'Checks passed' : it.row_status}</span>${it.is_duplicate_flag ? '<span class="tag tag-amber">dup?</span>' : ''}</td>
      <td><div class="medicine-name">${escapeHtml(it.item_name || 'Unnamed')}</div><span class="sub-cell">${escapeHtml(it.material_code || 'No code')} · HSN ${escapeHtml(it.hsn_code || '—')}</span></td>
      <td data-label="Pack">${escapeHtml(it.pack || '—')}</td>
      <td data-label="Batch">${escapeHtml(it.batch_number || '—')}</td>
      <td data-label="Expiry">${escapeHtml(it.expiry_date || '—')}</td>
      <td data-label="Printed qty">${escapeHtml(it.invoice_quantity ?? '—')}</td>
      <td data-label="Paid qty">${escapeHtml(it.paid_quantity ?? '—')}</td>
      <td data-label="Bonus">${escapeHtml(it.bonus_quantity ?? '—')}</td>
      <td data-label="MRP">${escapeHtml(it.mrp ?? '—')}</td>
      <td data-label="PTR">${escapeHtml(it.ptr ?? '—')}</td>
      <td data-label="Billing rate">${escapeHtml(it.billing_rate ?? '—')}</td>
      <td data-label="Discount %">${escapeHtml(it.discount_percent ?? '—')}</td>
      <td data-label="Net amount">${escapeHtml(it.net_amount ?? '—')}</td>
      <td><div class="row-actions"><button class="row-edit" data-edit-item="${it.id}" type="button">Edit</button><button class="row-delete" data-delete-item="${it.id}" type="button" title="Delete" aria-label="Remove ${escapeHtml(it.item_name || 'medicine row')}">×</button></div></td>
    </tr>
  `).join('');

  // Template dropdown for this group
  const tplSelect = $('groupTemplateSelect');
  tplSelect.innerHTML = state.templates.map((t) => `<option value="${t.id}" ${t.id === g.template_id ? 'selected' : ''}>${escapeHtml(t.name)}</option>`).join('');
  if (state.defaultFormatGroupId !== g.id) {
    const activeTpl = state.templates.find((t) => t.id === g.template_id);
    const isMediVision = Boolean(activeTpl && (activeTpl.id === 'tpl_mankind_default' || /medivision/i.test(activeTpl.name || '')));
    if ($('exportFormat')) {
      $('exportFormat').value = isMediVision ? 'import' : 'csv';
      $('exportBtn').textContent = $('exportFormat').value === 'xlsx' ? 'Download Excel ↓' : 'Download CSV ↓';
    }
    state.defaultFormatGroupId = g.id;
  }

  $('archiveLinks').innerHTML = (g.exports || []).map(ex =>
    `<a href="/api/exports/${ex.id}/download" download>${escapeHtml(ex.filename)} · ${escapeHtml(ex.created_at)}</a>`).join('');
  const incomplete = g.is_non_invoice || !g.items?.length ||
    g.status === 'cancelled' || batches.some(b => b.status !== 'succeeded');
  const canExport = ['approved','exported'].includes(g.status) && !openIssues.length && !incomplete;
  $('exportReadyText').textContent = canExport ? 'Approved and ready to export' : openIssues.length ? 'Resolve the checks above before approval' : 'Review and approve before exporting';
  $('exportBtn').disabled = !canExport;
  $('approveGroupBtn').disabled = Boolean(canExport || openIssues.length || incomplete);
  $('approveGroupBtn').textContent = canExport ? '✓ Approved' : '✓ Approve';
  guardDraft(g);
  loadGroupEvidence(g.id);
}

function guardDraft(g) {
  const dirty = state.headerDrafts.has(g.id);
  $('saveHeaderBtn').disabled = !dirty;
  $('saveHeaderBtn').textContent = dirty ? 'Save changes' : 'Save header';
  $('discardHeader').hidden = !dirty;
  $('previewExportBtn').disabled = dirty;
  $('verifyEvidenceBtn').disabled = dirty;
  $('evidenceList').inert = dirty;
  if (dirty) {
    $('exportReadyText').textContent = 'Save or discard header edits before review and export.';
    $('exportBtn').disabled = true;
    $('approveGroupBtn').disabled = true;
  }
}

async function loadGroupEvidence(groupId) {
  const listEl = $('evidenceList');
  if (!listEl || !groupId || groupId !== state.selectedGroupId) return;
  const seq = ++state.evidenceSeq;
  listEl.textContent = 'Loading evidence…';
  try {
    const data = await apiFetch(`/api/groups/${groupId}/evidence`);
    if (seq !== state.evidenceSeq || groupId !== state.selectedGroupId) return;
    const rows = data.evidence || [];
    if (!rows.length) {
      listEl.innerHTML = '<div class="muted small">Click <strong>Verify with OCR</strong> to cross-check invoice number, GSTINs &amp; dates with image crops.</div>';
      return;
    }
    const renderRow = (ev) => `
      <div class="evidence-row ${escapeHtml(ev.status)}" data-field="${escapeHtml(ev.field_name)}" data-group="${groupId}" data-version="${escapeHtml(ev.id + ':' + ev.updated_at)}">
        <div class="evidence-top">
          <strong class="evidence-label">${escapeHtml(ev.field_name.replaceAll('_', ' '))}</strong>
          <span class="tag ${statusTagClass(ev.status)}">${ev.confirmed ? 'Confirmed by operator' : ev.status === 'not_detected' ? 'Missing' : ev.status === 'verified' ? 'OCR matched' : !ev.ocr_value && ev.status !== 'error' ? 'AI only' : escapeHtml(ev.status)}</span>
        </div>
        <div class="evidence-value">${escapeHtml(ev.raw_value || '—')}</div>
        <div class="evidence-meta">
          <span>OCR: <code>${escapeHtml(ev.ocr_value || '—')}</code></span>
          <span>AI: <code>${escapeHtml(ev.vision_value || '—')}</code></span>
        </div>
        ${ev.ambiguity_reason ? `<div class="evidence-warn">${escapeHtml(ev.ambiguity_reason)}</div>` : ''}
        ${ev.crop_url ? `<div class="evidence-crop"><img src="${escapeHtml(ev.crop_url)}" alt="${escapeHtml(ev.field_name)} crop"></div>` : ''}
        <div class="evidence-actions">
          <button class="button button-secondary button-sm" data-edit-evidence="${escapeHtml(ev.field_name)}" data-current-val="${escapeHtml(ev.raw_value || '')}" type="button">Edit</button>
          ${!ev.confirmed && getSelectedGroup()?.header?.[ev.field_name] && getSelectedGroup().header[ev.field_name] !== ev.raw_value ?
            `<button class="button button-secondary button-sm" data-keep-evidence="${escapeHtml(ev.field_name)}" type="button">Keep header · ${escapeHtml(getSelectedGroup().header[ev.field_name])}</button>` : ''}
          ${!ev.confirmed && ev.ocr_value && ev.ocr_value !== ev.raw_value ?
            `<button class="button button-primary button-sm" data-edit-evidence="${escapeHtml(ev.field_name)}" data-ocr-value="${escapeHtml(ev.ocr_value)}" type="button">Use OCR · ${escapeHtml(ev.ocr_value)}</button>` : ''}
          ${ev.confirmed ? '<span class="muted small">✓ Confirmed</span>' : !ev.raw_value || ev.status === 'error' ? '' : `<button class="button button-secondary button-sm" data-confirm-evidence="${escapeHtml(ev.field_name)}" type="button">${ev.ocr_value && ev.ocr_value !== ev.raw_value ? 'Keep ' + escapeHtml(ev.raw_value) : 'Use displayed value'}</button>`}
        </div>
      </div>
    `;
    const conflicts = new Set((getSelectedGroup()?.issues || []).filter(issue =>
      !issue.acknowledged && issue.code === 'OCR_AI_CONFLICT').map(issue => issue.field));
    const openRows = rows.filter(ev => conflicts.has(ev.field_name) || ev.status === 'error' ||
      (!ev.confirmed && ev.ocr_value && ev.vision_value && ev.ocr_value !== ev.vision_value));
    const other = rows.filter(ev => !openRows.includes(ev));
    let html = openRows.map(renderRow).join('');
    if (other.length) {
      html += `<details class="verified-details"><summary>Other readings (${other.length})</summary><div class="evidence-list">${other.map(renderRow).join('')}</div></details>`;
    }
    listEl.innerHTML = html;
  } catch (err) {
    if (seq === state.evidenceSeq) listEl.textContent = 'Unable to load evidence. ' + err.message;
  }
}

function renderPhotoViewer(g) {
  const pages = g.pages || [];
  if (!pages.length) {
    $('fullPhoto').hidden = true;
    $('viewerImage').src = '';
    $('viewerCaption').textContent = 'No pages in this group.';
    $('viewerThumbs').innerHTML = '';
    $('pageTools').hidden = true;
    return;
  }
  let current = pages.find((p) => p.id === state.selectedPhotoId) || pages[0];
  state.selectedPhotoId = current.id;
  $('viewerImage').src = state.photoVariant === 'enhanced' ? current.enhanced_url : current.original_url;
  $('fullPhoto').hidden = false;
  $('fullPhoto').href = $('viewerImage').src;
  const direction = (current.preprocess_notes || []).find(note => /^(Rotated|Uncertain text orientation|Auto-rotation)/.test(note));
  $('viewerCaption').textContent = `Page ${current.page_order} · ${current.original_filename} · ${current.doc_type}${current.is_duplicate_of ? ' (duplicate upload)' : ''}${direction && state.photoVariant === 'enhanced' ? ' · ' + direction : ''}`;
  $('viewOriginalBtn').classList.toggle('active', state.photoVariant === 'original');
  $('viewEnhancedBtn').classList.toggle('active', state.photoVariant === 'enhanced');

  $('viewerThumbs').innerHTML = pages.map((p) => `
    <button class="viewer-thumb ${p.id === current.id ? 'active' : ''}" data-select-photo="${p.id}" type="button">
      <img src="${p.enhanced_url}" alt="p.${p.page_order}">
      <span>p.${p.page_order}${p.role !== 'invoice_page' ? ' · ' + p.role : ''}</span>
    </button>
  `).join('');

  const otherGroups = (state.session?.groups || []).filter((og) => og.id !== g.id);
  $('movePageTarget').innerHTML = otherGroups.map((og) => `<option value="${og.id}">${escapeHtml(og.label)}</option>`).join('');
  $('movePageBtn').disabled = otherGroups.length === 0;
  $('pageRoleSelect').value = current.role || 'invoice_page';
  $('pageTools').hidden = false;
}

// --- Reload helpers ---

async function refreshSessionAndGroup(groupId = state.selectedGroupId) {
  if (!state.session) return;
  const previous = state.selectedGroupId;
  const seq = state.refreshSeq = (state.refreshSeq || 0) + 1;
  const fresh = await apiFetch(`/api/sessions/${state.session.id}`);
  if (fresh.id !== state.session?.id || seq !== state.refreshSeq) return;
  if (previous !== state.selectedGroupId) groupId = state.selectedGroupId;
  state.session = fresh;
  if (groupId && fresh.groups.some((g) => g.id === groupId)) state.selectedGroupId = groupId;
  else state.selectedGroupId = fresh.groups[0]?.id || null;
  renderSessionDashboard();
  renderSelectedGroup();
}

// --- Item Editor ---

function openItemEditor(itemId = null) {
  state.editingItemId = itemId;
  const g = getSelectedGroup();
  const item = itemId ? (g?.items || []).find((i) => i.id === itemId) : {};
  $('itemModalTitle').textContent = itemId ? (item?.item_name || 'Edit medicine item') : 'Add medicine item';
  $('itemModalFields').innerHTML = ITEM_FIELDS.map(([key, label]) => `
    <div class="field"><label for="item-${key}">${escapeHtml(label)}</label><input id="item-${key}" data-item-field="${key}" value="${escapeHtml(item?.[key] ?? '')}" placeholder="Not detected"></div>
  `).join('');
  const source = g?.pages?.find(page => page.id === item?.source_photo_id);
  $('editItemPhoto').hidden = !source;
  if (source) {
    $('editItemPhoto').href = state.photoVariant === 'enhanced' ? source.enhanced_url : source.original_url;
    $('editItemPhoto').textContent = `Open page ${source.page_order} at full size ↗`;
  }
  $('itemModal').hidden = false;
}

function closeItemEditor() { $('itemModal').hidden = true; state.editingItemId = null; }

async function saveItemEditor() {
  const g = getSelectedGroup(); if (!g) return;
  const payload = {};
  document.querySelectorAll('[data-item-field]').forEach((el) => {
    const val = el.value.trim();
    payload[el.dataset.itemField] = val === '' ? null : (el.dataset.itemField === 'source_page' ? Number(val) : val);
  });
  try {
    if (state.editingItemId) {
      await apiFetch(`/api/items/${state.editingItemId}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
      toast('Medicine row updated.');
    } else {
      await apiFetch(`/api/groups/${g.id}/items`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
      toast('Medicine row added.');
    }
    closeItemEditor();
    await refreshSessionAndGroup(g.id);
  } catch (err) { toast(err.message); }
}

// --- History ---

async function loadHistory(offset = state.historyOffset) {
  const seq = ++state.historySeq;
  try {
    const data = await apiFetch(`/api/sessions?limit=50&offset=${offset}`);
    if (seq !== state.historySeq) return;
    const sessions = data.sessions || [];
    if (!sessions.length && offset) return loadHistory(Math.max(0, offset-50));
    state.historyOffset = offset;
    $('historyRange').textContent = sessions.length ? `Scans ${offset+1}–${offset+sessions.length}` : '';
    $('prevHistory').hidden = !offset;
    $('nextHistory').hidden = !data.has_more;
    if (!sessions.length) {
      $('historyList').innerHTML = '<div class="muted small" style="padding:20px">No scan sessions saved yet. Upload an invoice to get started.</div>';
      return;
    }
    $('historyList').innerHTML = sessions.map((s) => `
      <div class="history-item">
        <div>
          <div class="history-title">${escapeHtml(s.title || s.id)} <span class="tag ${statusTagClass(s.status)}">${escapeHtml(s.status)}</span></div>
          <div class="muted small">${s.photo_count} photos · ${(s.groups || []).length} group(s) · ${escapeHtml(s.created_by)} · ${escapeHtml(s.created_at)}</div>
        </div>
        <div class="action-btn-group">
          <button class="button button-primary button-sm" data-open-session="${s.id}" type="button">Open</button>
          <button class="button button-secondary button-sm danger-text" data-delete-session="${s.id}" type="button">Delete</button>
        </div>
      </div>
    `).join('');
  } catch (err) { toast(err.message); }
}

// --- Suppliers ---

async function loadSuppliers() {
  try {
    const data = await apiFetch('/api/suppliers');
    state.suppliers = data.suppliers || [];
    if (!state.suppliers.length) {
      $('suppliersList').innerHTML = '<div class="muted small" style="padding:20px">No supplier profiles yet. Add one to auto-assign templates and product codes by GSTIN.</div>';
      return;
    }
    $('suppliersList').innerHTML = state.suppliers.map((s) => {
      const codeCount = Object.keys(s.product_code_map || {}).length;
      const tpl = state.templates.find((t) => t.id === s.default_template_id);
      const learned = Array.isArray(s.corrections) ? s.corrections.slice(-3).reverse() : [];
      const learnedHtml = learned.length
        ? `<details class="sup-learned-details"><summary>What MediFlow learned (${s.corrections.length})</summary><ul>${learned.map((c) => `<li>${escapeHtml(c.invoice_number || c.group_id)}: ${c.layouts_saved || 0} layout(s), ${c.codes_learned || 0} item code(s)${c.template_name ? `, template ${escapeHtml(c.template_name)}` : ''}</li>`).join('')}</ul></details>`
        : '';
      return `
      <div class="history-item">
        <div>
          <div class="history-title">${escapeHtml(s.name)} <span class="muted small">${escapeHtml(s.gstin || 'No GSTIN')}</span></div>
          <div class="muted small">${escapeHtml(tpl ? `CSV: ${tpl.name}` : 'Default CSV')} · ${codeCount} item code(s)${s.layout_notes ? ` · ${escapeHtml(s.layout_notes)}` : ''}</div>
          ${learnedHtml}
        </div>
        <div class="action-btn-group">
          ${state.isAdmin ? `<button class="button button-secondary button-sm" data-edit-supplier="${s.id}" type="button">Edit</button><button class="button button-secondary button-sm danger-text" data-delete-supplier="${s.id}" type="button">Delete</button>` : '<span class="muted small">Admin manages</span>'}
        </div>
      </div>`;
    }).join('');
  } catch (err) { toast(err.message); }
}

async function loadLayouts() {
  const host = $('savedLayoutsList');
  if (!host) return;
  try {
    const data = await apiFetch('/api/layouts');
    state.layouts = data.layouts || [];
    state.layoutChoices = data.choices || [];
    if (!state.layouts.length) {
      host.innerHTML = '<div class="muted small" style="padding:14px 0">No saved bill column layouts yet. Scan a bill with "Read by printed columns" and save its mapping with Remember checked.</div>';
      return;
    }
    const choices = state.layoutChoices;
    host.innerHTML = state.layouts.map((lay, idx) => {
      const title = lay.supplier_name ? `${lay.supplier_name} · ${lay.gstin}` : lay.gstin;
      const rows = (lay.titles || []).map((col, ci) => {
        const cur = (lay.keys || [])[ci] || 'ignore';
        const opts = choices.map((ch) => `<option value="${escapeHtml(ch)}" ${ch === cur ? 'selected' : ''}>${escapeHtml(ch)}</option>`).join('');
        return `<div class="layout-col-row"><span>${escapeHtml(col)}</span><select data-layout-col="${ci}"${state.isAdmin ? '' : ' disabled'}>${opts}</select></div>`;
      }).join('');
      return `
        <form class="saved-layout-card" data-saved-layout-idx="${idx}">
          <div class="saved-layout-head">
            <div>
              <strong>${escapeHtml(title)}</strong>
              <div class="muted small">${(lay.titles || []).length} columns · Saved by ${escapeHtml(lay.confirmed_by || 'operator')}</div>
            </div>
            <div class="action-btn-group">
              ${state.isAdmin ? `<button class="button button-primary button-sm" type="submit">Save</button><button class="button button-secondary button-sm danger-text" data-delete-layout="${idx}" type="button">Delete</button>` : '<span class="muted small">Read only</span>'}
            </div>
          </div>
          <div class="saved-layout-grid">${rows}</div>
        </form>`;
    }).join('');
  } catch (err) { toast(err.message); }
}

function appendSupCodeRow(name = '', code = '') {
  const host = $('supCodeRows');
  if (!host) return;
  const row = document.createElement('div');
  row.className = 'sup-code-row';
  row.innerHTML = `<input data-sup-med placeholder="Medicine name on bill" value="${escapeHtml(name)}"><input data-sup-code placeholder="Your item code" value="${escapeHtml(code)}"><button class="row-delete" data-remove-sup-code type="button" aria-label="Remove">×</button>`;
  host.appendChild(row);
}

function openSupplierModal(supplier = null) {
  state.editingSupplierId = supplier?.id || null;
  $('supplierModalTitle').textContent = supplier ? 'Edit supplier' : 'Add supplier';
  $('supName').value = supplier?.name || '';
  $('supGstin').value = supplier?.gstin || '';
  $('supDateFmt').value = supplier?.default_date_format || '';
  $('supNotes').value = supplier?.layout_notes || '';
  const entries = Object.entries(supplier?.product_code_map || {});
  if ($('supCodeRows')) {
    $('supCodeRows').innerHTML = '';
    entries.forEach(([name, code]) => appendSupCodeRow(name, code));
  }
  if ($('supCodesDetails')) $('supCodesDetails').open = entries.length > 0;
  $('supTemplate').innerHTML = '<option value="">Default template</option>' + state.templates.map((t) => `<option value="${t.id}" ${t.id === supplier?.default_template_id ? 'selected' : ''}>${escapeHtml(t.name)}</option>`).join('');
  $('supplierModal').hidden = false;
}

async function saveSupplier() {
  const codeMap = {};
  document.querySelectorAll('.sup-code-row').forEach((row) => {
    const med = row.querySelector('[data-sup-med]')?.value.trim();
    const code = row.querySelector('[data-sup-code]')?.value.trim();
    if (med && code) codeMap[med] = code;
  });
  const payload = {
    name: $('supName').value.trim(),
    gstin: $('supGstin').value.trim().toUpperCase() || null,
    default_date_format: $('supDateFmt').value.trim() || null,
    default_template_id: $('supTemplate').value || null,
    layout_notes: $('supNotes').value.trim() || null,
    product_code_map: codeMap,
  };
  if (!payload.name) return toast('Enter a supplier name.');
  if (payload.gstin && payload.gstin.length !== 15) return toast('GSTIN should be 15 characters (or leave it blank).');
  try {
    if (state.editingSupplierId) {
      await apiFetch(`/api/suppliers/${state.editingSupplierId}`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    } else {
      await apiFetch('/api/suppliers', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    }
    $('supplierModal').hidden = true;
    await loadSuppliers();
    toast('Supplier saved.');
  } catch (err) { toast(err.message); }
}

// --- Multi-Template Manager ---

async function loadTemplates() {
  try {
    const data = await apiFetch('/api/templates');
    state.templates = data.templates || [];
    if (!state.activeTemplateId || !state.templates.some((t) => t.id === state.activeTemplateId)) {
      state.activeTemplateId = (state.templates.find((t) => t.is_default) || state.templates[0])?.id || null;
    }
    renderTemplatesView();
  } catch (err) { toast(err.message); }
}

function getActiveTemplate() {
  return state.templates.find((t) => t.id === state.activeTemplateId) || null;
}

function renderTemplatesView() {
  $('savedTemplatesList').innerHTML = state.templates.map((t) => `
    <button class="tpl-list-item ${t.id === state.activeTemplateId ? 'active' : ''}" data-select-tpl="${t.id}" type="button">
      <span><strong>${escapeHtml(t.name)}</strong><br><small class="muted">${t.headers.length} columns</small></span>
      ${t.is_default ? '<span class="tag tag-green">Default</span>' : ''}
    </button>
  `).join('');

  const tpl = getActiveTemplate();
  if (!tpl) return;
  $('templateDetailName').textContent = tpl.name;
  $('templateColumnCount').textContent = tpl.headers.length;
  const mapped = tpl.headers.filter((h) => (tpl.mapping[h] || 'blank') !== 'blank').length;
  $('templateMappedCount').textContent = mapped;
  $('templateUnmappedCount').textContent = tpl.headers.length - mapped;
  $('headerChips').innerHTML = tpl.headers.map((h) => `<span class="header-chip">${escapeHtml(h)}</span>`).join('');
  const opts = tpl.format_options || {};
  if ($('tplDateFmt')) $('tplDateFmt').value = tpl.date_format || '';
  if ($('tplEncoding')) $('tplEncoding').value = tpl.encoding || 'utf-8-sig';
  if ($('tplDiscMode')) $('tplDiscMode').value = opts.disc_percent_mode || 'preserve';
  if ($('tplDecimalMode')) $('tplDecimalMode').value = opts.decimal_mode || 'preserve';
  if ($('tplDeriveTaxes')) $('tplDeriveTaxes').checked = opts.derive_line_taxes !== false;
  $('mappingRows').innerHTML = tpl.headers.map((header, idx) => {
    const selected = tpl.mapping[header] || 'blank';
    const fixed = tpl.mapping[`${header}__fixed`] || '';
    const opts = FIELDS.map(([val, lbl]) => `<option value="${val}" ${selected === val ? 'selected' : ''}>${escapeHtml(lbl)}</option>`).join('');
    const dis = state.isAdmin ? '' : ' disabled';
    return `<tr><td>${escapeHtml(header)}</td><td><select class="mapping-select" data-map-header="${idx}"${dis}>${opts}</select></td><td><input data-fixed-header="${idx}" value="${escapeHtml(fixed)}" placeholder="Fixed value" ${selected === 'constant.value' && state.isAdmin ? '' : 'disabled'}></td></tr>`;
  }).join('');
}

async function saveActiveTemplateMapping() {
  const tpl = getActiveTemplate(); if (!tpl) return;
  document.querySelectorAll('[data-map-header]').forEach((el) => { tpl.mapping[tpl.headers[Number(el.dataset.mapHeader)]] = el.value; });
  document.querySelectorAll('[data-fixed-header]').forEach((el) => { tpl.mapping[`${tpl.headers[Number(el.dataset.fixedHeader)]}__fixed`] = el.value; });
  const body = {
    name: tpl.name,
    mapping: tpl.mapping,
    date_format: $('tplDateFmt') ? ($('tplDateFmt').value || null) : (tpl.date_format || null),
    encoding: $('tplEncoding') ? $('tplEncoding').value : (tpl.encoding || 'utf-8-sig'),
    format_options: {
      derive_line_taxes: $('tplDeriveTaxes') ? $('tplDeriveTaxes').checked : true,
      disc_percent_mode: $('tplDiscMode') ? $('tplDiscMode').value : 'preserve',
      decimal_mode: $('tplDecimalMode') ? $('tplDecimalMode').value : 'preserve',
    },
  };
  try {
    await apiFetch(`/api/templates/${tpl.id}`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    await loadTemplates();
    toast('Template settings saved.');
  } catch (err) { toast(err.message); }
}

// --- Auth & Health ---

async function loadCurrentUser() {
  try {
    const data = await apiFetch('/api/auth/me');
    const u = data.user || {};
    state.username = u.username || null;
    state.isAdmin = u.role === 'admin';
    document.querySelectorAll('[data-admin]').forEach(el => {el.hidden = !state.isAdmin;});
    const label = u.name || u.username || 'MF';
    $('userAvatar').textContent = label.split(/\s+/).filter(Boolean).map((w) => w[0]).join('').slice(0, 2).toUpperCase() || 'MF';
    $('userAvatar').title = `${label} (${u.role || 'operator'})`;
    return true;
  } catch { return false; }
}

async function checkHealth() {
  try {
    const data = await apiFetch('/api/health');
    state.maxPages = Number(data.max_session_photos || data.max_invoice_pages || 40);
    state.maxFileBytes = data.max_file_bytes || state.maxFileBytes;
    state.maxTotalBytes = data.max_total_upload_bytes || state.maxTotalBytes;
    state.imagesPerRequest = Number(data.images_per_request || 3);
    if ($('gridScan') && !state.gridScanTouched && data.extraction_mode) {
      $('gridScan').checked = data.extraction_mode !== 'legacy';
    }
    if ($('gridRereadCapText') && data.row_rereads !== undefined) {
      const cap = Number(data.row_rereads);
      $('gridRereadCapText').textContent = cap > 0
        ? `Up to ${cap} focused AI check${cap === 1 ? '' : 's'} per invoice`
        : 'Focused AI checks disabled';
    }
    renderPhotos();
    $('aiStatus').classList.toggle('online', Boolean(data.ai_configured));
    const modelLabel = {gemini:'Gemini', nvidia: 'Nemotron Omni', zai: 'GLM-4.6V-Flash', groq: 'Groq', openai: 'OpenAI'}[data.ai_provider] || data.ai_provider || 'AI';
    $('aiStatus').title = data.ai_configured ? data.model : 'AI not configured';
    $('aiStatus').innerHTML = `<span class="status-dot"></span><span>${data.ai_configured ? escapeHtml(modelLabel) : 'AI not configured'}</span>`;
    $('storageNotice').hidden = !data.temporary_storage;
    state.persistentStorage = data.persistent_storage === true;
    const trial = data.ai_provider === 'nvidia';
    $('apiNotice').hidden = Boolean(data.ai_configured) && !trial;
    if (!data.ai_configured) $('apiNotice').textContent = data.error || `Ask the server administrator to configure ${modelLabel}.`;
    if (trial) {
      $('apiNotice').textContent = (data.ai_configured ? '' : 'Set NVIDIA_API_KEY on the server. ') +
        'NVIDIA trial for synthetic invoices only. Do not upload real financial, personal or confidential data.';
    }
  } catch {
    $('aiStatus').innerHTML = '<span class="status-dot"></span><span>Backend unavailable</span>';
  }
}

// --- Event Wiring ---

function wireEvents() {
  document.querySelectorAll('.nav-item, .mobile-nav-item[data-view]').forEach((b) => b.addEventListener('click', () => navigate(b.dataset.view)));
  $('mobileMenu').addEventListener('click', () => $('sidebar').classList.toggle('open'));
  $('logoutBtn').addEventListener('click', async () => {
    const currentUser = state.username;
    if (!state.persistentStorage) {
      await window.MediFlowVault?.flushPendingSave?.(currentUser, apiFetch, updateVaultStatus).catch(() => {});
    }
    let persistent = false;
    try {
      const res = await fetch('/api/auth/logout', {method: 'POST'});
      if (!res.ok) {
        toast(`Sign out failed (HTTP ${res.status}). Device backup kept.`);
        return;
      }
      const data = await res.json().catch(() => ({}));
      persistent = data?.persistent_storage === true;
    } catch {
      toast('Could not reach server to sign out. Device backup kept.');
      return;
    }
    if (persistent) {
      await window.MediFlowVault?.clearUser?.(currentUser).catch(() => {});
      try { sessionStorage.removeItem('mediflow_vault_kept'); } catch {}
    } else {
      try { sessionStorage.setItem('mediflow_vault_kept', '1'); } catch {}
    }
    window.location.replace('/login');
  });

  // Upload & camera — use native OS Camera app for razor-sharp 12MP+ invoice clarity on mobile!
  $('cameraBtn').addEventListener('click', () => isCameraMode() ? openNativeCamera() : openCameraViewfinder());
  $('mobileQuickScan')?.addEventListener('click', () => { navigate('scan'); openNativeCamera(); });
  $('cameraStatusPill')?.addEventListener('click', () => state.cameraPermission === 'granted' ? openCameraViewfinder() : showCameraPermissionModal());
  $('cameraVideo')?.addEventListener('click', focusCameraAt);
  $('enableCameraBtn')?.addEventListener('click', requestCameraPermission);
  $('skipCameraBtn')?.addEventListener('click', () => { sessionStorage.setItem('mediflow_camera_prompted', '1'); hideCameraPermissionModal(); $('galleryInput').click(); });
  $('closeCameraModal')?.addEventListener('click', closeCameraViewfinder);
  $('cameraDoneBtn')?.addEventListener('click', closeCameraViewfinder);
  $('flipCameraBtn')?.addEventListener('click', async () => { state.cameraFacing = state.cameraFacing === 'environment' ? 'user' : 'environment'; await openCameraViewfinder(); });
  $('capturePhotoBtn')?.addEventListener('click', captureFromViewfinder);
  $('cameraGalleryFallback')?.addEventListener('click', () => { closeCameraViewfinder(); $('galleryInput').click(); });

  $('galleryBtn').addEventListener('click', () => $('galleryInput').click());
  $('folderBtn')?.addEventListener('click', () => $('folderInput').click());
  $('cameraInput').addEventListener('change', (e) => { addPhotos(e.target.files); e.target.value = ''; });
  $('galleryInput').addEventListener('change', (e) => { addPhotos(e.target.files); e.target.value = ''; });
  $('folderInput')?.addEventListener('change', (e) => { addPhotos(e.target.files); e.target.value = ''; });
  $('photoList').addEventListener('click', (e) => {
    if (state.uploading) return;
    const move = e.target.closest('[data-move-photo]');
    if (move) {
      const i = Number(move.dataset.movePhoto), n = i + Number(move.dataset.direction);
      if (n >= 0 && n < state.photos.length) { [state.photos[i], state.photos[n]] = [state.photos[n], state.photos[i]]; renderPhotos(); }
      return;
    }
    const rm = e.target.closest('[data-remove-photo]');
    if (rm) { const i = Number(rm.dataset.removePhoto); URL.revokeObjectURL(state.photos[i].url); state.photos.splice(i, 1); renderPhotos(); }
  });
  $('clearPhotos').addEventListener('click', () => { if (state.uploading) return; state.photos.forEach((p) => URL.revokeObjectURL(p.url)); state.photos = []; renderPhotos(); });
  $('dropZone').addEventListener('dragover', (e) => { e.preventDefault(); $('dropZone').classList.add('dragging'); });
  $('dropZone').addEventListener('dragleave', () => $('dropZone').classList.remove('dragging'));
  $('dropZone').addEventListener('drop', (e) => { e.preventDefault(); $('dropZone').classList.remove('dragging'); addPhotos(e.dataTransfer.files); });

  $('extractBtn').addEventListener('click', () => uploadSession(true));
  $('uploadOnlyBtn').addEventListener('click', () => uploadSession(false));
  for (const [id, action] of Object.entries({ocrDownloadBtn:'install', ocrRetryInitBtn:'retry',
      ocrReinstallBtn:'install', ocrDeleteBtn:'delete', ocrCheckUpdateBtn:'verify'})) {
    $(id).addEventListener('click', () => setupOcr(action));
  }
  $('ocrCancelBtn').addEventListener('click', () => setupController?.abort());

  // Session actions
  $('reclassifySessionBtn').addEventListener('click', () => processSavedScan(state.session.id, 'group'));
  $('resumeScanBtn').addEventListener('click', () => processSavedScan(state.session.id));
  $('extractAllPendingBtn').addEventListener('click', () => processSavedScan(state.session.id));
  $('newGroupBtn').addEventListener('click', async () => {
    if (!state.session) return;
    const label = window.prompt('Name for the new invoice group:', 'Manual invoice group');
    if (!label) return;
    try {
      const grp = await apiFetch(`/api/sessions/${state.session.id}/groups`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({label})});
      await refreshSessionAndGroup(grp.id);
    } catch (err) { toast(err.message); }
  });
  $('groupsGrid').addEventListener('click', async (e) => {
    const mergeBtn = e.target.closest('[data-merge-from]');
    if (mergeBtn) {
      if (state.processing) return toast('Wait until processing finishes.');
      if (state.headerDrafts.has(mergeBtn.dataset.mergeFrom)) return toast('Save or discard the header edits before merging.');
      e.stopPropagation();
      const srcId = mergeBtn.dataset.mergeFrom;
      const others = (state.session?.groups || []).filter((g) => g.id !== srcId);
      if (!others.length) return;
      const choice = window.prompt(`Merge into which group?\n${others.map((g, i) => `${i + 1}: ${g.label}`).join('\n')}`, '1');
      const idx = Number(choice) - 1;
      if (!Number.isInteger(idx) || !others[idx]) return;
      try {
        const merged = await apiFetch('/api/groups/merge', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({source_group_id: srcId, target_group_id: others[idx].id})});
        await refreshSessionAndGroup(merged.id);
        toast('Groups merged.');
      } catch (err) { toast(err.message); }
      return;
    }
    const card = e.target.closest('[data-select-group]');
    if (card) selectGroup(card.dataset.selectGroup);
  });

  $('invoiceLayouts').addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.target;
    const group = getSelectedGroup();
    const page = group?.pages.find(p => p.id === form.dataset.layoutPhoto);
    if (!page || state.headerDrafts.has(group.id)) return toast('Save header changes before applying columns.');
    const btn = form.querySelector('button');
    btn.disabled = true;
    try {
      await apiFetch(`/api/groups/${group.id}/layouts/${page.id}`, {
        method: 'PUT', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({
          keys: [...form.querySelectorAll('select')]
            .sort((a, b) => Number(a.dataset.colIndex ?? 0) - Number(b.dataset.colIndex ?? 0))
            .map(s => s.value),
          fingerprint: page.identity.layout.fingerprint, remember: form.elements.remember.checked,
          updated_at: group.updated_at}),
      });
      await refreshSessionAndGroup(group.id);
      toast('Column mapping applied.');
    } catch (err) { toast(err.message); }
    finally { btn.disabled = false; }
  });

  // Group review actions
  $('batchStrip').addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-retry-batch]'); if (!btn) return;
    btn.disabled = true; btn.textContent = 'Retrying…';
    try {
      const {result} = await apiFetch(`/api/batches/${btn.dataset.retryBatch}/retry`, {method: 'POST'}, 600000);
      await refreshSessionAndGroup();
      toast(result.status === 'succeeded' ? 'Batch completed.' : (result.error || 'Batch cancelled.'));
    } catch (err) {
      btn.disabled = false;
      btn.textContent = '↻ Retry';
      toast(err.message);
    }
  });
  $('viewOriginalBtn').addEventListener('click', () => { state.photoVariant = 'original'; const g = getSelectedGroup(); if (g) renderPhotoViewer(g); });
  $('viewEnhancedBtn').addEventListener('click', () => { state.photoVariant = 'enhanced'; const g = getSelectedGroup(); if (g) renderPhotoViewer(g); });
  $('viewerThumbs').addEventListener('click', (e) => {
    const b = e.target.closest('[data-select-photo]'); if (!b) return;
    state.selectedPhotoId = b.dataset.selectPhoto; const g = getSelectedGroup(); if (g) renderPhotoViewer(g);
  });
  $('movePageBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(), targetId = $('movePageTarget').value;
    if (!g || !state.selectedPhotoId || !targetId) return;
    try {
      await apiFetch(`/api/groups/${g.id}/move-page`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({photo_id: state.selectedPhotoId, target_group_id: targetId})});
      await refreshSessionAndGroup(g.id); toast('Page moved.');
    } catch (err) { toast(err.message); }
  });
  $('splitPageBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g || !state.selectedPhotoId) return;
    try {
      const ng = await apiFetch(`/api/groups/${g.id}/split`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({photo_ids: [state.selectedPhotoId]})});
      await refreshSessionAndGroup(ng.id); toast('Page split into a new invoice group.');
    } catch (err) { toast(err.message); }
  });
  $('pageRoleSelect').addEventListener('change', async () => {
    const g = getSelectedGroup(); if (!g || !state.selectedPhotoId) return;
    try {
      await apiFetch(`/api/groups/${g.id}/pages/${state.selectedPhotoId}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({role: $('pageRoleSelect').value})});
      await refreshSessionAndGroup(g.id); toast('Page role updated.');
    } catch (err) { renderPhotoViewer(getSelectedGroup()); toast(err.message); }
  });
  $('headerFields').addEventListener('input', e => {
    const g = getSelectedGroup();
    const field = e.target.dataset.headerField;
    if (!g || !field) return;
    const draft = state.headerDrafts.get(g.id) || {};
    draft[field] = e.target.value;
    state.headerDrafts.set(g.id, draft);
    guardDraft(g);
  });
  $('discardHeader').addEventListener('click', () => {
    state.headerDrafts.delete(state.selectedGroupId);
    renderSelectedGroup();
  });
  $('saveHeaderBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g) return;
    const draft = state.headerDrafts.get(g.id);
    if (!draft) return toast('No header changes to save.');
    const payload = Object.fromEntries(Object.entries(draft).map(([key,value])=>[key,value.trim() || null]));
    $('headerFields').inert = true;
    try {
      await apiFetch(`/api/groups/${g.id}/header`, {method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
      state.headerDrafts.delete(g.id);
      await refreshSessionAndGroup();
      toast('Header saved and revalidated.');
    } catch (err) { toast(err.message); }
    finally { $('headerFields').inert = false; }
  });
  $('warningList').addEventListener('click', async (e) => {
    if (e.target.closest('[data-rescan]')) {
      const g = getSelectedGroup();
      if (!g || state.uploading || state.processing) return;
      if (state.photos.length) return toast('Clear the current photo queue before preparing a new scan.');
      if (state.headerDrafts.has(g.id)) return toast('Save or discard header edits first.');
      lockQueue(true);
      try {
        const files = [];
        for (const page of g.pages.filter(p => !p.is_duplicate_of && p.role === 'invoice_page')) {
          const response = await fetch(page.original_url, {signal:AbortSignal.timeout(30000)});
          if (!response.ok) throw Error('Unable to load the original page. Choose all photos again.');
          const blob = await response.blob();
          files.push(new File([blob], page.original_filename, {type:blob.type}));
        }
        if (state.selectedGroupId !== g.id) return;
        lockQueue(false);
        addPhotos(files);
        $('uploadLayout').scrollIntoView({block:'start'});
        toast('Originals queued for a new scan. Add the missing pages, then scan together. The old scan stays in History.', 6000);
      } catch (err) { toast(err.message); }
      finally { lockQueue(false); }
      return;
    }
    if (e.target.closest('[data-map-columns]')) {
      const first = [...$('invoiceLayouts').querySelectorAll('select')].find(s => !s.value)
        || $('invoiceLayouts').querySelector('details[open] select');
      if (first) {
        first.closest('details').open = true;
        first.scrollIntoView({block:'center'});
        first.focus({preventScroll:true});
      } else $('invoiceLayouts').scrollIntoView({block:'center'});
      return;
    }
    const compare = e.target.closest('[data-review-field]');
    if (compare) {
      if (state.headerDrafts.has(state.selectedGroupId)) return toast('Save or discard the header changes first.');
      const row = [...$('evidenceList').querySelectorAll('[data-field]')].find(r => r.dataset.field === compare.dataset.reviewField);
      if (!row) return toast('Wait for the evidence or run Verify with OCR again.');
      const details = row.closest('details');
      if (details) details.open = true;
      row.scrollIntoView({block:'center'});
      row.querySelector('button')?.focus({preventScroll:true});
      return;
    }
    const edit = e.target.closest('[data-edit-issue]');
    if (edit) {
      const issue = getSelectedGroup()?.issues.find(i => i.id === edit.dataset.editIssue);
      if (!issue) return;
      if (issue.item_id) openItemEditor(issue.item_id);
      else $('headerPanel').open = true;
      const key = issue.item_id ? 'itemField' : 'headerField';
      const container = issue.item_id ? $('itemModalFields') : $('headerFields');
      const input = [...container.querySelectorAll('input')].find(el => el.dataset[key] === issue.field);
      if (input) {
        input.focus();
        input.select();
      }
      return;
    }
    const useRowOcr = e.target.closest('[data-use-row-ocr]');
    if (useRowOcr) {
      const itemId = useRowOcr.dataset.useRowOcr;
      const field = useRowOcr.dataset.field;
      const value = useRowOcr.dataset.ocrValue;
      useRowOcr.disabled = true;
      try {
        await apiFetch(`/api/items/${itemId}`, {
          method: 'PATCH',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({[field]: value}),
        });
        await refreshSessionAndGroup();
        toast('Kept OCR value.');
      } catch (err) {
        useRowOcr.disabled = false;
        toast(err.message);
      }
      return;
    }
    const btn = e.target.closest('[data-ack-issue]'); if (!btn) return;
    btn.disabled = true;
    try { await apiFetch(`/api/issues/${btn.dataset.ackIssue}/acknowledge`, {method: 'POST'}); await refreshSessionAndGroup(); toast('Warning confirmed.'); }
    catch (err) { btn.disabled = false; toast(err.message); }
  });
  $('verifyEvidenceBtn')?.addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g) return;
    const btn = $('verifyEvidenceBtn'); btn.disabled = true; btn.textContent = 'Running OCR…';
    try {
      const {ocr_summary:summary} = await apiFetch(`/api/groups/${g.id}/evidence/verify`, {method:'POST'}, 600000);
      if (g.id !== state.selectedGroupId) return;
      await refreshSessionAndGroup();
      const message = summary.pages_scanned
        ? `${summary.pages_scanned} pages read · ${summary.bypassed_server_ocr} local · ${summary.pages_scanned-summary.bypassed_server_ocr} server. ${summary.conflicts+summary.row_conflicts+summary.extra_row_candidates} differences.`
        : 'No readable text. Check the photo and server OCR availability.';
      $('scanReport').textContent = message;
      toast(message);
    } catch (err) { toast(err.message); }
    finally { btn.disabled = state.headerDrafts.has(state.selectedGroupId); btn.textContent = 'Verify with OCR'; }
  });
  $('evidenceList').addEventListener('click', async (e) => {
    const g = getSelectedGroup();
    const row = e.target.closest('[data-version]');
    const btn = e.target.closest('[data-confirm-evidence],[data-edit-evidence],[data-keep-evidence]');
    if (!g || !row || !btn || row.dataset.group !== g.id || state.headerDrafts.has(g.id)) return;
    const keep = btn.dataset.keepEvidence;
    const field = keep || btn.dataset.editEvidence || btn.dataset.confirmEvidence;
    const edit = Boolean(keep || btn.dataset.editEvidence);
    const next = keep ? g.header[field] : btn.dataset.ocrValue || (edit ? window.prompt(`Exact printed ${field.replaceAll('_',' ')}`, btn.dataset.currentVal || '') : null);
    if (edit && !next?.trim()) return;
    btn.disabled = true;
    try {
      await apiFetch(`/api/groups/${g.id}/evidence/${encodeURIComponent(field)}${edit ? '' : '/confirm'}`, {
        method:edit ? 'PATCH' : 'POST',
        headers:{'Content-Type':'application/json','If-Match':`"${row.dataset.version}"`},
        body:edit ? JSON.stringify({raw_value:next.trim()}) : undefined,
      });
      toast('Printed value saved to this invoice.');
    } catch (err) { toast(err.message); }
    finally { await refreshSessionAndGroup().catch(err=>toast(err.message)); }
  });
  $('itemRows').addEventListener('click', async (e) => {
    const pbtn = e.target.closest('[data-view-photo]');
    if (pbtn) {
      if (!pbtn.dataset.viewPhoto) return toast('No photo saved for this restored bill.');
      state.selectedPhotoId = pbtn.dataset.viewPhoto; const g = getSelectedGroup(); if (g) { renderPhotoViewer(g); $('viewerImage').scrollIntoView({block:'center'}); }
      return;
    }
    const ed = e.target.closest('[data-edit-item]');
    if (ed) return openItemEditor(ed.dataset.editItem);
    const del = e.target.closest('[data-delete-item]');
    if (del) {
      if (!window.confirm('Remove this medicine row from the invoice?')) return;
      try { await apiFetch(`/api/items/${del.dataset.deleteItem}`, {method: 'DELETE'}); await refreshSessionAndGroup(); toast('Medicine row deleted.'); } catch (err) { toast(err.message); }
    }
  });
  $('addItemBtn').addEventListener('click', () => openItemEditor(null));
  $('closeItemModal').addEventListener('click', closeItemEditor);
  $('cancelItemEdit').addEventListener('click', closeItemEditor);
  $('saveItemEdit').addEventListener('click', saveItemEditor);
  $('itemModal').addEventListener('click', (e) => { if (e.target === $('itemModal')) closeItemEditor(); });

  $('exportFormat').addEventListener('change', () => {
    $('exportBtn').textContent = $('exportFormat').value === 'xlsx' ? 'Download Excel ↓' : 'Download CSV ↓';
  });
  $('groupTemplateSelect').addEventListener('change', async () => {
    const g = getSelectedGroup(); if (!g) return;
    const select = $('groupTemplateSelect');
    select.disabled = true;
    try {
      await apiFetch(`/api/groups/${g.id}/template?template_id=${encodeURIComponent(select.value)}`, {method:'PATCH'});
      state.defaultFormatGroupId = null;
      await refreshSessionAndGroup();
    } catch (err) {
      if (state.selectedGroupId === g.id) select.value = g.template_id;
      toast(err.message);
    } finally { select.disabled = false; }
  });
  $('previewExportBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g || state.headerDrafts.has(g.id)) return;
    const format = $('exportFormat').value;
    try {
      const data = await apiFetch(`/api/groups/${g.id}/preview-export?format=${format}`, {method:'POST'});
      if (state.selectedGroupId !== g.id || format !== $('exportFormat').value || state.headerDrafts.has(g.id)) return;
      $('previewNote').textContent = !data.formula_like ? '' : ({
        import: 'This file contains formula-like text. Import directly into MediVision. Avoid opening it in a spreadsheet.',
        csv: 'An apostrophe protects formula-like text. Use exact CSV for direct imports.',
        xlsx: 'Cells are stored as text.',
      })[format];
      $('previewModalTitle').textContent = `${data.template_name} (${data.total_rows} rows)`;
      $('previewTableWrap').innerHTML = `<table class="review-table"><thead><tr>${data.headers.map((h) => `<th>${escapeHtml(h)}</th>`).join('')}</tr></thead><tbody>${data.rows.map((r) => `<tr>${r.map((c) => `<td>${escapeHtml(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
      $('previewModal').hidden = false;
    } catch (err) { toast(err.message); }
  });
  $('closePreviewModal').addEventListener('click', () => $('previewModal').hidden = true);
  $('closePreviewBtn').addEventListener('click', () => $('previewModal').hidden = true);
  $('supplierSuggestionBar')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-apply-supplier]');
    const g = getSelectedGroup();
    if (!btn || !g) return;
    btn.disabled = true;
    try {
      await apiFetch(`/api/groups/${g.id}/apply-supplier`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({supplier_id: btn.dataset.applySupplier}),
      });
      await refreshSessionAndGroup(g.id);
      toast('Saved supplier settings applied.');
    } catch (err) { toast(err.message); btn.disabled = false; }
  });
  $('approveGroupBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g) return;
    const remember = $('rememberSupplierChk') ? $('rememberSupplierChk').checked : true;
    try {
      const res = await apiFetch(`/api/groups/${g.id}/approve`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({notes: 'Operator approved', remember_supplier: remember}),
      });
      await refreshSessionAndGroup(g.id);
      const l = res.learned;
      if (l && l.learned) {
        const parts = [];
        if (l.layouts_saved) parts.push(`${l.layouts_saved} layout${l.layouts_saved === 1 ? '' : 's'}`);
        if (l.saved_template_name) parts.push(`CSV "${l.saved_template_name}"`);
        if (l.codes_learned) parts.push(`${l.codes_learned} item code${l.codes_learned === 1 ? '' : 's'}`);
        toast(`Approved & remembered ${l.supplier_name}${parts.length ? ` (${parts.join(', ')})` : ''}.`);
      } else {
        toast('Invoice approved for export.');
      }
    } catch (err) {
      await refreshSessionAndGroup(g.id).catch(() => {});
      toast(err.message, 5500);
    }
  });
  $('exportBtn').addEventListener('click', async () => {
    const g = getSelectedGroup(); if (!g || state.headerDrafts.has(g.id)) return;
    const format = $('exportFormat').value;
    if (format === 'import' && !window.confirm('Exact CSV preserves formula-like text. Use it only for direct import into MediVision. Continue?')) return;
    const button = $('exportBtn');
    button.disabled = true;
    try {
      const res = await fetch(`/api/groups/${g.id}/export?format=${format}`, {method:'POST'});
      if (res.status === 401) return window.location.replace('/login');
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || `Export failed (HTTP ${res.status}).`);
      }
      const blob = await res.blob();
      const match = (res.headers.get('content-disposition') || '').match(/filename="([^"]+)"/);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = match ? match[1] : 'MediFlow.' + (format === 'xlsx' ? 'xlsx' : 'csv');
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      if (state.selectedGroupId === g.id) $('step4').classList.add('done');
      if (state.username && window.MediFlowVault) {
        window.MediFlowVault.scheduleSave(state.username, apiFetch, updateVaultStatus);
      }
      toast('Export archived. Download started.');
    } catch (err) { toast(err.message, 5500); }
    finally {
      if (state.selectedGroupId === g.id) {
        await refreshSessionAndGroup().catch(() => toast('Reopen this scan to check its archive.'));
      }
    }
  });

  // History & device backup
  $('vaultExportBtn')?.addEventListener('click', async () => {
    try {
      await window.MediFlowVault?.exportBackupFile(state.username, apiFetch);
      toast('Backup file downloaded.');
    } catch (err) { toast(err.message); }
  });
  $('vaultImportBtn')?.addEventListener('click', () => $('vaultImportInput')?.click());
  $('vaultImportInput')?.addEventListener('change', async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file || !window.MediFlowVault) return;
    try {
      await window.MediFlowVault.importBackupFile(file, state.username, apiFetch, {
        onRestored: handleVaultRestored,
        onStatus: updateVaultStatus,
      });
    } catch (err) { toast(err.message); }
  });
  $('prevHistory').addEventListener('click', () => loadHistory(Math.max(0,state.historyOffset-50)));
  $('nextHistory').addEventListener('click', () => loadHistory(state.historyOffset+50));
  $('historyList').addEventListener('click', async (e) => {
    const openBtn = e.target.closest('[data-open-session]');
    if (openBtn) {
      if (state.uploading || state.processing) return toast('Wait for the active scan to finish.');
      const id = openBtn.dataset.openSession;
      const seq = ++state.historySeq;
      try {
        const job = await apiFetch(`/api/sessions/${id}/progress`);
        const s = await apiFetch(`/api/sessions/${id}`);
        if (seq !== state.historySeq || state.uploading || state.processing) return;
        navigate('scan');
        openSession(s);
        if (job.status === 'running') await processSavedScan(id, 'follow');
        else if (job.error) $('scanReport').textContent = job.error;
      } catch (err) { toast(err.message); }
      return;
    }
    const id = e.target.closest('[data-delete-session]')?.dataset.deleteSession;
    if (!id || !window.confirm('Permanently delete this scan, photos, edits and archived exports?')) return;
    try {
      const saved = await apiFetch(`/api/sessions/${id}`);
      await apiFetch(`/api/sessions/${id}`, {method:'DELETE'});
      for (const group of saved.groups) state.headerDrafts.delete(group.id);
      if (state.session?.id === id) {
        state.session = state.selectedGroupId = state.selectedPhotoId = null;
        state.evidenceSeq++;
        $('sessionDashboard').hidden = $('reviewSection').hidden = true;
        $('scanReport').textContent = '';
        $('groupsGrid').innerHTML = $('archiveLinks').innerHTML = $('evidenceList').innerHTML = '';
        for (const step of ['step1','step2','step3','step4']) $(step).classList.remove('done','current');
        $('step1').classList.add('current');
      }
      await loadHistory();
      toast('Session deleted.');
    } catch (err) { toast(err.message); }
  });

  // Suppliers
  $('newSupplierBtn').addEventListener('click', () => openSupplierModal(null));
  $('closeSupplierModal').addEventListener('click', () => $('supplierModal').hidden = true);
  $('cancelSupplierBtn').addEventListener('click', () => $('supplierModal').hidden = true);
  $('saveSupplierBtn').addEventListener('click', saveSupplier);
  $('addSupCodeRowBtn')?.addEventListener('click', () => appendSupCodeRow());
  $('supCodeRows')?.addEventListener('click', (e) => {
    const rm = e.target.closest('[data-remove-sup-code]');
    if (rm) rm.closest('.sup-code-row')?.remove();
  });
  $('gridScan')?.addEventListener('change', () => { state.gridScanTouched = true; });
  $('suppliersList').addEventListener('click', async (e) => {
    const ed = e.target.closest('[data-edit-supplier]');
    if (ed) return openSupplierModal(state.suppliers.find((s) => s.id === ed.dataset.editSupplier));
    const del = e.target.closest('[data-delete-supplier]');
    if (del && window.confirm('Delete this supplier profile?')) {
      try { await apiFetch(`/api/suppliers/${del.dataset.deleteSupplier}`, {method: 'DELETE'}); await loadSuppliers(); toast('Supplier deleted.'); } catch (err) { toast(err.message); }
    }
  });
  $('savedLayoutsList')?.addEventListener('submit', async (e) => {
    const form = e.target.closest('[data-saved-layout-idx]');
    if (!form) return;
    e.preventDefault();
    const lay = state.layouts[Number(form.dataset.savedLayoutIdx)];
    if (!lay) return;
    const keys = [...form.querySelectorAll('[data-layout-col]')].map((s) => s.value);
    const btn = form.querySelector('button[type="submit"]');
    if (btn) btn.disabled = true;
    try {
      await apiFetch(`/api/layouts/${encodeURIComponent(lay.gstin)}/${lay.fingerprint}`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({keys}),
      });
      await loadLayouts();
      toast('Saved column layout updated.');
    } catch (err) { toast(err.message); }
    finally { if (btn) btn.disabled = false; }
  });
  $('savedLayoutsList')?.addEventListener('click', async (e) => {
    const del = e.target.closest('[data-delete-layout]');
    if (!del) return;
    const lay = state.layouts[Number(del.dataset.deleteLayout)];
    if (!lay || !window.confirm(`Delete saved column layout for ${lay.supplier_name || lay.gstin}?`)) return;
    try {
      await apiFetch(`/api/layouts/${encodeURIComponent(lay.gstin)}/${lay.fingerprint}`, {method: 'DELETE'});
      await loadLayouts();
      toast('Saved column layout deleted.');
    } catch (err) { toast(err.message); }
  });

  // Templates
  $('templateInput').addEventListener('change', async (e) => {
    const file = e.target.files?.[0]; if (!file) return;
    const form = new FormData(); form.append('file', file);
    try {
      const tpl = await apiFetch('/api/templates/upload', {method: 'POST', body: form});
      state.activeTemplateId = tpl.id;
      await loadTemplates();
      toast(`Uploaded template "${tpl.name}".`);
    } catch (err) { toast(err.message); }
    e.target.value = '';
  });
  $('savedTemplatesList').addEventListener('click', (e) => {
    const b = e.target.closest('[data-select-tpl]'); if (!b) return;
    state.activeTemplateId = b.dataset.selectTpl; renderTemplatesView();
  });
  $('mappingRows').addEventListener('change', (e) => {
    const tpl = getActiveTemplate(); if (!tpl || !e.target.matches('[data-map-header]')) return;
    const col = tpl.headers[Number(e.target.dataset.mapHeader)];
    const fixed = document.querySelector(`[data-fixed-header="${e.target.dataset.mapHeader}"]`);
    if (fixed) fixed.disabled = e.target.value !== 'constant.value';
    tpl.mapping[col] = e.target.value;
  });
  $('mappingRows').addEventListener('input', (e) => {
    const tpl = getActiveTemplate(); if (!tpl || !e.target.matches('[data-fixed-header]')) return;
    tpl.mapping[`${tpl.headers[Number(e.target.dataset.fixedHeader)]}__fixed`] = e.target.value;
  });
  $('saveMappingBtn').addEventListener('click', saveActiveTemplateMapping);
  $('setDefaultTplBtn').addEventListener('click', async () => {
    const tpl = getActiveTemplate(); if (!tpl) return;
    try { await apiFetch(`/api/templates/${tpl.id}`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: tpl.name, mapping: tpl.mapping, is_default: true})}); await loadTemplates(); toast('Default template updated.'); } catch (err) { toast(err.message); }
  });
  $('deleteTplBtn').addEventListener('click', async () => {
    const tpl = getActiveTemplate(); if (!tpl || !window.confirm(`Delete template "${tpl.name}"?`)) return;
    try { await apiFetch(`/api/templates/${tpl.id}`, {method: 'DELETE'}); state.activeTemplateId = null; await loadTemplates(); toast('Template deleted.'); } catch (err) { toast(err.message); }
  });
  $('autoMapBtn').addEventListener('click', () => toast('New templates are auto-mapped on upload. Adjust any column below and click Save.'));

  // PWA install & global shortcuts
  window.addEventListener('beforeunload', event => {
    if (!state.headerDrafts.size && !state.photos.length) return;
    event.preventDefault();
    event.returnValue = true;
  });
  window.addEventListener('beforeinstallprompt', (e) => { e.preventDefault(); state.deferredInstallPrompt = e; $('installPwaBtn').hidden = false; });
  $('installPwaBtn')?.addEventListener('click', async () => {
    if (!state.deferredInstallPrompt) return;
    state.deferredInstallPrompt.prompt(); await state.deferredInstallPrompt.userChoice.catch(() => {});
    state.deferredInstallPrompt = null; $('installPwaBtn').hidden = true;
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (!$('itemModal').hidden) closeItemEditor();
      else if (!$('cameraModal').hidden) closeCameraViewfinder();
      else if (!$('previewModal').hidden) $('previewModal').hidden = true;
      else if (!$('supplierModal').hidden) $('supplierModal').hidden = true;
      else if (!$('cameraPermissionModal').hidden) hideCameraPermissionModal();
    } else if ((e.key === ' ' || e.key === 'Enter') && !$('cameraModal').hidden && document.activeElement?.tagName !== 'BUTTON') {
      e.preventDefault(); captureFromViewfinder();
    }
  });
}

function updateVaultStatus(status) {
  const el = $('vaultStatusText');
  if (!el || !status) return;
  if (status.available === false) {
    el.textContent = 'Device storage unavailable in this browser. Use Export backup to save a copy.';
    return;
  }
  if (status.error) {
    el.textContent = status.error;
    return;
  }
  const c = status.counts || {};
  const kb = status.sizeBytes ? ` · ${(status.sizeBytes / 1024).toFixed(status.sizeBytes > 10240 ? 0 : 1)} KB` : '';
  const when = status.savedAt ? ` · Saved ${new Date(status.savedAt).toLocaleString()}` : '';
  const offline = status.offline ? ' (offline copy)' : '';
  const keepNote = state.persistentStorage ? '' : ' · Kept on this device when you sign out';
  el.textContent = `${c.suppliers || 0} suppliers · ${c.templates || 0} templates · ${c.layouts || 0} layouts · ${c.groups || 0} invoices${kb}${when}${offline} · No photos${keepNote}`;
}

async function handleVaultRestored(res) {
  const r = res?.restored || {};
  const total = (r.suppliers || 0) + (r.templates || 0) + (r.layouts || 0) + (r.groups || 0);
  await Promise.allSettled([loadTemplates(), loadSuppliers(), loadLayouts(), loadHistory(0)]);
  if (total > 0) {
    const skipped = res?.skipped_shared ? ` (${res.skipped_shared} shared item(s) skipped — admin only).` : '.';
    toast(`Restored saved data (${r.suppliers || 0} suppliers, ${r.templates || 0} templates, ${r.layouts || 0} layouts, ${r.groups || 0} invoices)${skipped}`, 5000);
  } else if (res?.skipped_shared) {
    toast(`${res.skipped_shared} shared item(s) skipped — ask an admin to restore suppliers/templates/layouts.`, 5000);
  }
}

async function init() {
  wireEvents();
  applyModeUI();
  const ok = await loadCurrentUser();
  if (!ok) return;
  await loadTemplates();
  if (window.MediFlowVault && state.username) {
    window.MediFlowVault.syncOnStartup(state.username, apiFetch, {
      onRestored: handleVaultRestored,
      onStatus: updateVaultStatus,
    });
  }
  checkHealth();
  refreshOcrStatus();
  if (isCameraMode()) {
    await detectCameraPermission();
    const alreadyPrompted = sessionStorage.getItem('mediflow_camera_prompted') === '1';
    if (!alreadyPrompted && state.cameraPermission === 'prompt') showCameraPermissionModal();
  }
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
}

document.addEventListener('DOMContentLoaded', init);
