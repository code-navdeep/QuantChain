"""
services — the five long-running entry points.

Collection (the sole data producer), the price feed, the scoring daemon, the
alerter, and the dashboard. They communicate over ZeroMQ pub/sub and share
nothing but the databases.

⚠ LAUNCHED AS MODULES, AND THE REASON IS MECHANICAL:

    python -u -m services.engine          NOT   python -u services/engine.py

`python file.py` puts the FILE'S OWN directory on `sys.path`, so a service
launched by path would have `services/` there and could not import
`market.strikes`. `python -m pkg.mod` puts the WORKING directory there instead,
and the containers set `WORKDIR /app`. That is the whole mechanism — there is no
package install anywhere in this project.

⚠ `bootstrap.py` EXISTS FOR AN ORDERING THAT FAILS SILENTLY.

Every service does the same three things at startup — load `.env`, create
`data/logs`, configure logging — and the order of the first two is load-bearing:

    load_dotenv()  MUST run before  os.getenv('LOG_LEVEL')

Read the variable first and the lookup happens against an environment `.env` has
not populated yet, so it takes the default: the setting looks honoured and does
nothing. Already fixed twice here — once for `LOG_LEVEL` across three services,
once for `DHAN_BASE_URL` in the price feed, where a module-scope read meant the
feed silently called production while everything else honoured the variable.

One real difference must survive the consolidation: the scoring daemon passes
`force=True` to `basicConfig`, because an imported module that configured logging
at its own module scope would otherwise make this call a silent no-op and discard
the FileHandler — which is how its log file once sat at 0 bytes.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""
