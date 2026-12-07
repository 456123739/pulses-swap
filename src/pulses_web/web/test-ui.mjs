import { chromium } from 'playwright'
import fs from 'node:fs'
import assert from 'node:assert'

const state = {
  revision: 7, version: '3.4.1', role: 'developer',
  pack: { path: 'D:\\Games\\Minecraft\\PCL\\.minecraft\\versions\\1.20.1-Fabric', name: '1.20.1-Fabric', tacz: 'D:\\Games\\Minecraft\\PCL\\.minecraft\\versions\\1.20.1-Fabric\\tacz', loaded: true },
  presets: [
    { name: '默认枪包', version: 'v1.2.0', applied: true, count: 18, path: '', bound: true, pending: 0, extra: 0, needs_update: false, checked_at: 0, check_summary: '' },
    { name: '轻量生存', version: 'v1.0.4', applied: false, count: 11, path: '', bound: true, pending: 3, extra: 1, needs_update: true, checked_at: 1794000000, check_summary: '待上传 2 · 云端多余 1' },
    { name: '竞技场', version: 'v2.1.0', applied: false, count: 24, path: '', bound: false, pending: 0, extra: 0, needs_update: false, checked_at: 0, check_summary: '' },
    { name: '老版本备份', version: 'v0.9.2', applied: false, count: 8, path: '', bound: true, pending: 0, extra: 0, needs_update: false, checked_at: 0, check_summary: '' },
  ],
  selected: '轻量生存',
  gunpacks: [
    { name: 'tacz_default_gun', type: 'folder', size: 0, file_count: 4, status: 'same' },
    { name: 'modern_warfare.zip', type: 'zip', size: 48213120, file_count: 132, status: 'changed' },
    { name: 'm4_pack.zip', type: 'zip', size: 18210000, file_count: 48, status: 'cloud_only' },
    { name: 'pistols.zip', type: 'zip', size: 9210000, file_count: 31, status: 'local_only' },
  ],
  gunpack_summary: { cloud_only: 1, changed: 1, local_only: 1, blocked: 0, same: 1 },
  plan: { role: 'developer', summary: '待上传 2 · 云端多余 1 · 一致 9', counts: { upload: 2, delete_cloud: 1, skip: 9 }, offline: false,
    items: [
      { path: 'modern_warfare.zip', name: 'modern_warfare.zip', action: 'upload', label: '上传', size: 48213120, checked: true },
      { path: 'm4_pack.zip', name: 'm4_pack.zip', action: 'upload', label: '上传', size: 18210000, checked: true },
      { path: 'pistols.zip', name: 'pistols.zip', action: 'delete_cloud', label: '删除云端', size: 9210000, checked: false },
      { path: 'old_pack.zip', name: 'old_pack.zip', action: 'skip', label: '一致', size: 1200000, checked: false },
    ] },
  online: { available: true, bound: ['轻量生存', '默认枪包'], bound_count: 2, account: { label: '138****8000', username: '13800138000', saved: true }, binding: { url: 'https://wwb.lanzouq.com/b01pulses', password: 'pulse', cloud_path: 'PulsesSwap/轻量生存', last_version: 'v1.0.4', history: [] } },
  settings: { storage_mode: 'isolated', role: 'developer', animations: true, online_sync_clean: true, online_auto_check: true, online_publish_preview: false, advanced_actions: false, online_confirm_full: true },
  recent: [{ name: '1.20.1-Fabric', path: 'D:\\Games\\Minecraft\\PCL\\.minecraft\\versions\\1.20.1-Fabric' }],
  logs: [
    { time: '22:31:07', message: 'Pulses Swap v3.3.0 启动成功，作者: NimShade', level: 'SUCCESS', verbose: false },
    { time: '22:31:08', message: '数据库位置: D:\\PulsesSwap_database', level: 'INFO', verbose: true },
    { time: '22:31:09', message: '整合包已就绪: 1.20.1-Fabric · 预设 4 个', level: 'SUCCESS', verbose: false },
    { time: '22:31:12', message: '云端检查完成：待下载 3 · 一致 9', level: 'INFO', verbose: false },
  ],
  capabilities: { developer: true, online: true },
}

const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
  || '/home/admin/.cache/ms-playwright/chromium-1194/chrome-linux/chrome'
const browser = await chromium.launch({
  ...(executablePath && fs.existsSync(executablePath) ? { executablePath } : {}),
  args: ['--no-sandbox'],
})
const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 })
const errors = []
page.on('pageerror', e => errors.push(e.message))
page.on('console', m => { if (m.type() === 'error') errors.push(m.text()) })
await page.addInitScript((s) => {
  window.__invokes = []
  window.pywebview = { api: {
    async invoke(method, params) {
      window.__invokes.push([method, params])
      if (method === 'online.cloud.browse') {
        return { ok: true, data: { path: params.path || '/', folder_id: 1,
          folders: [], files: [{ id: 9, name: 'cloud-pack.zip', size: '1.0 M', time: '2026-12-01' }] } }
      }
      if (method === 'preset.open_import') {
        return { ok: true, data: { path: s.pack.tacz, kind: 'tacz' } }
      }
      if (method === 'online.manifest.repair.plan') {
        return { ok: true, data: { ok: true, preset: '轻量生存', local_count: 2,
          cloud_count: 2, matched_count: 2, version: 'v1.0.4', generation: 2,
          cloud_path: 'PulsesSwap/轻量生存',
          files: [{ path: 'a.zip', cloud: 'a.12345678.zip', type: 'zip' },
                  { path: 'b.zip', cloud: 'b.87654321.zip', type: 'zip' }] } }
      }
      if (method === 'preset.details') {
        return { ok: true, data: {
          name: params.name, version: 'v1.0.4', applied: false, count: 2,
          gunpacks: ['a.zip', 'b.zip'],
          cloud: { url: 'https://wwb.lanzouq.com/b01pulses', cloud_path: 'PulsesSwap/轻量生存', last_version: 'v1.0.4', history: [] },
        } }
      }
      if (method === 'app.role.switch') {
        s.role = params.role
        s.settings.role = params.role
        s.plan = params.role === 'player'
          ? { role: 'player', summary: '待下载 3 · 一致 9', items: [
              { path: 'modern_warfare.zip', name: 'modern_warfare.zip', action: 'download', label: '下载', size: 48213120, checked: true },
              { path: 'm4_pack.zip', name: 'm4_pack.zip', action: 'repair', label: '修复', size: 18210000, checked: true },
              { path: 'pistols.zip', name: 'pistols.zip', action: 'download', label: '下载', size: 9210000, checked: true },
              { path: 'old_pack.zip', name: 'old_pack.zip', action: 'ask_delete_local', label: '本地多余', size: 1200000, checked: false },
            ] }
          : { role: 'developer', summary: '待上传 2 · 云端多余 1 · 一致 9', items: [
              { path: 'modern_warfare.zip', name: 'modern_warfare.zip', action: 'upload', label: '上传', size: 48213120, checked: true },
              { path: 'm4_pack.zip', name: 'm4_pack.zip', action: 'upload', label: '上传', size: 18210000, checked: true },
              { path: 'pistols.zip', name: 'pistols.zip', action: 'delete_cloud', label: '删除云端', size: 9210000, checked: false },
              { path: 'old_pack.zip', name: 'old_pack.zip', action: 'skip', label: '一致', size: 1200000, checked: false },
            ] }
      } else if (method === 'app.settings.update') {
        Object.assign(s.settings, params)
      } else if (method === 'online.sync.all' || method === 'online.publish.all') {
        window.__autoMethod = method
        return { ok: true, data: { jobId: 'j_auto', cancelable: true } }
      } else if (method === 'preset.select') {
        s.selected = params.name
      }
      if (s.plan) s.plan.preset = s.selected
      return { ok: true, data: JSON.parse(JSON.stringify(s)) }
    },
    async pick_folder() { return { ok: true, data: { path: s.pack.path } } },
    async save_file(filename) { return { ok: true, data: { path: `/tmp/${filename || 'download.bin'}` } } },
    async handle_drop() { return { ok: true, data: {} } },
  } }
}, state)
await page.goto('http://127.0.0.1:8765/index.html', { waitUntil: 'networkidle' })
await page.waitForTimeout(500)
fs.mkdirSync('/tmp/web_shots_webui', { recursive: true })
await page.screenshot({ path: '/tmp/web_shots_webui/01-home.png' })
assert.equal(await page.locator('h1').innerText(), '枪包预设')
const accents = await page.locator('.preset-row').evaluateAll((rows) => rows.map((row) => row.style.getPropertyValue('--preset-accent')))
for (const accent of accents) {
  const hue = Number((accent.match(/hsl\((\d+)/) || [])[1])
  assert.ok(Number.isFinite(hue) && !(hue < 45 || hue > 330), `预设默认色落进红色区间: ${accent}`)
}
// 主操作必须足够大、在首屏内，且是页面最显眼的动作
const primary = page.locator('.hero-primary')
const primaryBox = await primary.boundingBox()
assert.ok(primaryBox, '缺少一键替换主按钮')
assert.ok(primaryBox.height >= 52, `一键替换按钮高度 ${primaryBox.height}`)
assert.ok(primaryBox.width >= 190, `一键替换按钮宽度 ${primaryBox.width}`)
assert.equal((await primary.innerText()).trim(), '一键替换')
assert.ok(primaryBox.y + primaryBox.height <= 812, `主按钮不在首屏 ${primaryBox.y}`)
const secondaryBox = await page.locator('.hero-secondary').first().boundingBox()
assert.ok(secondaryBox.height >= 40, `次要按钮高度 ${secondaryBox.height}`)
assert.ok(primaryBox.height > secondaryBox.height, '主按钮没有比次要按钮更突出')
// 选预设后，枪包列表逐项滑入，且详情跟随切换
await page.locator('.preset-row').nth(2).click()
await page.waitForTimeout(520)
assert.equal((await page.locator('.detail-card h2').innerText()).trim(), '竞技场')
assert.equal(await page.locator('.gunpack-row').count(), 4)
// 枪包列表必须按云端差异上色，而不是清一色的白
assert.equal(await page.locator('.gunpack-row.status-changed').count(), 1, '缺少“变更”着色')
assert.equal(await page.locator('.gunpack-row.status-cloud_only').count(), 1, '缺少“缺失/云端多余”着色')
assert.equal(await page.locator('.gunpack-row.status-local_only').count(), 1, '缺少“多余/待上传”着色')
assert.equal(await page.locator('.gunpack-legend .legend-chip').count() >= 3, true, '缺少差异图例')
const badgeText = await page.locator('.gunpack-row.status-changed .gp-badge').innerText()
assert.equal(badgeText, '有变更', `变更行标签 ${badgeText}`)
const firstGunOpacity = await page.locator('.gunpack-row').first().evaluate(el => Number(getComputedStyle(el).opacity))
assert.ok(firstGunOpacity > 0.9, `枪包行未完成滑入 ${firstGunOpacity}`)
await page.locator('.preset-row').nth(1).click()
await page.waitForTimeout(520)
assert.equal((await page.locator('.detail-card h2').innerText()).trim(), '轻量生存')
// 已应用的预设也必须能重新替换（以前是个不可点的 div）
await page.locator('.preset-row').nth(0).click()
await page.waitForTimeout(300)
assert.equal(await page.locator('button.hero-primary').count(), 1, '已应用预设缺少重新替换按钮')
assert.equal(await page.locator('.applied-state').count(), 1)
assert.ok((await page.locator('button.hero-primary').innerText()).includes('重新替换'), '已应用按钮文案不对')
// “?” 帮助：悬浮后出现一句话说明
const hint = page.locator('.detail-card .hint').first()
if (await hint.count()) {
  await hint.hover()
  await page.waitForTimeout(220)
  assert.equal(await page.locator('.hint-bubble').count() >= 1, true, '悬浮 ? 没有出现说明')
}
// 新建的空预设要有“导入枪包”入口
assert.ok(await page.locator('[data-testid="import-gunpacks"]').count(), '缺少导入枪包入口')
await page.locator('[data-testid="import-gunpacks"]').click()
await page.waitForTimeout(150)
assert.ok(await page.evaluate(() => window.__invokes.some(([m]) => m === 'preset.open_import')), '导入枪包应直接打开文件夹')
await page.locator('.preset-row').nth(1).click()
await page.waitForTimeout(300)
assert.equal(await page.locator('button.hero-primary').count(), 1)
// 入口检查：开发者端当前预设要有“一键上传”，预设条目要有上传小按钮
assert.equal(await page.locator('[data-testid="one-click-upload"]').count(), 1, '开发者缺少一键上传')
assert.equal((await page.locator('[data-testid="one-click-upload"]').innerText()).replace(/\s+/g, ' ').trim(), '一键上传 3')
assert.ok(await page.locator('[data-testid="preset-update-轻量生存"]').count(), '预设条目缺少更新小按钮')
const collapsed = await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)
assert.ok(parseFloat(collapsed) < 61, `折叠宽度 ${collapsed}`)
assert.equal(await page.locator('.nav-item span').first().evaluate(el => getComputedStyle(el).display), 'block', '折叠态应显示两字标签')

// 悬停意图：鼠标快速扫过侧栏不应展开
const sidebarBox = await page.locator('.sidebar').boundingBox()
await page.mouse.move(sidebarBox.x + 10, sidebarBox.y + 220)
await page.waitForTimeout(90)
await page.mouse.move(640, 450)
await page.waitForTimeout(520)
assert.ok(parseFloat(await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)) < 61, '快速扫过侧栏不应展开')
// 停稳后才展开
await page.locator('.sidebar').hover()
await page.waitForFunction(() => {
  const el = document.querySelector('.sidebar')
  return el && Math.abs(parseFloat(getComputedStyle(el).width) - 200) < 2
}, null, { timeout: 2500 })
assert.ok(Math.abs(parseFloat(await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)) - 200) < 2, '侧栏展开宽度异常')
await page.waitForFunction(() => {
  const el = document.querySelector('.app')
  return el && Math.abs(parseFloat(getComputedStyle(el).gridTemplateColumns.split(' ')[0]) - 200) < 2
}, null, { timeout: 2500 })
assert.ok(Math.abs(parseFloat(await page.locator('.app').evaluate(el => getComputedStyle(el).gridTemplateColumns.split(' ')[0])) - 200) < 2, '布局列宽异常')
await page.screenshot({ path: '/tmp/web_shots_webui/02-sidebar.png' })
await page.mouse.move(640, 450)
await page.waitForFunction(() => {
  const el = document.querySelector('.sidebar')
  return el && Math.round(parseFloat(getComputedStyle(el).width)) === 60
}, null, { timeout: 3000 })
assert.ok(parseFloat(await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)) < 61, '离开侧栏后应收起')
// 点击折叠的侧栏应立即展开，不用等悬停计时
await page.locator('.sidebar').click({ position: { x: 5, y: 400 } })
await page.waitForFunction(() => {
  const el = document.querySelector('.sidebar')
  return el && Math.abs(parseFloat(getComputedStyle(el).width) - 200) < 2
}, null, { timeout: 1500 })
assert.ok(Math.abs(parseFloat(await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)) - 200) < 2, '点击折叠侧栏应立即展开')
await page.mouse.move(640, 450)
await page.waitForFunction(() => {
  const el = document.querySelector('.sidebar')
  return el && Math.round(parseFloat(getComputedStyle(el).width)) === 60
}, null, { timeout: 3000 })

// 右键预设：详情弹窗，关闭不保存
await page.locator('.preset-row').nth(0).click({ button: 'right' })
await page.waitForTimeout(350)
assert.equal(await page.locator('.modal-card').count(), 1, '右键没有打开预设详情')
assert.equal(await page.locator('#modal-title').innerText(), '预设详情')
assert.ok(await page.locator('.preset-cloud-info').count(), '预设详情缺少云端信息')
assert.ok(await page.locator('.preset-gunpack-stats').count(), '预设详情缺少枪包统计')
await page.screenshot({ path: '/tmp/web_shots_webui/14-preset-detail.png' })
await page.keyboard.press('Escape')
await page.waitForTimeout(120)
assert.equal(await page.locator('.modal-card').count(), 0)

await page.locator('.nav-item').nth(2).click()
await page.waitForTimeout(520)
assert.equal(await page.locator('.cover').count(), 0, '页面切换不应出现全窗幕布')
assert.equal(await page.locator('h1').innerText(), '设置')
assert.ok(await page.locator('.page-motion').count(), '页面缺少内容区过渡')
await page.screenshot({ path: '/tmp/web_shots_webui/05-settings.png' })

// 身份切换使用渐变覆盖层，并在覆盖层下完成主题切换
await page.getByRole('button', { name: '玩家', exact: true }).click()
await page.waitForTimeout(110)
assert.ok(await page.locator('.cover').count(), '身份切换缺少覆盖层')
assert.ok((await page.locator('.cover-kicker').innerText()).includes('切换为玩家'))
const roleCover = page.locator('.cover')
assert.equal(await roleCover.evaluate(el => getComputedStyle(el).position), 'fixed')
await page.screenshot({ path: '/tmp/web_shots_webui/03-role-cover.png' })
await page.waitForTimeout(1700)
assert.equal(await page.locator('.cover').count(), 0)
assert.ok(await page.locator('.app.role-player').count(), '身份没有切换为玩家')
assert.equal(await page.locator('.role-switch').getAttribute('title'), '切换为开发者')
await page.locator('.nav-item').nth(0).click()
await page.waitForTimeout(600)
assert.ok(await page.getByRole('button', { name: /从云端拉取预设/ }).count(), '玩家缺少拉取预设入口')
assert.equal(await page.locator('[data-testid="one-click-update"]').count(), 1, '玩家缺少一键更新')
const oneClick = (await page.locator('[data-testid="one-click-update"]').innerText()).replace(/\s+/g, ' ').trim()
assert.equal(oneClick, '一键更新 4', `一键更新文案 ${oneClick}`)
// 玩家管理页：默认一键更新，不需要勾选
await page.locator('.nav-item').nth(1).click()
await page.waitForTimeout(1200)
assert.equal((await page.locator('.manage-action .action-primary').innerText()).trim(), '一键更新全部')
await page.locator('.manage-tabs button', { hasText: '发布' }).click()
await page.waitForTimeout(400)
assert.ok((await page.locator('.plan-card .pill').innerText()).includes('待下载'))
assert.equal(await page.locator('.plan-card input[type=checkbox]').count(), 0, '玩家默认模式仍有差异勾选框')
await page.locator('.manage-tabs button', { hasText: '总览' }).click()
await page.waitForTimeout(300)
await page.screenshot({ path: '/tmp/web_shots_webui/12-player-manage.png' })
await page.locator('.manage-action .action-primary').click()
await page.waitForTimeout(150)
assert.equal(await page.locator('.modal-card').count(), 1, '批量更新缺少确认')
await page.locator('.modal-card button.primary').click()
await page.waitForTimeout(150)
assert.equal(await page.evaluate(() => window.__autoMethod), 'online.sync.all')
await page.evaluate(() => window.PS.push({ type: 'job.done', jobId: 'j_auto', data: { result: { message: '一键更新完成', state: null } } }))
await page.waitForTimeout(120)
// 折叠态身份按钮是一个小徽标，悬停侧栏展开后再点文字按钮
await page.locator('.sidebar').hover()
await page.waitForTimeout(560)
await page.locator('.role-switch').click()
await page.waitForTimeout(110)
assert.ok(await page.locator('.cover').count(), '切回开发者缺少渐变覆盖层')
await page.waitForTimeout(1700)
assert.equal(await page.locator('.cover').count(), 0)
assert.ok(await page.locator('.app.role-developer').count())
await page.locator('.nav-item').nth(2).click()
await page.waitForTimeout(1200)

await page.locator('.tabs button').nth(1).click()
await page.waitForTimeout(200)
await page.screenshot({ path: '/tmp/web_shots_webui/07-settings-db.png' })
const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
assert.ok(overflow <= 1, `horizontal overflow ${overflow}`)

await page.locator('.nav-item').nth(3).click()
await page.waitForTimeout(1200)
assert.equal(await page.locator('h1').innerText(), '日志')
await page.screenshot({ path: '/tmp/web_shots_webui/06-log.png' })

// 1140 最小窗口：首页主操作仍要在首屏且不横向溢出
await page.setViewportSize({ width: 1140, height: 812 })
await page.locator('.nav-item').nth(0).click()
await page.waitForTimeout(1200)
assert.equal(await page.locator('h1').innerText(), '枪包预设')
const narrowPrimary = await page.locator('.hero-primary').boundingBox()
assert.ok(narrowPrimary, '1140 下缺少主按钮')
assert.ok(narrowPrimary.y + narrowPrimary.height <= 812, '1140 下主按钮不在首屏')
assert.ok(narrowPrimary.x + narrowPrimary.width <= 1140 - 8, `1140 下主按钮横向溢出 ${narrowPrimary.x + narrowPrimary.width}`)
const narrowOverflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
assert.ok(narrowOverflow <= 1, `1140 横向溢出 ${narrowOverflow}`)
await page.screenshot({ path: '/tmp/web_shots_webui/09-1140x812.png' })

// 管理页主操作条同样要大且可见
await page.locator('.nav-item').nth(1).click()
await page.waitForTimeout(1200)
const managePrimary = page.locator('.manage-action .action-primary')
const manageBox = await managePrimary.boundingBox()
assert.ok(manageBox, '管理页缺少主操作')
assert.ok(manageBox.height >= 46, `管理页主操作高度 ${manageBox.height}`)
assert.ok(manageBox.y + manageBox.height <= 812, '管理页主操作不在首屏')
assert.equal((await managePrimary.innerText()).trim(), '一键上传全部')
await page.locator('.manage-tabs button', { hasText: '发布' }).click()
await page.waitForTimeout(400)
assert.ok((await page.locator('.plan-card .pill').innerText()).includes('待上传'))
assert.equal(await page.getByText('待下载', { exact: false }).count(), 0, '开发者页出现待下载')
assert.equal(await page.locator('.plan-card input[type=checkbox]').count(), 0, '默认模式仍有勾选框')
assert.equal(await page.locator('.publish-row').count(), 0, '默认模式仍有版本号表单')
assert.equal(await page.locator('[data-testid="repair-manifest"]').count(), 1, '开发者缺少修复云端清单入口')
await page.locator('[data-testid="repair-manifest"]').click()
await page.waitForTimeout(200)
assert.equal(await page.locator('#modal-title').innerText(), '修复云端清单')
assert.ok(await page.locator('.repair-confirm input').count(), '修复清单缺少确认勾选')
assert.equal(await page.locator('.modal-card button.primary').isDisabled(), true, '未勾选确认不应允许上传')
await page.locator('.repair-confirm input').check()
assert.equal(await page.locator('.modal-card button.primary').isDisabled(), false, '勾选后应允许上传')
await page.locator('.modal-actions button.ghost').click()
await page.waitForTimeout(150)
await page.locator('.manage-tabs button', { hasText: '总览' }).click()
await page.waitForTimeout(300)
await page.screenshot({ path: '/tmp/web_shots_webui/10-manage-1140.png' })
await page.locator('.sidebar').hover()
await page.waitForTimeout(500)
assert.ok(Math.abs(parseFloat(await page.locator('.sidebar').evaluate(el => getComputedStyle(el).width)) - 200) < 2, '非首页侧栏不展开')
assert.equal(await page.locator('.role-switch').count(), 1, '侧栏缺少身份切换')
await page.mouse.move(700, 500)
await page.waitForTimeout(400)
// 主按钮必须打开批量确认；具体走上传/更新由当前身份决定。
await managePrimary.click()
await page.waitForTimeout(150)
assert.equal(await page.locator('.modal-card').count(), 1, '批量上传缺少确认')
await page.locator('.modal-card button.primary').click()
await page.waitForTimeout(150)
if (await page.locator('.mc-warning-box').count()) {
  await page.locator('.repair-confirm input').check()
  await page.locator('.modal-card button.primary').click()
  await page.waitForTimeout(150)
}
assert.ok(await page.evaluate(() => window.__autoMethod), '批量上传没有提交任务')
await page.evaluate(() => window.PS.push({ type: 'job.progress', jobId: 'j_auto', data: { percent: 42, message: '上传 beta.zip · 3.2 MB/s', current: 4200000, total: 10000000 } }))
await page.waitForTimeout(220)
assert.equal(await page.locator('.job-bar').count(), 1, '进度弹窗重复')
assert.equal(await page.locator('.busy-toast').count(), 0, '旧进度弹窗仍在')
const jobBox = await page.locator('.job-bar').boundingBox()
await page.mouse.move(jobBox.x + 30, jobBox.y + 12)
await page.mouse.down()
await page.mouse.move(jobBox.x - 150, jobBox.y - 110, { steps: 6 })
await page.mouse.up()
await page.waitForTimeout(150)
const movedBox = await page.locator('.job-bar').boundingBox()
assert.ok(movedBox.x < jobBox.x - 40 && movedBox.y < jobBox.y - 30, '进度弹窗不可拖动')
await page.evaluate(() => window.PS.push({ type: 'job.done', jobId: 'j_auto', data: { result: { message: '一键上传完成', state: null } } }))
await page.waitForTimeout(120)
assert.equal(await page.locator('.busy-toast').count(), 0)
assert.equal(await page.locator('.job-bar').count(), 0, '任务结束后进度弹窗未消失')
await page.setViewportSize({ width: 1280, height: 900 })
await page.locator('.nav-item').nth(0).click()
await page.waitForTimeout(1200)

// 主按钮确认弹窗可 Esc 关闭，不应重复提交
await page.locator('.hero-primary').click()
await page.waitForTimeout(120)
assert.equal(await page.locator('.modal-card').count(), 1)
assert.ok(await page.locator('.modal-card').evaluate(el => el.contains(document.activeElement)), '弹窗没有接管焦点')
await page.keyboard.press('Tab')
assert.ok(await page.locator('.modal-card').evaluate(el => el.contains(document.activeElement)), 'Tab 焦点跑出弹窗')
await page.keyboard.press('Escape')
await page.waitForTimeout(100)
assert.equal(await page.locator('.modal-card').count(), 0)
assert.ok(await page.locator('.hero-primary').evaluate(el => el === document.activeElement), '关闭弹窗后没有归还焦点')

// DND overlay
await page.evaluate(() => {
  const dt = new DataTransfer()
  dt.items.add(new File(['x'], 'pack.zip'))
  window.dispatchEvent(new DragEvent('dragenter', { dataTransfer: dt, bubbles: true, cancelable: true }))
})
await page.waitForTimeout(200)
assert.equal(await page.locator('.drop-overlay').count(), 1)
await page.screenshot({ path: '/tmp/web_shots_webui/08-dnd.png' })
await page.evaluate(() => window.dispatchEvent(new DragEvent('dragleave', { bubbles: true })))
await page.waitForTimeout(100)
// drop 必须收起遮罩，不能留下永久覆盖层
await page.evaluate(() => {
  const dt = new DataTransfer()
  dt.items.add(new File(['x'], 'pack.zip'))
  window.dispatchEvent(new DragEvent('dragenter', { dataTransfer: dt, bubbles: true, cancelable: true }))
  window.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }))
})
await page.waitForTimeout(120)
assert.equal(await page.locator('.drop-overlay').count(), 0, 'drop 后遮罩仍在')
// WebView2 原生拖入兜底：没有 DOM 路径时也要把 files 交给 pywebview
await page.evaluate(() => {
  window.__nativeDrop = 0
  window.chrome = { webview: { postMessageWithAdditionalObjects() { window.__nativeDrop += 1 } } }
  window.pywebview.api.handle_drop_pending = async () => { window.__nativeDrop += 10; return { ok: true, data: {} } }
  const dt = new DataTransfer()
  dt.items.add(new File(['x'], 'pack.zip'))
  window.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }))
})
await page.waitForTimeout(150)
assert.equal(await page.evaluate(() => window.__nativeDrop), 11, 'WebView2 拖入兜底没有调用')

// responsive quick resize
for (const [w, h, name] of [[1140, 812, '09-1140x812'], [1600, 1000, '10-1600x1000']]) {
  await page.setViewportSize({ width: w, height: h })
  await page.waitForTimeout(300)
  const of = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
  assert.ok(of <= 1, `${name} overflow ${of}`)
  await page.screenshot({ path: `/tmp/web_shots_webui/${name}.png` })
}
// 高级操作默认关闭；开启后才出现版本号/勾选
await page.locator('.nav-item').nth(2).click()
await page.waitForTimeout(1200)
const advancedSwitch = page.getByRole('switch', { name: '高级操作' })
assert.equal(await advancedSwitch.getAttribute('aria-checked'), 'false')
await advancedSwitch.click()
await page.waitForTimeout(200)
await page.locator('.nav-item').nth(1).click()
await page.waitForTimeout(1200)
await page.locator('.manage-tabs button', { hasText: '发布' }).click()
await page.waitForTimeout(400)
assert.equal(await page.locator('.publish-row').count(), 1, '高级模式缺少版本号表单')
assert.ok(await page.locator('.plan-card input[type=checkbox]').count() >= 4, '高级模式缺少差异勾选')
await page.screenshot({ path: '/tmp/web_shots_webui/13-developer-advanced.png' })
await page.locator('.nav-item').nth(2).click()
await page.waitForTimeout(1200)
await page.getByRole('switch', { name: '高级操作' }).click()
await page.waitForTimeout(200)

// 关闭动画后切页应一帧到位，不应再出现幕布
await page.locator('.nav-item').nth(2).click()
await page.waitForTimeout(1200)
await page.locator('.settings-page .switch').first().click()
await page.waitForTimeout(150)
await page.locator('.nav-item').nth(3).click()
await page.waitForTimeout(60)
assert.equal(await page.locator('.cover').count(), 0, '关闭动画后仍出现幕布')
assert.equal(await page.locator('h1').innerText(), '日志')
// 冷启动：pywebview 先暴露空的 api 对象，再稍后挂载 invoke；
// 前端必须等 invoke 可用，不能在这一瞬间报 “invoke is not a function”。
const delayed = await browser.newPage({ viewport: { width: 1280, height: 900 } })
const delayedErrors = []
delayed.on('pageerror', e => delayedErrors.push(e.message))
await delayed.addInitScript((s) => {
  window.pywebview = { api: {} }
  setTimeout(() => {
    window.pywebview.api.invoke = async () => ({ ok: true, data: JSON.parse(JSON.stringify(s)) })
    window.dispatchEvent(new Event('pywebviewready'))
  }, 350)
}, state)
await delayed.goto('http://127.0.0.1:8765/index.html', { waitUntil: 'networkidle' })
await delayed.waitForTimeout(1000)
assert.equal(await delayed.locator('h1').innerText(), '枪包预设')
assert.equal(await delayed.locator('.bridge-error').count(), 0)
assert.deepEqual(delayedErrors, [], JSON.stringify(delayedErrors))
await delayed.close()

// 没有整合包时仍然直接进入主界面，不做整页 onboarding
const emptyState = JSON.parse(JSON.stringify(state))
emptyState.pack = { path: '', name: '', tacz: '', loaded: false }
emptyState.presets = []; emptyState.selected = null; emptyState.gunpacks = []
emptyState.plan = null; emptyState.online.binding = {}; emptyState.online.bound = []; emptyState.online.bound_count = 0
const emptyPage = await browser.newPage({ viewport: { width: 1280, height: 900 } })
await emptyPage.addInitScript((s) => {
  window.pywebview = { api: {
    async invoke() { return { ok: true, data: JSON.parse(JSON.stringify(s)) } },
    async pick_folder() { return { ok: true, data: { path: '' } } },
    async handle_drop() { return { ok: true, data: {} } },
  } }
}, emptyState)
await emptyPage.goto('http://127.0.0.1:8765/index.html', { waitUntil: 'networkidle' })
await emptyPage.waitForTimeout(650)
assert.equal(await emptyPage.locator('h1').innerText(), '枪包预设')
assert.equal(await emptyPage.locator('.hero-empty').count(), 0, '仍在显示整页 onboarding')
assert.equal(await emptyPage.locator('.empty-hero').count(), 1)
assert.equal(await emptyPage.locator('.home-grid .presets-card').count(), 1)
await emptyPage.screenshot({ path: '/tmp/web_shots_webui/14-no-pack.png' })
await emptyPage.close()

// 云端文件列表必须能直接下载
await page.locator('.nav-item').nth(1).click()
await page.waitForTimeout(500)
await page.locator('.manage-tabs button', { hasText: '云端文件' }).click()
await page.waitForTimeout(500)
assert.ok(await page.locator('.cloud-actions button', { hasText: '下载' }).count(), '云端文件缺少下载按钮')
await page.locator('.cloud-actions button', { hasText: '下载' }).first().click()
await page.waitForTimeout(250)
assert.ok(await page.evaluate(() => window.__invokes.some(([m]) => m === 'online.cloud.download')), '下载按钮没有调用下载任务')
assert.deepEqual(errors, [], JSON.stringify(errors))
await browser.close()
console.log('UI tests passed')
