"""Versioned declarative records/aggregate capability. Model data, never model code.
Native receiver owns acceptance. Scope: quantity times decimal unit value, optional
percent reduction, persistent append-only records. Not a general application compiler.
"""
import contextlib, hashlib, html, json, re, sqlite3
from pathlib import Path
from core.model_adapter import ModelError
from core.local_model_succession import require_live

VERSION='verified-records-v1'
KEY='verified_records'
SYSTEM=('Return one JSON object, no code or prose. Use exactly the requested plan keys. '
        'Select the labels and features that implement the user request. Obey the trusted contract. '
        'For a revision, preserve all unrequested fields. If a counterexample is provided, correct it. '
        'All labels, title and instructions are strings; scale is an integer 0..9; count and discount are booleans. /no_think')
FIELDS={'title','description_label','quantity_label','value_label','total_label','scale','count','discount','instructions'}
TEXT=FIELDS-{'scale','count','discount'}

def canonical(v): return json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False)
def digest(v): return hashlib.sha256(canonical(v).encode()).hexdigest()
def strict(raw):
    def pairs(items):
        d={}
        for k,v in items:
            if k in d: raise ValueError('duplicate_key:'+k)
            d[k]=v
        return d
    def bad(x): raise ValueError('nonfinite')
    if not isinstance(raw,str) or len(raw)>16000: raise ValueError('json_size')
    return json.loads(raw,object_pairs_hook=pairs,parse_constant=bad)

def validate(p):
    if type(p) is not dict or set(p)!=FIELDS: raise ValueError('plan_keys')
    for k in TEXT:
        v=p[k]
        if type(v) is not str or len(v)>(500 if k=='instructions' else 80) or (k!='instructions' and not v.strip()) or any(ord(c)<32 for c in v): raise ValueError('invalid_text:'+k)
    if type(p['scale']) is not int or not 0<=p['scale']<=9: raise ValueError('scale')
    for k in ('count','discount'):
        if type(p[k]) is not bool: raise ValueError('invalid_bool:'+k)
    return p

def contract_check(p,contract,base=None):
    validate(p)
    if type(contract) is not dict or set(contract)!={'require','allow_change'}: raise ValueError('contract_keys')
    req,allow=contract['require'],contract['allow_change']
    if type(req) is not dict or not set(req)<=FIELDS or type(allow) is not list or not all(type(k) is str and k in FIELDS for k in allow) or len(set(allow))!=len(allow): raise ValueError('contract_shape')
    for k,v in req.items():
        if type(p[k]) is not type(v) or p[k]!=v: raise ValueError('obligation:'+k+':expected='+canonical(v))
    if base is None:
        if allow or not {'scale','count','discount'}<=set(req): raise ValueError('initial_contract_requires_scale_count_discount')
    else:
        validate(base)
        if not allow or 'scale' in allow or 'title' in allow: raise ValueError('invalid_revision_scope')
        changed={k for k in FIELDS if p[k]!=base[k]}
        if not changed: raise ValueError('no_substantive_edit')
        if not changed<=set(allow): raise ValueError('unrequested_changes:'+','.join(sorted(changed-set(allow))))
    return p

# The trusted renderer is part of the capability identity, not a helper the model can bypass.
KERNEL=Path(__file__).with_name('verified_decimal.js').read_text(encoding='utf8')
RUNTIME=r'''
const el=id=>document.getElementById(id);
let records=[], reduction='0';
const scale=PLAN.scale;
function checkRow(r){
 if(!r || typeof r.description!=='string'||r.description.length>500||typeof r.quantity!=='string'||typeof r.price!=='string')throw Error('row');
 if(!/^(0|[1-9][0-9]{0,35})$/.test(r.quantity))throw Error('quantity');
 VerifiedDecimal.fixed(r.price,scale);return r;
}
function percent(s){const n=VerifiedDecimal.fixed(s,2);if(n<0n||n>10000n)throw Error('discount');return n;}
function result(rs,d){return VerifiedDecimal.run({scale:scale,terms:rs.map(r=>[r.quantity,r.price]),factor:[(10000n-percent(d)).toString(),'10000']}).value;}
function load(){try{const raw=localStorage.getItem(STORE);if(raw){const x=JSON.parse(raw);if(!Array.isArray(x.records)||x.records.length>256)throw Error('rows');const rs=x.records.map(checkRow);const d=typeof x.reduction==='string'?x.reduction:'0';result(rs,d);records=rs;reduction=d;}}catch(e){el('notice').textContent='Stored data unavailable or invalid; retaining current session.';}}
function save(){try{localStorage.setItem(STORE,JSON.stringify({records:records,reduction:reduction}));}catch(e){el('notice').textContent='Storage unavailable; changes remain in this session.';}}
function draw(){const list=el('records');list.innerHTML='';records.forEach((r,i)=>{const item=document.createElement('div');item.textContent=r.description+' — '+r.quantity+' × '+r.price+' ';list.appendChild(item);});el('total').textContent=result(records,PLAN.discount?reduction:'0');if(PLAN.count)el('line-count').textContent=String(records.length);}
function add(){try{const row=checkRow({description:el('description').value,quantity:el('quantity').value||'1',price:el('price').value||'0'});if(!row.description.trim()||records.length>=256)throw Error('record limit');const rs=records.concat([row]);result(rs,PLAN.discount?reduction:'0');records=rs;save();draw();el('description').value='';}catch(e){el('notice').textContent='Invalid input or arithmetic bound exceeded.';}}
el('add').onclick=add;
load();if(PLAN.discount){const d=el('discount');d.value=reduction;d.onchange=()=>{try{result(records,d.value);reduction=d.value;save();draw();}catch(e){d.value=reduction;el('notice').textContent='Enter a discount between 0 and 100.';}};}draw();
'''

def render(p,storage):
    validate(p)
    if type(storage) is not str or not re.fullmatch(r'genie-verified-[0-9a-f]{64}',storage): raise ValueError('storage_identity')
    esc=html.escape
    def lab(key,id,typ='text',extra=''):
        return f'<label for="{id}">{esc(p[key])}</label><input id="{id}" type="{typ}" {extra}>'
    # Text never becomes HTML/JS syntax. JSON escape '<' to prevent script termination.
    data=canonical(p).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    count='<p>Record count: <span id="line-count">0</span></p>' if p['count'] else ''
    discount='<label for="discount">Discount percent</label><input id="discount" type="number" min="0" max="100" step="0.01" value="0">' if p['discount'] else ''
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(p["title"])}</title><style>body{{font:16px sans-serif;max-width:620px;margin:16px auto;padding:0 16px;overflow-wrap:anywhere}}label,input,button{{display:block;margin:6px 0}}input{{box-sizing:border-box;width:100%;padding:9px}}button{{padding:8px}}#records div{{padding:8px 0;border-bottom:1px solid #bbb}}</style></head><body>'
            f'<h1>{esc(p["title"])}</h1><p>{esc(p["instructions"])}</p><p>Enter a record and calculate the total.</p>'
            +lab('description_label','description')+lab('quantity_label','quantity','number','min="0" step="1" value="1"')+lab('value_label','price','number','step="any" value="0"')
            +'<button id="add" type="button">Add record</button><div id="notice" role="status"></div><div id="records"></div>'+count+discount
            +f'<p>{esc(p["total_label"])}: <strong id="total">0</strong></p><script>const PLAN={data};const STORE={canonical(storage)};\n'+KERNEL+'\n'+RUNTIME+'</script></body></html>')

def renderer_id():
    # Include source of renderer + kernel. Exact version is required after restore.
    return hashlib.sha256(Path(__file__).read_bytes()+KERNEL.encode()).hexdigest()

def manifest(p,storage,contract,base,task,context):
    return {'version':VERSION,'renderer_sha256':renderer_id(),'plan':p,'storage':storage,'contract':contract,'base_plan':base,'task':task,'context':context}

def verify_manifest(m,artifact):
    if type(m) is not dict or set(m)!={'version','renderer_sha256','plan','storage','contract','base_plan','task','context'} or m['version']!=VERSION or m['renderer_sha256']!=renderer_id(): raise ValueError('capability_identity')
    contract_check(m['plan'],m['contract'],m['base_plan'])
    c=m['context']
    if type(c) is not dict or c.get('task')!=digest(m['task']) or c.get('contract')!=digest(m['contract']) or c.get('renderer')!=m['renderer_sha256'] or c.get('base_plan')!=digest(m['base_plan']): raise ValueError('context_binding')
    if render(m['plan'],m['storage'])!=artifact: raise ValueError('renderer_output_mismatch')

def transition(prior,new):
    if KEY not in prior:return
    if KEY not in new:raise PermissionError('verified_capability_downgrade')
    a,b=prior[KEY],new[KEY]
    if a==b:return
    if b['base_plan']!=a['plan'] or b['storage']!=a['storage']:raise PermissionError('verified_capability_base_mismatch')

class Controller:
    def __init__(self,engine,adapter):self.e,self.a=engine,adapter
    def guard(self,epoch,worker,base,pid):
        self.a.call_guard(); b=require_live(self.e,self.a.model)
        if self.e.guard.read_stop_state()['epoch']!=epoch or b['worker_pub']!=worker:raise PermissionError('verified_context_expired')
        if pid and self.e.get_project_bundle(pid)['accepted']['state_sha256']!=base:raise PermissionError('verified_base_changed')
    def run(self,task,contract,pid=None):
        from core.genie_worker import GenieWorker
        from core.local_model_succession import binding
        # Deep copy exact inputs before inference; caller contract is not generated by model.
        task,contract=str(task),strict(canonical(contract)); b=binding(self.e); epoch=self.a.stop_epoch; worker=b['worker_pub']
        prior=self.e.get_project_bundle(pid)['accepted'] if pid else None
        base=prior['state_sha256'] if prior else None
        old=prior['state'][KEY] if prior else None; oldplan=old['plan'] if old else None
        self.guard(epoch,worker,base,pid)
        c={'task':digest(task),'contract':digest(contract),'renderer':renderer_id(),'base_plan':digest(oldplan),'base':base,'project':pid,'worker':worker,'epoch':epoch,'receiver':self.e.receiver_identity.public,'model':self.a.model}
        ctx=digest(c); storage=old['storage'] if old else 'genie-verified-'+ctx
        @contextlib.contextmanager
        def db():
            with contextlib.closing(sqlite3.connect(self.e.db_path)) as d, d:
                yield d
        with db() as d:
            d.execute('CREATE TABLE IF NOT EXISTS verified_attempts (ctx TEXT, n INTEGER, plan TEXT, error TEXT, artifact_sha256 TEXT, PRIMARY KEY(ctx,n))')
            d.execute('CREATE UNIQUE INDEX IF NOT EXISTS verified_attempt_unique_plan ON verified_attempts(ctx,plan) WHERE plan IS NOT NULL')
        failure=None
        while True:
            self.guard(epoch,worker,base,pid)
            with db() as d:
                d.execute('BEGIN IMMEDIATE'); rows=d.execute('SELECT n,error FROM verified_attempts WHERE ctx=? ORDER BY n',(ctx,)).fetchall()
                if len(rows)>=3 or any(err=='PREPARED' for _,err in rows):raise ModelError('verified_budget_exhausted_or_prior_prepared')
                n=len(rows)+1;failure=rows[-1][1] if rows else None
                if failure=='INFLIGHT':raise ModelError('verified_interrupted_attempt_requires_new_context')
                d.execute('INSERT INTO verified_attempts VALUES (?,?,NULL,?,NULL)',(ctx,n,'INFLIGHT'))
            try:
                response=self.a.complete(SYSTEM,'/no_think '+canonical({'task':task,'contract':contract,'base_plan':oldplan,'keys':sorted(FIELDS),'counterexample':failure}),max_tokens=1000,purpose='verified_records_plan')
                self.guard(epoch,worker,base,pid)
                p=strict(response['text']);validate(p); ph=digest(p)
                with db() as d:
                    try:d.execute('UPDATE verified_attempts SET plan=? WHERE ctx=? AND n=?',(ph,ctx,n))
                    except sqlite3.IntegrityError:raise ValueError('duplicate_plan_no_execution')
                contract_check(p,contract,oldplan)
                m=manifest(p,storage,contract,oldplan,task,c); artifact=render(p,storage);verify_manifest(m,artifact)
                report=GenieWorker(self.a,self.e)._test_app(artifact,p['title'])
                if not report.get('passed'):raise ValueError('native_app_validator:'+str(report.get('errors')))
                self.guard(epoch,worker,base,pid)
            except (ValueError,ModelError) as exc:
                with db() as d:d.execute('UPDATE verified_attempts SET error=? WHERE ctx=? AND n=?',(str(exc)[:2000],ctx,n))
                if str(exc)=='duplicate_plan_no_execution':raise ModelError(str(exc))
                continue
            # A prepared attempt never automatically re-executes after an ambiguous crash.
            with db() as d:d.execute('UPDATE verified_attempts SET error=?, artifact_sha256=? WHERE ctx=? AND n=?',('PREPARED',hashlib.sha256(artifact.encode()).hexdigest(),ctx,n))
            if pid:
                return self.e.propose_exploratory_change(pid,task,{KEY:m,'app_content':artifact,'app_filename':prior['state']['app_filename']},expected_stop_epoch=epoch)
            pid='genie-verified-'+ctx[:24]; filename='verified-records.html'
            version=self.e.store_app_version(pid,filename,artifact,status='exploratory')
            state={'schema':'openline.genie.model_built_app.v1','project_id':pid,'project_family':'model_built_app','title':p['title'],'prompt':task,'spec':{'title':p['title'],'family':VERSION},'app_version':version,'app_sha256':hashlib.sha256(artifact.encode()).hexdigest(),'app_filename':filename,KEY:m,'honesty_boundary':'Model selects a bounded plan; trusted renderer executes. No external actions.'}
            self.guard(epoch,worker,base,None)
            self.e._commit_accepted_state(pid,'model_built_app',state,operation='autonomous_model_build',promote_staged_app_version=version,require_target_absent=True,expected_stop_epoch=epoch)
            return self.e.get_project_bundle(pid)
