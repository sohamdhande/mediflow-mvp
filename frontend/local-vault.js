/* Data-only local IndexedDB backup (survives PWA updates and Render Free restarts). */
(() => {
  const DB_NAME = 'mediflow-vault';
  const STORE = 'snapshots';
  const SCHEMA_VERSION = 1;
  const MAX_VAULT_BYTES = 16 * 1024 * 1024;
  const SEED_EPOCH = '2000-01-01T00:00:00.000000+00:00';
  let saveTimer = null;
  let persistRequested = false;

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!('indexedDB' in window)) return reject(new Error('IndexedDB unavailable'));
      const req = indexedDB.open(DB_NAME, 1);
      req.onupgradeneeded = () => {
        const database = req.result;
        if (!database.objectStoreNames.contains(STORE)) {
          database.createObjectStore(STORE);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error || new Error('Could not open device storage'));
    });
  }

  function recordKey(username) {
    return `user:${String(username || 'default').trim().toLowerCase()}`;
  }

  async function readRecord(username) {
    const database = await openDb();
    try {
      return await new Promise((resolve, reject) => {
        const tx = database.transaction(STORE, 'readonly');
        const req = tx.objectStore(STORE).get(recordKey(username));
        req.onsuccess = () => resolve(req.result || null);
        req.onerror = () => reject(req.error);
      });
    } finally {
      database.close();
    }
  }

  async function writeRecord(username, record) {
    if (!persistRequested && navigator.storage?.persist) {
      persistRequested = true;
      navigator.storage.persist().catch(() => {});
    }
    const database = await openDb();
    try {
      await new Promise((resolve, reject) => {
        const tx = database.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).put(record, recordKey(username));
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } finally {
      database.close();
    }
  }

  async function deleteRecord(username) {
    if (!username) return;
    const database = await openDb();
    try {
      await new Promise((resolve, reject) => {
        const tx = database.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).delete(recordKey(username));
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } finally {
      database.close();
    }
  }

  async function clearUser(username) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
    await deleteRecord(username);
  }

  function summarizeData(data) {
    if (!data || typeof data !== 'object') {
      return {suppliers: 0, templates: 0, layouts: 0, sessions: 0, groups: 0, items: 0};
    }
    return {
      suppliers: (data.suppliers || []).length,
      templates: (data.templates || []).length,
      layouts: (data.layouts || []).length,
      sessions: (data.sessions || []).length,
      groups: (data.groups || []).length,
      items: (data.items || []).length,
    };
  }

  function hasUserData(data) {
    const c = summarizeData(data);
    if (c.suppliers > 0 || c.layouts > 0 || c.sessions > 0 || c.groups > 0) return true;
    const templates = data?.templates || [];
    if (templates.length > 1) return true;
    return templates.some((t) => String(t.updated_at || '') > SEED_EPOCH);
  }

  function toStatus(record, extra = {}) {
    if (!record) {
      return {available: true, savedAt: null, counts: summarizeData(null), sizeBytes: 0, ...extra};
    }
    let sizeBytes = 0;
    try { sizeBytes = new Blob([JSON.stringify(record.data || {})]).size; } catch {}
    return {
      available: true,
      savedAt: record.savedAt || null,
      counts: summarizeData(record.data),
      sizeBytes,
      ...extra,
    };
  }

  async function saveFromServer(username, apiFetch, onStatus) {
    const snapshot = await apiFetch('/api/sync/export');
    const record = {
      schemaVersion: SCHEMA_VERSION,
      vaultId: snapshot.vault_id,
      savedAt: new Date().toISOString(),
      data: snapshot,
    };
    const sizeBytes = new Blob([JSON.stringify(record.data || {})]).size;
    if (sizeBytes > MAX_VAULT_BYTES) {
      const status = toStatus(record, {
        sizeBytes,
        error: 'Backup exceeds 16 MB auto-restore limit. Export a backup file or ask an admin for a DB backup.',
      });
      onStatus?.(status);
      return status;
    }
    await writeRecord(username, record);
    const status = toStatus(record);
    onStatus?.(status);
    return status;
  }

  async function syncOnStartup(username, apiFetch, {onRestored, onStatus} = {}) {
    let local = null;
    try {
      local = await readRecord(username);
    } catch (err) {
      onStatus?.({available: false, error: err?.message || 'Device storage unavailable.'});
      return null;
    }
    try {
      const server = await apiFetch('/api/sync/status');
      const needsRestore = Boolean(
        local?.data
        && local.vaultId !== server.vault_id
        && hasUserData(local.data)
      );
      if (needsRestore) {
        const res = await apiFetch('/api/sync/restore', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(local.data),
        });
        await onRestored?.(res);
      }
      return await saveFromServer(username, apiFetch, onStatus);
    } catch {
      const status = toStatus(local, {offline: true});
      onStatus?.(status);
      return status;
    }
  }

  function scheduleSave(username, apiFetch, onStatus, delayMs = 1500) {
    if (!username) return;
    window.clearTimeout(saveTimer);
    saveTimer = window.setTimeout(() => {
      saveFromServer(username, apiFetch, onStatus).catch((err) => {
        onStatus?.({
          available: true,
          error: `Device backup failed: ${err?.message || 'Unable to save snapshot.'}`,
        });
      });
    }, delayMs);
  }

  async function exportBackupFile(username, apiFetch) {
    let data;
    try {
      data = await apiFetch('/api/sync/export');
      await writeRecord(username, {
        schemaVersion: SCHEMA_VERSION,
        vaultId: data.vault_id,
        savedAt: new Date().toISOString(),
        data,
      }).catch(() => {});
    } catch {
      const local = await readRecord(username);
      if (!local?.data) throw new Error('No saved backup found yet.');
      data = local.data;
    }
    const blob = new Blob([JSON.stringify(data)], {type: 'application/json'});
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `mediflow-backup-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function importBackupFile(file, username, apiFetch, {onRestored, onStatus} = {}) {
    const text = await file.text();
    let payload;
    try {
      payload = JSON.parse(text);
    } catch {
      throw new Error('Selected file is not valid JSON.');
    }
    if (!payload || payload.schema_version !== SCHEMA_VERSION) {
      throw new Error('Unsupported backup file version.');
    }
    const res = await apiFetch('/api/sync/restore', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    await saveFromServer(username, apiFetch, onStatus).catch(() => {});
    await onRestored?.(res);
    return res;
  }

  async function flushPendingSave(username, apiFetch, onStatus) {
    if (!saveTimer || !username) return null;
    window.clearTimeout(saveTimer);
    saveTimer = null;
    return await saveFromServer(username, apiFetch, onStatus);
  }

  window.MediFlowVault = {
    SCHEMA_VERSION,
    syncOnStartup,
    scheduleSave,
    flushPendingSave,
    saveFromServer,
    clearUser,
    exportBackupFile,
    importBackupFile,
  };
})();

