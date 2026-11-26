"""
calc — the three calculators: maths PLUS persistence.

The OI conviction scorer, gamma exposure, and IV/RV with its constant-maturity
interpolation. Each reads a snapshot, computes, and writes to its own database.

⚠ THE BOUNDARY WITH `analytics/` IS THE ONE THAT MATTERS. A formula belongs in
`analytics/` — total in its arguments, no I/O — and is CALLED from here. What
lives here is the reading, the persisting, and the orchestration around it.

That line erodes easily and expensively: the moment a formula is also written out
here, the two copies stop agreeing and nothing raises.

`cycle_buffer` also lives here. It is not pure — it holds mutable per-symbol
state behind a lock — and it decides whether a calculator computes at all, from
what the engine actually DELIVERED rather than what the CSV intended. Getting
that wrong once cost two assets 97 and 190 hours of silence.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""
