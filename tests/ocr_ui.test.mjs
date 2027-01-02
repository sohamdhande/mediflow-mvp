import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function ui(modules = {}) {
  const html = fs.readFileSync('frontend/index.html','utf8');
  const elements = {};
  for (const [,id] of html.matchAll(/\bid="([^"]+)"/g)) {
    assert.ok(!elements[id], 'Duplicate ID ' + id);
    elements[id] = {
      classList:{toggle(){},add(){},remove(){}}, style:{}, handlers:{}, scrollIntoView(){},
      addEventListener(key,cb){ this.handlers[key] = cb; },
    };
  }
  const context = vm.createContext({
    document:{getElementById:id=>elements[id], addEventListener(){}, querySelectorAll:()=>[]},
    window:{addEventListener(){}, setTimeout(){}, clearTimeout(){}}, console, AbortController, URL,
    setTimeout:cb=>queueMicrotask(cb),
  });
  const run = source => vm.runInContext(source,context,{
    async importModuleDynamically(url) {
      const exports = modules[url];
      assert.ok(exports, 'Unexpected module URL ' + url);
      const mod = new vm.SyntheticModule(Object.keys(exports), function () {
        for (const [key,value] of Object.entries(exports)) this.setExport(key,value);
      }, {context});
      await mod.link(()=>{});
      await mod.evaluate();
      return mod;
    },
  });
  run(fs.readFileSync('frontend/app.js','utf8'));
  run('wireEvents()');
  return {run,elements};
}

test('the selected invoice owns the evidence even when responses arrive out of order', async () => {
  const {run,elements} = ui();
  await run(`(async()=>{
    const requests = {};
    apiFetch = url => new Promise(resolve=>requests[url]=resolve);
    state.selectedGroupId='A';
    const a=loadGroupEvidence('A');
    state.selectedGroupId='B';
    const b=loadGroupEvidence('B');
    const record = value=>({evidence:[{field_name:'invoice_number',raw_value:value,status:'review'}]});
    requests['/api/groups/B/evidence'](record('B0002')); await b;
    requests['/api/groups/A/evidence'](record('A0001')); await a;
  })()`);
  assert.match(elements.evidenceList.innerHTML,/B0002/);
  assert.doesNotMatch(elements.evidenceList.innerHTML,/A0001/);
});

test('runtime failure after transfer offers startup retry and releases controls', async () => {
  const {run,elements} = ui();
  run(`paddleMod = {
    installOcrEngine:async ({onProgress})=>{
      onProgress({phase:'initializing',percent:100,detail:'OpenCV'});
      throw new Error('runtime failure');
    },
    getOcrEngineStatus:async()=>({installed:true,state:'init_failed',manifest:{}})
  }`);
  await elements.ocrDownloadBtn.handlers.click();
  assert.equal(elements.ocrEngineBadge.textContent,'Initialization failed');
  assert.match(elements.toast.textContent,/Starting OCR failed.*runtime failure/);
  assert.equal(elements.ocrRetryInitBtn.hidden,false);
  assert.equal(elements.ocrProgressWrap.hidden,true);
  assert.equal(run('ocrInstalling'),false);
});

test('health, queue locking, header drafts and history paging', async () => {
  const {run,elements} = ui();
  await run("apiFetch=async()=>({ai_provider:'gemini',ai_configured:true});checkHealth()");
  assert.match(elements.aiStatus.innerHTML,/Gemini/);
  run("state.photos=[{url:'blob:test',file:{name:'1.jpg'}}]; lockQueue(true)");
  elements.clearPhotos.handlers.click();
  assert.equal(run('state.photos.length'),1);
  assert.equal(elements.photoList.inert,true);
  run(`lockQueue(false);apiFetch=async()=>({evidence:[]});
    openSession({id:'scan',groups:[{id:'A',header:{invoice_number:'old'},items:[],status:'review'}]})`);
  elements.headerFields.handlers.input({target:{dataset:{headerField:'invoice_number'},value:'draft'}});
  run('renderSelectedGroup()');
  assert.match(elements.headerFields.innerHTML,/value="draft"/);
  assert.ok(elements.previewExportBtn.disabled);
  elements.discardHeader.handlers.click();
  assert.match(elements.headerFields.innerHTML,/value="old"/);
  await run("apiFetch=async url=>({sessions:[{id:'A',created_by:'<name>'}],has_more:false}); loadHistory(50)");
  assert.equal(elements.historyRange.textContent,'Scans 51–51');
  assert.match(elements.historyList.innerHTML,/&lt;name&gt;/);
  assert.equal(elements.nextHistory.hidden,true);
});

test('a saved scan is followed to completion without resubmitting photos', async () => {
  const {run,elements} = ui();
  await run(`let calls=[],polls=0;
    state.session = {id:'s',groups:[]};
    apiFetch=async (url, options)=>{
      calls.push(url);
      if (url.endsWith('/progress')) return {status:++polls===1?'running':'done'};
      return {id:'s',status:'completed',groups:[]};
    };
    processSavedScan('s')`);
  assert.equal(run('polls'),2);
  assert.equal(run("calls.filter(url=>url.includes('/process?')).length"),1);
  assert.equal(run('state.processing'),null);
  assert.match(elements.scanReport.textContent,/Processing complete/);
});

test('policy failure retries the current build while leaving the stored models intact', async () => {
  let disposed = 0;
  const versions = ['0000000000000001', '0000000000000002'];
  const {run,elements} = ui({
    ['/static/ocr-dist/paddle-client-'+versions[0]+'.js']: {
      async installOcrEngine({onProgress}) {
        onProgress({phase:'initializing',percent:100});
        throw Error("Worker rejection: Evaluating a string as JavaScript violates the Content Security Policy");
      },
      async getOcrEngineStatus(){return {installed:true,state:'init_failed'};},
      async disposeOcrWorker(){disposed++;},
    },
    ['/static/ocr-dist/paddle-client-'+versions[1]+'.js']: {
      async ensureWorkerInitialized(){return true;},
      async getOcrEngineStatus(){return {installed:true,state:'ready'};},
    },
  });
  run(`let versions=${JSON.stringify(versions)};
    apiFetch=async (url,options)=>{
      if (url !== '/static/ocr-dist/runtime.json' || options.cache !== 'no-store') throw Error('stale manifest');
      return {version:versions.shift()};
    };`);
  await elements.ocrDownloadBtn.handlers.click();
  assert.match(elements.ocrEngineError.textContent,/blocked OCR runtime 0000000000000001/);
  assert.match(elements.ocrRetryInitBtn.textContent,/update/);
  await elements.ocrRetryInitBtn.handlers.click();
  assert.equal(disposed,1);
  assert.equal(elements.ocrEngineBadge.textContent,'OCR ready');
  assert.equal(elements.ocrEngineError.hidden,true);
  assert.equal(run('paddleVersion'),versions[1]);
});

test('mobile review groups repeated checks, labels quantities and offers the OCR alternative', async () => {
  const {run,elements} = ui();
  await run(`(async()=>{
    apiFetch=async()=>({evidence:[
      {field_name:'order_number',ocr_value:'2515',vision_value:'086150',raw_value:'086150',status:'review'},
      {field_name:'buyer_gstin',status:'review',raw_value:'buyer',vision_value:'buyer'}
    ]});
    openSession({id:'scan',photo_count:1,groups:[{id:'A',header:{order_number:'086150'},status:'error',
      items:[{id:'row',row_status:'error',paid_quantity:'80',discount_percent:'80',net_amount:'2053.08'}],
      issues:['a','b'].map(id=>({id,code:'QTY_IS_DISCOUNT_PERCENT',category:'quantity',item_id:'row',
        severity:'error',requires_correction:true,message:'Check sale quantity'}))}]});
    await loadGroupEvidence('A');
  })()`);
  assert.equal(elements.groupsGrid.hidden,true);
  assert.equal(elements.issueCountTag.textContent,'1 area to check');
  assert.match(elements.warningList.innerHTML,/Medicine rows · 2 checks/);
  assert.doesNotMatch(elements.warningList.innerHTML,/data-ack-issue/);
  assert.match(elements.itemRows.innerHTML,/data-label="Paid qty">80/);
  assert.match(elements.itemRows.innerHTML,/data-label="Discount %">80/);
  assert.match(elements.evidenceList.innerHTML,/data-ocr-value="2515"/);
  assert.match(elements.evidenceList.innerHTML,/Other readings \(1\)/);
  assert.equal(elements.approveGroupBtn.disabled,true);
});

test('unmapped columns expand safely and partial exports remain visible', () => {
  const {run,elements} = ui();
  run(`renderInvoiceLayouts({status:'review',pages:[{id:'p',role:'invoice_page',page_order:1,
    identity:{layout:{unresolved:[0],titles:['<Qty>','Batch'],keys:[null,'batch_number'],sample:['<x>','B1'],samples:[['<x>','4'],['B1','B2']]}}}],
    layout_choices:['paid_quantity','batch_number','ignore'],missing_pages:[2]})`);
  const markup = elements.invoiceLayouts.innerHTML;
  assert.match(markup,/&lt;Qty&gt;/);
  assert.match(markup,/&lt;x&gt; · 4/);
  assert.match(markup,/Auto-mapped columns \(1\)/);
  assert.match(markup,/data-col-index="0"/);
  assert.match(markup,/details open/);
  assert.match(markup,/1 column to check/);
  assert.match(markup,/PARTIAL/);
  run("renderInvoiceLayouts({status:'approved',pages:[]})");
  assert.equal(elements.invoiceLayouts.hidden,true);
  assert.equal(elements.invoiceLayouts.innerHTML,'');
});

test('logout keeps device backup unless server confirms persistent storage', async () => {
  const makeSessionStorage = () => {
    const map = new Map();
    return {
      getItem: k => map.get(k) ?? null,
      setItem: (k, v) => map.set(k, String(v)),
      removeItem: k => map.delete(k),
    };
  };
  const runLogout = async ({persistent, fetchImpl}) => {
    const events = [];
    const sessionStorage = makeSessionStorage();
    const {run, elements} = ui();
    const ctx = vm.createContext({
      document: {getElementById: id => elements[id], addEventListener() {}, querySelectorAll: () => []},
      window: {
        addEventListener() {}, setTimeout() {}, clearTimeout() {},
        location: {replace: url => events.push(['redirect', url])},
        MediFlowVault: {
          flushPendingSave: async () => events.push(['flush']),
          clearUser: async u => events.push(['clear', u]),
        },
      },
      sessionStorage,
      fetch: fetchImpl || (async () => ({ok: true, json: async () => ({status: 'signed_out', persistent_storage: persistent})})),
      console, AbortController, URL, setTimeout: cb => queueMicrotask(cb),
    });
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), ctx);
    vm.runInContext('state.username = "op1"; state.persistentStorage = ' + String(Boolean(persistent)) + '; wireEvents();', ctx);
    await elements.logoutBtn.handlers.click();
    return {events, sessionStorage, toast: elements.toast.textContent};
  };

  const kept = await runLogout({persistent: false});
  assert.deepEqual(kept.events, [['flush'], ['redirect', '/login']]);
  assert.equal(kept.sessionStorage.getItem('mediflow_vault_kept'), '1');

  const cleared = await runLogout({persistent: true});
  assert.deepEqual(cleared.events, [['clear', 'op1'], ['redirect', '/login']]);
  assert.equal(cleared.sessionStorage.getItem('mediflow_vault_kept'), null);

  const failed = await runLogout({
    persistent: true,
    fetchImpl: async () => ({ok: false, status: 500, json: async () => ({})}),
  });
  assert.deepEqual(failed.events, []);
  assert.match(failed.toast, /Device backup kept/);

  const offline = await runLogout({
    persistent: true,
    fetchImpl: async () => { throw new Error('offline'); },
  });
  assert.deepEqual(offline.events, []);
  assert.match(offline.toast, /Device backup kept/);

  // Login screen shows notice when mediflow_vault_kept is set and clears it on sign-in.
  const loginEls = {
    loginForm: {addEventListener(k, cb) { this[k] = cb; }},
    username: {value: 'op1'},
    password: {value: 'pw'},
    loginError: {hidden: true, textContent: ''},
    loginBtn: {disabled: false, textContent: ''},
    vaultKeptNotice: {hidden: true},
  };
  const ss = makeSessionStorage();
  ss.setItem('mediflow_vault_kept', '1');
  const redirects = [];
  const loginCtx = vm.createContext({
    document: {getElementById: id => loginEls[id]},
    window: {location: {replace: url => redirects.push(url)}},
    sessionStorage: ss,
    fetch: async () => ({ok: true, text: async () => '{}'}),
  });
  vm.runInContext(fs.readFileSync('frontend/login.js', 'utf8'), loginCtx);
  assert.equal(loginEls.vaultKeptNotice.hidden, false);
  await loginEls.loginForm.submit({preventDefault() {}});
  assert.equal(ss.getItem('mediflow_vault_kept'), null);
  assert.deepEqual(redirects, ['/']);
});

test('OCR_ROW_CONFLICT shows Keep OCR and Keep AI actions and omits Keep OCR on 1-word fragments', async () => {
  const {run, elements} = ui();
  await run(`(async()=>{
    apiFetch = async () => ({evidence: []});
    openSession({id:'s1',photo_count:1,groups:[{
      id:'g1', status:'review', header:{},
      ocr_summary:{row_evidence:{
        r1:{disputes:{item_name:'MED B TAB 15'}},
        r2:{disputes:{item_name:'SHORT'}},
      }},
      items:[
        {id:'r1', item_name:'MED A TAB 15', row_status:'review'},
        {id:'r2', item_name:'FULL NAME 500 MG', row_status:'review'},
      ],
      issues:[
        {id:'i1', code:'OCR_ROW_CONFLICT', severity:'review', category:'medicine', item_id:'r1', field:'item_name', message:'Check r1'},
        {id:'i2', code:'OCR_ROW_CONFLICT', severity:'review', category:'medicine', item_id:'r2', field:'item_name', message:'Check r2'},
      ],
    }]});
  })()`);
  const html = elements.warningList.innerHTML;
  assert.match(html, /data-use-row-ocr="r1"/);
  assert.match(html, /data-ocr-value="MED B TAB 15"/);
  assert.match(html, /Keep OCR/);
  assert.match(html, /Keep AI/);
  assert.doesNotMatch(html, /data-use-row-ocr="r2"/);

  // Clicking Keep OCR calls PATCH /api/items/r1 with the OCR string.
  await run(`globalThis.__calls = [];
    refreshSessionAndGroup = async () => {};
    apiFetch = async (url, opts) => { globalThis.__calls.push([url, JSON.parse(opts.body)]); return {}; };`);
  const btn = {dataset: {useRowOcr: 'r1', field: 'item_name', ocrValue: 'MED B TAB 15'}, disabled: false};
  await elements.warningList.handlers.click({target: {closest: sel => sel === '[data-use-row-ocr]' ? btn : null}});
  assert.equal(JSON.stringify(run('globalThis.__calls')), JSON.stringify([['/api/items/r1', {item_name: 'MED B TAB 15'}]]));
});
