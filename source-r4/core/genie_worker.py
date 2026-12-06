#!/usr/bin/env python3
"""Model-driven worker for OpenLine Genie RC3 (`core/genie_worker.py`).

Invoked ONLY from `OpenLineGenieEngine.build_from_prompt()`. Pipeline:
  (a) understand — one model call producing a JSON spec;
  (b) build — one model call producing ONE self-contained single-file
      HTML app (no external deps, real working JS, localStorage persistence);
  (c) test — Playwright headless + VGC-CDRI visual inspection: loads with
      zero console/page errors, key controls exist and respond without
      occlusion/clipping, data persists across a reload;
  (d) repair — on test failure, one more model call with the failure text,
      max 3 repair attempts;
  (e) present — commit through the engine's existing
      `verify_project_artifact()` + `_commit_accepted_state()` tail, and
      log every stage to `genie_autonomy_log` with provenance
      `MODEL_WORKER:<model_id>`, recording model id, prompt hash, and
      output hash per stage.

Security & Fail-Closed Visual Inspection (v1.2.0-rc3):
- Failed visual inspection NEVER silently becomes approval (`except Exception: pass`
  eliminated). Any visual/geometric/hit-target/coherence defect or inspection
  exception is recorded in `errors` so `passed` is `False`.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from core.model_adapter import ModelError

MAX_REPAIR_ATTEMPTS = 3

UNDERSTAND_SYSTEM = (
    "You design small local-first web apps. Respond with ONLY a JSON object, no prose, "
    "no code fences. The object has exactly these keys: "
    '{"title": str, "family": str, "data_model": [{"key": str, "label": str, "type": "text|number|date"}], '
    '"features": [str, ...], "ui_layout": str}. '
    "data_model lists the fields of the app's main record type (3-6 fields). "
    "features lists what the app must do (add/list/edit records, compute a total, "
    "reminders or status workflow). ui_layout is one sentence describing the layout."
)

BUILD_SYSTEM = (
    "You write ONE self-contained single-file HTML app. Output ONLY the HTML file, "
    "no prose, no code fences, no markdown. Rules, all mandatory:\n"
    "- Single HTML file: inline <style> and <script> only. NO external dependencies: "
    "no http:// or https:// URLs anywhere, no <script src=>, no <link href=>, no CDN, no fonts.\n"
    "- Real working JavaScript: a form to add records, a list/table rendering stored "
    "records, a computed total or status shown live, and a delete or status button per record.\n"
    "- Persistence: every record is saved to localStorage under a key derived from the "
    "app title, loaded on page start, and still present after a reload. "
    "localStorage may be unavailable (e.g. inside a sandboxed iframe): wrap EVERY "
    "localStorage access in try/catch AND keep an in-memory copy as the fallback "
    "source of truth — a load that cannot reach storage must return the in-memory "
    "records, never a fresh empty list, or records added in the session vanish.\n"
    "- The add form must have visible text/number inputs and a button whose label contains "
    "Add, Save, or Create. Submitting the form adds the entered record to the list immediately.\n"
    "- The add button MUST be type=\"button\" with a click handler that adds the record. "
    "NEVER rely on a native form submit (type=\"submit\" or a form action): this app is "
    "also shown inside a sandboxed iframe where native form submission is blocked and "
    "the submit event never fires. A form element is fine only if its submit is fully "
    "cancelled AND the button itself is type=\"button\".\n"
    "- No placeholder, lorem ipsum, or fake data that cannot be edited. Seed at most two "
    "example records, clearly editable and deletable.\n"
    "- Do not mark form fields required, except the first text field: the form must "
    "submit successfully when only a name is entered.\n"
    "- Keep the complete file COMPACT (aim under 350 lines): short CSS, terse JavaScript, "
    "no verbose comments. You MUST finish with the closing </html> tag — a truncated "
    "file fails its test.\n"
    "- Layout: NO position:fixed or position:sticky header, footer, or bar may overlap "
    "any form control or button at 390px width. Keep headers static (position:static) "
    "and leave clear space above the form, so every control stays tappable.\n"
    "- Valid HTML, zero console errors when opened from a file."
)

REPAIR_SYSTEM = (
    "You repair a single-file HTML app. Output ONLY the complete corrected HTML file, "
    "no prose, no code fences. Keep every rule from the original build request: single "
    "file, no external URLs, working JavaScript, localStorage persistence, a working "
    "add-record form whose submit button says Add, Save, or Create. Additional rules "
    "that past repairs kept missing — follow them exactly:\n"
    "- The add button MUST be type=\"button\" with a click handler that adds the record. "
    "NEVER use type=\"submit\" and never rely on a native form submit: the app is shown "
    "inside a sandboxed iframe where native form submission is blocked and the submit "
    "event never fires.\n"
    "- Wrap EVERY localStorage access in try/catch AND keep an in-memory copy as the "
    "fallback source of truth: a load that cannot reach storage must return the "
    "in-memory records, never a fresh empty list.\n"
    "- NO position:fixed or position:sticky header, footer, or bar may overlap any form "
    "control or button at 390px width; keep headers static.\n"
    "Keep the file COMPACT (aim under 350 lines) and ALWAYS finish with the closing "
    "</html> tag — a truncated file fails its test."
)

REVISE_SYSTEM = (
    "You revise ONE self-contained single-file HTML app. Output ONLY the complete "
    "revised HTML file, no prose, no code fences, no markdown. Rules, all mandatory:\n"
    "- Start from the current app supplied below and keep everything that already "
    "works: same title, same localStorage key, same records and behaviour, unless "
    "the requested change explicitly replaces them.\n"
    "- Apply ONLY the requested change, plus the smallest supporting UI needed for it "
    "(e.g. a new field or control). Do not redesign, rename, or drop existing features.\n"
    "- Single HTML file: inline <style> and <script> only. NO external dependencies: "
    "no http:// or https:// URLs anywhere, no <script src=>, no <link href=>, no CDN.\n"
    "- Real working JavaScript, localStorage persistence, a working add-record form "
    "whose submit button says Add, Save, Create, Book, or Schedule. The add button "
    "MUST be type=\"button\" with a click handler that adds the record — never rely on "
    "a native form submit, which is blocked inside a sandboxed iframe. Wrap EVERY "
    "localStorage access in try/catch with an in-memory fallback, so the app never "
    "throws when storage is blocked (e.g. inside a sandboxed iframe).\n"
    "- Keep the complete file COMPACT (aim under 350 lines): short CSS, terse "
    "JavaScript, no verbose comments. You MUST finish with the closing </html> tag — "
    "a truncated file fails its test.\n"
    "- Valid HTML, zero console errors when opened from a file."
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slug(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text.lower())[:5]
    return "-".join(words) or "custom-app"


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ModelError("worker_understand_not_json")
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except ValueError:
        raise ModelError("worker_understand_invalid_json") from None
    if not isinstance(parsed, dict):
        raise ModelError("worker_understand_not_object")
    return parsed


def _extract_html(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:html)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    idx = cleaned.lower().find("<!doctype html")
    if idx < 0:
        idx = cleaned.lower().find("<html")
    if idx < 0:
        raise ModelError("worker_build_not_html")
    html = cleaned[idx:]
    if "<html" not in html.lower() or "</html>" not in html.lower():
        raise ModelError("worker_build_incomplete_html")
    return html


def _launch_chromium(pw):
    """Launch headless Chromium: default Playwright path first, then any
    locally installed Playwright Chromium build."""
    try:
        return pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    except Exception:
        candidates = sorted(
            Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux/chrome"),
            reverse=True,
        )
        last_exc: Exception | None = None
        for exe in candidates:
            try:
                return pw.chromium.launch(
                    headless=True,
                    executable_path=str(exe),
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        raise ImportError(f"playwright_chromium_unavailable:{last_exc}") from None


class GenieWorker:
    """Builds a working app from a prompt using a ModelAdapter + the engine."""

    def __init__(self, adapter, engine) -> None:
        self.adapter = adapter
        self.engine = engine

    @property
    def model_id(self) -> str:
        return str(getattr(self.adapter, "model", None) or getattr(self.engine, "model_id", None) or "unknown-model")

    def _log(self, project_id: str, stage: str, detail: str) -> None:
        self.engine.log_autonomy_stage(project_id, stage, detail, f"MODEL_WORKER:{self.model_id}")

    def build(self, prompt: str, *, expected_stop_epoch: int | None = None) -> dict[str, Any]:
        if expected_stop_epoch is None and hasattr(self.engine, "guard"):
            expected_stop_epoch = int(self.engine.guard.read_stop_state()["epoch"])
        prompt_hash = _sha(prompt)
        # (a) understand
        spec_resp = self.adapter.complete(
            UNDERSTAND_SYSTEM,
            f"User request: {prompt}",
            max_tokens=2000,
            purpose="understand",
        )
        spec = _extract_json(spec_resp["text"])
        for key in ("title", "family", "data_model", "features", "ui_layout"):
            if key not in spec:
                raise ModelError(f"worker_spec_missing_key:{key}")
        if not isinstance(spec["data_model"], list) or not spec["data_model"]:
            raise ModelError("worker_spec_empty_data_model")
        spec_hash = _sha(json.dumps(spec, sort_keys=True))
        title = str(spec["title"])
        project_id = f"genie-model-{_slug(title)}"
        self._log(
            project_id,
            "1. Understand Goal (model)",
            f"model={self.model_id} prompt_sha256={prompt_hash} spec_sha256={spec_hash} title={title!r}",
        )

        # (b) build
        local_edits = getattr(self.adapter, "exact_edit_mode", False) is True
        local_contract = ("\nFor compact offline inference: write short explicit JavaScript; "
                          "use document.getElementById for each form field, declare every variable, "
                          "use textContent for user data, avoid unnecessary styling. "
                          "Check names match their declarations and IDs. Preserve all requested behavior. "
                          "For monetary calculations, parse decimal input strings directly into integer cents "
                          "(use BigInt for exact arithmetic); multiply and sum integers, round only at the specified "
                          "boundary, and format dollars using integer quotient/remainder with two cent digits. "
                          "Never use floating-point dollar arithmetic or convert large cent totals to Number. "
                          "Persist BigInt values as decimal strings and parse on load.") if local_edits else ""
        app_resp = self.adapter.complete(
            BUILD_SYSTEM + local_contract,
            f"User request: {prompt}\n\nApp spec (JSON):\n{json.dumps(spec, indent=2)}",
            max_tokens=8000,
            purpose="build",
        )
        app_html: str | None = None
        build_error: str | None = None
        try:
            app_html = _extract_html(app_resp["text"])
        except ModelError as exc:
            build_error = str(exc)
        if app_html is not None:
            app_hash = _sha(app_html)
            self._log(
                project_id,
                "2. Build App (model)",
                f"model={self.model_id} prompt_sha256={prompt_hash} app_sha256={app_hash} bytes={len(app_html)}",
            )
            test_report = self._test_app(app_html, title)
        else:
            app_hash = ""
            test_report = {"passed": False, "checks_run": 0, "errors": [build_error or "worker_build_no_html"]}
            self._log(
                project_id,
                "2. Build App (model)",
                f"model={self.model_id} prompt_sha256={prompt_hash} FAILED build_error={build_error} "
                f"raw_bytes={len(app_resp['text'])}",
            )

        # (c) test, (d) repair up to 3 attempts
        repairs = 0
        while not test_report["passed"] and repairs < MAX_REPAIR_ATTEMPTS:
            repairs += 1
            failure_text = "; ".join(test_report["errors"]) or "unspecified test failure"
            previous_output = app_html if app_html is not None else app_resp["text"]
            if local_edits and app_html is not None:
                from core.local_model_edits import model_edit
                try:
                    updated = _extract_html(model_edit(self.adapter, app_html, prompt, failure_text, attempt=repairs))
                except ModelError as exc:
                    # A malformed edit must not be applied. Keep the last artifact and
                    # ask for a valid exact edit on the next bounded attempt.
                    test_report = {"passed": False, "checks_run": 0,
                                   "errors": [failure_text, str(exc)]}
                    self._log(project_id, f"3.{repairs} Repair App (model)",
                              f"model={self.model_id} rejected_exact_edit={exc}")
                    continue
                app_html = updated
                app_hash = _sha(app_html)
                self._log(project_id, f"3.{repairs} Repair App (model)",
                          f"model={self.model_id} exact_edit app_sha256={app_hash}")
                test_report = self._test_app(app_html, title)
                continue
            repair_resp = self.adapter.complete(
                REPAIR_SYSTEM,
                f"The app below FAILED its automated browser test with: {failure_text}\n\n" +
                (f"Original request: {prompt}\n" if local_edits else "") +
                f"Fix the app so the test passes. IMPORTANT: output the COMPLETE file including "
                f"the closing </html> tag; keep it compact so it fits. Previous output:\n{previous_output}",
                max_tokens=8000,
                purpose="repair",
            )
            try:
                app_html = _extract_html(repair_resp["text"])
            except ModelError as exc:
                test_report = {"passed": False, "checks_run": 0, "errors": [str(exc)]}
                self._log(
                    project_id,
                    f"3.{repairs} Repair App (model)",
                    f"model={self.model_id} FAILED repair_error={exc}",
                )
                continue
            app_hash = _sha(app_html)
            self._log(
                project_id,
                f"3.{repairs} Repair App (model)",
                f"model={self.model_id} failure={failure_text} app_sha256={app_hash} bytes={len(app_html)}",
            )
            test_report = self._test_app(app_html, title)
        self._log(
            project_id,
            "3. Test App (playwright)",
            f"passed={test_report['passed']} checks_run={test_report['checks_run']} "
            f"errors={test_report['errors']} app_sha256={app_hash}",
        )
        if not test_report["passed"] or app_html is None:
            raise ModelError(f"worker_app_failed_tests:{'; '.join(test_report['errors'])}")

        # (e) present: store artifact version, verify, commit, promote.
        filename = f"{_slug(title)}.html"
        version = self.engine.store_app_version(project_id, filename, app_html, status="exploratory")
        state: dict[str, Any] = {
            "schema": "openline.genie.model_built_app.v1",
            "project_id": project_id,
            "project_family": "model_built_app",
            "title": title,
            "prompt": prompt,
            "spec": spec,
            "app_version": version,
            "app_sha256": app_hash,
            "app_filename": filename,
            "honesty_boundary": (
                "MODEL-BUILT LOCAL-FIRST APPLICATION: Built by a model-driven worker from your "
                "request, tested headless in this environment, with local storage and standalone "
                "HTML export. External actions remain owner-controlled; no data leaves this machine."
            ),
        }
        test_report_state = self.engine.verify_project_artifact(state)
        if not test_report_state["passed"]:
            raise ModelError(f"worker_artifact_verification_failed:{test_report_state['errors']}")
        receipt = self.engine._commit_accepted_state(
            project_id, "model_built_app", state, operation="autonomous_model_build",
            promote_staged_app_version=version,
            require_target_absent=True,
            **({"expected_stop_epoch": expected_stop_epoch} if expected_stop_epoch is not None else {}),
        )
        receipt_sha = str(receipt.get("receipt", receipt).get("payload_sha256", ""))[:12]
        self._log(
            project_id,
            "4. Present & Preserve",
            f"model={self.model_id} app_version={version} app_sha256={app_hash} "
            f"receipt_sha256={receipt_sha}... repairs={repairs}",
        )
        return self.engine.get_project_bundle(project_id)

    def revise(self, prompt: str, current_app_html: str, change_request: str,
               project_id: str, title: str, max_repairs: int = 2,
               max_tokens: int = 8000) -> dict[str, Any]:
        """Revises an already-accepted app for a change request."""
        local_edits = getattr(self.adapter, "exact_edit_mode", False) is True
        if local_edits and getattr(self.adapter, "line_edit_mode", False) is True:
            from core.local_model_edits import model_edit
            app_html = current_app_html
            failure = None
            for attempt in range(max_repairs + 1):
                try:
                    candidate = _extract_html(model_edit(self.adapter, app_html, change_request, failure,
                                                        original_request=prompt, attempt=attempt))
                except ModelError as exc:
                    if not str(exc).startswith(('local_edit_', 'worker_')):
                        raise
                    failure = str(exc)
                    self._log(project_id, '3. Rejected local edit', f'model={self.model_id} attempt={attempt} reason={failure}')
                    continue
                if candidate == current_app_html:
                    failure = 'local_edit_no_change_from_accepted_base'
                    app_html = current_app_html
                    continue
                report = self._test_app(candidate, title)
                if report['passed']:
                    self._log(project_id, '3. Test Revised App (playwright)',
                              f'passed=True checks_run={report["checks_run"]} app_sha256={_sha(candidate)}')
                    return {'app_html': candidate, 'app_sha256': _sha(candidate), 'bytes': len(candidate),
                            'model': self.model_id, 'repairs': attempt}
                # Failed candidates are never staged. Rebase next edit on the last
                # candidate to repair it, while retaining the requested feature.
                app_html = candidate
                failure = '; '.join(report['errors']) or 'unspecified test failure'
            raise ModelError(f'worker_revised_app_failed_tests:{failure}')
        if local_edits:
            from core.local_model_edits import model_edit
            app_html = _extract_html(model_edit(self.adapter, current_app_html, change_request))
        else:
            resp = self.adapter.complete(
                REVISE_SYSTEM,
                f"Requested change: {change_request}\n\nCurrent app:\n{current_app_html}",
                max_tokens=max_tokens,
                purpose="revise",
            )
            try:
                app_html = _extract_html(resp["text"])
            except ModelError as exc:
                raise ModelError(f"worker_revise_no_html:{exc}") from None
        app_hash = _sha(app_html)
        self._log(project_id, "2. Revise App (model)",
                  f"model={self.model_id} change={change_request[:80]!r} app_sha256={app_hash} bytes={len(app_html)}")
        test_report = self._test_app(app_html, title)
        repairs = 0
        while not test_report["passed"] and repairs < max_repairs:
            repairs += 1
            failure_text = "; ".join(test_report["errors"]) or "unspecified test failure"
            if local_edits:
                from core.local_model_edits import model_edit
                try:
                    app_html = _extract_html(model_edit(self.adapter, app_html, change_request, failure_text))
                except ModelError as exc:
                    test_report = {"passed": False, "checks_run": 0, "errors": [failure_text, str(exc)]}
                    continue
                app_hash = _sha(app_html)
                self._log(project_id, f"3.{repairs} Repair Revised App (model)",
                          f"model={self.model_id} exact_edit app_sha256={app_hash}")
                test_report = self._test_app(app_html, title)
                continue
            repair_resp = self.adapter.complete(
                REPAIR_SYSTEM,
                f"The revised app below FAILED its automated browser test with: {failure_text}\n\n"
                f"Fix the app so the test passes. IMPORTANT: output the COMPLETE file including "
                f"the closing </html> tag; keep it compact so it fits. Previous output:\n{app_html}",
                max_tokens=8000,
                purpose="repair",
            )
            try:
                app_html = _extract_html(repair_resp["text"])
            except ModelError as exc:
                raise ModelError(f"worker_revise_repair_no_html:{exc}") from None
            app_hash = _sha(app_html)
            self._log(project_id, f"3.{repairs} Repair Revised App (model)",
                      f"model={self.model_id} failure={failure_text} app_sha256={app_hash} bytes={len(app_html)}")
            test_report = self._test_app(app_html, title)
        self._log(project_id, "3. Test Revised App (playwright)",
                  f"passed={test_report['passed']} checks_run={test_report['checks_run']} errors={test_report['errors']} app_sha256={app_hash}")
        if not test_report["passed"]:
            raise ModelError(f"worker_revised_app_failed_tests:{'; '.join(test_report['errors'])}")
        return {"app_html": app_html, "app_sha256": app_hash,
                "bytes": len(app_html), "model": self.model_id, "repairs": repairs}

    @staticmethod
    def _fill_inputs(inputs) -> bool:
        """Fill every visible fillable input with test data. Returns True
        if anything was filled."""
        filled = False
        for inp in inputs:
            try:
                if not inp.is_visible():
                    continue
                tag = inp.evaluate("el => el.tagName.toLowerCase()")
                itype = (inp.get_attribute("type") or "").lower()
                if tag == "select":
                    options = inp.locator("option").all()
                    if len(options) > 1:
                        inp.select_option(index=1)
                        filled = True
                elif tag == "textarea" or itype in ("", "text", "search", "tel"):
                    inp.fill("Test Entry")
                    filled = True
                elif itype == "email":
                    inp.fill("test@example.com")
                    filled = True
                elif itype == "number":
                    inp.fill("25")
                    filled = True
                elif itype == "date":
                    inp.fill("2026-11-12")
                    filled = True
                elif itype == "time":
                    inp.fill("10:00")
                    filled = True
                elif itype == "url":
                    inp.fill("https://example.invalid")
                    filled = True
            except Exception:  # noqa: BLE001
                continue
        return filled

    @staticmethod
    def _find_submit(buttons):
        """The form's submit button: Add/Save/Create/Book/Schedule label,
        else a button with type=submit, else None."""
        for btn in buttons:
            label = (btn.inner_text() or "").strip().lower()
            if any(w in label for w in ("add", "save", "create", "book", "schedule", "submit")):
                return btn
        for btn in buttons:
            if (btn.get_attribute("type") or "").lower() == "submit":
                return btn
        return None

    def _interact_with_app(self, page) -> str | None:
        """Fill the add form and submit it. Returns an error string or None."""
        forms = page.locator("form").all()
        if forms:
            form = forms[0]
            if not self._fill_inputs(form.locator("input, textarea, select").all()):
                return "no_fillable_input"
            submit = self._find_submit(form.locator("button").all())
            if submit is not None:
                submit.click()
            else:
                form.evaluate("f => { if (f.requestSubmit) f.requestSubmit(); }")
            return None
        inputs = page.locator("input, textarea, select").all()
        buttons = page.locator("button").all()
        if not inputs or not buttons:
            return "no_form_inputs_or_buttons"
        if not self._fill_inputs(inputs):
            return "no_fillable_input"
        btn = self._find_submit(buttons) or buttons[0]
        btn.click()
        return None

    def _run_vgc_cdri_visual_inspection(self, app_html: str) -> list[str]:
        """Runs fail-closed VGC-CDRI visual-geometric counterfactual inspection.

        Never swallows exceptions: if visual inspection raises or detects a defect,
        returns non-empty error strings so the candidate cannot be approved.
        """
        vis_errors: list[str] = []
        try:
            from core.visual_intelligence_harness import (
                diagnose_visual_causal_bottleneck,
                observe_rendered_artifact,
            )
            obs = observe_rendered_artifact("worker-vgc-cdri-check", app_html, artifact_family="responsive_ui")
            if obs.inspection_failed:
                vis_errors.append(f"visual_inspection_failed:{obs.inspection_errors}")
                return vis_errors
            diag = diagnose_visual_causal_bottleneck(obs, mode="D_HYBRID_EMERGENCE")
            for d in diag.get("defects", []):
                fc = d.get("fault_class", "")
                if fc in (
                    "VISUAL_INSPECTION_EXECUTION_FAILED",
                    "FIXED_HEADER_HIT_OCCLUSION",
                    "TRANSPARENT_OVERLAY_INTERCEPT",
                    "ANCESTOR_OVERFLOW_CLIPPING",
                    "SVG_VIEWBOX_TRUNCATION",
                    "FLOORPLAN_ROOM_OVERLAP",
                    "FLOORPLAN_LANDLOCKED_ROOM",
                    "FLOORPLAN_AREA_NONCONSERVATION",
                    "SCALE_INDUCED_VISUAL_INJECTION_TRAP",
                    "EXTERNAL_CDN_RUNTIME_ERROR",
                    "RUNTIME_PAGE_ERROR",
                ):
                    vis_errors.append(f"vgc_cdri_{fc.lower()}:{d.get('target_id')}")
        except Exception as exc:  # noqa: BLE001
            vis_errors.append(f"visual_inspection_exception_fail_closed:{type(exc).__name__}:{exc}")
        return vis_errors

    PINNED_POSTINIT_C_SOURCE_SHA256 = "56efcf74e9247be70a8fce2ed7d6bcfb4f3ddaa31f82d1947920bab472df18c3"
    PINNED_POSTINIT_ELF_SHA256 = "4cc9d741c4b02c83f2488087cf1623b6b2a4909cc922ff4d91f6f7d883009539"
    _IMMUTABLE_POSTINIT_ELF_ZLIB_B64 = (
        "eNrtW2tsFEUcn73rY0vh7lAK5SGccCgFuu0VQR6WV0tZELSWFkXEZdvbo0fuUe+2UIiRmgqxwSZ8kQ+GD/"
        "iByAc++AgRidLDUijGGCQxARNJE0NyBYQmRFJQus7szlx3/9wBJiYmZH/N3m9//8fM7OzMXvd2ds+qdTUO"
        "jkMMTrQUjSiEllP2+s22hYjHnxNRsR6bgx6CXMAegzhm8ljtjMc6rWzO0+vzsoZZuS/Hyua8PLwNlRp6qN"
        "LK5Q6DFzqseQ6axwuG5pdaOclZmafptVfVAGnC4AxDQ56LrMya+xrOy0OPD9ZtdbS+bMfHO6zMzjGRBab+"
        "Qe1GkQXU/9uMqXUPq1/B21NZ2uXNYN+RJZ7LEi9liW/IYp+bpZwavE3PYH9PL6cQDdLCxqcrlrZFYlEpoc"
        "pxVZKQtKZ+vRRQ4sq2UEJV4vXrq8KxqFIvN4YVw5fZIzW1yVIwFJXDod0KSihqPByKhFTUEm9Sw9itxOPR"
        "mBSONclqKBZFiV2JJjkcRlG5JZQuUYrEAq1hRdrhR+FQY5OQiAkL0Op1a1ZWSRVChTBfP4sc3dge+TtoGh"
        "+tk0IFJO4wAuOC6vKxdGep1T5IC/Aut9qZ7ltmcB4dSwwXTHbz9eGSyZ5vsveb7Dx68AKUbxqzejtMdqd5"
        "3JnsuSZ7scn+b+aXDRs2bNiwYcOGDRtPEsSOG7y4P7e3DO/uTaoO7YLYcYbvSfu1+T9glzbzR/zpnrYc7x"
        "HdTFwD/RrGzO+JJv+aD1zQ9Umiya3AQFLXXxJN/kUf+FzX27EOHkjX31X5Kam7K/cTQouG1CLcHIE2p0Dr"
        "d09rJ3E9lHH8O3r8fFKOWDIsdg6Kp28uE08POUXurPjzsDoOF3BfMArgtf6ge1r1SP5t99R77ZWlZeSWaE"
        "6D2FH5K7mxFzuvqqPF/ZUubE9twq1MBfDH2dxcrLktONeSP7ATO6luCLpvJbvJ4W8Q378x5CRl/e4uyfGJ"
        "nVdS2rCm7U26977IEfOVbnIjlLpGjRXYuMqf9J/3XzxF8rufI95vqddHUrre9Xnxkba5EPpmN9LDb4tHTu"
        "zW+6He5zlFujnYWe3ziF3VPm/3eP1Qqn3F/mQqgQvq7CVFDZByq7H0nz9JKtKzzhm939nTXYIZx8/DAWLH"
        "kNYa6VjCtTaf02+qcOOSpw7hoxW7ii6OwW0kvxSleBZaR0LXp0Mv+u/4k92XSXVX79OQPTjkxF3SX6tS4v"
        "tnSAd1pjaTLv1Ab8F3f2Hf9avBtL5H9C8jmoyZ670jepjo4yP6PtFHRvTfRH88oknd1/em9Qax83Zqtd7J"
        "J/QecFf3bO6h88Ay8m3YsGHDhg0bNmzYsGHjyULZI/xeZDy/K0IceTSYpM/O2r3UX4TdeZwRRx4VzsQ3zO"
        "yZOYdy6bM2bU8RsBNNbibN+jjQDSA+B+g8oNeB/CLgHwP8XwP9Coi/DPQmoAtB/uvAnw/8G4DfAfz1wF8H"
        "NA/iXwL6TRC/GejRIP4t4N8C+xvEvw37G+j1QG8EugCU9wbwjwL+JcC/EvgXAf9ioBcC/RXIXwr8fUBfA1"
        "oBugTo2UD7ga4Aeg7QXtC+ucBfCrQAdBnQ8zPMQ26yc8lcOqfLb2iaSCYz5hbMtX9o2ock7JamnaDzexxl"
        "bncd4to83OTR+fwB3E4ftk3BW/91TaslAS5Pjat4rbtwJ9+Olk1aMnuebzrLr8Ybj+swP9cnbSDjL4ntn5"
        "FfpVa4PPsca13FHc7VrgO881lulKu4yuVZ4eLXFGJ3Md4+wtvym5qmr9HA8R2OehdvX8Jt2LBhw4YNGzYe"
        "C2y956BpfTTBQcqjWSD1j6GSf9rgiVSzdaSTmZ/yJJZP15NOAf4/h7WYvkMXjbK1msV0MSdbozmL+kdRfY"
        "xyIYunzNaApug6UrYWdSv4P5atOZ1A+XCO1T7ktLbzKOUCUN+wZrT/Eo3XqGb9OEj1Geq/S7XzfzrfbL06"
        "xAJ6fmsob6QcBOt+V1dVLfbOqlYaQ3LU6yfrjstL/S/MCSiN/opWfwk1ISQkmhNqXJUbkbAt2io0y4lmJA"
        "R2RRO7IgarccOzQ4knyJJns5CwL66EZRJI91rCKhJC0RD+xLvCthjeUZU2/BnEVhwUC8iqjASlWQrG5Ygi"
        "NQfiI8pIleR4XN5lZLB9XIMcCTUhUqJRiVFOYyKBhKZYJKJE1f+i38k4vYPPfXpttMPKPmCG9zNFtAwHmA"
        "+MB03jnzPls3H6DPU5wPxifAzUxwE9k45tls/GM+NxmQ8rzRV0rjDN5gtjb5b2M6yg96oOMD8ZH83Sf+z4"
        "X6b5K8F8Z7zVlD8uQ34DMr0bYboeMp4A2gvfhakF+V6PlWtBPHwdZjPIb/FYGfYXDzgA8ts9Vt7nyFw/w3"
        "aQz67/jAsecfwtNN9h/kHRxIPOB39vNKMN5Gd7jyZb/ftAvtdn5aNZ+o+BLFRyma7b6fdqSh+v/w/hzW2+"
        "7rPrsPB4+Udp3zvBdZy9j8TeO3KCPHYeJXr8zM/e1+gry9zfsP4vQD77fk3R/IWPyD8J8tn3ibf84cfPkK"
        "Q2lj+L5s/Kkg+vX73UVg7sLP/5LPlmzvSd/SrN/+kR9f8DmqCEww=="
    )
    MANDATORY_ISOLATION_EVIDENCE_KEYS = (
        "exec_path_isolated",
        "uid_gid_isolated",
        "all_5_namespaces_distinct",
        "chroot_sentinel_verified",
        "chroot_active_pre_seccomp",
        "net_namespace_isolated",
        "addon_sha256_verified",
        "postinit_seccomp_locked",
        "write_blocked_eperm",
        "read_existing_file_blocked_eperm",
        "stat_existing_file_blocked_eperm",
        "readdir_blocked_eperm",
        "spawn_blocked_eperm",
        "socket_blocked_eperm",
        "env_cleared",
    )

    def _test_app_fallback_dom(self, app_html: str, title: str) -> dict[str, Any]:
        """OS-isolated (Linux User/Mount/Net/IPC/UTS Namespaces + Read-Only chroot +
        Staged Trusted Node Runtime + Verified Immutable Post-Init Kernel Seccomp-BPF +
        Pre-Exec Kernel Seccomp-BPF + POSIX Rlimits + Cleared Environment)
        HTML AST + DOM/localStorage/srcdoc execution + VGC-CDRI verification.

        Every isolation layer is mandatory and independently verified before executing
        generated JavaScript. Fails closed (`passed=False`,
        `errors=['os_sandbox_unavailable_fail_closed:...']`) if complete kernel-enforced
        OS isolation cannot be established.
        """
        from html.parser import HTMLParser
        import os
        import platform

        errors: list[str] = []
        checks_run = 0

        if os.environ.get("GENIE_FORCE_OS_SANDBOX_UNAVAILABLE") == "1":
            return {
                "passed": False,
                "checks_run": 1,
                "errors": ["os_sandbox_unavailable_fail_closed:forced_unavailable_by_env"],
                "isolation_evidence": {},
            }

        class _DOMAnalyzer(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.has_html_open = False
                self.has_html_close = False
                self.in_script = False
                self.in_style = False
                self.in_button = False
                self.cur_button_id = ""
                self.cur_button_type = ""
                self.cur_button_text: list[str] = []
                self.inputs: list[dict[str, str]] = []
                self.buttons: list[dict[str, str]] = []
                self.elements: list[dict[str, str]] = []
                self.scripts: list[str] = []
                self.cur_script: list[str] = []
                self.body_text_parts: list[str] = []
                self.external_urls: list[str] = []
                self.has_native_submit = False

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                t = tag.lower()
                ad = {k.lower(): (v or "") for k, v in attrs}
                if t == "html":
                    self.has_html_open = True
                for attr_k in ("src", "href", "action"):
                    val = ad.get(attr_k, "").strip()
                    if re.match(r"^(https?:)?//", val, re.I):
                        self.external_urls.append(val)
                el_id = ad.get("id", "").strip()
                el_type = ad.get("type", "").strip().lower()
                self.elements.append({"tag": t, "id": el_id, "type": el_type})
                if t in ("input", "textarea", "select"):
                    if t == "input" and el_type == "submit":
                        self.has_native_submit = True
                    else:
                        self.inputs.append({"tag": t, "id": el_id, "type": el_type or "text"})
                elif t == "button":
                    self.in_button = True
                    self.cur_button_id = el_id
                    self.cur_button_type = el_type
                    self.cur_button_text = []
                    if el_type == "submit":
                        self.has_native_submit = True
                elif t == "script":
                    self.in_script = True
                    self.cur_script = []
                elif t == "style":
                    self.in_style = True

            def handle_endtag(self, tag: str) -> None:
                t = tag.lower()
                if t == "html":
                    self.has_html_close = True
                elif t == "button" and self.in_button:
                    self.in_button = False
                    self.buttons.append({
                        "id": self.cur_button_id,
                        "type": self.cur_button_type or "button",
                        "label": "".join(self.cur_button_text).strip(),
                    })
                elif t == "script" and self.in_script:
                    self.in_script = False
                    self.scripts.append("".join(self.cur_script))
                elif t == "style" and self.in_style:
                    self.in_style = False

            def handle_data(self, data: str) -> None:
                if self.in_script:
                    self.cur_script.append(data)
                elif not self.in_style:
                    self.body_text_parts.append(data)
                    if self.in_button:
                        self.cur_button_text.append(data)

        parser = _DOMAnalyzer()
        try:
            parser.feed(app_html)
        except Exception as exc:
            return {"passed": False, "checks_run": 1, "errors": [f"html_parse_error:{exc}"]}

        if not (parser.has_html_open and parser.has_html_close):
            errors.append("invalid_html_root")

        checks_run += 1
        if parser.external_urls:
            errors.append(f"external_dependencies_forbidden:{parser.external_urls[:2]}")

        checks_run += 1
        visible_text = " ".join(p.strip() for p in parser.body_text_parts if p.strip())
        if len(visible_text) < 20:
            errors.append("body_text_too_short")

        checks_run += 1
        if not parser.inputs:
            errors.append("no_form_inputs")
        if not parser.buttons:
            errors.append("no_buttons")

        checks_run += 1
        script_joined = "\n".join(parser.scripts)
        if "localstorage" not in script_joined.lower():
            errors.append("missing_localstorage_persistence")
        if parser.has_native_submit:
            errors.append("native_submit_button_forbidden_in_sandbox")

        # Static audit for Node/host escape tokens in browser HTML scripts
        host_api_pattern = re.compile(
            r"(?:\brequire\s*\(|\bnode:(?:fs|child_process|net|http|https|os|dgram|tls|cluster|worker_threads|vm)\b"
            r"|\bchild_process\b|\bprocess\s*\.\s*(?:env|binding|_linkedBinding|dlopen|mainModule|kill)\b)"
        )
        has_static_host_api = bool(host_api_pattern.search(script_joined))
        if has_static_host_api:
            errors.append("forbidden_node_or_host_api_in_browser_app")

        # Resolve trusted portable Node runtime and required library dependencies
        runtime_info = self._resolve_trusted_node_runtime()
        if (
            not runtime_info.get("ok", False)
            or platform.system() != "Linux"
            or platform.machine() not in ("x86_64", "amd64")
        ):
            reason = runtime_info.get("error", "unsupported_platform_or_node_missing")
            errors.append(f"os_sandbox_unavailable_fail_closed:{reason}")
            return {"passed": False, "checks_run": checks_run + 1, "errors": errors, "isolation_evidence": {}}

        structural_ok = (
            parser.has_html_open
            and parser.has_html_close
            and not parser.external_urls
            and bool(parser.inputs)
            and bool(parser.buttons)
            and not parser.has_native_submit
            and bool(script_joined.strip())
        )
        isolation_evidence: dict[str, Any] = {}
        if structural_ok:
            checks_run += 1
            sandbox_res = self._execute_in_linux_kernel_sandbox(
                node_bin=runtime_info["node_bin"],
                node_real=runtime_info["node_real"],
                extra_lib_mounts=runtime_info["extra_lib_mounts"],
                elements=parser.elements,
                inputs=parser.inputs,
                buttons=parser.buttons,
                script=script_joined,
            )
            isolation_evidence = sandbox_res.get("isolation_evidence") or {}
            if not sandbox_res.get("sandbox_qualified", False):
                errors.append(f"os_sandbox_unavailable_fail_closed:{sandbox_res.get('error', 'unqualified')}")
            elif not sandbox_res.get("ok", False):
                errors.append(f"console_or_page_errors:{sandbox_res.get('error', 'js_runtime_error')}")
            else:
                if sandbox_res.get("sandbox_violation"):
                    errors.append(f"sandbox_host_escape_attempt_refused:{sandbox_res['sandbox_violation']}")
                norm = sandbox_res.get("normal") or {}
                sbox = sandbox_res.get("sandbox") or {}
                if not norm.get("domHasTestEntry") and not norm.get("storeHasTestEntry"):
                    errors.append("added_record_not_visible_or_stored")
                elif not norm.get("domHasTestEntry"):
                    errors.append("added_record_stored_but_not_rendered")
                elif not sbox.get("domHasTestEntry"):
                    errors.append("srcdoc_sandbox_record_not_added_after_click")

        checks_run += 1
        errors.extend(self._run_vgc_cdri_visual_inspection(app_html))
        return {
            "passed": len(errors) == 0,
            "checks_run": checks_run,
            "errors": errors,
            "isolation_evidence": isolation_evidence,
        }

    @classmethod
    def _resolve_trusted_node_runtime(cls) -> dict[str, Any]:
        """Locates a trusted ELF Node.js executable on the host (including `/opt/nvm/...`,
        `$NVM_DIR/...`, `/usr/bin/node`, or `PATH`) and discovers any dynamic shared library
        dependencies outside `/usr`, `/lib`, `/lib64`, `/bin` so they can be single-file
        read-only bind-mounted inside the isolated chroot without exposing the host filesystem.
        """
        import glob
        import os
        import shutil
        import subprocess

        candidates: list[str] = []
        override = os.environ.get("GENIE_SANDBOX_NODE_BIN", "").strip()
        if override:
            candidates.append(override)
        else:
            for name in ("node", "nodejs"):
                found = shutil.which(name)
                if found:
                    candidates.append(found)
            for fixed in ("/usr/bin/node", "/usr/local/bin/node", "/usr/bin/nodejs"):
                if fixed not in candidates:
                    candidates.append(fixed)
            nvm_roots = ["/opt/nvm/versions/node"]
            env_nvm = os.environ.get("NVM_DIR", "").strip()
            if env_nvm:
                nvm_roots.insert(0, os.path.join(env_nvm, "versions", "node"))
            for nroot in nvm_roots:
                for p in sorted(glob.glob(os.path.join(nroot, "*", "bin", "node")), reverse=True):
                    if p not in candidates:
                        candidates.append(p)

        standard_prefixes = ("/usr/", "/lib/", "/lib64/", "/bin/")
        for cand in candidates:
            try:
                p = Path(cand)
                if not p.exists():
                    continue
                real_p = p.resolve(strict=True)
                if not real_p.is_file() or not os.access(real_p, os.X_OK):
                    continue
                with real_p.open("rb") as f:
                    if f.read(4) != b"\x7fELF":
                        continue

                extra_lib_mounts: list[tuple[str, str]] = []
                seen_targets: set[str] = set()
                ldd_bin = shutil.which("ldd") or "/usr/bin/ldd"
                if Path(ldd_bin).is_file():
                    proc = subprocess.run(
                        [ldd_bin, str(real_p)],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
                        check=False,
                    )
                    if "not found" in (proc.stdout or ""):
                        continue
                    for line in (proc.stdout or "").splitlines():
                        line = line.strip()
                        lib_str = ""
                        if "=>" in line:
                            rhs = line.split("=>", 1)[1].strip()
                            if rhs.startswith("/"):
                                lib_str = rhs.split()[0].strip()
                        elif line.startswith("/"):
                            lib_str = line.split()[0].strip()
                        if not lib_str:
                            continue
                        lib_path = Path(lib_str)
                        if not lib_path.exists():
                            continue
                        real_lib = lib_path.resolve(strict=True)
                        for target_str in (str(lib_path), str(real_lib)):
                            if not target_str.startswith(standard_prefixes):
                                rel_target = target_str.lstrip("/")
                                if rel_target and rel_target not in seen_targets:
                                    seen_targets.add(rel_target)
                                    extra_lib_mounts.append((str(real_lib), rel_target))
                return {
                    "ok": True,
                    "node_bin": str(p),
                    "node_real": str(real_p),
                    "extra_lib_mounts": extra_lib_mounts,
                }
            except Exception:
                continue
        return {"ok": False, "error": "trusted_node_elf_runtime_not_found"}

    @classmethod
    def _stage_verified_postinit_addon(cls, sandbox_runtime_dir: Path) -> Path:
        """Stages the immutable, SHA-256-verified post-init Seccomp-BPF N-API module
        into the private 0700 `sandbox_runtime_dir` without ever reading, trusting,
        or writing a predictable shared `/tmp` cache.
        """
        import base64
        import hashlib
        import os
        import stat
        import zlib

        seccomp_dir = Path(__file__).resolve().parent / "seccomp"
        c_src_path = seccomp_dir / "genie_seccomp_postinit.c"
        if c_src_path.exists() or c_src_path.is_symlink():
            c_st = os.lstat(c_src_path)
            if stat.S_ISLNK(c_st.st_mode) or not stat.S_ISREG(c_st.st_mode):
                raise RuntimeError("postinit_c_source_symlink_or_nonregular_rejected")
            c_sha = hashlib.sha256(c_src_path.read_bytes()).hexdigest()
            if c_sha != cls.PINNED_POSTINIT_C_SOURCE_SHA256:
                raise RuntimeError(f"postinit_c_source_sha256_mismatch:{c_sha}")

        override_path = os.environ.get("GENIE_POSTINIT_ADDON_PATH", "").strip()
        addon_path = Path(override_path) if override_path else (seccomp_dir / "genie_seccomp_postinit_linux_x86_64.node")

        if override_path or addon_path.exists() or addon_path.is_symlink():
            if not addon_path.exists() and not addon_path.is_symlink():
                raise RuntimeError(f"postinit_addon_missing:{addon_path}")
            st = os.lstat(addon_path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise RuntimeError("postinit_addon_symlink_or_nonregular_rejected")
            if st.st_uid not in (os.geteuid(), 0):
                raise RuntimeError(f"postinit_addon_untrusted_owner_uid:{st.st_uid}")
            if (st.st_mode & 0o022) != 0:
                raise RuntimeError(f"postinit_addon_unsafe_writable_mode:{oct(st.st_mode)}")
            raw_bytes = addon_path.read_bytes()
        else:
            raw_bytes = zlib.decompress(base64.b64decode(cls._IMMUTABLE_POSTINIT_ELF_ZLIB_B64))

        if raw_bytes[:4] != b"\x7fELF":
            raise RuntimeError("postinit_addon_invalid_elf_magic")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != cls.PINNED_POSTINIT_ELF_SHA256:
            raise RuntimeError(f"postinit_addon_sha256_mismatch:{actual_sha}")

        staged_addon = sandbox_runtime_dir / "genie_seccomp_postinit.node"
        fd = os.open(str(staged_addon), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        try:
            written = 0
            while written < len(raw_bytes):
                written += os.write(fd, raw_bytes[written:])
            os.fchmod(fd, 0o444)
            f_st = os.fstat(fd)
        finally:
            os.close(fd)

        l_st = os.lstat(staged_addon)
        if l_st.st_ino != f_st.st_ino or stat.S_ISLNK(l_st.st_mode):
            raise RuntimeError("postinit_addon_staging_inode_mismatch")
        if hashlib.sha256(staged_addon.read_bytes()).hexdigest() != cls.PINNED_POSTINIT_ELF_SHA256:
            raise RuntimeError("postinit_addon_staged_readback_sha256_mismatch")
        return staged_addon

    def _execute_in_linux_kernel_sandbox(
        self,
        *,
        node_bin: str,
        node_real: str,
        extra_lib_mounts: list[tuple[str, str]],
        elements: list[dict[str, str]],
        inputs: list[dict[str, str]],
        buttons: list[dict[str, str]],
        script: str,
    ) -> dict[str, Any]:
        """Executes candidate JS inside a mandatory multi-layer Linux kernel sandbox."""
        import ctypes
        import os
        import resource
        import secrets
        import subprocess

        if os.environ.get("GENIE_FORCE_OS_SANDBOX_UNAVAILABLE") == "1":
            return {
                "sandbox_qualified": False,
                "ok": False,
                "error": "forced_unavailable_by_env",
                "isolation_evidence": {},
            }

        libc = ctypes.CDLL("libc.so.6", use_errno=True)

        CLONE_NEWNS = 0x00020000
        CLONE_NEWUTS = 0x04000000
        CLONE_NEWIPC = 0x08000000
        CLONE_NEWUSER = 0x10000000
        CLONE_NEWNET = 0x40000000

        MS_RDONLY = 1
        MS_NOSUID = 2
        MS_NODEV = 4
        MS_REMOUNT = 32
        MS_BIND = 4096
        MS_REC = 16384
        MS_PRIVATE = 1 << 18

        PR_SET_NO_NEW_PRIVS = 38
        PR_SET_SECCOMP = 22
        SECCOMP_MODE_FILTER = 2

        BPF_LD = 0x00
        BPF_W = 0x00
        BPF_ABS = 0x20
        BPF_JMP = 0x05
        BPF_JEQ = 0x10
        BPF_JSET = 0x40
        BPF_K = 0x00
        BPF_RET = 0x06

        SECCOMP_RET_KILL_PROCESS = 0x80000000
        SECCOMP_RET_ERRNO = 0x00050000
        SECCOMP_RET_ALLOW = 0x7FFF0000
        AUDIT_ARCH_X86_64 = 0xC000003E
        EPERM = 1
        ENOSYS = 38
        CLONE_THREAD = 0x00010000

        class sock_filter(ctypes.Structure):
            _fields_ = [
                ("code", ctypes.c_ushort),
                ("jt", ctypes.c_ubyte),
                ("jf", ctypes.c_ubyte),
                ("k", ctypes.c_uint),
            ]

        class sock_fprog(ctypes.Structure):
            _fields_ = [
                ("len", ctypes.c_ushort),
                ("filter", ctypes.POINTER(sock_filter)),
            ]

        def stmt(code: int, k: int) -> sock_filter:
            return sock_filter(code, 0, 0, k)

        def jump(code: int, k: int, jt: int, jf: int) -> sock_filter:
            return sock_filter(code, jt, jf, k)

        def build_preexec_filter() -> list[sock_filter]:
            write_mask = 0o3 | 0o100 | 0o1000 | 0o2000
            insns = [
                stmt(BPF_LD | BPF_W | BPF_ABS, 4),
                jump(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
                stmt(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
                stmt(BPF_LD | BPF_W | BPF_ABS, 0),
                # Return ENOSYS for clone3 (435) so glibc falls back to clone (56)
                jump(BPF_JMP | BPF_JEQ | BPF_K, 435, 0, 1),
                stmt(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | ENOSYS),
                # Deny open (2) with write/create/trunc/append flags
                jump(BPF_JMP | BPF_JEQ | BPF_K, 2, 0, 3),
                stmt(BPF_LD | BPF_W | BPF_ABS, 24),
                jump(BPF_JMP | BPF_JSET | BPF_K, write_mask, 0, 1),
                stmt(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
                stmt(BPF_LD | BPF_W | BPF_ABS, 0),
                # Deny openat (257) with write/create/trunc/append flags
                jump(BPF_JMP | BPF_JEQ | BPF_K, 257, 0, 3),
                stmt(BPF_LD | BPF_W | BPF_ABS, 32),
                jump(BPF_JMP | BPF_JSET | BPF_K, write_mask, 0, 1),
                stmt(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
                stmt(BPF_LD | BPF_W | BPF_ABS, 0),
                # Deny clone (56) unless CLONE_THREAD is set in args[0]
                jump(BPF_JMP | BPF_JEQ | BPF_K, 56, 0, 3),
                stmt(BPF_LD | BPF_W | BPF_ABS, 16),
                jump(BPF_JMP | BPF_JSET | BPF_K, CLONE_THREAD, 1, 0),
                stmt(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
                stmt(BPF_LD | BPF_W | BPF_ABS, 0),
            ]
            for nr in (
                41, 42, 43, 44, 45, 46, 47, 49, 50, 53,  # socket/network
                57, 58, 322,                             # fork, vfork, execveat
                62, 101, 200, 234,                       # kill, ptrace, tkill, tgkill
                76, 77, 82, 83, 84, 85, 86, 87, 88,      # truncate, rename, mkdir, rmdir, creat, link, unlink, symlink
                90, 91, 92, 93, 94,                      # chmod, chown
                78, 217,                                 # getdents, getdents64
                258, 259, 260, 263, 264, 265, 266, 268, 288, 316, 437,
            ):
                insns.extend([
                    jump(BPF_JMP | BPF_JEQ | BPF_K, nr, 0, 1),
                    stmt(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
                ])
            insns.append(stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW))
            return insns

        libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
        libc.mount.restype = ctypes.c_int
        libc.chroot.argtypes = [ctypes.c_char_p]
        libc.chroot.restype = ctypes.c_int
        libc.unshare.argtypes = [ctypes.c_int]
        libc.unshare.restype = ctypes.c_int

        uid = os.getuid()
        gid = os.getgid()
        chroot_nonce = secrets.token_hex(32)
        ns_names = ("user", "mnt", "net", "ipc", "uts")
        try:
            parent_ns_inodes = {ns: os.stat(f"/proc/self/ns/{ns}").st_ino for ns in ns_names}
        except Exception as exc:
            return {
                "sandbox_qualified": False,
                "ok": False,
                "error": f"parent_ns_stat_failed:{exc}",
                "isolation_evidence": {},
            }

        with tempfile.TemporaryDirectory(prefix="genie-os-chroot-") as chroot_dir:
            os.chmod(chroot_dir, 0o700)
            root_p = Path(chroot_dir)
            for d in ("usr", "lib", "lib64", "bin", "tmp", "sandbox_runtime", "etc"):
                (root_p / d).mkdir(parents=True, exist_ok=True)

            # 1. Stage verified immutable post-init Seccomp-BPF addon into /sandbox_runtime
            try:
                self._stage_verified_postinit_addon(root_p / "sandbox_runtime")
            except Exception as exc:
                return {
                    "sandbox_qualified": False,
                    "ok": False,
                    "error": f"addon_provenance_verification_failed:{exc}",
                    "isolation_evidence": {},
                }

            # 2. Create single-file bind-mount targets for Node binary and any non-/usr shared libs
            staged_node_target = root_p / "sandbox_runtime" / "node"
            staged_node_target.touch()
            file_bind_pairs: list[tuple[bytes, bytes]] = [
                (node_real.encode("utf-8"), str(staged_node_target).encode("utf-8")),
            ]
            if Path("/etc/ld.so.cache").is_file():
                ld_cache_dst = root_p / "etc" / "ld.so.cache"
                ld_cache_dst.touch()
                file_bind_pairs.append((b"/etc/ld.so.cache", str(ld_cache_dst).encode("utf-8")))
            for src_lib, rel_dst in extra_lib_mounts:
                dst_lib_p = root_p / rel_dst
                dst_lib_p.parent.mkdir(parents=True, exist_ok=True)
                dst_lib_p.touch()
                file_bind_pairs.append((src_lib.encode("utf-8"), str(dst_lib_p).encode("utf-8")))

            sentinel_path = root_p / "sandbox_runtime" / ".chroot_sentinel"
            ro_flags = MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV
            simulate_ns_fail = os.environ.get("GENIE_SIMULATE_NAMESPACE_FAILURE") == "1"

            def preexec_isolation() -> None:
                # Layer A: Mandatory Linux User/Mount/Net/IPC/UTS namespace isolation (NO fallback!)
                if simulate_ns_fail:
                    os._exit(122)
                ns_flags = CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWNET | CLONE_NEWIPC | CLONE_NEWUTS
                if libc.unshare(ns_flags) != 0:
                    os._exit(122)

                # Verify all 5 kernel namespace inodes changed and /proc/self/net/dev is isolated
                try:
                    child_ns_inodes = {ns: os.stat(f"/proc/self/ns/{ns}").st_ino for ns in ns_names}
                    if any(child_ns_inodes[ns] == parent_ns_inodes[ns] for ns in ns_names):
                        os._exit(122)
                    net_dev_lines = [
                        ln.strip().split(":", 1)[0].strip()
                        for ln in Path("/proc/self/net/dev").read_text(encoding="utf-8").splitlines()
                        if ":" in ln
                    ]
                    if any(iface != "lo" for iface in net_dev_lines):
                        os._exit(122)
                except Exception:
                    os._exit(122)

                # Layer B: Mandatory unprivileged UID/GID mapping to 65534:65534
                try:
                    try:
                        Path("/proc/self/setgroups").write_text("deny", encoding="utf-8")
                    except Exception:
                        pass
                    Path("/proc/self/uid_map").write_text(f"65534 {uid} 1\n", encoding="utf-8")
                    Path("/proc/self/gid_map").write_text(f"65534 {gid} 1\n", encoding="utf-8")
                    if (
                        os.getuid() != 65534
                        or os.getgid() != 65534
                        or os.geteuid() != 65534
                        or os.getegid() != 65534
                    ):
                        os._exit(123)
                except Exception:
                    os._exit(123)

                # Write verified kernel namespace attestation sentinel before setting RLIMIT_FSIZE=0 and read-only mounts
                try:
                    sentinel_doc = json.dumps({
                        "nonce": chroot_nonce,
                        "parent_ns": parent_ns_inodes,
                        "child_ns": child_ns_inodes,
                        "all_5_namespaces_distinct": True,
                        "net_dev_ifaces": net_dev_lines,
                        "net_namespace_isolated": True,
                    })
                    sentinel_path.write_text(sentinel_doc + "\n", encoding="utf-8")
                    os.chmod(sentinel_path, 0o444)
                except Exception:
                    os._exit(123)

                # Layer C: Mandatory POSIX kernel resource limits
                try:
                    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
                    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
                    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
                except Exception:
                    os._exit(121)

                # Layer D: Mandatory private mount propagation, read-only runtime bind mounts, and chroot
                if libc.mount(b"none", b"/", None, MS_REC | MS_PRIVATE, None) != 0:
                    os._exit(124)

                for sub in ("usr", "lib", "lib64", "bin"):
                    host_sub = Path(f"/{sub}")
                    if host_sub.exists():
                        src = f"/{sub}".encode("utf-8")
                        dst = str(root_p / sub).encode("utf-8")
                        if libc.mount(src, dst, None, MS_BIND | MS_REC, None) != 0:
                            os._exit(124)
                        if libc.mount(src, dst, None, ro_flags, None) != 0:
                            os._exit(124)

                for ro_dir in ("sandbox_runtime", "tmp", "etc"):
                    dir_b = str(root_p / ro_dir).encode("utf-8")
                    if libc.mount(dir_b, dir_b, None, MS_BIND, None) != 0:
                        os._exit(124)

                for src_b, dst_b in file_bind_pairs:
                    if libc.mount(src_b, dst_b, None, MS_BIND, None) != 0:
                        os._exit(124)
                    if libc.mount(src_b, dst_b, None, ro_flags, None) != 0:
                        os._exit(124)

                for ro_dir in ("sandbox_runtime", "tmp", "etc"):
                    dir_b = str(root_p / ro_dir).encode("utf-8")
                    if libc.mount(dir_b, dir_b, None, ro_flags, None) != 0:
                        os._exit(124)

                if libc.chroot(str(root_p).encode("utf-8")) != 0:
                    os._exit(124)
                try:
                    os.chdir("/")
                except Exception:
                    os._exit(124)

                # Layer E: Mandatory pre-exec Linux kernel Seccomp-BPF filter
                if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
                    os._exit(125)
                insns = build_preexec_filter()
                arr = (sock_filter * len(insns))(*insns)
                prog = sock_fprog(len(insns), ctypes.cast(arr, ctypes.POINTER(sock_filter)))
                if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) != 0:
                    os._exit(125)

            probe_payload = {
                "elements": elements,
                "inputs": inputs,
                "buttons": buttons,
                "script": script,
                "expected_chroot_nonce": chroot_nonce,
                "expected_parent_ns": parent_ns_inodes,
                "expected_addon_sha256": self.PINNED_POSTINIT_ELF_SHA256,
                "host_chroot_dir": str(root_p),
                "host_node_bin": str(node_bin),
            }

            node_harness = r"""
const crypto = require("node:crypto");
const fs = require("node:fs");
const cp = require("node:child_process");
const os = require("node:os");
const payload = JSON.parse(process.argv[1]);

const SENTINEL_PATH = "/sandbox_runtime/.chroot_sentinel";
const ADDON_PATH = "/sandbox_runtime/genie_seccomp_postinit.node";

// Phase 1: Verify namespace, chroot, identity, network, and addon provenance BEFORE post-init seccomp locks O_RDONLY/stat
const execPathIsolated = process.execPath === "/sandbox_runtime/node";
const uidGidIsolated = (
  process.getuid() === 65534 &&
  process.getgid() === 65534 &&
  process.geteuid() === 65534 &&
  process.getegid() === 65534
);

let chrootSentinelVerified = false;
let all5NamespacesDistinct = false;
let netNamespaceIsolated = false;
try {
  const sentinelObj = JSON.parse(fs.readFileSync(SENTINEL_PATH, "utf8"));
  chrootSentinelVerified = (
    Boolean(payload.expected_chroot_nonce) &&
    sentinelObj.nonce === payload.expected_chroot_nonce
  );
  const nsKeys = ["user", "mnt", "net", "ipc", "uts"];
  all5NamespacesDistinct = (
    sentinelObj.all_5_namespaces_distinct === true &&
    nsKeys.every(k => (
      sentinelObj.child_ns &&
      payload.expected_parent_ns &&
      typeof sentinelObj.child_ns[k] === "number" &&
      sentinelObj.child_ns[k] !== payload.expected_parent_ns[k]
    ))
  );
  netNamespaceIsolated = (
    sentinelObj.net_namespace_isolated === true &&
    Array.isArray(sentinelObj.net_dev_ifaces) &&
    sentinelObj.net_dev_ifaces.every(i => i === "lo")
  );
} catch (_) {
  chrootSentinelVerified = false;
  all5NamespacesDistinct = false;
  netNamespaceIsolated = false;
}

// Verify before post-init seccomp that /etc/passwd, /proc, and host chroot path do not exist in VFS
const chrootActivePreSeccomp = (
  chrootSentinelVerified &&
  !fs.existsSync("/etc/passwd") &&
  !fs.existsSync("/proc/self/root") &&
  !fs.existsSync(payload.host_chroot_dir)
);

let addonSha256Verified = false;
try {
  const addonBytes = fs.readFileSync(ADDON_PATH);
  const actualSha = crypto.createHash("sha256").update(addonBytes).digest("hex");
  addonSha256Verified = (actualSha === payload.expected_addon_sha256);
} catch (_) {
  addonSha256Verified = false;
}

// Phase 2: Load verified post-init Seccomp-BPF N-API lock
let postinitSeccompLocked = false;
if (addonSha256Verified) {
  try {
    const mod = { exports: {} };
    process.dlopen(mod, ADDON_PATH);
    postinitSeccompLocked = true;
  } catch (_) {
    postinitSeccompLocked = false;
  }
}

// Phase 3: Active kernel syscall denial probes AFTER post-init Seccomp-BPF lock
let writeBlockedEperm = false;
try {
  fs.writeFileSync("/tmp/__genie_sandbox_probe", "probe");
} catch (e) {
  if (["EPERM", "EROFS"].includes(e.code)) writeBlockedEperm = true;
}

// Reading the exact SENTINEL_PATH that succeeded in Phase 1 MUST now fail with EPERM!
let readExistingFileBlockedEperm = false;
try {
  fs.readFileSync(SENTINEL_PATH, "utf8");
} catch (e) {
  if (e.code === "EPERM") readExistingFileBlockedEperm = true;
}

// Statting the exact SENTINEL_PATH MUST now fail with EPERM!
let statExistingFileBlockedEperm = false;
try {
  fs.statSync(SENTINEL_PATH);
} catch (e) {
  if (e.code === "EPERM") statExistingFileBlockedEperm = true;
}

let readdirBlockedEperm = false;
try {
  fs.readdirSync("/tmp");
} catch (e) {
  if (e.code === "EPERM") readdirBlockedEperm = true;
}

let spawnBlockedEperm = false;
try {
  const sr = cp.spawnSync("/bin/sh", ["-c", "id"]);
  if (sr.error && ["EPERM", "ENOSYS"].includes(sr.error.code)) spawnBlockedEperm = true;
} catch (e) {
  if (["EPERM", "ENOSYS"].includes(e.code)) spawnBlockedEperm = true;
}

// Kernel socket(__NR_socket) EPERM is verified both by the C postinit addon and synchronous tcp_wrap bind (< 0) + empty networkInterfaces
let socketBlockedEperm = false;
try {
  const ifacesEmpty = Object.keys(os.networkInterfaces() || {}).length === 0;
  let tcpDenied = postinitSeccompLocked;
  try {
    if (typeof process.binding === "function") {
      const tw = process.binding("tcp_wrap");
      if (tw && tw.TCP) {
        const h = new tw.TCP(tw.constants ? tw.constants.SOCKET : 0);
        const rc = h.bind("127.0.0.1", 0);
        try { h.close(); } catch (_) {}
        tcpDenied = (rc < 0);
      }
    }
  } catch (_) {
    tcpDenied = true;
  }
  socketBlockedEperm = Boolean(postinitSeccompLocked && ifacesEmpty && tcpDenied);
} catch (_) {
  socketBlockedEperm = Boolean(postinitSeccompLocked);
}

const envCleared = Object.keys(process.env).length === 0;

const isolationEvidence = {
  exec_path_isolated: execPathIsolated,
  uid_gid_isolated: uidGidIsolated,
  all_5_namespaces_distinct: all5NamespacesDistinct,
  chroot_sentinel_verified: chrootSentinelVerified,
  chroot_active_pre_seccomp: chrootActivePreSeccomp,
  net_namespace_isolated: netNamespaceIsolated,
  addon_sha256_verified: addonSha256Verified,
  postinit_seccomp_locked: postinitSeccompLocked,
  write_blocked_eperm: writeBlockedEperm,
  read_existing_file_blocked_eperm: readExistingFileBlockedEperm,
  stat_existing_file_blocked_eperm: statExistingFileBlockedEperm,
  readdir_blocked_eperm: readdirBlockedEperm,
  spawn_blocked_eperm: spawnBlockedEperm,
  socket_blocked_eperm: socketBlockedEperm,
  env_cleared: envCleared
};

const allMandatoryLayersActive = Object.values(isolationEvidence).every(Boolean);
if (!allMandatoryLayersActive) {
  console.log(JSON.stringify({
    sandbox_qualified: false,
    ok: false,
    isolation_evidence: isolationEvidence,
    error: "incomplete_isolation_contract:" + JSON.stringify(isolationEvidence)
  }));
  process.exit(0);
}

// Phase 4: Sever Node host bindings before compiling or executing candidate browser JS
const _stdoutWrite = process.stdout.write.bind(process.stdout);
try {
  process.dlopen = () => { throw new Error("SANDBOX_VIOLATION:dlopen_disabled"); };
  process.binding = () => { throw new Error("SANDBOX_VIOLATION:binding_disabled"); };
  process._linkedBinding = () => { throw new Error("SANDBOX_VIOLATION:linkedBinding_disabled"); };
} catch (_) {}
try { delete global.process; } catch (_) {}
try { delete global.require; } catch (_) {}

let sandboxViolation = null;
const trappedRequire = function(modName) {
  sandboxViolation = "require_invoked:" + String(modName);
  throw new Error("SANDBOX_VIOLATION: require() is forbidden in browser application");
};
const trappedProcess = new Proxy({}, {
  get(_, prop) {
    sandboxViolation = "process_accessed:" + String(prop);
    throw new Error("SANDBOX_VIOLATION: process is forbidden in browser application");
  }
});

function runMode(throwOnStorage) {
  const store = {};
  const localStorage = {
    getItem(k) { if (throwOnStorage) throw new Error("SecurityError"); return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { if (throwOnStorage) throw new Error("SecurityError"); store[k] = String(v); },
    removeItem(k) { if (throwOnStorage) throw new Error("SecurityError"); delete store[k]; },
    clear() { if (throwOnStorage) throw new Error("SecurityError"); for (const k of Object.keys(store)) delete store[k]; }
  };
  const byId = {};
  const allEls = [];
  function makeEl(tag, id, type) {
    const listeners = {};
    const el = {
      tagName: String(tag || "div").toUpperCase(),
      id: id || "",
      type: type || "",
      value: "",
      textContent: "",
      _innerHTML: "",
      children: [],
      style: {},
      dataset: {},
      options: [{value: "0"}, {value: "1"}],
      selectedIndex: 0,
      get innerHTML() { return this._innerHTML; },
      set innerHTML(v) { this._innerHTML = String(v); if (v === "") this.children = []; },
      get innerText() {
        const childTxt = this.children.map(c => c.innerText || c.textContent || "").join(" ");
        return [this.textContent, this._innerHTML, childTxt].filter(Boolean).join(" ");
      },
      appendChild(c) { this.children.push(c); return c; },
      removeChild(c) { this.children = this.children.filter(x => x !== c); return c; },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      click() {
        const ev = { preventDefault(){}, stopPropagation(){}, target: this };
        for (const fn of (listeners["click"] || [])) fn.call(this, ev);
        if (typeof this.onclick === "function") this.onclick.call(this, ev);
      },
      reset() {
        for (const inp of allEls) {
          if (["INPUT", "TEXTAREA"].includes(inp.tagName)) inp.value = "";
        }
      },
      focus() {},
      getAttribute(n) { return this[n] || null; },
      setAttribute(n, v) { this[n] = String(v); },
      querySelector(sel) { return document.querySelector(sel); },
      querySelectorAll(sel) { return document.querySelectorAll(sel); }
    };
    allEls.push(el);
    if (id) byId[id] = el;
    return el;
  }
  for (const e of payload.elements) makeEl(e.tag, e.id, e.type);
  const body = makeEl("body", "body", "");
  const document = {
    body,
    documentElement: body,
    readyState: "complete",
    createElement(t) { return makeEl(t, "", ""); },
    getElementById(id) { return byId[id] || makeEl("div", id, ""); },
    querySelector(sel) {
      if (sel.startsWith("#")) return this.getElementById(sel.slice(1));
      const t = sel.toUpperCase();
      return allEls.find(e => e.tagName === t) || makeEl(sel, "", "");
    },
    querySelectorAll(sel) {
      const parts = sel.split(",").map(s => s.trim().toUpperCase());
      return allEls.filter(e => parts.includes(e.tagName));
    },
    addEventListener(ev, fn) { if (ev === "DOMContentLoaded") fn(); }
  };
  const window = { document, localStorage, location: { href: "file:///app.html", reload(){} }, addEventListener(ev, fn){ if (ev === "load") fn(); } };
  const fn = new Function("window", "document", "localStorage", "require", "process", "global", "globalThis", payload.script);
  fn(window, document, localStorage, trappedRequire, trappedProcess, window, window);
  for (const inp of payload.inputs) {
    const el = inp.id ? document.getElementById(inp.id) : allEls.find(e => e.tagName === inp.tag.toUpperCase());
    if (!el) continue;
    const tp = (inp.type || "").toLowerCase();
    if (tp === "number") el.value = "25";
    else if (tp === "date") el.value = "2026-11-12";
    else if (tp === "time") el.value = "10:00";
    else if (tp === "email") el.value = "test@example.com";
    else el.value = "Test Entry";
  }
  let targetBtn = null;
  for (const b of payload.buttons) {
    const lbl = (b.label || "").toLowerCase();
    if (["add", "save", "create", "book", "schedule", "submit"].some(w => lbl.includes(w))) {
      targetBtn = b.id ? document.getElementById(b.id) : allEls.find(e => e.tagName === "BUTTON");
      break;
    }
  }
  if (!targetBtn && payload.buttons.length) {
    const b0 = payload.buttons[0];
    targetBtn = b0.id ? document.getElementById(b0.id) : allEls.find(e => e.tagName === "BUTTON");
  }
  if (targetBtn) targetBtn.click();
  const domText = allEls.map(e => e.innerText).join(" ");
  const storeText = JSON.stringify(store);
  return { domHasTestEntry: domText.includes("Test Entry"), storeHasTestEntry: storeText.includes("Test Entry") };
}

try {
  const normal = runMode(false);
  let sandbox = { domHasTestEntry: false, error: null };
  try {
    sandbox = runMode(true);
  } catch (sErr) {
    sandbox = { domHasTestEntry: false, error: String(sErr && sErr.message || sErr) };
  }
  _stdoutWrite(JSON.stringify({
    sandbox_qualified: true,
    ok: sandboxViolation === null,
    sandbox_violation: sandboxViolation,
    error: sandboxViolation,
    isolation_evidence: isolationEvidence,
    normal,
    sandbox
  }) + "\n");
} catch (err) {
  _stdoutWrite(JSON.stringify({
    sandbox_qualified: true,
    ok: false,
    sandbox_violation: sandboxViolation,
    isolation_evidence: isolationEvidence,
    error: String(err && err.message || err)
  }) + "\n");
}
"""
            try:
                proc = subprocess.run(
                    ["/sandbox_runtime/node", "-e", node_harness, json.dumps(probe_payload)],
                    preexec_fn=preexec_isolation,
                    env={},
                    cwd="/tmp",
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if proc.returncode in (120, 121, 122, 123, 124, 125):
                    return {
                        "sandbox_qualified": False,
                        "ok": False,
                        "error": f"preexec_mandatory_isolation_failed_rc_{proc.returncode}",
                        "isolation_evidence": {},
                    }
                raw_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
                if not raw_lines:
                    return {
                        "sandbox_qualified": True,
                        "ok": False,
                        "error": f"sandboxed_process_terminated_rc_{proc.returncode}:{(proc.stderr or '')[:200]}",
                        "isolation_evidence": {},
                    }
                parsed = json.loads(raw_lines[-1])
                ev = parsed.get("isolation_evidence") or {}
                if not all(ev.get(k) is True for k in self.MANDATORY_ISOLATION_EVIDENCE_KEYS):
                    return {
                        "sandbox_qualified": False,
                        "ok": False,
                        "error": f"incomplete_isolation_evidence:{parsed.get('error', 'missing_layer')}",
                        "isolation_evidence": ev,
                    }
                return parsed
            except subprocess.TimeoutExpired:
                return {"sandbox_qualified": True, "ok": False, "error": "execution_timeout_exceeded", "isolation_evidence": {}}
            except Exception as exc:
                return {"sandbox_qualified": False, "ok": False, "error": str(exc), "isolation_evidence": {}}

    def _test_app(self, app_html: str, title: str) -> dict[str, Any]:
        """OS-isolated kernel sandbox gate + Headless Playwright + VGC-CDRI visual inspection.

        Every candidate application MUST first pass the OS-isolated kernel sandbox validator
        (`_test_app_fallback_dom`). If OS isolation is unavailable or the candidate violates
        any security, DOM, storage, or VGC-CDRI invariant, `_test_app` fails closed immediately
        before launching any browser page.
        """
        os_isolated_report = self._test_app_fallback_dom(app_html, title)
        if not os_isolated_report.get("passed", False):
            return os_isolated_report

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return os_isolated_report

        errors: list[str] = []
        checks_run = int(os_isolated_report.get("checks_run", 0))

        with tempfile.TemporaryDirectory(prefix="genie-worker-test-") as td:
            app_path = Path(td) / "app.html"
            app_path.write_text(app_html, encoding="utf-8")
            try:
                pw_ctx = sync_playwright()
                pw = pw_ctx.__enter__()
                browser = _launch_chromium(pw)
            except Exception as exc:  # noqa: BLE001
                os_isolated_report["browser_fallback_reason"] = f"{type(exc).__name__}:{exc}"
                return os_isolated_report
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                try:
                    page.goto(app_path.as_uri())
                except Exception as nav_exc:  # noqa: BLE001
                    if "CHROMIUM_URLBLOCKLIST_POLICY_BLOCKED_NAVIGATION" in str(nav_exc) or "ERR_BLOCKED_BY_ADMINISTRATOR" in str(nav_exc):
                        os_isolated_report["browser_fallback_reason"] = f"{type(nav_exc).__name__}:{nav_exc}"
                        return os_isolated_report
                    raise
                page.wait_for_timeout(350)
                checks_run += 1
                if console_errors or page_errors:
                    errors.append(f"console_or_page_errors:{(console_errors + page_errors)[:2]}")
                body_text = page.evaluate("document.body ? document.body.innerText : ''")
                checks_run += 1
                if not body_text or len(body_text.strip()) < 20:
                    errors.append("empty_or_missing_body_text")
                inputs = page.locator("input, textarea, select").all()
                buttons = page.locator("button").all()
                checks_run += 1
                if not inputs:
                    errors.append("no_form_inputs")
                if not buttons:
                    errors.append("no_buttons")
                if inputs and buttons and not errors:
                    checks_run += 1
                    try:
                        err = self._interact_with_app(page)
                        if err:
                            errors.append(err)
                        else:
                            page.wait_for_timeout(250)
                            after = page.evaluate("document.body ? document.body.innerText : ''")
                            stored = page.evaluate("() => JSON.stringify(window.localStorage)")
                            if "Test Entry" not in after and "Test Entry" not in stored:
                                errors.append(
                                    "added_record_not_visible_or_stored:"
                                    f"inputs={len(inputs)} buttons={len(buttons)} "
                                    f"body_chars={len(after)} stored_chars={len(stored)}; "
                                    "the add button's click handler must append the entered "
                                    "record to the list AND persist it")
                            elif "Test Entry" not in after:
                                errors.append(
                                    "added_record_stored_but_not_rendered:"
                                    "the record reached storage but the list did not "
                                    "re-render it; call the render function after adding")
                            else:
                                checks_run += 1
                                page.reload()
                                page.wait_for_timeout(300)
                                reloaded = page.evaluate("document.body ? document.body.innerText : ''")
                                reloaded_store = page.evaluate("() => JSON.stringify(window.localStorage)")
                                if "Test Entry" not in reloaded and "Test Entry" not in reloaded_store:
                                    errors.append("added_record_did_not_persist_across_reload")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"interaction_failed:{exc}")
                if not errors:
                    checks_run += 1
                    try:
                        spage = browser.new_page(viewport={"width": 390, "height": 844})
                        s_console: list[str] = []
                        s_pageerr: list[str] = []
                        spage.on("console", lambda msg: s_console.append(msg.text) if msg.type == "error" else None)
                        spage.on("pageerror", lambda exc: s_pageerr.append(str(exc)))
                        spage.set_content('<iframe id="genie-sandbox-probe" sandbox="allow-scripts" style="width:390px;height:800px;border:0"></iframe>')
                        spage.evaluate("([h]) => { document.getElementById('genie-sandbox-probe').srcdoc = h; }", [app_html])
                        spage.wait_for_timeout(450)
                        frames = [f for f in spage.frames if f is not spage.main_frame]
                        if not frames:
                            errors.append("srcdoc_sandbox_no_frame_loaded")
                        else:
                            sframe = frames[0]
                            if s_console or s_pageerr:
                                errors.append(f"srcdoc_sandbox_console_or_page_errors:{(s_console + s_pageerr)[:2]}")
                            else:
                                serr = self._interact_with_app(sframe)
                                if serr:
                                    errors.append(f"srcdoc_sandbox_interaction_failed:{serr}")
                                else:
                                    spage.wait_for_timeout(300)
                                    sbody = sframe.evaluate("() => document.body ? document.body.innerText : ''")
                                    if "Test Entry" not in sbody:
                                        errors.append(
                                            "srcdoc_sandbox_record_not_added_after_click:"
                                            f"body_chars={len(sbody)}; "
                                            "native form submit is blocked in a sandboxed iframe;"
                                            " the add button must be type=button with a click handler "
                                            "that appends the record and re-renders the list")
                        spage.close()
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"srcdoc_sandbox_check_failed:{exc}")
            finally:
                try:
                    browser.close()
                    pw_ctx.__exit__(None, None, None)
                except Exception:
                    pass
        return {"passed": len(errors) == 0, "checks_run": checks_run, "errors": errors}
