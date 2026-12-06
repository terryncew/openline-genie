#!/usr/bin/env python3
"""Private RC5 overlay. Run offline with the browser server shut down."""
import argparse
import fcntl
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from genie_engine import OpenLineGenieEngine
from core.genie_worker import GenieWorker
from core.local_gguf_adapter import pinned_model
from core.local_model_succession import enroll,handover,attach,binding,require_live
from verify_snapshot import verify


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state-dir',required=True)
    sub=p.add_subparsers(dest='command',required=True)
    for name in ('enroll','handover','build','stage','build-verified','stage-verified'):
        q=sub.add_parser(name)
        q.add_argument('--model-file',required=True)
        q.add_argument('--model-sha256',required=True)
        if name in ('build','build-verified'): q.add_argument('--prompt',required=True)
        if name in ('stage','stage-verified'):
            q.add_argument('--project-id',required=True)
            q.add_argument('--change',required=True)
        if name.endswith('-verified'): q.add_argument('--contract',required=True,type=Path)
    q=sub.add_parser('accept'); q.add_argument('--project-id',required=True); q.add_argument('--proposal-id',required=True)
    q=sub.add_parser('show'); q.add_argument('--project-id',required=True)
    q=sub.add_parser('export'); q.add_argument('--project-id',required=True)
    q=sub.add_parser('restore'); q.add_argument('--snapshot',required=True,type=Path); q.add_argument('--pinned-key-file',required=True,type=Path); q.add_argument('--project-id',required=True)
    q=sub.add_parser('stop'); q.add_argument('--reason',required=True)
    q=sub.add_parser('resume'); q.add_argument('--expected-epoch',required=True,type=int)
    sub.add_parser('status')
    a=p.parse_args()
    state=Path(a.state_dir).resolve()
    if a.command=='stop':
        # STOP must remain available while inference is in flight. Never create
        # an unrelated receiver if the state directory was mistyped.
        if not (state/'genie_state.sqlite').is_file(): raise ValueError('existing_state_required_for_stop')
        e=OpenLineGenieEngine(state_dir=state)
        print(json.dumps(e.trigger_stop(a.reason),indent=2,sort_keys=True)); return
    state.mkdir(parents=True,exist_ok=True)
    # Only serializes these CLI commands. No same-UID or legacy-server isolation.
    with (state/'.local_model_operator.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        e=OpenLineGenieEngine(state_dir=state)
        if a.command in ('enroll','handover','build','stage','build-verified','stage-verified'):
            _,model=pinned_model(a.model_file,a.model_sha256)
        if a.command=='enroll': out=enroll(e,model)
        elif a.command=='handover': out=handover(e,model)
        elif a.command in ('build-verified','stage-verified'):
            from core.verified_records import Controller,strict
            adapter=attach(e,a.model_file,a.model_sha256)
            out=Controller(e,adapter).run(a.prompt if a.command=='build-verified' else a.change,strict(a.contract.read_text()),None if a.command=='build-verified' else a.project_id)
        elif a.command=='build':
            adapter=attach(e,a.model_file,a.model_sha256)
            # Strict real model route: no deterministic/fixture fallback.
            out=GenieWorker(adapter,e).build(a.prompt,expected_stop_epoch=adapter.stop_epoch)
        elif a.command=='stage':
            bundle=e.get_project_bundle(a.project_id)
            if bundle['project_family']!='model_built_app': raise ValueError('requires_model_built_app')
            adapter=attach(e,a.model_file,a.model_sha256)
            out=e.propose_exploratory_change(a.project_id,a.change,{},expected_stop_epoch=adapter.stop_epoch)
        elif a.command=='accept':
            b=binding(e)
            if not b: raise PermissionError('no_model_binding')
            require_live(e,b['model'])
            out=e.accept_exploratory_change(a.project_id,a.proposal_id)
        elif a.command=='show': out=e.get_project_bundle(a.project_id)
        elif a.command=='export': out=e.export_portable_bundle(a.project_id)
        elif a.command=='restore':
            epoch=e.begin_restore_epoch(a.project_id)
            payload=json.loads(a.snapshot.read_text(encoding='utf-8'))
            verify(payload,a.pinned_key_file.read_text(encoding='utf-8').strip())
            out=e.import_portable_bundle(payload,target_project_id=a.project_id,allow_overwrite=False,expected_stop_epoch=epoch)
        elif a.command=='resume':
            # Sign the exact acknowledged epoch; never reread/retry against a newer STOP.
            if e.guard.read_stop_state()['epoch'] != a.expected_epoch: raise PermissionError('stop_epoch_mismatch')
            env=e.owner_identity.clear_stop_envelope(reason='local_owner_resume',expected_epoch=a.expected_epoch)
            receipt=e.guard.clear_stop(env)
            out={'status':'ACTIVE','clear_receipt':receipt,'stop_state':e.guard.read_stop_state()}
        else: out={'binding':binding(e),'stop':e.guard.read_stop_state(),'active_worker':e.active_worker_id,'live_inference_verified':False}
        print(json.dumps(out,indent=2,sort_keys=True))
if __name__=='__main__': main()
