"""One private pipe to the local ONNX interpreter, reused during a conversation."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from threading import Lock, Timer


class QueryWorker:
    def __init__(self, encoder):
        self.encoder = encoder
        self.lock = Lock()
        self.child = self.timer = None

    def _stop(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        proc, self.child = self.child, None
        if proc:
            proc.stdin.close()
            try:
                proc.wait(timeout=.25)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()

    def close(self):
        with self.lock:
            self._stop()

    def _expire(self, ticket):
        with self.lock:
            if ticket is self.timer:
                self._stop()

    def encode(self, text):
        with self.lock:
            if self.timer:
                self.timer.cancel()
            if self.child is None or self.child.poll() is not None:
                self._stop()
                self.child = subprocess.Popen(
                    [self.encoder.python, "-B", "-u", str(Path(__file__).resolve()), self.encoder.model_dir],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1"))
            try:
                self.child.stdin.write(json.dumps(text, ensure_ascii=False).encode() + b"\n")
                self.child.stdin.flush()
                if not select.select([self.child.stdout], [], [], 2)[0]:
                    raise TimeoutError("向量编码超时")
                result = json.loads(self.child.stdout.readline())
            except Exception:
                self._stop()
                raise
            ticket = Timer(120, lambda: self._expire(ticket))
            self.timer = ticket
            ticket.daemon = True
            ticket.start()
            return result


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/xixi-core"))
    from xixi_core.library_v04_encoder import LocalBGE
    model = LocalBGE(sys.argv[1], site_dir=str(Path(sys.prefix)/"lib"/f"python{sys.version_info.major}.{sys.version_info.minor}"/"site-packages"))
    for line in sys.stdin.buffer:
        print(json.dumps(model.encode_query(json.loads(line)), allow_nan=False), flush=True)
