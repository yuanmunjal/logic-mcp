"""Persistent client for the logicctl Swift helper.

The helper is kept alive for the life of the server so that CoreMIDI ports stay
open (the Mackie Control surface drops its state if the port closes) and so we
don't pay process-launch cost on every UI query.
"""
from __future__ import annotations
import json, os, subprocess, threading, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "bin" / "logicctl"


class HelperError(RuntimeError):
    pass


class Ctl:
    def __init__(self, helper: Path = HELPER):
        self.helper = Path(helper)
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self._id = 0

    def _spawn(self) -> None:
        if not self.helper.exists():
            raise HelperError(f"helper binary missing: {self.helper} (run build.sh)")
        self.proc = subprocess.Popen(
            [str(self.helper)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )

    def call(self, cmd: str, timeout: float = 30.0, **kw) -> dict:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._spawn()
            assert self.proc and self.proc.stdin and self.proc.stdout
            self._id += 1
            req = {"cmd": cmd, "id": self._id}
            req.update({k: v for k, v in kw.items() if v is not None})
            try:
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError):
                self._spawn()
                assert self.proc and self.proc.stdin
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()

            deadline = time.time() + timeout
            while time.time() < deadline:
                line = self.proc.stdout.readline()
                if not line:
                    raise HelperError("helper closed unexpectedly")
                line = line.strip()
                if not line:
                    continue
                try:
                    resp = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if resp.get("id") == self._id:
                    return resp
            raise HelperError(f"timeout waiting for {cmd}")

    def ok(self, cmd: str, **kw) -> dict:
        """Call and raise on failure, so tool handlers can stay flat."""
        r = self.call(cmd, **kw)
        if not r.get("ok"):
            raise HelperError(r.get("error", "unknown helper error"))
        return r

    def shutdown(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.call("quit", timeout=2)
            except Exception:
                pass
            try:
                self.proc.terminate()
            except Exception:
                pass


CTL = Ctl()
