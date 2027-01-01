import { MODEL_ASSETS, MODEL_MANIFEST, TOTAL_MODEL_BYTES } from './model-manifest.js';

const DB_NAME = 'mediflow_ocr_models_v1';
const DB_VERSION = 1;
const STORE_MODELS = 'models';
const STORE_META = 'meta';
const META_MANIFEST_KEY = 'manifest';
const META_INIT_KEY = 'lastInit';

function openDb() {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('IndexedDB is unavailable in this browser.'));
      return;
    }
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    let abandoned = false;
    const fail = err => {
      abandoned = true;
      clearTimeout(timer);
      reject(err);
    };
    const timer = setTimeout(() => fail(Error('Opening device storage timed out. Close other tabs and retry.')), 15000);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_MODELS)) {
        db.createObjectStore(STORE_MODELS, { keyPath: 'id' });
      }
      if (!db.objectStoreNames.contains(STORE_META)) {
        db.createObjectStore(STORE_META, { keyPath: 'key' });
      }
    };
    req.onblocked = () => fail(new Error('Close other MediFlow tabs and retry OCR setup.'));
    req.onsuccess = () => {
      clearTimeout(timer);
      if (abandoned) return req.result.close();
      req.result.onversionchange = () => req.result.close();
      resolve(req.result);
    };
    req.onerror = () => fail(req.error || new Error('Failed to open OCR model database.'));
  });
}

function idbGet(db, storeName, key) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readonly');
    const req = tx.objectStore(storeName).get(key);
    const timer = setTimeout(() => reject(Error('Reading stored OCR models timed out.')), 15000);
    tx.oncomplete = () => { clearTimeout(timer); resolve(req.result || null); };
    tx.onabort = () => { clearTimeout(timer); reject(tx.error || Error('IndexedDB read failed.')); };
  });
}

function commit(db, write) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction([STORE_MODELS, STORE_META], 'readwrite');
    const timer = setTimeout(() => {
      try { tx.abort(); } catch { /* Already committed */ }
      reject(Error('Saving OCR models timed out. Check device storage.'));
    }, 30000);
    tx.oncomplete = () => { clearTimeout(timer); resolve(); };
    tx.onabort = () => { clearTimeout(timer); reject(tx.error || Error('Device storage transaction aborted.')); };
    try {
      write(tx.objectStore(STORE_MODELS), tx.objectStore(STORE_META));
    } catch (err) {
      clearTimeout(timer);
      tx.abort();
      reject(err);
    }
  });
}

export async function sha256Hex(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export async function estimateStorage() {
  if (!navigator.storage || !navigator.storage.estimate) {
    return { supported: false, quota: null, usage: null, available: null };
  }
  let timer;
  const est = await Promise.race([
    navigator.storage.estimate().catch(() => ({})),
    new Promise(resolve => { timer = setTimeout(() => resolve({}), 3000); }),
  ]).finally(() => clearTimeout(timer));
  const quota = typeof est.quota === 'number' ? est.quota : null;
  const usage = typeof est.usage === 'number' ? est.usage : null;
  const available = quota !== null && usage !== null ? Math.max(0, quota - usage) : null;
  return { supported: true, quota, usage, available };
}

export async function requestPersistentStorage() {
  if (!navigator.storage || !navigator.storage.persist) return false;
  try {
    return await navigator.storage.persist();
  } catch {
    return false;
  }
}

export async function getInstalledStatus() {
  let db;
  try {
    db = await openDb();
    const manifestRec = await idbGet(db, STORE_META, META_MANIFEST_KEY);
    const lastInitRec = await idbGet(db, STORE_META, META_INIT_KEY);
    const det = await idbGet(db, STORE_MODELS, 'det');
    const rec = await idbGet(db, STORE_MODELS, 'rec');
    const storage = await estimateStorage();

    if (!manifestRec || !det || !rec) {
      return {
        installed: false,
        corrupted: Boolean(manifestRec && (!det || !rec)),
        reason: manifestRec && (!det || !rec) ? 'Model files missing from device storage.' : null,
        manifest: MODEL_MANIFEST,
        installedManifest: manifestRec?.value || null,
        storedBytes: (det?.size || 0) + (rec?.size || 0),
        updateAvailable: false,
        lastInitAt: lastInitRec?.value || null,
        storage,
      };
    }

    const storedBytes = (det.bytes?.byteLength || det.size || 0) + (rec.bytes?.byteLength || rec.size || 0);
    const sizeOk =
      det.bytes?.byteLength === MODEL_ASSETS[0].size &&
      rec.bytes?.byteLength === MODEL_ASSETS[1].size;
    const updateAvailable =
      !Array.isArray(manifestRec.value?.assets) || manifestRec.value.assets.length !== MODEL_ASSETS.length ||
      manifestRec.value?.modelVersion !== MODEL_MANIFEST.modelVersion ||
      manifestRec.value?.assets?.some((a, i) => a.sha256 !== MODEL_ASSETS[i]?.sha256);

    return {
      installed: sizeOk && !updateAvailable,
      corrupted: !sizeOk || Boolean(updateAvailable),
      reason: updateAvailable ? 'A new OCR model is required.' : sizeOk ? null : 'Stored model file sizes do not match manifest.',
      manifest: MODEL_MANIFEST,
      installedManifest: manifestRec.value || null,
      storedBytes,
      updateAvailable: Boolean(updateAvailable),
      lastInitAt: lastInitRec?.value || null,
      storage,
    };
  } catch (err) {
    return {
      installed: false,
      corrupted: false,
      reason: err.message || 'Unable to inspect device storage.',
      manifest: MODEL_MANIFEST,
      installedManifest: null,
      storedBytes: 0,
      updateAvailable: false,
      lastInitAt: null,
      storage: { supported: false, quota: null, usage: null, available: null },
    };
  } finally {
    db?.close();
  }
}

async function readVerifiedModels() {
  const bytes = {};
  const db = await openDb();
  try {
    for (const asset of MODEL_ASSETS) {
      const record = await idbGet(db, STORE_MODELS, asset.id);
      if (!record || !record.bytes) {
        return { valid: false, reason: `Missing ${asset.name} model file.` };
      }
      if (record.bytes.byteLength !== asset.size) {
        return { valid: false, reason: `Size mismatch for ${asset.name}.` };
      }
      const actualHash = await sha256Hex(record.bytes);
      bytes[asset.id] = record.bytes;
      if (actualHash !== asset.sha256) {
        return { valid: false, reason: `Checksum mismatch for ${asset.name}. Reinstall required.` };
      }
    }
    return { valid: true, reason: null, bytes };
  } finally {
    db.close();
  }
}

export async function downloadAndInstallModels({ onProgress, signal } = {}) {
  const storage = await estimateStorage();
  const minNeeded = TOTAL_MODEL_BYTES + 10 * 1024 * 1024; // 10 MB headroom
  if (storage.available !== null && storage.available < minNeeded) {
    throw new Error(
      `Insufficient device storage. Need ~${(minNeeded / 1024 / 1024).toFixed(0)} MB free, ` +
      `found ${(storage.available / 1024 / 1024).toFixed(1)} MB.`
    );
  }

  if (!globalThis.crypto?.subtle) throw new Error('Open MediFlow over HTTPS or localhost for device OCR.');
  void requestPersistentStorage();

  const db = await openDb();
  let downloadedTotal = 0;
  const records = [];
  const controller = new AbortController();
  const cancel = () => controller.abort(signal.reason);
  signal?.addEventListener('abort', cancel, { once: true });
  let timer;
  function resetDeadline() {
    clearTimeout(timer);
    timer = setTimeout(() => controller.abort(new Error('Model transfer stalled. Check your connection and retry.')), 45000);
  }
  try {
    for (const asset of MODEL_ASSETS) {
      onProgress?.({
        phase: 'downloading',
        assetId: asset.id,
        assetName: asset.name,
        loadedBytes: downloadedTotal,
        totalBytes: TOTAL_MODEL_BYTES,
        percent: Math.round((downloadedTotal / TOTAL_MODEL_BYTES) * 100),
      });

      signal?.throwIfAborted();
      resetDeadline();
      const resp = await fetch(asset.url, { mode: 'cors', signal: controller.signal });
      if (!resp.ok) {
        throw new Error(`Failed to download ${asset.name} (HTTP ${resp.status}).`);
      }

      // Content-Length may refer to compressed bytes.
      const expectedSize = asset.size;
      const out = new Uint8Array(expectedSize);
      let offset = 0;

      if (resp.body && resp.body.getReader) {
        const reader = resp.body.getReader();
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          resetDeadline();
          if (offset + value.byteLength > out.byteLength) {
            throw new Error(`Downloaded ${asset.name} exceeded expected size.`);
          }
          out.set(value, offset);
          offset += value.byteLength;
          const totalLoaded = downloadedTotal + offset;
          onProgress?.({
            phase: 'downloading',
            assetId: asset.id,
            assetName: asset.name,
            loadedBytes: totalLoaded,
            totalBytes: TOTAL_MODEL_BYTES,
            percent: Math.min(99, Math.round((totalLoaded / TOTAL_MODEL_BYTES) * 100)),
          });
        }
      } else {
        const buf = new Uint8Array(await resp.arrayBuffer());
        out.set(buf);
        offset = buf.byteLength;
      }

      clearTimeout(timer);
      const finalBytes = offset === out.byteLength ? out : out.slice(0, offset);
      if (finalBytes.byteLength !== asset.size) {
        throw new Error(
          `Incomplete download for ${asset.name}: got ${finalBytes.byteLength} bytes, expected ${asset.size}.`
        );
      }

      onProgress?.({
        phase: 'verifying',
        assetId: asset.id,
        assetName: asset.name,
        loadedBytes: downloadedTotal + finalBytes.byteLength,
        totalBytes: TOTAL_MODEL_BYTES,
        percent: Math.min(99, Math.round(((downloadedTotal + finalBytes.byteLength) / TOTAL_MODEL_BYTES) * 100)),
      });

      const actualHash = await sha256Hex(finalBytes);
      if (actualHash !== asset.sha256) {
        throw new Error(`Checksum verification failed for ${asset.name}. Please retry.`);
      }

      records.push({
        id: asset.id,
        name: asset.name,
        url: asset.url,
        size: finalBytes.byteLength,
        sha256: actualHash,
        bytes: finalBytes.buffer,
        installedAt: new Date().toISOString(),
      });

      downloadedTotal += finalBytes.byteLength;
    }

    signal?.throwIfAborted();
    onProgress?.({ phase:'saving', percent:99 });
    await commit(db, (models, meta) => {
      records.forEach(record => models.put(record));
      meta.put({key: META_MANIFEST_KEY, value: { ...MODEL_MANIFEST, installedAt: new Date().toISOString() }});
      meta.delete(META_INIT_KEY);
    });

    onProgress?.({
      phase: 'installed',
      loadedBytes: TOTAL_MODEL_BYTES,
      totalBytes: TOTAL_MODEL_BYTES,
      percent: 100,
    });
  } catch (err) {
    throw controller.signal.reason || err;
  } finally {
    clearTimeout(timer);
    controller.abort();
    signal?.removeEventListener('abort', cancel);
    db.close();
  }
}

export async function verifyStoredModels() {
  const {valid, reason} = await readVerifiedModels();
  return {valid, reason};
}

export async function loadModelBlobs() {
  const check = await readVerifiedModels();
  if (!check.valid) throw new Error(check.reason);
  return { detBytes: check.bytes.det, recBytes: check.bytes.rec, manifest: MODEL_MANIFEST };
}

export async function recordLastInit(timestamp = new Date().toISOString()) {
  const db = await openDb();
  try {
    await commit(db, (_, meta) => meta.put({ key: META_INIT_KEY, value: timestamp }));
  } finally {
    db.close();
  }
}

export async function deleteInstalledModels() {
  const db = await openDb();
  try {
    await commit(db, (models, meta) => { models.clear(); meta.clear(); });
  } finally {
    db.close();
  }
}

