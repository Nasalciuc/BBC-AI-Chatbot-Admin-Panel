/*
 * Turn a gen-3 feature object (gen3_tracker.js featuresAt, or features_at in Python) into the input of an ONNX model
 * from models.json, for onnxruntime-web (browser) or onnxruntime-node.
 *
 *   const model = meta.models['live_safe_t15'];
 *   const session = await ort.InferenceSession.create('site/live_safe_t15.onnx');
 *   const snap = tracker.snapshotAt(15);       // one read, once the model has loaded
 *   // no score once the visit has a contact, for a session posthog-js does not name (another tab can have stored a
 *   // newer one), nor from a read that began before the visit was 15.1 s old, which can lack codes by 15 s: the guards
 *   // of gen3/README.md, checked again on any later read before it is scored
 *   if (snap !== null && snap.eligible && snap.sid === posthog.get_session_id() && snap.at >= 15.1) {
 *     const features = Gen3.featuresAt(Gen3.parseSequence(snap.seq), 15, snap.static, null, meta.vocab);
 *     const x = Gen3Onnx.toModelInput(features, model);
 *     const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
 *     const p = out.probabilities.data[1];    // P(contact later in this visit)
 *   }
 *
 * Works as a plain <script> (window.Gen3Onnx) and in Node (module.exports).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.Gen3Onnx = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';
  const MOMENTS = [0, 15, 30, 60, 120];
  const indexCache = new WeakMap();

  function categoryIndex(model) {
    let idx = indexCache.get(model);
    if (!idx) {
      idx = {};
      Object.keys(model.categorical).forEach((f) => {
        const m = new Map();
        model.categorical[f].forEach((c, i) => m.set(c, i));
        idx[f] = m;
      });
      indexCache.set(model, idx);
    }
    return idx;
  }

  // Unknown or missing categories and missing numbers become NaN, as LightGBM treats them during training.
  function toModelInput(features, model) {
    const idx = categoryIndex(model);
    const x = new Float32Array(model.features.length);
    model.features.forEach((f, j) => {
      const v = features[f];
      if (idx[f]) {
        x[j] = idx[f].has(v) ? idx[f].get(v) : NaN;
      } else {
        x[j] = v === null || v === undefined || v === '' || Number.isNaN(Number(v)) ? NaN : Number(v);
      }
    });
    return x;
  }

  function modelName(t, variant) { return (variant || 'live_safe') + '_t' + t; }

  return { MOMENTS, toModelInput, modelName };
});
