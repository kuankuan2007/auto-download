# auto-download

基于接口和异步协程的下载库，支持 Python 3.10 及以上版本。0.2 API 与
`auto_download._old` 中的旧版不同。

## 安装

```bash
pip install auto-download
```

## Python API

```python
from pathlib import Path
import auto_download as ad

request = ad.DownloadTaskRequest("https://example.com/file.zip", Path("file.zip"))
result = ad.request(request, max_retries=2, timeout=30.0)
print(result.path, result.bytes_written)
ad.shutdown()
```

异步调用使用 `await ad.asyncRequest(request)`。
`ad.callbackRequest(request, callback)` 返回 `DownloadTask`，完成时调用一次
`callback(task)`。`ad.rawRequest(request)` 也会立即返回任务。
使用 `task.result(timeout)` 或 `await task.wait()` 获取结果或抛出下载异常。
`task.done`、`task.status`、`task.event`、`task.addListener(callback)` 和
`task.cancel()` 分别提供轮询、状态、多线程等待、通知和取消。事件表示进入任意
终态，并不代表成功。监听器在回调线程执行。`task.task` 属于会话的事件循环，
其他循环应使用 `wait()`；取消等待不会取消下载。不要在事件循环线程阻塞等待。

## 会话与进度

```python
import httpx
import auto_download as ad

options = ad.DownloadOptions(
    max_retries=3,
    timeout=httpx.Timeout(30.0, connect=5.0),
    max_connections=4,
    min_part_size=4 * 1024 * 1024,
)
with ad.RichProgressView(show_parts=True) as view:
    components = ad.DownloadComponents(progress_view=view)
    with ad.DownloadSession(options=options, components=components) as session:
        result = session.request(request, timeout=None)
```

单次调用的 `options`、`max_retries`、`timeout` 和 `components` 覆盖会话默认值；
创建会话时也可以直接传入 `max_retries` 和 `timeout`。超时支持 HTTPX 的
`Timeout` 对象、数值、元组和 `None`；`None` 表示禁用超时。
`max_retries=None` 表示请求无限重试。与旧版一致，POST 等请求也会重试，可能重复
执行有副作用的操作；不允许重复时应设置 `max_retries=0`。会话内任务共享连接上限，由
`max_total_connections` 控制，默认采用会话的 `options.max_connections`；
`max_connections` 则控制单个任务的分段并发。`DownloadComponents` 支持注入自定义
`HttpClient`、`DownloadStrategy`、`TempFileManagerBase`、`ProgressView` 和
`progress_factory`。调用方注入的资源由调用方关闭，会话创建的资源由会话关闭。
异步代码可使用 `async with DownloadSession(...)` 和
`await session.asyncRequest(request)`。关闭会话会取消活动任务并等待清理。
模块级默认会话按需创建，可使用 `shutdown()` 关闭。

HTTP 接口位于 `auto_download.clint.define`，默认 `HttpxClient` 位于
`auto_download.clint.httpd`；临时存储接口由 `auto_download.tempfile` 导出。
每个会话拥有一个后台事件循环，可运行多个任务；每个任务拥有自己的子任务和进度模型。
`DownloadTaskRequest` 支持原始 `body`、表单 `data` 和可选的
`status_checker(subtask, response)`：返回 `None` 表示接受，返回异常表示拒绝并重试。
代理、TLS 校验和客户端证书可通过注入包装了自定义 `httpx.AsyncClient` 的
`HttpxClient` 配置；会话结束后由调用方关闭该客户端。

每个任务有一个 `Progress`，每个子任务有一个 `ProgressTask`；快照记录有效字节、
最近速度和整数重试次数。连接空闲时会在满足 `min_part_size` 的前提下拆分剩余最长的分段。
分段重试保留已完成的字节，单流重试则从头开始；必要时探测 Range，不支持时回退单流。
如果服务器没有强 ETag 或 Last-Modified，无法检测多段下载期间发生的同长度资源变化。
除非设置 `overwrite=True`，否则不覆盖已有目标；
目标目录必须存在。临时文件与目标位于同一文件系统。目前不支持跨进程断点续传。
不覆盖已有文件时的原子提交要求目标文件系统支持硬链接。

自定义临时存储可设置 `supports_ordered_commit = True` 并实现
`commit_parts(indices, overwrite)`，按给定顺序合并分段，从而支持动态拆分；
未实现该能力的存储继续使用原有固定分段提交方式。

## 命令行

```bash
auto-download https://example.com/file.zip -f file.zip -m 4 -r 3
auto-download https://example.com/file.zip --log-file download.log --file-log-level DEBUG --console-log-level INFO
auto-download --help
```

Python 库使用标准 `auto_download` 命名空间日志，不自行安装处理器或配置日志；
宿主应用可配置该 logger 获取会话和下载事件。INFO 包含嗅探、分段、拆分与合并；
WARNING 提示重试、回退等重要情况；DEBUG 提供请求及错误诊断信息。

CLI 默认将 INFO 及以上日志追加到当前目录的 `auto-download.log`，并在控制台显示
WARNING 及以上日志。`--log-file`、`--file-log-level` 和 `--console-log-level`
可分别设置路径和等级，等级支持 DEBUG、INFO、WARNING、ERROR、CRITICAL。
`--quiet` 仅隐藏进度，不关闭日志。`--rich-traceback` 在控制台完整显示异常调用栈。
意外失败时会提示日志位置及开启 DEBUG 的方式。日志可能包含敏感异常详情，分享前请检查。
退出码：成功为 0，失败为 1，参数错误为 2，Ctrl+C 为 130（活动下载会被取消并清理）。

## 开发

```bash
uv sync --extra dev
uv run pytest
uv run pylint src/auto_download tests
```

端到端测试会生成随机文件，并在下载后校验 SHA-256。普通测试覆盖 8 B、8 KiB、
8 MiB，以及不支持分片的 8 KiB 和 8 MiB 响应。800 MiB 和 8 GiB 限速网络测试需显式启用，
并确保临时目录有足够空间同时存放源文件与下载文件：

```powershell
$env:AUTO_DOWNLOAD_RUN_LARGE_TESTS = "1"
uv run pytest tests/test_business_download.py -m large
```

本地服务器对每个响应连接限速为 128 MiB/s，并在每个 1 MiB 数据块后加入最多 0.5 ms 的随机抖动。

## 许可证

[Mulan Public License 2.0](./LICENSE)。
