#!/usr/bin/env python3
"""convert one part into the SLDPRT_CACHE (optionally also write a GLB) and print a one-line JSON result.
usage: warm.py part.SLDPRT schema [out.glb|-] [bbox-json|null]   -- run as a subprocess so a hang can be killed"""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
def main():
    path, schema = sys.argv[1], sys.argv[2]; t0 = time.time()
    from sldprt2glb import load_part
    try:
        bbox = tuple(map(tuple, json.loads(sys.argv[4]))) if len(sys.argv) > 4 and sys.argv[4] != 'null' else None
        P, N, I, c, fails = load_part(path, schema, bbox=bbox)
        r = dict(ok=True, tris=len(I), failed_faces=len(fails))
        if len(sys.argv) > 3 and sys.argv[3] != '-':
            from export import write_glb
            write_glb(sys.argv[3], P, N, I, c, os.path.splitext(os.path.basename(path))[0])
            try:                                                   # its holes, bosses, openings (features.py): never fails the part
                from features import part_features
                f = part_features(path, schema)
                if f:
                    json.dump(f, open(sys.argv[3] + '.features.json', 'w')); r['features'] = True
            except Exception as e: r['features_error'] = repr(e)[:120]
    except Exception as e:
        r = dict(ok=False, error=repr(e)[:200])
        if getattr(e, 'cls', None): r['class'] = e.cls     # NoBody: reader_gap / faceless / empty
    r['sec'] = round(time.time() - t0, 1); print(json.dumps(r))
if __name__ == '__main__': main()
