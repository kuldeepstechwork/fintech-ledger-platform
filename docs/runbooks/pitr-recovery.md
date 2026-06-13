# Runbook: Point-in-Time Recovery (PITR) for the Payments Ledger

**Version:** 1.0  
**Owner:** Platform Engineering  
**Last tested:** 2026-06-13  
**RPO target:** 5 minutes  
**RTO target:** 30 minutes  

---

## When to use this runbook

Use this runbook when:
- A `DELETE FROM transactions` or `DROP TABLE` occurred without a `WHERE` clause.
- A bad migration was applied that corrupted data.
- Accidental data overwrite was discovered.
- Disk corruption has made the primary unrecoverable.

**Do NOT use this runbook for:**
- Recovering a single row (use logical backup or audit logs instead).
- Failover to a healthy streaming replica (use the Failover Runbook instead).

---

## Prerequisites

Before starting:

- [ ] Confirm you have access to the base backup directory or S3 bucket.
- [ ] Confirm the WAL archive is intact up to the failure time.
- [ ] Confirm the target recovery time (e.g., "2026-06-13 14:29:59 UTC" — one second before the bad command).
- [ ] Inform the on-call lead that a PITR is in progress — ETA 30 minutes.
- [ ] Open a war-room channel and paste the incident start time.

---

## Step 1: Stop traffic to the primary (5 min)

Prevent new writes from reaching the database. This ensures the recovery target is clean.

```bash
# Option A: Put the application in maintenance mode
# (update nginx/ALB to return 503 with a maintenance page)

# Option B: Revoke write access
psql -h <primary-host> -U postgres -d payments_db -c \
    "REVOKE INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public FROM app_user;"
```

Record the exact timestamp of this action: `_________________________`

---

## Step 2: Identify the recovery target time (2 min)

The recovery target is the last known good state. Determine this from:
- Audit logs: `SELECT created_at FROM audit_logs ORDER BY created_at DESC LIMIT 10;`
- Application logs: look for the last successful transaction before the incident.
- PgBouncer logs: last successful query timestamp.

**Recovery target time:** `_________________________`  
**Format required:** `YYYY-MM-DD HH:MM:SS UTC`

---

## Step 3: Find the most recent base backup (2 min)

```bash
ls -lt ./backups/ | head -10
# or
aws s3 ls s3://your-backup-bucket/base-backups/ | sort -r | head -5
```

Choose the most recent backup **before** the incident.

**Selected backup:** `_________________________`

---

## Step 4: Run the PITR restore (15-20 min)

```bash
# Set environment variables
export RESTORE_TARGET="2026-06-13 14:29:59 UTC"
export WAL_ARCHIVE_DIR="./wal_archive"   # or S3 path
export RESTORE_DATA_DIR="./restore_$(date +%Y%m%d_%H%M%S)"
export RESTORE_PORT=5435

# Run the restore script
./scripts/pitr_restore.sh ./backups/<selected_backup>
```

The script will:
1. Extract the base backup.
2. Configure WAL replay to stop at `RESTORE_TARGET`.
3. Start a new Postgres instance on port `RESTORE_PORT`.
4. Replay WAL segments until the target time.
5. Promote the instance to standalone (no longer in recovery mode).

Monitor the recovery log:
```bash
tail -f ./restore_*/recovery.log
```

Look for: `LOG:  recovery stopping before commit of transaction ...`  
And then: `LOG:  database system is ready to accept connections`

---

## Step 5: Verify recovered data (5 min)

```bash
psql -h localhost -p 5435 -U postgres -d payments_db
```

Verification queries:

```sql
-- 1. Transaction count should be close to pre-incident value
SELECT count(*) FROM transactions;

-- 2. Double-entry invariant must hold
SELECT
    entry_type,
    count(*) AS rows,
    sum(amount) AS total
FROM transactions
GROUP BY entry_type;
-- Expect: SUM(DEBIT total) == SUM(CREDIT total)

-- 3. Check the last transaction before the incident
SELECT max(created_at) FROM transactions;
-- Should be close to but before RESTORE_TARGET

-- 4. Check audit log — last entry should be before the bad command
SELECT action, created_at FROM audit_logs ORDER BY created_at DESC LIMIT 5;

-- 5. Spot-check a specific account balance
SELECT name, balance FROM accounts WHERE id = '<known account>';
```

Record verification results: `_________________________`

---

## Step 6: Redirect traffic (5 min)

If data is verified good:

**Option A (recommended): Promote recovered instance and rebuild primary**

```bash
# The restore script already promoted the instance (recovery_target_action=promote)
# Update your application's DB_HOST and DB_PORT, or:

# Update PgBouncer to point at the recovered instance
# Edit /etc/pgbouncer/pgbouncer.ini:
#   host=localhost
#   port=5435
# Then: service pgbouncer reload

# Rebuild replication from the recovered instance as the new primary
# (use pg_basebackup from the recovered instance to create a new replica)
```

**Option B (if partial corruption): Export and re-import affected rows**

```bash
# Export clean rows from recovered instance
psql -h localhost -p 5435 -U postgres -d payments_db -c \
    "COPY (SELECT * FROM transactions WHERE created_at < 'RESTORE_TARGET') TO STDOUT" \
    > /tmp/transactions_clean.csv

# Import into the original primary (after deleting the bad rows)
```

---

## Step 7: Post-incident (after recovery)

- [ ] Re-enable application traffic.
- [ ] Re-grant write access if revoked in Step 1.
- [ ] Write an incident report within 24 hours.
- [ ] Schedule a PITR drill within 30 days to validate the process.
- [ ] Review: was the RPO met? (How much data was lost between last backup and incident?)
- [ ] Review: was the RTO met? (How long did recovery take?)
- [ ] Update WAL archiving retention if needed.

---

## RPO/RTO Targets and How We Meet Them

| Metric | Target | How we achieve it |
|---|---|---|
| RPO | 5 minutes | WAL archiving is continuous; worst case is archive lag |
| RTO | 30 minutes | Base backup + WAL replay; rehearsed quarterly |

**RPO is determined by:** WAL archive frequency (continuous = ~1s RPO under normal conditions; the 5-minute target accounts for archive lag on write spikes).

**RTO is determined by:** Size of base backup (extraction time) + WAL to replay (proportional to time since last base backup). Daily base backups limit WAL replay to ≤ 24 hours of WAL — in practice, 30 minutes of WAL replay for 24 hours of a payment ledger at this scale.

---

## Contacts

| Role | Who | Contact |
|---|---|---|
| Primary on-call | Platform team | PagerDuty rotation |
| Postgres DBA | Platform team | Slack #platform-oncall |
| Incident lead | Engineering manager | Slack |

---

*This runbook should be tested quarterly. Last test date: 2026-06-13.*
