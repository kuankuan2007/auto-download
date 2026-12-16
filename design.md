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

Engine 是任务级并发编排入口：获取 `max_active_tasks` 执行槽、更新任务状态、为本次任务创建 Scheduler、调用下载工作流并在成功/失败/取消时收尾。Task 进入任一终态前，生命周期所有者都调用 TempFileManager `clean()` 强制清理该 Task 的所有临时资源。PartCommitter 与 OutputWriterBase 已由 Session 同步归一化后交给 Task；Engine 负责其任务生命周期边界，但不直接解析 HTTP Range、不读写响应体，也不实现逐分片挑选或提交排序。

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

`OutputWriterBase` 是一个下载任务的最终输出端，由 `DownloadTask` 持有。它对外提供唯一的总可写流。内建 File/BytesIO Writer 默认支持下载中摘要计算（SHA-256），也可配置算法列表、关闭下载中计算，或在下载完成后重读计算；两种模式独立配置。自定义 Writer 不自动接入库内同步 Tee 哈希，只能通过其异步摘要能力或事后可读能力提供摘要。

下载中计算启用时，写入的数据经一个无持久缓存的 Tee/分流 IO 送往：

1. 真实目标写流：`FileOutputWriter` 的文件流、`BytesIOOutputWriter` 的 `io.BytesIO`，或调用方提供的兼容 Writer。
2. 一个或多个 `HashingWriteOnlyIO`：只写、只持有哈希状态（如 `hashlib` 对象）的 sink，不保存文件数据。

Tee 按 PartCommitter 提供的全局字节顺序写入真实目标与摘要 sink。只对真实输出已确认接受的字节推进 `position` 和 `ProgressTask`。遇到短写时继续完成该字节段；目标写失败或无法确认接受量时 Task 失败且不重放。哈希失败默认不使下载失败，结果中对应摘要为空；可配置为 fatal。`hash_after_download` 启用时，`finish()` 在输出 flush/关闭成功后按算法列表重读目标计算摘要；事后读取失败遵循相同的哈希失败配置。

Tee 不在应用层做长期缓存、吞吐整形或限速；分流同步跟随单条有序输出流。若真实目标是阻塞式文件 IO，PartCommitter 必须经一个串行异步 IO bridge / 专用 executor 调用它，避免阻塞事件循环，同时保证哈希与落盘顺序严格一致。IO bridge 只允许有界的当前写入块，不得积累无界待写队列。

Session 仍在请求提交时同步归一化输出目标：路径创建 `FileOutputWriter`，BytesIO-compatible 流创建 `BytesIOOutputWriter`，用户自定义输出实现须符合 `OutputWriterBase` 接口。目标不可用、流能力不符、文件不能按策略打开等立即从同步 Request 调用抛错。一个可变输出对象不可同时被多个活动任务共享。`overwrite=False` 必须不覆盖已有文件；直接输出导致失败后留有部分文件是其可见性契约，若需原子发布，应由 FileOutputWriter 内部采用同目录 staging 并在任务成功后发布。

OutputWriterBase 持有输出进度及可选的下载中哈希状态，但不负责 Part 排序或等待。哈希输入是已经按最终顺序串入总输出流的字节，因此无论网络 Part 按何顺序完成，摘要都对应最终输出内容。下载中摘要与完成后摘要是独立结果来源；只有相应模式成功完成后才暴露完整摘要。失败或哈希错误可保留诊断性状态，但不得误报为完整文件哈希。

### 2.9 PartCommitter：按范围串接 Awaitable Reader

`PartCommitter` 是每个下载任务一个的有序提交器，由 `DownloadTask` 持有，Scheduler 决定何时调用它提交普通 Part。提交描述包含：`Awaitable[AsyncReadableIO]`、起始偏移、预期长度（可为空，仅作校验/检错）、Part id 和可选完成通知。

PartCommitter 以偏移维护提交队列，只在下一个输入起始偏移等于当前输出位置时 await 该 reader，并将其完整内容顺序写入 OutputWriter 的总可写流。建议统一 reader 协议为 async `read(n) -> bytes`；普通磁盘文件通过 executor adapter 实现，DirectTempFile 使用异步有界 pipe。前序未完成时，后序已完成 Part 的 reader awaitable 保持未消费/等待；PartCommitter 不启动普通 Part 的下载，也不把尚未完整的普通 Part 提交到输出端。初始 Part 在响应体到来之前注册，awaitable 已就绪，消费者立即开始 drain。

当一个 Reader 完整提交并通过实际长度校验后，PartCommitter 继续检查下一个连续 Part，立即串接可提交的连续队首；末尾 EOF、偏移缺口、长度超限/不足、重复或重叠范围都是任务错误。起始位置为 0、预期长度为空的初始 DirectTempFile reader 只允许作为第一个输出段；单流时由自然 EOF 定长，转入分片时必须由 Scheduler 发起 seal 屏障，实际已串接长度成为后续 Part 的首个偏移。

PartCommitter 维护的写入游标以 OutputWriter 已确认位置为准，不可独立回退。若读取/输出部分失败且有字节已经进入输出，任务终止，不重放该 Part；尚未读取或尚未输出的普通 TempFile 可由 Scheduler 按重试策略重建。Scheduler 不再需要某 TempFile 时调用其 `destroy()`；TempFile 在 reader/writer 等内部资源安全关闭后自行向 TempFileManager 报告可回收。Task 收尾时调用 Manager 的 `clean()` 强制清理全部临时资源。普通文件 Reader 的阻塞 read 应经 executor/异步 IO adapter 执行，不能阻塞事件循环。

### 2.10 TempFileBase：缓存与异步获取可读流

`TempFileBase` 只负责 Part 输入侧的写入、可读流获取与自身销毁请求，不参与 Part 排序、输出提交、哈希或目标发布。接口概念为：写流用于 Attempt body 写入；`get_readable_stream() -> Awaitable[AsyncReadableIO]` 提供读取端；`destroy()` 表示调用方不再需要该 TempFile。普通 TempFile 只缓存 Part 数据；其可读 awaitable 等待写流关闭/flush 后才打开只读流，避免读写句柄时序冲突。Attempt 失败或 Part 提交完成后，Scheduler 在确认不再需要该 TempFile 时调用 `destroy()`；TempFile 自行判断何时资源已可销毁，并在安全时向 TempFileManager 报告可回收。Reader 关闭可作为报告时机之一。TempFileManager 决定实际销毁时机；默认实现收到可回收报告后立即删除。Task 完成、失败或取消时，生命周期所有者调用 `TempFileManager.clean()` 强制清理该 Task 的全部临时资源，无论 TempFile 是否已报告可回收。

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
        +destroy()
    }
    class TempFileManager {
        +report_reclaimable(temp_file)
        +clean(task_id)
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
    TempFileBase ..> TempFileManager : report when safe to reclaim
    DownloadTask --> TempFileManager : clean all resources at task end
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
| `retry` | DefaultRecoveryPolicy 的恢复预算与请求行为 | 使用 `RetryConfig`；旧 `max_retries` 不纳入新接口 |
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
9. 下载中哈希只在 OutputWriter 总流处分流；DirectTempFile 不单独算 hash，普通 TempFile 在缓存写入时也不更新最终哈希。完成后重读哈希是独立可选模式，不与下载中摘要共享状态。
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

SubTask 状态代表逻辑分片进度。每个物理请求都创建新的 Attempt；普通 Part 失败后，已确认前缀与剩余尾段拆成两个新逻辑 Part，父 Part 留作审计记录，不在原 SubTask 上原位续传。

```mermaid
stateDiagram-v2
    [*] --> Planned
    Planned --> WaitingForAttempt: 取得/等待连接额度
    WaitingForAttempt --> Requesting: 创建新的 DownloadAttempt
    Requesting --> Receiving: 响应头和 Range 验证通过
    Requesting --> RecoveryScheduled: 临时连接错误、可恢复 HTTP 状态或请求中断
    Receiving --> Completed: 响应体完整且所需范围已写入
    Receiving --> RecoveryScheduled: 断联、短读或临时网络错误
    Receiving --> Planned: Scheduler 原子动态拆分父范围
    RecoveryScheduled --> WaitingForAttempt: 当前恢复预算允许
    RecoveryScheduled --> Planned: 将已确认前缀与剩余范围拆为新 Part
    RecoveryScheduled --> Failed: 恢复耗尽或 Task 终止
    Completed --> [*]
    Failed --> [*]
    Planned --> Cancelled: 任务终止
    WaitingForAttempt --> Cancelled: 任务终止
    Requesting --> Cancelled: 任务终止
    Receiving --> Cancelled: 任务终止
    RecoveryScheduled --> Cancelled: 任务终止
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

- 数据分片 Attempt 失败：Scheduler 以已确认的 TempFile 前缀为边界，将完成前缀和剩余尾段拆为两个新逻辑 Part；父 Part 归档，恢复预算按新 Part/请求类别定义。
- 任何需恢复但无法恢复的请求失败都会使整个 Task 失败，取消其他活动 Attempt，等待响应关闭；对所有不再需要的 TempFile 调用 `destroy()`，Task 收尾时再调用 TempFileManager `clean()`，不执行合并提交。
- 无限预算只适用于显式配置为可恢复的错误；取消、参数错误、协议完整性错误等不可恢复错误始终终止。Task 级关闭行为遵循 §15 的策略。
- 请求方法是 POST 等非幂等方法时重试可能重复副作用，应通过既有 API 提醒或设置安全策略。

### 9.4 动态拆分

- 一个已完成的连接出现空闲额度时：对其余 SubTask 的估计剩余时间排序；符合 configurable 下限（讨论值 2 秒）的最长分片可二分。
- 另一个周期调度器按 configurable 周期（讨论值 2 秒）扫描；对估计剩余超过 configurable 阈值（讨论值 8 秒）的最长前 `n` 个分片拆分。
- 新分片数量受每周期 `n`、任务最大并发、共享连接 lease、`min_part_size`、SubTask 未完成空间及存储有序提交能力共同限制。
- 默认 Scheduler 只有在取得可用于子请求的剩余连接 lease 后才执行动态拆分；额度不足时不拆分，父 Part 按原范围继续工作。若拆分计划已提交而由此产生的后来请求因额度竞争未能立即取得 lease，该请求进入 Session 准入队列等待；不得让同一逻辑请求的旧 Attempt 与替代它的新 Attempt 并发运行。
- 拆分必须原子更新父/子范围和写入边界，再发子 Attempt；已写入数据归属不能移动或重复。
- 连接等待连接额度期间不应先改分片边界；先取得 lease，再提交计划变更。

### 9.5 合并和任务取消

- PartCommitter 在下载期间按序串接 reader：初始 DirectTempFile live reader 从一开始消费，普通 TempFile reader 仅在整个 SubTask 完整后由 Scheduler 注册。
- OutputWriterBase 的 `ProgressTask` 表示最终有序输出字节；普通 TempFile 写入不推进最终进度，DirectTempFile 数据只有被 PartCommitter 消费并被输出 sink 接受后才推进。
- `DownloadTask.progress` 是下载侧进度，可因后序 Part 先完成而高于输出进度；CLI 总体进度以 OutputWriterBase 为准，各 Part 行显示下载侧状态。
- 所有 reader 正常结束、范围无缺口且 OutputWriter.position 与已知长度相符后，调用 OutputWriter `finish()`，flush/关闭真实目标并返回最终哈希；随后 Task 生命周期所有者调用 TempFileManager `clean()` 强制清理任务全部 TempFile。
- 任务取消时取消调度 timer、Attempt 与 commit reader，释放所有 lease，关闭 DirectTempFile producer/consumer；调用 TempFileManager `clean()` 强制清理该 Task 的全部临时资源，并调用 OutputWriter `abort()`。外部 Writer/流的关闭所有权遵循其接口契约。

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
- RecoveryScheduled（取代旧 RetryScheduled）/ CapabilityDetermined / PartReadyToSubmit / PartSubmitStarted / PartSubmitCompleted。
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
9. **Attempt 与逻辑 Part 分离。** 每次网络请求新建 Attempt；普通 Part 失败后可将已确认前缀和未完成尾段拆为新的 SubTask，父 SubTask 保留为审计记录。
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

是否把 transfer 与 Scheduler 的内部事件类型合并、Attempt 数据类型放在 `attempt.py` 还是 `define.py`、DirectTempFile 放在 `tempfile/` 还是独立 streaming 模块、以及 Scheduler 是否完全替代现有 `DownloadStrategy`，留待逐文件讨论。OutputWriter、PartCommitter 和 TempFileBase 建议分开模块，避免职责重新耦合。实现可先建立行为测试，再逐步从当前 Strategy 拆分职责；这是实施顺序建议，不构成旧 API 或旧行为的兼容要求。

## 14. 后续实现与验收建议

1. 先确定配置数据模型与默认值、能力探测规则以及响应错误分类。
2. 为 DownloadAttempt、DownloadSubTask 补充纯模型和状态不变量测试。
3. 给 Session limiter 增加可预留/释放 lease 接口及多任务竞争测试。
4. 实现 Scheduler 的状态与纯调度决策（输入快照、输出动作），再接传输事件。
5. 用 MockTransport + 可控 AsyncByteStream 覆盖：首 GET 快速完成、Range 已知、未知确认成功、确认 200 回退、Part-0 越过边界后 206 迟到、响应头前断联、分片断联续传、并发上限 1 不发额外请求、共享 limiter 无死锁、取消清理。
6. 覆盖输出流：Request 路径/BytesIO/自定义 OutputWriterBase 归一化、非法对象同步抛错、首 GET 进入 DirectTempFile、普通 TempFile 完成前不可提交、Part-1/Part-2 乱序完成时按序串流、下载中与完成后哈希分别验证、OutputWriterBase.position 按实际输出单调前移、部分提交错误终止不重放、finish 发布及 abort 清理。
7. 验证初始 reader awaitable 在 GET body 到来前可用、普通 reader 等写端关闭后才可用；覆盖 pipe 慢消费者的有界背压、producer/consumer 错误与取消传播。
8. 覆盖 seal marker 与正在写入的 chunk 竞态、marker 前已排队数据不丢失、实际 Part-0 seal offset 与候选 Part-1 Range 不匹配后关闭并重发，以及 Part-0 部分直通后的 Range 续传/失败路径。
9. 验证多个哈希 sink 对乱序完成的 Part 仍输出正确最终摘要、OutputWriter/外部输出不可并发共享及 `overwrite=False` 目标保护。
10. 最后运行限速本地服务器业务测试与不同 Python 版本的全量测试，并校验最终文件哈希。

通过条件：每个测试场景都能证明请求序列/Range、Attempt 与 SubTask 归属、状态事件、连接额度、实际字节连续性、最终哈希和清理结果；不能只验证成功返回或进度达到 100%。

## 15. 恢复与可插拔重试策略

本章整合 `retry.md` 中已形成的恢复设计。`retry.md` 当前作为讨论来源保留；后续若更新本章，应同步标注或归档旧稿，避免两份规范长期分叉。

本章下列决议已由交互讨论确认：重试数按初次请求之外的额外次数计算；Request 显式给出 preset 时以该 preset 全量展开作为基线，Request 只给具体字段时才逐字段覆盖 Session；控制请求按类别计数并保留可选的共享总预算，共享预算默认 `None`；`NO_RETRY` 下任何需恢复的失败使整个 Task 失败并关闭其余 Attempt，但不禁止正常成功流程中的请求；中断按逻辑 Part 的滑动窗口计数；lease 等待计入总期限；`UNLIMITED` 不设次数/总期限上限，但显式配置的期限仍生效。

默认策略每 Task 创建实例，`decision_id` 使用全局唯一标识。Scheduler 拒绝候选时继续读取同一异步迭代器；无其他活动 Attempt 时拒绝 `WaitForOtherAttempts` 并继续取候选。策略可声明是否访问外部服务；若允许，Scheduler 对 `decide` 施加统一超时并在取消/超时时取消迭代。DefaultRecoveryPolicy 使用 RetryConfig 预算；自定义策略默认自管恢复预算，但 Scheduler 仍强制显式 Task 总期限、取消、完整性错误和本地输出故障。

初始 GET 的 Attempt 不做 Range 续接：中断后先 drain DirectTempFile 已接纳的尾部；支持 Range 时，Scheduler 从 drain 后的 `OutputWriter.position` 起只为未完成尾段创建普通新 Part，已输出前缀不重新提交；不支持 Range 时以新的完整 GET 跳过已输出前缀。普通 Part 失败后，TempFile 中已确认前缀和未完成尾段拆为两个新逻辑 Part，父 Part 归档为审计记录。无 ETag/Last-Modified 时默认只校验长度并明确内容混拼风险；可配置严格完整校验，严格模式没有可靠验证器或完整前缀指纹时失败。

哈希支持下载中计算与下载完成后重读计算两种独立模式，各自可配置开关和算法列表。内建 Writer 默认 SHA-256 下载中计算；哈希失败默认不使下载失败，结果摘要为空，可配置为中断。自定义 Writer 不参加库内同步 Tee 哈希；显式要求哈希时，若 Writer 支持异步摘要或可事后读取则按配置计算，否则按哈希失败策略返回空摘要或失败。PartCommitter 采用每 Task 单消费者 Actor。外部 Writer 默认由 Task 持有并在结束时关闭（可配置）；从当前游标写入，不 seek/truncate。直接文件输出为默认方式；需要原子发布时显式启用 staging。

RetryPreset 保留六档及当前预算建议值；零 `max_no_progress_seconds` 按已确认语义关闭停滞检测。Scheduler 参数使用独立 `SchedulerConfig`，Session 提供基线、Request 覆盖允许的任务级字段；首请求模式遵循同一默认/覆盖层级。旧 `max_retries` 立即移除，不做兼容映射。

### 15.1 职责边界

- `RecoveryPolicy` / `RecoveryDecisionProvider` 是恢复决策器：接收不可变事件与快照，建议恢复动作，不执行网络、文件或连接池操作。
- `DownloadAttempt` 保留每次 HTTP 尝试的阶段、计时、响应事实和原始异常。连接、响应头、body 的传输异常由对应 Attempt 捕获；Scheduler 将异常对象及异常链传给策略，不仅传错误字符串。
- `DownloadScheduler` 决定何时调用策略、维护预算计数、检查候选安全性、等待连接额度并执行动作。分片扫描、连接完成后的拆分、拆分周期、空闲连接选择及具体范围规划都属于 Scheduler，不属于恢复策略。
- `DownloadEngine` / `DownloadSession` 管理任务执行槽、Session 资源及共享连接 lease。策略只能看到额度的只读摘要，不能申请或释放 lease。
- `PartCommitter` / `OutputWriterBase` 保持输出偏移单调与 Part 有序；下载中哈希按有序输出计算，完成后哈希作为独立可选重读模式；恢复策略不能更改已经提交的字节。
- Scheduler 的停滞检测器决定何时产生 `Stalled` 事件；RecoveryPolicy 只处理已发生的事件，不自行计时或 sleep。

若需改变拆分频率、拆分候选、首次并发估算或连接分配，应配置或继承 Scheduler，而不是扩展 RecoveryPolicy。

### 15.2 部分配置类型与预设

Session 与单次 Request 以普通 dict 传入；`TypedDict(total=False)` 仅负责静态类型检查，不要求运行时实例化配置对象，也不替代运行时校验。CLI 配置当前不纳入本设计。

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
    preset: RetryPreset
    max_retries_per_part: int | None
    max_retries_per_head_request: int | None
    max_retries_per_range_confirmation: int | None
    max_retries_per_control_request: int | None
    max_stalled_recoveries: int | None
    max_interruptions_per_window: int | None
    interruption_window_seconds: float
    max_no_progress_seconds: float | None  # 0 disables stall detection
    total_timeout_seconds: float | None
    initial_backoff_seconds: float
    max_backoff_seconds: float
    backoff_multiplier: float
    jitter_ratio: float
    allow_range_resume: bool
    allow_part_restart: bool
    allow_full_get_prefix_skip: bool
    require_resource_consistency: bool
    resource_consistency_mode: str  # "length_only" | "strict"
    hash_failure_is_fatal: bool
    hash_during_download: bool
    hash_after_download: bool
    hash_algorithms_during_download: list[str]
    hash_algorithms_after_download: list[str]


class SessionOptions(TypedDict, total=False):
    retry: RetryConfig


class RequestOptions(TypedDict, total=False):
    retry: RetryConfig
```

字段含义和默认值责任：

| 字段 | 作用范围 | DefaultRecoveryPolicy 默认解释 |
| --- | --- | --- |
| `preset` | 配置档位 | 未指定使用 `NORMAL` |
| `max_retries_per_part` | 一个逻辑普通 Part | 额外 Attempt 次数；`None` 不限次数 |
| `max_retries_per_head_request` | HEAD 控制请求 | 按类别独立的额外 Attempt 预算 |
| `max_retries_per_range_confirmation` | Range 能力确认请求 | 按类别独立的额外 Attempt 预算 |
| `max_retries_per_control_request` | 所有控制请求 | 分类预算之外的可选共享额外 Attempt 上限；默认 `None` |
| `max_stalled_recoveries` | Scheduler 已发出的 `Stalled` 事件 | 允许的停滞恢复决策次数，不决定停滞检测何时触发 |
| `max_interruptions_per_window` | 每个逻辑 Part 的滑动时间窗口 | 窗口内允许的连接中断次数；`None` 不限次数 |
| `interruption_window_seconds` | 中断统计窗口 | 与中断预算配套，用于识别反复断续 |
| `max_no_progress_seconds` | 无有效字节进展阶段 | `0` 关闭停滞检测；正数为停滞阈值；`None` 不设该阈值 |
| `total_timeout_seconds` | 整个 Task | 绝对总期限；`None` 不设总期限 |
| `initial_backoff_seconds` | 重试等待 | 指数退避基数 |
| `max_backoff_seconds` | 重试等待 | 退避延迟上限 |
| `backoff_multiplier` | 重试等待 | 每次退避的增长倍率 |
| `jitter_ratio` | 重试等待 | 退避随机抖动比例 |
| `allow_range_resume` | 普通 Part 剩余区间 | 为未完成尾段创建普通 Range Part；初始 GET Attempt 本身不续接 |
| `allow_part_restart` | 未提交的普通 TempFile Part | 按已确认前缀拆分为完成前缀 Part 与待下载尾段 Part |
| `allow_full_get_prefix_skip` | 初始 GET 已有输出前缀 | Range 不可用/拒绝时完整 GET，跳过已输出前缀 |
| `require_resource_consistency` / `resource_consistency_mode` | 全部恢复路径 | 默认 `length_only`；严格模式要求可靠版本验证器或完整前缀指纹 |
| `hash_during_download` / `hash_after_download` | 最终摘要 | 两种模式独立开关，各自算法列表独立配置 |
| `hash_failure_is_fatal` | 哈希错误 | 默认 `False`；不中断时结果摘要为空，设为真则任务失败 |

预设档位映射建议如下。它们只预填恢复预算，不改变 Scheduler 的分片算法、连接额度或停滞通知时机；数值是讨论值而非最终承诺。

| 预算字段 | NO_RETRY | CONSERVATIVE | NORMAL | RESILIENT | VERY_RESILIENT | UNLIMITED |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `max_retries_per_part` | 0 | 1 | 3 | 12 | 64 | `None` |
| `max_retries_per_head_request` | 0 | 1 | 2 | 4 | 12 | `None` |
| `max_retries_per_range_confirmation` | 0 | 1 | 2 | 4 | 12 | `None` |
| `max_retries_per_control_request`（共享控制上限） | `None` | `None` | `None` | `None` | `None` | `None` |
| `max_stalled_recoveries` | 0 | 1 | 3 | 8 | 24 | `None` |
| `max_interruptions_per_window` | 0 | 3 | 8 | 24 | 64 | `None` |
| `interruption_window_seconds` | 60 | 60 | 120 | 300 | 600 | 300 |
| `max_no_progress_seconds` | 0（关闭检测） | 15 | 30 | 90 | 180 | `None` |
| `total_timeout_seconds` | `None` | 300 | 1800 | 7200 | 21600 | `None` |

`NO_RETRY` 表示任何需要恢复的失败都使整个 Task 失败，并取消/关闭其余活动 Attempt；它不禁止成功请求流程中正常发起的 HEAD、首 GET 或已确认能力后的分片。`UNLIMITED` 的预设值不设次数或总期限上限；用户显式指定的 `total_timeout_seconds` 仍生效。取消、协议/资源完整性错误和本地输出失败始终终止。中断窗口在 `UNLIMITED` 中仅用于诊断。

#### 默认配置归并

1. Session 未配置 `retry` 时使用 `NORMAL` 预设展开值。
2. Session 提供部分 dict 时，以该 dict 指定的 preset（未指定则 `NORMAL`）为基线，再应用显式字段。
3. Request 未提供 `retry` 时继承 Session 的归一化快照；Request 只提供具体字段时，只覆盖显式指定字段。
4. Request 显式指定 preset 时，以 Request preset 全量展开作为本次基线，再应用该 dict 的显式字段；未显式给出的字段不继承 Session 的旧值。
5. 字段省略表示继承/使用预设值；显式 `None` 仅对允许无限或无期限的字段表示无上限。不能用 `None` 同时表示“未提供”。
6. Scheduler 创建任务时完成运行时校验并冻结配置；建议归一化为 frozen dataclass，具体校验错误类型仍待定。后台任务不读取调用方之后修改的原始 dict。
7. Scheduler 继续持有计时、退避执行和连接等待；RetryConfig 的预算由 DefaultRecoveryPolicy 使用，backoff 由 Scheduler 执行。自定义策略自管恢复预算；Scheduler 仍强制显式总期限和安全终止条件。

### 15.3 恢复决策上下文

策略只接收不可变快照，不接收可变 Task、HTTP Response、TempFile、OutputWriter、PartCommitter 或连接 lease。上下文由恢复事件、请求因果元数据和任务/Part 进度组成。

#### 恢复事件及异常

连接建立、响应头读取、body 读取中的网络异常由对应 `DownloadAttempt` 捕获并触发恢复求策。策略收到原始异常对象及 traceback/异常链，而不是仅收到格式化字符串。事件分类至少区分：连接前失败、响应头前断联、响应头后拒绝、body 中断、短读、停滞、前缀跳过校验失败，以及协议完整性、本地 IO、取消等终止类错误。Scheduler 可强制执行安全失败，不受策略候选覆盖。

#### RequestMetadata

```text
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

首请求没有 `triggered_by_decision_id`。由候选动作创建的 Attempt 直接引用其 `decision_id` 和决策时间。所有时间采用单调时钟，未发生的阶段为 `None`。`request_kind` 在 Attempt 发起时固定，不因后来被接纳为 Part 或响应过期而改写。

#### 字节与状态快照

至少区分下列字节计数，单位均为 bytes：

- `attempt_body_bytes_received`：该 Attempt 实际从网络读取的 body 字节。
- `attempt_bytes_written_to_temp`：该 Attempt 实际写入 TempFile 的字节。
- `part_written`：普通 SubTask 在 TempFile 中连续且已被 write 成功接受的前缀；当前不承诺崩溃后的持久化恢复。
- `output_position`：已经按全局顺序被真实目标接受并参与最终哈希的连续字节；不可回退。
- `direct_tempfile_confirmed_bytes`：初始流 producer 已接纳的连续字节，包含 pipe 中尚未由 PartCommitter 输出的尾部。
- `direct_tempfile_committed_bytes`：PartCommitter 已将 DirectTempFile 内容写入 OutputWriter 的字节；应与对应输出前缀位置一致。
- `prefix_bytes_discarded`：完整 GET 重拉时跳过的前缀流量；不计入最终进度和哈希。
- 可选 `task_network_bytes` / `task_effective_bytes`：累计传输流量与最终有效内容量，必须分别记账。

上下文还包括 Task/Range 能力/资源验证器、当前 SubTask 范围和状态、Attempt 活动集合、其他 Part 是否仍推进、OutputWriter 位置、PartCommitter 队列、输出可续写能力及连接额度的只读摘要。连接额度由 Engine/Scheduler 管理，策略不得自行获取或修改。

停滞快照包含最近有效字节进展时间、最近连接活动时间、无进展持续时间和滑动窗口中断数。停滞观察窗口由 Scheduler 决定并配置；策略不自行计时或 sleep。

### 15.4 异步候选动作接口

默认及自定义恢复策略都以异步候选迭代器工作。RecoveryPolicy 默认每 Task 创建实例；自定义策略可声明是否访问外部服务。允许外部访问时，Scheduler 对一次 `decide` 施加统一超时并在取消/超时时取消迭代。策略不得绕过 Scheduler 对 Task 总期限、取消、完整性错误和本地输出故障的强制终止。`decision_id` 使用全局唯一标识：

```python
async def decide(event, context) -> AsyncIterator[RecoveryAction]:
    ...
```

每个候选是不可变 `dataclass`，包含稳定唯一的 `decision_id`、动作种类和参数；不携带活的流、连接或临时文件，不产生 I/O 副作用。yield 顺序表示优先级。Scheduler 校验当前状态和安全不变量后执行首个可接受候选；不适用/资源状态变化的候选可继续取下一个。

Scheduler 执行完候选后只保存 `decision_id`、动作类型和精简审计结果，不长期持有整个 dataclass；RecoveryPolicy 也不保存已 yield 的对象。候选被调用方、策略、Scheduler 释放最后引用后可正常垃圾回收。若需审计，只存不含流和大对象的不可变记录。候选触发的 Attempt 直接将该 `decision_id` 写入 `RequestMetadata.triggered_by_decision_id`。

### 15.5 候选动作及其边界

#### `Fail(error)`

中止 Task。错误为结构化错误，携带失败分类、用户可读说明和 Attempt 原始异常链。协议完整性风险、不可恢复的本地输出故障、资源版本混拼无法排除等均可导致失败，Scheduler 的强制安全规则优先于策略。

#### `RetrySameRequest`

创建同一逻辑请求的新 Attempt，不复用损坏连接。适用于连接建立失败、响应头前断联，或尚无可保留 body 字节且重复该请求语义可接受的情况。每次新 Attempt 记录触发它的决策 id。

#### `RestartPart`

仅对尚未提交的普通缓存 Part 有效：Scheduler 将已确认的完整前缀和未完成尾段拆为两个新逻辑 Part，父 Part 归档为审计记录；前缀 Part 使用原缓存的限长 reader，尾段从其新起点重新请求。不得重写已经进入 OutputWriter 的字节。前缀 reader 的限长、队列原子更新和失败回滚细节仍待实现设计。

#### 初始 GET 中断后的恢复

初始 GET 的 Attempt 不提供续接动作。Attempt 中断后，Scheduler 先将 DirectTempFile 已接纳的 pipe 尾部 drain 到 OutputWriter；Range 支持时把剩余范围创建为普通数据 Part，按普通 Part 规则下载。Range 不支持时可选择 `RestartGetSkippingPrefix(offset)`。初始 GET 响应自身不被恢复或复用。普通 Part 也不在原 SubTask 上原位 `ResumePart(offset)`；其完整前缀与剩余尾段按 `RestartPart` 拆为两个新逻辑 Part。

#### `RestartGetSkippingPrefix(offset)`

Range 不支持/被忽略时，可重新发完整无 Range GET，通过前缀跳过适配器消费前 `[0, offset)`，仅将后缀以 `start=offset` 交给 PartCommitter。跳过字节不进入最终输出进度/哈希。offset 必须等于已确认输出前缀；开始新 GET 前先 drain DirectTempFile pipe 尾部。默认 `resource_consistency_mode="length_only"` 只校验长度，允许但明确存在不同版本混拼风险；严格模式需可靠版本验证器或完整前缀指纹，否则失败。

#### `FallbackToSingleStream(reason)`

只表示建议尝试回退，不承诺复用当前连接。若初始 GET 已中断，Scheduler 根据 Range 能力及输出偏移选择创建普通剩余 Part 或完整 GET 跳过前缀。若已有其他 Part 活动，Scheduler 先协调取消、缓存和提交队列，再确认不会形成范围缺口/重叠；策略不直接关闭连接或操作输出对象。

#### `WaitForOtherAttempts`

建议暂不恢复当前 SubTask，等待其它活动 Attempt 产生有效进展后重新评估。它不含 delay；等待、唤醒和再次求策都由 Scheduler 的事件/计时机制处理。

**策略不提供拆分动作。** 不提供 `SplitRemaining`、ranges 列表或新增 Part 数量；拆分发现、候选排序、连接额度和范围规划完全属于 Scheduler。也不提供 `delay`/sleep，不允许直接操作 HTTP Response、TempFile、PartCommitter、OutputWriter、Task 或连接 lease。

### 15.6 策略异常、迭代耗尽与失败链

- 若某动作已经被 Scheduler 接受并成功排程，当前求策结束；动作对象不再保留。
- 若候选不适用或因状态/额度不能执行，Scheduler 可请求迭代器的下一个候选。因连接额度暂不可用而等待属于 Scheduler 行为，不要求策略返回延迟。
- 若异步迭代器自然耗尽且没有任何候选被接受/排程，默认等价于失败：Scheduler 创建提示性 `NoRecoveryActionAvailable`，说明没有可执行恢复策略并结束 Task。
- 若求策由 `DownloadAttempt` 链接/传输异常触发，原始异常对象必须成为提示错误的 `__cause__`，保留 traceback；若由 Scheduler 的 `Stalled` 事件触发且无 Attempt 异常，不伪造 cause。
- 若策略返回 `WaitForOtherAttempts` 但没有其他活动 Attempt，Scheduler 拒绝该候选并继续读取同一迭代器。
- 策略自身抛出的异常包装为 `RecoveryPolicyError` 并保留异常链；不把策略 bug 重新当作网络事件反复调用策略。
- 取消、不可恢复完整性错误、OutputWriter 失败或已终止 Task 不再求策或执行恢复候选。

### 15.7 默认预设的决策流程

`DefaultRecoveryPolicy` 每 Task 实例将部分 RetryConfig 与 `RetryPreset` 归一化，再按失败阶段、请求种类、可保留字节、资源验证状态及预算产出动作候选。预算针对额外恢复 Attempt；正常流程中有意发起的 HEAD、初始 GET 和确认能力后启动的必要 Part 不因 `NO_RETRY` 被禁止。自定义策略默认自管恢复次数与停滞预算；Scheduler 仍强制总期限与安全终止条件。

建议的初始候选原则（具体优先级/数值待定）：

| 事件/状态 | 默认候选思路 |
| --- | --- |
| 连接建立失败、响应头前断联 | RetrySameRequest；预算耗尽则 Fail |
| 响应头已到但未接收 body | 按请求幂等性和状态校验决定 RetrySameRequest 或 Fail |
| 普通 Part body 中断且有已确认前缀 | RestartPart；Scheduler 将前缀与剩余尾段拆成两个新逻辑 Part |
| 普通 Part 缓存不可用 | 从可证明的安全边界重新规划；无法证明连续性则 Fail |
| 初始 GET 中断、Range 已确认可用 | 先 drain DirectTempFile 尾部，再由 Scheduler 创建普通剩余 Part |
| 初始 GET 中断、Range 被拒绝/忽略 | RestartGetSkippingPrefix；默认长度校验并记录混拼风险，严格模式校验失败则 Fail |
| Range 能力未知 | 由 Scheduler 安排确认 Attempt；确认后再求策，不把一次断联误判为不支持 |
| 某连接中断但其它 Attempt 有有效进展 | 可 WaitForOtherAttempts；停滞/失败预算由 Scheduler 与配置约束 |
| OutputWriter/本地 IO 失败、资源完整性无法证明、取消 | Fail，不可被恢复预设覆盖 |

恢复配置限定 DefaultRecoveryPolicy 的候选预算与允许的路径；自定义策略自管恢复预算。候选实际执行仍要通过 Scheduler/PartCommitter/OutputWriter 的安全校验。

## 16. 未决问题、参数与跨章节冲突清单

本节刻意列出尚未定稿项，后续讨论逐项决议。凡涉及数据正确性或 API 语义的项目，在达成决议前不得实现为隐式默认。

### 16.1 重试配置语义

已决：次数表示初次请求之外的额外重试数；Request 显式 preset 全量替换 Session 基线，Request 只给具体字段时才与 Session 逐字段合并；控制请求按 HEAD、Range 能力确认等类别分别计数，并保留默认 `None` 的共享控制预算；分类预算沿用各 preset 值。`NO_RETRY` 下任何需恢复失败均使整个 Task 失败并关闭其余请求，但不禁止正常流程请求。中断窗口按逻辑 Part 统计；lease 等待计入总期限；`UNLIMITED` 默认不设总期限，但显式期限仍有效。`max_no_progress_seconds=0` 关闭停滞检测。

仍待定：退避 jitter 的分布；连接等待和 attempt timeout 与总期限的精确起算/取消竞态；各类别控制请求预算字段的最终命名；窗口边界、请求失败后何时重置 Part 中断计数；超时错误类型及异常链。

### 16.2 策略对象和 RecoveryAction 生命周期

已决：策略每 Task 创建；`decision_id` 全局唯一；候选不适用时继续同一迭代器；无其他活动 Attempt 时拒绝 `WaitForOtherAttempts` 并继续取候选；策略可声明外部访问能力，Scheduler 对决策统一限时并在取消/超时时取消迭代。

仍待定：异步迭代器取消/异常时的引用释放测试；审计快照需保留的纯值字段；候选等待 lease 后再验证与状态变化之间的线性化点；外部服务副作用是否要求幂等以及 timeout 时如何审计；`RecoveryPolicyError` 对取消异常的包装边界。

### 16.3 DirectTempFile 中断与 seal 的准确性

已决：`direct_tempfile_confirmed_bytes` 按 producer 成功将连续 chunk 接纳到有界 pipe 计数；HEAD 已知 Range 时可提前发请求并缓存普通 TempFile，仍以 seal 偏移复核；中断后必须先 drain 已接纳尾部，再按新输出偏移创建普通剩余 Part；初始 GET Attempt 不恢复。无验证器时默认长度校验并明确混拼风险，严格模式要求可靠版本验证器或完整前缀指纹，否则失败。

仍待定：seal 是否只能在确认响应头到达后发起；初始响应 body seal 后的关闭/连接复用及关闭异常分类；HEAD 已知 Range 时请求范围如何暂定、错误候选缓存如何限量；pipe consumer/OutputWriter 写失败与首 GET 同时中断的事件优先级；fingerprint 算法、内存/存储成本和可配置完整性等级。

### 16.4 普通 TempFile 与 Part 恢复

已决：`part_written` 按 TempFile write 成功接受的连续字节计；完整预期字节但 flush/close 报错时，只有存储层能证明数据完整才标记完成。Scheduler 不再需要某 TempFile 时调用其 `destroy()`；TempFile 自行决定何时向 TempFileManager 报告可回收（例如 reader 关闭后）；Manager 自行决定实际销毁时机，默认立即删除。Task 成功、失败或取消进入终态时，生命周期所有者调用 Manager `clean()` 强制清理该 Task 的全部临时资源。Part 失败时已完成前缀与剩余尾段拆为两个新逻辑 Part，父 Part 留作审计记录。

仍待定：TempFile 是否支持安全 append、短读后复用写端还是新建缓存；前缀限长 reader 与 PartCommitter 队列原子更新；拆分中途失败时的计划回滚/重试；父子 Part 的 Attempt 历史和进度统计；flush/close/cleanup 错误聚合及错误链；TempFileManager `clean()` 的异步等待/超时边界，以及 clean 与正在关闭的 reader/writer 并发时的协调方式。销毁报告应幂等，重复 `destroy()`/报告的具体接口错误语义可在实现时定。

### 16.5 OutputWriter、PartCommitter 和哈希

已决：支持下载中与完成后重读两种独立哈希模式，算法列表分别配置；内建 Writer 默认 SHA-256 下载中计算；哈希失败默认不使下载失败，结果摘要为空，可配置为 fatal。自定义 Writer 不参加库内同步 Tee，显式要求摘要时尝试其异步摘要能力或事后读取。PartCommitter 为每 Task 单消费者 Actor。外部 Writer 默认 Task 持有并关闭（可配置），从当前游标写入且不 seek/truncate。直接文件输出默认启用，staging 原子发布需显式选择。

仍待定：流式哈希失败后的完成后重读回退顺序、读回目标协议及文件变化保护；多算法中部分成功时结果结构；异步 hash result 类型；Task 对外暴露摘要字段与算法标识；外部 Writer 成功/失败/取消分别关闭的默认细分；Writer close 异常与下载结果的优先级；PartCommitter Actor 的取消/finish/seal 线性化 API；短写处理和 Tee 各 sink 的实际接受量语义；`overwrite=False` 与 staging 发布的原子性/平台差异。

### 16.6 RetryConfig / Preset 默认值与 Scheduler 配置

已决：保留六档 preset 和现有建议预算值；`SchedulerConfig` 独立建模，Session 提供基线、Request 覆盖允许的任务级字段；首请求模式同样由 Session 默认、Request 覆盖；RetryConfig 运行时归一化建议用 frozen dataclass；自定义策略自管恢复次数与停滞预算，Scheduler 强制总期限和安全终止条件。

仍待定：SchedulerConfig 每个参数最终默认值及哪些允许 Request 覆盖；停滞检测 `0`/`None` 与独立检测周期的 API 命名；Task/Part 中断窗口的精确计数与重置事件；配置运行时校验错误类型；自定义策略预算模式的声明协议和审计字段。

### 16.7 跨章节冲突与术语统一

已按本轮决议统一：

1. 恢复预算由 §15 的 RetryConfig 提供；`retry_backoff` 仍由 Scheduler 执行，具体字段是否并入 RetryConfig 待实现 API 设计确认。
2. 任务状态图仍描述 Scheduler 的粗粒度运行阶段；恢复动作仅由 RecoveryPolicy 候选表达，最终状态转移与执行权属于 Scheduler。`NO_RETRY` 的恢复失败按 Task 整体失败并关闭其余 Attempt。
3. DirectTempFile producer 成功将连续 chunk 接纳到有界 pipe 即计入 `direct_tempfile_confirmed_bytes`；初始 GET 中断后先 drain pipe 尾部。Range 支持时创建普通剩余 Part，不恢复原 GET Attempt；seal 与 HTTP 关闭竞态仍列为未决。
4. 无验证器时默认只校验长度，并明确可能混拼不同内容版本；严格一致性模式要求可靠版本验证器或完整前缀指纹，否则失败。
5. 网络请求次数、逻辑 Part 恢复次数和 RecoveryAction 数是不同计数。`max_retries_*` 统一表示初次请求之外的额外恢复 Attempt；Attempt 仍记录每个物理 HTTP 请求。
6. `decision_id` 全局唯一；只有被 Scheduler 接受并创建请求的候选才写入后续 RequestMetadata。候选被拒绝不产生 Attempt cause。
7. Scheduler 接受恢复候选并实际排程恢复操作时发出 `RecoveryScheduled`；该事件不代表策略动作携带 delay，退避仍由 Scheduler 管理。
8. reader 类型统一为 `Awaitable[AsyncReadableIO]`；同步文件 IO 通过异步 adapter/executor 实现。
9. `NO_RETRY` 失败即任务整体终止；`max_no_progress_seconds=0` 关闭停滞检测，两者互不替代。
10. `retry.md` 保留为讨论原稿；当前综合设计和已决项以本文件为准。未来如继续修改恢复规范，应同步维护或明确归档 `retry.md`，避免双源漂移。

仍需在实现/API 设计阶段确认：公开事件枚举、`retry_backoff` 与退避字段的归并、失败时取消所有 Attempt 的等待/超时边界、TempFileManager `clean()` 等待正在关闭的 reader/writer 的策略，以及 Reader/OutputWriter 的短写与关闭错误契约。
