# 脚本调用与退出码约定（scripts.md）

> 本文件是 [SKILL.md](../SKILL.md) 的脚本细节。所有脚本位于 `<skill_dir>/scripts/`（`<skill_dir>` 为当前 Skill 目录，常见 `~/.agents/skills/pi-codex-orchestrator` 或 `~/.gemini/config/skills/pi-codex-orchestrator`），通过相对位置互相发现，可整目录分发。

---

## 1. `run-pi-loop.sh`：单功能自动闭环（模式 A / C 内部）

在本地单次调用中串联 `exec → 独立 verify → 失败自动升档返修（≤2 轮）`，日志自动落盘 `$TMPDIR`（或 `--log-dir`），绝不污染代码仓：

```bash
<skill_dir>/scripts/run-pi-loop.sh \
  --exec-prompt-file "/tmp/task1-exec.txt" \
  --verify-prompt-file "/tmp/task1-verify.txt" \
  --thinking medium --verify-thinking high --max-repairs 2 \
  --transient-retries 1 --step-timeout 600 \
  --cwd "/path/to/isolated-worktree"
```

关键特性与退出码：

- `--max-thinking <level>`（**默认 `high` 升档硬封顶**）：限制自动返修升档上限（如 `medium → high → high`），彻底杜绝因环境/命令小错一路飙到 `xhigh → max` 空烧 30 分钟；仅 🔴 核心算法攻坚显式传 `--max-thinking xhigh`（若初始 `--thinking` 已高于默认上限则自动对齐不降档）。
- `--max-repairs` 标准上限 `2`（仅允许 `0|1|2`，超限报错退出）；配合 `--converging-extra-repair <0|1>`（默认 `1`）启用 **`2+1` 单调收敛弹性锁**：当 `MAX_REPAIRS=2` 且 `Round 2` 返回 `VERDICT: FAIL`（无 `STATUS: BLOCKED`、未命中同因打转/超白名单/业务歧义关键字、且带明确 `file:line` 锚点的阻断缺陷数呈单调收敛剩 `≤2` 项）时，自动放行唯一 1 次 `Round 3` 收敛微修，仍不过则硬熔断退出。
- 可选 `--post-exec-cmd "<shell_cmd>"`（**改测分离防 600s/900s 单步超时**）：多文件/大组件任务设 `--exec-role exec-edit` 让 `pi` 纯改码快速退出后，由脚本在本地确定性执行 `type-check` 与定向单测；若命令非零退出且未满返修上限，直接跳过耗时 `verify` 并将本地报错日志喂给下一轮返修，省时且防单步超时强杀。
- 每次 `exec`（及可选 `--post-exec-cmd`）正常完成后，强制调用全新无状态 `run-pi.sh --role verify`；`Round r >= 1` 自动拼装的复验 prompt 强制注入**锁定球门硬约束**、**严禁把白名单内普通缺陷误打 `STATUS: BLOCKED`** 与前序真实 `verify` 日志原文。
- **单步瞬态网络与上游假死自愈（防脏重入 & 告别 900s 傻等）**：`run-pi.sh` 默认内置 `--stall-timeout 240`（仅当 `pi` 无活跃本地工具子进程且 `.jsonl` 会话连续 240s 零字节增长时判定上游连接假死，输出 `UPSTREAM_STALL_TIMEOUT` 退出码 `75`，对正常跑本地 `jest`/`tsc` 的长任务零误杀）；配合 `--transient-retries <0|1|2>`（默认 `1`，`--retry-backoff` 默认 `3.0` 秒），在遇 `UPSTREAM_STALL_TIMEOUT` / `Request was aborted` / `ECONNRESET` / TLS 断连 / `429` / `502~504` 时自动退避重连（`verify` 原地重试；`exec` 仅零改动时重试防脏工作区重入）。
- **单步超时**：可选 `--step-timeout <sec>`（默认 `0` 禁用），按进程组超时终止并输出 `FINAL_STATUS: EXEC_TIMEOUT` / `VERIFY_TIMEOUT`（返回码 `2`）。
- 任一方输出独立行 `STATUS: BLOCKED` 立即中止（返回码 `2`，`FINAL_STATUS: BLOCKED_BY_EXECUTOR` / `BLOCKED_BY_VERIFIER`，阻断优先于退出码）。
- 任一方无阻断标记却非零退出，或 `verify` 未输出合法判词（最后一个非空白行必须严格为 `VERDICT: PASS` / `VERDICT: FAIL`，容忍末尾空行，禁止判词后跟非空文本或出现冲突判词），立即中止（返回码 `2`，`FINAL_STATUS: EXEC_ERROR` / `VERIFY_ERROR` / `EXEC_TIMEOUT` / `VERIFY_TIMEOUT` / `INVALID_VERDICT`）。
- 返回码 `0` = `FINAL_STATUS: VERDICT_PASS`；返回码 `1` = 返修达上限仍失败（`FINAL_STATUS: VERDICT_FAIL_MAX_REPAIRS`）。
- **职责边界**：脚本机械保证「≤2 轮、仓外日志、`exec` 后必调独立 `verify`、识别 `STATUS: BLOCKED` 与非零异常即中止」；语义阻断（超白名单、受保护冲突、业务歧义、同因打转、环境硬阻断）由模板 B/C/D 要求 `exec`/`verify` 输出独立行 `STATUS: BLOCKED` 交脚本拦截。
- 调试：`--dry-run` 预览升档路径与命令；`--help` 查看完整选项。

---

## 2. `run-pi.sh`：单步原子调用（critique 调研 / 模式 D 验收 / 模块终验 / L1 微调）

```bash
<skill_dir>/scripts/run-pi.sh \
  --role verify --thinking high --cwd "/path/to/isolated-worktree" <<'EOF'
<验收清单与核查要求>
EOF
```

- `--prompt-file <path>` 从文件读入；`--stall-timeout <sec>`（默认 `240`，环境变量 `PI_ORCH_STALL_TIMEOUT`，传 `0` 禁用）自动检测并切断无本地子进程的上游 HTTP 假死流；`--dry-run` 预览命令；`--help` 查看全部参数。
- 默认开启隔离会话与额度账本落盘（`~/.pi/agent/pi-skill-ledger.jsonl`，可用同目录 `pi-quota-report.py` 查询消耗统计；设 `PI_ORCH_NO_SESSION=1` 可关闭会话落盘），同时强制 `--no-mcp --no-extensions --no-skills --no-context-files` 纯净运行，避免输入越过 `272K` 高阶计费阈值并提速。
- **模块终验返修必须分步调用本脚本累计轮次**，禁止改调 `run-pi-loop.sh` 重置计数。

### 等价原生 CLI

若直接调用原生 `pi`，必须显式带纯净隔离参数：

```bash
pi --provider openai-codex --model gpt-6.2-sol --thinking <level> \
  --no-session --no-mcp --no-extensions --no-skills --no-context-files \
  --tools <role_tools> -p "$PROMPT"
```

---

## 3. `run-pi-swarm.sh`：Wave 并发蜂群（模式 C）

内部零依赖调用同目录 `run-pi-swarm.py`，完全自包含，不依赖外部 Swarm 插件、零额外主控额度：

```bash
<skill_dir>/scripts/run-pi-swarm.sh \
  --manifest "/tmp/wave1-manifest.json" \
  --repo "/path/to/target-git-repo" \
  --base HEAD \
  --concurrency 2 \
  --stagger 3.0 \
  --task-timeout 900 \
  --bootstrap-cmd 'ln -sfn "$PI_SWARM_REPO_ROOT/node_modules" "$PI_SWARM_WORKTREE/node_modules"'
```

- **并发、升档封顶与防假死**：`--concurrency` 默认 `2`（允许 `1..4`），`--stagger` 默认 `3.0` 秒错峰；`--max-thinking <level>` 默认 `"high"` 限制返修自动升档上限（亦可在 task 清单设 `"max_thinking": "xhigh"`）；`--stall-timeout <sec>` 透传上游假死看门狗秒数（默认 `run-pi.sh` 内置 `240s`）；`--task-timeout <sec>` 与 `--step-timeout <sec>` 分别控制整任务和单步进程组超时；`--transient-retries <0..2>`（默认 `1`，配合 `--retry-backoff` 默认 `3.0` 秒）透传给 `run-pi-loop.sh` 执行单步安全瞬态重试；任务未指定 `verify_thinking` 时默认 `"high"` 止磨（写 `"auto"` 时恢复自动跟随 `exec` 升档）。
- **启动前静态防撞与车道切单硬上限**：校验 `id` 唯一、Prompt 非空、手动 `cwd` 互斥；默认启用 `--max-whitelist-files auto` 按风险车道机械拦截胖任务（`lane="red"` `≤4` 文件、`lane="yellow"` 或默认 `≤6` 文件、`lane="green"` `≤10` 文件；特殊耦合单需显式传 `"allow_large_whitelist": true` 或 `--max-whitelist-files 0`），并支持 task 级 `"post_exec_cmd"` 与 `"converging_extra_repair"`（默认 `1`）；同一 Git 仓（按 `git-common-dir` 分组）或非 Git 工作区内，规范化 `whitelist` 出现**完全相同或父子包含**（如 `src/a` 与 `src/a/x.ts`）即拒绝启动。
- **自动 worktree 与依赖引导**：未传 `cwd` 时在仓外 `<log_dir>/worktrees/<task_id>`（或 `--worktree-root`）拉出独立分支 `pi-swarm/<wave_id>/<task_id>-...`；可选 `--bootstrap-cmd` 注入 `PI_SWARM_REPO_ROOT` / `PI_SWARM_WORKTREE` / `PI_SWARM_TASK_ID` / `PI_SWARM_BASE_SHA` 执行只读依赖软链等初始化（先于快照，不误判白名单）。
- **执行后白名单二次复核**：记录引导后的 `HEAD` 与工作区文件 sha256 快照，跑完后核对已提交（`pre_head..HEAD`）及工作区变更/重命名路径，触及白名单外文件即**强制覆盖为 `WHITELIST_VIOLATION`**。
- **仓外看板与收口边界**：实时原子写入 `$TMPDIR/pi-swarm.XXXXXX/board.md` 与 `summary.json`（校验在仓外与 Skill 目录外）；**绝不自动 `git merge` / `git push` / `git reset --hard` / 删除 worktree**，保留全部 worktree 供主控逐分支审 diff。
- **早阻断即时告警**：任务运行、通过或遇 `BLOCKED` / `WHITELIST_VIOLATION` / `TIMEOUT` / `ERROR` / `BOOTSTRAP_ERROR` 时即时向 stderr 输出 `[pi-swarm] RUNNING` / `DONE` / `ALERT`（`BLOCKED` 另附至多 3 行 `[pi-swarm] ALERT_DETAIL`），不中断同 Wave 其他独立任务。
- **退出码**：`0` = `SWARM_STATUS: ALL_PASS`；`1` = 无阻断/越界但有任务达返修上限仍失败（`HAS_FAIL`）；`2` = 存在 `BLOCKED` / `WHITELIST_VIOLATION` / `TIMEOUT` / `ERROR` / `BOOTSTRAP_ERROR`（`HAS_BLOCKED_OR_ERROR`）。
- `--dry-run` 只做全部校验与防撞检测，不建目录、不跑任务。

---

## 4. `run-pi-queue.sh`：流水线异步队列托管（模式 Q，支持 Shadow Verify + 集中消单）

在**同一个隔离 worktree** 中推进有依赖的多个任务，默认启用**后台只读影子 worktree 异步复核 + 待修账单集中消单**（`--verify-mode auto`），主控交接一次即可：

```bash
<skill_dir>/scripts/run-pi-queue.sh \
  --manifest "/tmp/batch1/queue-manifest.json" \
  --verify-mode auto \
  --transient-retries 1 \
  --task-timeout 1800
# 强制全任务异步影子复核或退回传统逐任务同步阻塞模式：
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --verify-mode shadow
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --verify-mode sync
# 挂起处理后从断点续跑（支持任务 ID，或单独续跑模块终验）：
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --start-from task-2
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --only-final-verify
```

- **启动前检查与车道切单硬上限**：`cwd` 必须是 git 工作树、处于具名分支且不是 `main` / `master`（确需时用 `--allow-branch <name>` 显式放行）；已跟踪文件不得有修改或暂存；默认启用 `--max-whitelist-files auto` 按 `lane` 机械拦截胖切单（`red` `≤4`、`yellow`/默认 `≤6`、`green` `≤10`）；已存在的未跟踪文件（如 `node_modules` 软链）只记录、永不暂存；`--log-dir` 不得位于仓库、`cwd` 或 Skill 目录内。
- **三种验证门禁模式（`--verify-mode auto|shadow|sync` 及任务级 `"gate": "auto|shadow|sync"`）**：
  - `auto`（默认）：单任务队列或 `--no-commit` 自动用 `sync`；多任务队列中，**`lane="red"` 且有下游任务依赖的核心底座任务**自动用 `sync`（审过再放下游防滚雪球），其余所有任务（`yellow`/`green` 及末端无下游任务）自动用 `shadow`；
  - `shadow`（流水线异步影子复核）：主线执行 `run-pi.sh --role <exec_role>` → 本地跑秒级 `"post_exec_cmd"` 机械门禁（若红灯自动触发 1 次内联快速自修，绝不带编译错误提交）→ 白名单机械复核 → 显式 `git add -- <paths>` 本地提交 `Ck` → **主线 0 等待直接跑下一任务**。与此同时，后台线程在 `<log_dir>/shadow-worktree` 维护一个**常驻只读 detached 影子 worktree**（自动扫描克隆源工作区 `maxdepth<=4` 的全部软链，`0.1s` 切至 `Ck`，与主线物理隔离零踩 `dist/`；队列结束自动 `git worktree remove --force` 清理），并发运行无状态 `run-pi.sh --role verify` 精审 `Ck` 小 diff：
    - `VERDICT: PASS`：直接归档 `PASS`；
    - `VERDICT: FAIL` + `SEVERITY: LOCAL_DEFECT`（局部边界/单测瑕疵）：记入**待修账单（Fix Ledger）**不打断主线，待主线全部完成后启动 **`BATCH_REPAIR` 集中消单循环**（合并待修任务白名单一次性打包修复 → `post_exec_cmd` 校验 → 影子 worktree 锁定球门复验，支持标准 `≤2` 轮 + `2+1` 单调收敛微修）；
    - `VERDICT: FAIL` + `SEVERITY: CONTRACT_BREAKING`（契约/核心口径错误且存在下游依赖）或 `STATUS: BLOCKED` / 越界写文件：立即向主线子进程发送中断信号紧急止损挂起（绝不执行 `git reset --hard` / `git clean`）；
  - `sync`（传统逐任务阻塞模式）：逐任务调用 `run-pi-loop.sh`（默认 `--verify-thinking high`、`--converging-extra-repair 1`），`PASS` 后再启动下一任务。
- **自动提交**：只对「本任务实际改动且在白名单内」的路径执行显式 `git add -- <paths>`（**从不使用 `git add -A` / `git add .`**），再核对暂存区全部在白名单内后本地提交 `pi-queue(<queue_id>): <title> [<id>]`（集中消单提交为 `batch-ledger-repair r<N>`）。`--no-commit` 仅允许单任务清单。
- **遇非 `PASS` 即停与干净工作区软隔离续跑**：默认遇 `BLOCKED` / `FAIL_MAX_REPAIRS` / `WHITELIST_VIOLATION` / `TIMEOUT` / `ERROR` 立即冻结后续任务；**唯一无损例外**：若失败任务未在工作区留下任何脏改动（工作区仍完全干净），且后续存在显式声明 `"depends_on"`（不依赖未通过任务）且 `whitelist` 零重叠的独立任务，脚本会自动先跑完并提交独立任务再统一挂起，避免独立任务陪葬（一旦工作区有脏改动则绝不私自清退，直接原地冻结并提示 `--start-from <id>`）。
- **可选阶段收口终验**：清单中 `final_verify`（配合 `--max-thinking` 默认 `"high"` 及可选 `--stall-timeout`）会在全部任务通过后调用 `run-pi.sh --role verify`（`thinking` 默认 `high`），解析合法判词与 `STATUS: BLOCKED`，并对比 `final_verify` 前后 git 快照同时拦截已跟踪修改与新增未跟踪文件写入（预置未跟踪软链不误报）；亦支持 `final_verify` 瞬态网络重试与 `--only-final-verify`（等价 `--start-from final_verify`）单独续跑；模块返修不自动进行，交主控按规则处理。
- **输出**：仓外 `board.md` / `summary.json`（含 `base_head`、每任务提交号与改动清单）；stdout 末行 `QUEUE_STATUS`。
- **退出码**：`0` = `ALL_PASS`（含终验通过）；`1` = `HAS_FAIL`（达返修上限或终验 `FAIL`）；`2` = `HAS_BLOCKED_OR_ERROR`。
- **边界**：只做本地提交，绝不 `push` / `merge` / `reset` / `clean`；`--dry-run` 只做全部校验并打印计划。

---

## 5. 环境前置与分发

- 本机需有 `pi` CLI 且已登录 `openai-codex`，以及 `git` 与 `python3`。
- 分发给他人时只需打包整个 Skill 目录，放到对方 `~/.agents/skills/` 或 `~/.gemini/config/skills/`，无需另装 Swarm。
