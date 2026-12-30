#!/usr/bin/env python3
"""Counts-only report of how one part's instances are placed by an assembly's component tree, to compare with what SolidWorks shows.

usage: chain_report.py ASSEMBLY.SLDASM PART_STEM [--mm]   (PART_STEM = the part file's name without .SLDPRT, e.g. the part number)

For every instance of that part (no names are printed): its ordinal and swReferenceNumber (the <n>), how deep it sits, the translation each level adds
(the component's own transform T at that level, in model units, mm with --mm), the composed world translation, the determinant (negative = mirrored,
scale far from 1 = a scaled component), whether it or an ancestor is suppressed or hidden, its configuration name count, and how far its composed
translation is from the median of the other instances of the same part under the SAME parent assembly instance. Also: where in the tree the part is
(top level or inside how many sub-assemblies) and the distinct sub-assembly models that hold it.

The composition is exactly the one the viewer's import uses (sldasm2glb.flatten_instances: M = T_child @ W_parent, row vectors); this prints the
levels it is made of, so a wrong level shows up as one translation that does not belong."""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from sldcont import read_streams
from sldasm2glb import parse_tree, find_root


def report(sldasm, stem, mm=False):
    st = read_streams(sldasm)
    if 'swXmlContents/COMPINSTANCETREE' not in st: raise SystemExit('no COMPINSTANCETREE stream (an older OLE2 SolidWorks file?)')
    _, models, _ = parse_tree(st['swXmlContents/COMPINSTANCETREE'])
    root = find_root(models, os.path.basename(sldasm))
    unit = 1000.0 if mm else 1.0
    found = []          # one per instance of the part
    def rec(mid, W, chain, parent_ord, flags):
        for r in models[mid]['refs']:
            ch = models[r['model']]; M = r['T'] @ W
            fl = dict(suppressed=flags['suppressed'] or r['suppressed'], hidden=flags['hidden'] or r['hidden'])
            step = dict(num=r['num'], t=[round(float(x) * unit, 4) for x in r['T'][3, :3]], det=round(float(np.linalg.det(r['T'][:3, :3])), 5))
            if ch['file'] and ch['file'].upper().endswith('.SLDPRT'):
                if ch['file'].rsplit('.', 1)[0].lower() == stem.lower():
                    found.append(dict(chain=chain + [step], parent=parent_ord, M=M, flags=fl, cfg=r['cfg'], parent_model=models[mid]['id']))
            else:
                rec(r['model'], M, chain + [step], (parent_ord, r['model'], r['num']), fl)
    rec(root['id'], np.eye(4), [], None, dict(suppressed=False, hidden=False))
    # ordinals for the parent assembly instances, in order of first appearance
    ords = {}
    for f in found: ords.setdefault(f['parent'], len(ords))
    out = []
    for i, f in enumerate(found):
        M = f['M']; t = [float(x) * unit for x in M[3, :3]]
        out.append(dict(i=i, num=f['chain'][-1]['num'], depth=len(f['chain']), parent=ords[f['parent']], levels=[dict(num=s['num'], t=s['t'], det=s['det']) for s in f['chain']],
                        world=[round(x, 4) for x in t], det=round(float(np.linalg.det(M[:3, :3])), 5), suppressed=f['flags']['suppressed'], hidden=f['flags']['hidden'], cfg_set=bool(f['cfg'])))
    for o, f in zip(out, found):
        sib = [np.array(p['world']) for p, g in zip(out, found) if g['parent'] == f['parent'] and p is not o]
        o['offsetFromSameParentSiblings'] = round(float(np.linalg.norm(np.array(o['world']) - np.median(np.array(sib), axis=0))), 4) if sib else None
    return dict(unit='mm' if mm else 'model units', instances=len(out), topLevel=sum(1 for o in out if o['depth'] == 1), parents=len(ords),
                distinctHoldingModels=len({f['parent_model'] for f in found}), mirrored=sum(1 for o in out if o['det'] < 0), scaled=sum(1 for o in out if abs(abs(o['det']) - 1) > 0.01),
                suppressed=sum(1 for o in out if o['suppressed']), hidden=sum(1 for o in out if o['hidden']), list=out)


if __name__ == '__main__':
    a = [x for x in sys.argv[1:] if not x.startswith('--')]
    if len(a) != 2: sys.exit(__doc__)
    print(json.dumps(report(a[0], a[1], '--mm' in sys.argv), indent=1))
