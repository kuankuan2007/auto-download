import enum
import weakref
import typing as _tt
import time

class TaskStatus(enum.Enum):
    PENDING = 0
    RUNNING = 1
    FINISHED = 2
    RUNNING_INTERMEDIATE = 10


ProgressListener = _tt.Callable[
    [
        "ProgressTask",  # task
        TaskStatus,  # status
        int,  # total
        int,  # current
        int,  # current
    ],
    None,
]


class ProgressTask:
    task_id: int
    progress: weakref.ref[ProgressListener]
    __status: TaskStatus
    __total: int
    __current: int
    __listener: weakref.WeakSet[ProgressListener]

    def __init__(self, task_id: int):
        self.task_id = task_id
        self.__status = TaskStatus.PENDING
        self.__total = 0
        self.__current = 0
        self.__listener = weakref.WeakSet()

    def add_listener(self, listener: ProgressListener) -> _tt.Callable[[], None]:
        self.__listener.add(listener)
        return lambda: self.remove_listener(listener)

    def remove_listener(self, listener: ProgressListener):
        self.__listener.remove(listener)

    def __notify_listener(self, increase: int = 0):
        for listener in self.__listener:
            listener(self, self.__status, self.__total, self.__current, increase)

    def update(
        self,
        status: TaskStatus | None = None,
        total: int | None = None,
        current: int | None = None,
    ):
        if status is not None:
            self.__status = status
        if total is not None:
            self.__total = total
        old_current = self.__current
        if current is not None:
            self.__current = current
        self.__notify_listener(self.__current - old_current)

    @property
    def status(self) -> TaskStatus:
        return self.__status

    @status.setter
    def status(self, value: TaskStatus):
        self.update(status=value)

    @property
    def total(self) -> int:
        return self.__total

    @total.setter
    def total(self, value: int):
        self.update(total=value)

    @property
    def current(self) -> int:
        return self.__current

    @current.setter
    def current(self, value: int):
        self.update(current=value)

    def __str__(self):
        return f"ProgressTask<{self.task_id}>"

    def __repr__(self):
        return f"ProgressTask<{self.task_id}>({self.__status.name}:{self.__current}/{self.__total})"


class Progress:
    __task_id_counter: int = 0
    task: set[ProgressTask] = set()
    __sepeed_window:list[tuple[float, int]] = []
    def new_task(self):
        task = ProgressTask(self.__task_id_counter)
        self.__task_id_counter += 1
        task.add_listener(self.__task_update)
        self.task.add(task)
        return task
    def __task_update(self, task: ProgressTask, status: TaskStatus, total: int, current: int, increase: int = 0):
        self.__sepeed_window.append((time.time(), increase))
    
    @property
    def speed(self) -> float:
        if len(self.__sepeed_window) < 2:
            return 0
        now=time.time()
        sum=0
        for update_time, increase in tuple(self.__sepeed_window):
            if (now-update_time) > 1: # 1s
                self.__sepeed_window.remove((update_time, increase))
            else:
                sum += increase
        return sum