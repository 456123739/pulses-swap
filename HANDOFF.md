# Pulses Swap — 会话交接

最后更新：2026-12-18  
当前开发分支：`release/webui-3.2`  
最新功能标签：`v3.4.6`  
仓库：<https://github.com/456123739/pulses-swap>

> 新对话请先读本文件，再读 `docs/交付说明-3.4.6.md` 和 `docs/3.4.6-visual-refinement.md`。

## 1. 拉取与接手

```bash
git clone https://github.com/456123739/pulses-swap.git
cd pulses-swap
git checkout release/webui-3.2
git log --oneline -5
```

仓库默认分支已切到 `release/webui-3.2`；如果克隆后不在该分支（或默认分支以后被改回），手动 checkout 即可。
本地会话原工作目录是 `/home/admin/111/pulses-swap-web`；不要改 `/home/admin/111/pulses-swap`，那是 CTK 分支的独立工作区。

当前任务已完成，没有已知未修复缺陷。接手时优先看 `HANDOFF.md`、`docs/交付说明-3.4.6.md`、`docs/changelog.md`。

## 2. 当前功能状态

- **3.4.5 极简模式（默认开启）**：不显示主题包；点击预设组按普通预设整体替换（`preset.apply` 带 `full: true`）；一键更新/上传按完整预设组恢复。关闭极简模式才显示主题包管理。
- **3.4.6 美术精修**：对比度、字号层级、实色面板、语义色分离、深色日志控制台、hero 装填槽、动效收敛。详见 `docs/3.4.6-visual-refinement.md`。
- 主题包（升级/拆分、共享枪包、部分加载、只更新主题索引、降级、玩家拉取）、蓝奏单会话批量上传、上传期间 Minecraft 提醒、单任务互斥、失败回滚均保留。
- 3.4.6 交付：Windows 绿色版（`PulsesSwap-Portable-3.4.6.zip`，27,083,626 字节，SHA-256 `3fe80888633798542c93ed3674d1908a32068889fbd457af6741113d12a7cfc8`）在 GitHub Release：
  <https://github.com/456123739/pulses-swap/releases/tag/v3.4.6>

## 3. 开发与测试

环境：Python 3.11+（本机 `.venv`）、Node 22+、Chromium/Playwright（用于真实界面测试）；
Windows 打包需要 Windows 10/11 + WebView2 Runtime。

```bash
cd /home/admin/111/pulses-swap-web
# 如果是在新机器克隆，先准备环境：
# python -m pip install -r requirements-web.txt
cd src/pulses_web/web && npm ci --include=dev && npm run build && cd ../../..

# Python 全量（3.4.6 验收：383 项通过）
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -q
```

静态界面与前端回归：

```bash
cd src/pulses_web/web
npm run build
(python3 -m http.server 8765 -d dist >/tmp/http-ui.log 2>&1 & echo $! >/tmp/http-ui.pid)
node test-ui.mjs
node test-layout.mjs
kill $(cat /tmp/http-ui.pid)
node --test frontend-regression.test.mjs
```

真实软件界面触发（React → HTTP → 真实 Api/EventBus/JobRunner/AppController，mock 蓝奏）：

```bash
cd /home/admin/111/pulses-swap-web
node src/pulses_web/web/test-business-flow.mjs
node src/pulses_web/web/test-theme-flow.mjs
node src/pulses_web/web/test-upload-guard.mjs
node src/pulses_web/web/test-minimal-mode.mjs
```

真实蓝奏账号验收（可选，需要仓库外的本机凭据 `/home/admin/111/.secrets/lanzou.json`，权限 600）：

```bash
node src/pulses_web/web/test-real-batch.mjs
```

- 凭据不要提交、打印、写进日志或交付说明；仓库内测试使用合成账号。
- 真实账号测试只在 `/PulsesSwap/_pulses_ui_test_*` 下创建、上传并清理临时内容；**不要修改真实云盘原有文件**，不要频繁登录。
- 新机器若没有 `/home/admin/.cache/ms-playwright/chromium-1194/chrome-linux/chrome`，执行 `npx playwright install chromium` 或设置 `PLAYWRIGHT_CHROMIUM_EXECUTABLE`。

## 4. 构建与 CI

- 工作流：`.github/workflows/build-web.yml`。
- 推送标签（如 `v3.4.7`）触发 Windows 安装器/绿色版、Linux 包、源码包与 Release；CI 同时跑 Python、UI。
- 3.4.6 CI：run `49809582049`，windows / linux / ui / release 全部成功。
- 当前仓库的 git 身份和推送凭据存放在本机环境，不在仓库内；新会话沿用本机/用户自己的 Git 凭据即可。
- 2.x 的旧 `main` 分支不包含 3.x 前端；默认分支已指向 `release/webui-3.2`。`ctk` 相关分支是另一套历史，别合并。

## 5. 关键文件

- 控制器/API：`src/pulses_web/controller.py`、`src/pulses_web/api.py`、`src/pulses_web/events.py`
- 预设/主题/设置核心：`src/pulses/managers.py`、`src/pulses/themes.py`
- 云同步/发布/差异：`src/online/service.py`、`src/online/publisher.py`、`src/online/diff.py`
- 前端：`src/pulses_web/web/src/App.jsx`、`src/pulses_web/web/src/styles.css`
- 真实界面回归：`src/pulses_web/web/test-*.mjs`；桥接服务：`tests/ui_bridge_server.py`
- 主题设计：`docs/3.4-theme-packs-plan.md`、`docs/3.4.5-minimal-mode.md`、`docs/3.4.6-visual-refinement.md`
- 3.4.6 截图（仓库内）：`docs/web-ui/verification/3.4.6/`

## 6. 已知边界（不要误当 bug）

- 蓝奏没有单请求多文件 API；批量上传是“一次操作、一次登录、一次目录解析、受控逐文件重试”。
- 主题包允许重叠，应用时并集去重；不支持嵌套主题、独立版本号、独立分享链接。
- 极简模式切换本身不移动文件，下一次点击预设组/一键更新时才完整替换。
- 主色/状态色对比度（3.4.6 计算值）：白字玩家主色 5.44、开发者主色 6.05、次色白底 6.53、muted 白底 5.07；深色日志底 `#1D2A28` 上 INFO/WARN/ERROR 为 7.66/9.12/7.62。
