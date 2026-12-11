# 下载任务调度与分片设计

> 状态：讨论稿。本文描述目标架构与行为约束，用于后续按具体文件拆分讨论；当前实现尚未包含本文中的 Scheduler、Attempt、PartCommitter、OutputWriterBase 与对应状态机。参数名称和默认值在接口设计阶段再定稿。

## 1. 设计目标

- 首次普通 GET 始终不带 `Range`，作为实际下载流，而不是一次性嗅探请求。
- 允许显式选择首个请求是 HEAD 还是 GET；默认 GET。
- 只在确实有并发价值且有连接额度时启用分片。
- 首次 GET 不因调度器估算出的候选边界而暂停或丢弃数据；DirectTempFile 仅通过有界 pipe 防止无界缓存，真实输出跟不上时允许自然背压。
- 将一次网络请求的事实记录与逻辑分片、调度决策分离。
- 由一个任务级 Scheduler 负责计划、确认、拆分、重试编排及按 Part 的有序提交调度；会话级连接额度仍由 Session / limiter 管理。
- 输出职责拆分为 PartCommitter 与 OutputWriterBase：前者按 Part 起点排序、等待完整可读流并串接，后者将总输出流分流至实际目标与哈希计算流。
- DownloadTask 持有 PartCommitter / OutputWriterBase；Part-0 的初始 GET 经 DirectTempFile reader 直通到 OutputWriter，普通后续 Part 由 Scheduler 在完成时交给 PartCommitter。
- OutputWriterBase 维护单调递增的输出位置和对外 ProgressTask；TempFileBase 只承载单个 Part 的临时可写/可读数据，不负责排序、提交或发布目标。
- 保留有效响应体数据，保证分片边界不重叠、不丢失、不重复提交。
- 调度周期、等待阈值、预期完成时间、吞吐折扣、重试和边界余量均可配置。

## 2. 核心名词

### 2.1 DownloadTask

一次用户下载操作的聚合对象：请求、任务生命周期、下载侧进度、逻辑子任务、规范化后的 PartCommitter / OutputWriterBase、最终结果和错误。`DownloadTask.progress` 汇总 SubTask 的下载接收进度；`OutputWriterBase.progress_task` 表示连续写入最终输出的进度。CLI 整体完成度使用输出进度，分片行展示各 SubTask 进度。Session 在接收请求时同步归一化输出目标；成功创建任务后由 DownloadTask 持有输出组件。Engine 创建与该任务绑定的 Scheduler；Task 对 Scheduler 的暴露以只读状态/快照为宜，避免 Task 数据模型依赖 Scheduler 实现。

### 2.2 DownloadEngine

Engine 是任务级并发编排入口：获取 `max_active_tasks` 执行槽、更新任务状态、为本次任务创建 Scheduler、调用下载工作流并在成功/失败/取消时收尾。PartCommitter 与 OutputWriterBase 已由 Session 同步归一化后交给 Task；Engine 负责其任务生命周期边界，但不直接解析 HTTP Range、不读写响应体，也不实现逐分片挑选或提交排序。

### 2.3 DownloadScheduler

每个 DownloadTask 一个 Scheduler，由 DownloadEngine 创建并绑定。它负责任务级下载计划与策略决策：

- 首次请求模式及首个响应如何进入下载。
- 当前 Range 能力是已支持、已拒绝还是未知。
- 首次分片触发条件、首次分片数量估算与范围规划。
- Part-1 候选请求的确认和接纳/关闭。
- 动态拆分候选排序、重试策略、任务终止与最终输出校验。
- 监听 SubTask 完成事件；只将完整 Part 的 `Awaitable[ReadableIO]`、起始位置和预期长度交给 PartCommitter，尚在下载的普通 Part 绝不参与提交。
- 对初始直通 Part，在首 GET 启动前就将 `Awaitable[AsyncReadableIO]` 和 start=0 注册到 PartCommitter；reader-ready awaitable 立即完成。
- 决定每个 Part 的 reader awaitable、范围、预期长度及 seal 屏障；PartCommitter 执行排序/等待/串接。
- 监听传输事实、进度事件、连接完成事件和调度计时器。

Scheduler 可通过工厂注入，便于替换策略和独立测试。Scheduler 请求连接时必须通过 Session 的共享连接额度管理器获取 lease，不能仅凭本地计数猜测空闲连接。Scheduler 决定何时提交某个完整 Part；PartCommitter 负责按偏移等待与串接，OutputWriterBase 负责总流分流到目标和哈希流。三者职责独立。

### 2.4 DownloadSubTask

一个**逻辑下载分片**，表示最终需要写入目标资源的字节范围和下载进度。分片拥有重试计数、DownloadAttempt 历史及对应 TempFileBase。普通分片 TempFile 缓存数据；初始 GET 使用 DirectTempFile 提供的 live reader，由 PartCommitter 直通至 OutputWriter。动态拆分会修改父范围并创建子分片；它不代表一次 HTTP 请求。普通 SubTask 必须完整后才可由 Scheduler 提交；不得边下载边交付该普通 Part。

建议字段（名称待议）：逻辑 id、起始字节、结束字节（可未知）、已确认连续写入字节、状态、有效总量、重试次数、Attempt 引用/历史。

### 2.5 DownloadAttempt

一次**物理 HTTP 请求尝试**的事实对象，不带 `HEAD`、`PART-0`、`PROBE` 等业务使命状态，也不负责晋升/转换业务身份。它记录请求信息（敏感值需脱敏）、尝试序号、响应头、响应状态、响应体消费量、耗时、错误、取消/关闭原因及资源清理状态。

一个逻辑 DownloadSubTask 可关联多个 DownloadAttempt；同一分片的重试仍是同一个 SubTask，而是追加一次新的 Attempt。HEAD 和尚未被接纳为数据分片的范围确认请求属于 Scheduler 的任务级 Attempt，不需要虚构一个 SubTask。

数据归属只存在于 SubTask：被接纳的数据 Attempt 由 Scheduler 关联至对应 SubTask；Attempt 不反向决定自己属于哪个 Part。

### 2.6 DownloadSession / 连接额度管理器

Session 负责共享 HTTP 客户端、事件循环、任务并发及会话总连接上限。单任务可用并发上限为以下值的最小值：请求选项、Session 的总连接上限和 Scheduler 当前能取得的连接额度。并发任务之间的租约要原子分配和释放。

### 2.7 HTTP 传输层

只负责发出给定请求、暴露响应头/响应体迭代、结束或关闭响应，以及报告事实事件。它不自行决定回退、拆分、重试或请求角色变化。

### 2.8 OutputWriterBase：总输出流、分流与哈希

`OutputWriterBase` 是一个下载任务的最终输出端，由 `DownloadTask` 持有。它对外提供唯一的总可写流；写入的数据经一个无持久缓存的 Tee/分流 IO 送往：

1. 真实目标写流：`FileOutputWriter` 的文件流、`BytesIOOutputWriter` 的 `io.BytesIO`，或调用方提供的兼容 Writer。
2. `HashingWriteOnlyIO`：只写、只持有哈希状态（如 `hashlib` 对象）的 sink，不保存文件数据、不执行二次读盘。

Tee 按 PartCommitter 提供的全局字节顺序写入各 sink。只对真实输出已确认接受的字节更新哈希、`position` 和 `ProgressTask`；遇到短写时继续完成该字节段，无法确认接受字节数或任一 sink 失败则 Writer/任务失败，不能发布一个看似完整的摘要。`finish()` 在 flush/关闭真实输出成功后返回最终摘要及结果；不应在任务完成后再读文件算一遍哈希。

Tee 不在应用层做长期缓存、吞吐整形或限速；分流同步跟随单条有序输出流。若真实目标是阻塞式文件 IO，PartCommitter 必须经一个串行异步 IO bridge / 专用 executor 调用它，避免阻塞事件循环，同时保证哈希与落盘顺序严格一致。IO bridge 只允许有界的当前写入块，不得积累无界待写队列。

Session 仍在请求提交时同步归一化输出目标：路径创建 `FileOutputWriter`，BytesIO-compatible 流创建 `BytesIOOutputWriter`，用户自定义输出实现须符合 `OutputWriterBase` 接口。目标不可用、流能力不符、文件不能按策略打开等立即从同步 Request 调用抛错。一个可变输出对象不可同时被多个活动任务共享。`overwrite=False` 必须不覆盖已有文件；直接输出导致失败后留有部分文件是其可见性契约，若需原子发布，应由 FileOutputWriter 内部采用同目录 staging 并在任务成功后发布。

OutputWriterBase 持有哈希与进度状态，但不负责 Part 排序或等待。哈希输入是**已经按最终顺序串入总输出流的字节**，因此无论网络 Part 按何顺序完成，摘要都对应最终输出内容。摘要只在所有输入已提交且 `finish()` 成功后作为有效结果暴露；失败任务可以保留诊断性部分摘要，但不得误报为完整文件哈希。

### 2.9 PartCommitter：按范围串接 Awaitable Reader

`PartCommitter` 是每个下载任务一个的有序提交器，由 `DownloadTask` 持有，Scheduler 决定何时调用它提交普通 Part。提交描述包含：`Awaitable[AsyncReadableIO]`、起始偏移、预期长度（可为空，仅作校验/检错）、Part id 和可选完成通知。

PartCommitter 以偏移维护提交队列，只在下一个输入起始偏移等于当前输出位置时 await 该 reader，并将其完整内容顺序写入 OutputWriter 的总可写流。建议统一 reader 协议为 async `read(n) -> bytes`；普通磁盘文件通过 executor adapter 实现，DirectTempFile 使用异步有界 pipe。前序未完成时，后序已完成 Part 的 reader awaitable 保持未消费/等待；PartCommitter 不启动普通 Part 的下载，也不把尚未完整的普通 Part 提交到输出端。初始 Part 在响应体到来之前注册，awaitable 已就绪，消费者立即开始 drain。

当一个 Reader 完整提交并通过实际长度校验后，PartCommitter 继续检查下一个连续 Part，立即串接可提交的连续队首；末尾 EOF、偏移缺口、长度超限/不足、重复或重叠范围都是任务错误。起始位置为 0、预期长度为空的初始 DirectTempFile reader 只允许作为第一个输出段；单流时由自然 EOF 定长，转入分片时必须由 Scheduler 发起 seal 屏障，实际已串接长度成为后续 Part 的首个偏移。

PartCommitter 维护的写入游标以 OutputWriter 已确认位置为准，不可独立回退。若读取/输出部分失败且有字节已经进入输出，任务终止，不重放该 Part；尚未读取或尚未输出的普通 TempFile 可由 Scheduler 按重试策略重建。普通文件 Reader 的阻塞 read 应经 executor/异步 IO adapter 执行，不能阻塞事件循环。

### 2.10 TempFileBase：缓存与异步获取可读流

`TempFileBase` 只负责 Part 输入侧的写入与可读流获取，不参与 Part 排序、输出提交、哈希或目标发布。接口概念为：写流用于 Attempt body 写入；`get_readable_stream() -> Awaitable[AsyncReadableIO]` 提供读取端。普通 TempFile 只缓存 Part 数据；其可读 awaitable 等待写流关闭/flush 后才打开只读流，避免读写句柄时序冲突。Attempt 失败且旧缓存作废时，Scheduler/任务资源所有者直接丢弃旧实例并创建新的 TempFile，不要求 TempFile 实现 retry/reset 语义。

初始 GET 使用特殊 `DirectTempFile`（TempFileBase 子类）：构造时同步建立一个有界 live pipe reader，并持有立即完成的 reader-ready Future；`get_readable_stream()` 返回该 awaitable，PartCommitter 可在 GET body 到来前注册并立刻取得 reader。Attempt body 写端把字节写到 pipe producer，PartCommitter 并发消费 reader 并写入 OutputWriter。DirectTempFile 不落盘缓存完整 Part，也不另存一份完整 body。

直通 reader 需要定义 producer/consumer EOF、异常传播、取消、关闭与 `seal_part0` 协议。若下载保持单流，原 GET 正常 EOF 是资源 EOF。动态分片时，seal 等待 DirectTempFile 当前写操作完成，在同一有序输入队列插入 marker，并返回到 marker 为止已经成功写入的字节数；PartCommitter 消费至 marker 后报告同一实际偏移，作为 Part-0 终点。seal 后 DirectTempFile 拒绝新写并关闭首 GET response body；marker 前已经确认写入/入队的数据全部属于 Part-0，不得重复输出。尚未被 DirectTempFile 确认接收的响应数据由从 marker 偏移发起的新 Range 请求取得。候选 Part-1 起点与该偏移不符时只确认 Range 能力并关闭其 body，再按 marker 偏移发新请求。seal、producer 写操作及 marker 入队必须序列化，不能有 marker 两侧归属不确定的 chunk。PartCommitter 应在任务开始时启动消费初始 reader；有界 pipe 自然背压，但不做显式限速或无界缓存。

## 3. 对象关系

```mermaid
classDiagram
    class DownloadEngine {
        +run(context, strategy)
        -scheduler_factory
        -active_task_semaphore
    }
    class DownloadScheduler {
        +run()
        +on_attempt_event(event)
        +snapshot()
        -task_plan_state
        -timer
        -connection_leases
    }
    class DownloadTaskRequest {
        +url
        +output_target
    }
    class DownloadTask {
        +request
        +part_committer
        +output_writer
        +status
        +progress
        +subtasks
    }
    class DownloadSubTask {
        +range_start
        +range_end
        +progress
        +retry_count
        +attempts
        +temp_part
    }
    class DownloadAttempt {
        +request_metadata
        +attempt_number
        +response_metadata
        +bytes_received
        +error
        +started_at
        +finished_at
    }
    class DownloadSession {
        +connection_limiter
        +max_active_tasks
        +normalize_output()
    }
    class PartCommitter {
        +submit(reader_awaitable, start, expected_length, part_id)
        +position
        +finish()
    }
    class OutputWriterBase {
        +get_writable_stream()
        +hash_sinks
        +progress_task
        +position
        +finish()
        +abort()
    }
    class FileOutputWriter
    class BytesIOOutputWriter
    class HashingWriteOnlyIO {
        +write(data)
        +hexdigest()
    }
    class TempFileBase {
        +open_writer()
        +get_readable_stream() Awaitable[AsyncReadableIO]
        +close()
    }
    class DirectTempFile {
        +write_body_chunk(data)
        +reader_ready_future
        +seal_marker()
    }
    DownloadEngine ..> DownloadScheduler : create per task
    DownloadScheduler --> DownloadTask : bound to one
    DownloadScheduler --> DownloadSession : acquire/release leases
    DownloadTaskRequest --> DownloadSession : synchronous output normalization
    DownloadTask "1" o-- "0..*" DownloadSubTask
    DownloadSubTask "1" o-- "0..*" DownloadAttempt : accepted data attempts
    DownloadTask "1" o-- "1" PartCommitter
    DownloadTask "1" o-- "1" OutputWriterBase
    DownloadSubTask "1" o-- "0..1" TempFileBase : buffered ordinary part
    DirectTempFile --|> TempFileBase
    DownloadTask "1" o-- "0..1" DirectTempFile : initial GET live input
    OutputWriterBase <|-- FileOutputWriter
    OutputWriterBase <|-- BytesIOOutputWriter
    OutputWriterBase *-- HashingWriteOnlyIO
    DownloadScheduler ..> PartCommitter : submits completed parts
    PartCommitter --> OutputWriterBase : consumes ordered readers
    DownloadScheduler ..> DownloadAttempt : task-level control attempts
    DownloadSession ..> OutputWriterBase : normalize output synchronously
```

## 4. 可配置调度参数

全部策略参数由 Engine 或其 Scheduler factory 注入；任务级 Request/Options 可在 Engine 创建 Scheduler 时覆盖默认值。建议参数至少覆盖：

| 参数 | 说明 | 初始讨论值 |
| --- | --- | ---: |
| `initial_request_mode` | 首请求模式：GET 或 HEAD 后 GET | GET |
| `first_split_stability_seconds` | 首个 GET 至少持续稳定下载多久后才首次分片 | 2 s |
| `first_split_min_remaining_seconds` | 首次分片所需的最小预计剩余时间 | 4 s |
| `target_total_remaining_seconds` | 首次并发数估算希望达到的总剩余时长 | 5 s |
| `single_stream_speed_window_seconds` | 首个 GET 单线程基准速度测量窗口 | 1 s |
| `throughput_efficiency_factor` | 并发预测的保守效率折扣 | 0.7 |
| `first_split_recheck_interval_seconds` | 首次分片条件未满足时重新评估间隔 | 约 1 s |
| `part0_boundary_safety_seconds` | 候选 Part-0 边界之外额外预留的首流下载量 | 约 1 s |
| `completed_peer_split_threshold_seconds` | 一个连接完成后，允许拆分的其他分片最短剩余时间 | 2 s |
| `periodic_split_interval_seconds` | 后续动态拆分周期扫描间隔 | 2 s |
| `periodic_split_min_remaining_seconds` | 周期拆分的剩余时间下限 | 8 s |
| `periodic_split_max_parts_per_cycle` | 单次周期扫描最多新建分片数 | `n`，由配置给出 |
| `min_part_size` | 分片最小大小 | 使用现有选项 |
| `max_connections` | 单任务并发上限 | 使用现有选项 |
| `max_total_connections` | Session 共享连接总上限 | 使用现有选项 |
| `max_retries` | 每个逻辑分片/控制操作允许重试次数 | 使用现有选项 |
| `retry_backoff` | 重试延迟策略（可含上限与抖动） | 使用现有策略 |
| `attempt_timeout` | 单次请求超时 | 使用现有 HTTPX 超时 |

“稳定”需定义为响应头已接受、最近测速窗口存在有效数据吞吐，且该连接未断联或处于退避；只有收到响应头不算稳定。首个 GET 基准速度从最初约 1 秒的单流数据测得，不以之后并发合计速度反向放大首次并发估算。若长度或吞吐未知、吞吐为零/异常波动，暂停数量估算与拆分，不能推导出无界并发。

## 5. 请求与数据归属规则

### 5.1 首请求模式：GET（默认）

1. 立即发送普通 GET，**绝不附加 Range**。
2. 首个 GET 在响应头、响应体和后续调度等待期间都持续下载；在首次分片方案成功建立前，不限制边界、不暂停写入、不丢弃数据。
3. 如果 GET 在拆分前下载完成，直接进入校验/提交，不再发送确认请求或其他 Range 请求。
4. 首 GET 能从响应头明确获知长度与可分片能力时，Scheduler 记下该能力；首 GET 自身仍继续作为普通完整响应流。
5. 若能力提示未知，只有首次分片条件满足、并发上限至少为 2 且能取得额外连接 lease 时，才发送候选 Part-1 Range 请求。

### 5.2 首请求模式：HEAD

1. 先发送 HEAD；成功时提取长度、验证器和 Range 能力信息。
2. HEAD 一旦已经确定能力，就按已知能力处理。尤其 HEAD 明确表示支持 Range 时，首次分片触发后直接并发启动 Part-1 及后续数据请求；Part-1 **不承担嗅探使命**。
3. HEAD 后仍需发送普通 GET；该 GET 不带 Range，成为首个数据流/Part-0 候选，不因 HEAD 结果而跳过。
4. HEAD 失败、断联、响应信息不足时按能力未知处理并继续 GET；是否最终触发额外确认由 Scheduler 判定。
5. 若 HEAD 明确表示不支持 Range，则普通 GET 直接作为单流下载，不创建范围请求。

### 5.3 首次分片：能力已明确支持

1. 条件满足后，以当前首 GET 连续写入位置和一秒安全余量估算候选边界；此边界在切换成功前不是硬边界。
2. 取得实际连接 lease 后，直接发送 Part-1、Part-2 等已计划的普通范围请求；这些请求是数据请求，不是探测请求。
3. Part-0 在所有新分片响应头校验通过、边界完成原子确认之前仍不受候选边界限制。
4. 各 Range 的状态码、`Content-Range`、总大小及验证器（有则必须一致）经过校验后，Scheduler 才接纳对应 Attempt 并确定逻辑 SubTask 数据归属。

### 5.4 首次分片：能力未知

1. 未知能力时不提前发 HEAD + 小型无用 Range 探测；在首次分片条件满足且连接额度可用之后，发送范围为预计 Part-1 数据段的候选 Range 请求。
2. 该请求先由 Scheduler 作为未决的任务级 Attempt 跟踪，不预先强行关联到 SubTask。
3. 收到有效 `206`、范围/长度/验证器均正确且候选边界仍有效时，Scheduler 在锁内确定 Part-0 边界，将候选 Attempt 关联到 Part-1 SubTask，其响应体成为实际下载数据。
4. 若 Part-0 越过候选边界时 Part-1 还未有响应头，**不取消候选请求**，也不限制 Part-0。Part-1 继续到响应头，以完成 Range 能力确认。
5. 若迟到响应头表明 Range 有效，但候选边界已经过期，立即关闭该响应体，不将其数据计入任何分片；保留“Range 已确认支持”的任务能力事实，然后按 Part-0 最新进度决定是否重新规划分片。
6. 若响应头返回 `200`、Range 被忽略或明确不支持，关闭额外响应，记下能力不支持；原始 GET 保留并继续作为单流下载。
7. 若范围响应头无效或请求在响应头前断联，按控制 Attempt 的重试策略重试/重新评估；这不是数据分片重试，也不能仅凭连接断联断定服务端不支持 Range。耗尽控制重试后可按安全策略回退单流。
8. 若原始 GET 在候选确认响应头到达前已完成，取消仍未完成的控制请求，校验并提交；不会为已经完成的下载继续探测。

### 5.5 边界提交和字节连续性

- 候选边界只是一份 Scheduler 计划，不能提前改变 Part-0 写入逻辑。
- 接纳 Part-1 之前，Scheduler 基于当前连续完成的写入位置重新校验边界；边界必须严格晚于已写入字节，且 Range 部分不得重叠。
- 切换采用异步互斥锁/原子计划更新，避免 Part-0 写入、进度更新和 SubTask 范围更新互相竞争。
- Part-0 超过旧候选范围本身不使其受限或取消候选请求；候选响应头确认能力后，用 `seal_part0` 得到 pipe marker 的实际偏移。Part-0 已入队/已输出数据全部保留且不重写，Part-1 起点按实际偏移校验；过期请求只完成能力确认后关闭 body，再从该偏移发起新范围请求。
- 若 Part-0 已经写到文件末尾或重新规划后没有足够剩余数据，就不再启动分片。

### 5.6 TempFile 与按序流提交

> 本节优先级高于前文对“候选边界”的简述：发送 Part-1 后，在其响应头到达前首 GET 不设硬边界，持续写入 DirectTempFile。确认响应头到达后，Scheduler 才发起 `seal_part0` 屏障；marker 必须排在 DirectTempFile producer 已接受的所有 chunk 之后。PartCommitter 消费到 marker 的真实偏移即为 Part-0 长度，marker 前的 pipe 数据全部属于 Part-0，不允许丢弃。之后以该实际偏移规划后续 Range；与实际偏移不一致的旧 Part-1 请求只完成能力确认，关闭 body，再按正确偏移重发。HEAD 已确认支持时不做探测，但范围同样以 seal 得出的 Part-0 长度为准。

1. Session 同步把 Request 的输出目标归一化为 `OutputWriterBase`，创建任务级 `PartCommitter`；二者由 `DownloadTask` 持有。文件路径、BytesIO-compatible 流和自定义 OutputWriterBase 是互斥目标。
2. `OutputWriterBase` 提供唯一总可写流。总流把 PartCommitter 写入的有序 bytes 无缓存分流给真实输出和 `HashingWriteOnlyIO`；PartCommitter 不直接知道磁盘、BytesIO 或哈希算法。
3. 普通 SubTask 使用缓存型 TempFile：Attempt body 写入 TempFile 的写端；下载完成后关闭/flush 写端。Scheduler 调用 `get_readable_stream()` 得到 awaitable reader，并把 reader、Part 起点、预期长度、Part id 交给 PartCommitter。普通 Part 未完成前绝不提交。
4. 初始 GET 使用 `DirectTempFile`。构造它时即建立 reader，并使 `get_readable_stream()` 返回一个立即完成的 awaitable；在 GET body 到来前，Scheduler 就将它注册到 PartCommitter。Attempt body 写入 DirectTempFile producer，PartCommitter consumer 将流内容即时写入 OutputWriter 总流，因此首个 GET 立即接入落盘和哈希管线，不额外写一份完整 TempFile。
5. DirectTempFile 只允许有界 pipe/当前 chunk 的暂存，不缓存完整首 GET。PartCommitter 必须尽早启动 reader consumer；consumer 或磁盘较慢时允许有界背压，不能用无限内存队列伪装无背压。
6. PartCommitter 按 Part 的 `start` 排序；只消费起点等于当前 OutputWriterBase.position 的 reader。后序 TempFile 即使先完成，也在队列等待；前序提交后立即 drain 所有连续且可读的后续 Part。reader 统一提供 async `read(n) -> bytes`；普通磁盘 TempFile 的读通过 executor adapter 执行，不能阻塞 Scheduler 事件循环。
7. 初始 GET 在作为单流下载时，其 DirectTempFile EOF 就是最终 EOF。动态切分触发后，Part-1 响应头返回前首 GET 不设硬边界，继续写入 DirectTempFile pipe。响应头确认 Range 可用后，Scheduler 在当前 producer chunk 边界向有序 pipe 插入 seal marker；marker 前已入队的所有 bytes 均属于 Part-0，包括尚未被 consumer 输出的 pipe 尾部。PartCommitter 消费至 marker 时报告实际 seal offset，Scheduler 据此确定 Part-0 长度及后续 Range。Part-0 此后不再接收数据，首 GET 在协议允许的边界关闭。
    seal marker 是 PartCommitter 的暂停屏障：消费到 marker 后，它不得继续处理 marker 后输入或后续 Part，直到 Scheduler 基于实际 seal offset 原子登记 Part-0 长度和后续范围，并显式释放该屏障。HEAD 已确认 Range 时也遵守此对齐流程，只是不需要额外能力确认。
8. 未知 Range 能力时的候选 Part-1 Range 请求不进入 DirectTempFile；响应头到来前它是单独的确认 Attempt。其响应范围和实际 seal offset 一致时，可作为普通 Part-1 TempFile body；若候选范围已过期/不匹配，则只根据头部确认能力并关闭 body，再从实际 seal offset 重新请求。HEAD 已确定能力时不会额外探测，但 Part-1 范围仍须在 Part-0 seal offset 确认后与实际偏移对齐；不匹配的请求不能被当作有效数据分片。
9. 哈希只在 OutputWriter 总流处分流，所有字节按最终顺序恰好哈希一次；DirectTempFile 不单独算 hash，普通 TempFile 在缓存写入时也不更新最终哈希。
10. OutputWriterBase.position 以真实输出实际接受的字节数单调前进；部分输出错误后记录位置并终止 Task，不能回退指针重放。finish 在全部输入连续提交后 flush/关闭目标并返回摘要；abort 负责任务失败/取消时按目标类型的策略清理或保留部分结果。

```mermaid
sequenceDiagram
    participant A0 as 首 GET Attempt
    participant D as DirectTempFile
    participant C as PartCommitter
    participant O as OutputWriter Tee
    participant F as 文件输出
    participant H as HashingWriteOnlyIO
    participant A1 as Part-1 Attempt
    participant T1 as 普通 TempFile

    Note over D,C: DirectTempFile 构造时 reader-ready Future 已完成
    C->>D: get_readable_stream() awaitable
    C->>O: 注册起点 0 的初始流
    A0->>D: 响应 body 写入 producer
    D-->>C: live reader 持续提供 bytes
    C->>O: 按序写总输出流
    O->>F: 实际文件写入
    O->>H: 同一批已接受 bytes 更新哈希
    Note over A0,D: Part-1 headers 确认后 seal 等待当前写完成，并在队列中插入 marker
    D-->>C: seal marker 到达，返回实际 Part-0 offset
    A1->>T1: Part-1 body 缓存
    Note over A1,T1: Part-1 完整并关闭写端后才提交
    C->>T1: await get_readable_stream()
    T1-->>C: 已完成 Part 的只读流
    C->>O: 从当前 position 顺序串接
```

## 6. 任务级状态机

以下是 Scheduler 的计划状态，与 HTTP Attempt 状态和 SubTask 状态彼此独立；真实实现可以采用事件驱动状态和快照，不必机械照搬枚举名称。

```mermaid
stateDiagram-v2
    [*] --> Initializing
    Initializing --> HeadMetadata: 首请求模式为 HEAD
    Initializing --> InitialGet: 默认 GET
    HeadMetadata --> InitialGet: HEAD 成功且记录元数据
    HeadMetadata --> InitialGet: HEAD 失败/断联/信息不充分
    InitialGet --> SingleStream: 并发上限为 1
    InitialGet --> SingleStream: HEAD/GET 已明确不支持 Range
    InitialGet --> WaitingForInitialSplit: 能力支持或未知且可申请额外连接
    InitialGet --> FinalizingOutput: 首 GET 先完成
    WaitingForInitialSplit --> WaitingForInitialSplit: 稳定时间/剩余时间/额度不足，按周期重评
    WaitingForInitialSplit --> MultipartStarting: 能力已支持且分片条件满足
    WaitingForInitialSplit --> AwaitingSplitResponse: 能力未知且分片条件满足，发送 Part-1 候选
    AwaitingSplitResponse --> MultipartStarting: 有效 206 且候选边界有效
    AwaitingSplitResponse --> WaitingForInitialSplit: 有效 206 但边界已过期，关闭响应体并保留能力
    AwaitingSplitResponse --> SingleStream: 明确 Range 不支持/被忽略
    AwaitingSplitResponse --> WaitingForInitialSplit: 可重试的请求断联或响应校验失败
    AwaitingSplitResponse --> FinalizingOutput: DirectTempFile 首流完成且无须保留候选
    MultipartStarting --> MultipartActive: 范围计划原子确认，创建 SubTasks
    MultipartActive --> MultipartActive: 分片完成后增量有序提交/周期分析/动态拆分
    MultipartActive --> FinalizingOutput: 所有 Part 下载完成且均连续提交
    SingleStream --> SingleStream: 单流重试或继续接收数据
    SingleStream --> FinalizingOutput: 单流 DirectTempFile reader 完成
    FinalizingOutput --> Succeeded: PartCommitter 完成且 OutputWriterBase finish/publish 成功
    FinalizingOutput --> Failed: PartCommitter 或 OutputWriterBase 失败
    Initializing --> Failed: 参数/初始化失败
    HeadMetadata --> Failed: 不可恢复错误
    InitialGet --> Failed: 不可恢复错误或下载重试耗尽
    WaitingForInitialSplit --> Failed: Part-0 下载失败/重试耗尽
    AwaitingSplitResponse --> Failed: Part-0 失败/重试耗尽
    MultipartActive --> Failed: 数据 SubTask 不可恢复失败
    Initializing --> Cancelled: 用户取消/Session 关闭
    HeadMetadata --> Cancelled: 用户取消/Session 关闭
    InitialGet --> Cancelled: 用户取消/Session 关闭
    WaitingForInitialSplit --> Cancelled: 用户取消/Session 关闭
    AwaitingSplitResponse --> Cancelled: 用户取消/Session 关闭
    MultipartStarting --> Cancelled: 用户取消/Session 关闭
    MultipartActive --> Cancelled: 用户取消/Session 关闭
    FinalizingOutput --> Cancelled: 按 PartCommitter/OutputWriterBase 一致性规则处理取消
```

`MultipartActive` 内下载与输出串流并发进行：普通 Part 只有完整后才进入 PartCommitter；初始 DirectTempFile reader 可以从开始持续输出。PartCommitter 仅消费起点等于当前输出位置的 reader。这里不再存在“等待所有分片下载完成后才开始的整文件合并阶段”。`FinalizingOutput` 仅负责 PartCommitter/OutputWriterBase 最终校验、关闭或原子发布。

### 首次并发数估算

首个 GET 的稳定单线程吞吐基准记为 $v_1$（单位 bytes/s），总剩余字节数为 $R$，目标总剩余秒数为 $T$，并发效率折扣为 $\alpha$（讨论值 0.7）。估算达到目标时间所需的最小并发数：

$$
N_{target} = \left\lceil \frac{R}{\alpha v_1 T} \right\rceil
$$

Scheduler 将其与当前已运行连接数、单任务最大连接数、Session 当前可预留连接数、最小分片尺寸及剩余数据量一起约束。若 $v_1$ 未知/不稳定、$R$ 未知、并发额度不足，或预计单流能在首分片最小剩余阈值（讨论值 4 秒）内完成，就推迟/放弃首次分片。$N_{target}$ 是期望并发总量，新增分片数不是简单等于它；要扣除当前可继续利用的连接，并遵守可分割空间。

## 7. 分片级状态机

SubTask 状态代表逻辑分片进度；重试是同一个 SubTask 的多个 Attempt。

```mermaid
stateDiagram-v2
    [*] --> Planned
    Planned --> WaitingForAttempt: 取得/等待连接额度
    WaitingForAttempt --> Requesting: 创建新的 DownloadAttempt
    Requesting --> Receiving: 响应头和 Range 验证通过
    Requesting --> RetryScheduled: 临时连接错误、可重试 HTTP 状态或请求中断
    Receiving --> Completed: 响应体完整且所需范围已写入
    Receiving --> RetryScheduled: 断联、短读或临时网络错误
    Receiving --> Planned: Scheduler 原子动态拆分父范围
    RetryScheduled --> WaitingForAttempt: 未达到重试上限
    RetryScheduled --> Failed: 重试耗尽
    Completed --> [*]
    Failed --> [*]
    Planned --> Cancelled: 任务终止
    WaitingForAttempt --> Cancelled: 任务终止
    Requesting --> Cancelled: 任务终止
    Receiving --> Cancelled: 任务终止
    RetryScheduled --> Cancelled: 任务终止
    Cancelled --> [*]
```

`Completed` 仅代表这个逻辑 Part 的下载数据完整，不等同于它已进入最终输出。普通 Part 还需由 Scheduler 交给 PartCommitter 按 `OutputWriterBase.position` 顺序提交。Part-0 是特殊 live-stream SubTask：其 DirectTempFile reader 可从任务开始就被 PartCommitter 消费；动态拆分时 seal marker 定义实际 Part-0 前缀，后续网络范围由普通 TempFile 承载。

### Part 提交状态（与下载状态分离）

```mermaid
stateDiagram-v2
    [*] --> DirectReaderRegistered: 初始 DirectTempFile reader 已注册
    [*] --> DownloadingToTemp: 普通 Part 写入缓存型 TempFile
    DirectReaderRegistered --> DirectStreamOpen: 初始 GET body producer/consumer 并发
    DirectStreamOpen --> DirectStreamEOF: 单流响应正常 EOF
    DirectStreamOpen --> SealedPart0: Scheduler 原子 seal_part0(length)
    DirectStreamOpen --> Failed: producer/consumer 传输失败
    DownloadingToTemp --> ReadyToSubmit: 整个 SubTask 下载完整
    ReadyToSubmit --> WaitingForPredecessor: 前方有未提交范围
    WaitingForPredecessor --> ReadyToSubmit: OutputWriterBase.position 到达本 Part 起点
    ReadyToSubmit --> Submitting: PartCommitter 消费 reader
    Submitting --> Submitted: 完整追加成功，输出位置前移
    Submitting --> Failed: 追加失败或实际写入量无法确认；不重放
    DirectStreamEOF --> Submitted: 流式输出至 EOF 并校验
    SealedPart0 --> Submitted: 初始段 EOF 封口并衔接下一 Part
    Submitted --> [*]
    Failed --> [*]
```

断联行为：

- 已确认 Range 的分片：记录本 SubTask 连续写入的字节数；下一次 Attempt 以 `range_start + bytes_written` 为 Range 起点续传，且仍需校验总长度和资源验证器。
- 尚未提交的缓冲式 Part：Attempt 失败后丢弃旧 TempFileBase，按重试策略为同一 SubTask 创建新临时内容并重试。Part-0 已经由 DirectTempFile 向 OutputWriterBase 输出时，不得假设能截断并从头重放；Range 与验证器允许时从 OutputWriterBase.position 续传，否则任务失败并调用 OutputWriterBase.abort/保留策略。若使用 staging 输出，清除暂存结果属于整个任务终止，不是在同一任务内回退指针后重试。
- 若分片已收到全部预定字节，响应在关闭/清理阶段异常但数据完整，可根据存储成功写入记录将 SubTask 判为完成；需确保实际写入量确实完整。
- 不可重试的协议不一致、内容编码不支持、文件写入错误、资源验证器变化等应终止任务或触发明确的整体回退，不得无限以网络错误方式重试。

## 8. Attempt 传输状态机

Attempt 生命周期是传输事实，不携带 Part-0/Part-1/HEAD/PROBE 使命转换。使命与数据归属由 Scheduler/SubTask 外部关系表达。

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> WaitingForLease: 等待 Session 连接额度
    WaitingForLease --> Connecting: 已取得 lease
    Connecting --> AwaitingHeaders: 请求发出
    Connecting --> Failed: 连接前失败
    AwaitingHeaders --> HeadersReceived: 收到响应头
    AwaitingHeaders --> Failed: 连接断开/超时/传输错误
    HeadersReceived --> Streaming: Scheduler/协议校验通过并接纳响应体
    HeadersReceived --> Closed: 仅需响应头，或候选范围过期
    HeadersReceived --> Failed: 响应无效
    Streaming --> Completed: 所需响应字节完整
    Streaming --> Failed: 读流中断/不完整/写入失败
    Streaming --> Closed: 达到分片边界后不再需要响应体
    Created --> Cancelled: Scheduler 取消
    WaitingForLease --> Cancelled: Scheduler 取消
    Connecting --> Cancelled: Scheduler 取消
    AwaitingHeaders --> Cancelled: Scheduler 取消
    HeadersReceived --> Cancelled: Scheduler 取消
    Streaming --> Cancelled: Scheduler 取消
    Completed --> [*]
    Closed --> [*]
    Failed --> [*]
    Cancelled --> [*]
```

连接 lease 的释放必须覆盖所有终态路径，包括成功消费、关闭响应体、协议错误、超时、异常和取消。Scheduler 对一个可能成为 Part-1 的 Attempt 可以先创建任务级控制 Attempt；只有响应头和边界均接受后才关联至 Part-1 SubTask。

## 9. 重试、嗅探、回退与取消

### 9.1 HEAD

- HEAD 是元数据控制操作，不作为下载分片，不消费数据 SubTask 的重试计数。
- 网络断联/超时/不可用状态可按独立控制 Attempt 重试参数选择重试；是否重试、次数和退避需要作为 Scheduler 参数定义。
- HEAD 不支持或失败不应自动导致任务失败；继续发送默认的不带 Range 的首 GET，并把未知能力交给后续首次分片决策。
- 若 HEAD 明确支持或不支持 Range，记录任务级能力，之后不再发额外嗅探来重复判断。

### 9.2 未知能力的候选 Part-1

- 只有有效并发上限大于 1、有 Session lease、首 GET 尚未完成且首次触发条件满足时发送。
- 连接断联或响应头无效是“确认失败”，不等于 Range 不支持；可按 Scheduler 配置重试/重新计算候选范围。
- 返回 `200` 或明确忽略 Range 才能判定不支持并回退单流。
- 边界已过期但有效 `206` 响应头确认了 Range：关闭响应体，保存“已支持”结论，调度器可在下一轮重算范围。
- 响应头还没回来时 Part-0 越界：不取消请求，让它完成响应头确认；Part-0 继续不受限地读写。若 Part-0 完成、任务取消或失败，则可由任务终止条件取消未决 Attempt。

### 9.3 数据分片

- 数据分片 Attempt 失败：同一 SubTask 依据已写偏移创建下一次 Attempt，计数和退避属于该逻辑 SubTask。
- 子任务达到最大重试数后整体任务失败，取消其他活动数据 Attempt，等待响应关闭和临时文件清理，不执行合并提交。
- `max_retries=None` 的无限重试只适用于被明确配置为可重试的错误；取消、参数错误、协议完整性错误等不应吞掉。
- 请求方法是 POST 等非幂等方法时重试可能重复副作用，应通过既有 API 提醒或设置安全策略。

### 9.4 动态拆分

- 一个已完成的连接出现空闲额度时：对其余 SubTask 的估计剩余时间排序；符合 configurable 下限（讨论值 2 秒）的最长分片可二分。
- 另一个周期调度器按 configurable 周期（讨论值 2 秒）扫描；对估计剩余超过 configurable 阈值（讨论值 8 秒）的最长前 `n` 个分片拆分。
- 新分片数量受每周期 `n`、任务最大并发、共享连接 lease、`min_part_size`、SubTask 未完成空间及存储有序提交能力共同限制。
- 拆分必须原子更新父/子范围和写入边界，再发子 Attempt；已写入数据归属不能移动或重复。
- 连接等待连接额度期间不应先改分片边界；先取得 lease，再提交计划变更。

### 9.5 合并和任务取消

- PartCommitter 在下载期间按序串接 reader：初始 DirectTempFile live reader 从一开始消费，普通 TempFile reader 仅在整个 SubTask 完整后由 Scheduler 注册。
- OutputWriterBase 的 `ProgressTask` 表示最终有序输出字节；普通 TempFile 写入不推进最终进度，DirectTempFile 数据只有被 PartCommitter 消费并被输出 sink 接受后才推进。
- `DownloadTask.progress` 是下载侧进度，可因后序 Part 先完成而高于输出进度；CLI 总体进度以 OutputWriterBase 为准，各 Part 行显示下载侧状态。
- 所有 reader 正常结束、范围无缺口且 OutputWriter.position 与已知长度相符后，调用 OutputWriter `finish()`，flush/关闭真实目标并返回最终哈希。
- 任务取消时取消调度 timer、Attempt 与 commit reader，释放所有 lease，关闭 DirectTempFile producer/consumer，清理普通 TempFile，并调用 OutputWriter `abort()`。外部 Writer/流的关闭所有权遵循其接口契约。

## 10. 错误分类草案

| 事实/错误 | Scheduler 解释 | 默认行为草案 |
| --- | --- | --- |
| HEAD 断联、超时、非成功状态 | 元信息未知/HEAD 失败 | 可重试；最终继续不带 Range 的 GET |
| GET 响应头无 Content-Length | 大小未知 | 可以单流；不因长度未知规划固定 Range 分片 |
| Range 头提示不存在/不确定 | Range 能力未知 | 等到首分片触发时再发 Part-1 候选范围确认 |
| 候选 Range 响应 206 且范围精确 | 支持 Range | 若边界有效，作为实际 Part-1；否则关闭体、重新规划 |
| 候选 Range 响应 200 | 服务端忽略 Range | 关闭候选响应，保留 Part-0 单流 |
| 已接纳分片响应断联/短读 | 分片 Attempt 临时失败 | 按已写偏移续传同一 SubTask |
| 非预期 Content-Range/总长度/验证器变化 | 完整性风险 | 不盲目重试；终止或整体安全回退 |
| 本地磁盘/OutputWriterBase 写失败 | 本地 I/O 故障 | 任务失败，不当作 HTTP 临时错误重试；记录已确认写入量，禁止回退指针并重放部分提交的 Part |
| 首 GET/DirectTempFile 已直通部分数据后断联且不能 Range 续传 | 外部输出已发生不可逆进展 | 默认不从头静默重试；任务失败并按 OutputWriter abort/保留策略处理。staging 只允许在任务终止后丢弃整个暂存结果，不表示可在同一任务中回退指针重试 |
| 用户取消/Session 关闭 | 终止态 | 取消所有链接并清理，不重试 |

以上表格是策略草案；逐个错误类别的默认次数、可配置项与 CLI/日志外观需后续确认。

## 11. 事件、日志与可观测性

事件可采用异步 Scheduler 消费的不可变事件对象，避免 HTTP 读取任务直接竞争修改调度状态。建议事件包括：

- AttemptCreated / LeaseAcquired / RequestSent / HeadersReceived。
- BytesWritten（逻辑分片的连续有效位置，而非网络收到但未持久化的字节）。
- AttemptFailed / AttemptClosed / AttemptCompleted。
- SplitEvaluated / SplitPlanned / SplitCommitted。
- RetryScheduled / CapabilityDetermined / PartReadyToSubmit / PartSubmitStarted / PartSubmitCompleted。
- WriterAdvanced / WriterFinalizing / WriterPublished / WriterAborted。

日志至少包含 task id、subtask id（如有）、attempt id、Range（脱敏）、状态、尝试次数、错误分类和决定原因。URL 查询串、Authorization、Cookie 和请求体不能直接进入普通日志。

Scheduler 对外诊断应提供快照，包括任务计划状态、Range 能力置信状态、连接 lease 数、SubTask 范围与状态、各 Attempt 的当前阶段和近期调度理由；对业务用户的稳定 API 不暴露内部可变对象。
PartCommitter 快照应包含当前输出 position、等待队列及当前 reader 状态；OutputWriter 快照应包含总长度（若已知）、连续输出进度、所有哈希算法与摘要状态、目标 writer 状态。

## 12. 并发安全与不变量

1. **首 GET 不带 Range。** 所有配置模式下，默认 GET 首请求均无 Range；HEAD 模式是在 HEAD 之后仍发无 Range GET。
2. **下载完成优先。** 首 GET 完成时不因计时器、候选分片或确认请求而复活任务。
3. **Part-0 不早限界。** 未原子提交分片计划前，Part-0 不受候选终点约束。
4. **能力与数据归属分离。** Range 响应头可完成能力确认，但只有接纳后响应体才计入 SubTask。
5. **一次字节只属于一个逻辑范围。** 任一持久化字节区间恰由一个 SubTask 负责；动态拆分后父子范围不重叠且覆盖原未完成区间。
6. **额度先于计划提交。** 新连接 lease 获取成功后才把其范围写入活动计划；所有失败/取消/正常关闭路径释放 lease。
7. **一个 Scheduler 对一个 Task。** Scheduler 内部状态不跨任务共享；共享的只有 Session limiter 和客户端等 Session 资源。
8. **Attempt 是请求事实。** Attempt 不持有可变“Part-0/Part-1/探测”身份枚举；从控制用途接纳为下载的数据归属记录在 Scheduler/SubTask 关联上。
9. **重试的逻辑身份稳定。** 同一 SubTask 重试不创建新的 SubTask；每次网络请求新建 Attempt。
10. **只提交完整 Part。** SubTask 下载未完整时，其 TempFileBase 不能读入最终输出。
11. **提交严格连续有序。** 可消费 Part 的 `start` 必须等于 `OutputWriterBase.position`；不连续时等待，不越序、不留洞。
12. **OutputWriterBase.position 单调。** 按真实输出实际接受的字节数推进；失败时保留可确认的位置并终止，不回退指针重放。无法确认接受量时同样终止。
13. **每个最终字节只进哈希一次。** 所有输入经 OutputWriter Tee 有序分流；DirectTempFile 和普通 TempFile 本身不独立更新最终摘要。
14. **TempFileBase 不发布目标。** 临时 Part 存储不接收 savePath、不执行跨 Part 合并或原子发布。
15. **Session 同步归一化输出。** 不支持的输出目标在请求排入后台和 DownloadTask 创建前抛错；Task 一旦创建就持有唯一归一化的 Writer。
16. **OutputWriterBase 不允许隐式共享。** 调用方提供的 BytesIO/Writer 在活动 Task 间不可并发复用；归属、关闭责任和调用方访问时机在接口中明确。

## 13. 推荐的模块边界（目标）

```text
src/auto_download/task/
    engine.py       # 任务执行槽、Scheduler 创建和生命周期
    scheduler.py    # 每任务下载计划、首次/动态分片和回退策略
    attempt.py      # 请求尝试的事实数据结构和通用生命周期记录
    transfer.py     # HTTP 请求、响应头验证、流读取和存储写入
    define.py       # 公共 Request / Task / SubTask / Options / Result 模型
    session.py      # Session 线程/事件循环/任务调度及共享连接 limiter
src/auto_download/output/
    define.py       # OutputWriterBase、Tee stream 与哈希 sink 契约
    memory.py       # BytesIOOutputWriter
    file.py         # FileOutputWriter、可选暂存与原子发布策略
    hashing.py      # HashingWriteOnlyIO / 多 digest sink
    committer.py    # PartCommitter 的偏移排序、等待和 reader 串接
src/auto_download/tempfile/
    define.py       # 单个逻辑 Part 的异步读写接口
    direct.py       # DirectTempFile 有界 live pipe 与 seal marker
```

是否把 transfer 与 Scheduler 的内部事件类型合并、Attempt 数据类型放在 `attempt.py` 还是 `define.py`、DirectTempFile 放在 `tempfile/` 还是独立 streaming 模块、以及 Scheduler 是否完全替代现有 `DownloadStrategy`，留待逐文件讨论。OutputWriter、PartCommitter 和 TempFileBase 建议分开模块，避免职责重新耦合。迁移应先建立行为测试，再逐步从当前 Strategy 拆分职责，避免一次性重写所有下载、存储和进度逻辑。

## 14. 后续实现与验收建议

1. 先确定配置数据模型与默认值、能力探测规则以及响应错误分类。
2. 为 DownloadAttempt、DownloadSubTask 补充纯模型和状态不变量测试。
3. 给 Session limiter 增加可预留/释放 lease 接口及多任务竞争测试。
4. 实现 Scheduler 的状态与纯调度决策（输入快照、输出动作），再接传输事件。
5. 用 MockTransport + 可控 AsyncByteStream 覆盖：首 GET 快速完成、Range 已知、未知确认成功、确认 200 回退、Part-0 越过边界后 206 迟到、响应头前断联、分片断联续传、并发上限 1 不发额外请求、共享 limiter 无死锁、取消清理。
6. 覆盖输出流：Request 路径/BytesIO/自定义 OutputWriterBase 归一化、非法对象同步抛错、首 GET 进入 DirectTempFile、普通 TempFile 完成前不可提交、Part-1/Part-2 乱序完成时按序串流、每字节所有哈希各计算一次、OutputWriterBase.position 按实际输出单调前移、部分提交错误终止不重放、finish 发布及 abort 清理。
7. 验证初始 reader awaitable 在 GET body 到来前可用、普通 reader 等写端关闭后才可用；覆盖 pipe 慢消费者的有界背压、producer/consumer 错误与取消传播。
8. 覆盖 seal marker 与正在写入的 chunk 竞态、marker 前已排队数据不丢失、实际 Part-0 seal offset 与候选 Part-1 Range 不匹配后关闭并重发，以及 Part-0 部分直通后的 Range 续传/失败路径。
9. 验证多个哈希 sink 对乱序完成的 Part 仍输出正确最终摘要、OutputWriter/外部输出不可并发共享及 `overwrite=False` 目标保护。
10. 最后运行限速本地服务器业务测试与不同 Python 版本的全量测试，并校验最终文件哈希。

通过条件：每个测试场景都能证明请求序列/Range、Attempt 与 SubTask 归属、状态事件、连接额度、实际字节连续性、最终哈希和清理结果；不能只验证成功返回或进度达到 100%。
