import pathlib
import time
import tempfile
import typing as _tt
from .define import TempFileManagerBase, TempFileBase

TEMP_ROOT = pathlib.Path(tempfile.gettempdir()) / "auto-download"


class TempFile(TempFileBase):
    path: pathlib.Path
    __clean: _tt.Callable[[], None]

    def __init__(self, path: pathlib.Path, clean: _tt.Callable[[], None]):
        self.path = path
        self.__clean = clean

    def clean(self):
        self.__clean()


class TempFileManager(TempFileManagerBase):
    __root: pathlib.Path
    __files: list[pathlib.Path] = []

    def __init__(self, root: pathlib.Path = TEMP_ROOT / str(time.time_ns())):
        self.__root = root
        self.__root.mkdir(parents=True, exist_ok=True)

    def create(self):
        path = self.__root / str(time.time_ns())
        path.touch()
        self.__files.append(path)
        return TempFile(path, lambda: self.__clean_file(path))

    def __clean_file(self, path: pathlib.Path):
        if path not in self.__files:
            return
        self.__files.remove(path)
        if path.exists():
            path.unlink()

    def clean_all(self):
        pass
