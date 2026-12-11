# Pi Worker 与整批交接 Prompt 标准模板

以下模板配合 [run-pi-loop.sh](../scripts/run-pi-loop.sh)、[run-pi.sh](../scripts/run-pi.sh)、[run-pi-queue.sh](../scripts/run-pi-queue.sh) 与 [run-pi-swarm.sh](../scripts/run-pi-swarm.sh) 使用，用于让高速 **`pi` Agent（`openai-codex/gpt-6.2-sol`）** 全面替代原生 Codex 执行、Wave 并发与独立验收；下发前请把 `<...>` 占位符替换为真实路径、基线与白名单（`<skill_dir>` 优先取当前 Skill 目录，常见为 `~/.agents/skills/pi-codex-orchestrator` 或 `~/.gemini/config/skills/pi-codex-orchestrator`）。

---

## 模板 0：`pi-batch`（Gemini → Pi Agent 整批任务一次性交接单）

适用场景：模式 B（需求已 100% 拍板且追求 Gemini 零后续消耗），用于在 T3 顶栏切换到 **`Pi`（`openai-codex/gpt-6.2-sol`）**，或由 Gemini 调用 1 次 `delegate_task(providerInstanceId: "pi", model: "openai-codex/gpt-6.2-sol")`。只传基线、已拍板规则、功能白名单、验收命令与停机边界，**不传整段聊天历史**，全过程由 `Pi` 推进（绝不切回慢速原生 Codex）。

```markdown
请作为本批任务的 Pi Agent 主控兼执行负责人（全程使用 Pi / openai-codex/gpt-6.2-sol，不使用原生 Codex 会话），按以下已拍板方案推进整批 L6 闭环。

## 1. 仓库与隔离基线
- 工作目录（隔离 Worktree / 任务分支）：`<worktree_path>`
- 当前分支与基线提交：`<branch>` @ `<commit>`
- 已知未提交改动（若有，严禁覆盖）：`<无 / 列出具体路径与用途>`

## 2. 已确认业务规则与受保护基线
- 本次明确批准变更的规则与口径：
  <逐条列出已拍板的业务规则、状态流转与计算口径，不留模糊推测>
- 受保护基线（必须保持兼容）：
  <列出不得破坏的既有功能、接口契约、权限边界、历史数据兼容要求>
- 不可逾越红线：
  - 严禁修改各任务文件白名单之外的文件；严禁顺带重构或格式化无关代码。
  - 严禁执行 `git push`、`git reset --hard`、`git clean -fd`、连接/迁移生产库或修改真实/线上数据。

## 3. 整批功能任务清单（按完整可验收功能粒度推进）
- **Task 1：`<可验收功能目标 1>`**（推荐推理档位：`low` / `medium` / `high` / `xhigh` / `max`）
  - 严格文件白名单：`<path/to/file1>`, `<path/to/file2>`, `<path/to/test1>`
  - 实现规格与边界：<具体行为与边界条件>
  - 定向自测点：<核心路径与回归点>
- **Task 2：`<可验收功能目标 2>`**（推荐推理档位：`<level>`）
  - 严格文件白名单：`<path/to/file3>`, `<path/to/test2>`
  - 实现规格与边界：<具体行为与边界条件>
  - 定向自测点：<核心路径与回归点>

## 4. Pi 执行与强制双盲独立验收要求
- **速度与推理档位**：默认使用 **Standard 速度档**（`serviceTier: "default"`，非显式要求不开 Fast 双倍扣额度）；严格按各 Task 推荐推理档位起步，不降智省额度。
- **单功能与模块终验推进方式**：
  - **单功能推进（Task k）**：推荐直接调用 `<skill_dir>/scripts/run-pi-loop.sh`（常见 `~/.agents/skills/pi-codex-orchestrator/scripts/run-pi-loop.sh` 或 `~/.gemini/config/skills/pi-codex-orchestrator/scripts/run-pi-loop.sh`，传入该功能的执行与验收 prompt 文件）；若由当前 `Pi` 会话直接完成白名单改码并分步调用 `run-pi.sh --role verify` 验收，在触发任一轮返修与复验时，**必须将前序轮次（`Round 0..r-1`）全部独立 `verify` 失败报告原文一并附给返修 prompt 与复验 `verify` prompt**（禁止混入改码进程自述），以支撑同根因重复识别。
  - **全队列模块终验（Module Final Verify）**：**必须分步调用 `<skill_dir>/scripts/run-pi.sh`** 对全模块做独立复核并累计模块级返修轮数（上限与单功能一致，默认 `2` 轮，可配置为 `0`/`1`/`2`）；**模块终验首次失败后严禁中途切换回 `run-pi-loop.sh`（避免返修计数从 Round 0 重算）**，且第 `r` 轮（`r >= 1`）模块级返修及复验同样**必须附带前序 `Round 0..r-1` 全部模块级独立 `verify` 失败报告原文（不含任何改码自述）**。
- **双盲独立验收（功能级与模块终验必跑）**：每完成一个可验收功能（Task k）及全队列模块收口时，**必须调用无状态只读 `<skill_dir>/scripts/run-pi.sh --role verify --thinking <high|xhigh|max> --cwd "<worktree_path>"`** 按模板 C 执行实测验收，且必须在 `verify` 退出码为 `0`、无 `STATUS: BLOCKED` 标记下拿到 `VERDICT: PASS`（仅当前环境无本地 `pi` CLI 时，方可降级为另起未参与改码的独立只读 `Pi` 子会话）；**严禁改码进程自测自审冒充独立复核**。
- **自动返修、`2+1` 收敛弹性与熔断**：若独立 `verify` 退出码为 `0` 且返回 `VERDICT: FAIL`，满足「`verify` 退出码为 `0`、无 `STATUS: BLOCKED`、根因位于授权白名单内、无受保护功能冲突、无业务歧义、非同根因重复打转、无环境硬阻断」时，自动递增推理档位执行标准 ≤2 轮返修；若第 2 轮仍 `VERDICT: FAIL`，**仅当同时满足「白名单（或已批 Stage Scope 同模块非公共文件）内、零业务/金额/权限歧义、缺陷数严格单调递减仅剩 ≤2 处尾项、且已有明确文件行号落点」4 项客观收敛条件**时，自动放行**唯一 1 次 `Round 3` 收敛微修**（若同根因打转或 `+1` 轮后仍失败，立即熔断挂起，绝不开第 4 轮）。

## 5. 必跑验证命令、假阻断自愈与 4 类真红线停机边界
- 构建 / 类型检查 / 测试命令：`<typecheck / build / test commands（已适配只读沙箱参数）>`
- **复验轮锁定球门与 3 类假阻断免打扰自愈**（严禁拿纯工程噪音打断用户）：
  - `Round r >= 1` 复验仅核验前序阻断项是否修好、本轮是否引入新破坏或安全/越权回归以及白名单/必跑命令是否通过，严禁移动球门；
  - 预置未跟踪软链/沙箱只读参数噪音（写入本地排除或在 `verify` 声明基线豁免，绝不改仓库 `.gitignore`）、`ECONNRESET`/429/502~504 上游瞬态断连（退避重试 ≤2 次）、以及**本阶段已明确获批 Stage Scope 内**且不触碰受保护旧功能/公共层的配套单测或内部辅助微调，由托管 `Pi` 按 `references/quality-gates.md` Q4 自主自愈并连续推进，不打断用户。
- **4 类真红线立即停机挂起条件**（遇阻塞点必须立即冻结该任务并按模板 E 向用户汇报；仅队列存在与阻塞点完全无依赖且文件/数据流零重叠的已批准独立任务时，可按 `references/quality-gates.md` Q5 先完成独立任务再统一挂起）：
  1. 发现未拍板的业务口径/计价/权限/状态流歧义，或原方案方向不可行需变更；
  2. 必须关联修改本阶段已批 Stage Scope 之外的受保护既有功能、公共组件/样式/接口/存储配置或数据库迁移；
  3. 实质代码缺陷达自动返修上限（默认 `2` 轮，不可突破）仍失败、同根因死循环、无法自愈的环境/依赖硬阻断，或任一环节出现真红线 `STATUS: BLOCKED` / `EXEC_ERROR` / `VERIFY_ERROR` / `INVALID_VERDICT`；
  4. 涉及合并目标主分支、`git push`、部署上线或生产数据操作。
- 全部通过后的最终交付：必须实跑 `git status --short`、`git diff --stat` 并逐行审阅实际 `git diff`（核验具体变更内容、白名单范围与无回归）确认工作区干净后，再向用户一次性汇报（最多标记至 **「独立复核通过，待业务验收」**，并附安全可用的代码回退方式）。
```

---

## 模板 A：`critique`（新方案/改方向「四问」代码库交叉挑刺）

适用档位：常规方案选 `high`；跨模块状态机、历史兼容或架构调整选 `xhigh` / `max`。

```markdown
你是独立技术与方案评审专家（只读模式，严禁修改任何文件）。
当前工作目录：`<worktree_path>`（基线分支：`<branch>` @ `<commit>`）。

## 待评审方案 / 变更方向
<粘贴完整方案要点、目标变更或外部文档摘要>

## 核查要求
请先结合仓库真实代码、接口、数据模型与测试现状完成事实核查（严禁凭空猜测），然后严格围绕以下四问输出结构化评审意见，并在每条结论后附带引用到的具体文件路径或符号：

1. **方案整体评估（这个方案怎么样）**：核心思路、与当前基线的契合度、主要优缺点。
2. **可行性核查（是否可行）**：核查流程、状态流、接口契约、数据口径、权限边界及历史数据兼容性是否存在阻断性硬伤；明确区分「已查证事实」与「待验证假设」。
3. **增补与修正建议（是否有需要新增或修改的地方）**：指出遗漏边界场景、对已验收功能的回归风险，并给出可直接落地的增补/修改项。
4. **更优方案比选（是否有更好的方案）**：给出至少一种更简洁、低成本或低风险的替代方案与明确推荐（若当前方案已综合最优，请直接说明依据）。
```

---

## 模板 B：`exec` / `exec-edit`（白名单受控实现 + 定向自测）

本模板是 [run-pi-loop.sh](../scripts/run-pi-loop.sh)（`--exec-prompt-file`）与 [run-pi.sh](../scripts/run-pi.sh) 的主力执行合同模板。下发前主控应已完成**关联单测与路由/`KeepAlive` 落点白名单预检**；若白名单包含 `>1,000` 行大文件，必须同时写明目标函数名与精确行号锚点，避免 `pi` 冷启动盲翻全文件。

适用档位：L1 `low` / L2 `medium` / L3 `high` / L4 `xhigh` / L5 `max`。

```markdown
你是本次任务的执行工程师（pi Executor），请严格在隔离工作区内按规格完成实现。

## 工作区与基线
- 工作目录：`<worktree_path>`
- 当前分支与基线：`<branch>` @ `<commit>`

## 严格文件白名单（严禁修改、重命名或创建白名单之外的任何文件）
1. `<path/to/file1>`（若 >1,000 行，注明目标函数与精确行号区间：`<symbol @ Lxxx-Lyyy>`）
2. `<path/to/file2>`
3. `<path/to/test_file>`（如需新增或更新回归测试；已预检关联旧断言）

## 红线约束
- 保护已验收功能：除本次需求明确要求改变的行为外，原有接口、权限、数据口径与历史行为必须保持兼容；只做最小必要改动，不顺带重构或格式化无关代码。
- 严禁执行 `git push`、`git reset --hard`、`git clean -fd` 或连接/修改任何生产环境数据。
- 若发现白名单外文件必须修改、存在无法按规格兼容的受保护功能冲突、出现业务口径歧义、遇到无法自愈的环境硬阻断，或与前序尝试属同一根因重复打转无法突破，请立即停止修改、保持工作区干净并如实汇报原因（不要擅自扩大修改范围或猜测拍板），并在输出最后一行单独输出：`STATUS: BLOCKED`。

## 实现规格与验收点
<逐条列出具体的改动要求、边界处理与预期行为>

## 完成后必跑验证（仅限 `exec` 角色；`exec-edit` 请跳过命令执行）
1. `<主控已 3 秒冒烟预检通过的当前单个/直接目标单测命令（<15s，如 cd merchant-platform/backend && npx jest path/to/target.spec.ts --no-cache --runInBand）>`（**严禁在 `exec` 阶段跑全仓全量测试套件或全量打包**！）
2. `<轻量 type-check 命令>`（如定向测试依赖跨包编译产物 `dist/`，仅补充跑该必要子包构建）
3. `git diff --check` 与 `git status --short`（确认无白名单外改动且无空白/冲突标记）

完成后请按「修改文件清单 / 关键改动说明 / 自测命令与真实输出 / 遗留风险」简洁汇报（若未完成并触发阻断，最后一行必须单独输出 `STATUS: BLOCKED`）。
```

---

## 模板 C：`verify`（零改码独立门禁验收）

本模板配合 [run-pi-loop.sh](../scripts/run-pi-loop.sh)（`--verify-prompt-file`）与 [run-pi.sh](../scripts/run-pi.sh)（`--role verify`）使用，同时适用于 **模式 D（主控高速改码后的强制异构双盲验收）**。

适用档位：
- **单功能与日常阶段合流验收**：常规统一显式指定 `high`（`--verify-thinking high` / `--thinking high`）；仅核心计价/权限/RLS/并发事务疑难攻坚才显式升至 `xhigh`；
- **纯前端 UI / 样式批量任务收口验收**：凡不涉后端/计价/权限/核心状态机的纯前端样式与布局改造，收口终验**封顶使用 `high`（严禁开 `xhigh` / `max`）**，且全量构建/测试仅在此步跑 1 次；
- **最终合并主分支 / 发版前终极门禁**：跑**唯一 1 次**整仓全量构建与数千用例全量测试套件（常规 `high`，核心发版可按需 `xhigh`，严禁同一会话重复跑多遍全量套件）。
（注：若为返修后的第 `r >= 1` 轮复验且未通过 `run-pi-loop.sh` 自动拼装，调用方须在提示末尾完整附上 `Round 0..r-1` 全部独立 `verify` 失败报告原文，严禁混入任何 `exec` 或主控改码自述，供本轮实测后比对是否同因打转。另请在测试命令中直接给出项目已确认的只读命令参数，如无写入临时配置的 Vitest/Jest 参数，避免只读沙箱试错浪费耗时。）

```markdown
你是独立的 QA Verifier（只读核验，严禁修改或创建任何源码、配置或测试文件）。
当前工作目录：`<worktree_path>`（待验收提交：`<branch>` @ `<commit>`）。

## 预期变更白名单与定位锚点
<列出本次允许发生变更的文件列表；对 >1,000 行大文件附上目标函数与行号锚点>
- 基线已豁免的预置未跟踪项（如隔离 worktree 预置 `node_modules` 软链；若主控已写入 `.git/info/exclude` 可填“无”）：`<无 / 列出预置软链路径>`

## 必查核验项（请逐项在当前工作目录实际执行并如实汇报命令与原始统计结果）
1. Git 白名单与格式核验：
   - 运行 `git status --short` 与 `git diff --stat <base_commit>..HEAD`（或工作区 diff）
   - 运行 `git diff --check`（必须退出码 0）
   - 确认所有新增/修改/暂存文件均在预期白名单内（注：上方显式列出的「基线已豁免预置未跟踪软链」若未被暂存且未改动跟踪文件，属隔离环境常态，**严禁仅因此误判 `STATUS: BLOCKED` 或 `VERDICT: FAIL`**）。
2. 构建、类型检查与 Lint 门禁：
   - **功能级 `verify`**：跑 `<全仓 type-check / lint 命令>`（仅当定向测试依赖跨包 `dist/`、或改动本身为构建配置、或单任务直接独立交付不经模块终验时才跑对应构建）。
   - **模块级 / 独立交付终验**：**必须**强制实跑 `<全量构建命令>` 与 `<全仓 type-check>`。
3. 测试与核心回归门禁：
   - **功能级 `verify`**：跑 `<受影响定向单测命令（已适配只读沙箱参数）>`（若涉及公共组件/共享 Service/类型/权限/Schema，强制扩大到受影响调用方单测）。
   - **模块级 / 独立交付终验**：**必须**强制实跑 `<全量测试套件与跨模块回归命令>`。
   - 检查是否存在被跳过（skipped）或被削弱断言掩盖的失败用例。
4. 规格与回归点逐条抽检：
   - <列出需对照代码核实的业务边界、权限、兼容或 UI 约束>

## 判词分级与输出要求
- 不得凭猜测补全未打印的数字或日志；未执行项明确标为「未验证」。
- **功能级判词分级（防跨文件架构债与主观视觉偏好误伤）**：聚焦本任务规格、白名单内边界正确性与定向/调用方零回归；若发现**超出当前白名单的跨模块/全局架构优化建议**（且不导致本任务核心功能失效、安全/权限漏洞或受保护基线破坏），或**纯前端 UI/样式任务中的非规格主观视觉/微交互偏好**，请写入报告的「遗留风险与跨模块建议」供主控统筹或交用户浏览器预览验收，**不得仅因此输出 `STATUS: BLOCKED` 或 `VERDICT: FAIL`**。
- **复验轮（`Round r >= 1`）锁定球门硬约束**：`Round 0` 首轮验收可全面深挖真实缺陷一次报全；若本轮为返修后的复验轮（`Round r >= 1`，含模式 A/C/D 与模块复验，且通常附有前序失败报告原文），验收范围**严格锁定**为：① 前序轮次已列出的阻断项是否彻底修好、② 本轮修补本身是否引入新功能破坏或安全/越权回归、③ 白名单/格式与必跑命令是否通过。若复验轮又想到与前序缺陷无关、且非本轮改动新引入的极端假设性边缘设想（如缺关键字段的畸形后端响应、多重异常叠加等），**一律写入「遗留风险与跨模块建议」，严禁在复验轮移动球门继续输出 `VERDICT: FAIL` 或 `STATUS: BLOCKED`**。
- **严禁误打 `STATUS: BLOCKED`（防废掉自动返修）**：凡完全位于当前授权白名单内、业务规格明确且可由代码/测试直接修复的实现缺陷或遗漏并列参数/边界尾项，**只准输出 `VERDICT: FAIL`，绝对禁止输出 `STATUS: BLOCKED`**！
- 给出简明结构化核验报告（每个阻断缺陷必须标明 `文件路径:行号` 锚点）；**仅当**判定失败根因确实属于「必须修改白名单外文件、受保护功能冲突、未拍板业务口径歧义、无法自愈的环境硬阻断、或与前序轮次完全同一代码根因原地打转零推进（真死循环）」时，才在倒数第二行单独输出：`STATUS: BLOCKED`。
- 最后一行必须单独起一行明确输出：`VERDICT: PASS` 或 `VERDICT: FAIL`。
```

---

## 模板 D：`exec` 定向返修（`verify` 未通过后的最小范围修复，限 ≤ 2 轮）

适用档位：在**上一轮实际执行** `--thinking` 档位基础上**逐轮上调一档**（`off → low → medium → high → xhigh → max`，已在 `max` 时维持 `max`；使用 `run-pi-loop.sh` 时脚本会自动附上全部前序独立 `verify` 报告并逐轮升档）。

```markdown
你是本次任务的定向返修工程师（pi Executor），正在执行 L6 循环内的第 <当前轮>/<上限 1 或 2> 轮自动返修。

## 工作区与基线
- 工作目录：`<worktree_path>`
- 当前分支与基线：`<branch>` @ `<commit>`
- 前序各轮独立 Verifier 失败报告原文（来自 Round 0..r-1 独立 `verify` 输出全文，严禁删节为摘要且严禁混入任何改码进程 `exec` 自述，用于定位根因与判定是否同因打转）：
  <逐轮完整附上 Round 0..r-1 独立 Verify 失败报告原文>

## 严格文件白名单（仅限修复该缺陷必需的文件；如需扩大请立即停止并上报）
1. `<path/to/file1>`
2. `<path/to/test_file>`

## 最小整改要求
1. <仅针对上述失败根因的精准修补，严禁借机重构或修改已通过的既有逻辑>
2. <补充或确认对应回归用例>

## 完成后必跑验证
1. `<针对本缺陷及受影响路径的定向验证命令>`
2. `git diff --check` 与 `git status --short`

完成后请简明回报「修复根因 / 实际改动 / 定向验证输出 / 是否具备重新验收条件」；若发现需修改白名单外文件、涉受保护功能冲突、存在业务歧义、遇环境硬阻断或与前序轮次同因重复打转，立即停止修改并在最后一行单独输出：`STATUS: BLOCKED`。
```

---

## 模板 E：L6 循环进度账本与 `⚠️ L6 挂起待拍板` 汇报模板（主控自用）

本模板适用于模式 A / C / D 下的 Gemini 主控及模式 B 下托管整批任务的 `Pi` 主控。

### 1. 主控循环状态账本（建议在任务执行间隙维护）

| 任务编号 | 任务目标 | 难度 / 推理档 | `pi` 闭环执行状态 | 独立 `verify` 结论 | 当前基线 / 日志位置 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Task 1 | `<目标>` | L2 / `medium` | 已完成（Round 0） | `VERDICT: PASS` | `<branch>@<sha>` |
| Task 2 | `<目标>` | L3 / `high` | 返修 1/2（升档 `xhigh`） | 待核验 | `<worktree>` / `<log_dir>` |
| Task 3 | `<目标>` | L3 / `high` | 待推进 | - | 依赖 Task 2 |

### 2. 标准挂起汇报模板（仅命中 4 类真红线时输出，严禁假挂起打断用户）

> **挂起前强制自检（防一步一确认）**：根据 [quality-gates.md](./quality-gates.md) Q4，以下 3 类纯工程假阻断**必须由主控内部自愈续跑，严禁输出本模板打扰用户**：① 隔离 worktree 预置未跟踪软链（如 `node_modules`）或只读沙箱命令参数引起的误报（写本地 `.git/info/exclude` 或在模板 C 声明基线豁免后复验/放行）；② `ECONNRESET` / TLS 断连 / `429` / `502~504` 等上游网络瞬断（自动退避重试 ≤2 次；模块终验连续长响应断连可降一档 `high` 独立终验 + 本地全量构建/测试兜底并在最终交付披露）；③ **立项已获批「阶段总范围（Stage Scope）」内**的同模块配套单测或紧邻内部文件微调（只要绝不触及 Stage Scope 外的受保护旧功能、公共组件/样式/接口/存储或迁移，直接并入子白名单续跑，不重复审批）。
> **模式 D 同等强制熔断**：模式 D 单功能实质缺陷返修同样严格累计（`Round 0` 失败最多自动返修 `Round 1`、`Round 2`），满 2 轮仍 `VERDICT: FAIL` 或命中 Q4 四类真红线时**必须立即按本模板挂起汇报**；**严禁主控通过手动重命名轮次（如 `r3`/`r4`/`r5`…）绕过上限继续私自循环**。

```markdown
### ⚠️ L6 挂起：待人工拍板 / 解除阻断

1. **已完成账本与当前干净基线**：
   - 已通过独立验收：<列出 Task 列表与关键验证结论，已验收任务后续不重跑>
   - 当前分支 / Worktree / Commit：`<branch>` / `<path>` / `<sha>`
2. **当前阻塞点（Task <编号>）**：
   - 类型：`业务规则不明确` / `强阻断（环境、冲突、同因打转或 STATUS: BLOCKED）` / `返修达上限熔断（默认 2 轮，可按 --max-repairs 设为 0/1/2）` / `需授权越界操作`
   - 已查证事实与日志路径：<客观事实、报错或冲突文件与行号、对应 `log_dir`>
3. **可选方案与建议**（如涉及方案变更附四问评估）：
   - **方案 A（推荐）**：<内容、收益、风险与回归影响>
   - **方案 B**：<内容、收益与代价>
4. **待您确认与恢复断点**：
   - 请拍板：<清晰列出需用户回答的 1~2 个具体决定>
   - 批准后恢复位置：从 `Task <编号>` 的 `<具体步骤>` 继续自动循环推进。
```

---

## 模板 F：`wave-manifest.json` 并发波次清单与 Wave 0 共享接口契约（模式 C 必用）

适用场景：存在 ≥2 个**互无前后依赖、文件白名单零重叠**的独立功能时，配合 [run-pi-swarm.sh](../scripts/run-pi-swarm.sh) 执行并发波次。

### 1. Wave 0 共享接口契约模板（并发前冻结，各并发 Task 只读引用）

```markdown
## Wave 0 共享接口契约（冻结只读基线，并发 Task 严禁擅改）

- **契约生效范围**：Wave `<wave_id>` 全波次并发任务（`task-1`, `task-2`, ...）
- **共享文件与位置**（若涉及既有共享定义，请已提交至 `<base_sha>`，本波次只读不改）：
  - `<path/to/shared-types-or-api-spec>`
- **冻结接口签名 / 请求响应字段 / 状态枚举**：
  1. 接口/函数签名：`<exact signature / route / method>`
  2. 入参与出参字段口径：`<field_name: type — semantic / nullable / rounding>`
  3. 错误码与兼容约定：`<error code / legacy fallback>`
- **冲突处理红线**：若任一并发 Task 在实现中发现共享契约需调整，**严禁私自修改共享文件或扩大白名单**，立即停止修改并在末行输出 `STATUS: BLOCKED` 交主控统一裁决。
```

### 2. `wave-manifest.json` 标准清单模板（写入 `$TMPDIR/wave1-manifest.json`）

> 说明：
> - **双维度均匀切单与不降智原则**：同波次任务按「**3~5 个高内聚文件且总源码 ≤ 5,000 行/单**」切分；**严禁把 ≥2 个 `>3,000` 行巨型文件捆进同一个 `pi` 任务**，超大数据量非核心前端大文件优先转 **模式 D（主控高速改码 + 独立 `pi verify`）** 与后端 `pi` 任务并跑；**严禁为凑并发硬撕紧耦合逻辑**，**严禁为提速强压 `--thinking` 思考档位**（复杂状态机/并发/权限坚持 `high`/`xhigh` 起步，单功能 `verify_thinking` 常规显式设 `"high"` 止磨）。
> - **派单前 Q2 三项预检与行号锚点**：派单前主控必先完成 **① 测试命令 3 秒实跑冒烟预检**（确认 `cd <subpkg>` / `--config` 与 `--no-cache` 0 报错）、**② 关联旧测试断言预检**、**③ 跳转/`KeepAlive` 目标页预检**并一步到位纳入白名单（防反复 `BLOCKED` 重跑）；可选 task 级 `"max_thinking": "high" | "xhigh"`（缺省 `"high"` 升档封顶）；`exec_prompt_file` / `verify_prompt_file` 仅引用真实文件路径、函数名+精确行号锚点（`>1,000` 行大文件必附）与 Wave 0 共享契约，且遵守 Q1 分层验证（`exec` 仅跑当前单个测试文件 `<15s`，单分支 `verify` 跑受影响+调用方单测与 `type-check`，合流跑 `build` + 跨分支联调单测，数千用例全量测试仅在合并主分支前跑唯一 1 次）。
> - `whitelist` 为**相对各任务工作目录的相对路径**（自动 worktree 模式即相对于 repo 根；支持单文件或目录前缀，禁止 `/` 开头绝对路径和 `..`）。
> - 同一仓（或共享工作区）内任意两任务的 `whitelist` **严禁存在完全相同或父子包含重叠**，否则启动前将被机械拦截。
> - `exec_prompt_file` 与 `verify_prompt_file` 若写相对路径，将自动相对于本 manifest 文件所在目录解析（建议放 `$TMPDIR`，每份 prompt 内均附上「Wave 0 共享接口契约」只读章节）。
> - **早阻断即时告警**：运行期间可关注 stderr 的实时 `[pi-swarm] ALERT` / `ALERT_DETAIL` 行；任一路触发 `BLOCKED` / 越界 / 异常会立刻报警并落盘 `board.md`，同时不中断同 Wave 其他零依赖任务。

```json
{
  "wave_id": "wave1-feature-parallel",
  "repo": "/path/to/target-git-repo",
  "base": "HEAD",
  "bootstrap_cmd": "if [ -d \"$PI_SWARM_REPO_ROOT/node_modules\" ] && [ ! -e \"$PI_SWARM_WORKTREE/node_modules\" ]; then ln -sfn \"$PI_SWARM_REPO_ROOT/node_modules\" \"$PI_SWARM_WORKTREE/node_modules\"; fi",
  "tasks": [
    {
      "id": "api-pricing",
      "title": "后端报价明细接口与单测",
      "exec_prompt_file": "/tmp/wave1/api-pricing-exec.txt",
      "verify_prompt_file": "/tmp/wave1/api-pricing-verify.txt",
      "thinking": "high",
      "verify_thinking": "high",
      "exec_role": "exec",
      "max_repairs": 2,
      "whitelist": [
        "server/src/routes/pricing.ts",
        "server/src/services/pricing-detail.ts",
        "server/tests/pricing-detail.test.ts"
      ]
    },
    {
      "id": "ui-drawer",
      "title": "前端报价详情抽屉组件与单测",
      "exec_prompt_file": "/tmp/wave1/ui-drawer-exec.txt",
      "verify_prompt_file": "/tmp/wave1/ui-drawer-verify.txt",
      "thinking": "medium",
      "verify_thinking": "high",
      "exec_role": "exec",
      "max_repairs": 2,
      "whitelist": [
        "web/src/components/PricingDrawer.tsx",
        "web/src/components/PricingDrawer.test.tsx"
      ]
    }
  ]
}
```

> 若各任务已手动建好各自隔离 worktree（或运行在多套独立非 Git 目录），可省略顶层 `repo`/`base`/`bootstrap_cmd`，改在每个 task 内传入各自互不相同的 `"cwd": "/path/to/isolated-wt-k"`。

### 3. 标准预演与启动命令

```bash
# 1) 静态预演（校验字段、Prompt 可读性、base commit 与白名单防撞；不创建任何目录或 worktree）
<skill_dir>/scripts/run-pi-swarm.sh \
  --manifest "/tmp/wave1-manifest.json" \
  --concurrency 2 \
  --stagger 3.0 \
  --dry-run

# 2) 正式并发启动（默认 2 路并发、错峰 3s；可选 --task-timeout 900 防止单路无限挂死）
<skill_dir>/scripts/run-pi-swarm.sh \
  --manifest "/tmp/wave1-manifest.json" \
  --concurrency 2 \
  --stagger 3.0 \
  --task-timeout 900
```


---

## 模板 G：`critique` 代码调研清单（薄主控方案阶段，替代主控通读代码）

适用：方案阶段需要了解大量代码、超大文件或调用链时。用 `run-pi.sh --role critique --thinking high --cwd "<repo_or_worktree>" --prompt-file <file>` 执行（只读、无 bash）。主控只读回传结论与必要片段，**不通读超大文件**。

```markdown
你是只读代码调研员（严禁修改任何文件）。工作目录：`<repo_or_worktree>`（基线 `<branch>` @ `<commit>`）。

## 背景（一句话需求）
<本批要实现/修改的目标>

## 调研问题清单（逐条回答，聚焦目标模块目录，禁止无边界盲翻无关大目录导致超时，严禁猜测）
1. <例如：报价单“重新识别”入口在哪些文件/函数？调用链如何到后端？>
2. <🔴 严控车道必答：全入参/全状态分支穷举对照表——目标逻辑共有哪几条并列入口/传参组合（如 `versionId` / `replyId` / 手工填报 / 批量导入）？各自走哪几行校验与落库分支？>
3. <例如：哪些既有测试断言了该接口的状态码或返回字段？>
4. <例如：目标页是否被 KeepAlive 缓存？query 参数在哪个钩子读取？>
5. <例如：改动可能影响的公共组件/共享 Service 及其调用方有哪些？>

## 输出要求（精简，供主控直接定车道与写任务包）
- 每个问题给出：结论 + 证据（`文件:起止行号` + 函数/符号名），不粘贴大段源码；
- 汇总「建议风险车道（🟢/🟡/🔴）及理由」「建议模块级 Stage Scope 与拆单白名单（🟡 ≤6 文件/单、🔴 ≤4 文件/单，含 >1,000 行文件行号锚点）」「需要同步更新的旧测试」「路由/KeepAlive 落点」「风险与待确认业务问题」；
- 无法确认的内容标注「待验证」。
```

---

## 模板 H：`queue-manifest.json` 流水线异步队列清单（模式 Q）

适用：≥2 个存在文件重叠或强先后依赖的已拍板任务，配合 [run-pi-queue.sh](../scripts/run-pi-queue.sh) 在同一隔离 worktree 连续执行（无重叠前后端/多模块任务请先定 Wave 0 契约并优先用上方模板 F `run-pi-swarm.sh` 并发）。

> 说明：
> - `cwd` 为专用任务分支所在的隔离 worktree（不得是 `main` / `master`），已跟踪文件需干净；
> - 顶层可选 `"verify_mode": "auto" | "shadow" | "sync"`（默认 `"auto"`），单任务可选 `"gate": "auto" | "shadow" | "sync"`（默认 `"auto"`：`lane="red"` 且有下游依赖的核心底座任务自动走 `"sync"` 审过再放下游；其余任务自动走 `"shadow"` 过秒级 `post_exec_cmd` 即提交推进下一步，后台独立只读影子 worktree 并发跑 `verify`，局部瑕疵 `LOCAL_DEFECT` 收口 1 轮集中消单，契约硬伤 `CONTRACT_BREAKING` 即时中断止损）；
> - 各任务建议显式填写 `"lane": "yellow" | "red"`（脚本默认按车道硬拦胖白名单：`red` `≤4` 文件、`yellow`/默认 `≤6` 文件；纯 🟢 快车道 UI 微调请直出勿套本队列）；**同模块紧密小点请合并切单避免重复冷启动**，并强烈推荐配置 `"post_exec_cmd"`（秒级 `type-check` + 定向单测防断链；多文件大组件可设 `"exec_role": "exec-edit"` 改测分离）；
> - 各任务 `whitelist` 相对 `cwd`，**允许跨任务重叠**（顺序执行、逐个提交）；可选 `"depends_on": ["prior-task-id"]`（`[]` 表示无前置依赖）；
> - `verify_thinking` 缺省为 `high`；常规实现 `thinking` 推荐 `medium`（复杂逻辑/严控用 `high`），可选 `"max_thinking"` 缺省为 `high`（仅 🔴 核心算法显式设 `"xhigh"`）；`max_repairs` 仅 `0/1/2`；`converging_extra_repair` 缺省为 `1`（启用 `2+1` 单调收敛弹性锁）；
> - `final_verify` 可选，使用模板 C 的阶段合流版本（全量构建 + 受影响及跨模块回归；整仓数千用例全量测试仅在最终准备合并主分支/发版前跑唯一 1 次），`thinking` 缺省为 `high`；
> - prompt 文件相对路径按清单所在目录解析。

```json
{
  "queue_id": "batch1-inquiry-summary",
  "verify_mode": "auto",
  "cwd": "/path/to/isolated-worktree",
  "tasks": [
    {
      "id": "task-1-backend-core",
      "title": "后端询价匹配核心计价汇总契约与单测",
      "lane": "red",
      "gate": "auto",
      "post_exec_cmd": "npm --prefix merchant-platform/backend run type-check",
      "exec_prompt_file": "task-1-exec.txt",
      "verify_prompt_file": "task-1-verify.txt",
      "thinking": "high",
      "verify_thinking": "high",
      "max_repairs": 2,
      "converging_extra_repair": 1,
      "whitelist": [
        "merchant-platform/backend/src/modules/ai-assistant/quote.ai-tools.ts",
        "merchant-platform/backend/test/unit/ai-assistant/ai-quote-match-summary.spec.ts"
      ]
    },
    {
      "id": "task-2-frontend-card",
      "title": "前端汇总卡片与列表联动",
      "lane": "yellow",
      "gate": "shadow",
      "depends_on": ["task-1-backend-core"],
      "exec_role": "exec-edit",
      "post_exec_cmd": "npm --prefix merchant-platform/frontend run type-check",
      "exec_prompt_file": "task-2-exec.txt",
      "verify_prompt_file": "task-2-verify.txt",
      "thinking": "medium",
      "whitelist": [
        "merchant-platform/frontend/src/components/AiAssistant/AiStructuredCards.vue",
        "merchant-platform/frontend/src/components/AiAssistant/AiStructuredCards.test.ts"
      ]
    }
  ],
  "final_verify": {
    "prompt_file": "module-final-verify.txt",
    "thinking": "high"
  }
}
```

```bash
# 预演（只校验，不执行）
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --dry-run
# 正式交接（主控启动后结束本轮，等待完成通知）
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --task-timeout 1800
# 挂起处理后从断点续跑
<skill_dir>/scripts/run-pi-queue.sh --manifest "/tmp/batch1/queue-manifest.json" --start-from task-2-frontend
```
