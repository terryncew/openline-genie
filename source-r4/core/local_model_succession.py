"""Private qualification candidate. One A->B succession in an offline state dir.
Uses the existing receiver. Does not claim same-UID isolation or model attestation.
"""
from __future__ import annotations
import json
from core.local_gguf_adapter import pinned_model, LocalGGUFAdapter

KEY = 'local_model_binding_v1'


def binding(engine):
    raw = engine._read_engine_meta(KEY)
    return json.loads(raw) if raw else None


def _save(engine, data):
    engine._write_engine_meta(KEY, json.dumps(data,sort_keys=True,separators=(',',':')))


def _snapshot(engine):
    return {p['project_id']:p['state_sha256'] for p in engine.list_projects()}


def _validate_id(model):
    if not isinstance(model,str) or not model.startswith('gguf-sha256:') or len(model)!=76 or any(c not in '0123456789abcdef' for c in model[12:]):
        raise ValueError('invalid_pinned_model_id')


def require_live(engine, expected):
    b = binding(engine)
    if not b or b.get('status') != 'ACTIVE' or b.get('model') != expected:
        raise PermissionError('local_model_not_active')
    if engine.active_worker_id != b['worker']:
        raise PermissionError('local_worker_binding_mismatch')
    pub = engine._worker_identity_by_label(b['worker']).public
    if pub != b['worker_pub'] or engine.guard.is_worker_revoked(pub):
        raise PermissionError('local_worker_revoked_or_mismatched')
    active = engine.guard.get_active_worker_pub()
    if active is not None and active != pub:
        raise PermissionError('local_worker_not_current')
    if engine.guard.read_stop_state()['stopped']:
        raise PermissionError('receiver_stopped')
    return b


def enroll(engine, model):
    _validate_id(model)
    if binding(engine) is not None or engine.active_worker_id != 'worker-a' or engine.guard.is_worker_revoked(engine.worker_a_identity.public):
        raise PermissionError('enrollment_requires_fresh_worker_a_binding')
    if engine.guard.read_stop_state()['stopped']:
        raise PermissionError('receiver_stopped')
    active = engine.guard.get_active_worker_pub()
    if active is not None and active != engine.worker_a_identity.public:
        raise PermissionError('unexpected_receiver_worker')
    b={'status':'ACTIVE','model':model,'worker':'worker-a','worker_pub':engine.worker_a_identity.public}
    _save(engine,b)
    engine._write_engine_meta('model_id',model)
    return b


def handover(engine, successor):
    _validate_id(successor)
    b=binding(engine)
    if not b or b.get('worker')!='worker-a':
        raise PermissionError('only_one_a_to_b_handover_supported')
    if b['model']==successor:
        raise ValueError('identical_model_weights_not_replacement')
    if b['status']=='ACTIVE':
        require_live(engine,b['model'])
        before=_snapshot(engine)
        # Persist the transition before revocation. All model calls now refuse.
        b={**b,'status':'PENDING','successor':successor,'before':before}
        _save(engine,b)
    elif b.get('status')=='PENDING' and b.get('successor')==successor:
        before=b['before']
        if engine.guard.read_stop_state()['stopped']:
            raise PermissionError('receiver_stopped')
    else:
        raise PermissionError('handover_pending_different_successor')
    if engine.guard.is_worker_revoked(engine.worker_b_identity.public):
        raise PermissionError('successor_worker_revoked')
    if _snapshot(engine)!=before:
        raise RuntimeError('accepted_state_changed_during_pending_handover')
    result=engine.replace_worker_and_recover()  # existing revoke-first receiver path
    if result['closure_disposition']!='CLOSED':
        raise RuntimeError('unresolved_outbox_handover_remains_pending')
    if not engine.guard.is_worker_revoked(engine.worker_a_identity.public) or engine.guard.get_active_worker_pub()!=engine.worker_b_identity.public:
        raise RuntimeError('receiver_succession_not_verified')
    if _snapshot(engine)!=before:
        raise RuntimeError('accepted_state_changed_during_handover')
    new={'status':'ACTIVE','model':successor,'worker':'worker-b','worker_pub':engine.worker_b_identity.public,'predecessor':b['model'],'predecessor_pub':engine.worker_a_identity.public}
    engine._write_engine_meta('model_id',successor)
    _save(engine,new)
    return {'binding':new,'receiver':result,'accepted_hashes_before':before,'accepted_hashes_after':_snapshot(engine),'live_inference_verified':False}


def attach(engine,path,digest):
    _,model=pinned_model(path,digest)
    expected=require_live(engine,model)
    epoch=engine.guard.read_stop_state()['epoch']
    def guard():
        if require_live(engine,model)!=expected:
            raise PermissionError('binding_changed')
        if engine.guard.read_stop_state()['epoch'] != epoch:
            raise PermissionError('local_call_stop_epoch_changed')
    def audit(event):
        engine.log_autonomy_stage('local-provider','local_inference',json.dumps({**event,'worker_pub':expected['worker_pub']},sort_keys=True),'LOCAL_GGUF_CALL_OBSERVATION')
    adapter=LocalGGUFAdapter(path,digest,call_guard=guard,audit=audit)
    guard()
    adapter.stop_epoch=epoch
    engine.model_adapter=adapter
    engine.model_id=model
    return adapter
