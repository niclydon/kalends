# Changes

## 0.6.4

- Postgres store: set connection-level session guards on every
  ``PostgresStore._connect()`` call via libpq startup parameters
  (OB-71148): ``application_name=kalends-mcp``,
  ``statement_timeout=60000`` (60s), ``lock_timeout=10000`` (10s),
  and ``idle_in_transaction_session_timeout=60000`` (60s). Every read,
  upsert, batch write, and delete now carries these bounds from
  session startup instead of relying on per-transaction ``SET LOCAL``
  on deletes only. Existing ``options`` in a caller's DSN are
  preserved while appending the guard timeouts after them; positive
  millisecond overrides are accepted on ``PostgresStore(...)``.

## 0.6.3

- Projector: deterministic instance ids for fallback-anchored
  series. Instance ids embed the occurrence time, so any run-time
  component in the expansion anchor makes every materialised id
  differ from the previous run's, and the writer's stale sweep
  deletes and re-inserts the whole source every cycle (OB-71148:
  ~13k of a 13.4k-instance source per cycle, ~122k in the job
  registry). Two cases: a series with a source stamp
  (source_updated_at) has the stamp's seconds snapped to zero
  before expansion, unless its rule pins seconds (BYSECOND /
  SECONDLY); a series with neither a reported occurrence nor a
  stamp falls back to the horizon start, pure run time, so that
  anchor is floored to the rule's own period grid (whole multiples
  of the period from a fixed epoch), which leaves the expanded
  occurrence set unchanged as run time advances. A reported
  occurrence (anchor_at) keeps its phase untouched. Note: planned
  times shift once when this lands — by up to 59 s (to :00) for
  stamp-anchored series whose stamp seconds were stable, and for
  horizon-floored interval series by up to one interval step
  (e.g. a */15 series moves onto the :00/:15/:30/:45 grid).
- Stores + MCP: set-based bulk deletes,
  `kalends_delete_instances_bulk` and `kalends_delete_series_bulk`,
  replacing the one-round-trip-per-row delete path whose
  server-side cost degradation wedged the cluster (OB-71148). One
  DELETE per 500-id chunk with the referential guard folded into
  the statement (an instance an actual claims, or a series still
  referenced, is kept and reported); each chunk is its own
  transaction with bounded statement/lock timeouts, and a chunk
  whose delete loses the FK race against a concurrently committed
  referencing row falls back to per-row deletes inside that chunk.
  Single-row deletes are unchanged.
- Deploy order for this release (three copies move): the
  kalends-mcp service checkout first (the new tools must exist
  before any caller uses them), then the estate sync, then this
  library checkout (the projector change activates on the sync's
  next import). The estate sweep also falls back to per-row
  deletes per slice if the bulk tools are unavailable, so skew
  degrades instead of failing.

## 0.6.2

- Schema: index `calendar_actuals.instance_id`
  (`calendar_actuals_instance_id_idx`). The column references
  `calendar_instances`, and without an index every instance delete
  paid a foreign-key check that sequentially scanned
  `calendar_actuals` once per deleted row, so deployments whose
  writers churn instances (scoped replaces that rewrite a whole
  horizon each cycle) slowed as the actuals table grew. Fresh
  installs get the index from `schema/001_kalends.sql`;
  `schema/004_actuals_instance_id_index.sql` brings an existing
  database forward. Both are idempotent.

## 0.6.1

- Postgres store: fixed actual upserts that carry an `actual_id`.
  `calendar_actuals.actual_id` is `GENERATED ALWAYS AS IDENTITY`,
  and the with-id upsert SQL named the column in a plain INSERT,
  which Postgres rejects ("cannot insert a non-DEFAULT value into
  column actual_id"). The upsert now uses `OVERRIDING SYSTEM VALUE`,
  so `kalends_upsert_actual` and `kalends_batch_upsert_actuals` can
  update an existing actual in place (for example to stamp its
  `instance_id`) instead of only inserting new rows. Insert-only
  paths (including batch replace) are unchanged.

## 0.6.0

- New `kalends_delete_source` MCP tool: deleting a source errors
  cleanly when the source is unknown, and is refused while the
  source still has dependent rows (series, instances, bands,
  windows, actuals) unless `force=true` is passed; with force the
  dependents are deleted with the source in FK-safe order inside
  one transaction. Returns
  `{deleted, source_id, force, deleted_dependents}`. Implemented in
  the service layer and both stores (in-memory and Postgres).
- Band-view store path: fixed the probing gap that missed bands
  starting and ending strictly inside the query window. The store
  list for bands gains `overlap_start` / `overlap_end`, implemented
  as a true overlap predicate in both stores (a band overlaps iff
  `started_at < window_end` and effective end `> window_start`,
  where the effective end is `ended_at` if present, else
  `lease_expires_at` if present, else infinity), and
  `data_from_store` uses it instead of `active_at` probes at the
  window's start, middle, and end.
- `bound_expected` marker on instances (public parts): the schema
  gains `calendar_instances.bound_expected` (in 001 for fresh
  installs, migration 003 for existing ones), the instance model
  and both stores carry the field, single and batch upserts
  round-trip it, and `kalends_list_instances` returns it and
  accepts a `bound_expected` filter following the 0.5.0 filter
  pattern. The projector marks instances of a series whose
  `resource_claims` carry `cadence_semantics: bound`; all other
  series stay unmarked. The Postgres store feature-detects the
  column, so this release is safe to deploy before the column
  exists: writes omit it and reads default it to false until the
  migration lands.

## 0.5.0

- Server-side owner/shape filters on the MCP list tools:
  `kalends_list_instances` gains optional `owner_id`, `owner_kind`,
  and `shape` parameters, and `kalends_list_bands` gains an optional
  `owner_kind` parameter. Filtering is real filtering in both store
  implementations (equality predicates in the in-memory store, WHERE
  clauses in the Postgres store), composes with the existing
  filters and with `limit` / `offset` paging, and an unknown filter
  value returns an empty result rather than an error. Unfiltered
  calls behave exactly as before.

## 0.4.1

- gmirror: rows whose computed end is at or before their start (empty intervals, e.g. a hold released before its future start) are never mirror-eligible.

## 0.4.0

- Google Calendar mirror (Phase 4, public core): new
  `kalends.gmirror` publish adapter mirroring a curated subset of
  Kalends rows one-way to Google Calendar. Bands owned by a
  configured owner overlapping the sync window and one-off
  instances owned by a configured owner starting in the window are
  eligible; recurring instances, windows, and actuals never mirror.
  Includes `stable_key` (deterministic `kalends:band:` /
  `kalends:oneoff:` keys stored in an event's private extended
  properties), `event_body` (Google Calendar API event resources
  with offset-bearing RFC 3339 times in a named timezone, the
  private key, and no attendees), the `GoogleClient` protocol a
  deployment implements with its own credentials (no Google SDK and
  no credential handling in the core), and an idempotent
  `reconcile` that creates, patches, and deletes only events
  carrying the mirror's key, with a zero-write dry-run mode.
- New `kalends gmirror` CLI subcommand with `--dry-run`,
  `--owners`, `--timezone` (default `UTC`), `--calendar-id`, and
  `--window-days-back` / `--window-days-ahead`. Without a
  deployment-supplied client it exits nonzero with an explanation;
  in `--dry-run` mode it prints the desired set (and, with a
  client, the planned actions) without one. The client factory is
  named by the `KALENDS_GMIRROR_CLIENT_FACTORY` environment
  variable. See `docs/MIRROR.md`.

## 0.3.0

- Phase 3 views: band view, hour drill-down, and agent pages.

## 0.2.0

- Phase 2: actuals, bands, holds API, anchors, table window; the
  `kalends-mcp` server and adoption guide.

## 0.1.0

- Phase 1: schema, projector, reference adapters, table view.
