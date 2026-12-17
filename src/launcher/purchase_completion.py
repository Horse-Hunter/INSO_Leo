"""Completion side effects, separate from irreversible INSO dispatch."""
import logging
import uuid
from datetime import UTC, datetime
from functools import partial

from src.sheets.purchase_status import (
    purchase_status_satisfied,
    write_purchase_status_safely,
)
from src.workflow.v12_contracts import (
    BusinessState,
    EventType,
    NotificationCommand,
    NotificationKind,
    NotificationRecipient,
    PurchaseOutcome,
    WorkflowEvent,
)

log = logging.getLogger(__name__)

from src.workflow.v12_safety import BrandPolicy, brand_matches
from src.workflow.v13_quotation import expected_source_brand

SOURCE_BRAND_MATCH = partial(brand_matches, policy=BrandPolicy.AI_BRAND_V1)

OWNER = NotificationRecipient("owner", "linan229@qq.com")


class PurchaseCompletionActions:
    def __init__(self, *, workflow_store, v12_store, reader, writer_factory, clock=None, follow_up_store=None, mail_evidence=None, automatic_admission=lambda inquiry_id, at: False, inquiry_ids=None):
        self._automatic_admission = automatic_admission
        self._mail_evidence = mail_evidence
        self.workflow_store = workflow_store
        self.v12_store = v12_store
        self.reader = reader
        self.writer_factory = writer_factory
        self.follow_up_store = follow_up_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._settled_status_ids: set[str] = set()
        self._confirmed_status_result = None
        # RFQ-021-R3 P0-A: a scoped run must not reconcile orders it does not
        # own. ``None`` keeps the historical "every order" behaviour only for
        # the unscoped path.
        self._inquiry_ids = None if inquiry_ids is None else frozenset(inquiry_ids)

    def in_scope(self, inquiry_id) -> bool:
        return self._inquiry_ids is None or inquiry_id in self._inquiry_ids

    def _items(self):
        items = tuple(self.workflow_store.all_items())
        if self._inquiry_ids is None:
            return items
        return tuple(item for item in items if item.inquiry_id in self._inquiry_ids)

    def row_loan_confirmed(self, result):
        """Optional loan only. Page release alone does not prove a status write."""
        key = result.inquiry_id
        if not self.in_scope(key):
            return False
        state = self.v12_store.business_state(key)
        if state is not result.business_state:
            return False
        if state is BusinessState.PURCHASE_RECORDED:
            return (self._confirmed_status_result is result
                    and result.purchase_outcome is PurchaseOutcome.SAVED
                    and self.v12_store.purchase_state(key) is PurchaseOutcome.SAVED)
        if state not in {BusinessState.DUPLICATE_STOPPED, BusinessState.HUMAN_COMPLETED}:
            return False
        if result.purchase_outcome is not None or result.waiting_reason:
            return False
        try:
            self.v12_store.purchase_state(key)
        except KeyError:  # V12Store reports a missing purchase row this way.
            return True
        return False

    def process(self, result, *, at):
        self._confirmed_status_result = None
        if not self.in_scope(result.inquiry_id):
            # Defence in depth: the coordinator is already scoped, but a result
            # from another order must never reach a Google write or a state change.
            log.warning("completion skipped outside the run scope")
            return False
        item = self.workflow_store.get_by_inquiry_id(result.inquiry_id)
        state = self.v12_store.business_state(item.inquiry_id)
        if state is BusinessState.INTERRUPTED_POSSIBLY_SENT:
            # The caller uses False to retain the unresolved INSO surface.
            return False
        if state is BusinessState.STATUS_WRITE_PENDING:
            return True
        if result.purchase_outcome in {PurchaseOutcome.SAVED, PurchaseOutcome.SUBMIT_UNCONFIRMED}:
            if self.v12_store.purchase_state(item.inquiry_id) is not result.purchase_outcome:
                raise ValueError("purchase success is not durable")
            if result.purchase_outcome is PurchaseOutcome.SUBMIT_UNCONFIRMED:
                if not self.v12_store.submit_click_proven(item.inquiry_id):
                    raise ValueError("unconfirmed submit has no durable click proof")
                self.notify(item.inquiry_id, "PURCHASE", "SAVE_OUTCOME_UNKNOWN", at=at)
                self._write_back(item, at=at)
                return False  # Preserve the original surface until the outcome is verified.
            already_known = item.inquiry_id in self._settled_status_ids
            released = self._write_back(item, at=at)
            if (item.inquiry_id == result.inquiry_id and not already_known
                    and item.inquiry_id in self._settled_status_ids):
                self._confirmed_status_result = result
            return released
        if result.business_state is BusinessState.PURCHASE_EXCEPTION:
            code = next((e.reason_code.value for e in reversed(self.v12_store.event_history(item.inquiry_id))
                         if e.reason_code is not None), "PURCHASE_EXCEPTION")
            self.notify(item.inquiry_id, "PURCHASE", code, at=at)
        elif item.status.value in {"FAILED", "MANUAL_REVIEW"} or result.waiting_reason == "RESEARCH_RETRY_WAIT":
            self.notify(item.inquiry_id, "RESEARCH", item.last_error or "RESEARCH_FAILED", at=at)
        elif result.waiting_reason == "DUPLICATE_CONFIRMATION_REQUIRED":
            self.notify(item.inquiry_id, "DUPLICATE_CHECK", "DUPLICATE_LOOKUP_UNAVAILABLE", at=at)
        elif result.business_state in {BusinessState.INVALID_INPUT_SKIPPED, BusinessState.SOURCE_CHANGED}:
            self.notify(item.inquiry_id, "PURCHASE", result.business_state.value, at=at)
        return result.purchase_outcome not in {
            PurchaseOutcome.UNKNOWN_WRITE_OUTCOME, PurchaseOutcome.MANUAL_REVIEW,
            PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED,
        }

    def _write_back(self, item, *, at):
        if not self._automatic_admission(item.inquiry_id, at):
            return True  # local exclusion; never a new failure or mail
        if item.inquiry_id in self._settled_status_ids:
            return True
        try:
            brand = expected_source_brand(item)
            if purchase_status_satisfied(self.reader, item.record_identity, expected_brand=brand, brand_match=SOURCE_BRAND_MATCH):
                changed = False
            else:
                changed = write_purchase_status_safely(self.reader, self.writer_factory(),
                    item.record_identity, expected_brand=brand, brand_match=SOURCE_BRAND_MATCH)
        except Exception as exc:  # noqa: BLE001 - retry only status, never purchase
            self.v12_store.set_business_state(item.inquiry_id, BusinessState.STATUS_WRITE_PENDING,
                WorkflowEvent(f"evt_{uuid.uuid4().hex}", item.inquiry_id,
                    EventType.HUMAN_RESOLUTION_RECORDED, at, "sheets"))
            self.notify(item.inquiry_id, "SHEETS_WRITE_BACK", type(exc).__name__, at=at)
            return True
        # This is outside the status-write exception handler: a failed local
        # ledger is GLOBAL_STOP, not STATUS_WRITE_PENDING or another purchase.
        if changed and self.follow_up_store is not None:
            self.follow_up_store.record_confirmed(item.inquiry_id, confirmed_at=self._clock())
        self._settled_status_ids.add(item.inquiry_id)
        return True

    def retry_saved_statuses(self, *, at):
        for item in self._items():
            try:
                business_state = self.v12_store.business_state(item.inquiry_id)
            except KeyError:
                continue  # No V1.2 state exists to reconcile.
            if business_state is BusinessState.INTERRUPTED_POSSIBLY_SENT:
                continue
            if not self._automatic_admission(item.inquiry_id, at):
                continue
            if (item.status.value == "FAILED" and item.last_error == "NO_MATCHING_PRODUCT"
                    and business_state is BusinessState.RESEARCH_FAILED):
                # Reconcile a still-current unresolved business notice through
                # the original queue; never rerun research or procurement.
                self.notify(item.inquiry_id, "RESEARCH", "NO_MATCHING_PRODUCT", at=at)
                continue
            if item.inquiry_id in self._settled_status_ids:
                continue
            pending = business_state is BusinessState.STATUS_WRITE_PENDING
            try:
                saved = self.v12_store.purchase_state(item.inquiry_id) is PurchaseOutcome.SAVED
            except KeyError:
                continue
            if saved and pending:
                # A held status write never becomes another write or purchase.
                # Only a fresh source proof can resolve its local projection.
                try:
                    satisfied = purchase_status_satisfied(self.reader, item.record_identity,
                        expected_brand=expected_source_brand(item), brand_match=SOURCE_BRAND_MATCH)
                except Exception as exc:  # noqa: BLE001 - failed read retains the existing pending hold
                    log.warning("Pending purchase status remains unresolved (%s)", type(exc).__name__)
                    continue
                if satisfied:
                    self.v12_store.set_business_state(item.inquiry_id, BusinessState.PURCHASE_RECORDED,
                        WorkflowEvent(f"evt_{uuid.uuid4().hex}", item.inquiry_id,
                            EventType.HUMAN_RESOLUTION_RECORDED, at, "sheets"))
                    self._settled_status_ids.add(item.inquiry_id)
            elif saved:
                self._write_back(item, at=at)

    def notify(self, inquiry_id, phase, reason, *, at):
        command_id = f"purchase-exception:{inquiry_id}:{phase}:{reason}"
        recipients = (OWNER,)
        if phase == "RESEARCH" and reason == "NO_MATCHING_PRODUCT":
            recipients += (NotificationRecipient("ops", "shawn@inso-hk.com"),)
            # Old owner-only commands are immutable. Version only this changed payload.
            command_id += ":recipients-v2"
        if self.v12_store.notification_already_created(
            command_id, inquiry_id, NotificationKind.PURCHASE_EXCEPTION, recipients,
        ):
            return
        item = self.workflow_store.get_by_inquiry_id(inquiry_id)
        try:
            outcome = self.v12_store.purchase_state(inquiry_id)
        except KeyError:
            outcome = None
        uncertain = outcome in {
            PurchaseOutcome.SUBMIT_UNCONFIRMED,
            PurchaseOutcome.UNKNOWN_WRITE_OUTCOME, PurchaseOutcome.MANUAL_REVIEW,
            PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED,
        }
        if phase == "RESEARCH" and reason == "NO_MATCHING_PRODUCT" and outcome is None:
            if self._mail_evidence is None:
                return
            import json
            proof = self._mail_evidence(inquiry_id, reason, at=at,
                                        event=command_id, module="inquiry")
            if proof is None:
                return
            body = (f"型号：{item.mpn}\n品牌：{item.brand or '未填写'}\n数量：{item.quantity}\n"
                    "情况：最近一次已记录调研，六来源均未取得有效报价；该单未发采购。\n"
                    f"调研登记时间：{proof['research_recorded_at']}\n"
                    "处理：请人工跟进可用报价并决定后续处理。\n"
                    "未取得报价不代表客户型号填写错误；没有可核实的价格、库存或订单总价。")
            self.v12_store.enqueue_notification(NotificationCommand(
                command_id, inquiry_id, NotificationKind.PURCHASE_EXCEPTION, recipients,
                f"【询价待处理】六来源未取得有效报价：{item.mpn}", body, None, at,
                2, json.dumps(proof, sort_keys=True)))
            return
        if (phase == "PURCHASE" and reason == "AI_RECOGNITION_MISMATCH"
                and outcome is PurchaseOutcome.VALIDATION_FAILED and self._mail_evidence is not None):
            import json
            proof = self._mail_evidence(inquiry_id, reason, at=at, event=command_id, module="inquiry")
            if proof is not None:
                self.v12_store.enqueue_notification(NotificationCommand(
                    command_id, inquiry_id, NotificationKind.PURCHASE_EXCEPTION, (OWNER,),
                    f"【采购待处理】录单校验未通过：{item.mpn}",
                    f"型号：{item.mpn}\n情况：录单校验或操作未完成，未发采购。\n"
                    "请核对保留的录单页面及原订单信息，处理后使用原单手工重跑；不要重复提交。",
                    None, at, 2, json.dumps(proof, sort_keys=True)))
            return
        recipients = (OWNER,)  # Unknown writes retain the original Owner-only protection.
        # Technical errors stay in the local state/alerts. Only a durable unknown
        # external effect can justify this immediate actionable notification.
        if not uncertain or self._mail_evidence is None:
            return
        import json
        reason = "SAVE_OUTCOME_UNKNOWN"
        command_id = f"purchase-unknown:{inquiry_id}"
        proof = self._mail_evidence(inquiry_id, reason, at=at,
                                    event=command_id, module="inquiry")
        if proof is None:
            return
        command = NotificationCommand(command_id, inquiry_id, NotificationKind.PURCHASE_EXCEPTION,
            recipients, f"【需要处理】采购写入待人工核对：{item.mpn}",
            f"型号：{item.mpn}\n情况：写入结果待人工核实，原订单被保护不会自动重做。\n"
            "请核对原INSO记录，尚不能认定本次发送成功或失败；禁止直接重发。",
            None, at, 2, json.dumps(proof, sort_keys=True))
        self.v12_store.observe_incident(command, proof, occurrence=proof["original_event"])
