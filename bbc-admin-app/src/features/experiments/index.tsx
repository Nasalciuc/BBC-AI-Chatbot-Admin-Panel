import { useQuery } from '@tanstack/react-query'
import { listExperiments, type Experiment } from '@/lib/api'
import { HeaderActions } from '@/components/header-actions'
import { PageHeader } from '@/components/layout/page-header'
import {
  comparisonSentence,
  metricLabel,
  pct,
  planLine,
  pValue,
  sortExperiments,
  stateView,
  unitLabel,
} from './view'

const TONE: Record<ReturnType<typeof stateView>['tone'], string> = {
  neutral: 'border-border text-muted-foreground',
  good: 'border-emerald-300 text-emerald-700 dark:border-emerald-700 dark:text-emerald-300',
  bad: 'border-red-300 text-red-700 dark:border-red-700 dark:text-red-300',
  warn: 'border-amber-300 text-amber-700 dark:border-amber-700 dark:text-amber-300',
}

function StateChip({ e }: { e: Experiment }) {
  const v = stateView(e.state)
  return <span className={`rounded-full border px-2 py-0.5 text-xs font-medium ${TONE[v.tone]}`}>{v.label}</span>
}

function TestCard({ e }: { e: Experiment }) {
  const plan = planLine(e)
  return (
    <section className="flex flex-col gap-3 rounded-lg border border-border p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-base font-semibold">{e.question}</h2>
        <StateChip e={e} />
      </div>
      <p className="text-xs text-muted-foreground">
        {e.key} · split {e.split ?? '—'} by {unitLabel(e.unit, 1)} · success: {metricLabel(e.metric)}
        {e.outcome_days ? ` within ${e.outcome_days} day${e.outcome_days === 1 ? '' : 's'}` : ''}
      </p>

      {e.state === 'table_missing' ? (
        <p className="text-sm text-muted-foreground">Exposures are not recorded yet: migration 059 is not applied.</p>
      ) : e.state === 'read_failed' ? (
        <p className="text-sm text-muted-foreground">The counts could not be read this time. Reload in a minute.</p>
      ) : (
        <>
          {e.state === 'split_broken' && e.srm ? (
            <p className="text-sm text-red-700 dark:text-red-300">
              The arms did not get the shares promised ({pValue(e.srm.p_value)}). Every rate below is unreliable until
              the cause is found: a variant that fails to load, a bot, a filter on one side.
            </p>
          ) : null}
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full text-sm">
              <thead className="text-muted-foreground">
                <tr className="text-left">
                  <th className="px-3 py-2 font-medium">Arm</th>
                  <th className="px-3 py-2 text-right font-medium">Exposed</th>
                  <th className="px-3 py-2 text-right font-medium">Window closed</th>
                  <th className="px-3 py-2 text-right font-medium">Counted</th>
                  <th className="px-3 py-2 text-right font-medium">Succeeded</th>
                  <th className="px-3 py-2 text-right font-medium">Rate</th>
                </tr>
              </thead>
              <tbody>
                {(e.arms_counts ?? []).map((a, i) => (
                  <tr key={a.arm} className="border-t border-border even:bg-muted/30">
                    <td className="px-3 py-2">
                      {a.arm}
                      {i === 0 ? <span className="ms-1 text-xs text-muted-foreground">(control)</span> : null}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">{a.units}</td>
                    <td className="px-3 py-2 text-right tabular-nums">{a.mature}</td>
                    <td className="px-3 py-2 text-right tabular-nums">{a.analysed}</td>
                    <td className="px-3 py-2 text-right tabular-nums">{a.converted}</td>
                    <td className="px-3 py-2 text-right tabular-nums">{pct(a.rate)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {e.decided_at ? (
            <p className="text-xs text-muted-foreground">
              Decided {new Date(e.decided_at).toLocaleDateString()}: the verdict is kept as it was then.
            </p>
          ) : null}
          {e.needed_per_arm ? (
            <p className="text-xs text-muted-foreground">
              Counted: the first {e.needed_per_arm} {unitLabel(e.unit)} of each arm whose window has closed. Those
              exposed later are shown but never change the verdict.
            </p>
          ) : null}
          {(e.comparisons ?? []).map((c) => (
            <p key={c.arm} className="text-sm">
              <span className="font-medium">{c.arm} vs {e.arms[0]}:</span> {comparisonSentence(e, c)}
            </p>
          ))}
        </>
      )}
      {plan ? <p className="text-xs text-muted-foreground">Plan: {plan} Source: {e.plan_source}.</p> : null}
    </section>
  )
}

export function Experiments() {
  const q = useQuery({ queryKey: ['experiments'], queryFn: listExperiments, refetchInterval: 5 * 60_000 })
  const all = sortExperiments(q.data ?? [])
  const running = all.filter((e) => e.state !== 'not_running')
  const idle = all.filter((e) => e.state === 'not_running')

  return (
    <main id='content' className='flex flex-col gap-[18px] px-4 pt-6 pb-9 md:px-7 md:pt-7'>
      <PageHeader
        title='Experiments'
        subtitle='Every A/B test, read one way: each arm counts every visitor or chat it reached, the split is checked first, and a verdict comes only once each side holds the planned number. Until then the gap you see can be noise.'
        actions={<HeaderActions className='ms-0' />}
      />
      {q.isLoading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : q.isError ? (
        <p className="text-sm text-muted-foreground">
          Couldn’t load the experiments: {q.error instanceof Error ? q.error.message : 'unknown error'}.
        </p>
      ) : (
        <>
          {running.length === 0 ? (
            <p className="text-sm text-muted-foreground">No test is running now.</p>
          ) : (
            running.map((e) => <TestCard key={e.key} e={e} />)
          )}
          {idle.length > 0 ? (
            <section className="flex flex-col gap-2">
              <h2 className="text-sm font-semibold text-muted-foreground">Not running (one arm at 0% or 100%)</h2>
              <ul className="text-sm text-muted-foreground">
                {idle.map((e) => (
                  <li key={e.key}>
                    {e.question} <span className="text-xs">({e.key}{planLine(e) ? ` · ${planLine(e)}` : ''})</span>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}
        </>
      )}
    </main>
  )
}
