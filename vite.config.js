import { defineConfig } from 'vite';
import path from 'node:path';

/**
 * Replace dynamic Emscripten embind factories inside
 * @techstark/opencv-js/dist/opencv.js so the bundled OCR Web Worker runs
 * cleanly under strict CSP (`script-src 'self' 'wasm-unsafe-eval'`) with
 * ZERO `'unsafe-eval'` anywhere in the app or worker.
 */
function stripOpencvNewFunction() {
  const re1 = /function createNamedFunction\(name,body\)\{name=makeLegalFunctionName\(name\);return new Function\([\s\S]*?\)\(body\)\}/;
  const replacement1 =
    'function createNamedFunction(name,body){name=makeLegalFunctionName(name);var fn=function(){"use strict";return body.apply(this,arguments);};Object.defineProperty(fn,"name",{value:name});return fn}';

  const re2 = /function makeDynCaller\(dynCall\)\{var args=\[\];for\(var i=1;i<signature\.length;\+\+i\)\{args\.push\("a"\+i\)\}var name="dynCall_"\+signature\+"_"\+rawFunction;[\s\S]*?return new Function\("dynCall","rawFunction",body\)\(dynCall,rawFunction\)\}/;
  const replacement2 =
    'function makeDynCaller(dynCall){var name="dynCall_"+signature+"_"+rawFunction;var fn=function(){return dynCall.apply(null,[rawFunction].concat(Array.prototype.slice.call(arguments)));};Object.defineProperty(fn,"name",{value:name});Object.defineProperty(fn,"length",{value:Math.max(0,signature.length-1)});return fn}';

  return {
    name: 'strip-opencv-new-function',
    enforce: 'pre',
    transform(code, id) {
      const normId = id.replace(/\\/g, '/');
      // Do not inline a second, unused SDK worker (including its own OpenCV).
      if (normId.endsWith('@paddleocr/paddleocr-js/dist/index.mjs')) {
        const start = code.indexOf('function createDefaultWorker()');
        const end = code.indexOf('class WorkerBackedPaddleOCR', start);
        if (start < 0 || end < 0) throw Error('Unexpected PaddleOCR worker API');
        return { code: code.slice(0, start) + 'function createDefaultWorker(){throw Error("Nested OCR worker disabled")}\n' + code.slice(end), map: null };
      }
      if (!normId.endsWith('@techstark/opencv-js/dist/opencv.js')) {
        return null;
      }
      if (!re1.test(code)) {
        throw new Error('strip-opencv-new-function: createNamedFunction pattern not found in opencv.js');
      }
      let out = code.replace(re1, replacement1);
      if (!re2.test(out)) {
        throw new Error('strip-opencv-new-function: makeDynCaller pattern not found in opencv.js');
      }
      out = out.replace(re2, replacement2);
      // The pinned OpenCV also invokes Function indirectly through new_().
      // Keep arity, type conversion and native resource cleanup intact.
      function replaceFactory(name, next, body) {
        const start = out.indexOf('function ' + name + '(');
        const end = out.indexOf('function ' + next + '(', start);
        if (start < 0 || end < 0 || !out.slice(start, end).includes('new_(Function,')) {
          throw Error('Unexpected OpenCV binding: ' + name);
        }
        out = out.slice(0, start) + body + out.slice(end);
      }
      replaceFactory('craftInvokerFunction', 'heap32VectorToArray', `
        function craftInvokerFunction(name, types, cls, invoke, target) {
          const first = types[1] !== null && cls !== null ? 1 : 2;
          const stacked = types.slice(first).some(t => t.destructorFunction === undefined);
          const fn = function(...args) {
            if (args.length !== types.length - 2) throwBindingError(name + ': incorrect argument count');
            const stack = stacked ? [] : null;
            const wired = [];
            let result;
            try {
              for (let i = first; i < types.length; i++) {
                wired.push(types[i].toWireType(stack, i === 1 ? this : args[i - 2]));
              }
              result = invoke(target, ...wired);
            } finally {
              if (stack) runDestructors(stack);
              else wired.forEach((value, i) => {
                const destroy = types[i + first].destructorFunction;
                if (destroy) destroy(value);
              });
            }
            if (types[0].name !== 'void') return types[0].fromWireType(result);
          };
          Object.defineProperty(fn, 'length', {value: types.length - 2});
          return fn;
        }
      `);
      replaceFactory('__emval_get_method_caller', '__emval_get_property', `
        function __emval_get_method_caller(count, ptr) {
          const [result, ...types] = __emval_lookupTypes(count, ptr);
          return __emval_addMethodCaller(function(handle, name, destructors, address) {
            const inputs = types.map(type => {
              const value = type.readValueFromPointer(address);
              address += type.argPackAdvance;
              return value;
            });
            let value;
            try { value = handle[name](...inputs); }
            finally { types.forEach((type, i) => { if (type.deleteObject) type.deleteObject(inputs[i]); }); }
            if (!result.isVoid) return result.toWireType(destructors, value);
          });
        }
      `);
      if (/(?:new\s+Function\s*\(|new_\s*\(\s*Function\s*,)/.test(out)) {
        throw Error('Unexpected dynamic OpenCV binding');
      }
      return { code: out, map: null };
    },
  };
}

export default defineConfig({
  base: '/static/ocr-dist/',
  resolve: {
    alias: {
      // Use the lean 49 KB WASM-only ORT entrypoint; WASM binary is served from /static/ocr-dist/ort/
      'onnxruntime-web': path.resolve('node_modules/onnxruntime-web/dist/ort.wasm.min.mjs'),
    },
  },
  build: {
    outDir: path.resolve('frontend/ocr-dist'),
    emptyOutDir: true,
    assetsInlineLimit: 0,
    lib: {
      entry: path.resolve('frontend/ocr/paddle-client.js'),
      formats: ['es'],
      fileName: () => 'paddle-client.js',
    },
    target: 'es2022',
    minify: 'esbuild',
    sourcemap: false,
    rollupOptions: {
      output: {
        assetFileNames: 'assets/[name]-[hash][extname]',
        chunkFileNames: 'chunks/[name]-[hash].js',
      },
    },
  },
  worker: {
    format: 'es',
    plugins: () => [stripOpencvNewFunction()],
  },
});
