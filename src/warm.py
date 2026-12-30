#!/usr/bin/env python3
"""convert one part into the SLDPRT_CACHE (optionally also write a GLB) and print a one-line JSON result.
usage: warm.py part.SLDPRT schema [out.glb|-] [bbox-json|null]   -- run as a subprocess so a hang can be killed
convert() is also what the persistent workers (worker.py) run, so both paths make the same files."""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
def convert(path, schema, out=None, bbox=None, emit=None):
    """emit(dict): progressive detail of a big part while it converts (preview.py); None sends none"""
    t0 = time.time()
    from sldprt2glb import load_part
    pv = None
    if emit and out and out != '-':
        from preview import Previewer
        pv = Previewer(out, emit)
    try:
        bbox = tuple(map(tuple, bbox)) if bbox else None
        try: P, N, I, c, fails = load_part(path, schema, bbox=bbox, progress=pv)
        finally:
            if pv: pv.close()
        r = dict(ok=True, tris=len(I), failed_faces=len(fails))
        if out and out != '-':
            from export import write_glb
            write_glb(out, P, N, I, c, os.path.splitext(os.path.basename(path))[0])
            try:                                                   # its holes, bosses, openings (features.py): never fails the part
                from features import part_features
                f = part_features(path, schema)
                if f:
                    json.dump(f, open(out + '.features.json', 'w')); r['features'] = True
            except Exception as e: r['features_error'] = repr(e)[:120]
    except Exception as e:
        r = dict(ok=False, error=repr(e)[:200])
        if getattr(e, 'cls', None): r['class'] = e.cls     # NoBody: reader_gap / faceless / empty
    r['sec'] = round(time.time() - t0, 1); return r
def main():
    bbox = json.loads(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] != 'null' else None
    print(json.dumps(convert(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None, bbox)))
if __name__ == '__main__': main()
