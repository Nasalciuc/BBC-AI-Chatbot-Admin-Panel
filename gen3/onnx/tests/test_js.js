// ONNX through gen3_onnx.js and onnxruntime-web vs LightGBM, on real test rows.
// Usage: node tests/test_js.js   (needs: npm install onnxruntime-web)
'use strict';
const fs = require('fs');
const path = require('path');
const ort = require('onnxruntime-web');
const G = require(path.join(__dirname, '..', 'gen3_onnx.js'));

const B = path.join(__dirname, '..');
const meta = JSON.parse(fs.readFileSync(path.join(B, 'models.json'), 'utf8'));
// the fixture this run reads: the bundle's own, or, for this runner's check of itself (emptyFixture), the one its
// parent names, so that run is this file in its own place, finding onnxruntime-web where this one does (CodeRabbit #321)
const FIXTURE = process.env.GEN3_ONNX_JS_FIXTURE || path.join(B, 'tests', 'fixture.json');
const cases = JSON.parse(fs.readFileSync(FIXTURE, 'utf8'));
ort.env.wasm.numThreads = 1;
// the ten models the bundle must hold, named here rather than read from the models.json under test
const EXPECTED = ['live_safe', 'full'].flatMap((v) => [0, 15, 30, 60, 120].map((t) => `${v}_t${t}`));

// A LightGBM probability: a finite number from 0 to 1, 0 and 1 themselves too. One outside, 1.000001 say, came
// within the tolerance of a model's 1, and the row passed against no probability (CodeRabbit #321, round 48)
const isProbability = (p) => Number.isFinite(p) && p >= 0 && p <= 1;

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
    let noReference = 0;
    let compared = 0;   // the rows whose two probabilities were compared, printed: textReference reads each model's
    for (const r of rows) {
      // each a finite number before the two are subtracted: a LightGBM probability written as text
      // ("0.0598789877586145") was read as the number it spells, and the row passed with no numeric reference
      // (CodeRabbit #321). The reference is checked first, so a row with none is neither encoded nor run: one whose
      // features could not be encoded stopped the runner before it was reported (CodeRabbit #321)
      if (!isProbability(r.p_lightgbm)) { noReference += 1; continue; }
      const x = G.toModelInput(r.features, model);
      const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
      // read as the scoring service reads it (gen3/scoring/index.ts): a number from 0 to 1, or an Error
      let p = null;
      try {
        p = G.probabilityOf(out);
      } catch (e) {
        notFinite += 1;
      }
      if (p !== null) {
        d = Math.max(d, Math.abs(p - r.p_lightgbm));
        compared += 1;
      }
    }
    if (notFinite) failed.push(`${name}: ${notFinite} predictions are no probability from 0 to 1`);
    if (noReference) {
      failed.push(`${name}: ${noReference} fixture rows hold no LightGBM probability from 0 to 1`);
    }
    worst = Math.max(worst, d);
    console.log(`${name.padEnd(15)} rows ${String(rows.length).padStart(3)}  compared ${String(compared).padStart(3)}  `
      + `max |ONNX(js) - LightGBM| ${d.toExponential(1)}`);
  }
  console.log(`worst ${worst.toExponential(1)}`);
  if (!(worst < 1e-5)) failed.push(`largest difference ${worst.toExponential(1)}`);
  // The encoder's probes below read live_safe_t15: a manifest without it was reported above (missing), and they are
  // left out, so the run reaches the report of every failure, not a TypeError on the missing model (CodeRabbit #321).
  const one = meta.models.live_safe_t15;
  if (one) probes(one, failed);
  else failed.push('live_safe_t15: no model, so the encoder probes did not run');
  examples(failed);
  probabilities(failed);
  await sessions(failed);
  // ... and the checks hold for a README whose example is written otherwise, `let snap` or the read on a line of its
  // own: on 6db7112 the controls had nothing left to change there, and failed it (CodeRabbit #321). The rewordings are
  // made in an example of the check's own (OWN), not the README's, which examples() above checks as it is written: one
  // the README's own wording already was left nothing to change, and failed (CodeRabbit #321, round 41). Control: one
  // whose example cannot parse, a return in it, fails
  const reworded = [OWN.replace('const snap = tracker', 'let snap = tracker'),
    OWN.replace('const snap = tracker', 'const snap =\n  tracker')];
  // ... and one with an earlier block that quotes its example's lines: the empty example of the control is made by the
  // marks' place, and that block kept (CodeRabbit #321, round 44)
  const ownBody = readmeExample(OWN);
  const quoting = '```js\n' + ownBody + '\n```\n\n' + OWN;
  const rewordedOk = examples([], { readme: OWN, quiet: true })
    && reworded.every((text) => text !== OWN && examples([], { readme: text, quiet: true }))
    && examples([], { readme: quoting, quiet: true }) && readmeExample(quoting) === ownBody
    && emptied(quoting).startsWith('```js\n' + ownBody + '\n```\n') && readmeExample(emptied(quoting)) === ''
    && emptied(quoting) !== quoting && emptied('no example') === 'no example'
    && !examples([], { readme: OWN.replace(README_OPEN + '\n', README_OPEN + '\nreturn;\n'), quiet: true });
  console.log(`the usage examples' checks on a README whose example is worded otherwise: ${rewordedOk}`);
  if (!rewordedOk) failed.push('usage examples: the checks failed a README worded otherwise');
  // ... and its folder goes however its work ends: a write there that fails, here the second, leaves no folder, and
  // the error goes on as before (CodeRabbit #321)
  let madeDir = null;
  let writes = 0;
  let thrown = null;
  try {
    examples([], { made: (d) => { madeDir = d; },
      write: (f, x) => {
        writes += 1;
        if (writes === 2) throw new Error('ENOSPC: no space left');
        fs.writeFileSync(f, x);
      } });
  } catch (e) {
    thrown = e;
  }
  const cleanupOk = thrown !== null && /ENOSPC/.test(thrown.message) && madeDir !== null && !fs.existsSync(madeDir);
  console.log(`the usage examples' folder removed when a write in it fails: ${cleanupOk}`);
  if (!cleanupOk) failed.push('usage examples: a write that failed left their folder');
  // ... and 0 and 1 are probabilities, a millionth past either end none (CodeRabbit #321, round 48)
  const rangeOk = [0, 1, 0.5].every(isProbability) && ![1.000001, -0.000001, '0.5', NaN, null].some(isProbability);
  console.log(`a LightGBM probability read from 0 to 1, both ends kept: ${rangeOk}`);
  if (!rangeOk) failed.push('the LightGBM probability is not read from 0 to 1');
  if (process.env.GEN3_ONNX_JS_FIXTURE === undefined) {
    emptyFixture(failed);
    textReference(failed);
    // ... and a child that cannot start is reported with its launch error, not a TypeError on output it never wrote:
    // the same run given an executable that is not there (CodeRabbit #321)
    const launch = [];
    emptyFixture(launch, path.join(B, 'tests', 'no-such-node'), true);
    const launchOk = launch.length === 1 && launch[0].indexOf('the child did not start') >= 0
      && launch[0].indexOf('TypeError') < 0;
    console.log(`a child that cannot start is reported with its launch error: ${launchOk}`);
    if (!launchOk) failed.push(`a child that cannot start: ${launch.join('; ')}`);
    // ... and a child past its deadline is killed and reported, one that would catch a SIGTERM too, where spawnSync
    // waited for it (runChild) (CodeRabbit #321, round 44). Control: one that ends in time is read as before
    const began = Date.now();
    const stalled = runChild(process.execPath,
      ['-e', "process.on('SIGTERM', () => {}); setInterval(() => {}, 1000);"], {}, 1500);
    const quick = runChild(process.execPath, ['-e', 'process.exit(3)'], {}, 60000);
    const deadlineOk = Boolean(stalled.error) && stalled.error.code === 'ETIMEDOUT' && stalled.signal === 'SIGKILL'
      && Date.now() - began < 30000 && !quick.error && quick.status === 3;
    console.log(`a child past its deadline is killed and reported: ${deadlineOk}`);
    if (!deadlineOk) failed.push('a child past its deadline');
    neverSettles(failed);
  }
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
// The README's example is found the same way, by two marks of its own, the first and last lines of its ```js block: it
// was the block holding `const snap = tracker.snapshotAt(15);` as written, so a `let snap`, or the read on a line of
// its own, left no example, and a space before `session.run`'s `(` failed the check, though each still parses; what
// lies between the marks is the parser's to judge, so long as something does (CodeRabbit #321)
const README_OPEN = '// -- example --';
const README_CLOSE = '// -- end of example --';
// a README of the check's own, its example between the marks, for the checks to reword (examples, rewordedOk)
const OWN = ['# usage', '', '```js', README_OPEN, 'const snap = tracker.snapshotAt(15);',
  'const out = await session.run(feeds);', README_CLOSE, '```', ''].join('\n');
// the lines between two marks, once each, the close after the open, and where the two stand; null if not so
function marked(lines, open, close) {
  const from = lines.indexOf(open);
  const to = lines.indexOf(close);
  if (from < 0 || to <= from || lines.lastIndexOf(open) !== from || lines.lastIndexOf(close) !== to) return null;
  return { from, to, lines: lines.slice(from + 1, to) };
}
function headerExample(header) {   // the lines between the two marks, without the comment's ' * '; '' if not so
  const found = marked(header.split('\n'), EXAMPLE_OPEN, EXAMPLE_CLOSE);
  return found === null ? '' : found.lines.map((l) => l.replace(/^ \* ?/, '')).join('\n');
}
// A file as text with its lines ended by '\n': a checkout with core.autocrlf (Windows, say) ends them with '\r\n', where
// the marks of the header's example and the README's fence were not found, and the examples were reported invalid
// though they parse (CodeRabbit #321)
const textOf = (file) => fs.readFileSync(file, 'utf8').replace(/\r\n/g, '\n');
// `readme` with nothing between its example's marks, removed by their place: a replace() of the example's text emptied
// an earlier block that quoted it, and the check of an empty example failed a sound README (CodeRabbit #321, round
// 44); `readme` itself where it has no example
function emptied(readme) {
  const all = readme.split('\n');
  const found = marked(all, README_OPEN, README_CLOSE);
  return found === null ? readme : [...all.slice(0, found.from + 1), ...all.slice(found.to)].join('\n');
}
function readmeExample(readme) {   // the lines between its marks, which open and close one ```js block; '' if not so
  const all = readme.split('\n');
  const found = marked(all, README_OPEN, README_CLOSE);
  if (found === null || all[found.from - 1] !== '```js' || all[found.to + 1] !== '```') return '';
  return found.lines.some((l) => l.startsWith('```')) ? '' : found.lines.join('\n');
}
// What `node --check` made of a file, from spawnSync's result: 'parses' (it ran and exited 0), 'refused' (it ran and
// exited non-zero with a SyntaxError), or 'not checked': a child that did not start (error), was killed (a signal, its
// status null), or failed without a SyntaxError. `!parses()` took any of these for a refusal, so a negative case
// passed with no parser's word on it (CodeRabbit #321)
function checkOutcome(r) {
  if (r.error || r.signal !== null || typeof r.status !== 'number') return 'not checked';
  if (r.status === 0) return 'parses';
  return /SyntaxError/.test(r.stderr || '') ? 'refused' : 'not checked';
}
// The usage examples, checked in a folder of their own that goes however the work in it ends: a write that failed there
// left it and what was written in it (CodeRabbit #321). `io`, for the check of that: `write` in place of
// fs.writeFileSync, `made` told the folder's path; `readme`, the README's text in place of the file's, for the check
// that the controls hold whatever its example's wording, and `quiet` to say nothing of it. Returns whether every check
// held.
function examples(failed, io = {}) {
  const os = require('os');
  const write = io.write || fs.writeFileSync;
  const header = textOf(path.join(B, 'gen3_onnx.js'));
  const fromHeader = headerExample(header);
  const readme = io.readme === undefined ? textOf(path.join(B, 'README.md')) : io.readme;
  const fromReadme = readmeExample(readme);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-example-'));
  if (io.made) io.made(dir);
  let ok = false;
  try {
    // ... the same examples read from copies of the two files with their lines ended by '\r\n'
    write(path.join(dir, 'header_crlf.js'), header.replace(/\n/g, '\r\n'));
    write(path.join(dir, 'README_crlf.md'), readme.replace(/\n/g, '\r\n'));
    const crlfOk = headerExample(textOf(path.join(dir, 'header_crlf.js'))) === fromHeader
      && readmeExample(textOf(path.join(dir, 'README_crlf.md'))) === fromReadme;
    const check = (code, name) => {
      const file = path.join(dir, name);
      write(file, code);
      // with the children's deadline, killed past it (runChild): 'not checked' then (CodeRabbit #321, round 45)
      return checkOutcome(runChild(process.execPath, ['--check', file], {}, 60000));
    };
    const parses = (code, name) => check(code, name) === 'parses';
    const refused = (code, name) => check(code, name) === 'refused';
    // ... a child killed or not started, also one that wrote a SyntaxError first, or one that fails without a
    // SyntaxError, is no refusal (checkOutcome)
    const SYNTAX = 'SyntaxError: Illegal return statement';
    const outcomeOk = checkOutcome({ status: null, signal: 'SIGKILL', stderr: SYNTAX }) === 'not checked'
      && checkOutcome({ error: new Error('spawnSync node E2BIG'), status: null, signal: null, stderr: SYNTAX })
        === 'not checked'
      && checkOutcome({ error: new Error('spawnSync node ETIMEDOUT'), status: 1, signal: null, stderr: SYNTAX })
        === 'not checked'
      && checkOutcome({ status: 1, signal: null, stderr: 'Error: Cannot find module' }) === 'not checked'
      && checkOutcome({ status: 1, signal: null, stderr: SYNTAX }) === 'refused'
      && checkOutcome({ status: 0, signal: null, stderr: '' }) === 'parses';
    // the control: the same check refuses a top-level return, and takes a top-level await
    const withReturn = 'const snap = await Promise.resolve(null);\nif (snap === null) return;\n';
    // ... and the extraction keeps a line before `const model`: the header with a return added there parses no more
    const guarded = header.replace(EXAMPLE_OPEN + '\n', EXAMPLE_OPEN + '\n *   if (!ready) return;\n');
    // ... the README's example the same, a return after its first mark; and found however its lines are written: a
    // `let snap`, a space before a call's `(`, the read on a line of its own, each still the example and parsed
    // (CodeRabbit #321). Written into an example of the check's own between the marks, not the README's: a README
    // whose example said `let snap` already left that control nothing to change, and failed a sound example
    // (CodeRabbit #321)
    const readmeGuarded = readme.replace(README_OPEN + '\n', README_OPEN + '\nif (!ready) return;\n');
    const rewritten = [['let_snap', 'const snap = tracker', 'let snap = tracker'],
      ['spaced_call', 'await session.run(', 'await session.run ('],
      ['read_on_its_line', 'const snap = tracker', 'const snap =\n  tracker']]
      .map(([name, from, to]) => [name, OWN.replace(from, to)]);
    const rewrittenOk = parses(readmeExample(OWN), 'own.mjs') && rewritten.every(([name, text]) => text !== OWN
      && readmeExample(text) !== '' && readmeExample(text) !== readmeExample(OWN)
      && parses(readmeExample(text), `${name}.mjs`));
    // ... and no example where its marks are not one block's first and last lines, or stand twice (in the block, or
    // in a second block of their own after it), or hold nothing
    const noExample = [readme.replace(README_CLOSE + '\n```', '```\n' + README_CLOSE),
      readme.replace('```js\n' + README_OPEN, '```js\nconst ready = 1;\n' + README_OPEN),
      readme.replace(README_CLOSE, README_CLOSE + '\n' + README_CLOSE),
      readme.replace(README_OPEN, README_OPEN + '\n' + README_OPEN),
      `${readme}\n\`\`\`js\n${README_OPEN}\nconst other = 1;\n${README_CLOSE}\n\`\`\`\n`,
      readme.replace(README_OPEN, README_OPEN + '\n```\n```js'),
      emptied(readme)];
    const noExampleOk = noExample.every((text) => text !== readme && readmeExample(text).trim() === '');
    ok = fromHeader.trim() !== '' && fromReadme.trim() !== '' && crlfOk
      && outcomeOk && parses(fromHeader, 'header.mjs') && parses(fromReadme, 'readme.mjs')
      && refused(withReturn, 'with_return.mjs') && parses(withReturn.replace('return;', '{}'), 'without_return.mjs')
      && guarded !== header && headerExample(guarded).split('\n')[0].trim() === 'if (!ready) return;'
      && refused(headerExample(guarded), 'guarded.mjs')
      && readmeGuarded !== readme && readmeExample(readmeGuarded).split('\n')[0] === 'if (!ready) return;'
      && refused(readmeExample(readmeGuarded), 'readme_guarded.mjs') && rewrittenOk && noExampleOk;
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
  if (!io.quiet) {
    console.log(`the usage examples of gen3_onnx.js and the README parse as a module's top level, read alike from `
      + `files whose lines end in CRLF: ${ok}`);
  }
  if (!ok) failed.push('usage examples: not a module top level');
  return ok;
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

// A child run of this file, its environment this one's with `env` over it, stopped at its deadline (`ms`) and killed:
// a child whose inference stalled with a handle still open held this run in spawnSync, before its report and the
// removal of its fixture's folder, and a stop it could catch could hold it as long (CodeRabbit #321, round 44). One
// stopped so is a failed check: its result has error (ETIMEDOUT) and the signal SIGKILL
const CHILD_MS = 300000;
function runChild(node, args, env, ms = CHILD_MS) {
  const { spawnSync } = require('child_process');
  return spawnSync(node, args, { encoding: 'utf8', timeout: ms, killSignal: 'SIGKILL',
    env: Object.assign({}, process.env, env) });
}

// The text of a JS or TS file with its comments blanked ("//" to the line's end, "/* */"), quoted text kept as it is:
// a check of the code reads no comment (CodeRabbit #321, round 45)
function codeOf(text) {
  let out = '';
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c === '"' || c === "'" || c === '`') {
      let j = i + 1;
      while (j < text.length && text[j] !== c) j += text[j] === '\\' ? 2 : 1;
      out += text.slice(i, j + 1);
      i = j + 1;
    } else if (text.startsWith('//', i) || text.startsWith('/*', i)) {
      const block = text[i + 1] === '*';
      const end = block ? text.indexOf('*/', i + 2) : text.indexOf('\n', i);
      const stop = end < 0 ? text.length : end + (block ? 2 : 0);
      out += text.slice(i, stop).replace(/[^\n]/g, ' ');
      i = stop;
    } else {
      out += c;
      i += 1;
    }
  }
  return out;
}

// The probability a model's run gave, as the scoring service reads it (G.probabilityOf, gen3/scoring/index.ts): the
// second class's, a number from 0 to 1; an output with no second class, NaN, or one outside [0, 1] is an Error, where
// the service served `p: NaN` as a score (null in JSON), counted as scored (CodeRabbit #321, round 44). Controls: 0, 1
// and a float32 between are read as they are. And the service reads it so. Only from one row of two classes, a number:
// a [2, 1] output of the same values, one with no shape, and a string tensor are Errors, where [2, 1] gave the second
// row's value, and "" read as 0 (CodeRabbit #321, round 45). The service's call is read in its code, comments left out:
// one naming probabilities.data passes, and the call left in a comment alone fails (CodeRabbit #321, round 45). And
// only of floats: an int32 tensor's [0, 1], a Uint8Array's, a plain array's, and one whose type names another element
// are Errors, where the int32 one gave 1, a score; float32 and float64 tensors of 0 and 1 are read (CodeRabbit #321,
// round 48). Its shape is read as it is: dims [true, "2"] and ["1", "2"] are Errors, where Number() read them as
// [1, 2] (CodeRabbit #321, round 49)
function probabilities(failed) {
  const out = (data, dims = [1, 2], type) => ({
    probabilities: type === undefined ? { data, dims } : { data, dims, type } });
  const throws = (x) => {
    try {
      G.probabilityOf(x);
      return false;
    } catch (e) {
      return e instanceof Error && /no probability from 0 to 1/.test(e.message);
    }
  };
  const index = textOf(path.join(B, '..', 'scoring', 'index.ts'));
  // the service's code: the call once, its answer the score served, and no read of the output's data of its own. Read
  // with its spacing left out: a formatter that wraps the call onto a second line, or the answer over several, changes
  // no score, and failed this check (CodeRabbit #321, round 50). Its semicolon may be left out, as the language allows,
  // the call still ended there: what follows starts a statement, never goes on with the call's value (CodeRabbit #321,
  // round 52)
  const serviceReads = (text) => {
    const code = codeOf(text).replace(/\s+/g, '');
    return (code.match(/constp=Gen3Onnx\.probabilityOf\(out\)(?=;|[A-Za-z_$}]|$)/g) || []).length === 1
      && code.split('Gen3Onnx.probabilityOf(').length === 2
      && /\{model:name,eligible:true,p,version:META\.version,?\}/.test(code)
      && code.indexOf('probabilities') < 0;
  };
  const CALL = 'const p = Gen3Onnx.probabilityOf(out);';
  const ANSWER = 'json: { model: name, eligible: true, p, version: META.version } }';
  const WRAPPED = ['json: {', '  model: name,', '  eligible: true,', '  p,', '  version: META.version,', '},', '}']
  // ... the controls on a sample of its own, the call and the answer on a line each, whatever index.ts's spelling: the
  // wrapped call, which serviceReads takes, left nothing for them to replace there, and the check failed a service
  // that served the same score (CodeRabbit #321, round 51)
  const SAMPLE = `async function answer(name, out) {\n  ${CALL}\n  return { status: 200, ${ANSWER};\n}\n`;
  const wrapped = SAMPLE.replace(CALL, 'const p =\n    Gen3Onnx.probabilityOf(\n      out\n    );')
    .replace(ANSWER, WRAPPED.join('\n    '));
  const ok = G.probabilityOf(out(new Float32Array([0.75, 0.25]))) === 0.25
    && G.probabilityOf(out(new Float32Array([1, 0]))) === 0 && G.probabilityOf(out(new Float32Array([0, 1]))) === 1
    && G.probabilityOf(out(new Float32Array([0.9, 0.1]))) === Math.fround(0.1)
    && [out(new Float32Array([1])), out(new Float32Array([0.5, NaN])), out(new Float32Array([-0.5, 1.5])),
      out(new Float32Array([1.5, -0.5])), out(new Float32Array([0.2, 0.3, 0.5])), out(undefined), {}, null, undefined,
      out(new Float32Array([0.2, 0.8]), [2, 1]), out(new Float32Array([0.2, 0.8]), [2]),
      { probabilities: { data: new Float32Array([0.2, 0.8]) } }, out(['1', '']), out(['0.5', '0.5']),
      out(new BigInt64Array([0n, 1n])), out(new Int32Array([0, 1])), out(new Int32Array([0, 1]), [1, 2], 'int32'),
      out(new Uint8Array([0, 1])), out([0, 1]), out([1, 0]), out(new Float32Array([0, 1]), [1, 2], 'int32'),
      out(new Float32Array([0, 1]), [1, 2], 'float16'),
      // ... and a shape whose values are no numbers, read through Number() as [1, 2] (CodeRabbit #321, round 49)
      out(Float32Array.of(0.25, 0.75), [true, '2']), out(Float32Array.of(0.25, 0.75), ['1', '2']),
      out(Float32Array.of(0.25, 0.75), [1, '2'])].every(throws)
    && G.probabilityOf(out(new Float32Array([0.2, 0.8]), new Int32Array([1, 2]))) === Math.fround(0.8)
    && G.probabilityOf(out(new Float32Array([0, 1]), [1, 2], 'float32')) === 1
    && G.probabilityOf(out(new Float64Array([1, 0]), [1, 2], 'float64')) === 0
    && G.probabilityOf(out(new Float64Array([0.4, 0.6]))) === 0.6
    && serviceReads(index) && serviceReads('// probabilities.data[1]\n' + index) && serviceReads(SAMPLE)
    && wrapped.split('\n').length === SAMPLE.split('\n').length + 9 && serviceReads(wrapped)
    // ... the call without its semicolon is read, and one whose value goes on is not
    && serviceReads(SAMPLE.replace(CALL, CALL.slice(0, -1)))
    && !serviceReads(SAMPLE.replace(CALL, 'const p = Gen3Onnx.probabilityOf(out).valueOf();'))
    && !serviceReads(SAMPLE.replace(CALL, 'const p = Gen3Onnx.probabilityOf(out) * 0.5;'))
    && !serviceReads(SAMPLE.replace(CALL, `// ${CALL}\n  const p = out.probabilities.data[1];`))
    && !serviceReads(SAMPLE.replace(CALL, `/* ${CALL} */ const p = 0;`));
  console.log(`a model's output with no probability from 0 to 1 is an error, not a score, here and in the scoring `
    + `service: ${ok}`);
  if (!ok) failed.push('probabilityOf: an output with no probability');
}

// The examples, and the scoring service's, compare the read's session with posthog-js's by Gen3.sameSession, before
// the model runs and after: the tracker keeps a UUIDv7 id in small letters, posthog-js can name it in capitals, and a
// strict comparison skipped the score (CodeRabbit #321, round 44). Each example is run, its own code, its model's run
// pending while posthog-js's session changes: it drops that score, and keeps one whose id posthog-js names in capitals,
// before the run or after; read from the example's text, the check failed one worded `if ( sameSession() )` (CodeRabbit
// #321, round 45). Controls: the session unchanged scores, one changed before the run scores not, and the example
// without its check after the run, or comparing strictly, is caught. The service's code is read as before
const SAME = 'Gen3.sameSession(snap.sid, posthog.get_session_id())';
// The controls of the check after the model ran are made from this example, written here: made from the README's or
// the header's, an example that named its score otherwise than p (const probability = ...) gave no control to make,
// and a sound example failed (CodeRabbit #321, round 50). The examples' own behaviour is checked on their own code
const FIXED = [
  "const model = meta.models['live_safe_t15'];",
  "const session = await ort.InferenceSession.create('site/live_safe_t15.onnx');",
  'const snap = tracker.snapshotAt(15);',
  `const sameSession = () => ${SAME};`,
  'if (snap !== null && snap.eligible && sameSession() && snap.at >= 15.1) {',
  '  const features = Gen3.featuresAt(Gen3.parseSequence(snap.seq), 15, snap.static, null, meta.vocab);',
  '  const x = Gen3Onnx.toModelInput(features, model);',
  "  const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });",
  '  if (sameSession()) {',
  '    const p = Gen3Onnx.probabilityOf(out);',
  '  }',
  '}',
].join('\n');
// Whether the service's example, the comment that opens index.ts, compares the sessions by SAME between two &&: its
// lines read with their own comment marks taken off and their spacing left out, so that a condition wrapped onto the
// next comment line reads the same, and the rest of a line put out of it by a mark of its own read as no part of it.
// Read with every "//" left out, the example with its guard put out so passed (CodeRabbit #321, round 51)
function serviceGuarded(text) {
  const head = [];
  for (const line of text.split('\n')) {
    if (!/^\s*\/\//.test(line)) break;
    head.push(line.replace(/^\s*\/\/ ?/, '').replace(/\/\/.*$/, ''));
  }
  return head.join('\n').replace(/\s+/g, '').indexOf(`&&${SAME.replace(/\s+/g, '')}&&`) >= 0;
}
// ... its controls on a sample of its own, whatever index.ts's spelling: the guard wrapped onto the next line passes,
// put out by a mark of its own it fails, and so does the example with no guard
const SERVICE_SAMPLE = `// POST /score\n//   only when snap !== null && snap.eligible && ${SAME} && snap.at >= 15.1\n`
  + 'import x from "x";\n';
const Gen3 = require(path.join(B, '..', 'gen3_tracker.js'));
const SID = '01937a2b-1c2d-7e3f-8a4b-5c6d7e8f9a0b';
const OTHER_SID = '01937a2b-1c2d-7e3f-8a4b-5c6d7e8f9a0c';
// how many scores the example read (probabilityOf), posthog-js naming `before` until the model runs, then `during`
async function scoresOf(example, during, before = SID) {
  let id = before;
  const read = [];
  const session = { run: async () => {
    id = during;
    return { probabilities: { data: new Float32Array([0.4, 0.6]), dims: [1, 2] } };
  } };
  const named = {
    meta: { models: { live_safe_t15: {} }, vocab: {} },
    ort: { InferenceSession: { create: async () => session }, Tensor: function Tensor() {} },
    Gen3: { sameSession: Gen3.sameSession, featuresAt: () => ({}), parseSequence: () => [] },
    Gen3Onnx: { toModelInput: () => new Float32Array(1), probabilityOf: (out) => { read.push(out); return 0.6; } },
    tracker: { snapshotAt: () => ({ sid: SID, eligible: true, at: 15.2, seq: 'V:0', static: {} }) },
    posthog: { get_session_id: () => id },
  };
  const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
  await new AsyncFunction(...Object.keys(named), example)(...Object.values(named));
  return read.length;
}
async function dropsAnotherSession(example) {
  try {
    return await scoresOf(example, SID) === 1 && await scoresOf(example, OTHER_SID) === 0
      && await scoresOf(example, SID.toUpperCase()) === 1
      && await scoresOf(example, SID.toUpperCase(), SID.toUpperCase()) === 1
      && await scoresOf(example, SID, OTHER_SID) === 0;
  } catch (e) {
    return false;
  }
}
async function sessions(failed) {
  const header = headerExample(textOf(path.join(B, 'gen3_onnx.js')));
  const readme = readmeExample(textOf(path.join(B, 'README.md')));
  const index = textOf(path.join(B, '..', 'scoring', 'index.ts'));
  // the guard after the model ran, found whatever its spacing, and the controls made from it: the check passes it
  // spaced otherwise, and fails it gone. Found only as `if (sameSession()) {`, a README that wrote it
  // `if ( sameSession() ) {` left both controls unchanged, and a sound example failed (CodeRabbit #321, round 46).
  // Made from FIXED (round 50)
  const after = /if\s*\(\s*sameSession\s*\(\s*\)\s*\)\s*\{(\s*const p = )/;
  const controlsHold = async (text) => {
    const unchecked = text.replace(after, 'if (true) {$1');
    const spaced = text.replace(after, 'if (\n    sameSession ( )\n  ) {$1');
    return spaced !== text && await dropsAnotherSession(spaced)
      && unchecked !== text && !await dropsAnotherSession(unchecked);
  };
  // The spacing control is made from an example with its guard written one way, not from the README as it is: a
  // README already worded `if ( sameSession() ) {` gave a control equal to it, and a sound example failed (CodeRabbit
  // #321, round 49). The examples pass worded so, and with their score named otherwise (round 50)
  const reworded = FIXED.replace(after, 'if ( sameSession() ) {$1');
  const strictly = FIXED.replace(SAME, 'snap.sid === posthog.get_session_id()');
  const renamed = (text) => text.replace(/const p = (Gen3Onnx\.probabilityOf\(out\);)/, 'const probability = $1');
  const respaced = (text) => text.replace(/if \(sameSession\(\)\) \{/, 'if ( sameSession() ) {');
  const ok = await dropsAnotherSession(header) && await dropsAnotherSession(readme)
    && await dropsAnotherSession(FIXED) && await controlsHold(FIXED)
    && reworded !== FIXED && await dropsAnotherSession(reworded) && await controlsHold(reworded)
    // the renaming and spacing controls on FIXED, which both change: on the examples as they are, one already worded
    // so gave an unchanged control, and a sound example failed (CodeRabbit #321, round 51)
    && renamed(FIXED) !== FIXED && respaced(FIXED) !== FIXED
    && await dropsAnotherSession(renamed(FIXED)) && await dropsAnotherSession(respaced(renamed(FIXED)))
    && strictly !== FIXED && !await dropsAnotherSession(strictly)
    && serviceGuarded(index) && !/snap\.sid\s*===/.test(index) && serviceGuarded(SERVICE_SAMPLE)
    && serviceGuarded(SERVICE_SAMPLE.replace(`&& ${SAME} &&`, `&&\n//     ${SAME} &&`))
    && !serviceGuarded(SERVICE_SAMPLE.replace(`&& ${SAME} &&`, `&& // ${SAME} &&\n//`))
    && !serviceGuarded(SERVICE_SAMPLE.replace(`&& ${SAME} &&`, '&&'));
  console.log(`the usage examples drop a score whose session changed while the model ran, and compare sessions by `
    + `Gen3.sameSession, as the scoring service does: ${ok}`);
  if (!ok) failed.push('usage examples: a session compared strictly, or a score of another session kept');
}

// This runner on a fixture that holds no rows: it reports each model without rows and every other check, and ends with
// 1; before, it stopped on a ReferenceError before its report (CodeRabbit #321). The run is this very file, in its own
// place, given the empty fixture by its path (GEN3_ONNX_JS_FIXTURE): a copy of the bundle in a folder of its own looked
// for onnxruntime-web from there, and with the package installed in the checkout's node_modules it stopped on that
// require before its report (CodeRabbit #321).
function emptyFixture(failed, node = process.execPath, quiet = false) {
  const { spawnSync } = require('child_process');
  const os = require('os');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-onnx-js-'));
  try {
    const empty = path.join(dir, 'fixture.json');
    fs.writeFileSync(empty, '{}');
    const run = runChild(node, [__filename], { GEN3_ONNX_JS_FIXTURE: empty });
    // a child that could not start (a process limit, say) has no output to read: its launch error is the failure,
    // where reading stdout first raised a TypeError in its place (CodeRabbit #321)
    if (run.error) {
      if (!quiet) console.log('this runner on a fixture with no rows reports every model and runs every other check: false');
      failed.push(`a fixture with no rows: the child did not start (${run.error.message})`);
      return;
    }
    const lines = run.stdout.split('\n');
    // ... and its other checks ran and passed: the encoder's probes and the usage examples each printed, true, and no
    // failure but the rows; a run that skipped the probes for a fixture without rows passed before (CodeRabbit #321).
    // The examples' session check among them, which reads no row: one skipped for a fixture without rows passed both
    // runs (CodeRabbit #321, round 49)
    const passed = (start) => lines.some((l) => l.startsWith(start) && /: true$/.test(l.trim()) && !/: false\b/.test(l));
    const ok = run.status === 1 && !/ReferenceError/.test(run.stdout + run.stderr)
      && EXPECTED.every((n) => lines.indexOf(`FAILED: ${n}: no fixture rows`) >= 0)
      && lines.filter((l) => l.startsWith('FAILED: ')).length === EXPECTED.length
      && ['a number the float32 input cannot hold', 'a blank or unreadable number is missing',
        'one grammar for a number written as a string', 'the usage examples of gen3_onnx.js and the README parse',
        'the usage examples drop a score whose session changed while the model ran'].every(passed);
    console.log(`this runner on a fixture with no rows reports every model and runs every other check: ${ok}`);
    if (!ok) failed.push(`a fixture with no rows: exit ${run.status}, ${(run.stderr || '').trim().slice(-200)}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ... and a run whose work never ends exits 1: a promise of onnxruntime-web that never settles, with nothing else left
// for Node to wait on, ended the run before its report, and it exited 0 (CodeRabbit #321, round 42). The child is this
// file with onnxruntime-web replaced, before it loads, by one whose sessions are never made: it prints no result and
// no failure, and exits 1. Its stand-in says on stderr that a session was asked for, so the run is seen to reach the
// models: a child that stopped on its preload or a require before them also exits 1 with nothing printed, and passed
// (CodeRabbit #321, round 49)
function neverSettles(failed) {
  const os = require('os');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-onnx-js-'));
  try {
    const stub = path.join(dir, 'never.js');
    fs.writeFileSync(stub, ["'use strict';", "const Module = require('module');", 'const load = Module._load;',
      'Module._load = function (request, ...rest) {',
      "  if (request !== 'onnxruntime-web') return load.call(this, request, ...rest);",
      '  return { env: { wasm: {} }, Tensor: function Tensor() {},',
      "    InferenceSession: { create: () => { process.stderr.write('stand-in: a session asked for\\n');",
      '      return new Promise(() => {}); } } };',
      '};', ''].join('\n'));
    // killed past its deadline (runChild): a child that outlived spawnSync's SIGTERM held this run in it, before its
    // report and the folder's removal (CodeRabbit #321, round 45)
    const run = runChild(process.execPath, ['-r', stub, __filename],
      { GEN3_ONNX_JS_FIXTURE: path.join(B, 'tests', 'fixture.json') }, 60000);
    const ok = !run.error && run.status === 1 && !/FAILED|worst /.test(run.stdout || '')
      && /^stand-in: a session asked for$/m.test(run.stderr || '');
    console.log(`a run whose work never ends exits 1, not 0: ${ok}`);
    if (!ok) failed.push(`a run whose work never ends: exit ${run.status}${run.error ? `, ${run.error.message}` : ''}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ... and a fixture whose LightGBM probability is text is reported, its row not compared: the bundle's own first row of
// each model, live_safe_t15's probability written as the text of its number; the other nine compare as before, and
// that report is the run's one failure (CodeRabbit #321). So too with that row's features none (null), which cannot be
// encoded: the row is never encoded, where encoding it first stopped the runner before the report (CodeRabbit #321).
// The other nine are seen to compare: each prints its row compared (`compared   1`) and live_safe_t15 none, where a
// child that stopped at the bad reference wrote the same failure line and passed (CodeRabbit #321)
const comparedRows = (lines, name) => {   // the count a model's line printed, or null with no such line, or two
  const mine = lines.map((l) => l.match(/^(\S+)\s+rows\s+\d+\s+compared\s+(\d+)\s/)).filter((m) => m && m[1] === name);
  return mine.length === 1 ? Number(mine[0][2]) : null;
};
function textReference(failed) {
  const { spawnSync } = require('child_process');
  const os = require('os');
  const firsts = {};
  EXPECTED.filter((n) => (cases[n] || []).length).forEach((n) => { firsts[n] = cases[n].slice(0, 1); });
  if (!firsts.live_safe_t15) {
    failed.push('a probability as text: the fixture has no live_safe_t15 row to write');
    return;
  }
  const row = firsts.live_safe_t15[0];
  // ... and one a millionth above 1, which came within the tolerance of a model's 1 (CodeRabbit #321, round 48)
  for (const [what, features, reference] of [['is text', row.features, String(row.p_lightgbm)],
    ['is text, its features none,', null, String(row.p_lightgbm)], ['is 1.000001', row.features, 1.000001]]) {
    firsts.live_safe_t15 = [Object.assign({}, row, { p_lightgbm: reference, features })];
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gen3-onnx-js-'));
    try {
      const file = path.join(dir, 'fixture.json');
      fs.writeFileSync(file, JSON.stringify(firsts));
      const run = runChild(process.execPath, [__filename], { GEN3_ONNX_JS_FIXTURE: file });
      const lines = (run.stdout || '').split('\n');
      const fails = lines.filter((l) => l.startsWith('FAILED: '));
      const others = EXPECTED.filter((n) => n !== 'live_safe_t15');
      const notCompared = others.filter((n) => comparedRows(lines, n) !== 1);
      const ok = !run.error && run.status === 1 && fails.length === 1
        && fails[0] === 'FAILED: live_safe_t15: 1 fixture rows hold no LightGBM probability from 0 to 1'
        && notCompared.length === 0 && comparedRows(lines, 'live_safe_t15') === 0;
      console.log(`a fixture whose LightGBM probability ${what} is reported, its row not compared, `
        + `the other nine compared: ${ok}`);
      if (!ok) {
        failed.push(`a probability that ${what} exit ${run.status}, `
          + `${run.error ? run.error.message : fails.join('; ')}; not compared: ${notCompared}`);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
}

// exit 1 until main() ends its report: a promise that never settles (a session never made, say) ends the run with
// nothing left for Node to wait on, before main() sets the code, and the run exited 0 (CodeRabbit #321, round 42)
process.exitCode = 1;
main().catch((e) => {
  console.log('FAILED: the runner stopped:', e && e.message);
  process.exitCode = 1;
});
