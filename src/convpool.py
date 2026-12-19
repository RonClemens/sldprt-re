"""Persistent conversion workers for serve.py (docs/perf-helper.md).

Before: one new Python process per part (warm.py), paying the interpreter start and the numpy/scipy/converter imports
every time. Now: --jobs long-lived worker.py processes, started with the helper and reused across parts and jobs.
What stays the same: each part runs in a separate process, so a part that hangs or crashes is killed (timeout) without
taking the helper down; the killed worker is replaced by a fresh one. A worker is also replaced after `recycle` parts,
so memory a converter holds on to cannot grow without bound over a 2,000-part import."""
import collections, json, os, queue, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))


class Worker:
    def __init__(w, env):
        w.proc = subprocess.Popen([sys.executable, '-E', os.path.join(HERE, 'worker.py')], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
        w.lines = queue.Queue(); w.err = collections.deque(maxlen=40); w.used = 0; w.ready = False
        threading.Thread(target=w._read, daemon=True).start(); threading.Thread(target=w._drain, daemon=True).start()

    def _read(w):
        for line in w.proc.stdout: w.lines.put(line)
        w.lines.put(None)                                   # EOF: the process ended (crash, kill, recycle)

    def _drain(w):
        for line in w.proc.stderr: w.err.append(line)

    def wait_ready(w, timeout):
        if w.ready: return True
        try: line = w.lines.get(timeout=timeout)
        except queue.Empty: return False
        w.ready = bool(line) and json.loads(line).get('ready', False); return w.ready

    def alive(w): return w.proc.poll() is None

    def kill(w):
        try: w.proc.kill()
        except Exception: pass
        try: w.proc.wait(timeout=5)
        except Exception: pass

    def tail(w): return ''.join(w.err)[-120:]


class ConvPool:
    def __init__(s, size, env, recycle=100, start=True):
        s.size = max(1, size); s.env = env; s.recycle = recycle; s.idle = queue.Queue(); s.spawned = 0; s.lock = threading.Lock(); s.all = set()
        for _ in range(s.size): s.idle.put(None)              # a slot; a None slot starts its worker when first used
        if start: threading.Thread(target=s.prestart, daemon=True).start()

    def prestart(s):
        """start every worker now, so the first import does not pay for the imports either"""
        got = []
        for _ in range(s.size):
            w = s.idle.get(); got.append(w if w is not None else s._new())
        for w in got: s.idle.put(w)

    def _new(s):
        w = Worker(s.env)
        with s.lock: s.spawned += 1; s.all.add(w)
        return w

    def _drop(s, w):
        w.kill()
        with s.lock: s.all.discard(w)

    def run(s, path, schema, out, bbox, timeout, on_proc=None, off_proc=None, on_preview=None):
        """convert one part in a worker; returns warm.py's result dict ({'ok': False, 'error': 'timeout'} after `timeout` s).
        on_preview(stage dict) gets the part's progressive detail as it comes (preview.py); without it the worker sends none."""
        w = s.idle.get(); proc = None
        try:
            if w is None or not w.alive(): w = s._new()
            proc = w.proc
            if on_proc: on_proc(proc)
            t0 = time.time()
            if not w.wait_ready(timeout): s._drop(w); w = None; return dict(ok=False, error='timeout')
            try: w.proc.stdin.write(json.dumps(dict(path=path, schema=schema, out=out, bbox=bbox, preview=bool(on_preview))) + '\n'); w.proc.stdin.flush()
            except (BrokenPipeError, OSError): err = w.tail(); s._drop(w); w = None; return dict(ok=False, error='crashed: ' + err)
            while True:
                try: line = w.lines.get(timeout=max(0.1, timeout - (time.time() - t0)))
                except queue.Empty: s._drop(w); w = None; return dict(ok=False, error='timeout')
                if line is None: err = w.tail(); s._drop(w); w = None; return dict(ok=False, error='crashed: ' + err)
                if not line.startswith('{"preview"'): break
                try: on_preview and on_preview(json.loads(line)['preview'])
                except Exception: pass
            w.used += 1
            if w.used >= s.recycle: s._drop(w); w = None    # replaced on next use
            try: return json.loads(line)
            except ValueError: return dict(ok=False, error='crashed: bad worker output')
        finally:
            if off_proc and proc is not None: off_proc(proc)
            s.idle.put(w if (w is not None and w.alive()) else None)

    def close(s):
        with s.lock: ws = list(s.all)
        for w in ws: w.kill()
