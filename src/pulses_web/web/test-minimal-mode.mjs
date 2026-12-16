// 极简模式（默认开）真实软件界面验收。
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
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'pulses-minimal-build-'))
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
    const calls = (await remote()).calls.filter((item) => item.method === method)
    const call = await waitFor(async () => {
      const now = (await remote()).calls.filter((item) => item.method === method)
      return now.length > count ? now[now.length - 1] : null
    }, `${method} submit`)
    assert.ok(call.jobId, `${method} no jobId`)
    const event = await waitFor(async () => (await remote()).events.find((item) => item.jobId === call.jobId), `${method} terminal`)
    assert.equal(event.type, 'job.done', JSON.stringify(event))
    await page.locator('.job-bar').waitFor({ state: 'detached', timeout: 120_000 })
    report.steps.push({ method, params: call.params, terminal: event.type })
    return call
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
  await page.locator('.modal-card input').fill('极简预设')
  await page.locator('.modal-card button.primary').click()
  await page.locator('.detail-card h2', { hasText: '极简预设' }).waitFor()
  const seeded = await fetch(`${url}/__test/seed-preset`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(['极简预设']),
  })
  assert.equal(seeded.status, 200)
  await page.getByRole('button', { name: '刷新', exact: true }).click()
  await page.locator('.gunpack-row', { hasText: 'gamma.zip' }).waitFor()
  // 默认极简：尚未拆分前不显示任何“拆分成主题包”入口
  assert.equal(await page.getByTestId('upgrade-group').count(), 0, '极简模式默认不应显示拆分成主题包')
  // 设置里默认开启；先关闭以创建真实预设组与主题
  await page.locator('.nav-item').nth(2).click()
  const minimalSwitch = page.getByRole('switch', { name: '极简模式', exact: true })
  assert.equal(await minimalSwitch.getAttribute('aria-checked'), 'true', '极简模式默认应开启')
  report.steps.push({ operation: 'default minimal on', checked: true })
  await minimalSwitch.click()
  await page.waitForFunction(() => document.querySelector('[aria-label="极简模式"]')?.getAttribute('aria-checked') === 'false')
  await page.locator('.nav-item').nth(0).click()
  await page.getByTestId('upgrade-group').click()
  await page.locator('.modal-card button.primary').click()
  await page.getByRole('dialog', { name: '主题包管理' }).waitFor()
  // 只含 alpha 的「轻量」主题
  await page.getByRole('button', { name: '+ 新建', exact: true }).click()
  await page.locator('.theme-fields input').first().fill('轻量')
  await page.locator('.theme-pack-row', { hasText: 'alpha.zip' }).locator('input').check()
  await waitFor(async () => page.getByRole('button', { name: '保存主题包', exact: true }).isEnabled(), 'save theme')
  await page.getByRole('button', { name: '保存主题包', exact: true }).click()
  await page.locator('.toast', { hasText: '主题包已保存' }).waitFor()
  await page.locator('.theme-modal .icon-btn').click()
  // 非极简下先做一次只加载「轻量」的部分加载
  await page.locator('.hero-primary').click()
  await page.locator('.theme-picker-row', { hasText: '全部枪包' }).locator('input').uncheck()
  await page.locator('.theme-picker-row', { hasText: '轻量' }).locator('input').check()
  const partial = await jobClick('preset.apply', () => page.locator('.theme-picker .btn.primary').click())
  assert.deepEqual((await remote()).tacz, ['alpha.zip'], '部分加载应只装 alpha')
  report.steps.push({ operation: 'partial before minimal', params: partial.params, tacz: (await remote()).tacz })
  // 上传到 mock 云端，得到绑定；发布后仍恢复部分加载
  await jobClick('online.publish.new', async () => {
    await page.locator('.hero-secondary.cloud-action').click({ position: { x: 8, y: 8 } })
    await page.getByLabel('云端文件夹', { exact: false }).fill('/PulsesSwap/极简预设')
    await page.getByLabel('版本号', { exact: true }).fill('v1.0.0')
    await page.getByText('上传完成前不要启动 Minecraft。', { exact: false }).waitFor()
    await page.getByLabel('我已完全退出 Minecraft，上传完成前不会启动游戏', { exact: false }).check()
    await page.locator('.modal-card button.primary').click()
  })
  assert.deepEqual((await remote()).tacz, ['alpha.zip'], '上传结束应恢复原部分加载')
  // 打开极简模式：主题入口全部隐藏，预设组表现与普通预设一致
  await page.locator('.nav-item').nth(2).click()
  await page.getByRole('switch', { name: '极简模式', exact: true }).click()
  await page.waitForFunction(() => document.querySelector('[aria-label="极简模式"]')?.getAttribute('aria-checked') === 'true')
  await page.locator('.nav-item').nth(0).click()
  assert.equal(await page.getByTestId('manage-themes').count(), 0, '极简模式不应显示管理主题包')
  assert.equal(await page.locator('.group-pill').count(), 0, '极简模式不应显示预设组徽标')
  assert.equal(await page.getByRole('button', { name: '选择主题包替换' }).count(), 0, '极简模式不应出现主题选择按钮')
  assert.equal((await page.locator('.hero-primary').innerText()).includes('已应用'), true)
  report.steps.push({ operation: 'minimal ui hides theme controls' })
  await page.screenshot({ path: path.join(root, 'docs/web-ui/verification/minimal-home.png'), fullPage: true })
  // 切到玩家：一键更新必须按极简模式完整恢复，而不是恢复旧的部分主题
  await page.locator('.sidebar').hover()
  await page.locator('.role-switch').click()
  await page.locator('.app.role-player').waitFor()
  await page.locator('.cover').waitFor({ state: 'detached', timeout: 10_000 })
  const synced = await jobClick('online.sync.auto', () => page.getByTestId('one-click-update').click())
  assert.equal(synced.params.full, true, '极简模式一键更新应要求完整恢复')
  const afterSync = await remote()
  assert.deepEqual(afterSync.tacz, ['alpha.zip', 'beta.zip', 'gamma.zip'], '极简模式更新后应加载整个预设组')
  report.steps.push({ operation: 'minimal sync restores full group', tacz: afterSync.tacz })
  // 直接替换预设组：默认走完整替换，不弹主题选择
  const replaced = await jobClick('preset.apply', async () => {
    await page.locator('.hero-primary').click()
    await page.locator('.modal-card button.primary').click()
  })
  assert.equal(replaced.params.full, true, '极简模式点击预设组替换应传 full')
  assert.equal(replaced.params.themes === undefined || replaced.params.themes === null, true)
  assert.equal(await page.locator('.theme-picker').count(), 0, '不应弹出主题选择器')
  assert.deepEqual((await remote()).tacz, ['alpha.zip', 'beta.zip', 'gamma.zip'])
  report.steps.push({ operation: 'minimal group direct replace', params: replaced.params })
  // 刷新后设置仍保持极简
  await page.reload()
  await page.getByRole('heading', { name: '枪包预设', exact: true }).waitFor()
  await page.locator('.nav-item').nth(0).click()
  assert.equal(await page.getByTestId('manage-themes').count(), 0, '刷新后极简模式仍生效')
  await page.locator('.nav-item').nth(2).click()
  assert.equal(await page.getByRole('switch', { name: '极简模式', exact: true }).getAttribute('aria-checked'), 'true')
  report.steps.push({ operation: 'minimal persists after reload' })
  // 开发者一键上传同样必须按极简模式完整恢复
  await page.locator('.segmented button', { hasText: '开发者' }).click()
  // 若账号会话已失效会弹登录框（登录不会自动切身份，需要再点一次）
  let loginPrompt = false
  try {
    await page.getByLabel('蓝奏账号', { exact: true }).waitFor({ timeout: 2000 })
    loginPrompt = true
  } catch {}
  if (loginPrompt) {
    await page.getByLabel('蓝奏账号', { exact: true }).fill('123456')
    await page.getByLabel('密码', { exact: true }).fill('synthetic-ui-password')
    await page.locator('.modal-card button.primary').click()
    await page.locator('.modal-card').waitFor({ state: 'detached' })
    await page.locator('.segmented button', { hasText: '开发者' }).click()
  }
  await page.locator('.app.role-developer').waitFor()
  await page.locator('.cover').waitFor({ state: 'detached', timeout: 10_000 })
  await page.locator('.nav-item').nth(0).click()
  const published = await jobClick('online.publish.auto', async () => {
    await page.getByTestId('one-click-upload').click()
    await page.getByText('上传完成前不要启动 Minecraft。', { exact: false }).waitFor()
    await page.getByLabel('我已完全退出 Minecraft，上传完成前不会启动游戏', { exact: false }).check()
    await page.getByRole('button', { name: '继续上传', exact: true }).click()
  })
  assert.equal(published.params.full, true, '极简模式一键上传应要求完整恢复')
  assert.deepEqual((await remote()).tacz, ['alpha.zip', 'beta.zip', 'gamma.zip'])
  report.steps.push({ operation: 'minimal publish restores full group', params: published.params })
  assert.deepEqual(errors, [])
  report.ok = true
  console.log(JSON.stringify({ ok: true, steps: report.steps }, null, 2))
} catch (error) {
  report.ok = false
  report.error = error.stack
  if (page) {
    await page.screenshot({ path: path.join(root, 'docs/web-ui/verification/minimal-flow-FAILURE.png'), fullPage: true }).catch(() => {})
    console.error((await page.locator('body').innerText().catch(() => '')).slice(0, 4000))
  }
  console.error(error)
  process.exitCode = 1
} finally {
  report.pageErrors = errors
  fs.mkdirSync(path.join(root, 'docs/web-ui/verification'), { recursive: true })
  fs.writeFileSync(path.join(root, 'docs/web-ui/verification/minimal-flow-report.json'), JSON.stringify(report, null, 2))
  await browser?.close()
  if (server && server.exitCode === null) {
    const exited = once(server, 'exit')
    server.kill('SIGTERM')
    const timer = setTimeout(() => server.kill('SIGKILL'), 5000)
    await exited
    clearTimeout(timer)
  }
  assert.ok(temporary.startsWith(path.join(os.tmpdir(), 'pulses-minimal-build-')))
  fs.rmSync(temporary, { recursive: true, force: true })
}
