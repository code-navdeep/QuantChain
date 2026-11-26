"""
The startup sequence every service runs, in the one order that works.

    load_dotenv()  ->  makedirs data/logs  ->  logging.basicConfig()

This was written out four times, once per service, and the copies had already
drifted in two ways that change behaviour. Both differences are preserved here
as ARGUMENTS rather than normalised away — see below.

    from services import bootstrap

    bootstrap.configure('engine.log', override_env=True)
    logger = logging.getLogger(__name__)        # stays with the caller

⚠ THE ORDER IS LOAD-BEARING AND FAILS SILENTLY.

`load_dotenv` must run before `os.getenv('LOG_LEVEL')`. Read the variable first
and the lookup happens against an environment `.env` has not populated yet, so
it takes the default — the setting looks honoured and does nothing, with no
error anywhere. That has already been fixed twice in this repository: once for
`LOG_LEVEL`, which reached only two of five services, and once for
`DHAN_BASE_URL` in the price feed, where a module-scope read meant the feed
called production while everything else honoured the variable.

Putting both steps in one function is the point: they cannot be reordered at a
call site because there is no longer a call site that has them apart.

⚠ `override_env` IS REQUIRED — there is deliberately no default.

The four services genuinely disagree, and the disagreement is not an oversight:

    engine, hit_trigger_daemon    override=True
    ohlc_engine, oi_daemon        override=False

`override=True` makes `.env` win over a variable already present in the
environment; `False` lets the environment win. A default here would silently
flip two services during a consolidation whose whole purpose is to change
nothing, so the argument has to be stated at every call site.

⚠ `force=True` IS THE SCORING DAEMON'S, AND IT IS NOT COSMETIC.

`basicConfig` is a **silent no-op** when the root logger already has a handler.
An imported module that configures logging at its own module scope therefore
wins, and the entry point's FileHandler is discarded — which is exactly how
`data/logs/oi_daemon.log` once sat empty while the daemon ran normally.

⚠ PATHS ARE RELATIVE TO THE WORKING DIRECTORY, NEVER TO `__file__`.

Three of the four services derived their log directory from
`os.path.dirname(os.path.abspath(__file__))`, which is correct only while a
module sits at the project root. The same expression left the holiday calendar
silently empty and wrote the dashboard's
log inside the image instead of the bind mount. The containers set
`WORKDIR /app` with `./data` bind-mounted there, and the suite runs from the
repository root, so the plain form is correct in both.

Returns nothing. `logging.getLogger(__name__)` evaluated in THIS module would
name every service's logger `services.bootstrap`, so each caller keeps its own.

⚠ THE LOG FILES ROTATE — 20 MB a file, five old files kept (2026-11-17).

Every service's file handler is a `RotatingFileHandler` built by `file_handler`
below, and the dashboard — which still owns its own basicConfig block, because
its start-up differs: it loads `.env` with `override=False` and does not force
the logging set-up — builds its handler through the same function, so
there is ONE rotation policy. Until 2026-11-17 every service used a plain
`FileHandler` and the files grew without bound: engine.log reached 16 MB and
oi_daemon.log 21 MB between 29 July and 17 November. At the measured rate 20 MB
is about four months of engine log, so the cap of six files (the live one and
five rotated) holds roughly two years per service, about 120 MB at most each.
Rotation renames in place — engine.log becomes engine.log.1, .1 becomes .2, the
sixth is deleted — so the live file is always `data/logs/<service>.log`.
Decided by the user, 2026-11-17.
"""

import logging
import os
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

LOG_DIR = os.path.join("data", "logs")
LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
LOG_MAX_BYTES = 20 * 1024 * 1024    # rotate when the live file reaches 20 MB
LOG_BACKUP_COUNT = 5                # keep <name>.log.1 … .log.5; the sixth is deleted


def file_handler(log_filename: str) -> RotatingFileHandler:
    """
    The one file handler every service and the dashboard log through: the file
    inside data/logs, rotated at LOG_MAX_BYTES with LOG_BACKUP_COUNT old files
    kept. Ensures data/logs exists, because opening the handler needs it.
    """
    os.makedirs(LOG_DIR, exist_ok=True)
    return RotatingFileHandler(os.path.join(LOG_DIR, log_filename),
                               maxBytes=LOG_MAX_BYTES,
                               backupCount=LOG_BACKUP_COUNT,
                               encoding='utf-8')


def configure(log_filename: str, *, override_env: bool, force: bool = False) -> None:
    """
    Load `.env`, ensure `data/logs` exists, and configure the root logger.

    log_filename  the service's own file inside data/logs, e.g. 'engine.log'
    override_env  whether .env overrides variables already in the environment.
                  REQUIRED — the services disagree; see the module docstring
    force         make this configuration authoritative even if the root logger
                  already has a handler. Only the scoring daemon needs it
    """
    load_dotenv(override=override_env)

    logging.basicConfig(
        level=getattr(logging, os.getenv('LOG_LEVEL', 'INFO')),
        format=LOG_FORMAT,
        handlers=[
            logging.StreamHandler(),
            file_handler(log_filename)
        ],
        force=force
    )
