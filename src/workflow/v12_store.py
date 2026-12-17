"""Additive V1.2 SQLite schema, consistent backup, and durable state.

This module is not wired into the production launcher in Stage 2A. Callers must
quiesce Workflow and close all application DB handles before migration.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.sheets import CustomerNameSource

from .v12_contracts import (
    ActiveAlertDTO,
    AlertType,
    BusinessLabel,
    BusinessState,
    DeliveryOutcome,
    DuplicateCheckResult,
    DuplicateOutcome,
    EventType,
    NotificationCommand,
    NotificationKind,
    NotificationRecipient,
    OrderSummaryDTO,
    PurchaseOutcome,
    ReasonCode,
    RecipientDeliveryResult,
    ReconciliationOutcome,
    ReconciliationResult,
    WorkflowEvent,
    business_label_for_state,
)
from .v12_evidence import validate_evidence_reference

V12_SCHEMA_VERSION = 1201
V1_WORKFLOW_COLUMNS = (
    "id",
    "spreadsheet",
    "worksheet",
    "row_number",
    "inquiry_id",
    "record_identity_json",
    "mpn_json",
    "brand_json",
    "quantity_json",
    "importance_raw_json",
    "status",
    "attempt_count",
    "next_attempt_at",
    "research_status",
    "resolved_brand",
    "brand_update_status",
    "last_error",
    "created_at",
    "updated_at",
)
_ATTEMPT_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
_OPAQUE_REF = re.compile(r"^rec_[a-f0-9]{32}$")


class V12DatabaseError(RuntimeError):
    """A sanitized database maintenance or state error."""


class V12SchemaMismatch(V12DatabaseError):
    pass


class BackupCollision(V12DatabaseError):
    pass


class SimulatedMaintenanceCrash(RuntimeError):
    """Test-only injected interruption; never includes external data."""


FaultHook = Callable[[str, Path | None], None]
QuiesceFactory = Callable[[], AbstractContextManager[None]]


def migrate_v12(
    database_path: str | Path,
    backup_directory: str | Path,
    *,
    quiesce: QuiesceFactory,
    clock: Callable[[], datetime] | None = None,
    fault_hook: FaultHook | None = None,
) -> Path | None:
    """Back up and transactionally create V1.2 tables; never downgrade/drop.

    ``quiesce`` is mandatory and represents the composition-root guarantee
    that workers are stopped and all other application DB handles are closed.
    The caller must not supply a live production path in Stage 2A.
    """

    path = Path(database_path)
    backup_dir = Path(backup_directory)
    if quiesce is None:
        raise V12DatabaseError("workflow quiescence is required")
    observed_at = _as_utc((clock or (lambda: datetime.now(UTC)))())
    with quiesce():
        with _connect(path) as inspect_connection:
            version = int(inspect_connection.execute("PRAGMA user_version").fetchone()[0])
            if version == V12_SCHEMA_VERSION:
                _verify_v12_schema(inspect_connection)
                columns = {r[1] for r in inspect_connection.execute("PRAGMA table_info(workflow_v12_notification_commands)")}
                if "review_json" not in columns:
                    create_verified_backup(path, backup_dir / "rfq016-upgrade", clock=lambda: observed_at)
                _migrate_notification_review(inspect_connection)
                return None
            if version != 0:
                raise V12SchemaMismatch("database version is inconsistent")
            _verify_v1_baseline(inspect_connection)

        backup_path = create_verified_backup(
            path,
            backup_dir,
            clock=lambda: observed_at,
            fault_hook=fault_hook,
        )
        _fault(fault_hook, "before_migration", backup_path)
        connection = _connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version == V12_SCHEMA_VERSION:
                _verify_v12_schema(connection)
                connection.commit()
                return backup_path
            if version != 0:
                raise V12SchemaMismatch("database version changed during migration")
            _verify_v1_baseline(connection)
            _create_v12_schema(connection)
            _fault(fault_hook, "during_migration", backup_path)
            connection.execute(
                "INSERT INTO workflow_v12_schema_migrations "
                "(version, migration_id, applied_at) VALUES (?, ?, ?)",
                (V12_SCHEMA_VERSION, "v1_2_additive_001", _time_text(observed_at)),
            )
            connection.execute(f"PRAGMA user_version = {V12_SCHEMA_VERSION}")
            _fault(fault_hook, "before_migration_commit", backup_path)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        with _connect(path) as verify:
            _verify_v12_schema(verify)
        return backup_path


def create_verified_backup(
    database_path: str | Path,
    backup_directory: str | Path,
    *,
    clock: Callable[[], datetime] | None = None,
    fault_hook: FaultHook | None = None,
    pages_per_step: int = 32,
) -> Path:
    """Use SQLite online backup, verify it, then atomically publish a new file."""

    try:
        return _create_verified_backup_impl(
            database_path,
            backup_directory,
            clock=clock,
            fault_hook=fault_hook,
            pages_per_step=pages_per_step,
        )
    except (BackupCollision, V12DatabaseError, SimulatedMaintenanceCrash):
        raise
    except Exception:  # noqa: BLE001 - sanitize filesystem/sqlite adapter failures
        # Do not retain driver/OS messages: they can contain paths or data.
        raise V12DatabaseError("consistent database backup failed") from None


def _create_verified_backup_impl(
    database_path: str | Path,
    backup_directory: str | Path,
    *,
    clock: Callable[[], datetime] | None,
    fault_hook: FaultHook | None,
    pages_per_step: int,
) -> Path:

    source_path = Path(database_path)
    backup_dir = Path(backup_directory)
    if not source_path.is_file():
        raise V12DatabaseError("source database is unavailable")
    backup_dir.mkdir(parents=True, exist_ok=True)
    observed_at = _as_utc((clock or (lambda: datetime.now(UTC)))())
    stamp = observed_at.strftime("%Y%m%dT%H%M%S%fZ")
    final_path = backup_dir / f"workflow-v12-pre-migration-{stamp}.sqlite3"
    if final_path.exists():
        raise BackupCollision("timestamped backup already exists")
    temp_path = backup_dir / f".{final_path.name}.{uuid.uuid4().hex}.tmp"
    if temp_path.exists():
        raise BackupCollision("temporary backup path already exists")

    _fault(fault_hook, "backup_started", temp_path)
    source = _connect(source_path)
    destination = _connect(temp_path)
    source_count = -1
    try:
        _verify_backup_schema(source)
        source_count = int(
            source.execute("SELECT count(*) FROM workflow_items").fetchone()[0]
        )

        def progress(_status: int, _remaining: int, _total: int) -> None:
            _fault(fault_hook, "backup_progress", temp_path)

        source.backup(destination, pages=pages_per_step, progress=progress)
        destination.commit()
    except Exception:
        destination.close()
        source.close()
        raise
    else:
        destination.close()
        source.close()

    _fault(fault_hook, "backup_copied", temp_path)
    _fsync_file(temp_path)
    with _connect(temp_path, read_only=True) as backup:
        _verify_integrity(backup)
        _verify_backup_schema(backup)
        backup_count = int(
            backup.execute("SELECT count(*) FROM workflow_items").fetchone()[0]
        )
        if backup_count != source_count:
            raise V12DatabaseError("backup table counts do not match")
    _fault(fault_hook, "backup_verified", temp_path)
    _fault(fault_hook, "before_backup_publish", temp_path)
    if final_path.exists():
        raise BackupCollision("timestamped backup already exists")
    try:
        # Windows os.rename fails instead of replacing an existing destination.
        os.rename(temp_path, final_path)
    except FileExistsError as exc:
        raise BackupCollision("timestamped backup already exists") from exc
    _fsync_directory(backup_dir)
    _fault(fault_hook, "backup_published", final_path)
    return final_path


class V12Store:
    """Persistence API for additive V1.2 business/events/alerts/ledgers."""

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        with _connect(self.database_path) as connection:
            _verify_v12_schema(connection)

    def append_event(self, event: WorkflowEvent) -> None:
        with _transaction(self.database_path) as connection:
            _insert_event(connection, event)

    def set_business_state(
        self,
        inquiry_id: str,
        state: BusinessState,
        event: WorkflowEvent,
        *,
        manual_purchase_retry: bool = False,
    ) -> None:
        if event.inquiry_id != inquiry_id:
            raise ValueError("event inquiry identity mismatch")
        with _transaction(self.database_path) as connection:
            connection.execute(
                "INSERT INTO workflow_v12_inquiry_state "
                "(inquiry_id, business_state, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(inquiry_id) DO UPDATE SET "
                "business_state=excluded.business_state, updated_at=excluded.updated_at",
                (inquiry_id, state.value, _time_text(event.occurred_at)),
            )
            _insert_event(connection, event)
            if state is BusinessState.QUEUED and event.event_type is EventType.HUMAN_RESOLUTION_RECORDED:
                _recover_alerts(connection, inquiry_id, AlertType.DATA_QUALITY, event,
                    event.occurred_at, scope_key="invalid-quantity")
                if manual_purchase_retry:
                    _recover_alerts(connection, inquiry_id, AlertType.PURCHASE_EXCEPTION, event,
                        event.occurred_at, scope_key="ai-recognition")
                    _recover_alerts(connection, inquiry_id, AlertType.DUPLICATE_ORDER, event,
                        event.occurred_at, scope_key="")
            elif state is BusinessState.HUMAN_COMPLETED and event.event_type is EventType.HUMAN_RESOLUTION_RECORDED:
                # The order was closed because the Owner finished it in the sheet
                # itself. Only the stale data-quality complaint is answered by that
                # edit. Purchase, quotation, mail and security alerts stay active:
                # a sheet status change is not evidence that an external effect
                # actually completed. The append-only events stay for the audit.
                _recover_alerts(connection, inquiry_id, AlertType.DATA_QUALITY, event,
                    event.occurred_at)

    def record_missing_customer(self, inquiry_id: str, at: datetime) -> None:
        event = WorkflowEvent(
            event_id=_new_id("evt"),
            inquiry_id=inquiry_id,
            event_type=EventType.DATA_QUALITY_MISSING_CUSTOMER,
            occurred_at=at,
            source_module="sheets",
            reason_code=ReasonCode.CUSTOMER_NAME_MISSING,
        )
        alert_id = _new_id("alt")
        with _transaction(self.database_path) as connection:
            _insert_event(connection, event)
            _raise_alert(
                connection,
                alert_id=alert_id,
                inquiry_id=inquiry_id,
                alert_type=AlertType.DATA_QUALITY,
                reason_code=ReasonCode.CUSTOMER_NAME_MISSING,
                event_id=event.event_id,
                at=at,
            )

    def skip_invalid_quantity(self, inquiry_id: str, *, at: datetime,
                              reason_code: ReasonCode = ReasonCode.INQUIRY_QUANTITY_INVALID) -> None:
        """Skip a row whose quantity is not a positive integer, with a reason.

        A sheet row carrying a column legend or a blank quantity cell is not a
        real inquiry: it is never researched and never drafted. Recording the
        reason here lets the operator fix the worksheet instead of chasing an
        obscure downstream conversion failure.
        """

        event = WorkflowEvent(
            event_id=_new_id("evt"),
            inquiry_id=inquiry_id,
            event_type=(EventType.DATA_QUALITY_INVALID_QUANTITY if reason_code is ReasonCode.INQUIRY_QUANTITY_INVALID
                        else EventType.DATA_QUALITY_INVALID_INPUT),
            occurred_at=at,
            source_module="sheets",
            reason_code=reason_code,
        )
        with _transaction(self.database_path) as connection:
            connection.execute(
                "INSERT INTO workflow_v12_inquiry_state "
                "(inquiry_id, business_state, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(inquiry_id) DO UPDATE SET "
                "business_state=excluded.business_state, updated_at=excluded.updated_at",
                (inquiry_id, BusinessState.INVALID_INPUT_SKIPPED.value, _time_text(at)),
            )
            _insert_event(connection, event)
            _raise_alert(
                connection,
                alert_id=_new_id("alt"),
                inquiry_id=inquiry_id,
                alert_type=AlertType.DATA_QUALITY,
                reason_code=reason_code,
                event_id=event.event_id,
                at=at,
                deduplicate_by_type=True,
                scope_key="invalid-quantity",
            )

    def record_customer_snapshot(
        self,
        inquiry_id: str,
        customer_name: str | None,
        source: CustomerNameSource,
        *,
        at: datetime,
    ) -> None:
        """Persist the observed value and its worksheet-defined provenance."""

        if not isinstance(source, CustomerNameSource):
            raise TypeError("customer source must be a Sheets allowlisted value")
        customer_name = customer_name.strip() if customer_name and customer_name.strip() else None
        if source is CustomerNameSource.SHAHAB_FIXED and customer_name != "SHAHAB":
            raise ValueError("SHAHAB fixed customer snapshot is invalid")
        if source is CustomerNameSource.UNCONFIGURED and customer_name is not None:
            raise ValueError("unconfigured worksheet cannot provide a customer name")

        with _transaction(self.database_path) as connection:
            cursor = connection.execute(
                "UPDATE workflow_v12_inquiry_state SET customer_name=?, "
                "customer_name_source=?, updated_at=? WHERE inquiry_id=?",
                (customer_name, source.value, _time_text(at), inquiry_id),
            )
            if cursor.rowcount != 1:
                raise V12DatabaseError("business state must exist before customer snapshot")
            if customer_name is None:
                event = WorkflowEvent(
                    _new_id("evt"), inquiry_id,
                    EventType.DATA_QUALITY_MISSING_CUSTOMER, at, "sheets",
                    reason_code=ReasonCode.CUSTOMER_NAME_MISSING,
                )
                _insert_event(connection, event)
                _raise_alert(
                    connection,
                    alert_id=_new_id("alt"), inquiry_id=inquiry_id,
                    alert_type=AlertType.DATA_QUALITY,
                    reason_code=ReasonCode.CUSTOMER_NAME_MISSING,
                    event_id=event.event_id, at=at,
                    deduplicate_by_type=True, scope_key="customer-name",
                )

    def customer_snapshot(self, inquiry_id: str) -> tuple[str | None, CustomerNameSource]:
        with _connect(self.database_path) as connection:
            row = connection.execute(
                "SELECT customer_name, customer_name_source FROM workflow_v12_inquiry_state "
                "WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
        if row is None or row["customer_name_source"] is None:
            raise KeyError(inquiry_id)
        return row["customer_name"], CustomerNameSource(row["customer_name_source"])

    def record_duplicate_result(self, result: DuplicateCheckResult) -> None:
        evidence_ref = (
            None
            if result.evidence_ref is None
            else validate_evidence_reference(result.evidence_ref)
        )
        result_id = _new_id("dup")
        event_type = (
            EventType.DUPLICATE_CHECK_CONFIRMED
            if result.outcome.value == "CONFIRMED"
            else EventType.DUPLICATE_CHECK_FAILED
        )
        event = WorkflowEvent(
            _new_id("evt"),
            result.inquiry_id,
            event_type,
            result.checked_at,
            "inso",
            reason_code=result.reason_code,
            evidence_ref=evidence_ref,
        )
        with _transaction(self.database_path) as connection:
            connection.execute(
                "INSERT INTO workflow_v12_duplicate_results "
                "(result_id, inquiry_id, outcome, repeated, target_mpn_canonical, "
                "historical_date, historical_mpn, historical_quantity, quantity_equal, "
                "creator, inso_quote, currency, checked_at, evidence_ref, reason_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result_id,
                    result.inquiry_id,
                    result.outcome.value,
                    None if result.repeated is None else int(result.repeated),
                    result.target_mpn_canonical,
                    _time_text(result.historical_date),
                    result.historical_mpn,
                    result.historical_quantity,
                    None if result.quantity_equal is None else int(result.quantity_equal),
                    result.creator,
                    None if result.inso_quote is None else str(result.inso_quote),
                    result.currency,
                    _time_text(result.checked_at),
                    evidence_ref,
                    _reason(result.reason_code),
                ),
            )
            _insert_event(connection, event)
            if result.outcome.value == "CONFIRMED" and result.repeated:
                _raise_alert(
                    connection,
                    alert_id=_new_id("alt"),
                    inquiry_id=result.inquiry_id,
                    alert_type=AlertType.DUPLICATE_ORDER,
                    reason_code=result.reason_code or ReasonCode.DUPLICATE_ORDER_DETECTED,
                    event_id=event.event_id,
                    at=result.checked_at,
                    deduplicate_by_type=True,
                )

    def raise_alert(
        self,
        *,
        inquiry_id: str,
        alert_type: AlertType,
        reason_code: ReasonCode,
        event: WorkflowEvent,
    ) -> str:
        if event.inquiry_id != inquiry_id:
            raise ValueError("event inquiry identity mismatch")
        alert_id = _new_id("alt")
        with _transaction(self.database_path) as connection:
            _insert_event(connection, event)
            _raise_alert(
                connection,
                alert_id=alert_id,
                inquiry_id=inquiry_id,
                alert_type=alert_type,
                reason_code=reason_code,
                event_id=event.event_id,
                at=event.occurred_at,
            )
        return alert_id

    def recover_stale_alerts(
        self,
        inquiry_id: str,
        *,
        at: datetime,
        alert_types: frozenset[AlertType] | None = None,
    ) -> tuple[AlertType, ...]:
        """Close alerts a finished order can no longer act on.

        A completed order keeps whatever alerts were raised while it was still in
        flight, and nothing else ever clears them, so a done order can stay on the
        exception list forever. Only the caller decides which alert kinds became
        moot (never a blanket clear), and the append-only rows are preserved.
        """

        with _transaction(self.database_path) as connection:
            rows = connection.execute(
                "SELECT DISTINCT alert_type FROM workflow_v12_active_alerts "
                "WHERE inquiry_id=? AND active=1",
                (inquiry_id,),
            ).fetchall()
            stale = {AlertType(row["alert_type"]) for row in rows}
            if alert_types is not None:
                stale &= set(alert_types)
            if not stale:
                return ()
            event = WorkflowEvent(
                _new_id("evt"), inquiry_id, EventType.ALERT_RECOVERED, at, "workflow"
            )
            _insert_event(connection, event)
            for alert_type in sorted(stale):
                _recover_alerts(connection, inquiry_id, alert_type, event, at)
        return tuple(sorted(stale))

    def recent_fault_diagnostics(self, limit=12):
        """Unresolved runtime faults already recorded in the incident ledger.

        The GUI must still explain a fault after the window was closed and the
        program restarted, so the record is read back from the same incident row
        that already carries the stop proof -- never from a second store.
        """

        from src.launcher.fault_diagnostics import FaultDiagnostic
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("FAULT_HISTORY_LIMIT_UNCONFIRMED")
        with _connect(self.database_path) as db:
            rows = db.execute(
                "SELECT command_id, created_at, review_json FROM workflow_v12_notification_commands"
                " WHERE review_json LIKE '%\"diagnostic\"%' ORDER BY created_at DESC LIMIT 256"
            ).fetchall()
        restored, seen = [], set()
        for row in rows:
            if len(restored) >= limit:
                break
            try:
                proof = json.loads(row["review_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(proof, dict) or proof.get("active") is not True:
                continue  # A settled incident is history, not a live fault.
            data = proof.get("diagnostic")
            if not isinstance(data, dict):
                continue
            try:
                item = FaultDiagnostic.from_dict(data)
            except (TypeError, ValueError):
                continue
            if item.code in seen:
                continue
            seen.add(item.code)
            restored.append(item)
        return tuple(restored)

    def notification_command(self, command_id, *, timeout=30, deadline=None):
        """Read an original command without claiming, reopening or editing it."""
        with _connect(self.database_path, timeout=timeout, deadline=deadline) as db:
            row = db.execute("SELECT * FROM workflow_v12_notification_commands WHERE command_id=?", (command_id,)).fetchone()
            if row is None:
                raise KeyError(command_id)
            recipients = tuple(NotificationRecipient(r["recipient_id"], r["address"]) for r in db.execute(
                "SELECT recipient_id,address FROM workflow_v12_notification_recipients WHERE command_id=? ORDER BY recipient_id", (command_id,)))
            return NotificationCommand(row["command_id"], row["inquiry_id"], NotificationKind(row["kind"]),
                recipients, row["subject"], row["text_body"], row["html_body"],
                _parse_time(row["created_at"]), row["payload_version"], row["review_json"])

    def notification_delivery_states(self, command_id):
        with _connect(self.database_path) as db:
            return tuple(row[0] for row in db.execute(
                "SELECT outcome FROM workflow_v12_notification_recipients WHERE command_id=? ORDER BY recipient_id", (command_id,)))

    def notification_received_basic(self, command_id, recipient_id, address, *, timeout=30, deadline=None):
        """Require one exact, same-attempt SENT evidence record; legacy is unknown."""
        import hashlib

        recipient_digest = hashlib.sha256(json.dumps(
            [command_id, recipient_id, address], ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        with _connect(self.database_path, timeout=timeout, deadline=deadline) as db:
            row = db.execute(
                "SELECT r.address,r.outcome,r.attempt_count,c.inquiry_id "
                "FROM workflow_v12_notification_recipients r JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE r.command_id=? AND r.recipient_id=?", (command_id, recipient_id)).fetchone()
            if row is None or row["address"] != address or row["outcome"] != "SENT" or row["inquiry_id"] is None:
                return False
            events = db.execute(
                "SELECT payload_json FROM workflow_v12_events WHERE inquiry_id=? AND event_type=? "
                "AND source_module='notification' AND attempt=? LIMIT 257", (row["inquiry_id"],
                    EventType.NOTIFICATION_DELIVERY_SUCCEEDED.value, row["attempt_count"])).fetchall()
        if len(events) > 256:
            return False
        matching = []
        for event in events:
            try:
                proof = json.loads(event[0]).get("notification_content")
                if (isinstance(proof, dict) and proof.get("command_id") == command_id
                        and proof.get("recipient_digest") == recipient_digest):
                    matching.append(proof)
            except (ValueError, TypeError, AttributeError):
                continue
        if len(matching) != 1:
            return False
        proof = matching[0]
        return (type(proof.get("version")) is int and proof["version"] == 1
                and type(proof.get("attempt")) is int and proof["attempt"] == row["attempt_count"]
                and proof.get("kind") == "basic" and isinstance(proof.get("content_sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", proof["content_sha256"]) is not None)

    def notification_already_created(
        self, command_id: str, inquiry_id: str, kind: NotificationKind,
        recipients: tuple[NotificationRecipient, ...], *, timeout=30, deadline=None,
    ) -> bool:
        """Keep an existing inquiry/kind command immutable; worker owns retries."""
        with _connect(self.database_path, timeout=timeout, deadline=deadline) as connection:
            command = connection.execute(
                "SELECT inquiry_id,kind FROM workflow_v12_notification_commands "
                "WHERE command_id=?", (command_id,),
            ).fetchone()
            if command is None or tuple(command) != (inquiry_id, kind.value):
                return False
            rows = connection.execute(
                "SELECT recipient_id,address,outcome FROM workflow_v12_notification_recipients "
                "WHERE command_id=?", (command_id,),
            ).fetchall()
        return bool(rows) and (
            {row["recipient_id"]: row["address"] for row in rows}
            == {item.recipient_id: item.address for item in recipients}
        )

    def enqueue_notification(self, command: NotificationCommand, *, timeout=30, deadline=None, defer_stale_review=False) -> None:
        if not command.recipients:
            raise ValueError("notification requires at least one recipient")
        if command.created_at.tzinfo is None:
            raise ValueError("notification timestamp must be timezone-aware")
        from .notification_review import review_reason
        suppression = review_reason(command, command.created_at)
        if defer_stale_review and suppression == "EVIDENCE_STALE":
            suppression = None  # Dispatch still requires the original current review.
        event = WorkflowEvent(
            _new_id("evt"), command.inquiry_id,
            EventType.NOTIFICATION_COMMAND_CREATED,
            command.created_at, "workflow",
        )
        with _transaction(self.database_path, timeout=timeout, deadline=deadline) as connection:
            if _legacy_notice_protected(connection, command.review):
                suppression = "INCIDENT_ALREADY_NOTIFIED"
            cursor = connection.execute(
                "INSERT OR IGNORE INTO workflow_v12_notification_commands "
                "(command_id, inquiry_id, kind, subject, text_body, html_body, "
                "created_at, payload_version, review_json, suppression_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    command.command_id,
                    command.inquiry_id,
                    command.kind.value,
                    command.subject,
                    command.text_body,
                    command.html_body,
                    _time_text(command.created_at),
                    command.payload_version, command.review, suppression,
                ),
            )
            inserted = cursor.rowcount == 1
            if not inserted:
                # Content and recipients are the command's identity; the
                # creation time is not. An inquiry can legitimately be routed
                # again -- a failed purchase draft does exactly that -- and the
                # command id is derived from inquiry+kind, so the second route
                # re-enqueues the same command with a fresh timestamp. Comparing
                # that timestamp raised here, before the purchase leg it was
                # meant to follow, and stopped the whole runtime. The persisted
                # timestamp is deliberately kept: it records when this
                # notification was first raised, and delivered recipients stay
                # delivered.
                existing = connection.execute(
                    "SELECT inquiry_id, kind, subject, text_body, html_body, "
                    "payload_version FROM workflow_v12_notification_commands "
                    "WHERE command_id=?",
                    (command.command_id,),
                ).fetchone()
                expected = (
                    command.inquiry_id, command.kind.value, command.subject,
                    command.text_body, command.html_body, command.payload_version,
                )
                if existing is None or tuple(existing) != expected:
                    raise V12DatabaseError("notification command idempotency conflict")
                persisted_recipients = {
                    item["recipient_id"]: item["address"]
                    for item in connection.execute(
                        "SELECT recipient_id, address FROM workflow_v12_notification_recipients "
                        "WHERE command_id=?",
                        (command.command_id,),
                    ).fetchall()
                }
                requested_recipients = {
                    item.recipient_id: item.address for item in command.recipients
                }
                if persisted_recipients != requested_recipients:
                    raise V12DatabaseError("notification recipient idempotency conflict")
            for recipient in command.recipients:
                if inserted:
                    connection.execute(
                        "INSERT INTO workflow_v12_notification_recipients "
                        "(command_id, recipient_id, address, outcome, attempt_count) "
                        "VALUES (?, ?, ?, ?, 0)",
                        (command.command_id, recipient.recipient_id, recipient.address,
                            "SUPPRESSED" if suppression else "OPERATIONAL_PENDING" if command.inquiry_id is None else "PENDING"),
                    )
                else:
                    prior = connection.execute(
                        "SELECT address FROM workflow_v12_notification_recipients "
                        "WHERE command_id=? AND recipient_id=?",
                        (command.command_id, recipient.recipient_id),
                    ).fetchone()
                    if prior is None or prior[0] != recipient.address:
                        raise V12DatabaseError("notification recipient idempotency conflict")
            if inserted:
                _insert_event(connection, event)

    def claim_due_notifications(
        self, *, now: datetime, limit: int = 16, scope: str = "all"
    ) -> tuple[NotificationCommand, ...]:
        """Atomically claim each recipient independently for one fake send pass."""

        if limit <= 0:
            raise ValueError("limit must be positive")
        claimed: list[NotificationCommand] = []
        with _transaction(self.database_path) as connection:
            rows = connection.execute(
                "SELECT r.command_id, r.recipient_id, r.address, c.inquiry_id, "
                "c.kind, c.subject, c.text_body, c.html_body, c.created_at, "
                "c.payload_version, c.review_json, r.attempt_count "
                "FROM workflow_v12_notification_recipients r "
                "JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE r.outcome IN ('PENDING', 'RETRYABLE_FAILURE', 'OPERATIONAL_PENDING', 'OPERATIONAL_RETRYABLE_FAILURE') "
                "AND (r.next_attempt_at IS NULL OR r.next_attempt_at <= ?) "
                "AND (?='all' OR (?='mail' AND (c.command_id LIKE 'mail-research:%' OR "
                "(coalesce(CASE WHEN json_valid(c.review_json) THEN json_extract(c.review_json,'$.module') END,'')='mail_research'))) "
                "OR (?='business' AND c.command_id NOT LIKE 'mail-research:%' AND "
                "NOT (coalesce(CASE WHEN json_valid(c.review_json) THEN json_extract(c.review_json,'$.module') END,'')='mail_research'))) "
                "ORDER BY CASE WHEN c.command_id LIKE 'business-supplement:%' THEN 1 ELSE 0 END, "
                "r.next_attempt_at, r.command_id, r.recipient_id LIMIT ?",
                (_time_text(now), scope, scope, scope, limit),
            ).fetchall()
            grouped: dict[str, tuple[sqlite3.Row, list[NotificationRecipient], list[tuple[str, int]]]] = {}
            for row in rows:
                connection.execute(
                    "UPDATE workflow_v12_notification_recipients "
                    "SET outcome=?, attempt_count=attempt_count+1 "
                    "WHERE command_id=? AND recipient_id=? "
                    "AND outcome IN ('PENDING', 'RETRYABLE_FAILURE', 'OPERATIONAL_PENDING', 'OPERATIONAL_RETRYABLE_FAILURE')",
                    ("OPERATIONAL_SENDING" if row["inquiry_id"] is None else "SENDING",
                     row["command_id"], row["recipient_id"]),
                )
                command_id = row["command_id"]
                if command_id not in grouped:
                    grouped[command_id] = (row, [], [])
                grouped[command_id][1].append(
                    NotificationRecipient(row["recipient_id"], row["address"])
                )
                grouped[command_id][2].append((row["recipient_id"], int(row["attempt_count"]) + 1))
            for row, recipients, attempts in grouped.values():
                claimed.append(
                    NotificationCommand(
                        row["command_id"], row["inquiry_id"],
                        NotificationKind(row["kind"]), tuple(recipients),
                        row["subject"], row["text_body"], row["html_body"],
                        _parse_time(row["created_at"]), row["payload_version"], row["review_json"],
                        delivery_attempts=tuple(attempts),
                    )
                )
        return tuple(claimed)

    def suppress_notification(self, command_id, recipient_id, reason, *, at):
        """Stop only unsent claims; SENT and UNKNOWN are immutable protections."""
        with _transaction(self.database_path) as db:
            changed = db.execute(
                "UPDATE workflow_v12_notification_recipients SET outcome='SUPPRESSED', next_attempt_at=NULL "
                "WHERE command_id=? AND recipient_id=? AND outcome IN ('SENDING','OPERATIONAL_SENDING')",
                (command_id, recipient_id)).rowcount
            if changed:
                db.execute("UPDATE workflow_v12_notification_commands SET suppression_reason=? WHERE command_id=?",
                           (reason, command_id))

    def quotation_unknown_ids(self):
        with _connect(self.database_path) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "workflow_v13_holds" not in tables:
                return frozenset()
            return frozenset(r[0] for r in db.execute("SELECT hold_key FROM workflow_v13_holds "
                "WHERE active=1 AND reason='UPDATE_RESULT_UNCONFIRMED'"))

    def open_document_event(self, document_key):
        """Return a stable, non-sensitive episode for the oldest unresolved write."""
        from hashlib import sha256

        with _connect(self.database_path) as db:
            row = db.execute(
                "SELECT intent_id FROM workflow_write_intents "
                "WHERE document_key=? AND state IN ('PENDING','UNKNOWN') ORDER BY created_at LIMIT 1",
                (document_key,),
            ).fetchone()
        return sha256(row[0].encode()).hexdigest() if row else None

    def quotation_event_active(self, inquiry_id, event, reason):
        with _connect(self.database_path) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "workflow_v13_holds" not in tables:
                return False
            for row in db.execute("SELECT hold_key,episode,result_json FROM workflow_v13_holds WHERE active=1 AND reason=?", (reason,)):
                if f"{row[0]}:{row[1]}" == event and json.loads(row[2]).get("inquiry_id") == inquiry_id:
                    return True
        return False

    def unknown_write_active(self, inquiry_id, event):
        with _connect(self.database_path) as db:
            purchase = db.execute("SELECT outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?", (inquiry_id,)).fetchone()
            if purchase and purchase[0] in {"SUBMIT_UNCONFIRMED", "UNKNOWN_WRITE_OUTCOME", "READ_ONLY_RECONCILIATION_REQUIRED"}:
                return True
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "workflow_v13_holds" not in tables:
                return False
            for row in db.execute("SELECT hold_key,episode,result_json FROM workflow_v13_holds WHERE active=1 AND reason='UPDATE_RESULT_UNCONFIRMED'"):
                payload = json.loads(row[2])
                marker = payload.get("quotation")
                if (f"{row[0]}:{row[1]}" == event and payload.get("inquiry_id") == inquiry_id
                        and isinstance(marker, dict) and marker.get("effect_uncertain") is True):
                    return True
        return False

    def defer_notification_review(self, command_id, recipient_id, *, not_before=None):
        with _transaction(self.database_path) as db:
            db.execute("UPDATE workflow_v12_notification_recipients SET outcome=CASE WHEN outcome='OPERATIONAL_SENDING' "
                       "THEN 'OPERATIONAL_PENDING' ELSE 'PENDING' END, attempt_count=attempt_count-1, next_attempt_at=? "
                       "WHERE command_id=? AND recipient_id=? AND outcome IN ('SENDING','OPERATIONAL_SENDING')",
                       (_time_text(not_before), command_id, recipient_id))
            db.execute("UPDATE workflow_v12_notification_commands SET suppression_reason='CURRENT_REVIEW_PENDING' WHERE command_id=?", (command_id,))

    def refresh_notification_review(self, command_id, proof):
        with _transaction(self.database_path) as db:
            db.execute("UPDATE workflow_v12_notification_commands SET review_json=? WHERE command_id=?",
                       (proof, command_id))

    def previous_incident_delivery_protected(self, review):
        with _connect(self.database_path) as db:
            if _legacy_notice_protected(db, review):
                return True
            proof = json.loads(review or "{}")
            if (proof.get("reason_code") == "INSO_AUTHENTICATION_REQUIRED"
                    and proof.get("module") == "INSO"
                    and proof.get("category") in {"manual_login", "runtime_login"}):
                # A login challenge belongs to the shared session, not one row.
                # Protect prior bound/unbound deliveries across the same unresolved episode.
                for row in db.execute("SELECT c.review_json FROM workflow_v12_notification_commands c "
                        "JOIN workflow_v12_notification_recipients r USING(command_id) "
                        "WHERE r.outcome IN ('SENT','UNKNOWN','SENDING','OPERATIONAL_SENDING')"):
                    try:
                        previous = json.loads(row[0] or "{}")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(previous, dict):
                        continue
                    if (previous.get("incident_key") != proof.get("incident_key")
                            and previous.get("module") == "INSO" and previous.get("active") is True
                            and not previous.get("recovered_at")
                            and previous.get("reason_code") == "INSO_AUTHENTICATION_REQUIRED"
                            and previous.get("category") in {"manual_login", "runtime_login"}):
                        return True
            return False

    def notification_review(self, command_id):
        with _connect(self.database_path) as db:
            row = db.execute("SELECT review_json FROM workflow_v12_notification_commands WHERE command_id=?",
                             (command_id,)).fetchone()
        return row[0] if row else None

    def active_incident_evidence(self, incident_key):
        from hashlib import sha256
        prefix = "incident:" + sha256(incident_key.encode()).hexdigest()
        with _connect(self.database_path) as db:
            row = db.execute("SELECT review_json FROM workflow_v12_notification_commands WHERE command_id LIKE ? "
                             "ORDER BY rowid DESC LIMIT 1", (prefix+":%",)).fetchone()
        proof = json.loads(row[0]) if row and row[0] else None
        return proof if proof and proof.get("active") else None

    def observe_incident(self, command, proof, *, occurrence):
        """Reuse the outbox as durable incident identity, including restarts.

        Unqualified observations are SUPPRESSED locally. Only exact completed
        cycles count; a poll/retry timestamp never becomes the incident identity.
        """
        from dataclasses import replace
        from hashlib import sha256

        from .notification_review import review_reason
        prefix = "incident:" + sha256(proof["incident_key"].encode()).hexdigest()
        with _connect(self.database_path) as db:
            prior = db.execute("SELECT command_id,review_json FROM workflow_v12_notification_commands "
                               "WHERE command_id LIKE ? ORDER BY rowid DESC LIMIT 1", (prefix+":%",)).fetchone()
        previous = json.loads(prior[1]) if prior and prior[1] else {}
        active = bool(prior) and not previous.get("recovered_at")
        episode = int(prior[0].rsplit(":", 1)[1]) if prior else 0
        if prior and not active:
            episode += 1
        command_id = prior[0] if active else f"{prefix}:{episode}"
        cycles = previous.get("cycles", []) if active else []
        if occurrence not in cycles:
            cycles = (cycles+[occurrence])[-3:]
        proof = {**proof, "cycles": cycles, "completed_cycles": len(cycles)}
        if active and previous.get("blocked_since") and proof.get("blocked_since"):
            # One outage can outlive the process. Keep the start the earlier
            # observation recorded, so the duration rule measures the outage and
            # not the time since the last restart.
            proof["blocked_since"] = previous["blocked_since"]
        reviewed = replace(command, command_id=command_id, review=json.dumps(proof, sort_keys=True), payload_version=2)
        if not active:
            self.enqueue_notification(reviewed)
        with _transaction(self.database_path) as db:
            db.execute("UPDATE workflow_v12_notification_commands SET review_json=? WHERE command_id=?",
                       (reviewed.review, command_id))
            reason = ("INCIDENT_ALREADY_NOTIFIED" if _legacy_notice_protected(db, reviewed.review)
                      else review_reason(reviewed, command.created_at))
            db.execute("UPDATE workflow_v12_notification_commands SET suppression_reason=? WHERE command_id=?",
                       (reason, command_id))
            if reason == "INCIDENT_ALREADY_NOTIFIED":
                db.execute("UPDATE workflow_v12_notification_recipients SET outcome='SUPPRESSED' "
                           "WHERE command_id=? AND outcome IN ('PENDING','OPERATIONAL_PENDING')", (command_id,))
            if reason is None:
                db.execute("UPDATE workflow_v12_notification_recipients SET outcome=CASE WHEN ? IS NULL "
                           "THEN 'OPERATIONAL_PENDING' ELSE 'PENDING' END WHERE command_id=? AND outcome='SUPPRESSED'",
                           (command.inquiry_id, command_id))
        return command_id

    def resolve_incidents(self, module, *, at, reason_code=None, within=None,
                          diagnostic_code=None):
        """Mark a recovered site's incidents inactive.

        ``within`` narrows the settlement to incidents whose evidence names no
        order or an order in that set. A scoped trial passes its own order set:
        a program-level incident is still settled, an incident that is evidence
        about an order this run never touched is left exactly as it was.
        """
        allowed = None if within is None else frozenset(within)
        with _transaction(self.database_path) as db:
            rows = db.execute("SELECT command_id,review_json FROM workflow_v12_notification_commands "
                              "WHERE command_id LIKE 'incident:%'").fetchall()
            for command_id, payload in rows:
                proof = json.loads(payload or "null")
                if not (proof and proof.get("module") == module and proof.get("active")
                        and (reason_code is None or proof.get("reason_code") == reason_code)):
                    continue
                if allowed is not None:
                    bound = proof.get("inquiry_id")
                    if bound is not None and bound not in allowed:
                        continue
                if diagnostic_code is not None:
                    diagnostic = proof.get("diagnostic")
                    if not isinstance(diagnostic, dict) or diagnostic.get("code") != diagnostic_code:
                        continue
                proof.update(active=False, recovered_at=_time_text(at))
                db.execute("UPDATE workflow_v12_notification_commands SET review_json=? WHERE command_id=?",
                           (json.dumps(proof, sort_keys=True), command_id))

    def record_notification_result(
        self,
        *,
        command_id: str,
        recipient_id: str,
        outcome: DeliveryOutcome,
        at: datetime,
        reason_code: ReasonCode | None = None,
        content_command: NotificationCommand | None = None,
        recipient_address: str | None = None,
        expected_attempt: int | None = None,
    ) -> RecipientDeliveryResult:
        if outcome not in {
            DeliveryOutcome.SENT,
            DeliveryOutcome.RETRYABLE_FAILURE,
            DeliveryOutcome.PERMANENT_FAILURE,
            DeliveryOutcome.UNKNOWN,
        }:
            raise ValueError("result outcome is not terminal")
        alert_to_raise: tuple[str, str, AlertType, ReasonCode, str, datetime] | None = None
        result: RecipientDeliveryResult
        with _transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT r.attempt_count, r.outcome, c.inquiry_id, r.address "
                "FROM workflow_v12_notification_recipients r "
                "JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE command_id=? AND recipient_id=?",
                (command_id, recipient_id),
            ).fetchone()
            if row is None:
                raise KeyError((command_id, recipient_id))
            if row["outcome"] not in {DeliveryOutcome.SENDING.value,"OPERATIONAL_SENDING"}:
                raise V12DatabaseError("recipient is not in a sending attempt")
            attempt = int(row["attempt_count"])
            if expected_attempt is not None and attempt != expected_attempt:
                raise V12DatabaseError("notification attempt identity changed")
            next_at: datetime | None = None
            persisted_outcome = outcome
            if outcome is DeliveryOutcome.RETRYABLE_FAILURE:
                if attempt <= len(_ATTEMPT_DELAYS):
                    next_at = _as_utc(at) + _ATTEMPT_DELAYS[attempt - 1]
                else:
                    persisted_outcome = DeliveryOutcome.PERMANENT_FAILURE
            connection.execute(
                "UPDATE workflow_v12_notification_recipients SET outcome=?, "
                "next_attempt_at=?, reason_code=?, last_attempt_at=? "
                "WHERE command_id=? AND recipient_id=?",
                (
                    ("OPERATIONAL_RETRYABLE_FAILURE" if row["inquiry_id"] is None
                        and persisted_outcome is DeliveryOutcome.RETRYABLE_FAILURE else persisted_outcome.value),
                    _time_text(next_at),
                    _reason(reason_code),
                    _time_text(at),
                    command_id,
                    recipient_id,
                ),
            )
            if persisted_outcome is DeliveryOutcome.SENT:
                connection.execute("UPDATE workflow_v12_notification_commands SET suppression_reason=NULL WHERE command_id=?", (command_id,))
            inquiry_id = row["inquiry_id"]
            event_type = (
                EventType.NOTIFICATION_DELIVERY_SUCCEEDED
                if persisted_outcome is DeliveryOutcome.SENT
                else EventType.NOTIFICATION_RETRY_SCHEDULED
                if persisted_outcome is DeliveryOutcome.RETRYABLE_FAILURE and next_at
                else EventType.NOTIFICATION_DELIVERY_FAILED
            )
            event = WorkflowEvent(
                _new_id("evt"), inquiry_id, event_type, at, "notification",
                reason_code=reason_code, attempt=attempt,
            )
            content_evidence = None
            if persisted_outcome is DeliveryOutcome.SENT and content_command is not None:
                import hashlib
                if (type(expected_attempt) is not int or expected_attempt <= 0
                        or dict(content_command.delivery_attempts).get(recipient_id) != expected_attempt
                        or content_command.command_id != command_id or content_command.inquiry_id != row["inquiry_id"]
                        or recipient_address != row["address"]
                        or content_command.delivery_content_kind not in {"basic", "detailed"}
                        or not any(r.recipient_id == recipient_id and r.address == recipient_address
                                   for r in content_command.recipients)):
                    raise V12DatabaseError("notification content evidence mismatch")
                digest = hashlib.sha256(json.dumps(
                    [content_command.subject, content_command.text_body, content_command.html_body],
                    ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
                recipient_digest = hashlib.sha256(json.dumps(
                    [command_id, recipient_id, recipient_address],
                    ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
                content_evidence = {"version": 1, "command_id": command_id, "recipient_digest": recipient_digest,
                                    "attempt": attempt, "kind": content_command.delivery_content_kind,
                                    "content_sha256": digest}
            _insert_event(connection, event, content_evidence=content_evidence)
            if inquiry_id is not None and persisted_outcome is not DeliveryOutcome.SENT:
                alert_to_raise = (
                    _new_id("alt"), inquiry_id, AlertType.NOTIFICATION_FAILED,
                    reason_code or ReasonCode.NOTIFICATION_UNKNOWN,
                    event.event_id, at,
                )
            if alert_to_raise:
                aid, iid, alert_type, alert_reason, event_id, raised_at = alert_to_raise
                _raise_alert(
                    connection,
                    alert_id=aid,
                    inquiry_id=iid,
                    alert_type=alert_type,
                    reason_code=alert_reason,
                    event_id=event_id,
                    at=raised_at,
                    deduplicate_by_type=True,
                    scope_key=command_id,
                )
            if inquiry_id is not None and _all_recipients_sent(connection, command_id):
                _recover_alerts(
                    connection,
                    inquiry_id,
                    AlertType.NOTIFICATION_FAILED,
                    event,
                    at,
                    scope_key=command_id,
                )
            result = RecipientDeliveryResult(
                command_id,
                recipient_id,
                persisted_outcome,
                attempt,
                at,
                reason_code=reason_code,
                next_attempt_at=next_at,
            )
        return result

    def recover_abandoned_notification_attempts(self, *, at: datetime, scope="all") -> int:
        """A crash during send is UNKNOWN and is never auto-queued again."""

        with _transaction(self.database_path) as connection:
            rows = connection.execute(
                "SELECT r.command_id, r.recipient_id FROM workflow_v12_notification_recipients r "
                "JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE r.outcome IN ('SENDING','OPERATIONAL_SENDING') "
                "AND (?='all' OR (?='mail' AND (c.command_id LIKE 'mail-research:%' OR "
                "(coalesce(CASE WHEN json_valid(c.review_json) THEN json_extract(c.review_json,'$.module') END,'')='mail_research'))) "
                "OR (?='business' AND c.command_id NOT LIKE 'mail-research:%' AND "
                "NOT (coalesce(CASE WHEN json_valid(c.review_json) THEN json_extract(c.review_json,'$.module') END,'')='mail_research')))",
                (scope, scope, scope)
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE workflow_v12_notification_recipients SET outcome='UNKNOWN', "
                    "reason_code=? WHERE command_id=? AND recipient_id=?",
                    (
                        ReasonCode.NOTIFICATION_UNKNOWN.value,
                        row["command_id"], row["recipient_id"],
                    ),
                )
                inquiry = connection.execute(
                    "SELECT inquiry_id FROM workflow_v12_notification_commands WHERE command_id=?",
                    (row["command_id"],),
                ).fetchone()
                event = WorkflowEvent(
                    _new_id("evt"), inquiry["inquiry_id"],
                    EventType.NOTIFICATION_DELIVERY_FAILED, at, "notification",
                    reason_code=ReasonCode.NOTIFICATION_UNKNOWN,
                )
                _insert_event(connection, event)
                if inquiry["inquiry_id"] is None:
                    continue
                _raise_alert(
                    connection,
                    alert_id=_new_id("alt"),
                    inquiry_id=inquiry["inquiry_id"],
                    alert_type=AlertType.NOTIFICATION_FAILED,
                    reason_code=ReasonCode.NOTIFICATION_UNKNOWN,
                    event_id=event.event_id,
                    at=at,
                    deduplicate_by_type=True,
                    scope_key=row["command_id"],
                )
            return len(rows)

    def resume_premature_source_retry(self, inquiry_id, identity, *, at, verified_source_date=None):
        """One atomic recovery of the old premature READ failure, not a manual retry."""
        from .automatic_admission import age_reason
        from .store import DEFAULT_RETRY_DELAYS
        from .v13_integration import V13HoldStore
        with _transaction(self.database_path) as db:
            row = db.execute("SELECT w.*,s.business_state FROM workflow_items w "
                "JOIN workflow_v12_inquiry_state s USING(inquiry_id) WHERE w.inquiry_id=?", (inquiry_id,)).fetchone()
            payload = json.loads(row["record_identity_json"]) if row is not None else {}
            source_date = payload.get("source_order_date") or verified_source_date
            if (row is None or row["status"] != "FAILED" or row["research_status"] != "RETRYABLE_FAILURE"
                    or row["business_state"] != BusinessState.RESEARCH_FAILED.value
                    or not 1 <= row["attempt_count"] <= len(DEFAULT_RETRY_DELAYS)
                    or row["last_error"] not in {"SOURCE_UNAVAILABLE", "RETRYABLE_FAILURE", "RESEARCH_SOURCE_FAILURE"}
                    or age_reason(row["created_at"], at, module="inquiry")
                    or age_reason(source_date, at, module="inquiry")):
                return False
            if db.execute("SELECT 1 FROM workflow_v12_purchase_state WHERE inquiry_id=?", (inquiry_id,)).fetchone():
                return False
            if db.execute("SELECT 1 FROM workflow_v12_events WHERE inquiry_id=? AND event_type IN (?,?,?,?)",
                    (inquiry_id, EventType.SAVE_DISPATCH_ARMED.value, EventType.SAVE_CLICK_COMPLETED.value,
                     EventType.SAVE_OUTCOME_UNKNOWN.value, EventType.PURCHASE_DATA_SAVED.value)).fetchone():
                return False
            if V13HoldStore(self.database_path).blocks_inquiry_retry(inquiry_id, identity):
                return False
            if not payload.get("source_order_date"):
                payload["source_order_date"] = source_date
            db.execute("UPDATE workflow_items SET status='RETRY_WAIT',next_attempt_at=?,updated_at=?,record_identity_json=? WHERE inquiry_id=?",
                       (_time_text(at), _time_text(at), json.dumps(payload,ensure_ascii=False), inquiry_id))
            db.execute("UPDATE workflow_v12_inquiry_state SET business_state=?,updated_at=? WHERE inquiry_id=?",
                       (BusinessState.RESEARCH_RETRY_WAIT.value, _time_text(at), inquiry_id))
            _insert_event(db, WorkflowEvent(_new_id("evt"), inquiry_id, EventType.RESEARCH_RETRY_SCHEDULED,
                                            at, "workflow"))
            return True

    def manual_purchase_retry_allowed(self, inquiry_id):
        try:
            state = self.business_state(inquiry_id)
        except KeyError:
            return False
        if state in {BusinessState.PURCHASE_RECORDED, BusinessState.SUBMIT_UNCONFIRMED,
                     BusinessState.STATUS_WRITE_PENDING, BusinessState.HUMAN_COMPLETED,
                     BusinessState.INTERRUPTED_POSSIBLY_SENT}:
            return False
        try:
            outcome = self.purchase_state(inquiry_id)
        except KeyError:
            outcome = None
        if outcome not in {None, PurchaseOutcome.PRE_SAVE_READY, PurchaseOutcome.AI_RECOGNIZED,
                            PurchaseOutcome.VALIDATION_FAILED}:
            return False
        return not any(event.event_type in {EventType.SAVE_DISPATCH_ARMED,
            EventType.SAVE_CLICK_COMPLETED, EventType.SAVE_OUTCOME_UNKNOWN,
            EventType.PURCHASE_DATA_SAVED} for event in self.event_history(inquiry_id))

    def reset_unsubmitted_purchase_for_manual_retry(self, inquiry_id):
        """Reset only the mutable pre-submit projection; preserve every event/receipt."""
        if not self.manual_purchase_retry_allowed(inquiry_id):
            raise ValueError("purchase retry requires a proven unsubmitted inquiry")
        with _transaction(self.database_path) as connection:
            # No business worker can overlap the serial idle command. Recheck dispatch
            # evidence in this transaction so a durable armed flag is never removed.
            armed = connection.execute(
                "SELECT 1 FROM workflow_v12_events WHERE inquiry_id=? AND event_type IN (?,?,?,?)",
                (inquiry_id, EventType.SAVE_DISPATCH_ARMED.value, EventType.SAVE_CLICK_COMPLETED.value,
                 EventType.SAVE_OUTCOME_UNKNOWN.value, EventType.PURCHASE_DATA_SAVED.value)).fetchone()
            if armed:
                raise ValueError("purchase dispatch evidence blocks retry")
            connection.execute("DELETE FROM workflow_v12_purchase_state WHERE inquiry_id=? AND outcome IN (?,?,?)",
                (inquiry_id, PurchaseOutcome.PRE_SAVE_READY.value, PurchaseOutcome.AI_RECOGNIZED.value,
                 PurchaseOutcome.VALIDATION_FAILED.value))

    def set_purchase_state(
        self,
        inquiry_id: str,
        command_id: str,
        outcome: PurchaseOutcome,
        *,
        at: datetime,
        reason_code: ReasonCode | None = None,
        saved_record_ref: str | None = None,
    ) -> None:
        if outcome not in {
            PurchaseOutcome.PRE_SAVE_READY,
            PurchaseOutcome.AI_RECOGNIZED,
            PurchaseOutcome.VALIDATION_FAILED,
        }:
            raise V12DatabaseError("purchase result requires a guarded transition")
        with _transaction(self.database_path) as connection:
            current = connection.execute(
                "SELECT outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
            if current is None:
                allowed = {PurchaseOutcome.PRE_SAVE_READY.value}
            elif current["outcome"] == PurchaseOutcome.PRE_SAVE_READY.value:
                allowed = {
                    PurchaseOutcome.AI_RECOGNIZED.value,
                    PurchaseOutcome.VALIDATION_FAILED.value,
                }
            else:
                allowed = set()
            if outcome.value not in allowed:
                raise V12DatabaseError("purchase state transition is not allowed")
            connection.execute(
                "INSERT INTO workflow_v12_purchase_state "
                "(inquiry_id, command_id, outcome, reason_code, saved_record_ref, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(inquiry_id) DO UPDATE SET "
                "command_id=excluded.command_id, outcome=excluded.outcome, "
                "reason_code=excluded.reason_code, saved_record_ref=excluded.saved_record_ref, "
                "updated_at=excluded.updated_at",
                (
                    inquiry_id, command_id, outcome.value, _reason(reason_code),
                    _safe_ref(saved_record_ref), _time_text(at),
                ),
            )
            event_type = {
                PurchaseOutcome.PRE_SAVE_READY: EventType.PURCHASE_DRAFT_STARTED,
                PurchaseOutcome.AI_RECOGNIZED: EventType.AI_RECOGNITION_READY,
                PurchaseOutcome.VALIDATION_FAILED: EventType.AI_RECOGNITION_MISMATCH,
            }[outcome]
            event = WorkflowEvent(
                _new_id("evt"), inquiry_id, event_type, at, "inso",
                reason_code=reason_code,
            )
            _insert_event(connection, event)
            if outcome is PurchaseOutcome.VALIDATION_FAILED:
                _raise_alert(
                    connection,
                    alert_id=_new_id("alt"), inquiry_id=inquiry_id,
                    alert_type=AlertType.PURCHASE_EXCEPTION,
                    reason_code=reason_code or ReasonCode.AI_RECOGNITION_MISMATCH,
                    event_id=event.event_id, at=at, deduplicate_by_type=True,
                    scope_key="ai-recognition",
                )

    def begin_save_dispatch(
        self, inquiry_id: str, *, at: datetime, save_and_send: bool = False,
    ) -> None:
        """Persist UNKNOWN before a future dispatch boundary; never dispatches."""

        event = WorkflowEvent(
            _new_id("evt"), inquiry_id, EventType.SAVE_OUTCOME_UNKNOWN,
            at, "workflow", reason_code=ReasonCode.SAVE_OUTCOME_UNKNOWN,
        )
        with _transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT command_id, outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
            if row is None or row["outcome"] != PurchaseOutcome.AI_RECOGNIZED.value:
                raise V12DatabaseError("AI recognition is required before Save Data")
            connection.execute(
                "UPDATE workflow_v12_purchase_state SET outcome=?, reason_code=?, "
                "saved_record_ref=NULL, updated_at=? WHERE inquiry_id=?",
                (
                    PurchaseOutcome.UNKNOWN_WRITE_OUTCOME.value,
                    ReasonCode.SAVE_OUTCOME_UNKNOWN.value,
                    _time_text(at), inquiry_id,
                ),
            )
            _insert_event(connection, event)
            if save_and_send:
                _insert_event(connection, WorkflowEvent(
                    _new_id("evt"), inquiry_id, EventType.SAVE_DISPATCH_ARMED,
                    at, "inso",
                ))
            _raise_alert(
                connection,
                alert_id=_new_id("alt"), inquiry_id=inquiry_id,
                alert_type=AlertType.PURCHASE_EXCEPTION,
                reason_code=ReasonCode.SAVE_OUTCOME_UNKNOWN,
                event_id=event.event_id, at=at, deduplicate_by_type=True,
                scope_key="save-outcome",
            )

    def record_submit_click(self, inquiry_id: str, *, at: datetime) -> None:
        """Receipt only AFTER native click returns; arming alone is not proof."""
        with _transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?", (inquiry_id,),
            ).fetchone()
            armed = connection.execute(
                "SELECT COUNT(*) FROM workflow_v12_events WHERE inquiry_id=? AND event_type='SAVE_DISPATCH_ARMED'",
                (inquiry_id,),
            ).fetchone()[0]
            clicked = connection.execute(
                "SELECT COUNT(*) FROM workflow_v12_events WHERE inquiry_id=? AND event_type='SAVE_CLICK_COMPLETED'",
                (inquiry_id,),
            ).fetchone()[0]
            if row is None or row[0] != PurchaseOutcome.UNKNOWN_WRITE_OUTCOME.value or armed != 1 or clicked:
                raise V12DatabaseError("unique durable dispatch is required for a click receipt")
            _insert_event(connection, WorkflowEvent(_new_id("evt"), inquiry_id,
                EventType.SAVE_CLICK_COMPLETED, at, "inso"))

    def submit_click_proven(self, inquiry_id: str) -> bool:
        history = self.event_history(inquiry_id)
        return (sum(e.event_type is EventType.SAVE_DISPATCH_ARMED for e in history) == 1
                and sum(e.event_type is EventType.SAVE_CLICK_COMPLETED for e in history) == 1)

    def mark_submit_unconfirmed(self, inquiry_id: str, *, at: datetime) -> PurchaseOutcome:
        if not self.submit_click_proven(inquiry_id):
            return self.purchase_state(inquiry_id)
        with _transaction(self.database_path) as connection:
            connection.execute("UPDATE workflow_v12_purchase_state SET outcome=?,updated_at=? "
                "WHERE inquiry_id=? AND outcome IN ('UNKNOWN_WRITE_OUTCOME','READ_ONLY_RECONCILIATION_REQUIRED','MANUAL_REVIEW')",
                (PurchaseOutcome.SUBMIT_UNCONFIRMED.value, _time_text(at), inquiry_id))
        return self.purchase_state(inquiry_id)

    def reconcile_unknown_save(
        self,
        inquiry_id: str,
        reconciler: ReadOnlySaveReconciler,
        *,
        at: datetime,
        owner_confirmed_sent: bool = False,
    ) -> PurchaseOutcome:
        """Apply only a typed read-only result; raw exceptions never persist."""

        current = self._purchase_outcome(inquiry_id)
        manual_confirmation = owner_confirmed_sent and current is PurchaseOutcome.MANUAL_REVIEW
        if current is PurchaseOutcome.UNKNOWN_WRITE_OUTCOME:
            self._transition_reconciliation_required(inquiry_id, at)
        elif current is not PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED and not manual_confirmation:
            raise V12DatabaseError("save reconciliation is not required")
        try:
            result = reconciler.reconcile(inquiry_id)
        except Exception as exc:  # noqa: BLE001 - fail closed on reconciler errors
            del exc
            result = ReconciliationResult(
                ReconciliationOutcome.UNKNOWN,
                at,
                reason_code=ReasonCode.RECONCILIATION_UNREADABLE,
            )
        target: PurchaseOutcome
        event_type: EventType
        reason = result.reason_code
        saved_ref = None
        if result.outcome is ReconciliationOutcome.CONFIRMED_SAVED:
            required_fields = {"mpn", "brand", "quantity"}
            save_and_send = any(event.event_type is EventType.SAVE_DISPATCH_ARMED
                                for event in self.event_history(inquiry_id))
            if save_and_send:
                required_fields = {"mpn", "submission_time", "new_record"}
            if manual_confirmation:
                required_fields = {"mpn", "quantity", "submission_time", "sent_status"}
            if (
                not _safe_ref(result.saved_record_ref)
                or result.candidate_count != 1
                or ((save_and_send or manual_confirmation) and not result.authoritative)
                or (manual_confirmation and not save_and_send)
                or not required_fields.issubset(result.verified_fields)
            ):
                target = PurchaseOutcome.MANUAL_REVIEW
                event_type = EventType.RECONCILIATION_AMBIGUOUS
                reason = ReasonCode.RECONCILIATION_UNREADABLE
            else:
                target = PurchaseOutcome.SAVED
                event_type = EventType.RECONCILIATION_CONFIRMED_SAVED
                saved_ref = result.saved_record_ref
        elif result.outcome is ReconciliationOutcome.CONFIRMED_NOT_SAVED:
            if manual_confirmation or not result.authoritative or result.candidate_count != 0:
                target = PurchaseOutcome.MANUAL_REVIEW
                event_type = EventType.RECONCILIATION_AMBIGUOUS
                reason = ReasonCode.RECONCILIATION_UNREADABLE
            else:
                target = PurchaseOutcome.CONFIRMED_NOT_SAVED
                event_type = EventType.RECONCILIATION_CONFIRMED_NOT_SAVED
        else:
            target = PurchaseOutcome.MANUAL_REVIEW
            event_type = EventType.RECONCILIATION_AMBIGUOUS
            reason = reason or (
                ReasonCode.RECONCILIATION_AMBIGUOUS
                if result.outcome is ReconciliationOutcome.AMBIGUOUS
                else ReasonCode.RECONCILIATION_UNREADABLE
            )
        if target is not PurchaseOutcome.SAVED and self.submit_click_proven(inquiry_id):
            target = PurchaseOutcome.SUBMIT_UNCONFIRMED
        event = WorkflowEvent(
            _new_id("evt"), inquiry_id, event_type, result.reconciled_at,
            "inso", reason_code=reason,
        )
        with _transaction(self.database_path) as connection:
            connection.execute(
                "UPDATE workflow_v12_purchase_state SET outcome=?, reason_code=?, "
                "saved_record_ref=?, updated_at=? WHERE inquiry_id=?",
                (target.value, _reason(reason), _safe_ref(saved_ref), _time_text(at), inquiry_id),
            )
            _insert_event(connection, event)
            if target is PurchaseOutcome.SAVED:
                if manual_confirmation:
                    _insert_event(connection, WorkflowEvent(
                        _new_id("evt"), inquiry_id, EventType.HUMAN_RESOLUTION_RECORDED,
                        at, "workflow",
                    ))
                _recover_alerts(
                    connection, inquiry_id, AlertType.PURCHASE_EXCEPTION, event,
                    result.reconciled_at, scope_key="save-outcome",
                )
            elif target is PurchaseOutcome.MANUAL_REVIEW:
                _raise_alert(
                    connection,
                    alert_id=_new_id("alt"), inquiry_id=inquiry_id,
                    alert_type=AlertType.PURCHASE_EXCEPTION,
                    reason_code=reason or ReasonCode.RECONCILIATION_AMBIGUOUS,
                    event_id=event.event_id, at=result.reconciled_at,
                    deduplicate_by_type=True,
                    scope_key="save-outcome",
                )
        return target

    def rearm_after_confirmed_absence(
        self, inquiry_id: str, *, operator_acknowledged: bool, at: datetime
    ) -> None:
        if not operator_acknowledged:
            raise V12DatabaseError("operator acknowledgement is required")
        event = WorkflowEvent(
            _new_id("evt"), inquiry_id, EventType.HUMAN_RESOLUTION_RECORDED,
            at, "workflow", reason_code=ReasonCode.SAVE_OUTCOME_UNKNOWN,
        )
        with _transaction(self.database_path) as connection:
            row = connection.execute(
                "SELECT outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
            if row is None or row["outcome"] != PurchaseOutcome.CONFIRMED_NOT_SAVED.value:
                raise V12DatabaseError("authoritative absence has not been confirmed")
            connection.execute(
                "UPDATE workflow_v12_purchase_state SET outcome=?, reason_code=NULL, updated_at=? "
                "WHERE inquiry_id=?",
                (PurchaseOutcome.AI_RECOGNIZED.value, _time_text(at), inquiry_id),
            )
            _insert_event(connection, event)
            _recover_alerts(
                connection, inquiry_id, AlertType.PURCHASE_EXCEPTION, event, at,
                scope_key="save-outcome",
            )

    def active_alerts(self, inquiry_id: str) -> tuple[ActiveAlertDTO, ...]:
        with _connect(self.database_path) as connection:
            rows = connection.execute(
                "SELECT alert_id, inquiry_id, alert_type, reason_code, raised_at, active "
                "FROM workflow_v12_active_alerts WHERE inquiry_id=? AND active=1 "
                "ORDER BY raised_at DESC, rowid DESC",
                (inquiry_id,),
            ).fetchall()
        return tuple(
            ActiveAlertDTO(
                row["alert_id"], row["inquiry_id"], AlertType(row["alert_type"]),
                ReasonCode(row["reason_code"]), _parse_time(row["raised_at"]),
                bool(row["active"]),
            )
            for row in rows
        )

    def latest_active_alert(self, inquiry_id: str) -> ActiveAlertDTO | None:
        rows = self.active_alerts(inquiry_id)
        return rows[0] if rows else None

    def business_state(self, inquiry_id: str) -> BusinessState:
        with _connect(self.database_path) as connection:
            row = connection.execute(
                "SELECT business_state FROM workflow_v12_inquiry_state WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
        if row is None:
            raise KeyError(inquiry_id)
        return BusinessState(row["business_state"])

    def duplicate_confirmation_pending(self, inquiry_id: str) -> bool:
        """Only retry an unresolved lookup, never an already-decided route."""
        with _connect(self.database_path) as connection:
            row = connection.execute(
                "SELECT d.outcome FROM workflow_v12_inquiry_state s "
                "JOIN workflow_v12_duplicate_results d ON d.inquiry_id=s.inquiry_id "
                "WHERE s.inquiry_id=? AND s.business_state=? "
                "ORDER BY d.checked_at DESC, d.rowid DESC LIMIT 1",
                (inquiry_id, BusinessState.ROUTING.value),
            ).fetchone()
        return row is not None and row["outcome"] != DuplicateOutcome.CONFIRMED.value

    def order_summary(self, inquiry_id: str) -> OrderSummaryDTO:
        state = self.business_state(inquiry_id)
        return OrderSummaryDTO(
            inquiry_id,
            state,
            _business_label(state),
            self.latest_active_alert(inquiry_id),
        )

    def research_failure_reason(self, inquiry_id: str) -> str | None:
        with _connect(self.database_path) as connection:
            row = connection.execute(
                "SELECT last_error FROM workflow_items WHERE inquiry_id=? AND status='FAILED'",
                (inquiry_id,),
            ).fetchone()
        return row["last_error"] if row else None

    def event_history(self, inquiry_id: str) -> tuple[WorkflowEvent, ...]:
        with _connect(self.database_path) as connection:
            rows = connection.execute(
                "SELECT event_id, inquiry_id, event_type, occurred_at, source_module, "
                "reason_code, attempt, evidence_ref FROM workflow_v12_events "
                "WHERE inquiry_id=? ORDER BY occurred_at, event_id",
                (inquiry_id,),
            ).fetchall()
        return tuple(
            WorkflowEvent(
                row["event_id"], row["inquiry_id"], EventType(row["event_type"]),
                _parse_time(row["occurred_at"]), row["source_module"],
                _as_reason(row["reason_code"]), row["attempt"], row["evidence_ref"],
            )
            for row in rows
        )

    def notifications_settled(self, inquiry_id: str) -> bool:
        """No required delivery for this row remains pending or unconfirmed."""
        with _connect(self.database_path) as connection:
            return connection.execute(
                "SELECT 1 FROM workflow_v12_notification_recipients r "
                "JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE c.inquiry_id=? AND r.outcome NOT IN ('SENT','SUPPRESSED') LIMIT 1",
                (inquiry_id,),
            ).fetchone() is None

    def recipient_results(self, command_id: str) -> tuple[RecipientDeliveryResult, ...]:
        with _connect(self.database_path) as connection:
            rows = connection.execute(
                "SELECT r.recipient_id, r.outcome, r.attempt_count, r.next_attempt_at, "
                "r.reason_code, r.last_attempt_at, c.created_at "
                "FROM workflow_v12_notification_recipients r "
                "JOIN workflow_v12_notification_commands c USING(command_id) "
                "WHERE r.command_id=? "
                "ORDER BY recipient_id",
                (command_id,),
            ).fetchall()
        return tuple(
            RecipientDeliveryResult(
                command_id,
                row["recipient_id"],
                DeliveryOutcome(row["outcome"].removeprefix("OPERATIONAL_")),
                int(row["attempt_count"]),
                _parse_time(row["last_attempt_at"])
                if row["last_attempt_at"] else _parse_time(row["created_at"]),
                reason_code=ReasonCode(row["reason_code"])
                if row["reason_code"] else None,
                next_attempt_at=_parse_time(row["next_attempt_at"])
                if row["next_attempt_at"] else None,
            )
            for row in rows
        )

    def purchase_state(self, inquiry_id: str) -> PurchaseOutcome:
        return self._purchase_outcome(inquiry_id)

    def _purchase_outcome(self, inquiry_id: str) -> PurchaseOutcome:
        with _connect(self.database_path) as connection:
            row = connection.execute(
                "SELECT outcome FROM workflow_v12_purchase_state WHERE inquiry_id=?",
                (inquiry_id,),
            ).fetchone()
        if row is None:
            raise KeyError(inquiry_id)
        return PurchaseOutcome(row["outcome"])

    def _transition_reconciliation_required(self, inquiry_id: str, at: datetime) -> None:
        event = WorkflowEvent(
            _new_id("evt"), inquiry_id, EventType.RECONCILIATION_STARTED,
            at, "workflow", reason_code=ReasonCode.SAVE_OUTCOME_UNKNOWN,
        )
        with _transaction(self.database_path) as connection:
            connection.execute(
                "UPDATE workflow_v12_purchase_state SET outcome=?, updated_at=? "
                "WHERE inquiry_id=? AND outcome=?",
                (
                    PurchaseOutcome.READ_ONLY_RECONCILIATION_REQUIRED.value,
                    _time_text(at), inquiry_id,
                    PurchaseOutcome.UNKNOWN_WRITE_OUTCOME.value,
                ),
            )
            _insert_event(connection, event)


class ReadOnlySaveReconciler:
    """Structural interface documented as an ABC-free fake/live boundary."""

    def reconcile(self, inquiry_id: str) -> ReconciliationResult:
        raise NotImplementedError


class FakeSaveReconciler(ReadOnlySaveReconciler):
    def __init__(self, result: ReconciliationResult | None = None, *, error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls: list[str] = []

    def reconcile(self, inquiry_id: str) -> ReconciliationResult:
        self.calls.append(inquiry_id)
        if self.error is not None:
            raise self.error
        if self.result is None:
            return ReconciliationResult(
                ReconciliationOutcome.UNKNOWN,
                datetime.now(UTC),
                reason_code=ReasonCode.RECONCILIATION_UNREADABLE,
            )
        return self.result


def _create_v12_schema(connection: sqlite3.Connection) -> None:
    ddl = [
        """CREATE TABLE workflow_v12_schema_migrations (
            version INTEGER PRIMARY KEY, migration_id TEXT NOT NULL UNIQUE,
            applied_at TEXT NOT NULL)""",
        """CREATE TABLE workflow_v12_inquiry_state (
            inquiry_id TEXT PRIMARY KEY REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            business_state TEXT NOT NULL, customer_name TEXT,
            customer_name_source TEXT, updated_at TEXT NOT NULL)""",
        """CREATE TABLE workflow_v12_events (
            event_id TEXT PRIMARY KEY,
            inquiry_id TEXT NOT NULL REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            event_type TEXT NOT NULL, occurred_at TEXT NOT NULL, source_module TEXT NOT NULL,
            schema_version INTEGER NOT NULL, reason_code TEXT, attempt INTEGER,
            evidence_ref TEXT, payload_json TEXT NOT NULL)""",
        """CREATE TRIGGER workflow_v12_events_no_update
            BEFORE UPDATE ON workflow_v12_events
            BEGIN SELECT RAISE(ABORT, 'workflow events are append-only'); END""",
        """CREATE TRIGGER workflow_v12_events_no_delete
            BEFORE DELETE ON workflow_v12_events
            BEGIN SELECT RAISE(ABORT, 'workflow events are append-only'); END""",
        (
            "CREATE INDEX workflow_v12_events_inquiry_time "
            "ON workflow_v12_events(inquiry_id, occurred_at, event_id)"
        ),
        """CREATE TABLE workflow_v12_active_alerts (
            alert_id TEXT PRIMARY KEY,
            inquiry_id TEXT NOT NULL REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            alert_type TEXT NOT NULL, reason_code TEXT NOT NULL,
            raised_event_id TEXT NOT NULL REFERENCES workflow_v12_events(event_id),
            active INTEGER NOT NULL CHECK(active IN (0,1)), raised_at TEXT NOT NULL,
            recovered_at TEXT, recovered_by_event_id TEXT REFERENCES workflow_v12_events(event_id),
            scope_key TEXT NOT NULL DEFAULT '')""",
        (
            "CREATE INDEX workflow_v12_alerts_active "
            "ON workflow_v12_active_alerts(inquiry_id, active, raised_at)"
        ),
        """CREATE TABLE workflow_v12_duplicate_results (
            result_id TEXT PRIMARY KEY,
            inquiry_id TEXT NOT NULL REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            outcome TEXT NOT NULL, repeated INTEGER CHECK(repeated IN (0,1)),
            target_mpn_canonical TEXT NOT NULL, historical_date TEXT, historical_mpn TEXT,
            historical_quantity INTEGER, quantity_equal INTEGER CHECK(quantity_equal IN (0,1)),
            creator TEXT, inso_quote TEXT, currency TEXT, checked_at TEXT NOT NULL,
            evidence_ref TEXT, reason_code TEXT)""",
        """CREATE TABLE workflow_v12_notification_commands (
            command_id TEXT PRIMARY KEY,
            inquiry_id TEXT NOT NULL REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            kind TEXT NOT NULL, subject TEXT NOT NULL, text_body TEXT NOT NULL,
            html_body TEXT, created_at TEXT NOT NULL, payload_version INTEGER NOT NULL, review_json TEXT, suppression_reason TEXT)""",
        """CREATE TABLE workflow_v12_notification_recipients (
            command_id TEXT NOT NULL REFERENCES workflow_v12_notification_commands(command_id) ON DELETE RESTRICT,
            recipient_id TEXT NOT NULL, address TEXT NOT NULL, outcome TEXT NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, reason_code TEXT,
            last_attempt_at TEXT, PRIMARY KEY(command_id, recipient_id))""",
        (
            "CREATE INDEX workflow_v12_notification_due "
            "ON workflow_v12_notification_recipients(outcome, next_attempt_at)"
        ),
        """CREATE TABLE workflow_v12_purchase_state (
            inquiry_id TEXT PRIMARY KEY REFERENCES workflow_items(inquiry_id) ON DELETE RESTRICT,
            command_id TEXT NOT NULL, outcome TEXT NOT NULL, reason_code TEXT,
            saved_record_ref TEXT, evidence_ref TEXT, updated_at TEXT NOT NULL)""",
    ]
    for statement in ddl:
        connection.execute(statement)


def _legacy_notice_protected(connection, review):
    try:
        proof = json.loads(review) if review else {}
    except (TypeError, ValueError):
        return True
    if not isinstance(proof, dict):
        return True
    aliases = proof.get("legacy_commands", ())
    if not aliases:
        return False
    if not isinstance(aliases, (list, tuple)) or len(aliases) > 8 or any(not isinstance(x, str) for x in aliases):
        return True  # malformed alias evidence never permits sending
    placeholders = ",".join("?" for _ in aliases)
    return connection.execute("SELECT 1 FROM workflow_v12_notification_recipients WHERE command_id IN ("
        + placeholders + ") AND outcome IN ('SENT','UNKNOWN','SENDING','OPERATIONAL_SENDING') LIMIT 1", tuple(aliases)).fetchone() is not None


def _migrate_notification_review(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(workflow_v12_notification_commands)")}
    for column in ("review_json", "suppression_reason"):
        if column not in columns:
            connection.execute(f"ALTER TABLE workflow_v12_notification_commands ADD COLUMN {column} TEXT")
    connection.commit()


def _verify_v1_baseline(connection: sqlite3.Connection) -> None:
    tables = tuple(
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    )
    if tables != ("workflow_items",):
        raise V12SchemaMismatch("database does not match the supported V1.1 baseline")
    columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(workflow_items)"))
    if columns != V1_WORKFLOW_COLUMNS:
        raise V12SchemaMismatch("V1.1 workflow table columns are not the expected baseline")
    create_sql = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='workflow_items'"
    ).fetchone()[0]
    required_sql = (
        "'QUEUED'", "'RESEARCHING'", "'RETRY_WAIT'", "'COMPLETED'",
        "'MANUAL_REVIEW'", "'FAILED'", "UNIQUE (spreadsheet, worksheet, row_number)",
    )
    normalized = " ".join(create_sql.upper().split())
    if any(fragment.upper() not in normalized for fragment in required_sql):
        raise V12SchemaMismatch("V1.1 workflow constraints are not the expected baseline")
    _verify_integrity(connection)


def _verify_backup_schema(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA user_version").fetchone()[0] == V12_SCHEMA_VERSION:
        _verify_v12_schema(connection)
        _verify_integrity(connection)
    else:
        _verify_v1_baseline(connection)


def _verify_v12_schema(connection: sqlite3.Connection) -> None:
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version != V12_SCHEMA_VERSION:
        raise V12SchemaMismatch("V1.2 schema version is not committed")
    required = {
        "workflow_items",
        "workflow_v12_schema_migrations",
        "workflow_v12_inquiry_state",
        "workflow_v12_events",
        "workflow_v12_active_alerts",
        "workflow_v12_duplicate_results",
        "workflow_v12_notification_commands",
        "workflow_v12_notification_recipients",
        "workflow_v12_purchase_state",
    }
    present = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not required.issubset(present):
        raise V12SchemaMismatch("V1.2 schema is incomplete")
    inquiry_columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(workflow_v12_inquiry_state)")
    }
    if not {"customer_name", "customer_name_source"}.issubset(inquiry_columns):
        raise V12SchemaMismatch("V1.2 customer snapshot columns are missing")
    triggers = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        )
    }
    if not {
        "workflow_v12_events_no_update",
        "workflow_v12_events_no_delete",
    }.issubset(triggers):
        raise V12SchemaMismatch("V1.2 event append-only guards are missing")
    migration = connection.execute(
        "SELECT migration_id FROM workflow_v12_schema_migrations WHERE version=?",
        (V12_SCHEMA_VERSION,),
    ).fetchone()
    if migration is None or migration[0] != "v1_2_additive_001":
        raise V12SchemaMismatch("V1.2 migration record is missing")


def _insert_event(connection: sqlite3.Connection, event: WorkflowEvent, *, content_evidence=None) -> None:
    if event.inquiry_id is None:
        return  # Operational notifications have no fabricated business inquiry.
    if event.occurred_at.tzinfo is None:
        raise ValueError("event timestamp must be timezone-aware")
    if event.attempt is not None and event.attempt < 0:
        raise ValueError("event attempt must be nonnegative")
    if event.source_module not in {"workflow", "inso", "notification", "sheets", "launcher"}:
        raise ValueError("event source module is not allowlisted")
    evidence_ref = (
        None
        if event.evidence_ref is None
        else validate_evidence_reference(event.evidence_ref)
    )
    safe_payload = {
        "reason_code": _reason(event.reason_code),
        "attempt": event.attempt,
        "evidence_ref": evidence_ref,
    }
    if content_evidence is not None:
        safe_payload["notification_content"] = content_evidence
    connection.execute(
        "INSERT INTO workflow_v12_events "
        "(event_id, inquiry_id, event_type, occurred_at, source_module, schema_version, "
        "reason_code, attempt, evidence_ref, payload_json) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
        (
            event.event_id,
            event.inquiry_id,
            event.event_type.value,
            _time_text(event.occurred_at),
            event.source_module,
            _reason(event.reason_code),
            event.attempt,
            evidence_ref,
            json.dumps(safe_payload, sort_keys=True, separators=(",", ":")),
        ),
    )


def _raise_alert(
    connection: sqlite3.Connection,
    *,
    alert_id: str,
    inquiry_id: str,
    alert_type: AlertType,
    reason_code: ReasonCode,
    event_id: str,
    at: datetime,
    deduplicate_by_type: bool = False,
    scope_key: str = "",
) -> None:
    if deduplicate_by_type:
        existing = connection.execute(
            "SELECT alert_id FROM workflow_v12_active_alerts "
            "WHERE inquiry_id=? AND alert_type=? AND scope_key=? AND active=1 LIMIT 1",
            (inquiry_id, alert_type.value, scope_key),
        ).fetchone()
        if existing is not None:
            return
    connection.execute(
        "INSERT INTO workflow_v12_active_alerts "
        "(alert_id, inquiry_id, alert_type, reason_code, raised_event_id, active, raised_at, scope_key) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
        (alert_id, inquiry_id, alert_type.value, reason_code.value, event_id, _time_text(at), scope_key),
    )


def _recover_alerts(
    connection: sqlite3.Connection,
    inquiry_id: str,
    alert_type: AlertType,
    event: WorkflowEvent,
    at: datetime,
    scope_key: str | None = None,
) -> None:
    scope_clause = "" if scope_key is None else " AND scope_key=?"
    parameters: tuple[object, ...] = (
        _time_text(at), event.event_id, inquiry_id, alert_type.value
    )
    if scope_key is not None:
        parameters += (scope_key,)
    cursor = connection.execute(
        "UPDATE workflow_v12_active_alerts SET active=0, recovered_at=?, recovered_by_event_id=? "
        "WHERE inquiry_id=? AND alert_type=? AND active=1" + scope_clause,
        parameters,
    )
    if cursor.rowcount == 0:
        return
    # A separate event preserves recovery in the append-only history.
    recovery_event = WorkflowEvent(
        _new_id("evt"), inquiry_id, EventType.ALERT_RECOVERED, at,
        "workflow", reason_code=event.reason_code,
    )
    _insert_event(connection, recovery_event)


def _all_recipients_sent(connection: sqlite3.Connection, command_id: str) -> bool:
    row = connection.execute(
        "SELECT count(*), sum(CASE WHEN outcome='SENT' THEN 1 ELSE 0 END) "
        "FROM workflow_v12_notification_recipients WHERE command_id=?",
        (command_id,),
    ).fetchone()
    return bool(row[0]) and row[0] == row[1]


#: Bounded retry for a *contended* `BEGIN IMMEDIATE`. Measured on this host: a
#: sibling connection (the GUI projection reads the same ledger) can hold the
#: write lock past the connection timeout, and the refusal is then transient.
#: Four attempts and 0.35 s total: long enough for the sibling to finish, short
#: enough that a real problem still surfaces inside one poll tick.
_BEGIN_RETRY_DELAYS: tuple[float, ...] = (0.02, 0.05, 0.08, 0.20)

#: Only contention is retried. SQLITE_READONLY is *not* in this set: a ledger
#: that cannot be written will not become writable 20 ms later, and retrying it
#: would delay the fail-closed path while hiding the real fault. Nothing has
#: been dispatched at BEGIN time, so a retry can never replay a business effect.
_BEGIN_RETRY_CODES = frozenset({
    getattr(sqlite3, "SQLITE_BUSY", 5),
    getattr(sqlite3, "SQLITE_LOCKED", 6),
})


def _retryable_begin(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        # Extended codes (e.g. SQLITE_BUSY_SNAPSHOT) share the low byte.
        return (code & 0xFF) in _BEGIN_RETRY_CODES
    text = str(exc).casefold()
    return "locked" in text or "busy" in text


def _transaction(database_path: Path, *, timeout=30, deadline=None):
    connection = _connect(database_path, timeout=timeout, deadline=deadline)

    class Transaction:
        def __enter__(self) -> sqlite3.Connection:
            nonlocal connection
            attempt = 0
            while True:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    return connection
                except sqlite3.OperationalError as exc:
                    connection.close()
                    # RFQ-021-R5: a `BEGIN IMMEDIATE` that lost the lock race is
                    # retried on a fresh connection. Nothing of the body has run
                    # yet, so this can never replay a business effect; a ledger
                    # that is genuinely read-only or corrupt is not retried at
                    # all and fails closed immediately.
                    if attempt >= len(_BEGIN_RETRY_DELAYS) or not _retryable_begin(exc):
                        raise
                    time.sleep(_BEGIN_RETRY_DELAYS[attempt])
                    attempt += 1
                    connection = _connect(
                        database_path, timeout=timeout, deadline=deadline)
                except Exception:
                    connection.close()
                    raise

        def __exit__(self, exc_type, exc, tb) -> None:
            try:
                if exc_type is None:
                    connection.commit()
                else:
                    connection.rollback()
            finally:
                connection.close()

    return Transaction()


def _connect(path: Path, *, read_only: bool = False, timeout=30, deadline=None) -> sqlite3.Connection:
    class ClosingConnection(sqlite3.Connection):
        def __exit__(self, exc_type, exc_value, traceback):
            try:
                return super().__exit__(exc_type, exc_value, traceback)
            finally:
                self.close()

    if read_only:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, factory=ClosingConnection
        )
    else:
        connection = sqlite3.connect(path, timeout=timeout, factory=ClosingConnection)
    connection.row_factory = sqlite3.Row
    if deadline is not None:
        from time import monotonic
        connection.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _verify_integrity(connection: sqlite3.Connection) -> None:
    results = tuple(row[0] for row in connection.execute("PRAGMA integrity_check"))
    if results != ("ok",):
        raise V12DatabaseError("backup integrity check failed")


def _fault(hook: FaultHook | None, stage: str, path: Path | None) -> None:
    if hook is not None:
        hook(stage, path)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _time_text(value: datetime | None) -> str | None:
    return None if value is None else _as_utc(value).isoformat()


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _reason(value: ReasonCode | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, ReasonCode):
        raise TypeError("V1.2 reason code must be allowlisted")
    return value.value


def _as_reason(value: str | None) -> ReasonCode | None:
    return None if value is None else ReasonCode(value)


def _safe_ref(value: str | None) -> str | None:
    if value is None:
        return None
    if not _OPAQUE_REF.fullmatch(value):
        return None
    return value


def _business_label(state: BusinessState) -> BusinessLabel:
    return business_label_for_state(state)


def _fsync_file(path: Path) -> None:
    # Windows requires a writable descriptor for FlushFileBuffers/fsync.
    with path.open("r+b") as handle:
        os.fsync(handle.fileno())


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
