from __future__ import annotations
import itertools, json, random, statistics, subprocess, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/delivery-planner-fixed"
SOURCE = ROOT / "examples/delivery_planner/main.th"
THEA = ROOT / "build/thea"
OUT.mkdir(parents=True, exist_ok=True)
def run(command,timeout=90,**kwargs):
 start=time.perf_counter();r=subprocess.run(list(map(str,command)),text=True,capture_output=True,timeout=timeout,**kwargs);elapsed=time.perf_counter()-start
 record={'command':list(map(str,command)),'status':r.returncode,'seconds':elapsed,'stdout':r.stdout,'stderr':r.stderr}
 with (OUT/'commands.jsonl').open('a') as f:f.write(json.dumps(record,ensure_ascii=False)+'\n')
 return r,elapsed
def ok(command,**kwargs):
 r,t=run(command,**kwargs)
 assert r.returncode==0,(command,r.returncode,r.stdout,r.stderr)
 assert not r.stderr,(command,r.stderr)
 return r,t

def distance(a,b):return abs(a[1]-b[1])+abs(a[2]-b[2])
DEPOT=('depot',0,0,0,0)
def length(stops):return sum(distance(a,b) for a,b in zip([DEPOT]+stops,stops+[DEPOT]))
def optimize(stops):
 while True:
  baseline=length(stops);best=stops;best_length=baseline
  for i in range(len(stops)-1):
   for j in range(i+1,len(stops)):
    candidate=stops[:i]+list(reversed(stops[i:j+1]))+stops[j+1:]
    cost=length(candidate)
    if cost<best_length:best,best_length=candidate,cost
  if best_length==baseline:return stops
  stops=best

def plan(data,capacity):
 remaining=list(data);trips=[]
 while remaining:
  stops=[];units=0;position=DEPOT
  while True:
   eligible=[i for i,s in enumerate(remaining) if s[3]<=capacity-units]
   if not eligible:break
   index=min(eligible,key=lambda i:(-remaining[i][4],distance(position,remaining[i]),i))
   stop=remaining.pop(index);stops.append(stop);units+=stop[3];position=stop
  assert stops
  optimized=optimize(stops)
  trips.append((optimized,units,length(stops),length(optimized)))
 return trips

def decimal(blocks):return f'{blocks//10}.{blocks%10}'
def report(data,capacity,trips):
 before=sum(t[2] for t in trips);after=sum(t[3] for t in trips);cost=after*25+len(trips)*500
 text=f'Delivery plan\nDeliveries: {len(data)}\nUnits: {sum(s[3] for s in data)}\nTrips: {len(trips)}\nBefore: {decimal(before)} km\nAfter: {decimal(after)} km\nSaved: {decimal(before-after)} km\nCost: ${cost//100}.{cost%100:02d}\n\n'
 for i,(stops,units,old,new) in enumerate(trips,1):
  text+=f'Trip {i} | load {units}/{capacity} | {decimal(new)} km | saved {decimal(old-new)} km\n'
  text+='depot -> '+' -> '.join(s[0] for s in stops)+' -> depot\n'
 return text

def write_data(name,data,newline='\n',final=True):
 path=OUT/(name+'.txt');path.write_bytes((newline.join('|'.join(map(str,s)) for s in data)+(newline if final else '')).encode());return path

build = {}
routes = {}
for label, mode in (("native", "speed"), ("unoptimized", "none")):
    path = OUT / ("delivery-planner" if label == "native" else "delivery-planner-" + label)
    _, build[label] = ok([THEA, "compile", SOURCE, path, "--optimize", mode])
    routes[label] = [path]

sample=[]
for line in (ROOT/'examples/delivery_planner/orders.txt').read_text().splitlines():
 if line.startswith('#'):continue
 parts=[p.strip() for p in line.split('|')];sample.append((parts[0],*map(int,parts[1:])))
small={'sample':sample,'empty':[],'depot':[('Home',0,0,1,0)],'ties':[(f'Q{i}',0,0,2,9) for i in range(8)],'negative':[('South',-10000,-10000,12,0),('North',10000,10000,12,9)]}
rng=random.Random(90724)
small['random128']=[(f'Order-{i}',rng.randrange(-20,21),rng.randrange(-20,21),rng.randrange(1,7),rng.randrange(10)) for i in range(128)]
small['unit-capacity']=[(f'U-{i}',i-3,3-i,1,i%3) for i in range(8)]
small['max-capacity']=[(f'M-{i}',i-4,(i*7)%11,7,i%4) for i in range(8)]
results=[]
for name,data in small.items():
 capacity=1 if name=='unit-capacity' else 100 if name=='max-capacity' else 12;expected=report(data,capacity,plan(data,capacity));path=write_data(name,data,newline='\r\n' if name=='negative' else '\n',final=name!='ties')
 for backend,command in routes.items():
  target=OUT/(name+'-'+backend+'.report.txt')
  r,t=ok(command+[path,target,capacity])
  actual=target.read_text();assert actual==expected,(name,backend,actual,expected)
  assert r.stdout==expected+'\n'+f'Saved {len(expected.encode())} bytes to {target}\n',(name,backend,r.stdout)
  results.append({'case':name,'backend':backend,'seconds':t,'deliveries':len(data)})
 print('PASS parity/oracle',name,len(data),flush=True)

bad_inputs={
 'bad-digits':'Bad|2x|0|1|1\n',
 'many-errors':'Bad|2x|0|1|1\nBig|0|0|13|1\nMissing|1\nSame|0|0|1|1\nSame|0|0|1|1\n',
 'huge-number':'Big|999999999999999999999999999999999999|0|1|1\n',
 'empty-id':'|0|0|1|1\n',
 'priority':'X|0|0|1|10\n',
 'empty-field':'X||0|1|1\n',
}
for name,text in bad_inputs.items():
 path=OUT/(name+'.txt');path.write_text(text)
 for backend,command in routes.items():
  target=OUT/(name+'-'+backend+'.report.txt');target.write_text('KEEP ME')
  r,t=run(command+[path,target,12]);assert r.returncode==1,(name,backend,r)
  assert 'line 1:' in r.stdout,(name,backend,r.stdout)
  if name=='many-errors':assert all(f'line {i}:' in r.stdout for i in (1,2,3,5)),r.stdout
  assert target.read_text()=='KEEP ME'
 print('PASS input rejection',name,flush=True)
for arg in ('0','101','abc','-1'):
 r,t=run(routes['native']+[OUT/'sample.txt',OUT/'unused.txt',arg]);assert r.returncode==1 and 'capacity:' in r.stderr
# Real-world file errors, preserved verbatim for the experience report.
for name,argv in [('missing-file',[OUT/'not-here.txt',OUT/'unused.txt',12]),('output-directory',[OUT/'sample.txt',OUT,12]),('no-args',[])]:
 r,t=run(routes['native']+argv);assert r.returncode==1
 print('FILE/CLI',name,r.stderr.strip(),flush=True)

sample_trips=plan(sample,12)
exact=[]
for stops,units,before,after in sample_trips:
 optimum=min(length(list(order)) for order in itertools.permutations(stops))
 exact.append({'ids':[s[0] for s in stops],'before':before,'after':after,'optimal_for_this_group':optimum})
print('SAMPLE EXACT',exact,flush=True)
performance=[]
for count in (24,128,512,2048):
 data=[(f'S-{i}',rng.randrange(-50,51),rng.randrange(-50,51),rng.randrange(1,7),rng.randrange(10)) for i in range(count)]
 path=write_data('scale'+str(count),data);target=OUT/f'scale{count}.report.txt'
 expected=report(data,12,plan(data,12));times=[]
 for _ in range(3):
  _,t=ok(routes['native']+[path,target,12]);assert target.read_text()==expected;times.append(t)
 row={'deliveries':count,'seconds':times,'median_seconds':statistics.median(times),'input_bytes':path.stat().st_size}
 performance.append(row);print('SCALE',row,flush=True)
summary={'build_seconds':build,'parity':results,'sample_exact':exact,'performance':performance}
(OUT/'results.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False)+'\n')
print('ALL CHECKS PASSED',flush=True)
