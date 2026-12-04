// What the Experiments page says — pinned on features/experiments/view.ts.
// Runs with: node --experimental-strip-types --test tests/experiments-view.test.ts

import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { Experiment, ExperimentComparison } from '../src/lib/api.ts'
import { comparisonSentence, intervalLevel, planLine, points, pValue, sortExperiments, stateView } from '../src/features/experiments/view.ts'

const base: Experiment = {
  key: 'ads_recovery', question: 'Does the offer bring more contacts?', unit: 'visitor', arms: ['off', 'on'],
  metric: 'contact', base_rate: 0.146, min_effect: 0.1, plan_source: 'measured', needed_per_arm: 247,
  outcome_days: 7, shares: [0.5, 0.5], split: '50/50', state: 'collecting',
}
const cmp = (over: Partial<ExperimentComparison>): ExperimentComparison => ({
  arm: 'on', state: 'collecting', alpha: 0.05, needed_per_arm: 247, progress: 0.2, diff: 0.3,
  ci_low: 0.1, ci_high: 0.45, p_value: 0.004, method: 'z', ...over,
})

test('before the planned size the page says no conclusion, even with a small p', () => {
  const s = comparisonSentence(base, cmp({}))
  assert.match(s, /^No conclusion yet: 49 of the 247 visitors/)
  assert.match(s, /can still be noise/)
  assert.doesNotMatch(s, /better|worse/)
})

test('a verdict names the arm and the interval', () => {
  assert.equal(comparisonSentence(base, cmp({ state: 'better', progress: 1 })),
    '“on” is better: +30.0 pts (95% interval +10.0 pts to +45.0 pts, p = 0.004).')
  assert.match(comparisonSentence(base, cmp({ state: 'worse', diff: -0.1, ci_low: -0.2, ci_high: -0.01 })), /is worse: −10\.0 pts/)
})

test('the interval is named at the level its row is judged at: 97.5% when two treatments share alpha', () => {
  const three: Experiment = { ...base, key: 'form_left', arms: ['off', 'a', 'b'], shares: [34, 33, 33], split: '34/33/33' }
  assert.equal(comparisonSentence(three, cmp({ arm: 'a', state: 'better', progress: 1, alpha: 0.025 })),
    '“a” is better: +30.0 pts (97.5% interval +10.0 pts to +45.0 pts, p = 0.004).')
  assert.match(comparisonSentence(base, cmp({ state: 'better', progress: 1, alpha: 0.05 })), /\(95% interval/)
  assert.equal(intervalLevel(0.0167), '98.3%')
  assert.equal(intervalLevel(null), '95%')
  assert.equal(intervalLevel(0), '95%')
})

test('no difference rules out the planned gap only when the interval does; an unplanned test gives no verdict', () => {
  // 36 vs 50 of 247: not beyond chance, yet the interval still reaches +10 pts.
  const wide = cmp({ state: 'no_difference', diff: 0.057, ci_low: -0.01, ci_high: 0.12, p_value: 0.09 })
  assert.match(comparisonSentence(base, wide), /^No difference beyond chance, but a gap as large as the 10\.0 pts planned is not ruled out/)
  const narrow = cmp({ state: 'no_difference', diff: 0.01, ci_low: -0.05, ci_high: 0.07, p_value: 0.7 })
  assert.match(comparisonSentence(base, narrow), /^No gap as large as the 10\.0 pts planned/)
  const u = comparisonSentence({ ...base, base_rate: null, needed_per_arm: null }, cmp({ state: 'unplanned' }))
  assert.match(u, /^Counts only: .* no verdict/)
})

test('numbers: signed points, tiny p, plan line only with a plan', () => {
  assert.equal(points(0), '0.0 pts')
  assert.equal(points(null), '—')
  assert.equal(pValue(0.0000004), 'p < 0.001')
  assert.equal(planLine(base), 'Base 14.6%, smallest gain worth finding +10.0 pts: 247 visitors a side.')
  assert.equal(planLine({ ...base, base_rate: null }), null)
})

test('a broken split comes first, idle tests last; every state has a label', () => {
  const list = [
    { ...base, key: 'z', state: 'not_running' as const },
    { ...base, key: 'b', state: 'collecting' as const },
    { ...base, key: 'a', state: 'split_broken' as const },
  ]
  assert.deepEqual(sortExperiments(list).map((e) => e.key), ['a', 'b', 'z'])
  for (const s of ['not_running', 'collecting', 'split_broken', 'better', 'worse', 'no_difference', 'unplanned',
    'table_missing', 'read_failed'] as const) assert.ok(stateView(s).label)
  assert.equal(stateView('split_broken').tone, 'bad')
})
