# Indexed monthly calendar and scope capture

The monthly collector previously aggregated every price row in the thirteen-month
window and separately performed a date-filtered `DISTINCT security_id`. With the
existing `(security_id, d)` price index, those queries can read large portions of
price history before returning the small calendar or scope result.

The collector now walks distinct leading index keys using a recursive query.
Calendar selection probes dates from each month end backwards. Each probe counts
actual raw price rows through the existing composite index and stops at one
hundred witnesses. This is the same `count(*) >= 100` condition; it does not
sample a selected universe or substitute distinct-security count. Older months
can be supported by securities absent from the current month. Separate NULL-key
handling preserves raw SQL behavior even outside the usual primary-key schema.

Every one of the thirteen consecutive months must still have a qualifying date.
The required month's scope includes every ID with a raw observation from its
start through the selected date, inclusive, independently of published membership.
Later sparse dates do not enlarge that scope. Returned IDs retain their sorted
order. No source schema, index, factor formula, qualification rule or budget
default changes.

Historical keys stay inside the SQL traversal. There is no client-side key list,
new historical-key cap or reuse of the monthly scope limit as a history limit.
The bounded scalar witness counts are internal query-control results. The chosen
calendar rows and actual monthly scope consume the same logical row/byte budget
as before. Every probe obeys the remaining capture deadline and any tighter
inherited statement timeout. The existing server-cursor and final-payload limits
remain in force. These are logical capture limits, not a hard PostgreSQL or
process memory guarantee.

`tests/test_monthly_indexed_capture_postgres.py` compares the new queries with the
original SQL within the same source snapshot, covers sparse dates, raw 99/100-row
boundaries, duplicates/NULLs, historical-only securities, missing months and
budget refusal, and inspects an actual PostgreSQL plan over a larger history
fixture. The existing snapshot bounds and producer read-only/concurrency tests
remain applicable. A fixture plan or elapsed time does not establish production
performance; a future real-input capture must retain its bounded timing and
explicit outcome.
