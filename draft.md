# 下载恢复、请求准入与资源生命周期设计

## 0. 架构基线

- `DownloadEngine` 管理 Task 执行槽、任务生命周期并为每个 Task 创建 Scheduler；每个 `DownloadScheduler` 只服务一个 Task。
- Session 共享 HTTP 客户端、事件循环、任务并发及总连接上限。Engine/Scheduler 获取连接时使用 lease；所有终态路径都释放 lease。
- 一次物理 HTTP 请求对应一个 `DownloadAttempt`；逻辑范围由 `DownloadSubTask` 表示。Attempt 保留不可变的请求时 Part/range 快照，以及单独的当前数据归属 Part 关联。普通 Part 拆分恢复时，若已有下载进度，前缀 Part 替换原 SubTask，并成为相关既有 Attempt 的当前 Part 关联；Attempt 不复制或重建，其请求时携带的 Range 及对应 Part 快照保持不变；未完成尾段由新逻辑 Part 和新 Attempt 承担。
- `DownloadTask` 持有 `PartCommitter` 和 `OutputWriterBase`。所有 Part 均通过绑定 Part 元数据的 `Awaitable[Reader]` 提交给 PartCommitter。Part-0 使用专用 TempFile 实现：任务初始化时以偏移 0 提交绑定 `[0, x)` Part 的 Reader awaitable；其 Reader 是初始 GET 的 live 下载流。该特殊 TempFile 抹平 Part-0 的管线差异，PartCommitter 按通用 Part Reader 处理。
- RecoveryPolicy 只根据不可变事件/快照建议恢复动作；Scheduler 检查预算、安全边界、请求队列及状态后执行。RecoveryPolicy 不接触活的请求、流、TempFile、OutputWriter、lease 或 Task。每个 Task 的 Scheduler 持有该 Task 专属的 Policy 实例。
- 普通 TempFile reader 使用 `Awaitable[AsyncReadableIO]`；同步文件操作经异步 adapter/executor 执行。

### 0.1 任务和 Part 身份

- 首 GET 始终不带 Range；HEAD 模式是在 HEAD 后仍发不带 Range 的 GET。
- 默认 GET 在首次分片确认前持续下载，不因估计边界暂停或丢弃数据；Part-0 专用 TempFile 使用有界 live reader 提供自然背压。
- Range 能力确认、控制 Attempt、候选 Part-1、Part-0 seal offset 和普通数据 SubTask 的职责分开。所有 Part（包括 Part-0）都通过绑定 Part 元数据的 Reader 进入 PartCommitter；Part-0 使用专用 TempFile，Reader 内容是初始 GET 下载流。候选数据只有在协议头、范围、资源一致性及实际分片边界校验通过后才归属 SubTask。
- 若 HEAD 已明确确认支持 Range，发送不带 Range 的初始 GET 后直接规划并启动初始分片；Part-0 仍使用专用 live Reader 直通 PartCommitter 和 OutputWriter，其他范围作为普通数据 Part 下载到普通 TempFile。若初始 GET 响应头已明确确认支持 Range，也直接启动初始分片。两种情况下 Part-1 都是数据请求而非探测请求，各个范围按既定边界分别下载；Part-0 专用 TempFile 在分片计划边界结束其 Reader，边界跨越网络 chunk 时只将边界前缀纳入 Part-0，chunk 尾部由对应 Range Part 提供，确保无重叠、无缺口。不得为已知支持的 Range 再套用“候选 Part-1 迟到后重新首次分片”的探测流程。
- 只有 Range 能力仍未知、必须由 Part-1 承担确认任务时，才使用探测候选规则：Part-0 计划边界在当前进度之外额外预留约 1 秒的单流下载量，由 `part0_boundary_safety_seconds` 表达。Part-1 响应头尚未到达时，Part-0 不因候选起点或计划边界而停止；有效响应头先于 Part-0 到达候选边界时，Part-0 继续下载，直到在候选请求起始偏移处精确 seal。
- 若承担探测任务的 Part-1 响应头到达时 Part-0 已超过候选起始偏移，该候选已过期：立即关闭/取消候选响应，不接纳其 body，也不回退或丢弃 Part-0 数据。若响应头确认 Range 可用，保留能力事实，以当前 Part-0 进度重新执行首次分片规划并按新边界发起后续范围请求；若 Range 被拒绝或忽略，则不再分片，保留原始 Part-0 Reader 直至自然 EOF。此过期重规划分支只适用于承担嗅探任务的候选 Part-1；HEAD 或初始 GET 已确认支持 Range 时，Part-1 是正常数据 Part，按初始范围计划下载。
- 初始 GET Attempt 不执行 Range 续接。中断后先 drain pipe 已接纳尾部；支持 Range 时从更新后的 OutputWriter 位置创建普通剩余 Part，不支持时可用新完整 GET 跳过已输出前缀。
- 普通 Part 失败后，将已确认的缓存前缀与剩余尾段拆为两个新逻辑 Part；不在原 SubTask 上原位续传，已输出字节不重放。若失败 Part 已有下载进度，前缀 Part 替换原 SubTask，并成为相关既有 Attempt 的当前 Part 关联；Attempt 独立保存原始 requested Range，保持物理请求历史不变。

## 1. 重试配置与恢复策略

### 1.1 重试计数与配置归并

- 所有 `max_retries_*` 值表示首次请求之后允许的额外恢复 Attempt 数。
- Session 的 `retry` 配置以 `NORMAL` 为缺省 preset，再应用其显式字段。
- Request 未提供 `retry` 时继承 Session 的归一化配置；Request 只提供具体字段时，仅覆盖相同字段。
- Request 显式指定 preset 时，以该 preset 完整展开作为 Request 基线，再应用 Request 显式字段；未指定字段不继承 Session 旧值。
- 部分配置中未出现的字段表示继承其配置基线；`max_no_progress_seconds` 显式为 `0` 或 `None` 时都表示关闭停滞检测，二者都不是继承标记。调用方若要继承该字段，必须省略它。
- Session 保存未经冻结的 RetryConfig 输入；Task 创建时完成归并、运行时校验并解析为 frozen `ResolvedRetryConfig`，后台 Task 不读取调用方之后修改的原始 dict。
- 大版本重构不保留旧 `max_retries` 的兼容映射。

### 1.2 预算与预设

保留六档 preset：`NO_RETRY`、`CONSERVATIVE`、`NORMAL`、`RESILIENT`、`VERY_RESILIENT`、`UNLIMITED`。下表为已确认的初始预算建议：

| 预算字段 | NO_RETRY | CONSERVATIVE | NORMAL | RESILIENT | VERY_RESILIENT | UNLIMITED |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `max_retries_per_part` | 0 | 1 | 3 | 12 | 64 | `None` |
| `max_retries_per_head_request` | 0 | 1 | 2 | 4 | 12 | `None` |
| `max_retries_per_range_confirmation` | 0 | 1 | 2 | 4 | 12 | `None` |
| `max_retries_all_control_requests`（所有控制类别共享的总上限） | `None` | `None` | `None` | `None` | `None` | `None` |
| `max_stalled_recoveries` | 0 | 1 | 3 | 8 | 24 | `None` |
| `max_interruptions_per_window` | 0 | 3 | 8 | 24 | 64 | `None` |
| `interruption_window_seconds` | 60 | 60 | 120 | 300 | 600 | 300 |
| `max_no_progress_seconds` | 0 | 15 | 30 | 90 | 180 | `None` |
| `total_timeout_seconds` | `None` | 300 | 1800 | 7200 | 21600 | `None` |

- 以上预算表给出 preset 的值；字段由 preset 明确展开时，`max_no_progress_seconds=None` 表示关闭停滞检测。部分字段配置中若省略该字段，才继承所选基线值。
- `NO_RETRY` 下，任何需要恢复的失败使整个 Task 失败，并取消/关闭其余活动请求；正常成功流程所需请求不属于恢复 Attempt，不因此被禁止。
- `UNLIMITED` 不设置默认重试次数和总期限上限；调用方显式设置的 `total_timeout_seconds` 仍有效。取消、协议/资源完整性错误和本地输出故障始终终止。
- 中断窗口按逻辑 Part lineage 统计。每个需要恢复的传输中断 Attempt 在失败时计数一次，而不是按 RecoveryAction 数量计数；连接/响应头/body 阶段的可恢复传输中断和传输短读计入，协议完整性错误、本地 I/O 错误及用户取消不计入。滑动窗口使用单调时钟，统计区间为 `(now - interruption_window_seconds, now]`；成功 Attempt 不清空历史，事件只随窗口自然过期。Part 拆分产生的子 Part 继承同一 lineage 的窗口历史，避免拆分重置预算。
- 控制请求预算分两级：HEAD 与 Range 能力确认分别使用各自类别上限，所有控制类别还可共用总上限。各 preset 均将总控制请求重试上限显式设为 `None`（不限制）；调用方仍可通过具体配置字段设置共享总上限。正常流程中有意发起的请求不消耗恢复预算；恢复请求只有在对应类别预算与共享总预算都允许时才可执行。
- `max_no_progress_seconds` 显式为 `0` 或 `None` 均表示关闭停滞检测；正数表示无有效进展达到该时长后由 Scheduler 产生停滞事件。预设中的 `None` 同样表示关闭；部分配置省略该字段才表示从 preset/Session 基线继承。

### 1.3 RecoveryPolicy 与 Scheduler 分工

- 每个 Task 的 Scheduler 持有且只持有一个 RecoveryPolicy 实例。Scheduler 可直接注入自定义 Policy；Session 级 Policy 配置作为基线，Request 级显式 Policy 优先覆盖。若未提供自定义 Policy，则为该 Task 实例化 `DefaultRecoveryPolicy`。
- Policy 实例按 Task 隔离；Session 级可复用配置应通过工厂/创建器为各 Task 生成实例，不得让并发 Scheduler 意外共享有状态 Policy。Request 级直接传入的 Policy 只属于该 Request 对应的 Task。
- `DefaultRecoveryPolicy` 使用归一化的 RetryConfig 与六档 RetryPreset：`NO_RETRY`、`CONSERVATIVE`、`NORMAL`、`RESILIENT`、`VERY_RESILIENT`、`UNLIMITED`；默认 preset 为 `NORMAL`。Session 未指定时以 `NORMAL` 展开，再应用显式字段。Request 未指定 preset 而只给配置字段时，仅覆盖 Session 已归一化配置中的对应字段；Request 显式指定 preset 时，以该 preset 完整展开作为 Request 基线，再应用同一 Request 的显式字段，未指定字段不继承 Session 的旧值。
- Session 保存未冻结的 RetryConfig/Policy 配置输入；Task 创建时解析并冻结对应的有效配置快照。
- `RecoveryPolicy` 是抽象接口，预算模式声明（例如 `manages_retry_budget`）是必需的抽象成员；未实现该成员的子类仍是抽象类，不能实例化。未实现/继承该接口的对象不能作为自定义策略配置；将非 `RecoveryPolicy` 对象直接传入 Session 或 Request 时，在同步校验阶段抛出 `TypeError`，不进入后台任务。该声明用于明确策略契约，不要求自定义策略的决策范围与 `DefaultRecoveryPolicy` 相同。
- `recovery_policy` 参数只接受 DefaultRecoveryPolicy 的合法配置参数（用于创建默认策略）或实现 `RecoveryPolicy` 抽象接口的实例；同步参数校验遇到其他对象/类型时立即抛出 `TypeError`。抽象类未实现所需抽象成员时不能创建实例。Session 级配置若需供多个 Task 使用，必须通过独立工厂为各 Task 创建策略实例；不能共享同一个有状态实例。
- 若注入自定义 Policy，它拥有自己的恢复决策；其决策范围不要求与 `DefaultRecoveryPolicy` 实际使用的候选集合相同。自定义 Policy 可选择默认实现不使用的已定义恢复动作/扩展决策，但每个动作仍须由 Scheduler 支持并通过安全不变量检查。DefaultRecoveryPolicy 的预算归一化不限制自定义 Policy 的决策范围；自定义 Policy 是否消费 RetryConfig 及其预算由该 Policy 的抽象接口声明及自身契约明确。
- RecoveryPolicy 接收不可变事件和快照，以异步候选迭代器给出不可变恢复动作；不执行网络、文件、连接额度、退避或等待操作。
- 每个 `decision_id` 全局唯一。候选被 Scheduler 接受并导致新请求时，该 ID 记录在新 Attempt 的请求因果元数据中；未接受的候选不产生 Attempt cause。
- 保留独立的 `RecoveryActionAccepted` 与 `RecoveryScheduled` 事件。`RecoveryActionAccepted` 在 Scheduler 确认该决策当前可用、通过安全与状态校验时触发；`RecoveryScheduled` 在 Scheduler 开始执行该决策（而非仅将其放入队列）时触发。事件包含原决策的引用/`decision_id`、当前时间戳、动作类型，以及该决策新创建或发出的请求/Attempt 标识列表（无新请求时为空）；不得携带 Reader、TempFile、lease 等活对象。两事件的精确公共字段类型及对外 API 仍按 §6/`pendens.md` 收敛。
- Scheduler 拒绝候选时继续读取当前迭代器。若没有其他活动 Attempt，则拒绝 `WaitForOtherAttempts` 并继续读取候选。
- 对需要同一逻辑请求重试、恢复或替换的新请求，旧 Attempt 必须已经失败/关闭，或由 Scheduler 先主动取消并确认关闭，再将新请求加入准入队列；这些替代关系不允许旧、新 Attempt 并发悬挂。不同逻辑 Part 的独立请求可并发，具体分片请求的范围/计划关系仍由 Scheduler 验证。
- RecoveryAction 候选只表示意图，不预留连接额度、不提交或修改 Part 范围。对于需要立即改变范围计划的动作，Scheduler 先取得所需 lease，再基于当前状态重新验证候选依赖的快照版本、Task 生命周期、Part generation、范围边界、seal offset、Range 能力/资源验证器及输出位置。条件仍成立才在单一原子点登记范围变更并绑定 lease；若状态变化则释放 lease、拒绝候选并重新求策。对已被接受的恢复请求，后续请求由准入队列等待 lease；同一逻辑请求的旧 Attempt 必须先失败/关闭或被主动取消确认后，才可排入替代 Attempt。单纯进度变化若不改变动作语义，可用最新状态重算候选参数后重新验证。
- Policy 可自由访问外部服务；Policy 作者负责处理外部副作用、幂等性、补偿及取消后的状态。Scheduler 对一次 `decide` 施加统一策略决策超时；策略超时直接使 Task 失败，不再调用同一 Policy 求策。Policy 普通异常按之前约定包装为 `RecoveryPolicyError`，保留原始异常链并直接使 Task 失败；不回退到其他策略，也不把策略错误重新作为网络错误求策。达到 Task 总期限时仍以 Task deadline 终止语义为准。
- 并发错误按 Task 级错误仲裁器最先观察到的失败作为主因，并据此决定恢复或终止；不可恢复错误仍不得被网络恢复覆盖。对确实同时发生、无法判定先后的多个异常（包括下载、输出和清理阶段可并发产生的异常），使用 `ExceptionGroup`/`BaseExceptionGroup` 聚合并保留各自异常链，不另设固定类别优先级。项目支持 Python 3.10，依赖 `exceptiongroup` 回移包；Python 3.11 及以上使用标准库实现。
- Policy 普通异常包装为 `RecoveryPolicyError` 并直接导致 Task 失败，不把策略故障作为网络事件重新求策。若 Policy 自身取消而非收到 Task/Session/用户取消，作为策略错误失败；Task/Session/用户取消及 Task deadline 按各自终止原因传播，不包装为 `RecoveryPolicyError`。迭代器在动作排程、自然耗尽、异常、超时或取消后均显式关闭。
- DefaultRecoveryPolicy 使用 RetryConfig 的恢复次数与停滞预算。自定义 Policy 的预算由其契约负责；Scheduler 仍强制 Task 总期限、用户取消、完整性错误和本地输出故障。
- 恢复失败按 Task 整体失败处理：停止准入、取消/关闭其他活动 Attempt，并释放相关请求名额。
- 分片发现、排序、拆分、范围规划、连接额度分配和动作执行均属于 Scheduler。

### 1.3.1 SchedulerConfig 与 Session 级资源约束

- `SchedulerConfig` 完全属于单个 Task。Request 可以覆盖 Session 提供的任意 SchedulerConfig 字段，也可以直接提供自定义 Scheduler 类；若 Request 未指定则继承 Session 配置/工厂，缺省使用默认 Scheduler。Task 创建时解析并冻结最终 SchedulerConfig。
- SchedulerConfig 只描述该 Task 的调度行为，不拥有跨 Task 的共享资源。凡需要跨多个 Request/Task 共同约束或协调的组件和配置，必须由 Session 提供并共享；例如域名级连接限额、Session 总连接限额，以及 `AdmissionCoordinator` 的 Manager 集合。Request 对 SchedulerConfig 的覆盖不能更改 Session 级上限或绕过共享 Manager。
- 按 Session 或域名共享的 `AdmissionCoordinator` Manager 由 Session 提供并共享；Request 可以调整单 Task Scheduler 行为，但不能替换、屏蔽或绕过这些共享 Manager。

### 1.4 普通 Part 与初始 GET 的恢复

- 初始 GET Attempt 不执行 Range 续接，也不复用原 Response 恢复。
- 初始 GET 中断后先完成/保留 Part-0 TempFile Reader 中已接纳的连续尾部，再按恢复策略从实际连续输出位置创建剩余范围 Part；已输出前缀不重新提交。不支持 Range 时，可发起新的完整 GET 并跳过已输出前缀。
- 普通 Part 中断后，将 TempFile 中已确认的完整前缀和未完成尾段拆分为两个新逻辑 Part；若已有下载进度，前缀 Part 替换原 SubTask，并接管原 Attempt 的 Part 关联。Attempt 的请求 Range 保持独立且不改写；尾段由新逻辑 Part 和新 Attempt 承担，不在原 SubTask 上原位续传。
- `part_written` 表示 TempFile writer 成功接受的连续字节数，不承诺崩溃后的持久化恢复。
- PartAttempt 达到预期字节数但 flush/close 报错时，只有存储层能证明数据完整才标记 Part 完成。
- 普通 TempFile 的 `get_readable_stream() -> Awaitable[Reader]` 在 `finish()` 之前不得完成；`finish()` 表示该 TempFile 写入结束并冻结内容，此后该 awaitable 才可交付只读 Reader。若 TempFile 已被废弃/discard，请求 Reader 的 awaitable 必须以明确的废弃错误完成，不得返回可读内容。Part-0 专用 TempFile 是例外：初始化即提交绑定 `[0, x)` 的 awaitable，兑现后 Reader 即初始 GET live 下载流；它由 PartCommitter 按通用 Reader 路径消费。
- 普通 TempFile 可声明可选的 append 能力；append 接收一个可读流并将流内容追加到既有 TempFile。该能力只用于普通分片中断恢复，不用于初次写入、Part-0 专用 TempFile 或一般 Part 合并；不支持 append 的 TempFile 按重建尾段 TempFile 的恢复方式处理。
- 自定义外部 Writer 的关闭选项 `close` 可为单个 bool，表示所有终态均采用同一关闭策略；也可为部分 `TypedDict`，分别配置 `success`、`failure`、`cancelled` 三种终态。缺省为 True；bool 缺省语义同样为 True。完成后哈希必须在 Writer 关闭前执行，除非 Writer 明确支持关闭后读取。
- 资源一致性默认优先使用可用的强 ETag 或 Last-Modified 验证器核对响应版本；两者均不可用时只校验长度，并明确接受可能混拼同长度不同版本内容的风险。配置为严格一致性时，若 ETag/Last-Modified 均不可用，则对已提交输出维护独立的 SHA-256 增量哈希状态；开始恢复 GET 时复制当前哈希状态，新响应跳过既有前缀期间另行计算 SHA-256，并在前缀边界比较摘要。前缀不一致、长度不足或无法完成比较则失败。此一致性哈希独立于用户配置的最终文件哈希；不要求将完整文件保存在内存中。

### 1.5 首次分片时 Part-0 seal 与候选 Part-1

- HEAD 或初始 GET 响应头已明确确认支持 Range 时，Scheduler 直接创建初始分片计划并启动各数据请求；Part-1 不承担探测职责。Part-0 专用 TempFile 的 Reader 覆盖初始计划确定的范围，并由 PartCommitter 与其他 Part 按序提交。
- 仅当 Range 能力未知、Part-1 必须承担确认任务时，Scheduler 才为 Part-0 的候选边界额外预留 `part0_boundary_safety_seconds` 对应的首 GET 单流下载量；初始建议值为 1 秒。边界是候选计划，不是提前施加于首 GET 的硬限制。
- 对未知能力探测，Part-1 响应头尚未到达期间，Part-0 始终持续接收并输出。候选边界到达但尚未收到 Part-1 响应头时不得 seal、暂停或截断 Part-0。
- 若有效探测响应头先到达且 Part-0 尚未越过候选请求的起始偏移，Part-0 继续接收至该偏移；专用 TempFile 将 Reader 限定为该范围并结束。若一个网络 chunk 跨越该边界，只将边界前缀纳入 Part-0 Reader，尾部交由从该 offset 开始的 Range Part 提供。
- 若探测响应头到达时 Part-0 已超过候选起始偏移，Scheduler 关闭/取消该候选响应并丢弃其 body；Part-0 已接收或输出的数据全部保留，不回退、不重放。若该响应确认 Range 支持，则以当前 Part-0 进度重新执行首次分片规划；若 Range 被拒绝/忽略，则保留 Part-0 单流直至自然 EOF。
- 探测成功并确定边界后，Scheduler 原子确认 Part-0 长度及后续范围计划；PartCommitter 继续以相同通用流程处理 Part-0 和后续 Part Readers。
- Part-0 seal 后立即关闭初始 GET 的 HTTP response/body 流，不继续消费 seal offset 之后的数据；无论底层协议是否能复用连接，seal 后的响应字节均不得进入 Part-0 TempFile、PartCommitter 或最终输出。关闭失败不触发恢复、不改变已确认输出，也不影响 Task 结果；实现仍须尽力断开/取消响应流并释放连接 lease，确保该响应不会继续向输出管线供数。

### 1.6 候选 Part-1 过期和动态拆分的连接额度

- Part-1 因承担未知 Range 能力确认而过期时，按 §0.1 和本节既有规则处理：有效 206 保留 Range 能力并基于当前 Part-0 进度重新做首次分片规划；Range 被拒绝/忽略则维持单流至完成。该分支不适用于 Range 已知时的正常数据 Part-1。
- 默认 Scheduler 只有在已取得可用于子请求的剩余连接 lease 时才实施动态拆分。额度不足时不拆分，父 Part 按原范围继续下载；不因等待额度而先修改范围计划。
- 若拆分计划已提交且由此产生的后来者请求暂时不能取得 lease，该请求进入 Session 准入队列等待。待其获得 lease 时，Scheduler 按当前 Part generation 和范围重新验证后再启动；若同一逻辑请求已由新决策替代，必须先关闭/取消旧 Attempt，禁止旧、新 Attempt 并发悬挂。

## 2. RTT、指数退避与请求准入

### 2.1 RTT 样本与 SRTT

- RTT 是配置与文档中的简称，测量量定义为单次 HTTP 请求从实际发出到收到响应头之间的单调时钟时长；不包含准入排队时间和响应体下载时间。
- 按规范化 origin（scheme、hostname、effective port）分别维护 SRTT。
- 使用 EWMA 更新：`SRTT_new = 7/8 * SRTT_old + 1/8 * sample`，即 `alpha=1/8`。
- 某 origin 尚无有效样本时，冷启动 SRTT 为 250 ms。收到响应头后更新；未收到响应头的失败 Attempt 不产生样本。

### 2.2 Full-jitter 指数退避

- 使用有上限的指数退避和 full jitter；配置中不使用 `jitter_ratio`。
- 新 API 不保留旧 `retry_backoff` 字段或策略配置，不做兼容映射、归并或运行时读取；退避由 RetryConfig/resolved config 中的 RTT 参数表达，并由 Scheduler 执行。未显式给出的配置字段按配置归并规则继承；显式 `0`/`None` 是否关闭或禁用相应退避参数，必须由字段校验规则单独定义，不能作为“未提供”的标记。
- 第 `n` 次恢复的 RTT 倍数上限为：

  ```text
  cap_n_rtts = min(max_backoff_rtts,
                   initial_backoff_rtts * backoff_multiplier ** (n - 1))
  delay_seconds ~ Uniform(0, min(cap_n_rtts * SRTT_seconds,
                                max_backoff_seconds))
  ```

- 初始值为 `initial_backoff_rtts=1`、`backoff_multiplier=2`、`max_backoff_rtts=32`、`max_backoff_seconds=30` 秒。
- `cap_n_rtts` 无量纲；SRTT 与实际 delay 以秒计。
- Scheduler 在请求进入准入队列前完成退避；退避期间不持有任何请求名额。

### 2.3 AdmissionCoordinator

- 每个 Session 共用一个 `AdmissionCoordinator` 和对应的 Session 级 Manager 实例。
- Engine 将待发请求登记到准入队列。Coordinator 按入队顺序从前向后扫描；某请求暂时不符合一个或多个 Manager 的条件时跳过它，继续检查后续请求；第一个同时满足全部匹配 Manager 的请求先获得准入。
- Manager 可维护本地候选队列，但候选队列不表示已经授予或预占额度。管理范围额度释放、等待时刻到达、配置或匹配状态变化时，Manager 通知 Coordinator；Coordinator 重新验证请求并扫描队列。
- Manager 提供无 I/O、无等待的请求匹配函数，例如 `matches(request)`，并为匹配请求提供 scope key、准入/额度判定及 lease 生命周期。
- 可配置 Task、域名和 Session 全局等多层 Manager。同一请求可匹配多个 Manager，所有约束都必须满足。
- 并发名额采用全有或全无授予；禁止持有一个 Manager 的名额等待另一个 Manager。Manager 不相互等待；通知 Coordinator 时不得持有会阻塞其他准入操作的锁。取消或 reserve 失败须回滚本轮 reservation，lease 释放幂等。
- Manager 的额度范围由 Manager 自身确定；Task header-wait 额度与响应体传输额度是不同阶段，可以由不同 Manager 管理。
- 准入队列不得忙等；请求取消或 Task deadline 到期时，必须从 Coordinator 和所有相关 Manager 队列移除。

### 2.4 Task header-wait 管理与 RTT 节流

- 默认 Task header-wait Manager 限制每个 Task 中已发出、尚未收到响应头的请求数；收到响应头后立即释放该阶段名额。
- 有效并发数 `C_task` 取 `request.max_connections` 与 `task_header_wait_limit` 中已配置上限的最小值；未配置项不参与取最小值。
- RTT 节流并入 Task header-wait Manager。收到请求 headers 后，下一请求的最早准入时刻为：

  ```text
  next_eligible_at = max(previous_next_eligible_at,
                         headers_received_at + SRTT / C_task)
  ```

- 若该节流等待小于可配置的 `admission_delay_threshold_seconds`（默认 0.005 秒，即 5 ms），忽略该节流等待；恰好 5 ms 时仍等待。此阈值只影响 RTT 准入节流，不改变重试退避。
- 到达 `next_eligible_at` 或 Manager 的其他状态变化时，Manager 通知 Coordinator；Coordinator 主动重新检查 Manager 并决定是否放行，不得绕过 Manager 判定。
- 如需限制仍在传输响应体的请求数，使用独立的完整传输阶段 lease；该名额保持到 body 消费完成或响应关闭。不能因 header-wait 名额已释放而误认为响应体传输名额也已释放。

## 3. Task 总期限

- `total_timeout_seconds` 使用单调时钟。
- Task deadline 从 Session 接受 Task 开始计时，到 `TempFileManager.clean()` 开始时结束；队列等待、AdmissionCoordinator 准入、Engine 执行槽、等待任一名额、RTT 节流、指数退避、策略决策、HTTP 请求和输出 `finish()` 均计入 Task 总期限。Attempt timeout 和 RecoveryPolicy 决策 timeout 是总期限内的局部上限；有效 timeout 取局部上限与 Task 剩余期限的较小值，不能延长 Task 总期限。
- Task cleanup timeout 到期时记录 WARNING 并继续 Task `finish()`；不向 `TempFileManager.clean()` 注入内部 timeout，也不让 cleanup 超时覆盖 Task 结果。清理失败记录 WARNING 后略过。cleanup timeout 到期后仍未结束的 `clean()` 调用是否继续后台执行、以及终止 Task 后如何保持其生命周期，仍需在 `pendens.md` 明确。

## 4. TempFile 生命周期

- TempFile 生命周期独立于 Task 生命周期。
- 请求结束时关闭该请求对应的 TempFile 写入流。
- 正常下载流程中，Scheduler 在对应 Part 写入结束后调用该 TempFile 的 `finish()`。`finish()` 立即返回，不等待 Reader 消费或物理删除；它标记不再写入并允许 Reader awaitable 兑现。
- PartCommitter 持有已交付的 TempFile Reader；Reader 消费完成或被移出输出队列时，PartCommitter 关闭 Reader 并调用该 TempFile 的 `destroy()`。异常/取消路径由 Scheduler/生命周期所有者关闭写入流并调用 `discard()`，不要求未交付 Reader 经由 PartCommitter 关闭。
- TempFile 以读取流状态是否已完成作为生命周期标记，终态由正常完成或丢弃两种路径之一确定。正常完成路径中，仅在 `finish()` 已调用（写入完成）、写入流已关闭、读取流已关闭且 `destroy()` 已调用后向 TempFileManager 报告可回收；Scheduler 调用 `finish()`，PartCommitter 在对应 Reader 被消费完成/摘下、关闭后调用 `destroy()`。异常/取消/废弃路径中，写入流关闭且 `discard()` 被调用后即可报告可回收；`discard()` 使未兑现 Reader 失败并禁止后续交付。两条路径互斥且状态转换/报告幂等。报告意味着 TempFile 已无其他引用或操作。
- `TempFileManager` 只负责执行同步或异步资源清理，不决定 TempFile 的可回收时机。报告后立即清理即可；删除/清理失败记录 WARNING 并略过，不影响下载 Task 的成功/失败结果。Task 的 `clean(task_id)` 在所有终态都会调用，且在 Task `finish()` 前执行；`clean()` 自身不管理 timeout。最终 manager/session `clean()` 检查仍无法清理的资源时也记录 WARNING，不能覆盖 Task 主错误或改变已发布结果。
- Task 和 Scheduler 不通过全局 `clean()` 决定单个 TempFile 的回收时机；资源可回收由上述状态条件决定，Manager 只执行清理。

## 5. 已定的输出与完整性约束

- 输出由 PartCommitter 按最终顺序串入 OutputWriter；已确认写入的 `OutputWriter.position` 单调递增，失败时不回退或重放已部分提交的数据。
- PartCommitter 维护两个集合/队列，元素均为包含至少 Part 引用及其范围元数据的封装对象：待决队列保存 `Awaitable[Reader]`，不排序；就绪队列保存已兑现 Reader，按对应 Part 的 `start` 排序。初始化时 Part-0 的特殊 TempFile 也以偏移 0 的 Part 元数据封装后提交至待决队列。`submit` 只登记待决项。Awaitable 成功后原子迁移到就绪队列；失败则从待决队列移除，不在 PartCommitter 内触发恢复或 Task 控制，后续 Reader 仍可提交。Awaitable 被取消时同样从待决队列移除。第一队列不承担输出顺序语义。
- PartCommitter 在新 Reader 就绪以及活跃 Reader 完成时扫描就绪队列；扫描过程加锁。它比对 Part 起始偏移与当前 Writer position，选择连续可写的 Reader 并顺序写入 OutputWriter；不并行写入 Writer。若当前 Reader 暂无数据或没有连续可写 Reader，PartCommitter 不因等待某个 Reader 而阻塞队列/状态扫描；Reader 有新数据、完成或取消时再触发扫描。OutputWriter 的实际写入必须保持单调连续顺序：普通 Part 只有在其 start 等于当前 position 时才可写，写入调用不得交错。
- PartCommitter 无 Task 状态，不提供 `finish()` 或 `abort()`，也不因 Task abort 主动取消所有 TempFile Awaitable。Scheduler 负责恢复流程：它调用 RetryPolicy，决定重试、拆分、完整重启或其他动作，再协调 Task、Part 和 TempFile。Scheduler 通过提交/取消 Awaitable 通知 PartCommitter；Awaitable 失败只会被移出待决队列，不反向触发 Scheduler 流程控制。
- TempFile `finish()` 由 Scheduler 调用；取消/废弃 TempFile 时由其生命周期所有者调用 `discard()`。Reader 交付后由 PartCommitter 持有；正常读取完成或 Reader 被移出输出队列时，PartCommitter 关闭 Reader，再调用对应 TempFile 的 `destroy()`。异常路径由 Scheduler 关闭写入流并调用 `discard()`。PartCommitter 自身不控制 Task 终态。
- 下载中摘要与下载完成后重读摘要是独立配置模式，各自有独立开关和算法列表。内建 File/BytesIO Writer 默认启用下载中 SHA-256。`hash_during_download` 除启停和算法列表外，提供 `fallback_to_hash_after_download` 选项，默认 True：某个下载中算法失败时，将失败算法集合并入本 Task 的事后重读算法集合，尝试从完整目标重算；该行为不改变两种模式独立配置的原则，也不关闭原本启用的事后哈希。设为 False 时不自动并入。事后重算仅在目标完整、可读且稳定时进行；失败遵循 `hash_failure_is_fatal`。
- 所有多算法摘要结果统一为 `dict[str, str]`，键为规范化算法名，值为摘要字符串；单算法结果也是该映射中的一个条目。无有效摘要的算法不出现在映射中，不能以空字符串伪装有效结果。内建 Writer 与自定义 Writer 均遵循此结果形状；自定义 Writer 的摘要能力采用 `get_hashes(algorithms) -> Awaitable[dict[str, str]]`，由返回映射表达零个、一个或多个成功结果。自定义 Writer 不接入库内同步 Tee；显式请求摘要时，按其异步摘要能力或事后可读能力计算。
- 哈希失败默认不使下载失败，失败算法在结果映射中缺省；可显式配置为 fatal。下载中哈希失败触发事后 fallback 时，成功算法的结果保留，失败算法仅在事后重算成功后才加入结果映射。
- 最终目标写入是任务成功的必要条件。真实目标 Writer 写入失败、flush/close 失败或无法确认实际接受量时，立即使 Task 失败，不以哈希降级、重试或 staging 成功路径掩盖；只有明确确认被目标接受的字节才推进 position、进度及对应哈希输入，失败后不得回退或重放已写部分。
- 自定义外部 Writer 默认由 Task 持有并关闭；`close` 可为 bool（所有终态统一）或部分 TypedDict，分别配置 `success`、`failure`、`cancelled`，默认 True。从调用方当前游标写入，不 seek/truncate；任务活动期间调用方不应并发访问。
- `FileOutputWriter` 默认直接以 `wb` 打开最终目标；若目标无法以 `wb` 打开或写入失败，Task 失败。不提供 `overwrite` 配置，也不做额外的存在性预检。
- Staging 是可选配置，默认关闭。启用时可传 `True` 让库在目标附近自动选择 staging 路径，自动路径使用递增序号后缀避开已存在的 staging 文件；也可手动指定 staging 路径，此时直接以 `wb` 打开，不执行 overwrite 检查，不能打开则抛错。下载完成后将 staging 文件 rename/move 到最终路径；若启用了下载后哈希，必须在 move 完成后基于最终 Path 计算。`overwrite` 不是公开配置项；目标路径已有文件时 rename/move 的平台行为及失败语义仍需明确。
- 默认资源一致性校验优先核对可用的强 ETag 或 Last-Modified；两者均不可用时只核对总长度，并明确可能混拼同长度不同版本内容。严格模式在验证器不可用时维护独立的 SHA-256 增量状态；恢复 GET 跳过既有前缀时计算并比较其 SHA-256，不能证明一致即失败。该哈希独立于最终文件摘要。
- 并发错误由 Task 级错误仲裁器按最先观察到者作为主因并据此恢复或终止；只有多个错误在同一仲裁时点确实同时触发、无法确定先后时，才用 `ExceptionGroup` 聚合并作为同一失败事件处理，不设固定类别优先级。Python 3.10 使用 `exceptiongroup` 回移包，Python 3.11 及以上使用标准库实现。

## 6. 与详细分片设计的关系

- 本文仅固化本轮已形成的最终设计：恢复配置/策略、SRTT 退避、AdmissionCoordinator、Task deadline、TempFile 生命周期及相关已确认输出契约。
- 首次分片触发阈值、HEAD/GET 探测与 seal 精确时序、状态机细节、Task/Part/Attempt 事件模型、日志与业务验收条件仍以 `design.md` 的对应章节为基础；二者出现术语/行为冲突时，应先将已确定决议同步到综合设计，再由用户确认后合并整理。
- 本文不包含 A1/A2 的讨论过程、备选方案或待决事项。剩余未决内容仅列在 `pendens.md`。
