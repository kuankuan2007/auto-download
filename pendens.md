# 待决策事项清单

> 本文记录 `design.md` 中仍需明确的架构语义、公共 API 契约和实现边界。每项说明决策空间从何而来、需要守住的边界、可能冲突的位置及建议方案。这里的建议不是已批准决议；确认前，不应把有正确性影响的部分做成隐式行为。
>
> 本项目当前按大版本重构处理，不要求旧 API 或旧行为兼容。`design.md` 是综合设计主文档；`retry.md` 保留为讨论原稿。

## 已确定的前提（不在本清单重新表决）

- 重试次数表示首次请求之后的额外恢复 Attempt；`NO_RETRY` 下需要恢复的失败使整个 Task 失败并关闭其余请求。
- Request 显式设置 preset 时完整替换 Session preset 基线；Request 只提供具体字段时才覆盖 Session 对应字段。
- 控制请求按类别计数，另有可选共享控制预算；所有 preset 的共享控制预算显式为无上限。中断窗口按逻辑 Part lineage 统计，拆分子 Part 继承历史；连接额度等待计入 Task 总期限。`UNLIMITED` 的默认总期限为无上限，但显式配置期限仍生效。
- `max_no_progress_seconds` 显式为 `0` 或 `None` 均关闭停滞检测；字段省略才表示继承配置基线。DefaultRecoveryPolicy 每 Task 创建；自定义策略自管恢复次数与停滞预算，Scheduler 仍强制总期限和安全终止条件。自定义策略普通异常及策略自身失败按既定异常链直接失败，不回退到其他策略。
- 初始 GET Attempt 不做 Range 续接。中断后先 drain DirectTempFile 已接纳尾部；支持 Range 时从已输出位置创建普通剩余 Part，不支持时可完整 GET 并跳过前缀。
- 普通 Part 失败时，以已确认前缀和剩余尾段拆成两个新逻辑 Part，父 Part 留作审计记录；前缀 Part 替换原 SubTask 并接管相关既有 Attempt 的当前 Part 关联，Attempt 同时保留不可变的请求时 Range/Part 快照。
- 无资源验证器时默认只校验长度，并明确可能混拼不同内容版本；严格模式要求可靠版本验证器或完整前缀指纹。
- 哈希支持下载中与完成后重读两种独立模式，分别配置算法；内建 Writer 默认 SHA-256 下载中计算。下载中哈希失败时默认把失败算法并入下载后哈希列表重算；哈希最终失败默认不使下载失败，失败算法从结果摘要中省略，可配置为 fatal。
- Scheduler 不再需要 TempFile 时调用 `destroy()`；TempFile 在安全时向 TempFileManager 报告可回收；默认 Manager 立即删除。Task 任一终态调用 `clean()` 强制清理该 Task 全部临时资源。
- Task deadline 从 Session 接受 Task 开始，到最终 `clean()` 开始时结束；包括排队、执行、等待、HTTP 和输出 `finish()`。所有终态均执行 `clean()`；`clean()` 由独立 cleanup timeout 计时；清理超时/删除失败记 WARNING 并略过，不改变 Task 结果。
- 重试使用 draft.md 中有上限指数退避、full jitter、SRTT、header-wait 节流与请求准入方案，删除 `jitter_ratio` 和旧 `retry_backoff` 兼容；RTT/准入的剩余细节见 A1。
- 单 Task 的待发请求队列和“已发出、等待响应头”上限由 Engine 管理；默认按 Task 限制。Session 可增加按域名和全局的分层 in-flight 预算。待发不占额度；收到 header 后释放 in-flight 额度，HTTP 连接/body lease 独立持有到 body 完成或 response 关闭。
- 大版本重构，不做 `max_retries` 等旧 API 的兼容映射。
- HEAD 已明确支持 Range 时直接进入初始分片；Part-0 仍由专用 live Reader 直通 PartCommitter/OutputWriter，后续范围作为普通数据 Part。仅 Range 未知时 Part-1 才承担能力确认。
- Request 可覆盖全部 Task 级 `SchedulerConfig` 字段或提供自定义 Scheduler 类；Session 持有并共享按 Session/域名限流的 `AdmissionCoordinator` Manager，Task Scheduler 必须遵守，不得被 Request 配置替换或绕过。
- `RecoveryPolicy` 为抽象接口；未实现抽象成员的子类不能实例化。同步参数校验只接受 DefaultRecoveryPolicy 合法配置或 `RecoveryPolicy` 实例，其他类型立即 `TypeError`。
- Task Cleanup Timeout 独立于 Task deadline；无论任务成功、失败、取消或 Task timeout 均调用 `clean()`。`clean()` 自己不处理 timeout；外层 cleanup deadline 到期记 WARNING 并继续 Task `finish()`。
- `RecoveryActionAccepted` 与 `RecoveryScheduled` 分别表示决策可用/被接受，以及决策开始执行；事件携带原决策引用/ID、时间戳和新请求信息。`exceptiongroup` 为依赖，用于确实同时发生且无法排序的多个异常。

---

## A. 重试、期限与策略

### A1. RTT 指数退避与请求发送节流

- **已决方向**：按 `draft.md` 采用有上限的指数退避和 full jitter；删除 `jitter_ratio` 与旧 `retry_backoff` 兼容。RTT 为请求实际发出到响应头到达的单调时钟间隔，按 origin 维护 SRTT，EWMA `alpha=1/8`，无样本时冷启动 250 ms。待发队列与 in-flight 限额分离；header 到达后按 `SRTT / C_task` 做最早发送节流，小于 5 ms 默认阈值忽略。具体公式、初始值和调度顺序以 `draft.md` §2.1–2.4 为准。
- **背景**：header RTT 是端到端 HTTP 指标而非纯网络 RTT，样本可能包含连接建立、代理和服务端处理时间；新 origin 或失败在 header 前的请求可能没有样本。退避随机等待、header 发送节流、header-wait in-flight 限额和 body/连接 lease 是不同控制面。
- **已定边界**：待发请求不占 header-wait in-flight 额度；额度从发出请求持有至响应头到达。HTTP 连接/body lease 独立持有至 body 完成或 response 关闭。默认 header-wait 限额按 Task，Session 可增加域名与全局 Manager。
- **已确认方案**：有上限的 RTT 倍数 full-jitter 公式、origin-scoped SRTT、draft 中 EWMA/冷启动建议、header 到达后 `SRTT / C_task` 节流、低于 5 ms 默认阈值忽略，详见 `draft.md` §2.1–2.4。
- **仍待回答**：按域名/代理建立 Manager 时 scope key 如何规范化；多层上限时 `C` 的精确取值；Coordinator 队列公平性/优先级；5 ms 阈值配置层级；RTT 字段归属 RetryConfig、SchedulerConfig 还是 Engine/Session 配置。

### A2. Task Cleanup Timeout 的宽限与未完成清理

- **已决**：Task deadline 从 Session 接受 Task 开始，到调用 TempFileManager `clean()` 开始时结束；包括排队、Engine 执行槽、准入、退避、策略、HTTP 和输出 `finish()`。所有 Task 终态（包括 timeout）都调用 `clean()`，且在 Task `finish()` 之前执行。cleanup 有独立的 `Task Cleanup Timeout`；超时写 WARNING 并继续 Task `finish()`。`clean()` 自身不设置或处理 timeout；删除失败写 WARNING 后略过，不改变 Task 结果。
- **仍待定**：Task Cleanup Timeout 的默认时长及配置层级；外层 cleanup deadline 到期时，尚未完成的 `clean()` 是继续后台执行、取消并强制关闭，还是 Task `finish()` 后保留清理任务；Windows 上仍打开文件无法删除时的重试/孤儿清单和进程退出行为。上述细节需同时满足“不等待超过 cleanup timeout”和“任何 Task 终态都调用 clean”。

### A3. 中断滑动窗口的事件统计与 Part lineage

- **决策空间**：预算按逻辑 Part 统计，但窗口到期边界、同一时刻失败的排序、成功请求是否清零尚未定义。失败 Part 拆成两个新 Part 后若计数清零，反复拆分可能绕过预算。
- **边界**：只统计可恢复的传输中断，不把协议错误、本地写错误、用户取消算入普通重试；仍按已决原则将不可恢复失败升级为整个 Task 失败。
- **冲突面**：`max_interruptions_per_window`、`interruption_window_seconds`、RetryPreset、父子 Part 审计关系、`NO_RETRY` 与动态拆分。
- **建议**：使用单调时间戳滑动窗口，窗口内按事件发生时间计数；成功不清零历史事件，只让其随窗口自然过期。新 Part 继承父 Part lineage 的窗口历史，或按共享 lineage id 计数，防止拆分规避预算。
- **已决（draft 方案）**：每个符合条件的传输中断 Attempt 在失败时计一次；按单调时间窗口 `(now - window, now]` 统计；成功不清空历史；Part 拆分后子 Part 继承同一 lineage 的历史。完整事件分类和父对象/lineage 生命周期仍待实现测试确认。

### A4. 控制请求字段命名与类别

- **已决**：类别预算分别限制 HEAD 与 Range 能力确认；另有所有控制类别共享的总预算。所有 preset 中共享总预算显式 `None`（无限）。字段名采用 `max_retries_per_head_request`、`max_retries_per_range_confirmation` 与 `max_retries_all_control_requests`。
- **边界**：各类别预算按额外恢复 Attempt 计数；共享控制预算覆盖所有控制请求；正常首个 HEAD/GET 及成功流程必要请求不消耗恢复预算。
- **仍待回答**：prefix-skip full GET 是否属于独立控制类别，还是只计入共享总预算；未来新增控制请求类型是否默认纳入共享预算。

### A5. 策略迭代的审计字段与外部副作用

- **决策空间**：允许策略声明会访问外部服务，但在统一超时取消时，外部副作用可能已发生；迭代器析构与候选审计也未定义。Scheduler 拒绝候选后会继续同一迭代器，需明确快照是否可能过期。
- **边界**：策略只能收到不可变快照，不能持有活的 HTTP response、Writer、TempFile、Task 或 lease；所有动作由 Scheduler 校验。决策超时不应伪装成网络 Attempt 失败。
- **冲突面**：RecoveryPolicy 的异步迭代器、`decision_id`、RequestMetadata 因果链、Scheduler deadline、`RecoveryPolicyError` 和异步取消。
- **建议**：规定策略外部查询只读或要求幂等；每个 `decide` 迭代器在接受动作/耗尽/超时/取消后显式 `aclose()`；记录策略 id、decision id、耗时、候选类型、接受/拒绝原因，不记录对象引用。过期快照导致安全检查失败时取消迭代器并用新快照重新求策。
- **已决**：Policy 超时、普通异常或策略自身失败均直接终止 Task；普通异常按既定规则包装 `RecoveryPolicyError` 并保留异常链，不回退到其他策略。迭代器在接受、耗尽、异常、超时或取消后显式关闭。
- **仍待定**：审计字段是否保留被拒绝候选的参数摘要；外部副作用的审计与隐私边界。策略作者负责幂等/补偿，Scheduler 只负责 timeout 和取消。

### A6. 候选等待连接额度时的线性化点

- **决策空间**：策略 yield 候选时状态有效，但 Scheduler 取得 lease 前 Task/Part/边界可能变化；此时重用旧决策会有竞态。
- **边界**：任何 Range 计划只能在 lease 成功后原子提交；不能让策略取得 lease 或修改范围。
- **冲突面**：候选优先级迭代、连接 limiter、动态拆分、seal offset、Scheduler 事件顺序。
- **建议**：候选表示意图而非预留；取得 lease 后重新校验快照版本/Part generation。若 generation 不匹配，释放 lease，拒绝候选并从新快照重新求策；只有原子提交范围计划时才视为动作已接受。
- **待展开的决策**：策略已 yield 候选但 lease 尚未取得时，Scheduler 若持有该 `decide` 迭代器，会占用策略上下文，且候选依据的 Task/Part 快照可能过期；若取消迭代，外部策略可能已有副作用，随后重新求策可能重复副作用。
- **建议方案**：候选视为短期意图。候选需要等待 lease 时，结束/显式关闭本次迭代，Scheduler 等待准入状态变化；lease 可用后用新快照重新求策，不执行旧候选。策略外部副作用须只读或幂等，覆盖取消后重求策的重复调用风险。
- **需要回答**：接受“候选不跨准入等待存活；等待后重求策”作为默认规则吗？若保留迭代器，则还需定义最大存活时间、状态过期后的恢复方式及副作用约束。

### A7. `RecoveryPolicyError` 与取消错误的分类

- **决策空间**：策略异常需要保留 cause，但 `asyncio.CancelledError` 可能是用户取消、Task deadline、策略自发取消或父任务取消，包装会误分类。
- **边界**：外部取消必须传播，不得转换为可恢复策略失败；策略代码 bug 不能再次作为网络事件调用策略。
- **冲突面**：Task cancellation、策略 timeout、异常链、`NO_RETRY`、Engine 收尾。
- **已决行为**：策略 timeout 与策略自身普通异常都直接使 Task 失败；普通异常按既定规则包装 `RecoveryPolicyError` 并保留原始 cause，不回调同一策略或备用策略。外部 Task/Session/用户取消及 Task deadline 维持各自终止原因。

---

## B. DirectTempFile、Range 与 seal

### B1. seal 的唯一合法触发时机

- **已决**：若 HEAD 已明确确认支持 Range，发送无 Range 初始 GET 后直接启动初始分片；Part-0 仍由专用 live Reader 直通 PartCommitter/OutputWriter，后续范围为普通数据 Part，不经过能力探测候选流程。
- **剩余决策空间**：仅 Range 能力未知、需要候选 Part-1 确认时，seal 触发时机和 Part-0 实际边界仍需统一。过早封口会使确认等待期间 Part-0 不再持续下载。
- **边界**：首 GET 在 Range 响应头确认前不得设硬边界；seal marker 必须排在所有已接纳 chunk 后；marker offset 是 Part-0 的唯一终点。
- **冲突面**：§5.1 首 GET 持续下载、§5.4 未知能力候选、HEAD 已知 Range 的并发请求、PartCommitter 暂停屏障、`direct_tempfile_confirmed_bytes`。
- **建议（仅适用于 Range 未知的探测流程）**：仅在有效候选 Range 响应头确认且准备提交切分计划时触发 seal；候选计划抵达旧边界不触发 seal。HEAD 已知 Range 时按 draft 直接启动初始数据分片，由 Part-0 live Reader 覆盖计划范围，不走此候选确认流程。
- **仍待回答**：未知能力时，Part-1 有效响应头到达后是否立即 seal 到候选起点，还是先校验/准备完整切分计划再 seal；候选已过期时如何重新选边界。HEAD 已知 Range 时的初始分片和 Part-0 直通已明确。

### B2. seal 后关闭首 GET response body 的连接语义

- **决策空间**：尽快关闭 body 可避免无用下载，却可能使 HTTP/1.1 连接不可复用；读完剩余 body 有利于复用但会浪费带宽和时间。HTTP/2/HTTP/3 的 stream reset 行为也不同。
- **边界**：marker 前数据不可丢；marker 后的数据不属于 Part-0；关闭异常不能重写已输出字节或启动隐式重试。
- **冲突面**：HTTPX streaming API、连接池复用、限速/字节统计、seal 和 Response/lease 释放。
- **建议**：seal 后立即停止消费该 response body，并调用 HTTPX response `aclose()`；明确允许连接不可复用。关闭错误作为 Attempt close 诊断，不覆盖 seal 前已确认数据；lease 必须释放。不同传输版本的可复用优化后续再做。
- **已决（draft）**：seal 后立即停止消费并关闭初始 response/body；关闭失败不触发恢复、不改变已确认输出和 Task 结果，但仍尽力关闭响应并释放 lease。
- **剩余问题**：具体 HTTPX/HTTP 版本上的 close 行为、lease 最终释放时序和诊断字段。

### B3. HEAD 已知 Range 时提前请求的候选范围与缓存上限（不适用）

**已决（draft）**：HEAD 已明确支持 Range 时，直接规划并启动初始数据分片；Part-1 是普通数据 Part，不是投机候选。Part-0 仍以专用 live Reader 直通输出。故本项所述“HEAD 已知时预取未确认候选 Range 的缓存上限”不适用；未知能力探测规则见 B1 和 `draft.md` §0.1/§1.5，不采用已知 Range 下的投机预取设计。

### B4. pipe consumer/Writer 失败与 GET 断联的并发错误优先级

- **决策空间**：producer 可能收到网络断联，同时 consumer 正因目标写失败退出；若只保留先到异常，可能把本地故障误报网络故障，或漏掉另一个 cause。
- **边界**：OutputWriter 本地失败不可按网络错误重试；DirectTempFile 已确认 bytes 必须 drain 或 Task 失败；错误链保留原始异常。
- **冲突面**：Task 取消传播、Attempt error、PartCommitter actor、DirectTempFile producer/consumer、恢复策略事件队列。
- **建议**：错误事件统一进入 Task 级仲裁器，分类优先级为用户取消/期限 > OutputWriter/本地存储失败 > 协议完整性 > 网络失败；保留其他并发错误为附加异常。仲裁完成后仅发出一个恢复事件或终止事件。
- **已决**：依赖 `exceptiongroup`；最先观察到的错误作为主因。只有多个异常确实同时发生且无法排序时，用 `ExceptionGroup`/`BaseExceptionGroup` 聚合并保留各异常链；不设固定错误类别优先级。

### B5. 严格资源一致性 fingerprint 的算法与数据来源

- **决策空间**：严格模式需要证明新响应与已输出前缀同版本；若无 ETag/Last-Modified，必须对新 GET 跳过的前缀做比对。增量状态的可复制/克隆机制和是否存储 sidecar 尚未定。
- **边界**：默认 `length_only` 已允许长度相同但内容改变；严格模式不能把长度当作内容一致性证明。fingerprint 不应要求把完整文件留在内存。
- **冲突面**：输出已不可回滚、`RestartGetSkippingPrefix`、hash sink、部分前缀读取能力、算法可配置性与 CPU/磁盘成本。
- **建议**：对已输出前缀流式维护一个专用 SHA-256 fingerprint state；新 GET 跳过前缀时同时计算并比对。完整 fingerprint 可通过可复制 hash state 或临时 sidecar 状态实现，不为每块数据另存副本。严格模式不允许用户自行挑弱摘要算法。
- **已决**：资源一致性 fingerprint 与用户配置的最终文件哈希分离；严格模式固定使用 SHA-256 增量状态并比较恢复 GET 跳过的前缀，不要求在内存中保存整份文件。
- **剩余问题**：增量状态的可复制/克隆机制、是否需要 sidecar，以及如何检测已输出文件被外部改动。

---

## C. TempFile 生命周期与 Part 拆分

### C1. append 能力、短读后写端复用

- **场景展开**：逻辑 Part 范围 `[100, 200)` 的 Attempt 已将 `[100, 140)` 成功写入 TempFile，随后在 `[140, 200)` 前中断。Scheduler 将前缀 `[100, 140)` 注册为可提交的新 Part，并从 140 发起尾段请求。此时前缀读取与尾段写入是两个独立逻辑 Part，不能为了省复制而让 PartCommitter 与 Attempt 同时争用同一文件句柄。
- **两种可行路径**：A) 不 append：关闭/冻结原 TempFile，前缀用限长 Reader 读取 `[100, 140)`，尾段写入新的 TempFile；B) 支持 append：必须证明 append 起点恰为 140、尾段写入与前缀 Reader 不争用句柄、失败后仍能正确拆分，且 `part_written` 连续无洞。不同磁盘、内存和自定义 TempFile 的能力不一致。
- **权衡**：A 多一个 TempFile/生命周期对象，但基础协议简单、兼容所有实现；B 可能减少存储对象或复制，但会引入可变 TempFile、游标和并发读写状态。Reader 在 `finish()` 后冻结内容的既有约束更适合 A。
- **已决**：第一版不要求 append；失败后关闭旧 writer，前缀通过限长只读 Reader 保留，尾段用新 TempFile 从剩余 Range 起点写入。`part_written` 是 write 成功接受的连续字节，不承诺崩溃恢复。
- **剩余问题**：前缀 Reader 是否零拷贝、限长由 TempFile 还是 adapter 实现；写端关闭/flush、`destroy()` 与前缀 Part 生命周期的接口。

### C2. 前缀 reader 与提交队列的原子拆分

- **问题含义**：父 Part `[100, 200)` 的 Attempt 将 `[100, 140)` 写入 TempFile 后失败，输出游标仍为 100。需要新建已完成前缀 Part `[100, 140)`，并为尾段 `[140, 200)` 新建 Part/Range 请求。
- **必须保证**：不能先让前缀 Reader 对 PartCommitter 可见而尾段范围尚未登记，也不能先排尾段请求再决定前缀边界。Scheduler、PartCommitter 和 Attempt 关联必须看到一致的父子范围；已输出字节不回滚、不重复；父 Part 归档，Attempt 保留请求时快照并更新当前归属到前缀 Part。
- **建议时序**：① 失败 Attempt 停止写入并关闭/finalize 原 TempFile，冻结 `part_written=40`；② 构造不可变 SplitPlan（父 generation、限长前缀 Reader、尾段 TempFile/请求描述、Attempt 关联更新）；③ 在不 `await` 的状态临界区校验 generation/范围/Task 状态，原子登记子 Part、父审计关系和新 generation；④ 通过 PartCommitter 的一次批量 split/submit 命令发布前缀 Reader；⑤ 只有计划成功后才把尾段请求交给 AdmissionCoordinator，取得 lease 时再核验 generation；⑥ 任一步发布失败，回滚尚未可见对象并释放资源，不发尾段请求。
- **前缀输出**：前缀若 start 等于当前 `OutputWriter.position` 可立即消费，否则排队；尾段 lease 可稍后取得，前缀可先输出。
- **边界情况**：`part_written=0` 时不建零长度前缀；写入量达到预期时无需尾段请求；范围或资源校验不一致则中止拆分并由 Task 错误仲裁器决定失败。
- **仍待确认**：PartCommitter 是否提供原子批量 split/submit API，或 Scheduler 与 Actor 共用 transaction API；split 提交是否等待 Reader ready；中途失败具体回滚哪些 TempFile/Part 对象。推荐方案不是已批准的接口签名。
- **需要回答**：接受“单个批量命令原子登记前缀与尾段计划”的要求吗？若不接受，需指定防止“前缀可见、尾段未登记”或反向不一致的替代事务边界。

### C3. 父子 Part 的历史、进度及 Attempt 归属

- **已决**：父 Part 有已下载进度时，前缀 Part 替换原 SubTask 并成为相关既有 Attempt 的当前数据归属 Part；Attempt 的物理请求事实不改写，并单独保留请求时携带的 Range 及对应 Part 快照。前缀下载进度不重复计入网络量。
- **剩余问题**：父审计记录需保留哪些拆分元数据、Attempt 是否另留历史 Part lineage 引用、UI 是否显示父级历史行，以及父记录何时可释放。
- **边界**：物理 Attempt 请求事实不能改写；子 Part 不应把父级已下载字节重复计入网络量；逻辑有效进度与网络流量分开。
- **冲突面**：DownloadTask.progress、CLI Part 行、日志/诊断快照、`decision_id` 因果链、TempFile 销毁。
- **建议**：父 Part 保留不可变审计记录，记录拆分区间和原因；Attempt 当前归属更新至前缀 Part，但保留不可变请求时快照；前缀有效完成量不重复计网络流量，尾段从零计自身进度。父级历史行可默认折叠或仅诊断展示。
- **需要回答**：UI 是否显示父级历史行（建议默认折叠/只在诊断中显示）。

### C4. destroy/report/clean 的并发与错误契约

- **决策空间**：用户已确定 Scheduler 调用 `destroy()`，TempFile 自行决定何时向 Manager 报告可回收，Manager 决定时机（默认立即删除），Task 终态调用 `clean()` 强制清理。尚未定义这些操作和活跃 reader/writer 的并发。
- **边界**：`destroy()` 是不再需要的请求，不应在活跃 reader 仍需要数据时强制删除；Manager `clean()` 是强制 Task 级清理，不依赖收到回收报告；默认 Manager 对可回收报告立即删除。
- **冲突面**：PartCommitter Reader close、TempFile 自己关闭句柄、Manager 注册表、Task cancel/timeout、异步文件删除语义。
- **建议**：`destroy()` 幂等；TempFile 在内部 reader/writer 关闭且无人再读后发一个幂等 reclaim report；Manager 按 task_id + tempfile_id 跟踪资源，默认收到报告立即删除。`clean(task_id)` 先阻止新资源登记，再关闭/取消关联句柄并尽力清理所有资源，收集错误后返回；删除失败列为 cleanup errors，不覆盖主任务错误。
- **已决**：所有 Task 终态均调用 `clean()`；`clean()` 不自行处理 timeout。外层 Task Cleanup Timeout 到期时记录 WARNING 并继续 Task `finish()`；删除失败也记录 WARNING 并略过，不改变 Task 结果。
- **仍待定**：cleanup timeout 到期时未完成的 `clean()` 是继续后台执行、取消/强制关闭，还是 `finish()` 后保留清理任务；Windows 打开文件删除失败时的重试/孤儿清单和进程退出行为。

### C5. flush、close、destroy、clean 错误聚合

- **决策空间**：Attempt 数据已完整但 TempFile flush/close 失败时，存储层可能仍可证明完整；cleanup 还可能在网络主因后失败。错误优先级和结果状态需区分。
- **边界**：只有存储层能证明实际数据完整才标记 Part complete；cleanup 失败不应抹掉原始网络/输出错误；TempFileManager `clean()` 仍必须尝试清理其余资源。
- **冲突面**：Attempt 完成状态、TempFileManager report、Task 主错误、Exception chaining/ExceptionGroup。
- **建议**：写入/flush/close 是数据正确性路径，不能证明完整即 Part 失败；`destroy`/Manager 删除是回收路径，作为 cleanup error 附加到 Task 诊断。全部清理继续 best-effort，最后汇总多个错误。
- **已决**：清理/删除失败作为 WARNING 并略过，不把原本成功的 Task 改为失败，不增加 strict cleanup option。
- **仍待定**：多个清理错误的 WARNING 聚合格式、资源标识字段和是否记录孤儿清单。

---

## D. OutputWriter、PartCommitter 与哈希

### D1. 下载中哈希失败后的事后重读策略

- **已决**：`fallback_to_hash_after_download` 默认 True；下载中失败算法集合并入完成后重读列表；设 False 时不自动并入。两种主模式仍为独立配置。
- **决策空间**：事后重读仅在目标完整、可读、稳定时执行；无法重读时如何逐算法报告失败仍需细化。
- **边界**：事后重读只在目标可读、输出完整且 finish 成功后进行；不得因 hash sink 错误重放或回滚已写字节；自定义 Writer 不参加库内同步 Tee。
- **冲突面**：`hash_failure_is_fatal`、`hash_during_download`、`hash_after_download`、文件 seek/read capability、目标被外部修改、`finish()`。
- **建议**：重算仅在最终目标完整、可读且稳定时执行；某算法失败不覆盖其他成功算法结果。
- **仍待回答**：目标不可读或事后重算失败时如何呈现每算法来源/失败原因；已确认结果映射本身只放有效摘要。

### D2. 多算法部分成功的 Result 结构与自定义摘要协议

- **决策空间**：多算法可并行，任一算法可能失败；自定义 Writer 可提供 `Awaitable[str]` 摘要，但摘要名称、算法、来源、错误表示未定。
- **边界**：不能把空摘要伪装为有效 digest；摘要需能对应算法与计算模式；用户显式要求某算法但结果缺失要遵循 `hash_failure_is_fatal`。
- **冲突面**：DownloadResult 公共类型、hash sink、事后 reader、Task 成功状态、异步 property 生命周期。
- **已决**：结果形状为 `dict[str, str]`，以规范化算法名映射有效摘要；失败算法不放入结果映射。自定义 Writer 提供 `get_hashes(algorithms) -> Awaitable[dict[str, str]]`，由 Writer 返回摘要映射；不参与库内同步 Tee。
- **仍待回答**：下载结果是否另有诊断字段记录算法模式/错误原因；摘要算法名的规范化规则和别名策略。

### D3. 外部 Writer 关闭默认在成功/失败/取消时的差异

- **已决**：外部 Writer 默认由 Task 持有并关闭；`close` 可用单一 bool 控制所有终态，或以 `success`、`failure`、`cancelled` 的 TypedDict 分别配置，默认 True。从当前游标写入且不 seek/truncate。
- **边界**：从当前游标写入，不 seek/truncate；任务活动期间调用方不应并发访问；close-on-abort 不能改变 OutputWriter position 或触发重放。
- **冲突面**：`OutputWriter.finish/abort`、Task cancel、hash-after-download 的可读阶段、调用方可用性。
- **边界**：任务活动期间调用方不应并发访问；close-on-abort 不能改变 OutputWriter position 或触发重放。
- **冲突面**：`OutputWriter.finish/abort`、Task cancel、hash-after-download 的可读阶段、调用方可用性。
- **剩余问题**：具体字段/API 名称，以及自定义 Writer 如何声明关闭后仍可读。完成后哈希默认在 Writer 关闭前执行。

### D4. PartCommitter Actor 的 submit/finish/seal/取消线性化

- **决策空间**：每 Task 单消费者 Actor 已决定，但消息协议、Actor 退出、finish 与 Task cancel 并发顺序仍未定义。seal marker 本身也需要等待消费者确认。
- **边界**：同一时刻最多一个 reader 写 OutputWriter；已确认输出不可回退；finish 必须在此前所有合法提交之后；cancel 后不接受新提交。
- **冲突面**：Scheduler submit、DirectTempFile seal barrier、Writer finish/abort、actor task cancellation、future completion。
- **建议**：Actor 使用单一有界命令队列；命令具有单调序号和 ack。`seal`、`finish`、`abort` 都是 barrier 命令；进入 abort 后拒绝新命令并确认当前写完成/取消后统一退出。队列满时 submit 应 backpressure，不无界缓存。
- **需要回答**：取消时是否允许当前同步文件写完成再 abort（建议允许正在执行的有限块完成，记录实际接受量后停止）。

### D5. 短写与 Tee sink 的接受量语义

- **决策空间**：真实 Writer 可能返回短写；hash sink 可能先更新而真实目标部分失败，或反过来。多 sink 无法形成真正事务。
- **边界**：OutputWriter.position 只按真实目标可确认接受的字节增加；部分写后失败不重放；哈希不能把未输出字节算进完整摘要。
- **冲突面**：同步/异步 Writer 协议、Tee 顺序、PartCommitter 位置、hash mode、错误后诊断摘要。
- **建议**：把每个输入 chunk 切成子块；先写真实目标并循环处理短写，得到确认字节数后再将同一已接受切片喂给各下载中 hash sink。Hash sink 失败不回滚真实目标，按哈希失败配置处理并对该算法标记无效。无法确定真实写入量时立即 Task fail。
- **需要回答**：如果某个 hash sink 接受了切片但之后抛异常，允许其他算法继续吗（建议允许，按算法独立记录）。

### D6. Staging 发布与目标已存在时的平台语义

- **已决**：不提供 `overwrite` 选项；默认以 `wb` 打开最终目标，不能打开即失败。Staging 默认关闭，可传 `True` 自动选择带序号后缀的 staging 路径（避开已有 staging 文件），或手动指定路径并直接 `wb` 打开、不检查覆盖。下载后哈希在 move/rename 到最终路径之后基于最终 Path 计算。
- **决策空间**：直接打开和 move/rename 的平台行为仍可能覆盖/拒绝已有最终目标；库不提供 overwrite 检查或策略，具体结果由操作系统文件语义决定。
- **边界**：不添加存在性预检或 overwrite 语义；staging 失败必须清理临时文件；发布后才算 Task 成功；下载后哈希使用最终路径。
- **冲突面**：FileOutputWriter、Windows 文件占用/rename、系统 move/replace 语义、hash-after-download、Task timeout/clean。
- **建议（实现层）**：自动 staging 在目标附近创建唯一序号文件；发布使用系统 rename/move，不增加库级 overwrite 语义。手动 staging 可跨卷时由平台选择 move 或 copy+delete，并明确非原子窗口。
- **仍待回答**：自动 staging 路径相对目标目录的精确位置与序号分配原子性；手动 staging 跨卷时 move/copy 语义；rename/move 在目标已存在、发布成功但目录 fsync 失败时的 Task 状态。

---

## E. SchedulerConfig、公开 API 与统一术语

### E1. SchedulerConfig 默认值、Request 覆盖与 Scheduler 工厂

- **已决**：Request 可覆盖全部 Task 级 `SchedulerConfig` 字段，也可直接指定自定义 Scheduler 类；Session 级/域名级 `AdmissionCoordinator` Manager 由 Session 提供并共享，Request 不得替换或绕过。
- **决策空间**：自定义 Scheduler 类的构造/工厂签名、Session 配置基线及请求覆盖后的校验/冻结顺序还未定；Request 的局部数值仍须与 Session 可授予 lease/资源能力一致。
- **边界**：Request 覆盖只影响单 Task；不能改变 Session limiter 总上限、共享客户端或全局资源限制。所有数值需运行时校验、配置快照冻结。
- **冲突面**：§4 调度参数、SessionOptions/RequestOptions、Session connection limiter、首请求模式、CLI defaults。
- **建议**：Request 可覆盖首请求模式、单任务最大连接数、分片阈值/目标时间/扫描周期；Session-only 包含总连接上限、最大活动 Task 数、底层客户端/限速器和策略工厂。Request max connections 仍不能超过 Session lease 限制。
- **剩余问题**：`min_part_size`、吞吐效率系数、每周期最大拆分数等具体 SchedulerConfig 默认值与范围校验，属于参数设计/测试问题；Request 覆盖权限已确定为全部 Task 级字段。

### E2. 停滞检测字段命名与采样周期

- **已决**：`max_no_progress_seconds` 显式为 `0` 或 `None` 均关闭停滞检测；字段省略表示继承 preset/Session 基线。`max_stalled_recoveries` 是 DefaultRecoveryPolicy 的停滞恢复预算。
- **剩余问题**：字段名是否更名为 `stall_detection_timeout_seconds`，以及是否需要独立 `stall_poll_interval_seconds`/采样周期和默认值。

### E3. RetryConfig 校验错误与预算接口模型

- **已决**：`RecoveryPolicy` 为抽象接口；未实现必需抽象成员的子类不能实例化。参数校验只接受 DefaultRecoveryPolicy 的合法配置或 `RecoveryPolicy` 实例，其他类型同步抛 `TypeError`。
- **剩余问题**：抽象成员的具体签名/预算属性、自定义策略预算配置模型仍属 API 设计。
- **边界**：配置校验在 Request 入队/任务创建的同步阶段完成；错误不得在后台悄悄变成重试。自定义策略不能绕过 Scheduler 总期限、安全错误和连接额度。
- **冲突面**：Session 默认与 Request overlay、TypedDict 静态类型、RecoveryPolicy protocol、可选 preset、自定义策略工厂。
- **建议**：Session 保存未经冻结的配置输入；Task 创建时解析为 frozen `ResolvedRetryConfig`；`RecoveryPolicy` 提供只读能力声明（例如 `manages_retry_budget: bool`、`uses_external_io: bool`），未声明按自管预算/纯计算的保守默认拒绝初始化。提供结构化 `InvalidRetryConfig`，字段路径和原因可机器读取。
- **仍待回答**：DefaultRecoveryPolicy 配置非法时的结构化错误类型、字段路径格式与精确校验时机。

### E4. Recovery 事件公开 schema

- **已决**：保留 `RecoveryActionAccepted` 与 `RecoveryScheduled`。前者表示决策已确认可用，后者表示决策开始执行。事件需要携带原决策引用/ID、时间戳和新发请求信息；`exceptiongroup` 作为依赖用于确实同时发生且无法排序的异常。
- **决策空间**：事件对外类型、决策引用是否只使用 ID、时间戳时钟/单位、请求标识结构和无请求动作的空值语义还未定。
- **边界**：恢复动作不携带 delay；Scheduler 执行退避。事件需反映已接受/已排程，而非候选 yield；所有公开结果字段应稳定且不泄露可变内部对象。
- **冲突面**：事件 enum、RetryConfig、SchedulerConfig、日志、DownloadResult、哈希模式和 `retry.md` 原稿。
- **建议**：事件包含原决策 ID、当前时间戳、动作类型和所关联的新请求/Attempt 信息，不携带活对象；`RecoveryScheduled` 在决策开始执行时触发，而非仅进入队列。退避字段按 `draft.md` 使用 RTT 参数并由 Scheduler 消费。
- **仍待回答**：事件公开 schema、日志兼容迁移及请求/Attempt 信息应携带标识还是快照；关联多个新请求时如何表示。

---

## 剩余讨论顺序建议

1. **先定恢复/存储正确性**：A6 候选等待 lease 后是否重求策；B1 未知 Range 的 seal 触发时机；B3 已标为不适用；C1 限长 Reader 接口；C2 原子拆分提交机制；C4 cleanup timeout 到期后未完成清理的生命周期。
2. **再定结果契约**：D1 逐算法哈希失败诊断；D2 摘要算法规范化/诊断字段；D3 Writer 关闭后读取能力；D4/D5 Actor barrier 与多 hash sink 故障隔离；D6 最终路径已存在及跨卷 move 行为。
3. **最后收敛配置/API**：A1 Manager scope 与配置归属；A2 cleanup timeout 默认值；E1 自定义 Scheduler 工厂/校验；E2 停滞字段命名；E3 策略预算接口签名/错误类型；E4 事件 schema。

每项确认后，应同步更新 `design.md` 对应章节并从本文“待决”部分移除或标注为已决；实现层细节可保留在本文件的建议/验证条件中，但不要把建议误写成用户已批准的行为。
