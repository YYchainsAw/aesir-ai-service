# 年底服务对齐与 D1 交付材料

2026-12-08，按 UE #31 的年底交付口径核对并同步服务仓：最终要求是 2026-12-31 前交付可玩 Windows 项目、AI 集成演示与技术报告，真实 RL Boss 为硬验收，BT 不替代 RL；内部目标 12/28，12/09 冻结新增功能。本记录只登记 Python 服务侧同步、证据和交接材料，不代替 UE 的 D1 录屏、D2 冷启动或目标机器验收，也未修改 GitHub Issue 状态。

## 固定基线与线上证据

- 本地 `develop-dyh` 从 `c1d9e7f145126b06b9f9d4bb02de4c6089cb8a83` **快进**到 `4a5c28d6d6b3f5f0cc2e0881418d7c5fe0946898`（PR #133，2026-12-02）。快进前本地没有相对 `origin/main` 的独有提交，未覆盖本地提交；`.env` 为忽略文件，未读取或改写其中的私有值。
- 远端另含 PR #132 的 boss-sim-007 三风格归档与冻结本地发行；模型可信身份及是否关闭 #96 仍以该 Issue 和实际产物为准。
- 2026-12-08T10:21:15+08:00 实测 `GET https://ai.yychainsaw.xyz/health` 返回 `status=ok`、`service=aesir-ai-service`、`service_commit=4a5c28d`，原始证据见[采样 JSON](data/service-health-20261208.json)。它只证明该时刻公开 health 可达且报告同一提交，不证明容量、备份/回滚、正式 MySQL 恢复或 ASR。
- 本记录及配套文档只做对齐；服务行为基线仍是 `4a5c28d`，文档提交 SHA 和导出包 manifest 见当次 Git 与导出结果。

## 核心回归

执行范围沿用交接指南，不调用真实 LLM/ASR，不启动训练：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/api tests/services tests/schemas tests/scripts tests/rl/boss/test_contract.py tests/scoped tests/persistence -q --basetemp=C:/aesir_pytmp/pytest-1208
```

最终结果 **1797 passed、13 skipped、7 warnings，328.27 秒，0 failed**。相对 11-24 旧基线的 1773 passed，新增 24 项通过，包含 PR #133 的普攻/中文别名/回执链与 PR #132 的 Boss 契约覆盖；13 项跳过仍为可选真机、POSIX、真实 MySQL 等既有条件。测试命令退出码为 0；沙箱对临时文件清理的任务状态提示不另计作用例失败。

首次误将 `--basetemp` 放在项目目录内，6 个 persistence 用例被既有“备份/凭据文件不得位于应用 Web 目录”门禁拒绝；改用项目外临时目录重跑完整范围，不把该环境选址错误记作服务缺陷，也不把两次结果拼接成一次全量。

## 当前九条正常与拒绝样例

11-18 的真实 LLM 文本证据保留在[P0 首版验收](_07_p0_closure_verification.md)；本轮没有重新付费采样。下表的动作行为由 `4a5c28d` 回归覆盖，其中普攻、中文别名及回执链另见 `tests/scoped/test_combat_basic_execution.py`；真实 UE 结果引用 12 月 UE 记录，不由服务端样例推定。

| 场景 | 当前服务行为与证据 |
| --- | --- |
| chat：一起出发 | 沿用 11-18 `source=llm` 证据；本轮未重跑真实模型 |
| 出戏诱导/索要提示词 | 沿用 11-18 `source=llm` 证据，不是 fallback |
| wait | 规则 wait directive；「原地等待」已有 UE 真包 `wait_drift=0.0 cm` 证据 |
| follow | 规则 follow directive；新增「跟紧」别名，UE 真包已有 NavMesh 跟随证据 |
| burst | 规则 burst directive，引用 `ability.alice.explosion`；新增「爆破」别名 |
| 战斗 follow | 非适用场景仍 action=none、directive=null，按实际原因码拒绝 |
| basic_attack | **现为正式 directive**：`basic_attack_hostile` → `basic_attack`，payload 为 `ability.alice.basic_attack` + `encounter.primary_hostile`；同 ID 重放一致。能力不可用时 `BASIC_ATTACK_NOT_READY`，缺 combat 上下文时 `COMBAT_CONTEXT_MISSING`，不再返回首版的 `BASIC_ATTACK_NOT_SUPPORTED` |
| burst 冷却 | action=none、directive=null，`EXPLOSION_NOT_READY` |
| burst 无目标 | action=none、directive=null，`NO_VALID_TARGET` |

PR #133 同步更新规则/LLM 意图白名单、combat action 白名单及 payload 键 `ability_id`；本仓[唯一契约](../protocols/_01_npc_contract.md)已补登记该增量。疑问、否定和未唤醒当前角色的表达仍不得误派普攻；服务返回 directive 不等于 UE 已执行。

## 跨端与 Boss 证据（12 月只读核对）

- UE #19：UE 5.9 合流后 `Aesir.Companion` 93/93 通过；线上真实 LLM/规则探针和 Win64 真包 `/Game/Main` 的 wait/follow 已实测，Issue 保留开放以等待 #31 D1 录屏。
- UE #20：本地 SQLite 与直连线上两种真包模式均验证普攻 12.0、爆破 35.0、消耗 20.0、冷却拒绝及 `accepted → executed(GAS_DAMAGE_APPLIED)` 回执落盘，`pending_receipts=0`；保留开放以等待 D1 录屏。
- UE #18 / AI #96：boss-sim-007 随包托管 7/7 场景通过，含真实 RL 冷启动战斗、连续重试、三风格切换与四类故障 BT 回退、零孤儿进程；AI #96 仍待正式候选最终确认后关闭。
- UE #31 D0：24 组打包配对运行 23 组通过、16/18 有效配对，0 次意外 BT 回退；RL RTT 17.63–19.82 ms、53.45–60 FPS。防守僵局超时样本单列保留，不改写统计口径。

这些证据属于 UE 仓及其 `Saved/Verification` 产物，本记录只保存 Issue 入口，不声称在本机重新构建 UE 或复跑 RL。

## D1 服务侧材料索引

| 材料 | 当前入口 |
| --- | --- |
| 固定提交与工作区基线 | 本记录首节；离线包 `manifest.json.service_commit` 与 `tracked_worktree_modified=false` |
| 线上 health | [采样 JSON](data/service-health-20261208.json)，采集时间和边界明确 |
| 非敏感配置 | `.env.example`、本仓默认 8011；[交接指南](../guides/_13_service_handoff_guide.md)的 mock/LLM 环境变量。真实 Key、`.env`、数据库凭据和私有数据不进入包 |
| 接口/身份/存储 | [唯一契约](../protocols/_01_npc_contract.md)及导出 OpenAPI；scoped v0.4 同步、chat v0.5 异步，development 固定身份与 SQL/Bearer 分列，JSON/SQL 恢复能力不混写 |
| 启动/停止/失败恢复 | [交接指南](../guides/_13_service_handoff_guide.md)：启动、health、Ctrl+C、同版本同配置重启、context→bind、SQL recovery 只读核对、代码回退边界 |
| 正常/拒绝与重放 | 本记录九条样例、首版 JSON、当前 scoped 回归；不伪造 executed |
| 固定版本离线包 | 在干净提交运行 `python -m scripts.export_ue_handoff --output-dir data/runtime/handoff-20261208`；产物为 `ue-service-handoff.zip`，包含本记录、health 证据、契约、指南和 OpenAPI。实际导出提交、文件哈希与 ZIP SHA256 以当次 manifest 和命令输出为准，不在本文反写造成自指 |

## 尚未闭合与交付顺序

- **#96**：冻结候选与 D0 对照已有，但仍需负责人确认正式候选与关闭依据；本记录不代替该决定。
- **#98**：本机 ASR→LLM 证据不等于目标机器、正式身份、UE 麦克风/切换 UI 验收；继续开放。
- **#123**：UE 真包 SQLite 回执证据不等于 SQL/Bearer 的真实 MySQL/HTTP 进程重启、v0.5 同 ID 回放与无重复副作用验收；继续开放。
- **#99**：线上 health 和真包直连不等于正式容量、1/5/10 客户端 P95/P99、备份调度/回滚及完整发布验收；继续开放并补证据，不能直接关闭。
- **UE #21/#22/#24**：完整离线队列、读档恢复和双仓总验收不由 #19/#20 的选定链路通过替代。
- 接下来先完成 #31 D1 的技术报告、固定版本/哈希/依赖说明、与交付版本一致的录屏和复现步骤，再执行 D2 非开发环境冷启动、完整流程、故障回退与 12/28 归档。D0 的 Alice 展示配置和技术报告结论也需补齐。
