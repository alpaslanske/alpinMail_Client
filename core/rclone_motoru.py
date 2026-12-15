import os
import json
import subprocess
import threading
from typing import List, Dict, Any, Callable, Optional
from config import get_rclone_executable, RCLONE_CONF_PATH


class RcloneEngine:
    def __init__(self):
        self.exe = get_rclone_executable()
        self._proc_lock = threading.Lock()
        self._active_procs: set = set()

    def _base_cmd(self) -> List[str]:
        cmd = [self.exe]
        if os.path.exists(RCLONE_CONF_PATH):
            cmd.extend(["--config", RCLONE_CONF_PATH])
        return cmd

    def is_available(self) -> bool:
        try:
            res = subprocess.run([self.exe, "version"], capture_output=True, text=True, timeout=5)
            return res.returncode == 0
        except Exception:
            return False

    def list_remotes(self) -> List[str]:
        if not self.is_available():
            return []
        res = subprocess.run(self._base_cmd() + ["listremotes"], capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def list_path(self, remote: str, subpath: str = "") -> List[Dict[str, Any]]:
        target = f"{remote}{subpath}"
        cmd = self._base_cmd() + ["lsjson", "--", target]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone lsjson failed")
        items = json.loads(res.stdout or "[]")
        items.sort(key=lambda x: (not x.get("IsDir", False), x.get("Name", "").lower()))
        return items

    def transfer_file(self, src: str, dst_dir: str, progress_cb: Optional[Callable[[str], None]] = None,
                      cancel_event: Optional[threading.Event] = None):
        cmd = self._base_cmd() + ["copy", "--stats", "0.5s", "--stats-one-line", "-v", "--", src, dst_dir]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        with self._proc_lock:
            self._active_procs.add(proc)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    break
                clean = line.strip()
                if clean and progress_cb:
                    progress_cb(clean)
            proc.wait(timeout=10)
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Transfer cancelled.")
            if proc.returncode != 0:
                raise RuntimeError(f"rclone transfer failed with code {proc.returncode}")
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._proc_lock:
                self._active_procs.discard(proc)

    def cancel_all_transfers(self):
        with self._proc_lock:
            procs = list(self._active_procs)
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass

    def delete_remote_file(self, remote_full_path: str):
        cmd = self._base_cmd() + ["deletefile", "--", remote_full_path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone delete failed")

    def mkdir(self, remote_full_path: str):
        cmd = self._base_cmd() + ["mkdir", "--", remote_full_path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone mkdir failed")

    def moveto(self, src_remote_path: str, dst_remote_path: str):
        cmd = self._base_cmd() + ["moveto", "--", src_remote_path, dst_remote_path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone moveto failed")

    def create_public_link(self, remote_full_path: str) -> str:
        cmd = self._base_cmd() + ["link", "--", remote_full_path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "rclone link failed (remote may not support public links)")
        link = res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else ""
        if not link:
            raise RuntimeError("rclone did not return a shareable link.")
        return link

    def get_about(self, remote: str) -> Dict[str, Any]:
        cmd = self._base_cmd() + ["about", "--json", "--", remote]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            return {}
        try:
            return json.loads(res.stdout or "{}")
        except Exception:
            return {}
