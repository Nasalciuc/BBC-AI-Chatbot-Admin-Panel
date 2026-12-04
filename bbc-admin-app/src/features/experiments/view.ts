import type { Experiment, ExperimentComparison, ExperimentState } from '../../lib/api.ts'

/** How a test's state reads on the page: one word on the chip, one plain sentence under it. */
export function stateView(state: ExperimentState): { label: string; tone: 'neutral' | 'good' | 'bad' | 'warn' } {
  switch (state) {
    case 'collecting': return { label: 'Collecting', tone: 'neutral' }
    case 'better': return { label: 'Better', tone: 'good' }
    case 'worse': return { label: 'Worse', tone: 'bad' }
    case 'no_difference': return { label: 'No difference', tone: 'neutral' }
    case 'split_broken': return { label: 'Split broken', tone: 'bad' }
    case 'unplanned': return { label: 'No plan', tone: 'warn' }
    case 'table_missing': return { label: 'Not set up', tone: 'warn' }
    case 'read_failed': return { label: 'Not read', tone: 'warn' }
    default: return { label: 'Not running', tone: 'neutral' }
  }
}

export function pct(x: number | null | undefined, digits = 1): string {
  return x == null ? '—' : `${(x * 100).toFixed(digits)}%`
}

/** A gap between two rates, in percentage points, signed. */
export function points(x: number | null | undefined): string {
  if (x == null) return '—'
  const v = x * 100
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(1)} pts`
}

export function pValue(p: number | null | undefined): string {
  if (p == null) return '—'
  return p < 0.001 ? 'p < 0.001' : `p = ${p.toFixed(3)}`
}

export function metricLabel(m: Experiment['metric']): string {
  switch (m) {
    case 'contact': return 'left a phone or an e-mail'
    case 'detail_before_agent': return 'left a new detail before an agent wrote'
    case 'in_crm': return 'reached the CRM'
    default: return '—'
  }
}

export function unitLabel(u: Experiment['unit'], n = 2): string {
  return u === 'conversation' ? (n === 1 ? 'chat' : 'chats') : (n === 1 ? 'visitor' : 'visitors')
}

/** The interval's level, from the alpha the row is judged at: 95% for two arms, 97.5% when two treatments share it. */
export function intervalLevel(alpha: number | null | undefined): string {
  const a = alpha == null || !(alpha > 0 && alpha < 1) ? 0.05 : alpha
  return `${(100 * (1 - a)).toFixed(1).replace(/\.0$/, '')}%`
}

/** The sentence under a comparison: what may be said now, and nothing more. */
export function comparisonSentence(e: Experiment, c: ExperimentComparison): string {
  const units = unitLabel(e.unit)
  const gap = `${points(c.diff)} (${intervalLevel(c.alpha)} interval ${points(c.ci_low)} to ${points(c.ci_high)}, ${pValue(c.p_value)})`
  switch (c.state) {
    case 'collecting': {
      const need = c.needed_per_arm ?? 0
      const have = Math.round((c.progress ?? 0) * need)
      return `No conclusion yet: ${have} of the ${need} ${units} each side needs. Today's gap, ${gap}, can still be noise.`
    }
    case 'better': return `“${c.arm}” is better: ${gap}.`
    case 'worse': return `“${c.arm}” is worse: ${gap}.`
    case 'no_difference':
      // Not beyond chance is not "no gap": only an interval that stays inside ± the planned gap rules one out.
      return rulesOutPlannedGap(e, c)
        ? `No gap as large as the ${points(e.min_effect).replace('+', '')} planned: ${gap}.`
        : `No difference beyond chance, but a gap as large as the ${points(e.min_effect).replace('+', '')} planned is not ruled out: ${gap}.`
    case 'unplanned':
      return `Counts only: this test has no measured base rate, so no size to wait for and no verdict. Today: ${gap}.`
    default: return gap
  }
}

/** The interval excludes a gap as large as the planned one, in either direction. */
export function rulesOutPlannedGap(e: Experiment, c: ExperimentComparison): boolean {
  if (e.min_effect == null || c.ci_low == null || c.ci_high == null) return false
  const m = Math.abs(e.min_effect)
  return c.ci_low > -m && c.ci_high < m
}

/** The plan in one line: the base, the smallest gain worth finding, and the size it takes. */
export function planLine(e: Experiment): string | null {
  if (e.base_rate == null || e.min_effect == null || e.needed_per_arm == null) return null
  return `Base ${pct(e.base_rate)}, smallest gain worth finding ${points(e.min_effect)}: ${e.needed_per_arm} ${unitLabel(e.unit)} a side.`
}

/** The page's order: what needs a look first. */
export function sortExperiments(list: Experiment[]): Experiment[] {
  const rank: Record<ExperimentState, number> = {
    split_broken: 0, read_failed: 1, table_missing: 2, better: 3, worse: 3, no_difference: 4, collecting: 5,
    unplanned: 6, not_running: 9,
  }
  return [...list].sort((a, b) => (rank[a.state] ?? 8) - (rank[b.state] ?? 8) || a.key.localeCompare(b.key))
}
