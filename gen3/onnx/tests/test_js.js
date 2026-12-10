// ONNX through gen3_onnx.js and onnxruntime-web vs LightGBM, on real test rows.
// Usage: node tests/test_js.js   (needs: npm install onnxruntime-web)
'use strict';
const fs = require('fs');
const path = require('path');
const ort = require('onnxruntime-web');
const G = require(path.join(__dirname, '..', 'gen3_onnx.js'));

const B = path.join(__dirname, '..');
const meta = JSON.parse(fs.readFileSync(path.join(B, 'models.json'), 'utf8'));
const cases = JSON.parse(fs.readFileSync(path.join(B, 'tests', 'fixture.json'), 'utf8'));
ort.env.wasm.numThreads = 1;

(async () => {
  let worst = 0;
  for (const [name, model] of Object.entries(meta.models)) {
    const session = await ort.InferenceSession.create(fs.readFileSync(path.join(B, model.file)));
    let d = 0;
    for (const r of cases[name]) {
      const x = G.toModelInput(r.features, model);
      const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
      d = Math.max(d, Math.abs(out.probabilities.data[1] - r.p_lightgbm));
    }
    worst = Math.max(worst, d);
    console.log(`${name.padEnd(15)} rows ${String(cases[name].length).padStart(3)}  max |ONNX(js) - LightGBM| ${d.toExponential(1)}`);
  }
  console.log(`worst ${worst.toExponential(1)}`);
  process.exit(worst < 1e-5 ? 0 : 1);
})();
