#!/usr/bin/env python3
"""SLDPRT (SolidWorks 2015+) -> GLB/OBJ without SolidWorks.
container (chunked, raw-deflate) -> Parasolid XT transmit -> B-rep -> tessellation -> glTF/OBJ.
usage: sldprt2glb.py part.SLDPRT --schema sch_13006.s_t -o outdir"""
import argparse, os, re, struct, zlib, sys
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from sldcont import read_streams
from brep import Brep
import tess
from export import build_mesh, write_obj, write_glb
MAGIC=bytes.fromhex('231dd571da8148a2a85898b21b89ef99')
def inflate_section(buf):
    """buf = section starting at its 16-byte magic: [magic][u32 usize][u32 csize][u32 ?][zlib]. A transmit larger than 1 MiB
    continues after the first deflate block as [u32 usz][u32 csz][zlib] records (usz<=4096) ended by usz=csz=0 or by
    something that is not a valid record (next section / MFC framing). Returns the concatenated bytes."""
    d=zlib.decompressobj(); out=d.decompress(buf[24:])
    rest=d.unused_data
    if len(out)==1<<20:      # continuation records only follow a full 1 MiB block
        q=0; parts=[out]
        while q+8<=len(rest):
            usz,csz=struct.unpack_from('<II',rest,q)
            if not usz or not csz or q+8+csz>len(rest): break
            try: o=zlib.decompress(rest[q+8:q+8+csz])
            except Exception: break
            if len(o)!=usz: break
            parts.append(o); q+=8+csz
        out=b''.join(parts)
    return out
def geometry_transmits(streams):
    """yield (stream_name, section_idx, transmit bytes) for geometry streams.
    *-Partition: [u32 len][section]... back to back. */LocalBodies (imported / multi-body parts): MFC-framed, so the same
    sections are found by scanning for the section magic instead."""
    for name,data in streams.items():
        if name.endswith('/LocalBodies'):
            ms=[m.start() for m in re.finditer(re.escape(MAGIC),data)]
            for k,p in enumerate(ms):
                if p+24>len(data): continue
                nxt=ms[k+1] if k+1<len(ms) else len(data)
                try: yield name,k,inflate_section(data[p:nxt])
                except Exception: continue
            continue
        if not name.endswith('-Partition'): continue
        pos=0;k=0
        while pos+4<=len(data):
            ln=struct.unpack_from('<I',data,pos)[0]; sec=data[pos+4:pos+4+ln]
            if sec[:16]!=MAGIC: break
            try: raw=inflate_section(sec)
            except Exception: break
            yield name,k,raw; pos+=4+ln;k+=1
def fallback_transmits(streams):
    """last resort for parts whose Partition/LocalBodies hold no body (e.g. components imported from STEP): the feature history
    in *-ResolvedFeatures stores complete body snapshots. Only used when nothing else yields a body with faces."""
    for name,data in streams.items():
        if 'ResolvedFeatures' not in name: continue
        for k,m in enumerate(re.finditer(re.escape(MAGIC),data)):
            p=m.start()
            if p+24>len(data): continue
            cs=struct.unpack_from('<I',data,p+20)[0]
            try: raw=zlib.decompress(data[p+24:p+24+cs])
            except Exception: continue
            if raw[:2]==b'PS': yield name,k,raw
def is_ole2(path):
    with open(path,'rb') as f: return f.read(4)==b'\xd0\xcf\x11\xe0'
CACHE_VERSION='7'    # bump when tessellation output changes (new surface types, boundary fixes) so stale cached meshes are not reused
SELECT_RULE='partition-plus-components-v3'    # which bodies make the mesh (select_bodies): part of the cache key, so a later change of that rule cannot serve stale meshes. Bump it with the rule.
def _cache_file(path,bbox):
    d=os.environ.get('SLDPRT_CACHE')
    if not d or os.environ.get('SLDPRT_NO_CACHE'): return None    # SLDPRT_NO_CACHE=1 (serve.py --no-cache): neither read nor write the cache
    import hashlib
    from brep import TOL
    h=hashlib.sha1(open(path,'rb').read()+repr(bbox).encode()+repr(TOL).encode()+CACHE_VERSION.encode()+SELECT_RULE.encode()).hexdigest()    # tolerance is part of the key: a coarse and a fine mesh of one part must not collide
    os.makedirs(d,exist_ok=True); return os.path.join(d,h+'.npz')
def load_part(path,schema,log=lambda *a:None,bbox=None,progress=None):
    """SLDPRT -> (P,N,I,color,fails) in part coordinates (meters). Set env SLDPRT_CACHE=dir to cache results on disk."""
    cf=_cache_file(path,bbox)
    if cf and os.path.exists(cf):
        z=np.load(cf,allow_pickle=False)
        return z['P'],z['N'],z['I'],tuple(z['color']),[tuple(x) for x in z['fails'].tolist()]
    r=_load_part(path,schema,log,bbox,progress)
    if cf:
        P,N,I,color,fails=r
        tmp=cf+'.%d.tmp.npz'%os.getpid()
        np.savez(tmp,P=P,N=N,I=I,color=np.array(color),fails=np.array([[str(a) for a in f] for f in fails],dtype=str).reshape(-1,2))
        os.replace(tmp,cf)
    return r
class NoBody(ValueError):
    """No Parasolid body with faces. `cls` says why: 'reader_gap' (a body was present but could not be decoded: a body type or
    version the reader lacks), 'faceless' (bodies decoded, none has a face: wire/sheet/reference geometry) or 'empty' (the file
    carries no Parasolid geometry stream at all)."""
    def __init__(self,cls,detail):
        self.cls=cls; self.detail=detail
        super().__init__('no decodable Parasolid body with faces found [class=%s: %s]'%(cls,detail))
def body_box(br):
    """(lo,hi) of the body's vertex points (a cheap box: arcs can bulge past it), or None."""
    pts=[n['pvec'] for n in br.N.values() if n['name']=='POINT' and n.get('pvec') is not None]
    if not pts: return None
    a=np.array(pts,float).reshape(-1,3); return a.min(0),a.max(0)
def _vol(box): return 0.0 if box is None else float(np.prod(np.maximum(box[1]-box[0],0)))
def decode_bodies(st,schema,log=lambda *a:None):
    """Every decodable body with faces: [dict(name,k,br,nf,box)], plus (seen,faceless,errs). Geometry streams first; the
    feature-history snapshots (fallback_transmits) only when nothing else yields a body."""
    out=[]; seen=0; faceless=0; errs=[]; wo=0
    for srcs in (geometry_transmits,fallback_transmits):
        if srcs is fallback_transmits and out: break
        for name,k,raw in srcs(st):
            if b'TRANSMIT FILE (deltas)' in raw[:80]: continue
            seen+=1
            try: br=Brep(raw,schema)
            except Exception as e: log('skip',name,k,repr(e)); errs.append(repr(e)[:80]); continue
            nf=sum(1 for n in br.N.values() if n['name']=='FACE')
            if not nf:
                faceless+=1
                if all(n['name']=='WORLD' for n in br.N.values()): wo+=1          # a transmit with the WORLD record only: no body, edge or surface in it
                continue
            out.append(dict(name=name,k=k,br=br,nf=nf,box=body_box(br),history=srcs is fallback_transmits))
    decode_bodies.world_only=wo          # of the faceless transmits, how many hold the WORLD record only (read by _load_part for the NoBody detail)
    return out,(seen,faceless,errs)
def _dedupe(bodies):
    """the feature history repeats bodies: identical bounding box (to 10 um) and face count is one body"""
    seen=set(); out=[]
    for b in bodies:
        key=(b['nf'],None if b['box'] is None else tuple(np.round(np.concatenate(b['box'])*1e5).astype(np.int64)))
        if key in seen: continue
        seen.add(key); out.append(b)
    return out
def _nested_share(bodies):
    """fraction of the distinct bodies whose box lies fully inside another's (10 um tolerance on the 10 um-rounded boxes, plus 0.1 mm
    for arcs that bulge past the vertex box). Stacked feature-history snapshots nest almost completely; mounted components rarely do."""
    bs=[b['box'] for b in bodies if b['box'] is not None]
    if len(bs)<2: return 0.0
    lo=np.array([b[0] for b in bs]); hi=np.array([b[1] for b in bs]); tol=1e-4; n=len(bs); inside=0
    for i in range(n):
        m=((lo-tol<=lo[i]).all(1))&((hi+tol>=hi[i]).all(1)); m[i]=False
        if m.any(): inside+=1
    return inside/n
def _touches(b,parts):
    """whether body b's box meets the Partition bodies' box, allowing a margin of 10% of its diagonal (2 mm at least): mounted components sit on / in the board;
    a body that is clear of it by more than that is the part before a Move/Copy Body feature moved it (the same body at its old place), not a component."""
    if b['box'] is None: return True
    pb=[x['box'] for x in parts if x['box'] is not None]
    if not pb: return True
    lo=np.min([x[0] for x in pb],0); hi=np.max([x[1] for x in pb],0); m=max(0.002,0.1*float(np.linalg.norm(hi-lo)))
    return bool(((b['box'][0]<=hi+m)&(b['box'][1]>=lo-m)).all())
NEST_HISTORY=0.5     # a nested share above this means the extra bodies are history snapshots, not mounted components
def select_bodies(bodies):
    """-> (chosen bodies, rule, info). A multi-body part keeps its final bodies in *-Partition: every distinct one is the part.
    When those cover clearly less than the box of all bodies (a board whose mounted components are separate bodies), the distinct
    LocalBodies join them, unless they nest into each other (stacked feature-history snapshots: nested share > NEST_HISTORY), in which
    case the Partition bodies stay the choice and the cover warning names the part. Without a Partition body (imported parts) the
    body with the most faces stays the choice. info = {distinct, nested} (nested: share among the distinct non-Partition bodies, or None)."""
    part=[b for b in bodies if b['name'].endswith('-Partition')]
    info=dict(distinct=len(_dedupe(bodies)),nested=None,displaced=0)
    if part:
        p=_dedupe(part); rest=[b for b in bodies if not b['name'].endswith('-Partition')]
        if rest and cover_warning(p,bodies):
            loc=_dedupe(rest); info['nested']=_nested_share(loc)
            if info['nested']<=NEST_HISTORY:
                near=[b for b in loc if _touches(b,p)]; info['displaced']=len(loc)-len(near)
                if not near: return p,'partition-moved-copy',info          # the only other bodies lie clear of the final one: the part before it was moved, not components
                return _dedupe(p+near),'partition-plus-components',info
            return p,'partition-history',info
        return p,'partition',info
    best=None
    for b in bodies:
        if best is None or b['nf']>best['nf']: best=b
    return [best],('feature-history' if best['history'] else 'single-largest'),info
def cover_warning(chosen,bodies):
    """Text when the chosen output covers clearly less than the box of all bodies in the file (a many-body part reduced to one
    small body must not pass silently); None otherwise."""
    uniq=_dedupe(bodies)
    if len(uniq)<2: return None
    cb=[b['box'] for b in chosen if b['box'] is not None]; ab=[b['box'] for b in uniq if b['box'] is not None]
    if not cb or not ab: return None
    lo=lambda L: np.min([x[0] for x in L],0); hi=lambda L: np.max([x[1] for x in L],0)
    c=hi(cb)-lo(cb); a=hi(ab)-lo(ab)
    if (c>=a*0.95-1e-4).all(): return None
    return 'multi-body part, %d distinct bodies, output uses %d and covers %.0f%% of the all-bodies bounding box volume'%(len(uniq),len(chosen),100*float(np.prod(np.maximum(c,1e-9))/np.prod(np.maximum(a,1e-9))))
def merge_meshes(rs):
    """concatenate build_mesh results (P,N,I,color,fails) of several bodies"""
    if len(rs)==1: return rs[0]
    P=[];N=[];I=[];fails=[];base=0
    for r in rs:
        P.append(r[0]); N.append(r[1]); I.append(r[2]+base); base+=len(r[0]); fails.extend(r[4])
    return np.vstack(P),np.vstack(N),np.vstack(I),rs[0][3],fails
def _load_part(path,schema,log,bbox,progress=None):
    if is_ole2(path): raise ValueError('pre-2015 OLE2 SolidWorks file (unsupported)')
    st=read_streams(path); bodies,(seen,faceless,errs)=decode_bodies(st,schema,log)
    if not bodies:
        if errs: raise NoBody('reader_gap','%d of %d transmits failed to decode, e.g. %s'%(len(errs),seen,errs[0]))
        if seen: raise NoBody('faceless','%d transmits decoded, none with faces (%d WORLD record only)'%(faceless,getattr(decode_bodies,'world_only',0)))
        raise NoBody('empty','no Parasolid geometry in the file')
    chosen,rule,info=select_bodies(bodies); warn=cover_warning(chosen,bodies)
    log('bodies used',len(chosen),'of',info['distinct'],'distinct (',len(bodies),'decoded ), rule',rule+('' if info['nested'] is None else ', containment share %.0f%%'%(100*info['nested'])))
    if progress: progress('bodies',chosen)    # preview.py: the part's edges as points while it meshes (progressive detail)
    rs=[]
    for c in chosen:
        c['br'].bbox=bbox; rs.append(build_mesh(c['br'],tess.tess_face,log=log,progress=progress))
    r=merge_meshes(rs)
    if any(getattr(c['br'],'truncated',False) for c in chosen): r[4].append(('truncated','body cut off at 1 MiB in the file; geometry incomplete'))    # surfaced through the failed-face count
    if warn: r[4].append(('multibody',warn))
    return r
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('sldprt'); ap.add_argument('--schema',required=True); ap.add_argument('-o','--out',default='out')
    a=ap.parse_args(); os.makedirs(a.out,exist_ok=True)
    st=read_streams(a.sldprt); print(len(st),'streams')
    bodies,_=decode_bodies(st,a.schema,lambda *x:print(*x))
    if not bodies: raise SystemExit('no decodable Parasolid body with faces found')
    for b in bodies: print(b['name'],'section',b['k'],'nodes',len(b['br'].N),'faces',b['nf'])
    chosen,rule,info=select_bodies(bodies); warn=cover_warning(chosen,bodies)
    print('using',len(chosen),'bodies of',info['distinct'],'distinct (rule %s%s),'%(rule,'' if info['nested'] is None else ', containment share %.0f%%'%(100*info['nested'])),sum(c['nf'] for c in chosen),'faces')
    if warn: print('WARNING',warn)
    P,Nm,I,color,fails=merge_meshes([build_mesh(c['br'],tess.tess_face,log=lambda *a:print(*a,flush=True)) for c in chosen])
    base=os.path.splitext(os.path.basename(a.sldprt))[0]
    write_glb(os.path.join(a.out,base+'.glb'),P,Nm,I,color,base); write_obj(os.path.join(a.out,base+'.obj'),P,Nm,I,1000.0,base)
    vol=(P[I[:,0]]*np.cross(P[I[:,1]],P[I[:,2]])).sum()/6
    print('verts',len(P),'tris',len(I),'volume mm3 %.3f'%(vol*1e9),'failed faces',fails)
if __name__=='__main__': main()
