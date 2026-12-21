// Evaluate the generated capture-only script without giving it an agent recipient.
import { readFileSync } from 'node:fs'

const [scriptPath] = process.argv.slice(2)
if (!scriptPath) {
  console.error(JSON.stringify({ error: 'usage: retro-capture-prompts.mjs <workflow-script.js>' }))
  process.exit(2)
}
const source = readFileSync(scriptPath, 'utf8').replace(/^export const meta/m, 'const meta')
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor
const result = await new AsyncFunction('args', source)({ confirmed: true }).catch(() => null)
if (result?.ok !== true || !result.prompts) {
  console.error(JSON.stringify({ error: 'approved background prompt capture required' }))
  process.exit(1)
}
console.log(JSON.stringify(result.prompts))
