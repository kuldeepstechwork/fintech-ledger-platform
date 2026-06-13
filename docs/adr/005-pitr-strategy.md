# ADR 005 — Backup Strategy and PITR for the Payments Ledger

**Status:** Accepted  
**Date:** 2026-06-13  
**Author:** Kuldeep Singh  
**Related:** All prior ADRs

---

## Context

A payments ledger must survive accidental data loss. The classic failure modes:
- `DELETE FROM transactions` without a `WHERE` clause.
- A bad migration that truncates or corrupts data.
- Disk failure making the primary unrecoverable.
- A rollback-needed deployment that modified schema in a destructive way.

We need to define: what is the maximum acceptable data loss (RPO) and maximum acceptable recovery time (RTO), and what mechanism achieves those targets?

---

## RPO and RTO Targets

| Metric | Target | Justification |
|---|---|---|
| RPO | 5 minutes | Business requirement: no more than 5 minutes of payment data loss in any incident |
| RTO | 30 minutes | Operational requirement: service restored within 30 minutes |

These targets come from a hypothetical SLA with partners. A 5-minute RPO rules out daily logical backups (which have 24-hour RPO). An RTO of 30 minutes rules out multi-hour WAL replay over slow links.

---

## Decision 1 — Physical Backup + WAL Archiving (not logical backup)

### Logical backup (pg_dump)
`pg_dump` exports SQL statements representing the current database state. Restore is `psql < dump.sql`. Simple, portable, and human-readable.

**Why not for PITR:** `pg_dump` captures a consistent snapshot at one point in time. You can restore to "the moment of the last dump" but not to an arbitrary point in between. To achieve 5-minute RPO with `pg_dump`, you'd need to dump every 5 minutes — expensive and not how Postgres is designed to work.

**We use logical backups for:** individual table exports, schema migrations, data archival. Not for DR.

### Physical backup + WAL archiving
`pg_basebackup` creates a binary copy of the entire cluster data directory. Combined with WAL (Write-Ahead Log) archiving:
1. Take a base backup (nightly or weekly).
2. Archive every WAL segment as it's completed (continuous).
3. To restore to time T: extract base backup + replay WAL up to T.

This is Postgres's native PITR mechanism. RPO is determined by WAL archive frequency (continuous = ~1 second under normal conditions). RTO is determined by backup size + WAL volume to replay.

**Configuration in docker-compose:**

```yaml
command: postgres
  -c wal_level=replica
  -c archive_mode=on
  -c archive_command='cp %p /wal_archive/%f'
  -c max_wal_senders=5
```

The `archive_command` copies each WAL segment to a directory (or S3 in production) when it's complete. In production: `archive_command='aws s3 cp %p s3://backups/wal/%f'`.

---

## Decision 2 — Daily Base Backup, Continuous WAL Archiving

**Retention policy:**
- Base backups: 14 days (2 weeks of daily backups)
- WAL archive: 30 days (covers the full 14-day base backup window plus buffer)

At our data volume (~450MB/day for 1M transactions), WAL archive growth is roughly:
- Each transaction pair generates ~2KB of WAL.
- 1M transactions/day = ~2GB WAL/day.
- 30 days = ~60GB WAL retention.

This fits comfortably in S3 Standard storage at negligible cost.

**Why not more frequent base backups?** A base backup pauses WAL archiving briefly and generates checkpoint I/O. Daily is the right balance — it limits WAL replay to ≤ 24 hours, keeping RTO within 30 minutes.

---

## Decision 3 — The Runbook as a Deliverable

The backup infrastructure has no value if the recovery process fails during an incident. We treat the runbook (`docs/runbooks/pitr-recovery.md`) as an engineering deliverable on equal footing with the backup scripts themselves.

Properties of a good runbook:
1. **Step-by-step with explicit checkboxes** — an on-call engineer at 2am shouldn't have to reason about what to do next.
2. **Copy-paste commands** — no filling in mental placeholders.
3. **Verification queries** — not just "the restore completed," but "the double-entry invariant holds and the balance for account X is Y."
4. **Decision points documented** — "if X, do A; if Y, do B."
5. **Tested regularly** — the last test date is in the runbook header.

An untested runbook is a false sense of security. We schedule PITR drills quarterly.

---

## Where engineering teams commonly go wrong

**Mistake 1: Relying on `pg_dump` as the only backup.**
`pg_dump` gives you a snapshot at one point in time. A `DELETE FROM transactions` at 2pm is not in the 3am dump. Recovery means losing a full day of payment data. PITR gives you sub-minute recovery granularity — you can restore to one second before the bad command ran.

**Mistake 2: Having WAL archiving configured but no base backup.**
WAL replay requires a starting point — a base backup to apply changes on top of. Without a base backup, the WAL archive is a stream with no beginning. `pg_basebackup` must run before WAL archiving is useful for recovery.

**Mistake 3: Never testing the restore.**
Backup restore failure is discovered during the actual incident, when the pressure is highest and time is shortest. The most common failure modes: corrupt tar file, incomplete WAL archive, wrong archive path in `restore_command`, insufficient disk space for the restored data directory. None of these require an actual incident to discover — quarterly PITR drills find them in a controlled environment.

**Mistake 4: Runbooks that require expert knowledge.**
A runbook that says "restore the backup and replay the WAL" is not a runbook — it's a problem statement. The runbook in this repo has explicit checkboxes, copy-paste commands with environment variables, and verification queries. The on-call engineer at 2am should not have to reason about what to do next.

**Mistake 5: Not setting `synchronous_commit = on` for a payments database.**
`synchronous_commit = off` is a common performance optimization that means Postgres acknowledges the write before the WAL is flushed to disk. A crash between acknowledgment and flush loses the acknowledged transaction. For payments, this is unacceptable. `synchronous_commit = on` is non-negotiable.

## Business impact

- **RPO of 5 minutes** means in the worst-case incident, you lose at most 5 minutes of payment history — not an entire day.
- **RTO of 30 minutes** means `DELETE FROM transactions` is a 30-minute service interruption, not a days-long data reconstruction crisis.
- **Regulatory compliance** — PCI DSS, SOC 2, and most banking regulations require documented, tested backup and recovery procedures. The runbook and quarterly drill schedule satisfy this requirement.
- **Incident cost reduction** — reconstructing payment data from network reports and application logs after an unrecoverable data loss takes weeks of engineering time and damages customer trust permanently. PITR makes that scenario impossible.
- **Confidence to make schema changes** — teams with reliable PITR take base backups before migrations and have a known rollback path. Teams without it are cautious to the point of paralysis.

---

## Consequences

| Property | Result |
|---|---|
| RPO | ~1 second under normal conditions (WAL archiving); 5-minute target met with margin |
| RTO | ~30 minutes for 24 hours of WAL replay at this data volume |
| Storage cost | ~60GB/month WAL + ~6GB/month base backups |
| Recovery test | Scripts + runbook in the repo; tested quarterly |
| Backup validation | `pg_verifybackup` run after each base backup |

---

## References

- [Postgres docs: Continuous Archiving and PITR](https://www.postgresql.org/docs/current/continuous-archiving.html)
- [Postgres docs: pg_basebackup](https://www.postgresql.org/docs/current/app-pgbasebackup.html)
- [Recovery runbook](../runbooks/pitr-recovery.md)
- Backup scripts: [scripts/backup.sh](../../scripts/backup.sh), [scripts/pitr_restore.sh](../../scripts/pitr_restore.sh)
