// 真实蓝奏账号的“软件触发”批量上传验收。
// 只创建一个 _pulses_ui_test_ 临时目录，结束后只删除这个目录；不碰任何已有文件。
// 账号密码从仓库外 mode-600 文件读取，绝不打印/写入报告。
import { chromium } from 'playwright'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { spawn, spawnSync } from 'node:child_process'
import { once } from 'node:events'
import readline from 'node:readline'

const web = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(web, '../../..')
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'pulses-real-build-'))
const secret = JSON.parse(fs.readFileSync('/home/admin/111/.secrets/lanzou.json', 'utf8'))
const folderName = '_pulses_ui_test_' + new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
const cloudPath = `/PulsesSwap/${folderName}`
const report = { synthetic: false, cloudPath, steps: [] }
let server, browser, page, bridgeUrl
const errors = []
const waitFor = async (fn, label, timeout = 180_000) => {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    const value = await fn()
    if (value) return value
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw new Error(`Timed out: ${label}`)
}

try {
  const build = spawnSync(process.execPath, ['node_modules/vite/bin/vite.js', 'build', '--outDir', temporary], { cwd: web, encoding: 'utf8' })
  assert.equal(build.status, 0, build.stderr || build.stdout)
  server = spawn(path.join(root, '.venv/bin/python'), ['tests/ui_bridge_server.py', '--dist', temporary, '--real-account'], { cwd: root, stdio: ['ignore', 'pipe', 'pipe'] })
  let serverErrors = ''
  server.stderr.on('data', (chunk) => { serverErrors += chunk.toString() })
  const lines = readline.createInterface({ input: server.stdout })
  const url = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`bridge timeout ${serverErrors}`)), 20_000)
    lines.on('line', (line) => {
      try { const data = JSON.parse(line); if (data.url) { clearTimeout(timer); resolve(data.url) } } catch {}
    })
    server.once('exit', (code) => { clearTimeout(timer); reject(new Error(`bridge exited ${code}: ${serverErrors}`)) })
  })
  bridgeUrl = url
  const remote = async () => (await fetch(`${url}/__test/remote`)).json()
  const waitJob = async (method) => {
    const call = await waitFor(async () => {
      const calls = (await remote()).calls.filter((item) => item.method === method)
      return calls.length ? calls[calls.length - 1] : null
    }, `${method} submit`)
    const event = await waitFor(async () => (await remote()).events.find((item) => item.jobId === call.jobId), `${method} terminal`)
    assert.equal(event.type, 'job.done', JSON.stringify(event))
    await page.locator('.job-bar').waitFor({ state: 'detached', timeout: 180_000 })
    return event
  }
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || '/home/admin/.cache/ms-playwright/chromium-1194/chrome-linux/chrome', args: ['--no-sandbox'] })
  page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
  page.on('pageerror', (error) => errors.push(error.message))
  await page.goto(url)
  await page.getByRole('heading', { name: '枪包预设', exact: true }).waitFor()
  await page.locator('.next-step').getByRole('button').click()
  await waitFor(async () => (await remote()).tacz !== undefined, 'pack open')
  await page.locator('.nav-item').nth(1).click()
  await page.getByRole('button', { name: '登录蓝奏', exact: true }).click()
  await page.getByLabel('蓝奏账号', { exact: true }).fill(secret.account)
  await page.getByLabel('密码', { exact: true }).fill(secret.password)
  await page.locator('.modal-card button.primary').click()
  await page.locator('.modal-card').waitFor({ state: 'detached', timeout: 60_000 })
  report.steps.push({ operation: 'real login', ok: true })
  await page.locator('.sidebar').hover()
  await page.locator('.role-switch').click()
  await page.locator('.app.role-developer').waitFor()
  await page.locator('.cover').waitFor({ state: 'detached', timeout: 10_000 })
  await page.locator('.nav-item').nth(0).click()
  await page.getByRole('button', { name: '新建', exact: true }).click()
  await page.locator('.modal-card input').fill('真实批量测试')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.detail-card h2', { hasText: '真实批量测试' }).waitFor()
  await fetch(`${url}/__test/seed-preset`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: '真实批量测试', files: ['alpha.zip', 'beta.zip', 'gamma.zip'] }),
  })
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await page.locator('.gunpack-row', { hasText: 'gamma.zip' }).waitFor()
  // 一次软件操作：首次上传 3 个文件（真实网络，单会话批量）
  const started = Date.now()
  await page.locator('.hero-secondary', { hasText: '上传到云端' }).click({ position: { x: 8, y: 8 } })
  await page.getByLabel('云端文件夹', { exact: false }).fill(cloudPath)
  await page.getByLabel('版本号', { exact: true }).fill('v1.0.0')
  await page.getByLabel('更新说明（可选）', { exact: true }).fill('真实批量上传验收')
  await page.locator('.modal-card button.primary').click()
  await waitJob('online.publish.new')
  const elapsed = Date.now() - started
  const after = await remote()
  assert.equal(after.binding.url !== undefined && after.binding.url !== '', true, '上传后应绑定分享链接')
  report.steps.push({ operation: 'real batch publish', files: 3, elapsed_ms: elapsed, bound: true })
  report.ok = true
  console.log(JSON.stringify({ ok: true, cloudPath, elapsed_ms: elapsed, steps: report.steps }, null, 2))
} catch (error) {
  report.ok = false
  report.error = error.stack
  if (page) {
    await page.screenshot({ path: path.join(root, 'docs/web-ui/verification/real-batch-FAILURE.png'), fullPage: true }).catch(() => {})
    console.error((await page.locator('body').innerText().catch(() => '')).slice(0, 4000))
  }
  console.error(error)
  process.exitCode = 1
} finally {
  // 只清理自己创建的临时目录
  try {
    if (server && server.exitCode === null) {
      const response = await fetch(`${bridgeUrl}/__test/real-cleanup`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: cloudPath }),
      })
      report.cleanup = await response.json()
    }
  } catch (error) {
    report.cleanup = { ok: false, error: String(error).slice(0, 200) }
  }
  report.pageErrors = errors
  fs.mkdirSync(path.join(root, 'docs/web-ui/verification'), { recursive: true })
  fs.writeFileSync(path.join(root, 'docs/web-ui/verification/real-batch-report.json'), JSON.stringify(report, null, 2))
  await browser?.close()
  if (server && server.exitCode === null) {
    const exited = once(server, 'exit')
    server.kill('SIGTERM')
    const timer = setTimeout(() => server.kill('SIGKILL'), 5000)
    await exited
    clearTimeout(timer)
  }
  fs.rmSync(temporary, { recursive: true, force: true })
}
