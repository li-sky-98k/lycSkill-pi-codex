# `pi-codex-orchestrator`

单目录自包含的 **「薄主控 + 高吞吐流水线」** AI 编码编排 Skill（适用于 Antigravity / Gemini / Claude / 通用 `.agents/skills` 环境）：

- **🟢 前端纯界面 / 样式优化 & 1~2 文件小修补**：**默认主控直接改码（不走 `pi`）**，省去交接与冷启动耗时，3~8 分钟直接刷预览验收；
- **🟡 / 🔴 业务逻辑与 ≥3 文件 / 跨模块改造**：主控聚焦方案四问、Wave 0 共享接口契约冻结与最终 diff 复核，将代码调研、实现、返修与无状态双盲验收自动编排给高速本地 `pi`（默认 `openai-codex/gpt-6.2-sol`）：
  - `scripts/run-pi-swarm.sh`：**无重叠多任务 / 前后端解耦默认首选**（隔离 `git worktree` 并发执行 + 各分支独立 `verify (high)` + 零冲突合流轻量收口）；
  - `scripts/run-pi-queue.sh`：**强依赖链路流水线托管**（默认 `--verify-mode auto`：🔴 核心底座同步卡点，常规任务过秒级机械门禁即本地 commit 推进下一步 + 后台常驻只读影子 worktree 并发精审小 diff + 局部瑕疵收口 1 轮集中消单）；
  - `scripts/run-pi-loop.sh`：**单功能自动闭环**（默认 `--max-thinking high` 升档封顶防盲飙 `xhigh/max` 空烧半小时，内置 `2+1` 单调收敛弹性锁）；
  - `scripts/run-pi.sh`：**单步纯净调用底座**（内置 `--stall-timeout 240` 上游连接假死看门狗自动重连，零误杀本地活跃 `jest`/`tsc` 子孙进程）；
  - `scripts/pi-quota-report.py`：本地 `pi` 调用次数、Token 与额度消耗账本统计工具。

---

## 1. 环境前置

- 已安装 `pi` CLI 并登录 `openai-codex`（`pi` 内执行 `/login`）
- 系统已安装 `git`、`bash` 与 `python3`

---

## 2. 一行安装与后续同步更新

### Antigravity 环境（推荐）
```bash
mkdir -p ~/.gemini/config/skills
git clone https://github.com/li-sky-98k/lycSkill-pi-codex.git ~/.gemini/config/skills/pi-codex-orchestrator
chmod +x ~/.gemini/config/skills/pi-codex-orchestrator/scripts/*
```

### 通用 `.agents/skills` 环境
```bash
mkdir -p ~/.agents/skills
git clone https://github.com/li-sky-98k/lycSkill-pi-codex.git ~/.agents/skills/pi-codex-orchestrator
chmod +x ~/.agents/skills/pi-codex-orchestrator/scripts/*
```

### 后续一键拉取最新升级
```bash
git -C ~/.gemini/config/skills/pi-codex-orchestrator pull
```

> **配套全局规则（可选推荐）**：仓库根目录附带 [`GEMINI.recommended.md`](./GEMINI.recommended.md)（含三车道快慢强制拆包、前端直改不走 `pi`、派单前测试命令 3 秒冒烟预检、整仓全量测试仅在合并主分支前跑唯一 1 次等规则），可按需合并至本机 `~/.gemini/GEMINI.md`。

---

## 3. 安装验活

```bash
D=~/.gemini/config/skills/pi-codex-orchestrator/scripts   # 或 ~/.agents/skills/pi-codex-orchestrator/scripts
$D/run-pi.sh --help && $D/run-pi-loop.sh --help && $D/run-pi-queue.sh --help && $D/run-pi-swarm.sh --help
```

四条命令均正常输出帮助信息即安装成功。

---

## 4. 日常对话使用口令（直接发给 AI）

- **多点 / 前后端联调需求**：
  > 请按最新 `pi-codex-orchestrator` 执行（快慢拆包 + Wave 0 并行 / 异步影子复核），先出方案我拍板一次后整批跑完再找我验收。
- **纯前端 UI / 样式微调（主控直改，3~8 分钟直出）**：
  > 本需求走 🟢快车道主控直改，过完编译和关联单测直接刷预览给我看。
- **核心高危任务强制退回全同步逐任务卡点**：
  > 本批强制使用全同步严控模式（`--verify-mode sync`）。
