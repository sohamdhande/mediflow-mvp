/**
 * Pure, testable OCR geometry and payload normalization helpers.
 * Converts @paddleocr/paddleocr-js polygon output into MediFlow's OcrPageResult schema
 * without altering, autocorrecting, or stripping punctuation from recognized text.
 */

export function polygonToBBox(poly, maxWidth = null, maxHeight = null) {
  if (!Array.isArray(poly) || poly.length === 0) {
    return [0, 0, 0, 0];
  }
  let x1 = Infinity;
  let y1 = Infinity;
  let x2 = -Infinity;
  let y2 = -Infinity;
  for (const pt of poly) {
    if (!Array.isArray(pt) || pt.length < 2) continue;
    const x = Number(pt[0]);
    const y = Number(pt[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    if (x < x1) x1 = x;
    if (y < y1) y1 = y;
    if (x > x2) x2 = x;
    if (y > y2) y2 = y;
  }
  if (!Number.isFinite(x1)) return [0, 0, 0, 0];
  const clampX = (v) => (maxWidth != null ? Math.max(0, Math.min(maxWidth, Math.round(v))) : Math.max(0, Math.round(v)));
  const clampY = (v) => (maxHeight != null ? Math.max(0, Math.min(maxHeight, Math.round(v))) : Math.max(0, Math.round(v)));
  return [clampX(x1), clampY(y1), clampX(x2), clampY(y2)];
}

export function scaleBBox(bbox, fromSize, toSize) {
  const fw = Math.max(1, Number(fromSize.width) || 1);
  const fh = Math.max(1, Number(fromSize.height) || 1);
  const tw = Math.max(1, Number(toSize.width) || 1);
  const th = Math.max(1, Number(toSize.height) || 1);
  const sx = tw / fw;
  const sy = th / fh;
  return [
    Math.max(0, Math.min(tw, Math.round(bbox[0] * sx))),
    Math.max(0, Math.min(th, Math.round(bbox[1] * sy))),
    Math.max(0, Math.min(tw, Math.round(bbox[2] * sx))),
    Math.max(0, Math.min(th, Math.round(bbox[3] * sy))),
  ];
}

export function scalePolygon(poly, fromSize, toSize) {
  const fw = Math.max(1, Number(fromSize.width) || 1);
  const fh = Math.max(1, Number(fromSize.height) || 1);
  const tw = Math.max(1, Number(toSize.width) || 1);
  const th = Math.max(1, Number(toSize.height) || 1);
  const sx = tw / fw;
  const sy = th / fh;
  return (poly || []).map((pt) => [
    Math.max(0, Math.min(tw, Math.round(Number(pt[0]) * sx))),
    Math.max(0, Math.min(th, Math.round(Number(pt[1]) * sy))),
  ]);
}

function clampConfidence(score) {
  const n = Number(score);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(1, Number(n.toFixed(4))));
}

/**
 * Normalize one @paddleocr/paddleocr-js OcrResult into MediFlow's client OCR payload.
 * Preserves exact raw text (slashes, hyphens, leading zeros, decimals, casing).
 */
export function normalizePaddleResult({
  rawResult,
  uploadOrder,
  imageSha256,
  origWidth,
  origHeight,
  procWidth,
  procHeight,
  modelVersion,
  detModelName = 'PP-OCRv5_mobile_det',
  recModelName = 'en_PP-OCRv5_mobile_rec',
}) {
  const fromSize = { width: procWidth || rawResult?.image?.width || origWidth, height: procHeight || rawResult?.image?.height || origHeight };
  const toSize = { width: origWidth || fromSize.width, height: origHeight || fromSize.height };
  const rawItems = Array.isArray(rawResult?.items) ? rawResult.items : [];

  const lines = [];
  for (const item of rawItems) {
    const text = typeof item?.text === 'string' ? item.text : '';
    if (!text) continue;
    const rawPoly = Array.isArray(item.poly) ? item.poly : [];
    const bbox = polygonToBBox(rawPoly, fromSize.width, fromSize.height);
    const origBBox = scaleBBox(bbox, fromSize, toSize);
    if (bbox[0] >= bbox[2] || bbox[1] >= bbox[3]) continue;
    const origPoly = scalePolygon(rawPoly, fromSize, toSize);
    lines.push({
      text,
      confidence: clampConfidence(item.score),
      poly: scalePolygon(rawPoly, fromSize, fromSize),
      orig_poly: origPoly,
      bbox,
      orig_bbox: origBBox,
    });
  }

  return {
    upload_order: uploadOrder,
    image_sha256: imageSha256,
    engine: 'paddleocr-js',
    model_version: modelVersion,
    det_model: detModelName,
    rec_model: recModelName,
    coordinate_system: 'xyxy_pixel_top_left',
    width: Math.round(fromSize.width),
    height: Math.round(fromSize.height),
    orig_width: Math.round(toSize.width),
    orig_height: Math.round(toSize.height),
    lines,
    metrics: {
      det_ms: Number(rawResult?.metrics?.detMs || 0),
      rec_ms: Number(rawResult?.metrics?.recMs || 0),
      total_ms: Number(rawResult?.metrics?.totalMs || 0),
      detected_boxes: Number(rawResult?.metrics?.detectedBoxes || lines.length),
      recognized_count: Number(rawResult?.metrics?.recognizedCount || lines.length),
    },
    runtime: {
      requested_backend: rawResult?.runtime?.requestedBackend || 'wasm',
      det_provider: rawResult?.runtime?.detProvider || 'wasm',
      rec_provider: rawResult?.runtime?.recProvider || 'wasm',
    },
  };
}

