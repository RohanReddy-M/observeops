# ADR-003: DynamoDB Instead of RDS (PostgreSQL/MySQL)

**Status:** Accepted; amended 2026-12-02 (see the amendment at the end, which corrects parts of this record)
**Date:** 2026-05-01

---

## Context

SecureShip needs persistent storage for ship records. We chose the database based on access patterns, operational overhead, and cost — not familiarity.

## Decision

Use DynamoDB with PAY_PER_REQUEST billing for ship data storage.

## Rationale

**Start with the access pattern, not the database:**

A common mistake is picking a database and then fitting the data model to it. The right approach is: define the access patterns first, then pick the database that serves them best.

Our access patterns for ship data:
1. `GET /api/v1/ships/{ship_id}` — lookup by ID → key-value access
2. `GET /api/v1/ships` — list all ships (with pagination) → scan with filter
3. `POST /api/v1/ships` — create a ship → single-item write

This is a simple key-value pattern. No joins. No complex queries. No aggregations. No transactions across multiple records.

**DynamoDB advantages for this pattern:**

1. **Single-digit millisecond reads**: DynamoDB is designed for key-value lookups. A `GetItem` by `ship_id` is consistently <5ms from the same region.

2. **Zero operational overhead**: No patching, no connection pool management, no storage provisioning, no backup schedule. AWS handles everything.

3. **PAY_PER_REQUEST billing**: We pay per API call, not for idle capacity. At our scale (demo usage, maybe 100 requests/day), the cost is effectively zero ($0.25 per million reads).

4. **No connection pool exhaustion**: RDS has a connection limit (PostgreSQL on a t3.micro allows ~100 connections). Under a traffic spike, your application can exhaust the connection pool and start failing. DynamoDB has no such limit.

5. **PITR built-in**: Point-in-time recovery to any second in the last 35 days is one Terraform setting. RDS requires configuring automated backups, retention periods, and snapshot copies separately.

**Why not RDS:**

RDS (PostgreSQL/MySQL) would be correct if:
- We needed complex joins (e.g., ships + cargo manifests + crew records with foreign keys)
- We needed ACID transactions across multiple records
- We needed full-text search
- We needed complex analytical queries

None of these apply to a simple ship registry with CRUD operations.

Running PostgreSQL on t3.micro also means:
- Managing the database engine version and patching
- Managing connection pool (PgBouncer or similar)
- Paying for storage provisioning even when idle
- Setting up Multi-AZ for HA (costs 2x)

**Billing mode choice — PAY_PER_REQUEST:**

We chose on-demand billing over provisioned capacity because:
- Our load is unpredictable (demo project with no sustained traffic)
- Provisioned capacity requires upfront capacity planning — you guess wrong and either over-provision (waste money) or under-provision (throttling)
- PAY_PER_REQUEST auto-scales to any load instantly with no warmup

## Consequences

**Positive:**
- No operational overhead
- No connection pool management
- Scales to any load automatically
- PITR included
- Encryption at rest included

**Negative:**
- No SQL — queries that are trivial in SQL require careful DynamoDB modeling
- No complex joins — if schema evolves to require them, migration is non-trivial
- Local development requires DynamoDB Local or the in-memory fallback (which we've implemented)

## Amendment, 2 December 2026

An audit (F38) found that this record describes the workload more simply than the code that serves it.
The decision stands for a small registry; four statements above were wrong or incomplete.

**1. Listing is not key-value.** `GET /api/v1/ships` is a `Scan`: it reads every item in the table, and a
`status` filter is applied after the read, so a filtered list costs as much as an unfiltered one. Only
`GET /ships/{ship_id}` is a key lookup. A scan returns at most 1 MB per call; the code first ignored
`LastEvaluatedKey` and silently returned partial lists. It now follows the pages, stops at `MAX_SCAN_PAGES`
and says `"truncated": true` when it stopped early ([apps/secureship/main.py](../../apps/secureship/main.py)).
For a table of a few hundred items this is fine. For a large one, list access needs its own key design.

**2. On-demand does not scale "to any load instantly".** On-demand capacity adapts to traffic, but AWS
documents that a table can be throttled if traffic rises to more than double its previous peak within
30 minutes ([On-demand capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/on-demand-capacity-mode.html)).
That matters at launches and load tests, not at this project's traffic, but the original claim was too strong.

**3. Writes had races.** The record says there are "no transactions across multiple records", which is true, but
single-item writes still need care. Create was a plain `PutItem`, so two clients creating the same `ship_id`
both succeeded and the second silently overwrote the first. Update read the item, changed it in Python and
wrote the whole item back, so it could revert another client's change, or bring back a ship deleted in between.
All three now use conditional writes: create with `attribute_not_exists(ship_id)` (409 if it exists);
update with `UpdateItem` and `attribute_exists(ship_id)` (404 if gone); delete with the same condition.
Tests that interleave a second writer against an emulated DynamoDB (moto) show each race and its fix
([tests/test_dynamodb_contract.py](../../apps/secureship/tests/test_dynamodb_contract.py)).

**4. The obvious index is a trap.** The tempting fix for "list ships by status" is a global secondary index with
`status` as its partition key. `status` has a handful of values, so most items would share one or two
partition keys, and reads and writes of that index would concentrate on the partitions behind them (a hot
partition), throttling the index and, through it, writes to the table. A design that spreads load would use a
higher-cardinality key, or a status key with a shard suffix and a sort key such as `created_at`. Not built:
the current table does not need it.

**What did not change:** no joins, no cross-record transactions, no connection pool, PITR in one setting,
encryption at rest. Those reasons still hold.

## The Interview Answer

Superseded 2 December 2026. The earlier answer called the whole workload "simple key-value lookups", which
the list endpoint is not.

"Lookups by `ship_id` are key-value, and that is what DynamoDB serves best. Listing is a scan, which is fine at
this size and would need its own key design at scale; a GSI on `status` would be the wrong one, because a
low-cardinality key makes a hot partition. There are no joins or cross-record transactions, so I avoided
running a database engine. Single-item writes still race, so create, update and delete are conditional
writes, and a test shows each race. On-demand billing suits unpredictable, low traffic, but it is not
unlimited: AWS documents throttling when traffic more than doubles its previous peak within 30 minutes.
If we needed reporting or multi-record transactions, PostgreSQL would be the better fit."
