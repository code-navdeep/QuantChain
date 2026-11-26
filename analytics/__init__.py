"""
analytics — the quantitative core of QuantChain.

Pure calculation only: no database access, no I/O, no project imports. Every
function here is a total function of its arguments, so the maths that decides
what the system believes can be exercised in microseconds without a daemon, a
database, or market hours.

Modules in here are the SINGLE definition of the formulas they own. When a
formula lives in two places it silently stops agreeing with itself — the
recurring failure this codebase has already hit with the identity string, the
15-minute time-block formula, the ATM window, and six duplicated table
definitions. Anything moved here must have its old copies deleted, not left
behind.
"""
