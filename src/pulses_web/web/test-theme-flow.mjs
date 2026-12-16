// 真实 React -> HTTP -> 真实 Api/EventBus/JobRunner/AppController -> mock Lanzou。
// 只通过界面点击触发，不直接调用业务 API。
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
const report = { synthetic: true, steps: [] }
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'pulses-theme-build-'))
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
  const jobClick = async (method, click) => {
    const before = await remote()
    const count = before.calls.filter((item) => item.method === method).length
    await click()
    const call = await waitFor(async () => (await remote()).calls.filter((item) => item.method === method)[count], `${method} submit`)
    assert.ok(call.jobId, `${method} no jobId`)
    const event = await waitFor(async () => (await remote()).events.find((item) => item.jobId === call.jobId), `${method} terminal`)
    assert.equal(event.type, 'job.done', JSON.stringify(event))
    await page.locator('.job-bar').waitFor({ state: 'detached', timeout: 120_000 })
    report.steps.push({ method, terminal: event.type })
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
  await jobClick('pack.open', () => page.locator('.next-step').getByRole('button').click())
  await page.locator('.nav-item').nth(1).click()
  await page.getByRole('button', { name: '登录蓝奏', exact: true }).click()
  await page.getByLabel('蓝奏账号', { exact: true }).fill('123456')
  await page.getByLabel('密码', { exact: true }).fill('synthetic-ui-password')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.modal-card').waitFor({ state: 'detached' })
  await page.locator('.sidebar').hover()
  await page.locator('.role-switch').click()
  await page.locator('.app.role-developer').waitFor()
  await page.locator('.nav-item').nth(0).click()
  await page.getByRole('button', { name: '新建', exact: true }).click()
  await page.locator('.modal-card input').fill('主题界面预设')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.detail-card h2', { hasText: '主题界面预设' }).waitFor()
  const seeded = await fetch(`${url}/__test/seed-preset`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(['主题界面预设']),
  })
  assert.equal(seeded.status, 200)
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await page.locator('.gunpack-row', { hasText: 'gamma.zip' }).waitFor()
  // 默认极简模式下不显示主题包；本用例先关闭极简模式来验证完整主题流程
  await page.locator('.nav-item').nth(2).click()
  const minimalSwitch = page.getByRole('switch', { name: '极简模式', exact: true })
  assert.equal(await minimalSwitch.getAttribute('aria-checked'), 'true', '极简模式默认应开启')
  await minimalSwitch.click()
  await page.waitForFunction(() => document.querySelector('[aria-label="极简模式"]')?.getAttribute('aria-checked') === 'false')
  await page.locator('.nav-item').nth(0).click()
  // 升级为预设组
  await page.getByTestId('upgrade-group').click()
  await page.locator('.modal-card button.primary').click()
  await page.getByRole('dialog', { name: '主题包管理' }).waitFor()
  report.steps.push({ operation: 'upgrade group', defaultTheme: (await remote()).themeIndex?.themes?.[0]?.name })
  // 新建「现代」
  await page.getByRole('button', { name: '+ 新建', exact: true }).click()
  await page.locator('.theme-fields input').first().fill('现代')
  for (const name of ['alpha.zip', 'beta.zip']) {
    await page.locator('.theme-pack-row', { hasText: name }).locator('input').check()
  }
  await page.getByRole('button', { name: '保存主题包', exact: true }).click()
  await page.locator('.toast', { hasText: '主题包已保存' }).waitFor()
  await page.locator('.toast', { hasText: '主题包已保存' }).waitFor({ state: 'detached', timeout: 10_000 })
  await page.locator('.theme-pack-row', { hasText: 'gamma.zip' }).waitFor()
  // 新建「共享」（beta + gamma，验证允许重叠）
  await page.getByRole('button', { name: '+ 新建', exact: true }).click()
  await page.locator('.theme-fields input').first().fill('共享')
  for (const name of ['beta.zip', 'gamma.zip']) {
    await page.locator('.theme-pack-row', { hasText: name }).locator('input').check()
  }
  await waitFor(async () => page.getByRole('button', { name: '保存主题包', exact: true }).isEnabled(), 'second save enabled')
  await page.getByRole('button', { name: '保存主题包', exact: true }).click()
  await page.locator('.toast', { hasText: '主题包已保存' }).waitFor()
  const afterThemes = await remote()
  assert.equal(afterThemes.themeIndex.themes.length, 3)
  assert.equal(afterThemes.themeIndex.themes.find((item) => item.name === '共享').gunpacks.includes('beta.zip'), true)
  report.steps.push({ operation: 'create themes', names: afterThemes.themeIndex.themes.map((item) => item.name) })
  await page.locator('.theme-modal .icon-btn').click()
  // 只加载「现代」
  await page.locator('.hero-primary').click()
  await page.locator('.theme-picker-row', { hasText: '全部枪包' }).locator('input').uncheck()
  await page.locator('.theme-picker-row', { hasText: '共享' }).locator('input').uncheck()
  await page.locator('.theme-picker-row', { hasText: '现代' }).locator('input').check()
  await jobClick('preset.apply', () => page.locator('.theme-picker .btn.primary').click())
  const applied = await remote()
  assert.deepEqual(applied.tacz, ['alpha.zip', 'beta.zip'])
  assert.equal(applied.presetIndex.gunpacks && Object.keys(applied.presetIndex.gunpacks).length, 3)
  report.steps.push({ operation: 'partial apply', tacz: applied.tacz, parentGunpacks: Object.keys(applied.presetIndex.gunpacks) })
  // 上传预设组：必须带主题索引，并在结束后恢复原来的部分加载
  await jobClick('online.publish.new', async () => {
    await page.locator('.hero-secondary').click({ position: { x: 8, y: 8 } })
    await page.getByLabel('云端文件夹', { exact: false }).fill('/PulsesSwap/主题界面预设')
    await page.getByLabel('版本号', { exact: true }).fill('v1.0.0')
    await page.getByText('上传完成前不要启动 Minecraft。', { exact: false }).waitFor()
    await page.getByLabel('我已完全退出 Minecraft，上传完成前不会启动游戏', { exact: false }).check()
    await page.locator('.modal-card button.primary').click()
  })
  const uploaded = await remote()
  assert.ok(uploaded.manifests[0].theme_index, 'manifest must reference theme index')
  assert.deepEqual(uploaded.tacz, ['alpha.zip', 'beta.zip'], 'upload must restore partial theme')
  report.steps.push({ operation: 'publish group', themeIndex: uploaded.manifests[0].theme_index.path, tacz: uploaded.tacz })
  // 只改主题名 -> 一键上传应允许“只传主题索引”
  await page.getByTestId('manage-themes').click()
  await page.getByRole('dialog', { name: '主题包管理' }).waitFor()
  await page.locator('.theme-item', { hasText: '现代' }).click()
  await page.locator('.theme-fields input').first().fill('现代改')
  await waitFor(async () => page.getByRole('button', { name: '保存主题包', exact: true }).isEnabled(), 'theme edit save enabled')
  await page.getByRole('button', { name: '保存主题包', exact: true }).click()
  await page.locator('.toast', { hasText: '主题包已保存' }).waitFor()
  await page.locator('.theme-modal .icon-btn').click()
  await jobClick('online.publish.auto', async () => {
    await page.getByTestId('one-click-upload').click({ position: { x: 8, y: 8 } })
    await page.getByText('上传完成前不要启动 Minecraft。', { exact: false }).waitFor()
    await page.getByLabel('我已完全退出 Minecraft，上传完成前不会启动游戏', { exact: false }).check()
    await page.getByRole('button', { name: '继续上传', exact: true }).click()
  })
  const themeOnly = await remote()
  assert.equal(themeOnly.manifests[0].version, 'v1.0.1')
  assert.ok(themeOnly.manifests[0].theme_index, 'theme-only publish must keep reference')
  assert.equal(themeOnly.themeIndex.themes.find((item) => item.name === '现代改') !== undefined, true)
  report.steps.push({ operation: 'theme-only publish', version: themeOnly.manifests[0].version })
  // 降级：tacz 不应被移动
  await page.getByTestId('manage-themes').click()
  await page.getByRole('dialog', { name: '主题包管理' }).waitFor()
  await page.getByRole('button', { name: '改回普通预设', exact: true }).click()
  await page.locator('.modal-card button.primary').click()
  await waitFor(async () => (await remote()).themeIndex === null, 'downgrade index removed')
  const downgraded = await remote()
  assert.equal(downgraded.themeIndex, null)
  assert.deepEqual(downgraded.tacz, ['alpha.zip', 'beta.zip'])
  assert.equal(downgraded.presetIndex.applied, true)
  report.steps.push({ operation: 'downgrade keeps tacz', tacz: downgraded.tacz })
  // 玩家从同一条分享拉取：主题索引必须随枪包一起安装
  const share = downgraded.binding || {}
  assert.ok(share.url && share.password, 'publish should return a share link')
  await page.locator('.sidebar').hover()
  await page.locator('.role-switch').click()
  await page.locator('.app.role-player').waitFor()
  await page.locator('.cover').waitFor({ state: 'detached', timeout: 10_000 })
  await jobClick('online.add', async () => {
    await page.locator('.hero-secondary', { hasText: '从云端拉取预设' }).click({ position: { x: 8, y: 8 } })
    await page.getByLabel('分享链接', { exact: true }).fill(share.url)
    await page.getByLabel('提取密码', { exact: true }).fill(share.password)
    await page.locator('.modal-card button.primary').click()
  })
  const playerCopy = await remote()
  assert.ok(playerCopy.themeIndex, 'player copy must install theme index')
  assert.equal(playerCopy.themeIndex.themes.find((item) => item.name === '现代改') !== undefined, true)
  report.steps.push({ operation: 'player add installs theme index', themes: playerCopy.themeIndex.themes.map((item) => item.name) })
  assert.deepEqual(errors, [])
  report.ok = true
  console.log(JSON.stringify({ ok: true, steps: report.steps }, null, 2))
} catch (error) {
  report.ok = false
  report.error = error.stack
  if (page) {
    await page.screenshot({ path: path.join(root, 'docs/web-ui/verification/theme-flow-FAILURE.png'), fullPage: true }).catch(() => {})
    console.error((await page.locator('body').innerText().catch(() => '')).slice(0, 4000))
  }
  console.error(error)
  process.exitCode = 1
} finally {
  report.pageErrors = errors
  fs.mkdirSync(path.join(root, 'docs/web-ui/verification'), { recursive: true })
  fs.writeFileSync(path.join(root, 'docs/web-ui/verification/theme-flow-report.json'), JSON.stringify(report, null, 2))
  await browser?.close()
  if (server && server.exitCode === null) {
    const exited = once(server, 'exit')
    server.kill('SIGTERM')
    const timer = setTimeout(() => server.kill('SIGKILL'), 5000)
    await exited
    clearTimeout(timer)
  }
  assert.ok(temporary.startsWith(path.join(os.tmpdir(), 'pulses-theme-build-')))
  fs.rmSync(temporary, { recursive: true, force: true })
}
