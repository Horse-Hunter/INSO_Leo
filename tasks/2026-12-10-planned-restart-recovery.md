# Task · Planned Windows restart recovery

status: complete
owner: Leo
created: 2026-12-10
updated: 2026-12-10

## Problem and goal

Two planned OS update restarts left the installed scheduler offline after sign-in. Restore service and verify the reported quotation separately.

## Scope and acceptance

Owner authorized diagnosis, a minimal fix and an in-place installation. Verify the existing release and database, retain rollback, and configure recovery on the existing interactive account. Verify an ordinary round through the standard startup entry. Inspect the reported row read-only apart from routine scheduler behavior. Keep existing dispatch, hold and write gates. Do not manually replay the purchase or alter quotation eligibility without source evidence.

## Verification

- System recorded planned Windows update restarts at 04:52 and 04:53. The original scheduler finished its last inquiry round at 04:40:58. No INSO application crash was found in the checked Windows event window. No INSO sign-in entry was configured.
- Verified the original V1.7 payload and quiescent production DB. Reinstalled the already approved payload in place, with 2,876 files verified and a fresh rollback snapshot. No application source change.
- Registered a limited, interactive Windows task for the existing Owner account with a 45-second logon delay, the standard --start-inquiry argument, single-instance scheduling and no execution time limit. On-demand exercise of the same task began normal scheduling at 15:01 and finished the three modules by 15:02:59. Cold logon trigger itself was verified from configuration. Windows AutoAdminLogon was disabled when read.
- The reported purchase already had one dispatch and a saved ERP reconciliation. The 04:40 quote round reported no eligible quote. At 15:02:55 the normal resumed round recorded UPDATED_INSERTED and a procurement-price baseline. No repeat purchase dispatch occurred. The upstream quote availability time was not established.