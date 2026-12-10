import pathlib
import dataclasses
import enum

from ..progress import Progress

@dataclasses.dataclass
class DownloadTaskRequest:
    url: str
    save_path: pathlib.Path

class DownloadTaskStatus(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    FINISHED = "finished"

class DownloadTask:
    request: DownloadTaskRequest
    status: DownloadTaskStatus = DownloadTaskStatus.PENDING
    progress: Progress

class DownloadSession:
    def __init__(self, task: DownloadTask):
        self.task = task
        self.status = "pending"
        self.progress = 0
        self.speed = 0
        self.downloaded_size = 0
        self.total_size = 0
        self.eta = 0
        self.status = "pending"