import abc
import pathlib
import enum

class TempFileStatus(enum.Enum):
    USEABLE = "USEABLE"
    CLEANED = "CLEANED"

class TempFileBase(abc.ABC):
    path: pathlib.Path
    @abc.abstractmethod
    def clean(self):
        ...

class TempFileManagerBase(abc.ABC):
    @abc.abstractmethod
    def create(self) -> TempFileBase:
        ...
    @abc.abstractmethod
    def clean_all(self):
        ...
