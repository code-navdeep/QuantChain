"""
market — market facts, and the pure rules built on them.

What the NSE/BSE options market IS, and what follows from it: which days are
trading days, when the session runs and which 15-minute block a timestamp falls
in, which position a strike occupies, which strike is a wall, what a conviction
sign means, and how the IV/RV spread is defined.

MEMBERSHIP RULE: no database, ever. That is the whole line between this package
and `calc/`, whose modules compute the same kinds of thing but persist them.

The single exception is `market_calendar`, which reads `data/holidays.txt` — one
text file, no database, stdlib-only, and deliberately so: the healthcheck probes
import it through `scheduler`, and a probe must not inherit anything that can
fail independently of the container it is watching.

⚠ THIS IS A PLAIN DIRECTORY, NOT A DISTRIBUTED PACKAGE. There is no
`pyproject.toml` and nothing is pip-installed. It works exactly the way
`analytics/` already does: the services run with the project root as their
working directory (`WORKDIR /app`), launched as `python -m services.<name>`, so
`from market import strikes` resolves off the root. Keep it that way.
"""
