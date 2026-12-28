# Aesir AI Service

[Aesir Warden](https://github.com/YYchainsAw/aesir-warden) 的配套 Python 服务。游戏里有两条独立的 AI 链路。艾莉通过 HTTPS 与远端服务对话，Boss 在玩家电脑上运行冻结的策略。UE 负责战斗规则、动画、伤害和最终结算。

## 许可

本项目采用 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE)。除第 2 条列明的排除方外，使用者可在遵守协议的前提下使用、修改、分发、再许可和销售受许可内容。

- **使用工具**　独立用户为自身目的开发、且不为 Anthropic 行事时，可自行选择工具和服务，包括 Claude。这不会授予 Anthropic 或其他排除方留存内容、用其训练或评测模型的权利。
- **分发与衍生作品**　分发副本或实质性部分时须保留版权声明、许可声明和第 2 条。衍生作品及再许可也须遵守第 2 条。

本许可仅适用于已获相应权利人授权的原创代码、脚本、测试和配置。第三方依赖、数据集、模型权重和项目文档均不在本许可范围内。使用托管服务或访问存档仍需单独授权。

## 服务与依赖

| 进程 | 默认监听 | 主要职责 | 运行条件 |
| --- | --- | --- | --- |
| [队友服务](app/main.py) | `127.0.0.1:8011` | 存档隔离、对话、记忆、关系、战术建议和执行回执 | 本地联调可用 mock，接入 LLM 时另配模型 |
| [Boss 推理](rl/boss/inference_app.py) | `127.0.0.1:8012` | 根据观测和动作掩码返回战术选择 | 需要匹配的冻结模型与推理依赖，通常由游戏托管 |

核心依赖见 [requirements.txt](requirements.txt)，开发、语音、Boss 依赖与 Linux 版本约束见 [requirements/](requirements/)。项目里程碑见[更新日志](docs/CHANGELOG.md)。

## 在本机与艾莉对话

下面的配置用于单机开发。使用 Python 3.12，在仓库根目录打开 PowerShell。固定开发身份只应在回环地址使用。示例存档 ID 与游戏仓库的 README 一致。

```powershell
py -3.12 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -e .
& $python -m pip install -r requirements/dev.txt

$env:AESIR_GAME_ID = 'aesir'
$env:AESIR_COMPANION_BACKEND = 'mock'
$env:AESIR_COORDINATION_BACKEND = 'memory'
$env:AESIR_SCOPE_STORAGE_BACKEND = 'json'
$env:AESIR_SCOPE_IDENTITY_BACKEND = 'development'
$env:AESIR_SCOPE_DEV_PLAYER_ID = '11111111-1111-4111-8111-111111111111'
$env:AESIR_SCOPE_DEV_SAVE_IDS = '["22222222-2222-4222-8222-222222222222"]'
& $python -m scripts.run_server --host 127.0.0.1 --port 8011
```

保留这个终端，在另一个 PowerShell 窗口测试。第一条请求检查进程，第二条检查当前身份能否访问艾莉和目标存档。

```powershell
$base = 'http://127.0.0.1:8011'
$save = '22222222-2222-4222-8222-222222222222'
Invoke-RestMethod "$base/health"
Invoke-RestMethod "$base/v1/scoped/context?companion_id=companion.alice&save_id=$save"
```

上下文应包含 `scope`、`service_instance_id`、`control_revision` 和 `memory_epoch`。新存档可以还没有活动的 `run_id`。开发模式下可打开 [本地接口文档](http://127.0.0.1:8011/docs) 查看请求体。

要在游戏内联调，在第二个终端设置 `$env:AESIR_NPC_BASE_URL = $base` 和 `$env:AESIR_NPC_SAVE_ID = $save`，再从同一终端启动游戏。靠近艾莉按 **E**。先试“跟我挥挥手吧”，再试“你会什么技能？”和“原地等待”，分别检查社交、询问和命令的分流。mock 用于检查链路，实际文案和表情取决于后端及客户端资产。

## UE 如何接入

客户端按玩家、存档与队友隔离状态。服务端从已验证身份确定玩家归属。下表中的路径均以 `/v1/scoped` 开头。

| 阶段 | 请求 | 客户端要做的事 |
| --- | --- | --- |
| 建立上下文 | `GET /context`、`POST /runs/bind` | 获取实例和修订信息，绑定本次游玩，保存服务返回的绑定 ID |
| 进入或结束战斗 | `POST /encounters/control` | 更新遭遇标识和修订号，避免把旧战斗的结果应用到新战斗 |
| 输入文本 | `POST /agent/step` | 提交玩家输入与场景状态。请求头 `X-Aesir-Dialogue-Presentation: 1` 可接收可选的 `presentation` |
| 执行动作 | `POST /tactical/executions` | UE 检查目标、技能和冷却，按指令 ID 去重，回报实际执行结果 |
| 同步与恢复 | `POST /combat/events`、`POST /world/events`、`GET /recovery/state` | 提交世界事实，断线或读档后核对上下文，丢弃过期回调 |
| 结束本次游玩 | `POST /runs/end` | 结束绑定，下一局重新获取上下文 |

[艾莉的能力配置](data/personas/aesir/companion.alice/abilities.yaml)列出普通射击和爆裂射击。技能提问和寒暄不会直接授权施法。跟随、等待等意图由 UE 结合当前状态处理。客户端缺少表演数据时仍可展示文本。字段和幂等规则见 [NPC 契约](docs/protocols/_01_npc_contract.md)、[UE 接入指南](docs/guides/_05_client_integration_guide.md)及[当前路由](app/api/v1/scoped/)。

## 配置真实服务

- **模型**　将 `AESIR_COMPANION_BACKEND` 设为 `llm`，在服务端配置 `LLM_API_KEY`、`LLM_MODEL` 和 `LLM_BASE_URL`，按模型能力设置 `LLM_THINKING_MODE`。玩家文本和必要上下文会发给模型提供方。密钥请留在服务端。见 [LLM 接入](docs/guides/_03_llm_integration_guide.md)。
- **身份与存储**　开发示例使用 JSON 和进程内协调，限单 worker。`redis` 协调要求 `sql` 存储。部署前按[持久化指南](docs/guides/_06_persistence_guide.md)迁移数据库、配置 Bearer 身份和存档授权。不要公开固定开发身份或提交令牌、存档和对话日志。
- **语音**　`POST /v1/scoped/companion/chat/voice` 需要额外的 ASR 后端与音频配置。详见[语音指南](docs/guides/_11_asr_guide.md)。文本链路可独立运行。
- **上线验收**　参考[部署指南](docs/guides/_07_deployment_guide.md)检查 HTTPS、限流、备份与恢复。容量、真实 SQL/Bearer 故障恢复及目标设备语音需要各自的环境验证。

## Boss 推理与训练

[策略接口](rl/boss/contract.py)使用 schema v4，包含 26 维观测和 9 个离散动作。`boss-sim-007` 的三套风格为 `balanced`、`aggressive` 和 `defensive`。UE 提供当前可执行动作，采用同一套战斗执行逻辑，并在推理异常时回退到行为树。

源码仓库不附完整冻结权重。先按 [RL 说明](rl/README.md) 和 [Windows 发行指南](docs/guides/boss-local-release.md) 准备独立推理环境、模型和校验材料。已有完整游戏发行包时，无需再手动运行推理服务。

```powershell
python -m scripts.rl.boss.serve --host 127.0.0.1 --port 18012
```

从另一个终端请求 `http://127.0.0.1:18012/health`，核对模型加载状态。UE 使用 `-AesirBossPolicy=RL -AesirBossServiceUrl=http://127.0.0.1:18012` 连接，决策接口为 `POST /v1/boss/policy/decide`。如需比较行为树基线，改用 `-AesirBossPolicy=BT`。

## 代码与脚本位置

艾莉的 [HTTP 路由](app/api/v1/scoped/) 按对话、语音、战斗、记忆与恢复等职责拆分。[请求执行](app/api/v1/scoped/execution.py) 统一处理同步和异步请求的预算、去重与提交。业务逻辑在 [services](app/services/)，存档隔离在 [scoped](app/scoped/)，数据库访问在 [persistence](app/persistence/)。

| 用途 | 实现位置 | 示例命令 |
| --- | --- | --- |
| 本地调试 | [dev](scripts/dev/) | `python -m scripts.dev.chat_console --help` |
| 对话与记忆评估 | [evaluation](scripts/evaluation/) | `python -m scripts.evaluation.evaluate_memory_retrieval --help` |
| 旧存档迁移 | [migration](scripts/migration/) | `python -m scripts.migration.migrate_memory_impressions --help` |
| 数据维护 | [maintenance](scripts/maintenance/) | `python -m scripts.maintenance.prune_dialogue_signals --help` |
| 集成验证 | [verification](scripts/verification/) | `python -m scripts.verification.verify_sql_recovery --help` |
| 部署检查 | [deployment](scripts/deployment/) | `python -m scripts.deployment.release_preflight --help` |
| Boss 训练、评估与发布 | [rl/boss](scripts/rl/boss/) | `python -m scripts.rl.boss.eval_frozen --help` |

原有命令入口仍可使用。修改脚本逻辑时请编辑对应子目录的实现。

## 检查改动

在仓库根目录运行。第一组覆盖队友协议、服务、持久化与 Boss 契约。第二组需要额外的数值和环境依赖，覆盖冻结加载器、推理及模拟环境。

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -m pytest tests/api tests/services tests/schemas tests/scripts tests/rl/boss/test_contract.py tests/scoped tests/persistence -q
& $python -m pip install numpy==2.5.2 gymnasium==1.2.3
& $python -m pytest tests/rl/boss tests/scripts/test_boss_frozen_evaluation.py -q
```

真实 MySQL、ASR 或模型测试可能因依赖和凭据缺失跳过。用 `-rs` 查看原因。Linux CI 的依赖约束见 [core-tests](.github/workflows/core-tests.yml)。更多入口见[文档索引](docs/README.md)、[本地环境](docs/guides/_02_local_setup_guide.md)和[验证指南](docs/guides/_10_verification_guide.md)。
