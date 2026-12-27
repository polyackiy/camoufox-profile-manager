// From web/: node tests/build-reviewed-action-demo.mjs /tmp/reviewed-action.html
import { readFile, writeFile } from 'node:fs/promises'
import { build } from 'esbuild'
import postcss from 'postcss'
import tailwind from '@tailwindcss/postcss'

const from = 'src/app/globals.css'
const { css } = await postcss([tailwind()]).process(await readFile(from, 'utf8'), { from })
const { outputFiles } = await build({
  entryPoints: ['tests/reviewed-action-demo.tsx'], bundle: true, minify: true,
  write: false, define: { 'process.env.NODE_ENV': '"production"' },
})
await writeFile(process.argv[2], `<!doctype html><html lang="en"><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Action review · offline fixture</title><style>${css}</style>
<div id="root"></div><script>${outputFiles[0].text}</script></html>`, { flag: 'wx' })
