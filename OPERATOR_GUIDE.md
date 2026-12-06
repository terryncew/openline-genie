# OpenLine Genie R6 free technical preview
This is a bounded, offline verified-records CLI: integer quantities times decimal values, exact totals, optional count and discount, and signed local acceptance. It is not a turnkey app, web service, unrestricted code generator, production security product or model provider switcher. The tested host was preprovisioned Debian 13 x86-64 CPU, Python 3.12.16 and Node v24.22.3. This guide describes that measured layout, not generic Debian support. If your machine cannot reproduce it and pass the isolation checks, do not run this preview.

## 1. Verify and provision
Download `OPENLINE_R6_LOCAL_CLI_FREE_PREVIEW.zip`. It is 245,854 bytes; SHA-256 is `f0e223ca687f17c6ec5abe3d47392938f9b7f8b3cad082943eb03a81bea11e7e`. Verify the ZIP before extracting, then run `sha256sum --quiet -c SHA256SUMS.txt` in the extracted directory. The retained internal candidate folder label does not identify a public release tag. Do not use the RC5 quickstart or a generic package installer.

The reference `sandbox-r4` expects `python/` and `node/` under the preprovisioned dependency location set in that wrapper, equivalent to the measured host layout, and the Linux namespace helpers. It does not install host software. It uses a fresh writable `trial/` with separate receiver state and mounts `source-r4/`, browser, venv, model files, harness and contract inputs read-only. Pin those runtime files and do not change the wrapper, introduce network access, start the legacy web server, use elevated privileges or use generic `build` / `stage` verbs. An alternate wrapper or host layout is not qualified here.

Install the pinned package dependencies into a user-local `env/` (not the system) following the packaged START_HERE. Independently verify the published CPU `llama-cpp-python` 0.3.38 wheel checksum `9a27213ff2b65614f3a25d87cf1721829588ed475650e84ded16a8dedb033426`. The wheel, Node, browser, and weights are separately provisioned, not in the ZIP. The recorded independent browser oracle used Chromium headless shell 159.0.8154.6. For the two measured weight files, use official publisher metadata and independently check:
- [Qwen2.5-Coder-7B-Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/tree/13fb94bfda8c8cf22497dc57b78f391a9acb426a), Q4_K_M, SHA-256 `509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c`.
- [Qwen3-4B GGUF](https://huggingface.co/Qwen/Qwen3-4B-GGUF/tree/bc640142c66e1fdd12af0bd68f40445458f3869b), Q4_K_M, SHA-256 `7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5`.

End network provisioning before inference. Run the reference wrapper under an unprivileged user, compare outer and inner user/mount/PID/IPC/UTS/network namespace identities, and require loopback only, no routes and read-only trusted mounts. From the extracted folder, use the host Python merely to read the outer namespace identifiers, then run both included checks:
```bash
outer=$(python3 -c 'import json,os; print(json.dumps({n:os.readlink("/proc/self/ns/"+n) for n in ("user","mnt","net","pid","ipc","uts")}))')
./sandbox-r4 30s "$PWD/harness/isolation.py" "$PWD" "$outer"
./sandbox-r4 45s "$PWD/harness/preflight.py"
```
Require six nested checks, `passed: true`, and an empty errors list. Stop if isolation or the package/runtime/model pins fail. The preview isn't support for arbitrary configurations.

## 2. Create your own contracts; they are not model responses
The package ships an empty `contracts/` directory. Before invoking the wrapper, create operator contract JSON files there. They state requirements and permitted changes, not labels or a completed plan from the model. Example for a fresh project with currency amounts:
```json
{"require":{"scale":2,"count":false,"discount":false},"allow_change":[]}
```
For a proposed count change, use `{"require":{"count":true},"allow_change":["count"]}`. For an instruction-only proposal, use `{"require":{},"allow_change":["instructions"]}`. To ask the successor for a discount feature, use `{"require":{"discount":true},"allow_change":["discount"]}`. Create a separate file for each scope; never edit a contract while its trial is active. Choose an original synthetic task, not real customer data. A contract controls what is allowed; it does not prove the model understood the task.

## 3. First run and continued work
Use the isolated wrapper for all project commands; the following creates and enrolls a fresh state, then builds a plan. Use absolute paths rooted in the extracted directory:
```bash
root=$PWD
A="$root/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"
A_SHA=509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c
SRC="$root/trial/source"
op() { ./sandbox-r4 1200s "$root/source-r4/operator/local_model_succession.py" "$@"; }
op --state-dir "$SRC" enroll --model-file "$A" --model-sha256 "$A_SHA"
op --state-dir "$SRC" build-verified --model-file "$A" --model-sha256 "$A_SHA" \
  --contract "$root/contracts/initial.json" --prompt "Build a local ledger for repair quantities and prices."
```
Use the returned project ID. From a trusted local receiver `show`, record its public pin separately before export. Use `export` to write the signed snapshot under the disposable trial directory. Run `operator/verify_snapshot.py` inside isolation against that snapshot and the separately recorded pin. The verifier checks signed accepted state; hash exact embedded app bytes and confirm they match the signed state's `app_sha256`. Compare the browser's totals and persistence with an independent calculation; never open generated HTML outside verified isolation.

For `restore`, use a fresh target receiver directory, new project ID, your intact snapshot and the original pinned public key. Verify the new receiver signature, source provenance and preserved app digest. For continued work, enroll A in the target, `stage-verified` with the explicit operator contract, independently check exact staged bytes, then `accept` the exact proposal ID. Keep one separate predecessor proposal pending. After `handover` to separately pinned model B, confirm accepted hashes, old proposal refusal and distinct worker key; then make and verify a substantive successor edit. STOP and status are separate CLI invocations. While stopped no operation should proceed; only resume the exact currently acknowledged epoch. Do not blindly retry an old request. Use disposable test state and preserve a trusted intact export. Do not share receiver secrets, databases or private record state.

Receipt signatures do not independently attest inference or original external effects. The export restores the signed app/project, not browser-local records on another origin. The preview used two models on one backend; independent human qualification was not performed.
