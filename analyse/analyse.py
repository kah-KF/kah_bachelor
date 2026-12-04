"""Analyse av sanntidsøkter (spor 2).

Regner ut RTF, inferenstid, latens, ventetid før inferens, tomme biter,
lydnivå, målinger fra enheten, treff på nøkkelord og WER mot manuset
(lest tre ganger). Hallusinerte fraser i hallusinasjoner.txt telles for seg.

Bruk:  python3 analyse.py <mappe med sanntid_biter.jsonl og sanntid_maalinger.jsonl>
"""
import json,re,statistics as st,datetime as dt,sys,os
D=sys.argv[1]
HER=os.path.dirname(os.path.abspath(__file__))
def les(*navn):
    for n in navn:
        p=os.path.join(D,n)
        if os.path.exists(p): return [json.loads(l) for l in open(p) if l.strip()]
    return []
B=les('sanntid_biter.jsonl','biter.jsonl')
M=les('sanntid_maalinger.jsonl','maal.jsonl')
REF=open(os.path.join(HER,'..','fasit','manus.txt'),encoding='utf-8').read()
NUM={'null':'0','to':'2','tre':'3','fire':'4','fem':'5','seks':'6','sju':'7','syv':'7','åtte':'8','ni':'9','femten':'15','seksten':'16'}
def norm(t):
    t=t.lower()
    t=re.sub(r'(?<=\d)\s*[.,/]+\s*(?=\d)','',t)
    t=t.replace('-',' ')
    t=re.sub(r'[^\w\s]',' ',t)
    tok=[NUM.get(w,w) for w in t.split()]
    out=[];prev1=False
    for w in tok:
        one=len(w)==1 and w.isdigit()
        if one and prev1: out[-1]+=w
        else: out.append(w)
        prev1=one or (w.isdigit() and len(w)<=2 and prev1)  # keep merging run
        if not w.isdigit(): prev1=False
        elif one: prev1=True
    return out
ref1=norm(REF);N=len(ref1);ref=ref1*3
def align(r,h):
    n,m=len(r),len(h);d=[[0]*(m+1) for _ in range(n+1)]
    for i in range(n+1):d[i][0]=i
    for j in range(m+1):d[0][j]=j
    for i in range(1,n+1):
        ri=r[i-1];di=d[i];dp=d[i-1]
        for j in range(1,m+1):
            di[j]=min(dp[j]+1,di[j-1]+1,dp[j-1]+(ri!=h[j-1]))
    i,j=n,m;ops=[]
    while i>0 or j>0:
        if i>0 and j>0 and d[i][j]==d[i-1][j-1]+(r[i-1]!=h[j-1]):ops.append(('ok' if r[i-1]==h[j-1] else 'S',i-1,j-1));i-=1;j-=1
        elif i>0 and d[i][j]==d[i-1][j]+1:ops.append(('D',i-1,None));i-=1
        else:ops.append(('I',i,j-1));j-=1
    return ops[::-1]
HALL=[l.split() for l in open(os.path.join(HER,'hallusinasjoner.txt')).read().split('\n') if l.strip()] if len(sys.argv)<3 else []
def pct(v,p):v=sorted(v);return v[min(len(v)-1,int(round(p/100*(len(v)-1))))]
runs=sorted(set(b['run_id'] for b in B))
T=lambda s:dt.datetime.fromisoformat(s).timestamp()
for rid in runs:
    v=sorted([b for b in B if b['run_id']==rid],key=lambda b:b['bit_nr'])
    mod=v[0]['modell'];a=[b for b in v if not b['stille'] and not b['feil']]
    inf=[b['inferens_ms'] for b in a];lat=[b['forsinkelse_ms'] for b in a]
    vent=[(T(b['t_inferens_start'])-T(b['t_audio_end']))*1000 for b in a]
    rtf=[x/b['lydlengde_ms'] for x,b in zip(inf,a)]
    tom=sum(1 for b in a if not (b['tekst'] or '').strip())
    lv=[b['niva_db'] for b in a];sl=[b['niva_db'] for b in v if b['stille'] and b['niva_db']>-100]
    print(f"\n=== {rid} {mod} bits {len(v)} aktive {len(a)} stille {len(v)-len(a)} feil {sum(b['feil'] for b in v)} lengde {len(v)*5/60:.1f} min")
    print(f"inf snitt {st.mean(inf):.0f} med {st.median(inf):.0f} p95 {pct(inf,95)} maks {max(inf)} | RTF {st.mean(rtf):.3f} p95 {pct(rtf,95):.3f} maks {max(rtf):.3f}")
    print(f"lat snitt {st.mean(lat):.0f} p95 {pct(lat,95)} maks {max(lat)} | vent snitt {st.mean(vent):.0f} | tomme {tom}/{len(a)} ({100*tom/len(a):.0f}%)")
    th=len(a)//3;print("inf tredjedel",[round(st.mean(inf[i*th:(i+1)*th])) for i in range(3)],"lat",[round(st.mean(lat[i*th:(i+1)*th])) for i in range(3)])
    print(f"nivå tale median {st.median(lv):.1f} p90 {pct(lv,90):.1f} maks {max(lv):.1f} | stille median {st.median(sl) if sl else None}; bits -50..-45: {sum(1 for b in v if -50<=b['niva_db']<-45)}")
    t0,t1=T(v[0]['t_audio_end'])-5,T(v[-1]['t_inferens_slutt'])
    mm=[m for m in M if m['run_id']==rid and t0<=m['t']<=t1]
    if mm:
        e=[m['effekt_w'] for m in mm if m['effekt_w'] is not None];tc=[m['temp_c'] for m in mm if m['temp_c']];r=[m['ram_mb'] for m in mm if m['ram_mb']];c=[m['cpu_pst'] for m in mm if m['cpu_pst'] is not None]
        print(f"Pi måling n={len(mm)} effekt snitt {st.mean(e):.2f} maks {max(e):.2f} | temp {tc[0]}->{max(tc)} | RAM {min(r)}-{max(r)} | CPU% snitt {st.mean(c):.1f} maks {max(c)} | throttled {set(m['throttled'] for m in mm)} | klokke {set(m['klokke_mhz'] for m in mm)}")
    txt=' '.join((b['tekst'] or '').strip() for b in v if (b['tekst'] or '').strip())
    print("mayday",len(re.findall(r'mayday',txt.lower())),"| ålesund",len(re.findall(r'ålesund',txt.lower())),"| havørn",len(re.findall(r'havørn',txt.lower())),"| kanal 16",len(re.findall(r'kanal 16',txt.lower())),"| avlyst",txt.lower().count('avlyst'), "| 270",len(re.findall(r'270',' '.join(norm(txt)))))
    h=norm(txt);ops=align(ref,h)
    S=sum(o[0]=='S' for o in ops);Dd=sum(o[0]=='D' for o in ops);I=sum(o[0]=='I' for o in ops)
    # insertion runs
    rr=[];cur=[]
    for o in ops+[('x',0,0)]:
        if o[0]=='I':cur.append(h[o[2]])
        else:
            if cur:rr.append(cur);cur=[]
    hal=0
    for r_ in rr:
        s=' '.join(r_)
        for hp in HALL:
            if ' '.join(hp) in s: hal+=len(hp)
    print(f"WER S{S} D{Dd} I{I} = {100*(S+Dd+I)/len(ref):.1f}% | hall ord {hal} -> {100*(S+Dd+I-hal)/len(ref):.1f}%")
    rd=[0,0,0]
    for o in ops:
        if o[0]!='ok':
            k=min(2,(o[1] if o[1] is not None else 0)//N) if o[0]!='I' else min(2,o[1]//N if o[1]<len(ref) else 2)
            rd[k]+=1
    print("WER per runde",[round(100*x/N,1) for x in rd])
    print("innsettinger >=3:",[' '.join(r_) for r_ in rr if len(r_)>=3])
    dl=[];cur=0
    for o in ops:
        if o[0]=='D':cur+=1
        else:
            if cur>=8:dl.append(cur)
            cur=0
    print("lange manglende rekker >=8:",dl)
print("N per runde",N)
