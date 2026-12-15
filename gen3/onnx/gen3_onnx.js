/*
 * Turn a gen-3 feature object (gen3_tracker.js featuresAt, or features_at in Python) into the input of an ONNX model
 * from models.json, for onnxruntime-web (browser) or onnxruntime-node. As a module's top level (tests/test_js.js parses
 * every line between the two marks):
 *
 *   // -- example --
 *   const model = meta.models['live_safe_t15'];
 *   const session = await ort.InferenceSession.create('site/live_safe_t15.onnx');
 *   const snap = tracker.snapshotAt(15);       // one read, once the model has loaded
 *   // no score once the visit has a contact, for a session posthog-js does not name (another tab can have stored a
 *   // newer one), nor from a read that began before the visit was 15.1 s old: the guards of gen3/README.md, checked
 *   // again on any later read before it is scored. The age lets the second's codes be captured before the read; it
 *   // does not make every tab write them by then: a code another tab captured by 15 s and wrote after the read is not
 *   // in it (gen3/README.md). The session by Gen3.sameSession: the tracker keeps a UUIDv7 id in small letters, and
 *   // posthog-js can name it in capitals (CodeRabbit #321, round 44)
 *   const sameSession = () => Gen3.sameSession(snap.sid, posthog.get_session_id());
 *   if (snap !== null && snap.eligible && sameSession() && snap.at >= 15.1) {
 *     const features = Gen3.featuresAt(Gen3.parseSequence(snap.seq), 15, snap.static, null, meta.vocab);
 *     const x = Gen3Onnx.toModelInput(features, model);
 *     const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
 *     // the session can change while the model runs: a score of the read's session is not logged in another. The
 *     // read itself does not change: a contact made meanwhile comes after 15 s, the outcome the score is about. A
 *     // condition, not a return: the example can run as a module's top level, where a return does not parse
 *     // (CodeRabbit #321)
 *     if (sameSession()) {
 *       const p = Gen3Onnx.probabilityOf(out);  // P(contact later in this visit)
 *     }
 *   }
 *   // -- end of example --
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

  // the largest finite float32, the type of the model's input: a number beyond it would reach the model as infinity
  const FLOAT32_MAX = 3.4028234663852886e38;
  // The one grammar a string is read as a number by, here and in gen3_onnx.py: a decimal number in ASCII digits, with
  // ASCII spaces, tabs and line ends around it ("390", " 390 ", "-0.5", "1e3"). Number() alone also reads "0x186",
  // "0b101" and "Infinity", float() in Python "3_90" and other scripts' digits: the two would give the model different
  // inputs for one feature dict (onnx/tests/number_strings.json, both runners) (CodeRabbit #321).
  const DECIMAL = /^[ \t\n\r\f\v]*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t\n\r\f\v]*$/;
  // Unknown or missing categories and missing numbers become NaN, as LightGBM treats them during training, and so does
  // a number the float32 input cannot hold (beyond FLOAT32_MAX, an infinity among them), as gen3_onnx.py encode() does:
  // a width of 1e39 is no width, not a width larger than any (CodeRabbit #321). A number is a number (a boolean as 0
  // or 1), or a string written as one (DECIMAL); anything else is missing: an empty or blank string, where Number()
  // would give 0, a string of no decimal number, a list, null (CodeRabbit #321).
  function toModelInput(features, model) {
    const idx = categoryIndex(model);
    const x = new Float32Array(model.features.length);
    model.features.forEach((f, j) => {
      const v = features[f];
      if (idx[f]) {
        x[j] = idx[f].has(v) ? idx[f].get(v) : NaN;
      } else {
        const n = typeof v === 'number' || typeof v === 'boolean' || (typeof v === 'string' && DECIMAL.test(v))
          ? Number(v) : NaN;
        x[j] = Math.abs(n) <= FLOAT32_MAX ? n : NaN;
      }
    });
    return x;
  }

  function modelName(t, variant) { return (variant || 'live_safe') + '_t' + t; }

  // The probability of a contact a model's run gave, its `probabilities` output's second class: a number from 0 to 1,
  // or an Error. An output with no second class, or one that is NaN or outside [0, 1], was served by the scoring
  // service as a score, `p: NaN`, which JSON writes as null beside eligible: true, and counted as scored on /health
  // (CodeRabbit #321, round 44). Only from one row of two classes, its shape [1, 2]: a [2, 1] output of the same two
  // values gave the second row's value as the second class's; and only a number: a string tensor's "" read as 0, a
  // score (CodeRabbit #321, round 45). And only of floats, as Python's probability_of reads them: an int32 tensor's
  // [0, 1] gave 1, a score. Its data a Float32Array or a Float64Array, and its element type, where it names one
  // (onnxruntime's `type`), float32 or float64 (CodeRabbit #321, round 48). The shape is read as it is, its values
  // never converted: dims [true, "2"] read through Number() as [1, 2], and passed (CodeRabbit #321, round 49)
  const FLOAT_TYPES = ['float32', 'float64'];
  function floatsOf(tensor) {
    const data = tensor.data;
    return (data instanceof Float32Array || data instanceof Float64Array)
      && (tensor.type === undefined || FLOAT_TYPES.indexOf(tensor.type) >= 0);
  }
  function probabilityOf(out) {
    const tensor = out && out.probabilities;
    const data = tensor && tensor.data;
    const dims = tensor && tensor.dims ? Array.from(tensor.dims) : null;
    const p = data && data.length === 2 && dims && dims.length === 2 && dims[0] === 1 && dims[1] === 2
      && floatsOf(tensor) ? data[1] : NaN;
    if (!(p >= 0 && p <= 1)) {
      throw new Error(`the model gave no probability from 0 to 1 (${data ? `${data.length} values, shape `
        + `[${dims ? dims.join(', ') : ''}], ${tensor.type || (data.constructor && data.constructor.name)}`
        : 'no output'})`);
    }
    return p;
  }

  return { MOMENTS, toModelInput, modelName, probabilityOf };
});
