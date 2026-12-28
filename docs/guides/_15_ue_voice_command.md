# UE 语音指令接入指南

**协议 v0.4 · 同步 POST `/v1/scoped/agent/step/voice`**
适用于艾莉的按键指令。服务端接收一次录音，完成识别、口令匹配、场景和技能校验，返回与 `/v1/scoped/agent/step` 相同的 JSON。UE 不需要运行 Windows SAPI、拼接唤醒词、识别意图或再次提交文字。

## 1. 客户端改动

以下位置对应 `YYchainsAw/aesir-warden` 提交 `4e8fc45`。

1. 保留 `AliceVoiceSubsystem.cpp` 的按住、松开、失焦取消及录音时限。在 `Release` 中拿到 `Audio` 后，指令模式跳过 `AliceWindows::Recognize`、`IssueVoiceOrder` 和本地文字发送。保留文本聊天及心跳原路。若 V 同时用于闲聊，应由输入模式区分。此接口只处理命令，不会替玩家发起聊天。
2. `AliceSpeechWindows.inl` 的 `FAudio` 是单声道 16 kHz 的有符号 16 位 PCM 样本。用实际录到的样本数写 RIFF/WAVE 文件头，拼接小端 PCM 字节。标准 PCM 头中 `fmt` 长度 16，格式 1，声道 1，采样率 16000，字节率 32000，块对齐 2，位深 16，`data` 长度为样本数 × 2，RIFF 长度为 36 加数据长度。不要上传整个预分配缓冲区。
3. 探索复用 `CompanionChatSubsystem.cpp::SendAgentStep`，战斗复用 `CompanionCombatSubsystem.cpp` 的战斗快照、请求队列和绑定。录音结束时抓取一次新快照，按玩家指令入队。保留原来构造的 v0.4 JSON，去掉 `text`，序列化为下文的 `metadata`。新请求保存这份快照和 WAV 供重试。
4. 复用现有 Bearer 请求工厂，改用 multipart 请求体。响应交给现有 `CompanionScopedProtocol.cpp` 或 `CompanionCombatProtocol.cpp` 解析，沿用执行器、失效检查与回执。不要同时触发旧本地指令，否则会执行两次。

## 2. 一次上传

复用已有登录和存档。首次联调先按 [context 和 bind 示例](../examples/ue-scoped.http) 获取当前绑定，绑定后重新拉取 context。战斗先完成 `/v1/scoped/encounters/control` 的 begin。生产请求带 `Authorization: Bearer <玩家令牌>`，需要带 `npc:use` 权限的非访客凭证。当前 `guest:alice` 首次启动访客仅可使用原有文字能力，语音接口返回 403。请在测试时配置正式玩家凭证。

| multipart 字段 | 内容 |
|---|---|
| `metadata` | 普通 UTF-8 文本表单项，值是完整 JSON 对象序列化一次的字符串。不能带 filename。 |
| `audio` | 文件项，filename 为 `command.wav`，Content-Type 为 `audio/wav`，原始 WAV 字节。默认最多 2 MiB、30 秒，UE 现有上限 12 秒。 |

| 场景 | 完整 metadata | 完整成功响应 | 接收回执 |
|---|---|---|---|
| 探索，跟我来 | [请求](../examples/voice-exploration-metadata.json) | [follow](../examples/voice-exploration-response.json) | [accepted](../examples/voice-exploration-receipt.json) |
| 战斗，攻击他 | [请求](../examples/voice-combat-metadata.json) | [basic_attack](../examples/voice-combat-response.json) | [accepted](../examples/voice-combat-receipt.json) |

示例 UUID、时间、血量和技能状态均为占位值。每次新录音生成新 `request_id`。使用当前 `save_id`、`service_instance_id`、`run_id`、`run_binding_id`、`memory_epoch` 和 `companion_id`。省略 `session_id` 时等于 `run_id`。禁止在 metadata 内传 `text` 或 `audio_sha256`。快照键为 `world_context`，和 `timing` 一样是嵌套对象。

探索使用 `scene=exploration`、`player.id=party.player`，省略 `encounter_id`。战斗使用 `scene=combat`，顶层与 `world_context.combat` 的 `encounter_id` 必须相同。内外快照的 `snapshot_id`、`captured_at`、玩家和同伴 ID 必须一致。目标取当前 `encounter.primary_hostile`，技能就绪状态由 UE 实时上报。

### UE C++ 组包示例

以下片段假定 `Request` 已设置 URL、POST、认证及超时，`MetadataJson` 是 FString，`WavBytes` 是有完整 WAV 头的 TArray<uint8>。在绑定原回调和调用 `ProcessRequest()` 前执行。若原工厂设置了 JSON Content-Type，必须覆盖。

```cpp
const FString Boundary = TEXT("Aesir") + FGuid::NewGuid().ToString(EGuidFormats::Digits);
TArray<uint8> Body;
auto Append = [&Body](const FString& Value)
{
    FTCHARToUTF8 Bytes(*Value);
    Body.Append(reinterpret_cast<const uint8*>(Bytes.Get()), Bytes.Length());
};
Append(TEXT("--") + Boundary + TEXT("\r\nContent-Disposition: form-data; name=\"metadata\"\r\n\r\n"));
Append(MetadataJson);
Append(TEXT("\r\n--") + Boundary + TEXT("\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"command.wav\"\r\nContent-Type: audio/wav\r\n\r\n"));
Body.Append(WavBytes);
Append(TEXT("\r\n--") + Boundary + TEXT("--\r\n"));
Request->SetHeader(TEXT("Content-Type"), TEXT("multipart/form-data; boundary=") + Boundary);
Request->SetContent(Body);
```

PowerShell 联调时先按上表替换 `metadata.json` 的值。使用独立测试存档，命令会登记真实指令。

```powershell
curl.exe -sS -X POST "$env:AESIR_BASE_URL/v1/scoped/agent/step/voice" `
  -H "Authorization: Bearer $env:AESIR_PLAYER_TOKEN" `
  -F "metadata=<metadata.json" -F "audio=@command.wav;type=audio/wav"
```

## 3. 执行契约

只有 HTTP 200、绑定与快照仍有效、`action=directive` 且 `directive.source=player_command` 时才可执行。校验指令 ID、角色、场景、目标、技能、当前状态和时限，每个 `directive_id` 最多执行一次。顶层沿用原响应白名单，**不额外返回转写字段**。界面用 `directive.presentation.reply_text` 展示应答，空动作读取顶层 `reply_text`。

| 场景 | 推荐说法 | action_type | payload |
|---|---|---|---|
| 探索 | 跟我来、跟上我 | `follow` | `target_id=party.player` |
| 探索 | 原地等我、原地等待 | `wait` | 空对象 |
| 战斗 | 攻击他、帮我攻击前面的敌人、集火、用奥术弹 | `basic_attack` | `ability_id=ability.alice.basic_attack`，目标为当前敌人 |
| 战斗 | 立即爆发、释放爆裂魔法、用爆裂魔法 | `burst` | `ability_id=ability.alice.explosion`，目标为当前敌人 |

支持可选称呼“艾莉”和“请”。服务端只匹配明确的单条命令。疑问、否定、复合口令、未知说法、场景不符及冷却等会返回 `action=none`、`directive=null`，不执行、不上报成功。识别结果可能丢字，始终保留 UE 最终校验。当前远端执行器未定义护盾、准备或取消待命等动作，不能用立即爆发替代。短词“开大”实测曾被转写为“开达”，建议说“立即爆发”。

接收后按已有协议向 `POST /v1/scoped/tactical/executions` 回传事实。外层新建请求 ID，内层 `receipt.request_id` 引用语音请求，`receipt.order_id` 引用 `directive_id`。战斗内外层都填相同的 `encounter_id`。202 表示服务收到了回执。实际成功后才报告 `executed`，失败按事实报告 `rejected`、`expired` 或 `cancelled`。

同一指令建议从 `receipt.sequence=0` 上报 `accepted`，终态上报使用新外层请求 ID、`sequence=1` 和真实结果，保留原指令、技能和语音请求 ID。战斗的 `receipt.ability_id` 取自返回的 `directive.payload.ability_id`。同一序号不能改写为另一种结果。必要时按 [示例 10](../examples/ue-scoped.http) 查询 `GET /v1/scoped/directives/{directive_id}`，战斗需带 `encounter_id`。查询结果只用于核对，不能再次执行。

若关系策略建议换用其他技能或目标，接口返回 `VOICE_ACTION_MISMATCH` 和空动作。不要在客户端自行补发护盾或攻击。

## 4. 时限和异常

首次发送记下单调时钟。首发 `request_age_ms=0`，`capture_age_ms` 为快照已存在的毫秒数。示例沿用 UE 的 8000 ms 双预算。重试保留请求 ID、WAV、原快照和预算，两项 age 按相同增量更新。用首次发送时刻加 `timing.valid_for_ms` 计算截止时间，并同时遵守 `directive.expires`，取更早者。不要从收到响应时重新计时。取消沿用 `/v1/scoped/requests/cancel`，operation 为 `agent-step`。

| 结果 | UE 处理 |
|---|---|
| 200 且 none | 显示反馈，必要时请玩家重说。查看 `observability.reason_codes`。 |
| 401 / 403 | 刷新身份或检查存档归属、权限。 |
| 409 | 检查 `detail.code`。过期则丢弃，绑定变化重新获取 context。相同 ID 不得换录音或改走文本请求。 |
| 413 / 422 | 检查体积、格式、时长、metadata 和快照。ASR_EMPTY 提示重录。 |
| 429 / 502 / 503 或超时 | 不猜测动作。ASR_UNAVAILABLE 检查模型和配置。网络结果不明时仅在有效期内原样重试，切局后丢弃。 |

## 5. 部署与验收

按[部署指南](_07_deployment_guide.md)保留 Bearer、SQL、Redis、HTTPS。服务环境额外安装 `python -m pip install -r requirements-ml.txt`，预置模型目录，按 `deploy/service.env.example` 配置 `AESIR_ASR_BACKEND=faster_whisper`、`AESIR_ASR_MODEL`、`AESIR_ASR_LANGUAGE=zh`、CPU/int8，重启服务。反向代理需允许 multipart 和足够的请求体大小。mock 固定转写会被拒绝。健康检查不能代替一次真实语音请求。

验收按顺序检查跟随、等待、战斗普攻、立即爆发、否定句、技能冷却、重发相同录音、换局后旧请求和终态回执。记录首次和热请求时延。若首请求超过预算，先在隔离测试局预热，不能执行迟到的旧命令。

### 服务器更新和离线识别

以下示例适用于已配置 Python 3.12、SQL、Redis、Bearer 的 Linux 服务。先用 `systemctl show aesir-ai -p WorkingDirectory -p ExecStart -p EnvironmentFiles` 确认运行路径。宝塔托管时查看项目启动设置，使用对应进程管理器重启。不要同时启动两个服务。

**Git 工作区原地更新**。在实际运行的 Git 工作区执行，工作区存在未提交改动或分支分叉时先检查差异。合并前分支为 `dyh-develop`，合并后改为 `main`。生产环境若使用独立发布目录，跳过此段，按下一段创建新版本。

```bash
set -e
cd /www/wwwroot/aesir-ai-service
branch=dyh-develop
git status --short
test -z "$(git status --porcelain --untracked-files=no)"
git fetch origin
git switch "$branch"
git pull --ff-only origin "$branch"
git rev-parse --short HEAD
.venv/bin/python -m pip install -r requirements.txt -r requirements-ml.txt
.venv/bin/python -m pip check
```

**独立发布目录更新**。适用于仓库提供的 systemd 模板，原 `current` 必须是指向旧版本的符号链接。以下命令只准备新目录，不影响运行中服务。用有仓库读取权限、可写发布目录的部署账号执行。

```bash
set -e
branch=dyh-develop
base=/opt/aesir-ai
test -L "$base/current"
old=$(readlink -f "$base/current")
release="$base/releases/voice-$(date +%Y%m%d-%H%M%S)"
git clone --branch "$branch" --single-branch https://github.com/YYchainsAw/aesir-ai-service.git "$release"
cd "$release"
git rev-parse --short HEAD
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-ml.txt
.venv/bin/python -m pip check
```

**模型和配置**。模型独立于 Git。提前复制已验证的 `Systran/faster-whisper-small` 完整快照到下方目录，包含 `model.bin`、`config.json`、`tokenizer.json` 和 `vocabulary.txt`，保证运行账号可读。若从 Hugging Face 缓存复制，复制符号链接实际指向的文件。测试快照 `536b0662742c02347bc0e980a01041f333bce120` 的 model.bin SHA-256 为 `3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671`。

保留原数据库、认证和聊天配置。在 systemd 的 `/etc/aesir-ai/service.env` 或实际进程环境中设置下列变量。把 `HF_HUB_OFFLINE` 放入进程环境，模板 unit 已设置此项。

```dotenv
AESIR_ASR_BACKEND=faster_whisper
AESIR_ASR_MODEL=/opt/aesir-ai/models/whisper-small
AESIR_ASR_DEVICE=cpu
AESIR_ASR_COMPUTE_TYPE=int8
AESIR_ASR_LANGUAGE=zh
HF_HUB_OFFLINE=1
```

在新版本目录测试。将 WAV 路径替换为一段实际的中文录音。下面只在测试进程使用内存调度，不修改生产配置。此处只测模型，切换前还要检查正式配置、数据库版本和运行用户权限。

```bash
env HF_HUB_OFFLINE=1 AESIR_ASR_BACKEND=faster_whisper \
  AESIR_ASR_MODEL=/opt/aesir-ai/models/whisper-small \
  AESIR_ASR_DEVICE=cpu AESIR_ASR_COMPUTE_TYPE=int8 AESIR_ASR_LANGUAGE=zh \
  AESIR_COORDINATION_BACKEND=memory AESIR_SCOPE_STORAGE_BACKEND=json \
  AESIR_SCOPE_IDENTITY_BACKEND=disabled \
  .venv/bin/python -m scripts.asr_smoke --audio /path/to/command.wav
```

**切换和验证**。仅独立发布目录方案在上述同一 shell 内执行前两条命令，原地更新跳过这两条。下方重启命令适用于 systemd，unit 会运行生产预检。

```bash
ln -s "$release" "$base/current.next"
mv -Tf "$base/current.next" "$base/current"
sudo systemctl restart aesir-ai
sudo systemctl status aesir-ai --no-pager
curl -fsS --retry 5 --retry-connrefused http://127.0.0.1:8011/health
```

确认健康响应的提交版本后重新绑定，再用第 2 节的录音请求验收。异常时检查 `sudo journalctl -u aesir-ai -n 80 --no-pager`。独立版本回滚需先确认数据库和环境兼容，再将 current 切回上文记录的旧目录 `$old` 并重启。

指令识别和语义匹配可完全在服务器完成，不需要外部 ASR 或 LLM 密钥。服务器首次下载依赖或模型需要网络，也可预先离线准备。自由闲聊使用独立的 companion 后端；若选用 llm 仍需可用的本地或远端模型服务和相应配置。UE 仍需连接这台 NPC 服务器。
