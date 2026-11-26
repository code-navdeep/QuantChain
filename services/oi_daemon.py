#!/usr/bin/env python3
"""
OI Daemon - ZMQ Subscriber for Live Snapshot Processing

Listens for snapshot_ready events from engine.py and triggers
incremental OI component score calculations via oi.py
"""

import zmq
import json
import logging
import signal
import sys
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from calc.oi import ComponentCalculator
from calc.gex_calculator import GEXCalculator
from calc.iv_calculator import IVCalculator
from services import bootstrap

# ⚠ THIS SERVICE LOADED .env NOWHERE until 2026-08-27. It was the only one that
# did not, so no setting from that file could reach it.
#
# ⚠ AND THE FILE MUST REACH THE CONTAINER TOO. oi-daemon was the only service in
# docker-compose.yml WITHOUT an `env_file: .env` entry; it gained one alongside
# that fix, so all five now have it.
# Without it, .env does not exist inside the container and load_dotenv finds
# nothing — the two halves are one fix.
#
# force=True is THIS SERVICE'S, and the only such difference among the four.
# basicConfig is a silent no-op whenever the root logger already has a handler,
# so an import that configures logging at module scope (calc/oi.py used to) would
# win and discard this entry point's FileHandler — which is how
# data/logs/oi_daemon.log once sat empty while the daemon ran normally.
bootstrap.configure('oi_daemon.log', override_env=False, force=True)
logger = logging.getLogger(__name__)


class OIDaemon:
    """
    Daemon that subscribes to snapshot_ready events and processes them
    """

    def __init__(self, source_db: str = "data/options_database.db",
                 scores_db: str = "data/component_scores.db",
                 zmq_address: str = None):
        """
        Initialize OI Daemon

        Args:
            source_db: Path to options_database.db (source data)
            scores_db: Path to component_scores.db (where scores are stored)
            zmq_address: ZMQ address to subscribe to
        """
        self.source_db = source_db
        self.scores_db = scores_db
        self.zmq_address = zmq_address or os.getenv("ZMQ_SUBSCRIBE_ADDRESS", "tcp://127.0.0.1:5555")
        self.running = False
        self.executor = ThreadPoolExecutor(max_workers=4)

        # Initialize ComponentCalculator with retry logic
        logger.info(f"Initializing ComponentCalculator with source_db={source_db}, scores_db={scores_db}")

        # Wait for database to be created by engine (with retry)
        max_wait_seconds = 300  # 5 minutes max wait
        retry_interval = 5  # Check every 5 seconds
        elapsed = 0

        while not os.path.exists(source_db):
            if elapsed >= max_wait_seconds:
                logger.error(f"Timeout waiting for database: {source_db}")
                raise FileNotFoundError(f"Database not created after {max_wait_seconds}s: {source_db}")

            logger.info(f"Waiting for database to be created by engine: {source_db} (elapsed: {elapsed}s)")
            time.sleep(retry_interval)
            elapsed += retry_interval

        logger.info(f"Database found: {source_db}")
        # ALL THREE paths are passed. theses_db was omitted until 2026-08-06, which
        # meant it silently fell back to its module default — so this calculator
        # wrote to data/theses.db no matter where source_db pointed. Production was
        # unaffected (the default is that same path), but it made OIDaemon
        # impossible to construct in a test without mutating live thesis state,
        # which is the exact isolation the parameters were added for. Derived from
        # source_db's directory, the same way the sibling databases below are.
        self.calculator = ComponentCalculator(
            source_db=source_db,
            scores_db=scores_db,
            theses_db=os.path.join(os.path.dirname(source_db), "theses.db"),
        )

        # Initialize GEX and IV calculators
        gex_signals_db = os.path.join(os.path.dirname(source_db), "gex_signals.db")
        historical_db = os.path.join(os.path.dirname(source_db), "historical.db")

        self.gex_calculator = GEXCalculator(source_db=source_db, gex_signals_db=gex_signals_db)
        logger.info(f"Initialized GEXCalculator with gex_signals_db={gex_signals_db}")
        iv_signals_db = os.path.join(os.path.dirname(source_db), "iv_signals.db")
        self.iv_calculator = IVCalculator(
            source_db=source_db, iv_signals_db=iv_signals_db, historical_db=historical_db
        )
        logger.info(f"Initialized IVCalculator with iv_signals_db={iv_signals_db}")

        # Initialize ZMQ subscriber
        self.context = zmq.Context()
        self.subscriber = self.context.socket(zmq.SUB)
        self.subscriber.connect(self.zmq_address)
        self.subscriber.setsockopt_string(zmq.SUBSCRIBE, '')

        logger.info(f"ZMQ subscriber connected to {self.zmq_address}")

        # Setup signal handlers for graceful shutdown
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum, frame):
        """Handle shutdown signals gracefully"""
        logger.info(f"Received signal {signum}, shutting down gracefully...")
        self.running = False

    def start(self):
        """Start the daemon and begin processing messages"""
        logger.info("OI Daemon starting...")
        self.running = True

        try:
            while self.running:
                # Wait for messages with timeout to allow checking self.running
                if self.subscriber.poll(timeout=1000):  # 1 second timeout
                    message = self.subscriber.recv_string()
                    self._process_message(message)

        except Exception as e:
            logger.error(f"Error in main loop: {e}")
            raise

        finally:
            self._cleanup()

    def _score_asset(self, underlying_symbol: str, expiry: str,
                     expiries_in_cycle: int = None, sweep: str = None):
        """
        Worker method: runs all scoring for one asset snapshot. Called from thread pool.

        expiries_in_cycle and sweep reach IV only — the one calculator that buffers
        a whole cycle before computing; a 'front' sweep's arrival is not part of
        any cycle. GEX is front-month only (2026-11-16) and computes on every
        front-expiry arrival, skipping the rest itself. ComponentCalculator is
        strictly per-expiry and takes every message.
        """
        try:
            self.calculator.process_live_snapshot(underlying_symbol, expiry)
        except Exception as e:
            logger.error(f"OI scoring error for {underlying_symbol} {expiry}: {e}")

        try:
            self.gex_calculator.process_live_snapshot(underlying_symbol, expiry)
        except Exception as e:
            logger.error(f"GEX processing error for {underlying_symbol} {expiry}: {e}")

        try:
            self.iv_calculator.process_live_snapshot(
                underlying_symbol, expiry, expiries_in_cycle=expiries_in_cycle, sweep=sweep)
        except Exception as e:
            logger.error(f"IV processing error for {underlying_symbol} {expiry}: {e}")

        logger.info(f"Completed scoring for {underlying_symbol} expiry {expiry}")

    def _process_message(self, message: str):
        """
        Process incoming ZMQ message

        Args:
            message: JSON string containing event data
        """
        try:
            event_data = json.loads(message)

            # Validate message structure
            if event_data.get('event') != 'snapshot_ready':
                logger.warning(f"Unknown event type: {event_data.get('event')}")
                return

            underlying_symbol = event_data.get('underlying_symbol')
            expiry = event_data.get('expiry')
            timestamp = event_data.get('timestamp')
            # Deliberately NOT in the all() guard below: a missing count or role is
            # a contract problem for the cycle buffer to report, not a reason to
            # drop a snapshot whose OI scoring and gamma would otherwise have
            # been fine.
            expiries_in_cycle = event_data.get('expiries_in_cycle')
            sweep = event_data.get('sweep')

            if not all([underlying_symbol, expiry, timestamp]):
                logger.error(f"Invalid message format: {event_data}")
                return

            logger.info(f"Processing snapshot: {underlying_symbol} expiry {expiry} at {timestamp}")

            self.executor.submit(self._score_asset, underlying_symbol, expiry,
                                 expiries_in_cycle, sweep)
            logger.info(f"Submitted scoring job for {underlying_symbol} expiry {expiry}")

        except json.JSONDecodeError as e:
            logger.error(f"Failed to decode JSON message: {e}")
        except Exception as e:
            logger.error(f"Error processing message: {e}")
            import traceback
            traceback.print_exc()

    def _cleanup(self):
        """Cleanup resources"""
        logger.info("Cleaning up resources...")

        try:
            self.executor.shutdown(wait=True)
            logger.info("Thread pool shut down")
        except Exception as e:
            logger.error(f"Error shutting down executor: {e}")

        try:
            self.subscriber.close()
            self.context.term()
            logger.info("ZMQ resources cleaned up")
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")


def main():
    """Main entry point"""
    import argparse

    parser = argparse.ArgumentParser(description='OI Daemon - Live Snapshot Processor')
    parser.add_argument('--source-db', default='data/options_database.db',
                       help='Path to source database (default: data/options_database.db)')
    parser.add_argument('--scores-db', default='data/component_scores.db',
                       help='Path to scores database (default: data/component_scores.db)')
    parser.add_argument('--zmq-address', default=None,
                       help='ZMQ address to subscribe to (default: from ZMQ_SUBSCRIBE_ADDRESS env var or tcp://127.0.0.1:5555)')

    args = parser.parse_args()

    logger.info("=" * 60)
    logger.info("OI DAEMON - Live Snapshot Processing System")
    logger.info("=" * 60)
    logger.info(f"Source DB: {args.source_db}")
    logger.info(f"Scores DB: {args.scores_db}")
    logger.info("=" * 60)

    try:
        daemon = OIDaemon(
            source_db=args.source_db,
            scores_db=args.scores_db,
            zmq_address=args.zmq_address
        )
        logger.info(f"ZMQ Address: {daemon.zmq_address}")
        daemon.start()

    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received, shutting down...")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
