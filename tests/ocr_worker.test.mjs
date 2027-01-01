// Exercise the emitted worker, including real OpenCV bindings and ONNX WASM.
// Deterministic ONNX fixtures replace network weights, not the inference runtime.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createHash } from 'node:crypto';
import vm from 'node:vm';
import { createRequire } from 'node:module';
const { onnx } = createRequire(import.meta.url)('../node_modules/onnxruntime-web/lib/onnxjs/ort-schema/protobuf/onnx.js');

function archive(det) {
  const dims = det ? [1, 1, 128, 640] : [1, 1, 3];
  const scores = new Float32Array(dims.reduce((a,b) => a*b));
  if (det) {
    for (let y=35; y<80; y++) scores.fill(1, y*640+40, y*640+400);
  } else scores[1] = 1;
  const info = (name, shape) => ({name, type: { tensorType: {elemType: 1, shape: {
    dim: shape.map(d => typeof d === 'string' ? {dimParam:d} : {dimValue:d}),
  }}}});
  const model = onnx.ModelProto.encode({
    irVersion: 8, opsetImport: [{version: 13}],
    graph: {
      name: 'fixture', input: [info('image',['batch',3,'h','w'])], output: [info('result',dims)],
      initializer: [{name:'scores', dataType:1, dims, rawData:Buffer.from(scores.buffer)}],
      node: [{opType:'Identity', input:['scores'], output:['result']}],
    },
  }).finish();
  const config = JSON.stringify({
    Global: {model_name: det ? 'PP-OCRv5_mobile_det' : 'en_PP-OCRv5_mobile_rec'},
    PreProcess: {transform_ops: [{RecResizeImg:{image_shape:[3,48,320]}}]},
    PostProcess: {character_dict:['A']},
  });
  const chunks = [];
  for (const [name,bytes] of [['inference.yml',Buffer.from(config)],['inference.onnx',model]]) {
    const header=Buffer.alloc(512);
    header.write(name);
    header.write(bytes.length.toString(8).padStart(11,'0'),124);
    chunks.push(header,bytes,Buffer.alloc((512-bytes.length%512)%512));
  }
  return Buffer.concat(chunks);
}

test('built worker initializes, predicts and disposes without document or string compilation', {timeout:20000}, async () => {
  const root = new URL('../frontend/ocr-dist/', import.meta.url);
  const {version,worker:name} = JSON.parse(fs.readFileSync(new URL('runtime.json',root),'utf8'));
  const entry = fs.readFileSync(new URL(`paddle-client-${version}.js`,root),'utf8');
  assert.equal(createHash('sha256').update(entry).digest('hex').slice(0,16),version);
  assert.match(name,/^paddle-worker-[\w-]+\.js$/);
  assert.ok(entry.includes('/static/ocr-dist/assets/'+name));
  const events = {}, responses = [];
  const scope = {
    URL, Blob, Request, Response, TextEncoder, TextDecoder, performance, crypto, atob, btoa,
    console, setTimeout, clearTimeout, setInterval, clearInterval, structuredClone,
    WorkerGlobalScope: class {}, importScripts(){throw Error('module worker')},
    navigator:{userAgent:'Chrome'}, location:new URL('https://test.local/static/ocr-dist/assets/'+name),
    addEventListener:(type,fn)=>{events[type]=fn}, postMessage:msg=>responses.push(msg),
    fetch: async url => {
      if (String(url).startsWith('blob:')) return fetch(url);
      assert.equal(new URL(url).pathname,'/static/ocr-dist/ort/ort-wasm-simd-threaded.wasm');
      return new Response(fs.readFileSync(new URL('ort/ort-wasm-simd-threaded.wasm',root)),{headers:{'Content-Type':'application/wasm'}});
    },
    OffscreenCanvas: class {
      constructor(width,height){Object.assign(this,{width,height})}
      getContext(){return this}
      fillRect(){}
      fillText(){}
      drawImage(){}
      getImageData(){return {width:this.width,height:this.height,data:new Uint8ClampedArray(this.width*this.height*4)}}
    },
  };
  scope.self=scope;
  const context=vm.createContext(scope,{codeGeneration:{strings:false,wasm:true}});
  async function load(url) {
    const path = new URL(url).pathname.split('/static/ocr-dist/')[1];
    const module = new vm.SourceTextModule(fs.readFileSync(new URL(path,root),'utf8'),{
      context,identifier:url,initializeImportMeta:m=>{m.url=url},
      importModuleDynamically:s=>load(new URL(s,url).href),
    });
    await module.link(()=>{throw Error('unexpected static import')});
    await module.evaluate();
    return module;
  }
  await load(scope.location.href);
  async function send(type,payload) {
    await events.message({data:{id:1,type,payload}});
    const message=responses.at(-1);
    assert.equal(message.ok,true,message.error || JSON.stringify(message));
    return message.result;
  }
  await send('init',{detBytes:archive(true),recBytes:archive(false)});
  const result = await send('predict',{imageBitmap:{width:640,height:128,close(){}}});
  assert.equal(result.items[0].text,'A');
  await send('dispose',{});
});
