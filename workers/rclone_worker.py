import threading
from PySide6.QtCore import QThread, Signal
from core.rclone_motoru import RcloneEngine


class RcloneRemotesWorker(QThread):
    remotes_ready = Signal(bool, list)  # (is_available, remotes)

    def __init__(self, engine: RcloneEngine):
        super().__init__()
        self.engine = engine

    def run(self):
        avail = self.engine.is_available()
        remotes = self.engine.list_remotes() if avail else []
        self.remotes_ready.emit(avail, remotes)


class RcloneListWorker(QThread):
    list_ready = Signal(list)
    worker_error = Signal(str)

    def __init__(self, engine: RcloneEngine, remote: str, subpath: str):
        super().__init__()
        self.engine = engine
        self.remote = remote
        self.subpath = subpath

    def run(self):
        try:
            items = self.engine.list_path(self.remote, self.subpath)
            self.list_ready.emit(items)
        except Exception as exc:
            self.worker_error.emit(str(exc))


class RcloneTransferWorker(QThread):
    progress_line = Signal(str)
    transfer_done = Signal(str)
    worker_error = Signal(str)

    def __init__(self, engine: RcloneEngine, src: str, dst_dir: str, downloaded_file_path: str = ""):
        super().__init__()
        self.engine = engine
        self.src = src
        self.dst_dir = dst_dir
        self.downloaded_file_path = downloaded_file_path
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()
        self.requestInterruption()
        self.engine.cancel_all_transfers()

    def run(self):
        try:
            self.engine.transfer_file(
                self.src,
                self.dst_dir,
                progress_cb=self.progress_line.emit,
                cancel_event=self._cancel_event,
            )
            self.transfer_done.emit(self.downloaded_file_path)
        except Exception as exc:
            self.worker_error.emit(str(exc))


class RcloneOpWorker(QThread):
    """Generic async worker for rclone delete, mkdir, moveto, link, and about."""
    op_done = Signal(str, object)
    worker_error = Signal(str)

    def __init__(self, engine: RcloneEngine, op: str, arg1: str, arg2: str = ""):
        super().__init__()
        self.engine = engine
        self.op = op
        self.arg1 = arg1
        self.arg2 = arg2

    def run(self):
        try:
            if self.op == "delete":
                self.engine.delete_remote_file(self.arg1)
                self.op_done.emit(self.op, None)
            elif self.op == "mkdir":
                self.engine.mkdir(self.arg1)
                self.op_done.emit(self.op, None)
            elif self.op == "moveto":
                self.engine.moveto(self.arg1, self.arg2)
                self.op_done.emit(self.op, None)
            elif self.op == "link":
                url = self.engine.create_public_link(self.arg1)
                self.op_done.emit(self.op, url)
            elif self.op == "about":
                info = self.engine.get_about(self.arg1)
                self.op_done.emit(self.op, info)
            else:
                raise ValueError(f"Unknown rclone op: {self.op}")
        except Exception as exc:
            self.worker_error.emit(str(exc))
