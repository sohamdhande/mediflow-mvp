export const PADDLE_OCR_SDK_VERSION = '0.4.2';
export const MODEL_SCHEMA_VERSION = 1;
export const MODEL_VERSION = 'PP-OCRv5-mobile-en-v1';
export const MODEL_LANGUAGE = 'en';
export const ORT_WASM_PATHS = '/static/ocr-dist/ort/';

export const MODEL_ASSETS = [
  {
    id: 'det',
    name: 'PP-OCRv5_mobile_det',
    role: 'Text detection',
    url: 'https://paddle-model-ecology.bj.bcebos.com/paddlex/official_inference_model/paddle3.0.0/PP-OCRv5_mobile_det_onnx_infer.tar',
    size: 4843520,
    sha256: '781056046c9ed77a15c94681605db6a0f62317c2e9cce6931c71da2478d4bc30',
  },
  {
    id: 'rec',
    name: 'en_PP-OCRv5_mobile_rec',
    role: 'English text recognition',
    url: 'https://paddle-model-ecology.bj.bcebos.com/paddlex/official_inference_model/paddle3.0.0/en_PP-OCRv5_mobile_rec_onnx_infer.tar',
    size: 7874560,
    sha256: '4424e851309b291b00aab8191cd4314cefbd2d1b2381ff8994019d262fa95e28',
  },
];

export const TOTAL_MODEL_BYTES = MODEL_ASSETS.reduce((sum, item) => sum + item.size, 0);

export const MODEL_MANIFEST = {
  schemaVersion: MODEL_SCHEMA_VERSION,
  modelVersion: MODEL_VERSION,
  language: MODEL_LANGUAGE,
  sdkVersion: PADDLE_OCR_SDK_VERSION,
  totalBytes: TOTAL_MODEL_BYTES,
  assets: MODEL_ASSETS,
};

