import test from 'node:test';
import assert from 'node:assert/strict';
import { MODEL_ASSETS, MODEL_MANIFEST, TOTAL_MODEL_BYTES } from '../frontend/ocr/model-manifest.js';
import { normalizePaddleResult, polygonToBBox, scaleBBox, scalePolygon } from '../frontend/ocr/paddle-engine.js';

test('model manifest pins exact sizes and SHA-256 digests', () => {
  assert.equal(MODEL_MANIFEST.sdkVersion, '0.4.2');
  assert.equal(MODEL_ASSETS.length, 2);
  assert.equal(MODEL_ASSETS[0].name, 'PP-OCRv5_mobile_det');
  assert.equal(MODEL_ASSETS[1].name, 'en_PP-OCRv5_mobile_rec');
  assert.equal(TOTAL_MODEL_BYTES, 12718080);
  for (const asset of MODEL_ASSETS) {
    assert.match(asset.sha256, /^[a-f0-9]{64}$/);
    assert.ok(asset.size > 1_000_000);
    assert.ok(asset.url.startsWith('https://paddle-model-ecology.bj.bcebos.com/'));
  }
});

test('polygonToBBox converts rotated quad and clamps to image dimensions', () => {
  const poly = [[12, 18], [140, 22], [138, 48], [10, 44]];
  assert.deepEqual(polygonToBBox(poly, 1000, 1000), [10, 18, 140, 48]);
  assert.deepEqual(polygonToBBox([[-5, -2], [1500, 900]], 1000, 800), [0, 0, 1000, 800]);
});

test('scaleBBox and scalePolygon map resized inference coordinates back to original photo', () => {
  const from = { width: 1000, height: 1500 };
  const to = { width: 2000, height: 3000 };
  assert.deepEqual(scaleBBox([100, 200, 300, 250], from, to), [200, 400, 600, 500]);
  assert.deepEqual(
    scalePolygon([[10, 20], [50, 20], [50, 40], [10, 40]], from, to),
    [[20, 40], [100, 40], [100, 80], [20, 80]]
  );
});

test('normalizePaddleResult preserves exact punctuation, slashes, leading zeros, and decimals', () => {
  const out = normalizePaddleResult({
    rawResult: {
      image: { width: 1000, height: 1500 },
      items: [
        { text: 'Invoice No.: ZIPU019157/29', score: 0.98412, poly: [[50, 80], [400, 80], [400, 110], [50, 110]] },
        { text: '000123-AB/26', score: 1.2, poly: [[50, 120], [250, 120], [250, 150], [50, 150]] },
        { text: '53.32', score: -0.1, poly: [[500, 120], [580, 120], [580, 150], [500, 150]] },
      ],
      metrics: { detMs: 420, recMs: 310, totalMs: 730, detectedBoxes: 3, recognizedCount: 3 },
      runtime: { requestedBackend: 'wasm', detProvider: 'wasm', recProvider: 'wasm' },
    },
    uploadOrder: 1,
    imageSha256: 'a'.repeat(64),
    origWidth: 2000,
    origHeight: 3000,
    procWidth: 1000,
    procHeight: 1500,
    modelVersion: 'PP-OCRv5-mobile-en-v1',
  });

  assert.equal(out.engine, 'paddleocr-js');
  assert.equal(out.coordinate_system, 'xyxy_pixel_top_left');
  assert.equal(out.lines.length, 3);
  assert.equal(out.lines[0].text, 'Invoice No.: ZIPU019157/29');
  assert.deepEqual(out.lines[0].bbox, [50, 80, 400, 110]);
  assert.deepEqual(out.lines[0].orig_bbox, [100, 160, 800, 220]);
  assert.equal(out.lines[0].confidence, 0.9841);
  assert.equal(out.lines[1].text, '000123-AB/26');
  assert.equal(out.lines[1].confidence, 1);
  assert.equal(out.lines[2].text, '53.32');
  assert.equal(out.lines[2].confidence, 0);
});

