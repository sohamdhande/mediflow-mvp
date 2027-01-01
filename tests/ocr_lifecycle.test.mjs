import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

async function load(name, globals, imports) {
  const url = new URL('../frontend/ocr/' + name, import.meta.url);
  const context = vm.createContext(globals);
  const module = new vm.SourceTextModule(fs.readFileSync(url, 'utf8'), {
    context, initializeImportMeta(meta) { meta.url = url.href; },
  });
  await module.link(path => {
    const values = imports[path];
    return new vm.SyntheticModule(Object.keys(values), function () {
      for (const [key,value] of Object.entries(values)) this.setExport(key,value);
    }, {context});
  });
  await module.evaluate();
  return module.namespace;
}

async function client(overrides = {}) {
  const workers = [];
  class Worker {
    listeners = {};
    constructor() { workers.push(this); }
    addEventListener(key, cb) { this.listeners[key] = cb; }
    postMessage(msg) { this.last = msg; }
    terminate() { this.closed = true; }
    respond(data) { this.listeners.message({data:{id:this.last.id,...data}}); }
  }
  const api = await load('paddle-client.js', {
    Worker, crypto, URL, OffscreenCanvas: class {}, createImageBitmap(){},
    setTimeout: cb => setTimeout(cb, 30), clearTimeout, Blob, AbortSignal, ...overrides,
  }, {
    './model-manifest.js': {MODEL_MANIFEST:{}, ORT_WASM_PATHS:'/', MODEL_ASSETS:[{},{}]},
    './model-store.js': {
      getInstalledStatus: async () => ({installed:true}), recordLastInit: async () => {},
      loadModelBlobs: async () => ({detBytes:new ArrayBuffer(8),recBytes:new ArrayBuffer(8)}),
      verifyStoredModels(){}, downloadAndInstallModels(){}, deleteInstalledModels(){}, sha256Hex: bytes => new TextDecoder().decode(bytes),
    },
    './paddle-engine.js': {normalizePaddleResult: r => ({...r,lines:r.rawResult.items})},
  });
  return {api,workers};
}

test('silent worker rejects all waiters, ignores stale replies and allows retry', {timeout:1500}, async () => {
  const {api, workers} = await client();
  const first = api.ensureWorkerInitialized();
  assert.equal(api.ensureWorkerInitialized(), first);
  await new Promise(setImmediate);
  assert.equal(workers.length,1);
  workers[0].respond({stage:'initializing',detail:'OpenCV'});
  await assert.rejects(first, /timed out at OpenCV/);
  assert.ok(workers[0].closed);
  assert.equal((await api.getOcrEngineStatus()).state,'init_failed');
  const retry = api.ensureWorkerInitialized();
  await new Promise(setImmediate);
  workers[0].listeners.error({message:'old failure'});
  workers[1].respond({ok:true});
  await retry;
  assert.equal((await api.getOcrEngineStatus()).state,'ready');
  await api.disposeOcrWorker();
  assert.ok(workers[1].closed);
});

test('cancel during startup releases the worker and keeps the models', async () => {
  const {api,workers} = await client();
  const controller = new AbortController();
  const request = api.ensureWorkerInitialized({signal:controller.signal});
  await new Promise(setImmediate);
  controller.abort();
  await assert.rejects(request,/cancelled/);
  assert.ok(workers[0].closed);
  assert.ok((await api.getOcrEngineStatus()).installed);
});

test('failed second download never replaces the stored pair, success uses one transaction', async () => {
  let fail = true;
  const commits = [];
  const db = {close(){}, transaction(stores,mode) {
    assert.equal(mode,'readwrite');
    const changes = [];
    const tx = {objectStore() { return {put:r=>changes.push(r),delete(){}}; }};
    queueMicrotask(() => { commits.push(changes); tx.oncomplete(); });
    return tx;
  }};
  const indexedDB = {open() {
    const req = {result:db};
    queueMicrotask(() => req.onsuccess());
    return req;
  }};
  const bytes = new Uint8Array([1,2,3]);
  const sha256 = Buffer.from(await crypto.subtle.digest('SHA-256',bytes)).toString('hex');
  const assets = ['det','rec'].map(id => ({id,size:3,name:id,url:id,sha256}));
  const api = await load('model-store.js', {
    indexedDB, navigator:{}, crypto, setTimeout, clearTimeout, AbortController,
    fetch: async url => new Response(fail && url === 'rec' ? new Uint8Array([3,2,1]) : bytes),
  }, {'./model-manifest.js': {MODEL_MANIFEST:{},MODEL_ASSETS:assets,TOTAL_MODEL_BYTES:6}});
  await assert.rejects(api.downloadAndInstallModels(), /Checksum/);
  assert.equal(commits.length,0);
  fail = false;
  const events = [];
  await api.downloadAndInstallModels({onProgress:p=>events.push(p)});
  assert.equal(commits.length,1);
  assert.deepEqual(commits[0].map(r=>r.id || r.key), ['det','rec','manifest']);
  assert.deepEqual(events.filter(p=>p.percent===100).map(p=>p.phase), ['installed']);
});


test('rotated pages send the prepared image and keep original page numbering', async () => {
  const requests = [];
  const {api,workers} = await client({
    createImageBitmap: async () => ({width:600,height:400}),
    fetch: async url => { requests.push(url); return new Response('upright'); },
  });
  const pending = api.runLocalOcrOnQueue([new Blob(['sideways']), new Blob(['original'])], {
    photos: [{preprocess_notes:['Rotated 90°'],enhanced_url:'/prepared'}, {preprocess_notes:[]}],
  });
  await new Promise(setImmediate);
  workers[0].respond({ok:true});
  for (let page = 1; page <= 2; page++) {
    await new Promise(setImmediate);
    workers[0].respond({ok:true,result:{items:[{text:'Sample'}]}});
  }
  const results = await pending;
  assert.deepEqual(requests, ['/prepared']);
  assert.equal(results[0].variant, 'enhanced');
  assert.equal(results[0].imageSha256, 'upright');
  assert.equal(results[1].variant, undefined);
  assert.equal(results[1].imageSha256, 'original');
  assert.equal(results[1].uploadOrder, 2);
});
