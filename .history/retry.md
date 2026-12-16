# 下载恢复与重试策略设计

> 状态：讨论稿。本文件定义下载中断后的恢复路径、可插拔决策器边界及默认重试配置类型；具体预算值仍可后续调整。基础架构与分片状态机见 `design.md`。

## 1. 设计目标与边界

- 将一次 HTTP 请求事实（DownloadAttempt）、逻辑 Part/SubTask 和恢复决策分开。
- 恢复策略负责基于事件和快照推荐后续动作；DownloadScheduler 负责判断何时求策、校验和执行动作、连接额度、拆分、计时及任务生命周期。
- DownloadEngine / Session 负责任务与连接资源，不让恢复策略直接获取连接池状态或发请求。
- 已进入 OutputWriterBase 的字节和哈希不能回退或重复写。恢复后的最终输出必须与资源版本一致。
- 反复断续但仍前进，与连接有活动但无有效进展，是两种独立情形。
- 默认实现通过部分 `TypedDict` 接受重试配置；未提供的字段由 `DefaultRecoveryPolicy` 根据预设补默认值，再产出不可变运行时快照。
- Scheduler 独立负责停滞检测时机、分片调度、连接额度和执行；重试预算和恢复能力由 Session 默认配置与单次 Request 覆盖。

## 2. 恢复决策器职责

建议引入可插拔的 `RecoveryPolicy` / `RecoveryDecisionProvider` 接口。它是**恢复策略对象**，仅在 Scheduler 已决定发起恢复决策时工作。它不负责分片算法、下载停滞检测器、连接池管理或实际网络传输。
Session 可以注入自定义 RecoveryPolicy；单请求是否允许替换策略留作 API 选择，若允许，优先使用 Request 指定的策略，否则继承 Session 策略。`RetryConfig` 描述决策预算和允许的恢复能力；默认实现由 `DefaultRecoveryPolicy` 将它归一化并解释。非默认策略只要声明支持 `RetryConfig`，Scheduler 就将同一归一化快照和剩余预算传给它；策略可采用不同动作优先级，但不能绕过预算执行恢复。尚未实现 RetryConfig 支持的自定义策略，应明确声明自行负责预算，不能默认为它自动套用默认动作逻辑。

### 2.1 策略介入时机

Scheduler 在以下事件上可向策略对象请求恢复动作：

1. Attempt 连接建立失败、响应头前断联或超时。
2. 收到响应头，但 HTTP 状态、状态检查、Range、长度或验证器校验失败。
3. 响应 body 中断、短读，或 Attempt 结束时该 SubTask 尚未达到预期长度。
4. Scheduler 自身检测到传输停滞并发出停滞事件。
5. Range 能力确认结果使已有候选范围过期，且 Scheduler 需要判断对**当前连接恢复**是否重新尝试或放弃。

以下不属于恢复策略的职责：

- 定时扫描任务并决定是否动态拆分；连接完成后挑选最长剩余 Part。
- 计算首次分片并发数、选择拆分范围或一次失败后创建多个请求。
- 判断连接池是否空闲、预留/释放 lease、等待最大连接额度。
- 直接调用 HTTP 客户端、操作响应体、TempFile、PartCommitter 或 OutputWriterBase。
- 决定 Scheduler 的观察窗口何时触发。**停滞检测阈值及其检测/通知时机属于 Scheduler 的配置和实现**；策略只接收 Scheduler 已发出的 `Stalled` 事件并给出恢复建议。

如需改变分片算法、拆分扫描周期或空闲连接处理，应调整 Scheduler 配置或继承并重载 Scheduler，而不是扩展 RecoveryPolicy。

## 2.2 默认重试配置类型与预设

配置以普通 Python `dict` 在运行时传递，并用 `TypedDict(total=False)` 表达“字段可省略”的静态类型；不要求调用方实例化配置类。`TypedDict` 本身不做运行时校验；`DefaultRecoveryPolicy` 在 Session/Request 配置归并时检查值域、补全默认值、展开 preset 并生成不可变运行时配置快照。CLI 配置暂不在本文件范围内。

建议类型草案如下；数值是初始默认映射，后续可调整：

```python
from enum import Enum
from typing import TypedDict


class RetryPreset(str, Enum):
  NO_RETRY = "no_retry"
  CONSERVATIVE = "conservative"
  NORMAL = "normal"
  RESILIENT = "resilient"
  VERY_RESILIENT = "very_resilient"
  UNLIMITED = "unlimited"


class RetryConfig(TypedDict, total=False):
  # 选择默认策略档位；未提供时为 NORMAL。
  preset: RetryPreset
  # 每个逻辑数据 Part 的额外 Attempt 数；None 表示不设次数上限。
  max_retries_per_part: int | None
  # HEAD、Range 能力确认等控制请求的额外 Attempt 数。
  max_retries_per_control_request: int | None
  # Scheduler 已发出 Stalled 事件后，允许的恢复动作次数；不是停滞检测周期。
  max_stalled_recoveries: int | None
  # 滑动窗口内可容忍的中断数；None 表示不设次数上限。
  max_interruptions_per_window: int | None
  # 上述中断计数的滑动窗口宽度。
  interruption_window_seconds: float
  # 没有任何有效字节推进时可持续的最长时间；None 表示不设此预算。
  max_no_progress_seconds: float | None
  # Task 总耗时上限；None 表示不设总期限。
  total_timeout_seconds: float | None
  # Scheduler 使用的指数退避基数、上限和 jitter 比例。
  initial_backoff_seconds: float
  max_backoff_seconds: float
  backoff_multiplier: float
  jitter_ratio: float
  # 允许默认恢复策略考虑的恢复路径；最终仍须经过 Scheduler 完整性校验。
  allow_range_resume: bool
  allow_part_restart: bool
  allow_full_get_prefix_skip: bool
  # 要求恢复前后可证明属于同一资源版本。
  require_resource_consistency: bool


class SessionOptions(TypedDict, total=False):
  retry: RetryConfig


class RequestOptions(TypedDict, total=False):
  retry: RetryConfig
```

### 预设建议

预设只表达恢复预算档位，由 `DefaultRecoveryPolicy` 展开为各具体字段；它不改变 Scheduler 的分片策略、连接额度、停滞检测器或请求时机。

| 预设 | 单 Part 额外重试数建议 | 语义 |
| --- | ---: | --- |
| `NO_RETRY` | 0 | 初次 Attempt 失败后不再执行恢复动作并失败；正常流程中有意发起的后续请求不视为重试 |
| `CONSERVATIVE` | 1 | 少量恢复，适合重复请求成本较高的任务 |
| `NORMAL` | 3 | 默认平衡档 |
| `RESILIENT` | 12 | 容忍较多中断，但预算有限 |
| `VERY_RESILIENT` | 64 | 面向极不稳定连接，仍是有限重试 |
| `UNLIMITED` | `None` | 不因重试次数预算耗尽而停止；取消、完整性/协议错误、本地输出失败仍终止 |

预设展开建议（数值为讨论默认值，最终可调整）：

| 字段 | NO_RETRY | CONSERVATIVE | NORMAL | RESILIENT | VERY_RESILIENT | UNLIMITED |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `max_retries_per_part` | 0 | 1 | 3 | 12 | 64 | `None` |
| `max_retries_per_control_request` | 0 | 1 | 2 | 4 | 12 | `None` |
| `max_stalled_recoveries` | 0 | 1 | 3 | 8 | 24 | `None` |
| `max_interruptions_per_window` | 0 | 3 | 8 | 24 | 64 | `None` |
| `interruption_window_seconds` | 60 | 60 | 120 | 300 | 600 | 300 |
| `max_no_progress_seconds` | 0 | 15 | 30 | 90 | 180 | `None` |
| `total_timeout_seconds` | `None` | 300 | 1800 | 7200 | 21600 | `None` |

`NO_RETRY` 下 `max_no_progress_seconds=0` 表示任何需要恢复的失败或停滞事件都不产生恢复 Attempt；它不禁止成功流程中有意发起的 HEAD、初始 GET、已确认能力后的分片请求。`UNLIMITED` 的次数预算无限，但表中 300 秒中断窗口仍用于诊断/分组，不构成次数上限；默认总期限也不设限。显式 Request 字段覆盖预设表对应值。

### 配置归并规则

1. Session 未配置时采用 `NORMAL` 的默认展开值。
2. `DownloadSession(retry_config=...)` 可设置会话默认；单次 Request 的 `retry_config` 可覆盖 Session 配置。
3. 配置中未出现 `preset` 时，Request 显式提供的字段覆盖 Session 归一化后的字段，其余继承 Session。
4. Request 显式提供 `preset` 时，以该预设作为本次请求基线，再应用同一 Request 中的显式字段覆盖。
5. 字段省略表示继承；重试次数或期限字段显式为 `None` 表示该项无上限/不设期限。不能把“未提供”与“无限”都用 `None` 表示。
6. 配置在任务提交时完成运行时校验并冻结；后台运行期间修改调用方的原始 dict 不影响已启动任务。
7. 预设不能覆盖 Scheduler 的分片发现/拆分算法或连接资源约束；恢复配置中的 `allow_*` 只表示恢复动作可考虑，仍须通过完整性验证。
8. Session 和单请求层均以普通 dict 传入；未设置 `retry` 时 Session 使用 `NORMAL`。Request 未提供 retry 配置时继承 Session 的归一化结果；Request 提供部分 dict 时仅覆盖其中存在的键。Request 显式指定 `preset` 时先以该 preset 展开，再应用同一 dict 内的显式字段。
9. 预设与每个字段发生冲突时，字段级显式值优先；字段省略表示继承对应 preset/Session 值。字段级显式 `None` 才表示该字段没有次数上限或没有该时间限制，不能与“未提供”混为一谈。

`DefaultRecoveryPolicy` 是唯一负责将 RetryPreset 与部分 TypedDict 归一化为完整默认行为的默认实现；Scheduler 只消费归一化后的预算快照，不自行散落 preset 判断。`NO_RETRY` 表示首次发生**需要恢复的失败**后不再重试；HEAD 明确不支持 Range、正常决定回退单流等不是失败，不会因为此预设而禁止正常下载流程。`UNLIMITED` 表示没有次数上限，不表示忽略用户取消、显式总期限、资源版本不一致或不可恢复的输出错误。

## 3. 策略调用上下文

接口使用不可变快照，避免把可变 Task、Response、TempFile、Writer 或连接 lease 暴露给策略。建议上下文分为事件、请求因果元数据和当前状态。

### 3.1 恢复事件

事件提供确切失败阶段和传输事实：连接失败、响应头前失败、响应头后拒绝、body 中断、短读、停滞、前缀跳过校验失败等。连接建立、响应头读取或 body 读取中的链接/传输异常必须由对应的 DownloadAttempt 捕获并以原始异常对象及 traceback 触发恢复求策；Scheduler 将该异常对象原样放入事件和策略上下文，不能预先吞掉、降格为字符串或替换成无 cause 的通用错误。策略决策以该 Attempt 失败事件为输入。

错误分类需表达“可重试的网络/HTTP 情形”和“协议完整性、本地 IO、取消”等终止类情形。策略可针对终止类返回 `Fail`，但 Scheduler 仍可强制执行不可覆盖的完整性不变量。

### 3.2 Request / Attempt 因果元数据

每次决策都携带当前请求元数据：

```text
RequestMetadata
  request_id
  request_kind:
    INITIAL_HEAD
    INITIAL_GET
    SPLIT_PROBE_PART1
    DATA_PART
    FULL_GET_PREFIX_SKIP_RETRY
  triggered_by_decision_id: DecisionId | None
  triggering_decision_at: monotonic timestamp | None
  request_started_at: monotonic timestamp
  connection_established_at: monotonic timestamp | None
  response_headers_at: monotonic timestamp | None
  first_body_byte_at: monotonic timestamp | None
  last_body_data_at: monotonic timestamp | None
  response_status: int | None
  requested_range: (start, end) | None
```

- `triggered_by_decision_id` 表示该请求是否由先前恢复决策发起；首请求为 `None`。
- `triggering_decision_at` 是作出前序恢复决策的时间；没有前序决策时为 `None`。
- `request_started_at`、`connection_established_at`、`response_headers_at`、`first_body_byte_at`、`last_body_data_at` 都应使用单调时钟。阶段尚未发生则为 `None`。
- `request_kind` 是发起时确定的用途，不能因后来被接纳为 Part 或响应过期而重写 Attempt 身份。

### 3.3 字节计数与任务快照

需要显式区分以下计数，单位均为 bytes：

- `attempt_body_bytes_received`：当前 Attempt 从网络 body 实际读取到的字节数。
- `attempt_bytes_written_to_temp`：当前 Attempt 实际写入 TempFile 的字节数。
- `part_written`：当前逻辑 SubTask 已确认连续保存在其 TempFile 的前缀字节数。
- `output_position`：已经按全局顺序被真实目标接受、并参与最终哈希的连续字节数；不可回退。
- `direct_tempfile_confirmed_bytes`：DirectTempFile producer 已成功接纳的连续首流字节数，包含 live pipe 中尚未被 PartCommitter 消费/输出的尾部；不可小于 `output_position`。Attempt 中断时，pipe 必须封存并报告该值，不能将这段已接纳字节丢弃后仍用较小的 output_position 作为完整 GET 的跳过长度。
- `direct_tempfile_committed_bytes`：DirectTempFile 中已经由 PartCommitter 写入 OutputWriter 的字节数；它应与对应输出前缀位置一致，用于核对 pipe 尾部长度。
- `prefix_bytes_discarded`：完整 GET 重拉时为了恢复而消费并丢弃的前缀字节；不计入最终进度和哈希，但应进入传输/重试诊断统计。
- `task_network_bytes` / `task_effective_bytes`：可选诊断量，分别表示累计网络流量（包含重传/跳过前缀）和最终有效内容进度；不能混用。

快照还包括：

- `DownloadTask` 状态、Range 能力状态及资源验证器。
- 当前 SubTask id、start/end、状态、`part_written`、重试统计和是否已提交。
- 当前所有 Attempt 是否活动，其他 Part 是否仍产生有效进展。
- `OutputWriterBase.position`、PartCommitter 队列及输出是否可续写。
- Session/任务并发限制可用性的**只读摘要**；策略不得获取或修改连接 lease。
- 停滞事实：最近有效字节进展时间、最近连接活动时间、无进展持续时间、滑动窗口内失败次数。窗口和预算由 Scheduler 配置/状态机维护，不由策略自行 sleep 或计时。

## 4. 异步候选链接口

策略接口采用异步迭代器，让 Scheduler 可以逐个尝试恢复候选，验证动作的安全性，并在某候选不可执行时继续取下一个：

```python
async def decide(event, context) -> AsyncIterator[RecoveryAction]:
    ...
```

每个 `RecoveryAction` 是不可变 `dataclass` 值对象，不携带活的流/连接/临时文件，不产生 I/O 副作用。每次 yield 的对象带一个稳定且唯一的 `decision_id`；此 id 就是后续 Attempt `triggered_by_decision_id` 引用的 id，不再由 Scheduler 另造一套对象 id。Scheduler 消费动作后只保留 `decision_id`、动作类型和必要的审计结果，不长期持有整个 RecoveryAction 对象。RecoveryPolicy 也不保存已 yield 的动作对象；迭代器交出对象后由策略释放引用。任何 Scheduler/任务历史若需审计，只存不可变的精简记录，不延长动作对象生命周期。

### 4.1 迭代约定

1. `yield` 顺序代表优先级，前项优先尝试；每个动作通过结构化处理结果明确表示“已接受/已排程”“当前状态不适用，可尝试下一个候选”或“执行失败”。动作对象本身是候选描述，不被修改为执行状态。
2. Scheduler 检查动作的安全不变量和当下资源状态；不安全、连接额度暂不可用或状态已变化时，可以请求策略继续生成候选，而不是直接误判任务失败。
3. 当异步迭代器到达末尾，且此前没有候选被 Scheduler 接受并成功排程时，默认等价于策略返回 `Fail(error)`：Scheduler 创建提示性 `NoRecoveryActionAvailable` 错误，说明“Scheduler/恢复策略未提供可执行的恢复动作”，然后结束 Task。若本次求策由 DownloadAttempt 的链接/传输异常触发，必须将该原始异常设为提示错误的 `__cause__`（如需并列其他清理错误，可使用 ExceptionGroup，同时保留原异常因果链），traceback 应明确显示“无可用恢复策略，由 DownloadAttempt 异常引发”。若求策由 Scheduler 自己产生的停滞事件触发且没有 Attempt 异常，则提示错误不伪造 `__cause__`。
4. 策略自身抛出的异常是 `RecoveryPolicyError`，保留其异常链并安全失败；不要将策略 bug 当作网络错误重新询问同一策略而无限循环。
5. 若 Scheduler 已有不可覆盖的终止理由（取消、目标写错误、完整性校验失败），不调用策略或不执行其恢复动作。
6. 不采用 `delay` 字段。退避、计时、连接额度等待和重评时间均由 Scheduler / Engine 控制。策略可在一次 `decide` 中异步计算并连续 yield 候选，但不拥有连接池，也不得自行启动后台下载任务。

### 4.2 候选动作（范围说明）

#### `Fail(error)`

中止当前 Task。`error` 必须是结构化错误，携带失败分类、用户可读说明和 Attempt 原始异常链。遇到协议完整性风险、本地 OutputWriter 写失败、版本混拼无法排除、取消等时，Scheduler 可强制失败。

#### `RetrySameRequest`

对同一逻辑请求创建新的 DownloadAttempt。适用边界：

- 连接失败或响应头前断联，未有 body 字节被接纳到可复用存储/最终输出。
- 或响应头已到但未接收任何 body，且 Scheduler 确认重复请求没有不可接受的语义副作用。

它不是复用已损坏连接；每次执行都创建新 Attempt，并关联导致它的 Decision id。

#### `RestartPart`

作废当前未提交 TempFile 内容，从逻辑 Part 原始起点重传。适用于**普通缓存 Part**且策略选择不续用部分 TempFile 的情况；不作用于已提交到 OutputWriter 的字节。Scheduler 负责关闭/移除旧 TempFile 并建立新 TempFile，然后创建新 Attempt。

#### `ResumePart(offset)`

对指定逻辑 SubTask 从 `offset` 续传。Scheduler 必须证明：`offset` 位于 SubTask 范围内、`[part.start, offset)` 是连续且已持久化的前缀、服务端 Range 可用且响应验证器/总长度一致。普通 TempFile 通常使用 `offset = part.start + part_written`。

#### `ResumeInitialGetAsRange(offset)`

初始 DirectTempFile GET 中断后，把 `offset` 作为 Range 新起点，请求剩余内容。`offset` 必须等于 DirectTempFile 已成功接纳的连续字节数，而不一定等于当前 `OutputWriterBase.position`；如果 pipe 有尚未提交尾部，应先把这段已接纳数据 drain 到 PartCommitter/OutputWriter，或以安全方式纳入同一逻辑前缀，然后确认输出游标到达 offset，再发起 Range。适用于已确认 Range 能力的情况；有效并发上限为 1 时它仍是单个续接请求，不拆分。响应必须校验 206、精确 Content-Range、总长度及验证器。

#### `RestartGetSkippingPrefix(offset)`

不论 Range 是否可用，都可作为初始 GET 的恢复候选，尤其用于服务器拒绝 Range/拒绝过短范围的情况。新建完整、无 Range 的 GET，把 body 送到前缀跳过适配器；跳过 `[0, offset)` 后再把后缀 reader 以 `start=offset` 提交给 PartCommitter。

动作适用边界：

- `offset` 必须等于 DirectTempFile producer 已接纳的连续前缀长度；开始消费重试 GET 前，Scheduler 必须保证该前缀已连续提交到 OutputWriterBase，因此最终恢复输入的起点与 `OutputWriterBase.position` 相同。
- 已输出前缀不能写回、重复计入进度或再次送入最终 HashingWriteOnlyIO。
- 必须检查总长度及强 ETag/Last-Modified 等资源版本信息。没有可靠验证器时，严格模式需要比较新响应前缀与先前输出的增量前缀指纹；无法证明同一版本就失败，不得把旧前缀和新后缀拼成一个结果。
- 如果跳过前缀过程再次断联，是否保留已跳过位置及如何重新发 GET 由 Scheduler 结合该次 Attempt 事实处理；仍不可让跳过字节进入最终输出进度/哈希。

该动作不因为服务器声称“支持分片”而被禁止；服务器可能拒绝特定短 Range，或在实际请求时忽略 Range。

#### `FallbackToSingleStream(reason)`

只表达恢复策略建议 Scheduler 尝试回到单流路径，不承诺能沿用现有连接。若 Part-0 已断开，Scheduler 根据 Range 能力和 `OutputWriterBase.position` 决定使用 Range 续接，或新建完整 GET 并跳过前缀。若已有其他 Part 活动，Scheduler 先协调取消/结束它们、处理缓存与提交队列，再确认不会造成重叠或缺口。不能要求策略直接关连接或重置已输出字节。

#### `WaitForOtherAttempts`

建议 Scheduler 暂不重试当前 SubTask，等待其他仍活动的连接带来有效进展，然后重新评估。此动作不是带时长的 delay；Scheduler 根据自身计时器/状态事件重新调用策略。只有 Scheduler 判断任务整体无进展后才发 `Stalled` 事件。

### 4.3 明确不提供的策略动作

- 不提供 `SplitRemaining`、ranges 列表或“新增 N 个 Part”动作。拆分发现、候选排序、连接额度检查、具体范围规划都归 DownloadScheduler；要改变拆分策略时配置或继承 Scheduler。
- 不提供 `delay` / sleep。重试退避及下一次事件时间由 Scheduler 控制。
- 不允许策略直接操作 TempFile、HTTP Response、PartCommitter 队列、OutputWriter、Session limiter、Task 状态或任意连接。

## 5. 恢复场景流程

### 5.1 初始 GET（DirectTempFile）body 中断

中断时要冻结当前 DirectTempFile producer，并获取其已成功接纳的连续偏移 `N = direct_tempfile_confirmed_bytes`。另记录 `O = OutputWriterBase.position`。若 `N > O`，则 `[O, N)` 是已接纳但尚未输出的 pipe 尾部；必须先 drain/保留并最终恰好输出一次，再启动新的恢复 reader。任何恢复请求都不得仅按较小的 `O` 跳过，否则会重复 `[O, N)`。

1. **Range 不支持/明确忽略**：可 yield `RestartGetSkippingPrefix(N)`。新 GET 是完整无 Range 请求；前缀跳过器消费并丢弃前 N 字节，只有后缀以 `start=N` 交给 PartCommitter。跳过数据不推进最终进度/哈希；N 字节已接收尾部须先按上段规则排空并计入输出一次。
2. **Range 已确认可用，任务有效并发上限为 1**：可 yield `ResumeInitialGetAsRange(N)`，只发一个从 N 到资源末尾的 Range Attempt。这里的“只能单线程”指恢复阶段不创建多个剩余 Part。
3. **Range 已确认可用且并发大于 1**：策略只选择“恢复当前首流/允许调度继续”的动作；具体拆成多少 Part、何时申请额度、每个范围是多少由 Scheduler 规划。恢复范围覆盖 `[N, total)`，并按序提交。
4. **Range 能力未知**：由 Scheduler 安排恢复确认；确认请求成功后再选择 Range 续接，若返回 200/忽略则转完整 GET + prefix skip。若尚无可用连接额度，Scheduler 等待额度，不由策略延时。每一步都按对应 Attempt 元数据再次求策。
5. 对每种恢复都检查总长度和可用验证器。资源版本不能验证一致时，返回 `Fail(IntegrityError)`；不能静默拼接。

### 5.2 普通 TempFile-backed Part body 中断

- 从 TempFile/Attempt writer 取得该 Part 连续、持久化的 `part_written`，同时确认 TempFile 的 append 状态及读写游标能力。策略可 yield `ResumePart(part.start + part_written)`。
- 若普通 TempFile 支持可靠 append，且 Range/验证器校验通过，新 Attempt 只请求剩余范围并继续追加到同一 TempFile；完整后关闭写端，再向 PartCommitter 提供 reader。
- 若 TempFile 不支持安全 append、缓存损坏、验证器改变，或策略选择从头开始，可 yield `RestartPart`。Scheduler 作废旧 TempFile 并新建实例，从原始 Part 起点下载；不能把旧缓存前缀和重启后的完整内容拼接。
- Range/Content-Range/validator 不匹配时不能继续拼接；策略可给出重新规划候选，但 Scheduler 必须检查已提交范围和输出位置，防止缺口/重叠。不能安全规划则 `Fail`。

### 5.3 同一任务多个连接的总体进展

- `Attempt` 活动状态、各 `SubTask.part_written`、`OutputWriterBase.position` 和总网络字节数分别记录。
- 有任一连接持续产生有效新增字节时，任务属于“仍有进展”；某个连接反复断开不能单凭次数立刻判定全任务无进展。
- 有连接仍活动但所有输出/缓存连续前缀在 Scheduler 配置的观察窗口内不推进时，Scheduler 才生成 `Stalled` 事件并调用策略。停滞阈值与通知时机属于 Scheduler 配置，不由策略自己计时或 sleep。
- 断续但累计有效进度持续增加，属于“有进展但不稳定”；应有独立的滑动窗口失败预算/总任务期限，不能因为每次少量进展而无限清零全部预算。
- 其他健康连接可以使任务级无进展观察窗口重新计时，但不得清零失败 SubTask 自己的连续失败/滑动窗口统计。
- 本文只定义需要区分的事实和状态，不规定预算数值与默认策略参数。

## 6. 与 DownloadAttempt 的异常及请求元数据契约

若连接或响应传输异常由 DownloadAttempt 检测/抛出，Scheduler 必须保留原始异常对象和 traceback，并把它与恢复事件、当前尝试元数据一起交给策略；不可只传字符串或改成无 cause 的通用错误。

每次恢复决策上下文应包含请求因果链：

```text
RequestMetadata
  request_id
  request_kind: INITIAL_HEAD | INITIAL_GET | SPLIT_PROBE_PART1 | DATA_PART | FULL_GET_PREFIX_SKIP_RETRY
  triggered_by_decision_id: DecisionId | None
  triggering_decision_at: monotonic timestamp | None
  request_started_at: monotonic timestamp
  connection_established_at: monotonic timestamp | None
  response_headers_at: monotonic timestamp | None
  first_body_byte_at: monotonic timestamp | None
  last_body_data_at: monotonic timestamp | None
  response_status: int | None
  requested_range: (start, end) | None
```

首请求因果字段为空；恢复动作生成的每次新请求都关联触发它的决策 id 与决策时间。所有时间采用单调时钟；尚未发生的阶段时间为 `None`。`request_kind` 在 Attempt 发起时固定，不会因后续接纳为 SubTask 而改变。

策略上下文还携带 Attempt 原异常，以及以下不同计数，均以 bytes 为单位：

- `attempt_body_bytes_received`：该 Attempt 实际读到的 body 字节。
- `attempt_bytes_written_to_temp`：该 Attempt 实际写入临时存储的字节。
- `part_written`：当前 SubTask 已确认连续写入 TempFile 的前缀。
- `output_position`：最终 Writer 已确认写入并进入最终哈希的连续前缀。
- `prefix_bytes_discarded`：完整 GET 恢复时为对齐前缀而消费丢弃的字节；不计入最终输出或最终哈希。
- 可选 `task_network_bytes` 与 `task_effective_bytes`，分别表示累计传输流量和最终有效内容量，必须保持区分。

## 7. 候选链耗尽与失败契约

- 每个恢复候选是不可变 `dataclass`，包含稳定唯一的 `decision_id`、动作类型和动作参数。由候选触发的新 Attempt 直接引用该 `decision_id` 与决策时间，Scheduler 不再另建一套决策对象 ID。
- Scheduler 执行动作后只记录 `decision_id`、动作类型和必要结果，不持有整个候选对象；RecoveryPolicy 也不得保存已 yield 的候选。调用方、策略、Scheduler 均释放临时引用后，对象可由垃圾回收器回收。若需审计，只保存不可变的精简记录，不保存候选实例本身。
- 决策器是异步迭代器：`async decide(event, snapshot) -> AsyncIterator[RecoveryAction]`。每次 yield 一个无副作用的不可变候选；迭代顺序表示优先级。
- Scheduler 对候选检查安全不变量和当下连接/Task 状态；不适用时可继续请求下一个候选，但 Scheduler 自己执行连接额度、时机、Attempt 创建、TempFile 操作及 Part/输出状态变更。
- `Fail(error)` 结束恢复链。error 应保留分类、用户可读信息和失败原因；对 Attempt 异常使用异常链保留原始 cause。
- 若候选迭代器正常耗尽且没有动作可执行，Scheduler 创建 `NoRecoveryActionAvailable` 提示性错误并终止 Task；其 `__cause__` 明确指向本次由 DownloadAttempt 抛出的原始异常（若有），保留完整 traceback。
- 策略自身异常包装为 `RecoveryPolicyError` 并保留异常链，不把策略 bug 当作网络错误再次调用策略形成循环。
- 取消、不可恢复的完整性/OutputWriter 错误、或已终止 Task 不再继续请求恢复候选。

## 8. 不可由恢复策略覆盖的安全约束

- OutputWriterBase 已确认写入的字节和 `position` 永不回退；PartCommitter 不得重放已部分输出的 Part。
- 每个字节只输出、只哈希一次；完整 GET 的前缀跳过字节不能进入最终进度或 hash sink。
- Part Range 必须连续、无重叠、与总长度/验证器一致；普通 Part 未完成前不能进入 PartCommitter。
- Part-0 DirectTempFile 的 seal marker 前缀必须全部保留；提交器到 marker 后等待 Scheduler 原子注册新范围。
- Session/Engine/Scheduler 控制连接额度与并发；策略不能分配 lease 或绕过限制。
- 用户取消、任务截止或不可恢复本地输出故障不允许策略重新启动后台请求。

## 9. 后续配置讨论占位

配置形状、Session/Request 合并规则、RetryPreset 预设等级和 `DefaultRecoveryPolicy` 的归一化职责已在 §2.2 定义。后续只需讨论各 preset 的具体数值、具体异常/状态码映射、RetryConfig 是否还需字段及这些字段的兼容演进；本设计暂不定义 CLI 接口。

验收重点：MockTransport / 可控 AsyncByteStream 覆盖初始 GET Range 续接、并发上限为 1、完整 GET 前缀跳过、前缀/validator 不一致失败、普通 TempFile 部分续接、Attempt 异常 cause 保留、候选迭代耗尽提示错误链、停滞与总体进展事件区分，以及其它连接继续推进时不误停整任务。
