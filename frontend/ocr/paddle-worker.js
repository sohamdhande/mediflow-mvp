import { PaddleOCR } from '@paddleocr/paddleocr-js';
import { ORT_WASM_PATHS } from './model-manifest.js';

let ocrInstance = null;
let detBlobUrl = null;
let recBlobUrl = null;

function revokeUrls() {
  if (detBlobUrl) {
    URL.revokeObjectURL(detBlobUrl);
    detBlobUrl = null;
  }
  if (recBlobUrl) {
    URL.revokeObjectURL(recBlobUrl);
    recBlobUrl = null;
  }
}

async function disposeInstance() {
  if (ocrInstance) {
    try {
      await ocrInstance.dispose();
    } catch {
      // Ignore dispose errors
    }
    ocrInstance = null;
  }
  revokeUrls();
}

function reportStage(id, stage, detail) {
  self.postMessage({ id, stage, detail });
}

self.addEventListener('error', (event) => {
  const msg = event?.error?.message || event?.message || 'Unhandled OCR worker error.';
  self.postMessage({ id: null, ok: false, error: `Worker error: ${msg}` });
});

self.addEventListener('unhandledrejection', (event) => {
  const reason = event?.reason;
  const msg = reason?.message || String(reason || 'Unhandled OCR worker rejection.');
  self.postMessage({ id: null, ok: false, error: `Worker rejection: ${msg}` });
});

self.addEventListener('message', async (event) => {
  const { id, type, payload } = event.data || {};
  try {
    if (type === 'init') {
      reportStage(id, 'initializing', 'Preparing local model URLs…');
      await disposeInstance();
      const { detBytes, recBytes, detModelName, recModelName, numThreads = 1 } = payload;
      detBlobUrl = URL.createObjectURL(new Blob([detBytes], { type: 'application/x-tar' }));
      recBlobUrl = URL.createObjectURL(new Blob([recBytes], { type: 'application/x-tar' }));

      const wasmPaths = new URL(payload.wasmPaths || ORT_WASM_PATHS, self.location.origin).href;
      reportStage(id, 'initializing', 'Loading OpenCV & ONNX Runtime WASM…');

      ocrInstance = await PaddleOCR.create({
        textDetectionModelName: detModelName || 'PP-OCRv5_mobile_det',
        textDetectionModelAsset: { url: detBlobUrl },
        textRecognitionModelName: recModelName || 'en_PP-OCRv5_mobile_rec',
        textRecognitionModelAsset: { url: recBlobUrl },
        textDetectionBatchSize: 1,
        textRecognitionBatchSize: 4,
        worker: false, // We are already inside a dedicated Web Worker
        ortOptions: {
          backend: 'wasm',
          wasmPaths,
          numThreads,
          simd: true,
          proxy: false,
        },
      });

      reportStage(id, 'initializing', 'Finalizing OCR runtime…');
      const summary = ocrInstance.getInitializationSummary?.() || null;
      self.postMessage({ id, ok: true, result: { initialized: true, summary } });
      return;
    }

    if (type === 'predict') {
      if (!ocrInstance) {
        throw new Error('PaddleOCR worker is not initialized.');
      }
      const { imageBitmap, params } = payload;
      const results = await ocrInstance.predict(imageBitmap, params || {});
      if (imageBitmap && typeof imageBitmap.close === 'function') {
        imageBitmap.close();
      }
      const first = Array.isArray(results) ? results[0] : results;
      self.postMessage({ id, ok: true, result: first });
      return;
    }

    if (type === 'dispose') {
      await disposeInstance();
      self.postMessage({ id, ok: true, result: { disposed: true } });
      return;
    }

    throw new Error(`Unknown OCR worker message type: ${type}`);
  } catch (err) {
    self.postMessage({
      id,
      ok: false,
      error: err?.message || String(err),
    });
  }
});
