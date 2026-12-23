#!/bin/bash
set -euo pipefail

WORKFLOW="${LOCAL_ANALYSIS_WORKFLOW:-/Users/linhancheng/.claude/workflows/local-analysis.js}"

node --input-type=module - "$WORKFLOW" <<'NODE'
import fs from 'node:fs'

const source = fs.readFileSync(process.argv[2], 'utf8')
const coerceStart = source.indexOf('function coerceArgs(value) {')
const coerceEnd = source.indexOf('\n}\n\nconst WORKFLOW_ARGS', coerceStart)
if (coerceStart < 0 || coerceEnd < 0) throw new Error('coerceArgs not found')
const coerceArgs = Function(`${source.slice(coerceStart, coerceEnd + 2)}; return coerceArgs`)()
const defaultArgs = coerceArgs({ date: '2026-09-08', weekday: 2 })
if (defaultArgs.external_recap !== false) throw new Error('external_recap default must be false')
const externalArgs = coerceArgs({ date: '2026-09-08', weekday: 2, external_recap: true })
if (externalArgs.external_recap !== true) throw new Error('external_recap true not preserved')
let rejected = false
try { coerceArgs({ date: '2026-09-08', weekday: 2, external_recap: 'yes' }) } catch { rejected = true }
if (!rejected) throw new Error('external_recap non-boolean accepted')

const selectStart = source.indexOf('const isCalendarDue = ')
const selectEnd = source.indexOf('\nconst routineDue = ', selectStart)
if (selectStart < 0 || selectEnd < 0) throw new Error('due selection functions not found')
const selectRoutineDue = Function(`${source.slice(selectStart, selectEnd)}; return selectRoutineDue`)()
const channels = [
  { key: 'memory', freq: 'daily' },
  { key: 'recap', freq: 'daily' },
  { key: 'weekly', freq: 'weekly-tue' },
]
const internal = selectRoutineDue(channels, 2, false).map(c => c.key)
const external = selectRoutineDue(channels, 2, true).map(c => c.key)
if (JSON.stringify(internal) !== JSON.stringify(['memory', 'recap', 'weekly'])) throw new Error(`internal due mismatch: ${internal}`)
if (JSON.stringify(external) !== JSON.stringify(['memory', 'weekly'])) throw new Error(`external due mismatch: ${external}`)

const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor
const scan = new AsyncFunction('args', 'phase', 'log', 'parallel', 'agent', source.replace('export const meta =', 'const meta ='))
for (const external_recap of [false, true]) {
  const calls = []
  const result = await scan({ ...defaultArgs, external_recap, only_channels: ['memory', 'recap', 'bumblebee', 'evidence-level'] },
    () => {}, () => {}, jobs => Promise.all(jobs.map(job => job())), async (_, { label }) => {
      calls.push(label)
      return null
    })
  const internalKeys = external_recap ? ['memory'] : ['memory', 'recap']
  if (JSON.stringify(calls) !== JSON.stringify(['evidence-level-due', ...internalKeys])) throw new Error(`unexpected agents: ${calls}`)
  if (JSON.stringify(result.attempted) !== JSON.stringify([...internalKeys, 'bumblebee', 'evidence-level'])) throw new Error('attempted mismatch')
  if (JSON.stringify(result.failed) !== JSON.stringify(['evidence-level', ...internalKeys])) throw new Error('failed mismatch')
  if (JSON.stringify(result.external_channels.map(c => c.key)) !== JSON.stringify(external_recap ? ['recap'] : [])) throw new Error('wrong recap ownership')
  if (external_recap && !result.external_channels[0].report_path.endsWith('/2026-09-08-recap.md')) throw new Error('wrong recap path')
  if (JSON.stringify(result.pending_shell.map(c => c.key)) !== '["bumblebee"]') throw new Error('missing shell handoff')
}
NODE

printf 'local-analysis external recap contract: PASS\n'
