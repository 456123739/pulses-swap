// 上传前 Minecraft 提醒 + 重复点击锁：全部通过界面触发。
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
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'pulses-guard-build-'))
const report = { synthetic: true, steps: [] }
let server, browser, page
const errors = []
const waitFor = async (fn, label, timeout = 60_000) => {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    const value = await fn()
    if (value) return value
    await new Promise((resolve) => setTimeout(resolve, 80))
  }
  throw new Error(`Timed out: ${label}`)
}

try {
  const build = spawnSync(process.execPath, ['node_modules/vite/bin/vite.js', 'build', '--outDir', temporary], { cwd: web, encoding: 'utf8' })
  assert.equal(build.status, 0, build.stderr || build.stdout)
  server = spawn(path.join(root, '.venv/bin/python'), ['tests/ui_bridge_server.py', '--dist', temporary], { cwd: root, stdio: ['ignore', 'pipe', 'pipe'] })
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
  const remote = async () => (await fetch(`${url}/__test/remote`)).json()
  const waitJob = async (method) => {
    const call = await waitFor(async () => {
      const calls = (await remote()).calls.filter((item) => item.method === method)
      return calls.length ? calls[calls.length - 1] : null
    }, `${method} submit`)
    const event = await waitFor(async () => (await remote()).events.find((item) => item.jobId === call.jobId), `${method} terminal`)
    assert.equal(event.type, 'job.done', JSON.stringify(event))
    await page.locator('.job-bar').waitFor({ state: 'detached', timeout: 120_000 })
    return event
  }
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || '/home/admin/.cache/ms-playwright/chromium-1194/chrome-linux/chrome', args: ['--no-sandbox'] })
  page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route('**/*', (route) => {
    const target = new URL(route.request().url())
    return ['127.0.0.1', 'localhost'].includes(target.hostname) ? route.continue() : route.abort()
  })
  await page.goto(url)
  await page.getByRole('heading', { name: '枪包预设', exact: true }).waitFor()
  await page.locator('.next-step').getByRole('button').click()
  await waitFor(async () => (await remote()).tacz !== undefined, 'pack open')
  await page.locator('.nav-item').nth(1).click()
  await page.getByRole('button', { name: '登录蓝奏', exact: true }).click()
  await page.getByLabel('蓝奏账号', { exact: true }).fill('123456')
  await page.getByLabel('密码', { exact: true }).fill('synthetic-ui-password')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.modal-card').waitFor({ state: 'detached' })
  await page.locator('.sidebar').hover()
  await page.locator('.role-switch').click()
  await page.locator('.app.role-developer').waitFor()
  await page.locator('.cover').waitFor({ state: 'detached', timeout: 10_000 })
  await page.locator('.nav-item').nth(0).click()
  await page.getByRole('button', { name: '新建', exact: true }).click()
  await page.locator('.modal-card input').fill('上传提醒预设')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.detail-card h2', { hasText: '上传提醒预设' }).waitFor()
  await fetch(`${url}/__test/seed-preset`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(['上传提醒预设']) })
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await page.locator('.gunpack-row', { hasText: 'alpha.zip' }).waitFor()
  // 应用预设到 tacz
  await page.locator('.hero-primary').click()
  await page.locator('.modal-card button.primary').click()
  await waitJob('preset.apply')
  assert.deepEqual((await remote()).tacz.sort(), ['alpha.zip', 'beta.zip', 'gamma.zip'])
  // 首次上传 -> 表单 -> 必须弹 Minecraft 提醒
  await page.waitForTimeout(500)
  await page.locator('.hero-secondary').click({ position: { x: 10, y: 10 } })
  await page.waitForTimeout(800)
  await page.getByLabel('云端文件夹', { exact: false }).fill('/PulsesSwap/上传提醒预设')
  await page.getByLabel('版本号', { exact: true }).fill('v1.0.0')
  await page.getByLabel('更新说明（可选）', { exact: true }).fill('guard test')
  const beforeWarn = (await remote()).calls.filter((item) => item.method === 'online.publish.new').length
  await page.locator('.modal-card button.primary').click()
  await page.getByText('上传完成前不要启动 Minecraft。', { exact: false }).waitFor()
  const continueButton = page.getByRole('button', { name: '继续上传', exact: true })
  assert.equal(await continueButton.isDisabled(), true)
  assert.equal((await remote()).calls.filter((item) => item.method === 'online.publish.new').length, beforeWarn)
  await page.getByLabel('我已完全退出 Minecraft，上传完成前不会启动游戏', { exact: false }).check()
  assert.equal(await continueButton.isEnabled(), true)
  await continueButton.click()
  await waitJob('online.publish.new')
  const after = await remote()
  assert.equal(after.manifests.length, 1)
  assert.equal(after.tacz.sort().join(','), 'alpha.zip,beta.zip,gamma.zip', '上传后必须恢复 tacz')
  report.steps.push({ operation: 'upload warning', manifest: after.manifests[0].version })
  // 重复点击：检查按钮在任务中必须灰掉；这里只验证一次点击只提交一个任务。
  const beforeChecks = (await remote()).calls.filter((item) => item.method === 'online.check').length
  const checkButton = page.getByTestId('check-diff')
  await checkButton.click({ position: { x: 8, y: 8 } })
  await checkButton.click({ position: { x: 8, y: 8 }, force: true }).catch(() => {})
  await waitFor(async () => (await remote()).calls.filter((item) => item.method === 'online.check').length > beforeChecks, 'check submitted')
  const checkCalls = (await remote()).calls.filter((item) => item.method === 'online.check').length - beforeChecks
  assert.equal(checkCalls, 1)
  report.steps.push({ operation: 'double click check', submissions: checkCalls })
  assert.deepEqual(errors, [])
  report.ok = true
  console.log(JSON.stringify({ ok: true, steps: report.steps }, null, 2))
} catch (error) {
  report.ok = false
  report.error = error.stack
  if (page) {
    await page.screenshot({ path: path.join(root, 'docs/web-ui/verification/upload-guard-FAILURE.png'), fullPage: true }).catch(() => {})
    console.error((await page.locator('body').innerText().catch(() => '')).slice(0, 4000))
  }
  console.error(error)
  process.exitCode = 1
} finally {
  report.pageErrors = errors
  fs.mkdirSync(path.join(root, 'docs/web-ui/verification'), { recursive: true })
  fs.writeFileSync(path.join(root, 'docs/web-ui/verification/upload-guard-report.json'), JSON.stringify(report, null, 2))
  await browser?.close()
  if (server && server.exitCode === null) {
    const exited = once(server, 'exit')
    server.kill('SIGTERM')
    const timer = setTimeout(() => server.kill('SIGKILL'), 5000)
    await exited
    clearTimeout(timer)
  }
  assert.ok(temporary.startsWith(path.join(os.tmpdir(), 'pulses-guard-build-')))
  fs.rmSync(temporary, { recursive: true, force: true })
}
