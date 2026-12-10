import io

from rich.console import Console
from rich.progress import BarColumn

from auto_download import DownloadTask, DownloadTaskRequest, RichProgressView
from auto_download.progress import Progress, TaskStatus
from auto_download.progress import define as progress_define


def test_retry_rolls_back_effective_progress():
    progress = Progress()
    progress.set_total(10)
    part = progress.new_task(10)
    part.update(status=TaskStatus.RUNNING, current=7)
    part.update(status=TaskStatus.RETRYING, current=0, retry_count=1)
    assert progress.snapshot.current == 0
    assert part.snapshot.retry_count == 1
    part.update(status=TaskStatus.SUCCEEDED, current=10)
    assert progress.snapshot.current == 10


def test_speed_uses_recent_one_second_window(monkeypatch):
    class Clock:
        now = 100.0

        @classmethod
        def monotonic(cls):
            return cls.now

    monkeypatch.setattr(progress_define, "time", Clock)
    progress = Progress()
    progress.set_total(20)
    part = progress.new_task(20)
    part.update(status=TaskStatus.RUNNING, current=10)
    assert part.snapshot.speed == 10
    assert progress.snapshot.speed == 10
    assert progress.snapshot.eta == 1
    Clock.now += 1.1
    assert part.snapshot.speed == 0
    assert progress.snapshot.speed == 0
    assert progress.snapshot.eta is None


def test_sniffer_becomes_part_zero_and_waiting_parts_pulse(tmp_path):
    task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"),
                        lambda function, *args: function(*args))
    with RichProgressView(console=Console(file=io.StringIO(), width=200)) as view:
        bar_column = view._progress.columns[1]
        assert isinstance(bar_column, BarColumn)
        view.attach(task)
        task.probe_progress = Progress()
        task.probe_progress.new_task().update(status=TaskStatus.RUNNING)
        task.progress._notify()
        view.refresh()
        rows = [row for row in view._progress.tasks if row.visible]
        assert [row.description for row in rows] == ["Sniffer"]
        sniffer_id = rows[0].id
        assert bar_column.render(rows[0]).total is None

        task.is_multipart = True
        task.progress.set_total(8)
        first = task.progress.new_task(4)
        second = task.progress.new_task(4)
        view.refresh()
        rows = {row.description: row for row in view._progress.tasks if row.visible}
        assert set(rows) == {"Download", "Part-0", "Part-1"}
        assert rows["Part-0"].id == sniffer_id
        assert bar_column.render(rows["Part-0"]).total is None
        assert bar_column.render(rows["Part-1"]).total is None

        first.update(status=TaskStatus.RUNNING, response_received=True)
        view.refresh()
        assert bar_column.render(rows["Part-0"]).total == 4
        first.update(status=TaskStatus.RETRYING, response_received=False)
        view.refresh()
        assert bar_column.render(rows["Part-0"]).total is None
        second.update(status=TaskStatus.RUNNING, response_received=True)
        task.is_multipart = False
        task.progress.reset_tasks()
        task.progress.new_task(8)
        view.refresh()
        rows = [row for row in view._progress.tasks if row.visible]
        assert [row.description for row in rows] == ["Download"]
        assert rows[0].id == sniffer_id
        assert bar_column.render(rows[0]).total is None


def test_sniffer_becomes_single_download_without_duplicate_row(tmp_path):
    task = DownloadTask(DownloadTaskRequest("https://example.test/", tmp_path / "file"),
                        lambda function, *args: function(*args))
    with RichProgressView(console=Console(file=io.StringIO(), width=200)) as view:
        bar_column = view._progress.columns[1]
        assert isinstance(bar_column, BarColumn)
        view.attach(task)
        task.probe_progress = Progress()
        task.probe_progress.new_task().update(status=TaskStatus.RUNNING)
        task.progress._notify()
        view.refresh()
        sniffer = next(row for row in view._progress.tasks if row.visible)
        task.is_multipart = False
        task.progress.set_total(8)
        part = task.progress.new_task(8)
        view.refresh()
        rows = [row for row in view._progress.tasks if row.visible]
        assert [row.description for row in rows] == ["Download"]
        assert rows[0].id == sniffer.id
        assert bar_column.render(rows[0]).total is None
        part.update(status=TaskStatus.RUNNING, response_received=True)
        view.refresh()
        assert bar_column.render(rows[0]).total == 8
        part.set_total(None)
        view.refresh()
        assert bar_column.render(rows[0]).total is None