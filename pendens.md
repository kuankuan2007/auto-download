# 待决策事项清单

> 本文只记录尚未定案的架构、API 和实现边界问题。已决定的最终设计集中在 `draft.md`；本文不保留已解决事项的讨论或结论。
>
> 本项目按大版本重构处理，不要求旧 API 或旧行为兼容。`design.md` 是既有综合设计，`draft.md` 是本轮已形成的最终设计文本；`retry.md` 保留为讨论原稿。

---

## A. 重试、期限与策略

---

## B. DirectTempFile、Range 与 seal

---

## C. TempFile 生命周期与 Part 拆分

### C4. TempFile 独立生命周期与 destroy/report 的并发契约

- **已决**：TempFile 正常回收路径要求写入流关闭、Scheduler 调用 `finish()`、Reader 流关闭及 PartCommitter 调用 `destroy()`；异常/取消/废弃路径要求写入流关闭并由 Scheduler/生命周期所有者调用 `discard()`。Part-0 使用特殊 TempFile，但 Reader 同样通过偏移 0 的元数据封装 Awaitable 提交给 PartCommitter。Manager 仅负责清理。详见 `draft.md` §0、§1.4、§4、§5。

---

## D. OutputWriter、PartCommitter 与哈希

---

## E. SchedulerConfig、公开 API 与统一术语

### E4. 退避配置与恢复事件

- **已决**：旧 `retry_backoff` 字段及策略配置不纳入新设计，不做兼容映射、归并或运行时读取；退避唯一由 `RetryConfig` 中的 RTT 参数表达，并由 Scheduler 执行。多算法哈希结果使用 `dict[str, str]`，详见 `draft.md` §5。保留独立的 `RecoveryActionAccepted` 和 `RecoveryScheduled`：前者表示候选已通过校验并原子提交计划，后者表示对应恢复操作已进入 Scheduler/AdmissionCoordinator 调度队列。后者可能因 Task 在其发生前取消/超时而不出现；两者共用 `decision_id`，仅携带动作类型及必要标量元数据。详细定义见 `draft.md` §1.3。
