"""Serial RFQ-006 orchestration; reuse the reviewed read/update engines."""

import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256

from src.sheets import query_quotation_candidates
from src.sheets.brand_write import SheetRecordConflict
from src.sheets.pending import QUOTATION_STATUSES
from src.sheets.quotation_candidates import relocate_quotation_status
from src.sheets.worksheet_schema import worksheet_schema

from .v12_faults import FaultScope, V12Fault
from .v12_store import V12DatabaseError, create_verified_backup
from .v13_quotation import (
    QuotationOutcome,
    RowErrorReason,
    V13QuotationResult,
    V13SourceRowError,
    V13Stopped,
)

log = logging.getLogger(__name__)


def hold_payload_is_effect_uncertain(payload):
    """Any hold that recorded an unknown external effect.

    Unreadable payloads count as protected: a barrier is never released on the
    strength of content we could not parse.
    """
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return True
    marker = data.get("quotation") if isinstance(data, dict) else None
    return isinstance(marker, dict) and marker.get("effect_uncertain") is True


def same_observation(identity_json, observed):
    """Same order/row/snapshot; the mutable source status is not identity."""
    try:
        old_identity = json.loads(identity_json)
        new_identity = asdict(observed)
        if (not isinstance(old_identity, dict)
                or not isinstance(old_identity.get("identifying_snapshot"), dict)):
            raise TypeError("invalid hold identity")
        for item in (old_identity, new_identity):
            snapshot = dict(item["identifying_snapshot"])
            snapshot.pop("status", None)
            item["identifying_snapshot"] = snapshot
    except (TypeError, ValueError, KeyError):
        raise V12Fault(FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE") from None
    return old_identity == new_identity


class V13HoldStore:
    """One additive table in the existing DB; V1.2 user_version is unchanged."""

    def __init__(self, path):
        self.path = path

    def migrate(self):
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                present = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='workflow_v13_holds'"
                ).fetchone()
            if not present:
                create_verified_backup(
                    self.path, self.path.parent / "backups" / "v13-upgrade"
                )
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                # Extend the same mailbox ledger to unbound row/global alerts.
                info = tuple(
                    db.execute("PRAGMA table_info(workflow_v12_notification_commands)")
                )
                if next(row[3] for row in info if row[1] == "inquiry_id"):
                    db.execute("""CREATE TABLE workflow_v13_notification_upgrade (
                        command_id TEXT PRIMARY KEY, inquiry_id TEXT REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
                        kind TEXT NOT NULL, subject TEXT NOT NULL, text_body TEXT NOT NULL,
                        html_body TEXT, created_at TEXT NOT NULL, payload_version INTEGER NOT NULL,
                        review_json TEXT, suppression_reason TEXT)""")
                    db.execute(
                        "INSERT INTO workflow_v13_notification_upgrade SELECT * FROM workflow_v12_notification_commands"
                    )
                    db.execute("DROP TABLE workflow_v12_notification_commands")
                    db.execute(
                        "ALTER TABLE workflow_v13_notification_upgrade RENAME TO workflow_v12_notification_commands"
                    )
                db.execute("""CREATE TABLE IF NOT EXISTS workflow_v13_holds (
                    hold_key TEXT PRIMARY KEY, result_json TEXT NOT NULL,
                    observed_identity TEXT NOT NULL, reason TEXT NOT NULL,
                    episode INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1)""")
                columns = {
                    row[1]
                    for row in db.execute("PRAGMA table_info(workflow_v13_holds)")
                }
                if columns != {
                    "hold_key",
                    "result_json",
                    "observed_identity",
                    "reason",
                    "episode",
                    "active",
                }:
                    raise V12DatabaseError("V1.3 hold schema invalid")
        except (sqlite3.Error, V12DatabaseError):
            raise V12Fault(
                FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
            ) from None

    def blocks_inquiry_retry(self, inquiry_id, identity):
        """Read existing barriers without installing or clearing any V13 schema."""
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_v13_holds'").fetchone():
                    return False
            for key, _payload, observed_json, _reason, _episode in self.active():
                if key == inquiry_id:
                    return True
                observed = json.loads(observed_json)
                if observed["worksheet"] == asdict(identity.worksheet) and (
                        observed["row_position"] == identity.row_position
                        or observed["identifying_snapshot"] == asdict(identity.identifying_snapshot)):
                    return True
            return False
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            raise V12Fault(FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE") from None

    def active(self):
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                return tuple(
                    db.execute(
                        "SELECT hold_key,result_json,observed_identity,reason,episode FROM workflow_v13_holds WHERE active=1"
                    )
                )
        except sqlite3.Error:
            raise V12Fault(
                FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
            ) from None

    def hold(self, result, observed, *, dispatch=False):
        identity = json.dumps(asdict(observed), ensure_ascii=False, sort_keys=True)
        key = result.inquiry_id or "unresolved:" + sha256(identity.encode()).hexdigest()
        data = asdict(replace(result, quotation=None))
        effect_uncertain = data.pop("effect_uncertain", False)
        # Compatibility: older readers already discard quotation on held rows.
        # Persist only a bounded native-effect proof marker here, never prices.
        data["quotation"] = {"effect_uncertain": True} if effect_uncertain else None
        payload = json.dumps(data, ensure_ascii=False)
        reason = result.row_error_reason.value
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute(
                    "SELECT reason,episode,active,result_json,observed_identity FROM workflow_v13_holds WHERE hold_key=?",
                    (key,),
                ).fetchone()
                if dispatch and previous and previous[0] == "UPDATE_RESULT_UNCONFIRMED" and previous[2]:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "UNKNOWN_QUOTATION_PROTECTED")
                if previous and previous[0] == "UPDATE_RESULT_UNCONFIRMED" and previous[2]:
                    try:
                        old_payload = json.loads(previous[3])
                        if not isinstance(old_payload, dict) or "quotation" not in old_payload:
                            raise ValueError("invalid hold payload")
                        old_marker = old_payload["quotation"]
                        if old_marker is not None and not (
                                isinstance(old_marker, dict) and old_marker.get("effect_uncertain") is True):
                            raise ValueError("invalid hold marker")
                    except (TypeError, ValueError):
                        raise V12Fault(FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE") from None
                    if old_marker is not None:
                        # A source status may legitimately change while the same
                        # order is observed; it is not part of identity proof.
                        # A conflicting row result must not replace the hold or
                        # trigger a false confirmation notice for that hold.
                        if (reason != "UPDATE_RESULT_UNCONFIRMED" or not effect_uncertain
                                or not same_observation(previous[4], observed)):
                            raise V12Fault(FaultScope.GLOBAL_STOP, "UNKNOWN_QUOTATION_PROTECTED")
                        if getattr(result, "popup_timeout", False) and not old_payload.get("popup_timeout"):
                            old_payload["popup_timeout"] = True
                            db.execute("UPDATE workflow_v13_holds SET result_json=? WHERE hold_key=?",
                                       (json.dumps(old_payload, ensure_ascii=False), key))
                        return key, previous[1]
                if (previous and previous[2] and previous[0] != "UPDATE_RESULT_UNCONFIRMED"
                        and hold_payload_is_effect_uncertain(previous[3])):
                    # An unresolved external effect must never be relabelled by a
                    # later automatic, manual or concurrent attempt. Only an
                    # identical restatement of the same marker is accepted, and it
                    # leaves the stored evidence untouched.
                    if (reason != previous[0] or not effect_uncertain or dispatch
                            or not same_observation(previous[4], observed)):
                        raise V12Fault(FaultScope.GLOBAL_STOP, "UNKNOWN_QUOTATION_PROTECTED")
                    return key, previous[1]
                episode = (
                    (previous[1] + int(previous[0] != reason or not previous[2]))
                    if previous
                    else 1
                )
                db.execute(
                    "INSERT INTO workflow_v13_holds VALUES (?,?,?,?,?,1) ON CONFLICT(hold_key) DO UPDATE SET result_json=excluded.result_json,observed_identity=excluded.observed_identity,reason=excluded.reason,episode=excluded.episode,active=1",
                    (key, payload, identity, reason, episode),
                )
            return key, episode
        except sqlite3.Error:
            raise V12Fault(
                FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
            ) from None

    def begin_dispatch(self, result, observed_identity):
        """Write-ahead barrier: if it cannot commit, no native update is clicked."""
        return self.hold(result, observed_identity, dispatch=True)

    def confirm_dispatch(self, token, outcome):
        """Only the same newly admitted attempt's positively verified native result."""
        if outcome not in {QuotationOutcome.UPDATED_INSERTED, QuotationOutcome.UPDATED_ALREADY_EXISTS}:
            raise ValueError("NATIVE_CONFIRMATION_REQUIRED")
        key, episode = token
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                changed = db.execute("UPDATE workflow_v13_holds SET active=0 WHERE hold_key=? AND episode=? AND active=1 AND reason='UPDATE_RESULT_UNCONFIRMED'", (key, episode)).rowcount
                if changed != 1:
                    raise V12Fault(FaultScope.GLOBAL_STOP, "QUOTATION_DISPATCH_PROTECTION_CHANGED")
        except sqlite3.Error:
            raise V12Fault(FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE") from None

    def close(self, key):
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                row = db.execute(
                    "SELECT reason,result_json FROM workflow_v13_holds WHERE hold_key=? AND active=1",
                    (key,),
                ).fetchone()
                if row is not None and (row[0] == "UPDATE_RESULT_UNCONFIRMED"
                                        or hold_payload_is_effect_uncertain(row[1])):
                    return  # Unknown external effect: only a reviewed resolution clears it.
                db.execute(
                    "UPDATE workflow_v13_holds SET active=0 WHERE hold_key=? AND reason != 'UPDATE_RESULT_UNCONFIRMED'", (key,)
                )
        except sqlite3.Error:
            raise V12Fault(
                FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
            ) from None

    def close_many(self, keys):
        """Atomically settle selected old barriers after an explicit manual attempt."""
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                protected = {
                    key for key, reason, payload in db.execute(
                        "SELECT hold_key,reason,result_json FROM workflow_v13_holds WHERE active=1"
                    )
                    if reason == "UPDATE_RESULT_UNCONFIRMED" or hold_payload_is_effect_uncertain(payload)
                }
                db.executemany("UPDATE workflow_v13_holds SET active=0 WHERE hold_key=? AND reason != 'UPDATE_RESULT_UNCONFIRMED'",
                    ((key,) for key in keys if key not in protected))
        except sqlite3.Error:
            raise V12Fault(FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE") from None


def restore_result(payload):
    from src.sheets import IdentifyingSnapshot, SheetRecordIdentity, WorksheetIdentity

    from .v13_quotation import V13QuotationResult

    data = json.loads(payload)
    identity = data["record_identity"]
    if identity:
        data["record_identity"] = SheetRecordIdentity(
            WorksheetIdentity(**identity["worksheet"]),
            identity["row_position"],
            IdentifyingSnapshot(**identity["identifying_snapshot"]),
        )
    if data["source_worksheet"]:
        data["source_worksheet"] = WorksheetIdentity(**data["source_worksheet"])
    data["outcome"] = QuotationOutcome(data["outcome"])
    data["row_error_reason"] = RowErrorReason(data["row_error_reason"])
    data["effect_uncertain"] = isinstance(data.get("quotation"), dict) and data["quotation"].get("effect_uncertain") is True
    data["quotation"] = (
        None  # Hold stores operational outcome, never raw quotation payload.
    )
    return V13QuotationResult(**data)


class V13IntegratedCycle:
    def __init__(
        self,
        *,
        reader,
        store,
        holds,
        cycle,
        updater_factory,
        notify,
        observe,
        follow_up=lambda worksheet: None,
        notify_intervention=lambda result, event: None,
        stop_requested=lambda: False,
    ):
        self.reader, self.store, self.holds = reader, store, holds
        self.cycle, self.updater_factory = cycle, updater_factory
        self.notify, self.observe, self.stop = notify, observe, stop_requested
        self.follow_up = follow_up
        self.notify_intervention = notify_intervention

    def prepare_run(self, worksheet):
        if not self.stop():
            self.follow_up(worksheet)  # Even held rows can require human follow-up.
        blocked_ids, blocked_locations = set(), set()
        # Strict identity first; original location is a human-status barrier only.
        from src.sheets import (
            IdentifyingSnapshot,
            SheetRecordIdentity,
            WorksheetIdentity,
        )

        for key, payload, identity_json, reason, episode in self.holds.active():
            try:
                result = restore_result(payload)
                observed = json.loads(identity_json)
                identity = SheetRecordIdentity(
                    WorksheetIdentity(**observed["worksheet"]),
                    observed["row_position"],
                    IdentifyingSnapshot(**observed["identifying_snapshot"]),
                )
            except (ValueError, KeyError, TypeError):
                raise V12Fault(
                    FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
                ) from None
            self.notify(
                result, key, episode
            )  # Repair a crash between hold commit and enqueue; deduplicated.
            if identity.worksheet != worksheet:
                continue
            if result.inquiry_id:
                blocked_ids.add(result.inquiry_id)
            try:
                rows = tuple(self.reader.read_rows(worksheet))
            except Exception as exc:
                raise V12Fault(
                    FaultScope.GLOBAL_STOP, "SHEETS_READ_UNAVAILABLE"
                ) from exc
            try:
                located = relocate_quotation_status(
                    identity,
                    rows,
                    expected_brand=identity.identifying_snapshot.brand,
                    accepted_statuses=QUOTATION_STATUSES,
                )
            except SheetRecordConflict:
                log.warning("V1.3 held source cannot be safely located")
                # Never bind/query/write using this fallback: only block automation
                # and let the Owner's status at the original position close a hold.
                anchors = [row for row in rows if row.row_position == identity.row_position]
                if len(anchors) != 1:
                    self.observe(result, key)
                    continue
                located = anchors[0]
                status = located.cells.get(worksheet_schema(worksheet.worksheet).status_column)
                if status != "采购已报价" or result.source_status != "发给采购":
                    blocked_locations.add(identity.row_position)
                    self.observe(result, key)
                    continue
            if (
                located.cells.get(worksheet_schema(worksheet.worksheet).status_column)
                == "采购已报价" and result.source_status == "发给采购"
                and result.row_error_reason is not RowErrorReason.UPDATE_RESULT_UNCONFIRMED
                and not result.effect_uncertain
            ):
                self.holds.close(key)
                # Do not re-query a just-settled initial hold in this same pass.
                # The next ordinary poll may bootstrap its refresh baseline.
                blocked_locations.add(located.row_position)
                self.observe(
                    replace(
                        result,
                        outcome=QuotationOutcome.UPDATED_ALREADY_EXISTS,
                        row_error_reason=None,
                    ),
                    key,
                )
            else:
                blocked_locations.add(located.row_position)
                self.observe(result, key)

        try:
            observed_records = query_quotation_candidates(self.reader, worksheet, discovery=True)
        except Exception as exc:
            raise V12Fault(FaultScope.GLOBAL_STOP, "SHEETS_READ_UNAVAILABLE") from exc

        return observed_records, blocked_ids, blocked_locations

    def run(self, worksheet, *, after_closed_candidate=None):
        observed_records, blocked_ids, blocked_locations = self.prepare_run(worksheet)
        safe = True
        def closed(result):
            nonlocal safe
            # A returned unmodified QUOTE_FOUND can mean input Busy, not settlement.
            # Once an effect is uncertain, no later row may erase that barrier.
            safe &= (result.outcome in {
                QuotationOutcome.QUOTE_AGE_EXPIRED, QuotationOutcome.QUOTE_AGE_UNVERIFIED,
                QuotationOutcome.NO_RECENT_QUOTE, QuotationOutcome.BASELINE_RECORDED,
                QuotationOutcome.PRICE_UNCHANGED, QuotationOutcome.UPDATED_INSERTED,
                QuotationOutcome.UPDATED_ALREADY_EXISTS,
            } or result.outcome is QuotationOutcome.ROW_FAILED and result.row_error_reason in {
                RowErrorReason.SOURCE_IDENTITY_UNRESOLVED, RowErrorReason.SOURCE_IDENTITY_AMBIGUOUS,
                RowErrorReason.SOURCE_MPN_UNAVAILABLE, RowErrorReason.SOURCE_CHANGED,
                RowErrorReason.QUOTE_PRICE_UNCOMPARABLE,
            })
            if safe and not self.stop():
                after_closed_candidate(result)
        options = {} if after_closed_candidate is None else {'after_closed_candidate': closed}
        return self.cycle.run(worksheet,
            skip=lambda candidate: candidate.inquiry_id in blocked_ids
                or candidate.source_row_position in blocked_locations,
            on_result=lambda result: self.settle_result(result, observed_records), **options)

    def begin_continuation(self, candidate, identity, runtime, observed_records):
        from src.sheets.pending import identify_worksheet_row

        from .market_messages import MarketModule, MarketTaskIdentity
        if (type(identity) is not MarketTaskIdentity or identity.module is not MarketModule.QUOTATION
                or identity.domain_task_id != candidate.inquiry_id
                or identity.source_record.row_position != candidate.source_row_position):
            raise ValueError("QUOTATION_CONTINUATION_IDENTITY_INVALID")
        if self.stop():
            return None
        worksheet = identity.source_record.worksheet
        # Binding still belongs to canonical quotation parser/store, not row/MPN
        # guesswork. A relocated candidate requires fresh admission at its row.
        current = [item for item in self.cycle.read_candidates(worksheet)
                   if item.inquiry_id == candidate.inquiry_id
                   and item.source_row_position == candidate.source_row_position]
        rows = [row for row in self.reader.read_rows(worksheet)
                if row.row_position == identity.source_record.row_position]
        if (len(current) != 1 or current[0] != candidate or len(rows) != 1
                or identify_worksheet_row(worksheet, rows[0]) != identity.source_record):
            raise V13SourceRowError(RowErrorReason.SOURCE_CHANGED)
        if self.cycle.recheck_automatic_age(candidate):
            return None
        lease = runtime.claim_business_continuation(identity)
        if lease is None:
            return None
        return QuotationOrderContinuation(self, runtime, lease, candidate, observed_records)

    def settle_result(self, result, observed_records):
        if self.stop():
            raise V13Stopped("STOP_REQUESTED")
        if result.outcome is QuotationOutcome.QUOTE_FOUND:
            reason = self.cycle.recheck_automatic_age(result)
            if reason is not None:
                final = replace(result, outcome=QuotationOutcome(reason), quotation=None)
                self.observe(final, final.inquiry_id)
                return final
        try:
            if result.outcome is QuotationOutcome.QUOTE_FOUND:
                updater = self.updater_factory()
                if hasattr(updater, "bind_uncertain_guard"):
                    record = next((r for r in observed_records if r.row_position == result.source_row_position), None)
                    identity = record.record_identity if record else result.record_identity
                    if identity is None:
                        raise V12Fault(FaultScope.GLOBAL_STOP, "HOLD_IDENTITY_UNAVAILABLE")
                    updater.bind_uncertain_guard(lambda pending: self.holds.hold(replace(pending, quotation=None), identity))
                    updater.bind_dispatch_guard(lambda pending: self.holds.begin_dispatch(pending, identity),
                                                self.holds.confirm_dispatch)
                final = updater.update_one(result)
            else:
                final = result
            if not isinstance(final, V13QuotationResult):
                raise TypeError("invalid updater result contract")
        except V13SourceRowError as exc:
            final = replace(result, outcome=QuotationOutcome.ROW_FAILED, row_error_reason=exc.reason)
        except (V12Fault, V13Stopped):
            raise
        except (sqlite3.Error, V12DatabaseError):
            raise V12Fault(
                FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
            ) from None
        except Exception:  # noqa: BLE001 - shared read boundary or isolated row adapter
            raise V12Fault(FaultScope.GLOBAL_STOP, "V13_INTERNAL_FAILURE") from None
        key = final.inquiry_id
        if final.outcome is QuotationOutcome.ROW_FAILED or final.row_error_reason is RowErrorReason.UPDATE_RESULT_UNCONFIRMED:
            record = next(
                (
                    r
                    for r in observed_records
                    if r.row_position == final.source_row_position
                ),
                None,
            )
            identity = record.record_identity if record else final.record_identity
            if identity is None:
                raise V12Fault(FaultScope.GLOBAL_STOP, "HOLD_IDENTITY_UNAVAILABLE")
            # Strip quotation data from durable operational state.
            key, episode = self.holds.hold(replace(final, quotation=None), identity)
            # Only a fresh hold, never a historical hold being loaded at startup.
            if not self.notify(final, key, episode):
                self.notify_intervention(final, f"{key}:{episode}")
        elif final is result and final.outcome is QuotationOutcome.QUOTE_FOUND:
            # Unchanged result can be transient busy. Require durable proof
            # before asking the owner to intervene.
            self.notify_intervention(final, None)
        self.observe(final, key)
        return final



class QuotationOrderContinuation:
    """Original Owner INSO query and Google update, one closed row boundary."""
    def __init__(self, cycle, runtime, lease, candidate, observed_records):
        import threading
        self.cycle, self.runtime, self.lease = cycle, runtime, lease
        self.candidate, self.records = candidate, observed_records
        self._owner, self._closed, self._read = threading.get_ident(), False, False

    def _check(self):
        import threading
        if self._owner != threading.get_ident() or self._closed:
            raise RuntimeError("QUOTATION_CONTINUATION_OWNER_OR_LIFETIME_INVALID")

    def _revalidate(self):
        from src.sheets.pending import identify_worksheet_row
        source = self.lease.identity.source_record
        rows = [row for row in self.cycle.reader.read_rows(source.worksheet)
                if row.row_position == source.row_position]
        if len(rows) != 1 or identify_worksheet_row(source.worksheet, rows[0]) != source:
            raise V13SourceRowError(RowErrorReason.SOURCE_CHANGED)

    def read_owner(self):
        from .market_messages import BusinessQuotationCompletion
        self._check()
        if self._read:
            raise RuntimeError("QUOTATION_CONTINUATION_ALREADY_READ")
        self.runtime.require_business_continuation(self.lease)
        self._revalidate()
        result = self.cycle.cycle.execute_candidate(self.candidate, self.lease.identity.source_record.worksheet)
        self.runtime.require_business_continuation(self.lease)
        self._read = True
        return BusinessQuotationCompletion(self.lease.identity, result)

    def cancel(self):
        from .market_messages import BusinessTerminal, BusinessTerminalReceipt
        self._check()
        self.runtime.finish_business_continuation(self.lease,
            BusinessTerminalReceipt(self.lease.identity, BusinessTerminal.CANCELLED))
        self._closed = True

    def complete(self, completion):
        from .market_messages import (
            BusinessEffectTerminal,
            BusinessQuotationCompletion,
            BusinessTerminal,
            BusinessTerminalReceipt,
        )
        self._check()
        if (not self._read or type(completion) is not BusinessQuotationCompletion
                or completion.identity != self.lease.identity):
            raise ValueError("QUOTATION_CONTINUATION_RESULT_MISMATCH")
        self.runtime.require_business_continuation(self.lease)
        if self.cycle.stop():
            self.cancel()
            raise V13Stopped("STOP_REQUESTED")
        self._revalidate()
        self.runtime.begin_business_effect(self.lease)
        try:
            result = self.cycle.settle_result(completion.result, self.records)
            self.runtime.require_business_continuation(self.lease)
        except Exception:
            self.runtime.acknowledge_business_effect(self.lease, BusinessEffectTerminal.UNKNOWN)
            raise
        uncertain = result.row_error_reason in {
            RowErrorReason.UPDATE_RESULT_UNCONFIRMED, RowErrorReason.SOURCE_STATUS_NOT_UPDATED,
            RowErrorReason.QUOTE_INPUT_READBACK_MISMATCH}
        self.runtime.acknowledge_business_effect(self.lease,
            BusinessEffectTerminal.UNKNOWN if uncertain else BusinessEffectTerminal.CONFIRMED)
        if uncertain:
            raise RuntimeError("QUOTATION_EFFECT_UNCONFIRMED")
        self.runtime.finish_business_continuation(self.lease,
            BusinessTerminalReceipt(self.lease.identity, BusinessTerminal.COMPLETED))
        self._closed = True
        return result


def _retryable_api_fault(exc):
    """Only the API's own rate-limit/server status is a transient read."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    return type(status) is int and (status == 429 or 500 <= status < 600)


def is_isolated_source_read_error(error):
    """Only a source read may defer one sheet; shared safety failures propagate."""
    from asyncio import CancelledError

    from src.sheets.google_reader import (
        TEMPORARY_READ_NETWORK_CODES,
        TRANSIENT_TLS_READ_ERRORS,
        GoogleDownloadReadTimeout,
        GoogleReadArtifactLost,
        GoogleSheetsReadError,
        GoogleSheetsReadUnavailable,
    )
    from src.sheets.quotation_input import QuotationInputBusy
    from src.workflow.v13_quote_update import UpdateAttemptUnconfirmed
    # The quotation coordinator wraps an actual reader failure at its boundary.
    # Accept only that exact wrapper with a reader cause, never arbitrary faults.
    while isinstance(error, V12Fault) and error.reason == "SHEETS_READ_UNAVAILABLE":
        nested = error.__cause__ or error.__context__
        if nested is error or nested is None:
            return False
        error = nested
    if not isinstance(error, GoogleSheetsReadError):
        return False
    allowed = isinstance(error, GoogleSheetsReadUnavailable)
    seen = set()
    cause, previous, earlier = error, None, None
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, V12Fault):
            # This reason also covers document/ownership mismatches. A generic
            # fault is not evidence that only a safe transient read failed.
            return False
        elif (isinstance(cause, CancelledError) and isinstance(previous, TimeoutError)
              and isinstance(earlier, GoogleDownloadReadTimeout)):
            pass  # Exact asyncio.wait_for cancellation inside the owned download wait.
        elif isinstance(cause, FileNotFoundError) and isinstance(previous, GoogleReadArtifactLost):
            pass  # Only the exact owned read artifact was already absent.
        elif isinstance(cause, UpdateAttemptUnconfirmed) and str(cause) in {
            "UPDATE_RESULT_UNCONFIRMED", "GOOGLE_NAVIGATION_FAILED",
            "GOOGLE_OPERATION_SURFACE_UNAVAILABLE", "GOOGLE_OPERATION_SURFACE_UNCONFIRMED",
        }:
            pass  # Exact read-side wrappers still require every nested cause to pass.
        elif isinstance(cause, QuotationInputBusy) and str(cause) == "GOOGLE_QUOTATION_INPUT_BUSY":
            pass
        elif _retryable_api_fault(cause):
            # Sheets API 429/5xx is the API form of the same bounded read retry.
            # It is still read-only evidence: no write, auth or identity claim.
            pass
        elif type(cause).__module__.startswith("playwright"):
            if type(cause).__name__ != "TimeoutError":
                codes = re.findall(r"net::(ERR_[A-Z_]+)", str(cause))
                if not codes or any(code not in TEMPORARY_READ_NETWORK_CODES for code in codes):
                    return False
        elif isinstance(cause, TRANSIENT_TLS_READ_ERRORS):
            pass  # TLS teardown mid-read: the encrypted form of a dropped socket.
        elif not isinstance(cause, (GoogleSheetsReadError, TimeoutError, ConnectionError)):
            return False  # DB, authentication, ownership and unknown faults stay closed.
        earlier, previous, cause = previous, cause, cause.__cause__ or cause.__context__
    return allowed and cause is None


def poll_inquiry_worksheets(v12, reader, worksheets, *, now, stop_requested):
    """Keep the original serial flow, but do not strand another healthy sheet."""
    deferred = []
    for worksheet in worksheets:
        if stop_requested():
            return
        try:
            v12.poll_and_process(reader, worksheet, now=now)
        except Exception as error:
            if not is_isolated_source_read_error(error):
                raise
            deferred.append(error)
            code = {"2026": "MAIN", "SHAHAB": "SHAHAB"}.get(worksheet.worksheet, "OTHER")
            logging.getLogger("inso.diagnostics").warning("Worksheet source read deferred", extra={
                "runtime_reason": "SOURCE_"+code+"_SHEET_READ_DEFERRED", "runtime_cause": type(error).__name__})
    if deferred:
        raise deferred[0]  # Partial progress is not reported as a fully successful poll.


class CombinedCycle:
    """Run A then B without another wait; only V1.2-local faults pause A."""

    def __init__(self, v12, v13, *, on_pause, stop_requested=lambda: False):
        self.v12, self.v13, self.on_pause, self.stop = (
            v12,
            v13,
            on_pause,
            stop_requested,
        )
        self.v12_paused = False

    def run(self, reader, worksheets, *, now):
        self.run_inquiry(reader, worksheets, now=now)
        self.run_quotation(reader, worksheets)

    def run_inquiry(self, reader, worksheets, *, now):
        self.v12.begin_poll_cycle()
        if not self.v12_paused:
            try:
                poll_inquiry_worksheets(self.v12, reader, worksheets, now=now, stop_requested=self.stop)
            except V13Stopped:
                raise  # A borrowed quotation cancellation must unwind its caller.
            except (sqlite3.Error, V12DatabaseError):
                raise V12Fault(
                    FaultScope.GLOBAL_STOP, "WORKFLOW_LEDGER_UNAVAILABLE"
                ) from None
            except V12Fault as exc:
                if exc.scope is FaultScope.GLOBAL_STOP:
                    raise
                self.v12_paused = True
                self.on_pause(exc)
            except Exception as exc:
                if is_isolated_source_read_error(exc):
                    raise
                # The reviewed Research worker can wrap preparation faults. Preserve
                # their shared cause instead of treating the wrapper as a local blocker.
                cause, visited = exc, set()
                while cause is not None and id(cause) not in visited:
                    visited.add(id(cause))
                    if (
                        isinstance(cause, V12Fault)
                        and cause.scope is FaultScope.GLOBAL_STOP
                    ):
                        raise cause
                    name = type(cause).__name__
                    reason = (
                        "WORKFLOW_LEDGER_UNAVAILABLE"
                        if isinstance(cause, (sqlite3.Error, V12DatabaseError))
                        else "SHEETS_READ_UNAVAILABLE"
                        if name.startswith("GoogleSheets")
                        else "INSO_AUTHENTICATION_REQUIRED"
                        if name == "InsoAuthenticationError"
                        else "CDP_SESSION_UNAVAILABLE"
                        if name == "BrowserBootstrapError"
                        else None
                    )
                    if reason:
                        raise V12Fault(FaultScope.GLOBAL_STOP, reason) from None
                    cause = cause.__cause__
                self.v12_paused = True
                self.on_pause(V12Fault(FaultScope.V12_PAUSE, "V12_INTERNAL_FAILURE"))
    def run_quotation(self, reader, worksheets):
        # Writes in inquiry must be visible to quotation discovery. Fresh source
        # checks inside writers/recovery never use this optional snapshot.
        getattr(reader, "clear_discovery_snapshot", lambda: None)()
        for worksheet in worksheets:
            if self.stop():
                return
            self.v13(worksheet)
