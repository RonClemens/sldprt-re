#!/usr/bin/env python3
"""A persistent conversion worker (see convpool.py): imports the converter once, then converts one part per request.
Reads one JSON request per line on stdin: {"path", "schema", "out", "bbox"}; writes one JSON result per line on stdout
(the same result warm.py prints). Anything the converter itself prints goes to stderr, so stdout carries only results.
A part that hangs is handled by the pool: it kills this process and starts a fresh one."""
import json, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
def main():
    proto = sys.stdout; sys.stdout = sys.stderr           # stray prints must not corrupt the protocol
    import numpy                                          # noqa: F401  (the slow imports, once per worker instead of once per part)
    import sldprt2glb, export, features                   # noqa: F401
    from warm import convert
    proto.write(json.dumps(dict(ready=True, pid=os.getpid())) + '\n'); proto.flush()
    lock = threading.Lock()
    def send(obj):
        with lock: proto.write(json.dumps(obj) + '\n'); proto.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try:
            q = json.loads(line)
            r = convert(q['path'], q['schema'], q.get('out'), q.get('bbox'), emit=(lambda d: send(dict(preview=d))) if q.get('preview') else None)
        except Exception as e: r = dict(ok=False, error='worker: ' + repr(e)[:180])
        send(r)
if __name__ == '__main__': main()
