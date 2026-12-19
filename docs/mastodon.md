# Tried on Mastodon's migrations

[Mastodon](https://github.com/mastodon/mastodon) is a large Rails application
with ten years of PostgreSQL migrations, written by people who run it in
production. On 2026-12-19 its last 200 migrations went through blastradius.

## Result

| | |
|---|---|
| Migrations | 200, of which 184 contain SQL that changes something |
| Handled by `check` | 184 |
| Predicted to stall the application | 27 |
| Replayed on real PostgreSQL 17 | 44: all 27, and 17 of those predicted to be harmless |
| Predicted stalls that happened | 27 of 27 |
| Harmless ones that impacted a request | 0 of 17 |
| Largest error, for the 27 | stall 2.2%, longest delay 0.3%, impacted requests 2.4% |

The 27 are ordinary changes to `accounts`, `users`, `statuses` and
`notifications`, such as

```sql
ALTER TABLE "users" ADD "age_verified_at" timestamp(6)
```

None of them held its lock for more than 17 ms. They stall the application for
about four seconds because a background job is still reading the table: the
migration waits for the job, and every other query waits behind the migration.
The lock itself is too brief to notice. For each of the 27, `check` found that a
`lock_timeout` of 250 ms with retries keeps the delay below 250 ms.

## Method

1. Run `rails db:migrate` on an empty database and log every statement.
2. Build the schema as it was before each migration and fill it with 200,000
   statuses, 20,000 accounts and similar amounts of related rows.
3. Run `check` with ten runs per migration, then replay with `verify`'s code.
   The traffic is nine common queries, about 255 per second, on a pool of 15, and
   one background job that reads for five seconds and has four left when the
   migration starts.

## What this does not show

- The traffic and the rows are made up. This is not a measurement of a real
  Mastodon server, and the job is there to make stalls possible.
- The tables are small. Index builds and table scans that took milliseconds here
  can take minutes on a large server. Use a shadow of production's size.
- Migrations that change rows from Ruby found nothing to change in the empty
  database, so those statements are missing.
