# Reconcile courses

Run the [README example](../README.md#find-payments-missing-from-monitoring) against the two [normalized exports](../examples/reconciliation). Header order is exact. Supply timezone-aware ISO timestamps, one row per purchase line and one enrollment per occurrence. Use opaque IDs and status values `paid`, `refunded` or `cancelled`. The CLI stages rows in a private temporary SQLite database, streams findings into a private output file and removes temporary data on normal exit. Protect temporary storage and reports. The CLI will replace the chosen report file. No source data is modified.

`--as-of` asserts complete exports through a shared instant. Later rows are ignored. Source timestamps define this comparison. A due payment remains within its window at equality. A later enrollment is late. Enrollment before payment is ambiguous. The monitor's live receipt times do not change these results.

If one export ends earlier, pass `--payments-through` or `--enrollments-through` with its actual cutoff. Use `--incomplete` for a known gap, missing start coverage or unknown coverage. The command conservatively marks the run inconclusive if either export cannot cover the requested period. A manual cutoff cannot prove that a plugin exported every row. Verify export counts, date filters, time zones and successful completion with the source system.

| Exit | Meaning |
| --- | --- |
| 0 | Matched, still within window, cancelled or refunded only |
| 1 | Review missing or late enrollment, duplicate, identity conflict, ambiguous records, unexplained enrollment or missing trigger |
| 2 | Invalid input, incomplete coverage or unknown live evidence |

Findings include references and classifications. Exact duplicate normalized rows are counted separately. Distinct rows sharing a reference or payment event ID are ambiguous. A reference match with another student or course is an identity conflict. Use a unique reference for a repeat purchase.

## Optional comparison with retained receipts

On a trusted server set `AFTERCHECK_URL` and `AFTERCHECK_API_KEY_FILE` to a read-only key file. Add `--compare-live --confirm-project courses` to the example. The confirmed name must match the authenticated project's status. A source payment predating continuous coverage, a future cutoff, a mismatch, failed authentication, unavailable API or expired record yields unknown. A scoped missing receipt is checked again against the reference, event type and coverage boundary. A different ID on the same reference is unknown. A missing trigger means no corresponding payment receipt was found in retained evidence. The separate enrollment finding comes from the exports. Confirm clock alignment and investigate producer delays before drawing conclusions. The command never inserts live events or replays purchases.

## WooCommerce and Tutor LMS

This is a mapping guide. There is no native connector. At checkout persist the site or environment ID, order ID, order item ID and a unit identifier if a line grants more than one access right. Store one stable opaque reference per unit on both the order item and the eventual enrollment record or an adapter mapping table. Persist a unique payment-event ID per unit across retries. Preserve the actual paid instant, final refund/cancellation state and normalized student and course IDs. Map each product or variation to its course when purchased. Keep this mapping with the purchase when product configuration changes.

Export Tutor LMS access only when the enrollment exists. Use its committed timestamp and the saved reference. Map WordPress user IDs or guest claims explicitly to stable opaque student IDs on both sides. Never infer a match from email, approximate time or student/course alone. If historical line-to-enrollment links are unavailable, record the gap with `--incomplete` and review manually. Partial refunds and split fulfillment require unit-level mapping.
