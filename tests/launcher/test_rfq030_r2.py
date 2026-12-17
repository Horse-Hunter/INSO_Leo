"""Isolated differential replay. No browser, network, live identities or messages."""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from src.gui.main import _SafeRuntimeLogFilter
from src.launcher import google_quote_update as google
from src.launcher import mail_research_composition as composition
from src.research.cdp_pages import PageTargetCleanupError
from src.research.runtime import ResearchRuntimeConfig
from src.workflow.mail_research import SourceOutcome
from src.workflow.v12_contracts import BusinessState
from src.workflow.v12_faults import V12Fault
from tests.launcher.test_business_mail_fallback import notice
from tests.launcher.test_runtime_safety_notice import NOW, harness


@pytest.mark.parametrize("mode", ["direct", "wrapped", "cleanup"])
def test_guard_to_disk(tmp_path, monkeypatch, mode):
    backend, worker, smtp = harness(tmp_path, monkeypatch)
    path = tmp_path / "runtime.log"
    logger = logging.getLogger("src.launcher.backend")
    handler = logging.FileHandler(path, encoding="utf8")
    handler.addFilter(_SafeRuntimeLogFilter())
    logger.addHandler(handler)
    retained = {"key": ("secret-old", False, False, False)}

    def detach():
        raise RuntimeError("secret-native")

    session = SimpleNamespace(send=lambda *_: {"targetInfo": {"targetId": "secret-new"}}, detach=detach)
    page = SimpleNamespace(is_closed=lambda: False, context=SimpleNamespace(new_cdp_session=lambda _: session))
    if mode != "cleanup":
        monkeypatch.setattr(google, "_google_target_id", lambda _: "secret-new")
    try:
        try:
            google._retain_google_entry("key", {"page": page}, retained)
        except V12Fault as error:
            if mode == "wrapped":
                outer = RuntimeError("secret-wrapper")
                outer.__cause__ = error
                backend._runtime_error(outer)
            else:
                backend._runtime_error(error)
        else:
            pytest.fail("guard did not stop")
    finally:
        logger.removeHandler(handler)
        handler.close()
    lines = path.read_text(encoding="utf8")
    assert "stage=google-quote-update-" in lines and "secret-" not in lines
    assert "GOOGLE_TAB_IDENTITY_UNCONFIRMED" in lines
    if mode == "cleanup":
        assert "RuntimeError" in lines
    else:
        assert retained["key"] == ("secret-old", True, False, False)
    assert worker.run_due(now=NOW) == 1
    assert "Google 表格标签页身份无法确认" in smtp.message["Subject"]
    assert worker.run_due(now=NOW) == 0


@pytest.mark.parametrize("mode", [
    "mixed", "deadline", "SENT", "UNKNOWN", "SUPPRESSED", "SENDING", "RETRYABLE_FAILURE",
    "manual", "stop", "quotation", "tp", "cleanup", "protected", "outage", "window",
    "write_pending", "excluded", "swallowed", "translated", "cancel_cleanup",
])
def test_original_wait_and_worker(tmp_path, monkeypatch, mode):
    replay(tmp_path, monkeypatch, mode)


def replay(tmp_path, monkeypatch, mode):
    """Pass 'legacy' only when executing this file against the pre-RFQ tree."""
    with notice(tmp_path, "important", monkeypatch, "ineligible") as n, ThreadPoolExecutor(1) as pool:
        b = n.backend
        start = n.clock[0]
        config = ResearchRuntimeConfig(tmp_path / "unused", None, None)
        b._mail_research_prepared = ({"spreadsheet_id": "fake"}, config, n.queue, n.service.store, n.ledger)
        monkeypatch.setattr(composition, "verify_prepared_configuration", lambda _: None)
        entered, release, cleaned = Event(), Event(), Event()
        spans = []

        class Session:
            def __init__(self, rc, admission):
                self.admission = admission
                assert admission._parent is b._page_admission

            def __enter__(self):
                self.admission.require_open()
                return self

            def __exit__(self, *args):
                cleaned.set()
                if mode in {"cleanup", "cancel_cleanup"}:
                    failure = PageTargetCleanupError((RuntimeError(),))
                    self.admission.invalidate(failure)
                    raise failure

            def read_source(self, key, source, order, reference, fx):
                self.read_checkpoint()
                item, stock = n.service.source_reader(key, source, order, reference, fx)
                entered.set()
                assert release.wait(5)
                if mode in {"swallowed", "translated", "cancel_cleanup"}:
                    # Emulate an adapter probing the target after initial admission.
                    from src.launcher.research_budget import ResearchDeferred
                    n.clock[0] = start + timedelta(seconds=121)
                    try:
                        self.read_checkpoint()
                    except ResearchDeferred as exc:
                        if mode == "translated":
                            raise RuntimeError("BROWSER_FAILURE") from exc
                        unavailable = SourceOutcome.SOURCE_UNAVAILABLE
                        return type(item)(source, unavailable, replace(item.evidence, outcome=unavailable)), None
                    pytest.fail("target creation should have been deferred")
                begin = (n.clock[0]-start).total_seconds()
                n.clock[0] += timedelta(seconds=5.75)
                spans.append((source.value, begin, begin+5.75))
                if mode == "outage" or source.value in {"inso", "bom.ai"}:
                    outcome = (SourceOutcome.NO_VALID_PRICE if source.value == "bom.ai" and mode != "outage"
                               else SourceOutcome.SOURCE_UNAVAILABLE)
                    item = type(item)(source, outcome, replace(item.evidence, outcome=outcome))
                return item, stock

        monkeypatch.setattr(composition, "DetailedReadSession", Session)
        service = composition.build_mail_research(b)
        service.clock, service.fx_provider = n.service.clock, n.service.fx_provider
        b._mail_research_service = service
        b._stop.clear()
        b._poll_idle.clear()
        b._module_contexts = ["inquiry"]
        document = ("https", "docs.google.com", "/spreadsheets/d/synthetic")
        b._page_admission.hold_document(document, "foreign")
        prior_hold = b._page_admission.document_hold(document)
        result, writes = complete_saved(n, mode, start)
        if mode == "protected":
            monkeypatch.setattr(b._purchase_completion, "process", lambda *a, **kw: False)
        for method in ("_observe_stage", "_seen", "_run_notifications", "_invalidate_order_view", "_refresh", "_notify"):
            monkeypatch.setattr(b, method, lambda *a, **kw: None)
        b._complete_inquiry(result)
        assert result.business_state is BusinessState.PURCHASE_RECORDED
        assert n.ledger.business_state(n.iid) is (BusinessState.STATUS_WRITE_PENDING
            if mode == "write_pending" else BusinessState.PURCHASE_RECORDED)
        assert len(writes) == (0 if mode in {"excluded", "protected"} else 1)
        assert b._active_inso_inquiry is None
        if mode in {"write_pending", "excluded"}:
            assert not b._row_loan_ready
        assert n.worker().run_due(now=start) == 0
        futures = []

        def due(**kwargs):
            if futures:
                b._stop.set()
                return None
            n.clock[0] = start + timedelta(seconds=119 if mode == "deadline" else 40)
            if mode in {"SENDING", "RETRYABLE_FAILURE"}:
                with service.store.connect() as db:
                    db.execute("UPDATE workflow_v12_notification_recipients SET outcome=?", (mode,))
            futures.append(pool.submit(service.run_one))
            if mode in {"legacy", "protected", "write_pending", "excluded"}:
                assert not futures[0].result(5)
                b._stop.set()
                return None
            assert entered.wait(5)
            assert service.store.claim(n.clock[0]) is None
            if mode in {"quotation", "tp"}:
                return mode
            if mode == "window":
                b._stop.set()
                return None
            if mode == "manual":
                b._manual_request = object()
            if mode == "stop":
                b._stop.set()
            if mode in {"SENT", "SUPPRESSED", "UNKNOWN"}:
                with service.store.connect() as db:
                    db.execute("UPDATE workflow_v12_notification_recipients SET outcome=?", (mode,))
            release.set()
            futures[0].result(5)
            b._stop.set()
            return None

        def nested(module, **kwargs):
            assert module == mode and not cleaned.is_set()
            assert not service.admit_important()
            release.set()
            futures[0].result(5)
            b._stop.set()

        monkeypatch.setattr(b, "_run_independent_job_scoped", nested)
        b._module_runtime = SimpleNamespace(yield_module_resource=lambda _: None, claim_due_module=due,
                                            module_resource_failed=False, resume_module_resource=lambda _: None)
        b._module_execute = lambda _: None
        try:
            with b._background_research_budget.foreground():
                assert not service.run_one()
                b._wait_between_rows(120)
        finally:
            release.set()
            b._module_runtime = b._module_execute = b._manual_request = None
        futures[0].result(5)
        assert b._page_admission.document_hold(document) == prior_hold and prior_hold
        if mode == "legacy":
            assert not spans
            b._stop.clear()
            n.clock[0] = start + timedelta(seconds=75)
            assert n.worker().run_due(now=n.clock[0]) == 0
            n.clock[0] = start + timedelta(seconds=122)
            assert n.worker().run_due(now=n.clock[0]) == 2
            with service.store.connect() as db:
                kinds = [json.loads(r[0])["notification_content"]["kind"] for r in db.execute(
                    "SELECT payload_json FROM workflow_v12_events WHERE event_type='NOTIFICATION_DELIVERY_SUCCEEDED'")]
            assert kinds == ["basic", "basic"]
            print(json.dumps({"mode": mode, "spans": spans, "kinds": kinds}))
            return
        assert not service.admit_important()
        if mode in {"write_pending", "excluded"}:
            assert not spans and not n.reads
            return
        if mode in {"swallowed", "translated", "cancel_cleanup"}:
            job = service.store.get(n.reads[0][0])
            assert cleaned.is_set() and len(n.reads) == 1
            assert "ic.net" not in json.loads(job["progress"]) and not job["report"]
            assert job["state"] == ("BLOCKED" if mode == "cancel_cleanup" else "PENDING")
            assert service.store.resource_blocked() == (mode == "cancel_cleanup")
            return
        assert len(spans) == (6 if mode in {"mixed", "SENDING", "RETRYABLE_FAILURE", "outage"}
                              else 0 if mode == "protected" else 1)
        if mode != "protected":
            assert cleaned.is_set()
        if mode == "cleanup":
            assert service.store.resource_blocked()
        if mode in {"deadline", "SENT", "UNKNOWN", "SUPPRESSED", "tp", "quotation", "window", "manual", "stop"}:
            assert "ic.net" in json.loads(service.store.get(n.reads[0][0])["progress"])
        if mode in {"mixed", "deadline", "outage"}:
            b._stop.clear()
            n.clock[0] = start + timedelta(seconds=75 if mode == "mixed" else 125)
            assert n.worker().run_due(now=n.clock[0]) == 2
            with service.store.connect() as db:
                kinds = [json.loads(r[0])["notification_content"]["kind"] for r in db.execute(
                    "SELECT payload_json FROM workflow_v12_events WHERE event_type='NOTIFICATION_DELIVERY_SUCCEEDED'")]
            assert kinds == ["detailed" if mode == "mixed" else "basic"] * 2
            for message in n.smtp.messages:
                for fmt in ("plain", "html"):
                    body = message.get_body(preferencelist=(fmt,)).get_content()
                    if mode == "mixed":
                        assert all(name in body for name in ("Findchips", "正能量", "INSO"))
                    else:
                        assert "暂不可用" in body
            assert n.worker().run_due(now=n.clock[0]) == 0
            print(json.dumps({"mode": mode, "spans": spans, "kinds": kinds}))


def complete_saved(n, mode, at):
    from src.launcher.purchase_completion import PurchaseCompletionActions
    from src.sheets import WorksheetRow
    from src.workflow.v12_contracts import (
        EventType,
        PurchaseOutcome,
        ReconciliationOutcome,
        ReconciliationResult,
        WorkflowEvent,
    )
    from src.workflow.v12_store import FakeSaveReconciler

    ledger, key = n.ledger, n.iid
    for outcome in (PurchaseOutcome.PRE_SAVE_READY, PurchaseOutcome.AI_RECOGNIZED):
        ledger.set_purchase_state(key, "synthetic", outcome, at=at)
    ledger.begin_save_dispatch(key, at=at, save_and_send=True)
    ledger.record_submit_click(key, at=at)
    proof = FakeSaveReconciler(ReconciliationResult(
        ReconciliationOutcome.CONFIRMED_SAVED, at, saved_record_ref="rec_"+"a"*32,
        candidate_count=1, authoritative=True, verified_fields=frozenset({"mpn", "submission_time", "new_record"})))
    assert ledger.reconcile_unknown_save(key, proof, at=at) is PurchaseOutcome.SAVED
    ledger.set_business_state(key, BusinessState.PURCHASE_RECORDED,
        WorkflowEvent("confirmed-synthetic-save", key, EventType.PURCHASE_DATA_SAVED, at, "workflow"))
    writes = []

    def write(sheet, row):
        writes.append(row)
        if mode == "write_pending":
            raise RuntimeError("synthetic failed Google status write")
        n.reader.row = WorksheetRow(row, {**n.reader.row.cells, "A": "发给采购"})
        n.refresh()

    n.backend._purchase_completion = PurchaseCompletionActions(
        workflow_store=n.queue, v12_store=ledger, reader=n.reader,
        writer_factory=lambda: SimpleNamespace(write_purchase_status=write),
        automatic_admission=lambda iid, now: iid == key and mode != "excluded")
    return SimpleNamespace(inquiry_id=key, business_state=BusinessState.PURCHASE_RECORDED,
                           purchase_outcome=PurchaseOutcome.SAVED, waiting_reason=None), writes
