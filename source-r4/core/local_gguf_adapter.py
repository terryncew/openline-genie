"""Opt-in account-free in-process GGUF inference; no hosted API or fallback.

The operator supplies a trusted llama-cpp-python installation and verified model
file. A digest identifies weight bytes, not an independently attested execution.
"""
from __future__ import annotations
import hashlib
from pathlib import Path
from core.model_adapter import ModelAdapter, ModelError, ModelUnavailable


def pinned_model(path: str | Path, expected: str) -> tuple[Path, str]:
    if len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected):
        raise ValueError('expected_lowercase_sha256_required')
    p = Path(path).resolve(strict=True)
    if not p.is_file():
        raise ValueError('model_not_regular_file')
    with p.open('rb') as f:
        if f.read(4) != b'GGUF':
            raise ValueError('not_gguf')
        f.seek(0)
        digest = hashlib.file_digest(f, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else _digest(f)
    if digest != expected:
        raise ValueError('model_sha256_mismatch')
    return p, 'gguf-sha256:' + digest


def _digest(f):
    h = hashlib.sha256()
    for b in iter(lambda: f.read(1024*1024), b''):
        h.update(b)
    return h.hexdigest()


class LocalGGUFAdapter(ModelAdapter):
    """No tools, no network endpoint, no credentials, no metered API dispatch."""
    exact_edit_mode = True
    line_edit_mode = True

    def __init__(self, path, sha256, *, context=16384, call_guard=None, audit=None):
        self.path, self.model = pinned_model(path, sha256)
        self.available = False
        self.context = context
        self.call_guard = call_guard or (lambda: None)
        self.audit = audit or (lambda event: None)
        try:
            import llama_cpp
        except ImportError as exc:
            raise ModelUnavailable('install_trusted_llama_cpp_python_for_local_inference') from exc
        self.backend_version = str(getattr(llama_cpp, '__version__', 'unknown'))
        self._llm = llama_cpp.Llama(model_path=str(self.path), n_ctx=context, n_gpu_layers=0, verbose=False)
        # Verify again after load; a trusted, nonconcurrently modified model file is required.
        pinned_model(self.path, sha256)
        self.available = True

    def set_model(self, model_id):
        if model_id != self.model:
            raise ModelError('local_model_is_weight_pinned_replacement_requires_handover')

    def spend_usd(self):
        return 0.0  # provider charges only; local electricity/hardware not measured

    def complete(self, system, user, max_tokens=8000, purpose=''):
        self.call_guard()
        if not self.available or type(max_tokens) is not int or not 1 <= max_tokens <= 8000:
            raise ModelError('invalid_local_call')
        if not isinstance(system, str) or not isinstance(user, str) or len(system)+len(user) > 100000:
            raise ModelError('local_prompt_limit')
        prompt_hash = hashlib.sha256((system+'\0'+user).encode()).hexdigest()
        try:
            # Real GGUF responses contained non-JSON text on the R3 exact-edit
            # route. Constrain only that route; the existing strict edit parser,
            # artifact checks, and receiver still decide whether anything applies.
            from core.local_model_edits import EDIT_SYSTEM, LINE_EDIT_SYSTEM
            extra = {'response_format': {'type': 'json_object'}} if system in (EDIT_SYSTEM, LINE_EDIT_SYSTEM) else {}
            if purpose == 'verified_records_plan':
                # Live attempts hit plan_keys under the generic JSON-object
                # grammar. Enforce syntax only; do not prefill any plan value.
                from core.verified_records import FIELDS, TEXT
                fields = sorted(FIELDS)
                props = {k: {'type': 'string' if k in TEXT else 'integer' if k == 'scale' else 'boolean'} for k in fields}
                extra = {'response_format': {'type': 'json_object', 'schema': {
                    'type': 'object', 'properties': props, 'required': fields,
                    'additionalProperties': False}}}

            result = self._llm.create_chat_completion(messages=[{'role':'system','content':system},{'role':'user','content':user}], max_tokens=max_tokens, temperature=0.0, **extra)
            text = result['choices'][0]['message']['content']
            usage = result['usage']
            if not isinstance(text, str) or not text.strip() or len(text) > 2000000:
                raise ValueError('invalid_completion')
            for k in ('prompt_tokens','completion_tokens'):
                if type(usage[k]) is not int or usage[k] < 0:
                    raise ValueError('invalid_usage')
            if usage['completion_tokens'] > max_tokens:
                raise ValueError('completion_budget_exceeded')
        except Exception as exc:
            raise ModelError('local_inference_failed:'+type(exc).__name__) from exc
        self.call_guard()  # discard result if revoked/stopped during inference
        event = {'model':self.model,'backend':'llama-cpp-python','backend_version':self.backend_version,'purpose':purpose,'prompt_sha256':prompt_hash,'response_sha256':hashlib.sha256(text.encode()).hexdigest(),'input_tokens':usage['prompt_tokens'],'output_tokens':usage['completion_tokens'],'message_id':str(result.get('id','')), 'finish_reason':result['choices'][0].get('finish_reason')}
        self.audit(event)
        if event['finish_reason'] == 'length':
            raise ModelError('local_edit_output_truncated' if system in (EDIT_SYSTEM, LINE_EDIT_SYSTEM) else 'local_output_truncated')
        return {'text':text, **event}
