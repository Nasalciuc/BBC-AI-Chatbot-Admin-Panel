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
// the ten models the bundle must hold, named here rather than read from the models.json under test
const EXPECTED = ['live_safe', 'full'].flatMap((v) => [0, 15, 30, 60, 120].map((t) => `${v}_t${t}`));

// The runner starts at the end of this file, once every declaration below is made: started here, a fixture with no
// rows reached examples() before its marks (EXAMPLE_OPEN) were declared, and the ReferenceError stopped it before its
// report (CodeRabbit #321).
async function main() {
  const failed = [];
  const names = Object.keys(meta.models);
  const missing = EXPECTED.filter((n) => !names.includes(n));
  const extra = names.filter((n) => !EXPECTED.includes(n));
  if (missing.length || extra.length) failed.push(`models: missing ${missing}, unexpected ${extra}`);
  // each model sits at the moment its name says (Python's Gen3Onnx picks models by moment_s)
  const misplaced = names.filter((n) => meta.models[n].moment_s !== Number(n.split('_t').pop()));
  if (misplaced.length) failed.push(`models at the wrong moment: ${misplaced}`);
  let worst = 0;
  for (const name of EXPECTED.filter((n) => names.includes(n))) {
    const model = meta.models[name];
    const rows = cases[name] || [];
    if (!rows.length) { failed.push(`${name}: no fixture rows`); continue; }
    const session = await ort.InferenceSession.create(fs.readFileSync(path.join(B, model.file)));
    let d = 0;
    let notFinite = 0;
    for (const r of rows) {
      const x = G.toModelInput(r.features, model);
      const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
      const diff = Math.abs(out.probabilities.data[1] - r.p_lightgbm);
      if (Number.isFinite(diff)) d = Math.max(d, diff); else notFinite += 1;
    }
    if (notFinite) failed.push(`${name}: ${notFinite} predictions are not finite`);
    worst = Math.max(worst, d);
    console.log(`${name.padEnd(15)} rows ${String(rows.length).padStart(3)}  max |ONNX(js) - LightGBM| ${d.toExponential(1)}`);
  }
  console.log(`worst ${worst.toExponential(1)}`);
  if (!(worst < 1e-5)) failed.push(`largest difference ${worst.toExponential(1)}`);
  // The encoder's probes below read live_safe_t15: a manifest without it was reported above (missing), and they are
  // left out, so the run reaches the report of every failure, not a TypeError on the missing model (CodeRabbit #321).
  const one = meta.models.live_safe_t15;
  if (one) probes(one, failed);
  else failed.push('live_safe_t15: no model, so the encoder probes did not run');
  examples(failed);
  if (process.env.GEN3_ONNX_JS_COPY !== '1') emptyFixture(failed);
  failed.forEach((f) => console.log('FAILED:', f));
  process.exitCode = failed.length ? 1 : 0;   // not process.exit(): the FAILED lines above reach a pipe whole
}

// The usage examples of gen3_onnx.js (its header) and of the README parse as a module's top level, where a reader may
// paste them (top-level await allowed, a return not): each written to a file of its own and checked by node --check,
// which parses them without running them; a fixed module with a return at its top level is refused, whatever the
// examples' own lines say (CodeRabbit #321). The header's example is every line between its two marks, so a line added
// before `const model`, a top-level return say, is parsed with it; the extraction began at `const model` and left such
// a line out (CodeRabbit #321)
const EXAMPLE_OPEN = ' *   // -- example --';
const EXAMPLE_CLOSE = ' *   // -- end of example --';
function headerExample(header) {   // the lines between the two marks, once each, without the comment's ' * '; '' if not so
  const lines = header.split('\n');
  const open = lines.indexOf(EXAMPLE_OPEN);
  const close = lines.indexOf(EXAMPLE_CLOSE);
  if (open < 0 || close <= open || lines.lastIndexOf(EXAMPLE_OPEN) !== open || lines.lastIndexOf(EXAMPLE_CLOSE) !== close) {
    return '';
  }
  return lines.slice(open + 1, close).map((l) => l.replace(/^ \* ?/, '')).join('\n');
}
function examples(failed) {
  const { spawnSync } = require('child_process');
  const os = require('os');
  const header = fs.readFileSync(path.join(B, 'gen3_onnx.js'), 'utf8');
  const fromHeader = headerExample(header);
  const readme = fs.readFileSync(path.join(B, 'README.md'), 'utf8');
  const block = readme.match(/```js\n((?:(?!```)[\s\S])*?const snap = tracker\.snapshotAt\(15\);[\s\S]*?)```/);
  const fromReadme = block ? block[1] : '';
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-example-'));
  const parses = (code, name) => {
    const file = path.join(dir, name);
    fs.writeFileSync(file, code);
    return spawnSync(process.execPath, ['--check', file], { encoding: 'utf8' }).status === 0;
  };
  // the control: the same check refuses a top-level return, and takes a top-level await
  const withReturn = 'const snap = await Promise.resolve(null);\nif (snap === null) return;\n';
  // ... and the extraction keeps a line before `const model`: the header with a return added there parses no more
  const guarded = header.replace(EXAMPLE_OPEN + '\n', EXAMPLE_OPEN + '\n *   if (!ready) return;\n');
  const ok = fromHeader.includes('await session.run(') && fromReadme.includes('await session.run(')
    && parses(fromHeader, 'header.mjs') && parses(fromReadme, 'readme.mjs')
    && !parses(withReturn, 'with_return.mjs') && parses(withReturn.replace('return;', '{}'), 'without_return.mjs')
    && guarded !== header && headerExample(guarded).split('\n')[0].trim() === 'if (!ready) return;'
    && !parses(headerExample(guarded), 'guarded.mjs');
  fs.rmSync(dir, { recursive: true, force: true });
  console.log(`the usage examples of gen3_onnx.js and the README parse as a module's top level: ${ok}`);
  if (!ok) failed.push('usage examples: not a module top level');
}

function probes(one, failed) {
  // a number the float32 input cannot hold is missing, as in gen3_onnx.py: a width of 1e39 or of infinity, either sign,
  // in text too; a width it holds is kept, the largest float32 among them (CodeRabbit #321)
  const at = one.features.indexOf('viewport_width');
  const width = (w) => G.toModelInput({ viewport_width: w }, one)[at];
  const rangeOk = at >= 0 && [1e39, -1e39, Infinity, -Infinity, '1e39', null].every((w) => Number.isNaN(width(w)))
    && width(390) === 390 && width('390') === 390 && width(3.4028234663852886e38) === 3.4028234663852886e38;
  console.log(`a number the float32 input cannot hold is missing, one it holds is kept: ${rangeOk}`);
  if (!rangeOk) failed.push('toModelInput: numbers beyond float32');
  // an empty or blank string is a missing number, where Number() would give 0, as in gen3_onnx.py, and so is one that
  // reads as no number; 0 and '390' are kept. A category that is no string (a list) is an unknown one, as in Python;
  // 'Mobile' keeps its index (CodeRabbit #321)
  const dev = one.features.indexOf('device');
  const device = (d) => G.toModelInput({ device: d }, one)[dev];
  const blankOk = ['', ' ', '\t', 'abc', [390], undefined].every((w) => Number.isNaN(width(w)))
    && width(0) === 0 && width('390') === 390 && width(' 390 ') === 390 && width(true) === 1;
  const categoryOk = dev >= 0 && Number.isNaN(device(['Mobile'])) && Number.isNaN(device(1))
    && Number.isNaN(device('Phone')) && device('Mobile') === one.categorical.device.indexOf('Mobile');
  console.log(`a blank or unreadable number is missing, 0 and '390' are kept: ${blankOk}; `
    + `a category that is no string is unknown: ${categoryOk}`);
  if (!(blankOk && categoryOk)) failed.push('toModelInput: blank numbers or categories that are no strings');
  // one grammar for a number written as a string, the cases test_python.py reads too (number_strings.json): "0x186",
  // "Infinity" and "3_90" among them, which Number() and float() each read in a way of their own (CodeRabbit #321)
  const strings = JSON.parse(fs.readFileSync(path.join(B, 'tests', 'number_strings.json'), 'utf8')).cases;
  const grammarBad = strings.filter(([text, want]) => (want === null ? !Number.isNaN(width(text)) : width(text) !== want));
  const grammarOk = strings.length > 0 && grammarBad.length === 0;
  console.log(`one grammar for a number written as a string, ${strings.length} cases: ${grammarOk}`
    + (grammarBad.length ? ` ${JSON.stringify(grammarBad)}` : ''));
  if (!grammarOk) failed.push('toModelInput: the grammar of a number written as a string');
}

// This runner on a copy of the bundle whose fixture.json holds no rows: it reports each model without rows and every
// other check, and ends with 1; before, it stopped on a ReferenceError before its report (CodeRabbit #321)
function emptyFixture(failed) {
  const { spawnSync } = require('child_process');
  const os = require('os');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-onnx-js-'));
  try {
    fs.cpSync(B, dir, { recursive: true, filter: (src) => path.basename(src) !== '__pycache__' });
    fs.writeFileSync(path.join(dir, 'tests', 'fixture.json'), '{}');
    const run = spawnSync(process.execPath, [path.join(dir, 'tests', 'test_js.js')],
      { encoding: 'utf8', env: Object.assign({}, process.env, { GEN3_ONNX_JS_COPY: '1' }) });
    const lines = run.stdout.split('\n');
    const ok = run.status === 1 && !/ReferenceError/.test(run.stdout + run.stderr)
      && EXPECTED.every((n) => lines.indexOf(`FAILED: ${n}: no fixture rows`) >= 0)
      && lines.some((l) => l.startsWith('the usage examples of gen3_onnx.js and the README parse'));
    console.log(`this runner on a fixture with no rows reports every model and runs every other check: ${ok}`);
    if (!ok) failed.push(`a fixture with no rows: exit ${run.status}, ${(run.stderr || '').trim().slice(-200)}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

main().catch((e) => {
  console.log('FAILED: the runner stopped:', e && e.message);
  process.exitCode = 1;
});
