import json,os,socket,sys
from pathlib import Path
d=Path(sys.argv[1]); assert os.geteuid()!=0
ns={n:os.readlink('/proc/self/ns/'+n) for n in ('user','mnt','net','pid','ipc','uts')}
assert ns != json.loads(sys.argv[2])
for k,v in json.loads(sys.argv[2]).items(): assert ns[k]!=v,k
assert [line.split(':',1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]==['lo']
assert not any(not line.startswith('Iface') for line in Path('/proc/net/route').read_text().splitlines())
for name in ('models','env','browser',os.environ.get('R3_SOURCE_LABEL','source'),'harness','contracts'): assert os.statvfs(d/name).f_flag & os.ST_RDONLY,name
assert not Path('/home/agent').exists()
print(json.dumps({'uid':os.geteuid(),'namespaces':ns,'network':'loopback only, no routes','readonly':['models','env','browser',os.environ.get('R3_SOURCE_LABEL','source'),'harness','contracts']}))
