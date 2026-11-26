"""
Real-time OHLC Data Publisher

PURPOSE:
Fetch live quotes for all assets in assets_select.csv and publish via ZMQ

ARCHITECTURE:
- Load assets from CSV, grouped by exchange segment
- Poll Dhan API every 5 seconds
- Publish price updates via ZMQ for downstream consumers (hit_trigger_daemon)

REFRESH RATE: 5 seconds (configurable via REFRESH_INTERVAL_SECONDS)
"""

import os
import sys
import time
import logging
import requests
import pandas as pd
from datetime import datetime
from typing import Dict, List, Optional
from dotenv import load_dotenv
import signal
import threading
import zmq
import json

from market.scheduler import ScheduleManager
from config.asset_config import get_all_assets, get_asset, underlying_symbol

# The heartbeat path lives in heartbeat.py, with the dashboard's reader — it was
# spelled out here AND there, hand-synced across two files.
from services import heartbeat
from services import bootstrap

# ================================
# CONFIGURATION
# ================================

REFRESH_INTERVAL_SECONDS = 5
API_RATE_LIMIT_SECONDS = 1.0  # Dhan API limit: 1 request per second
API_TIMEOUT_SECONDS = 30

# ⚠ THE BASE URL IS CONFIGURABLE, AND SHARED WITH engine.py AND renew_token.py.
# All three honour DHAN_BASE_URL. This module used to hardcode the whole URL, so
# pointing that variable at a sandbox or a new API version moved OI collection
# and token renewal while the price feed kept calling production — no error,
# just two halves of the system addressing different hosts.
#
# ⚠ IT IS READ IN _load_credentials, NOT HERE. load_dotenv(override=True) runs
# there, so a module-level os.getenv would evaluate BEFORE .env is loaded and
# silently return this default even when the variable is set.
DEFAULT_DHAN_BASE_URL = "https://api.dhan.co/v2"

# This module's own endpoint. The base is shared; the path is not — that is what
# makes this a composition rather than a shared URL.
QUOTE_ENDPOINT = "/marketfeed/quote"

# Backoff above the rate-limit floor. Dhan's marketfeed limit is 1/sec, which is
# correctly different from engine.py's 3.0s option-chain sweep — the FLOOR is not
# what was missing, the backoff above it was.
API_MAX_BACKOFF_SECONDS = 10.0
API_MAX_RETRIES = 3

# ⚠ THIS CALL MUST STAY ABOVE THE ZMQ READS BELOW. It loads .env, and
# ZMQ_PUBLISH_PORT / ZMQ_PUBLISH_ADDRESS are read from the environment at module
# scope — move it down and a port set in .env is silently ignored while the
# setting looks honoured. Same trap as LOG_LEVEL; see services/bootstrap.py.
#
# override_env=False is this module's existing behaviour: its plain load_dotenv()
# does NOT override, because the load_dotenv(override=True) inside
# _load_credentials is what owns credential precedence.
bootstrap.configure('ohlc_engine.log', override_env=False)
logger = logging.getLogger(__name__)

# ZMQ configuration
ZMQ_PUBLISH_PORT = int(os.getenv("ZMQ_PUBLISH_PORT", "5556"))
ZMQ_PUBLISH_ADDRESS = os.getenv("ZMQ_PUBLISH_ADDRESS", f"tcp://0.0.0.0:{ZMQ_PUBLISH_PORT}")

# ================================
# DHAN QUOTE FETCHER
# ================================

class DhanQuoteFetcher:
    """Fetch quotes from Dhan API"""

    def __init__(self):
        self.access_token = None
        self.client_id = None
        self.base_url = DEFAULT_DHAN_BASE_URL
        self.last_api_call = 0
        # The CURRENT gap between requests. Starts at the floor and is raised by
        # a 429, decayed back on success. A module constant cannot be raised,
        # which is why there was nothing for a 429 to act on.
        self._delay = API_RATE_LIMIT_SECONDS
        self._load_credentials()

    def _load_credentials(self):
        """Load API credentials and the base URL from the environment."""
        load_dotenv(override=True)

        self.access_token = os.getenv('DHAN_ACCESS_TOKEN')
        self.client_id = os.getenv('DHAN_CLIENT_ID')
        # Read HERE, after load_dotenv — see DEFAULT_DHAN_BASE_URL.
        self.base_url = os.getenv('DHAN_BASE_URL', DEFAULT_DHAN_BASE_URL).rstrip('/')

        if not self.access_token or not self.client_id:
            logger.error("Missing DHAN_ACCESS_TOKEN or DHAN_CLIENT_ID in .env file")
            raise ValueError("API credentials not found")

        logger.info(f"API credentials loaded successfully (base {self.base_url})")

    def _respect_rate_limit(self):
        """Wait out the current inter-request gap — never shorter than the floor."""
        time_since_last = time.time() - self.last_api_call
        if time_since_last < self._delay:
            time.sleep(self._delay - time_since_last)

    def fetch_quotes(self, grouped_assets: Dict[str, List[int]]) -> Optional[Dict]:
        """
        Fetch OHLC quotes for grouped assets

        Args:
            grouped_assets: {"NSE_EQ": [asset_id1, asset_id2], "IDX_I": [asset_id3]}

        Returns:
            API response data or None if failed
        """
        headers = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'access-token': self.access_token,
            'client-id': self.client_id
        }
        url = f"{self.base_url}{QUOTE_ENDPOINT}"

        for attempt in range(API_MAX_RETRIES + 1):
            try:
                self._respect_rate_limit()

                response = requests.post(url, json=grouped_assets, headers=headers,
                                         timeout=API_TIMEOUT_SECONDS)
                self.last_api_call = time.time()

                # ⚠ 429 MUST BACK OFF. Without this the caller simply retried in
                # REFRESH_INTERVAL_SECONDS, for ever — which is the behaviour that
                # keeps a rate-limited feed rate-limited. Doubling to a ceiling
                # mirrors engine._make_api_request.
                if response.status_code == 429:
                    self._delay = min(API_MAX_BACKOFF_SECONDS, self._delay * 2)
                    logger.warning(
                        f"Rate limited by Dhan — inter-request gap now {self._delay:.1f}s "
                        f"(attempt {attempt + 1}/{API_MAX_RETRIES + 1})")
                    if attempt < API_MAX_RETRIES:
                        time.sleep(self._delay)
                        continue
                    return None

                if response.status_code != 200:
                    logger.error(f"API request failed with status {response.status_code}: {response.text}")
                    return None

                api_data = response.json()

                if api_data.get('status') != 'success':
                    logger.error(f"API returned unsuccessful status: {api_data}")
                    return None

                # Clean call — ease back toward the floor. Without this decay a
                # single 429 would double the gap permanently.
                self._delay = max(API_RATE_LIMIT_SECONDS, self._delay * 0.9)

                asset_count = sum(len(assets) for assets in grouped_assets.values())
                logger.info(f"Successfully fetched quotes for {asset_count} assets")
                return api_data.get('data', {})

            except requests.exceptions.RequestException as e:
                logger.error(f"Network error during API request "
                             f"(attempt {attempt + 1}/{API_MAX_RETRIES + 1}): {e}")
                if attempt < API_MAX_RETRIES:
                    time.sleep((attempt + 1) * 2)
                    continue
                return None
            except Exception as e:
                logger.error(f"Unexpected error during quote fetch: {e}")
                return None

        return None

# ================================
# MAIN OHLC ENGINE
# ================================

class OHLCEngine:
    """Main orchestrator for OHLC data collection and publishing"""

    # No csv_path parameter: the asset registry comes from asset_config, which
    # owns the file. It was stored and never read once _load_assets stopped
    # naming it, and a `csv_path` argument on a class that reads no CSV
    # advertises a configuration point that does nothing.
    def __init__(self, refresh_interval: int = 5):
        self.refresh_interval = refresh_interval
        self.quote_fetcher = DhanQuoteFetcher()
        self.running = False
        self.fetch_thread = None
        self.fetch_count = 0
        self.success_count = 0
        self.error_count = 0
        self.zmq_lock = threading.Lock()

        # Shared schedule manager (same config as engine.py)
        self.schedule_manager = ScheduleManager()

        # Asset data
        self.assets = None
        self.grouped_assets = None

        # Initialize ZMQ publisher
        self.zmq_context = zmq.Context()
        self.zmq_publisher = self.zmq_context.socket(zmq.PUB)
        self.zmq_publisher.bind(ZMQ_PUBLISH_ADDRESS)
        logger.info(f"ZMQ Publisher initialized on {ZMQ_PUBLISH_ADDRESS}")

        # Auto-load assets
        self._load_assets()

    def _load_assets(self) -> bool:
        """
        Group the asset registry by exchange segment, for batched quote calls.

        Reads `asset_config.get_all_assets()` — validated AssetInfo objects —
        rather than iterating the raw frame. The frame form was the third
        hand-parse of one registry in this codebase, pulling `segment_code` and
        `asset_id` out as untyped cells that asset_config has already checked.
        """
        try:
            self.assets = get_all_assets()

            self.grouped_assets = {}
            for asset in self.assets:
                self.grouped_assets.setdefault(asset.segment_code, []).append(asset.asset_id)

            logger.info(f"Loaded {len(self.assets)} assets from the shared registry")
            logger.info(f"Exchange segments: {list(self.grouped_assets.keys())}")
            return True

        except Exception as e:
            logger.error(f"Failed to load assets: {e}")
            return False

    def start(self):
        """Start the OHLC data collection engine"""
        logger.info("=== OHLC Engine Starting ===")

        if not self.assets:
            logger.error("No assets loaded - cannot start engine")
            return False

        # Start fetching in background thread
        self.running = True
        self.fetch_thread = threading.Thread(target=self._fetch_loop, daemon=True)
        self.fetch_thread.start()

        logger.info(f"OHLC Engine started - fetching every {self.refresh_interval} seconds")
        return True

    def stop(self):
        """Stop the OHLC data collection engine"""
        logger.info("=== OHLC Engine Stopping ===")
        self.running = False

        if self.fetch_thread and self.fetch_thread.is_alive():
            self.fetch_thread.join(timeout=10)

        logger.info("OHLC Engine stopped")

    def cleanup(self):
        """Cleanup ZMQ resources"""
        with self.zmq_lock:
            try:
                self.zmq_publisher.close()
                self.zmq_context.term()
                logger.info("ZMQ publisher closed")
            except Exception as e:
                logger.error(f"Error closing ZMQ: {e}")

    def _publish_price_updates(self, records: List[Dict]) -> None:
        """
        Publish price updates via ZMQ for downstream consumers

        Args:
            records: List of price records to publish
        """
        if not self.running:
            return

        try:
            with self.zmq_lock:
                if not self.running:
                    return

                timestamp = datetime.now().isoformat()

                for record in records:
                    asset_id = record.get('asset_id')
                    if not asset_id:
                        continue

                    # Create message with fields required by hit_trigger_daemon
                    message = {
                        'asset_id': asset_id,
                        'symbol': record.get('symbol'),
                        'segment_code': record.get('segment_code'),
                        'last_price': record.get('last_price'),
                        'open_price': record.get('open_price'),
                        'high_price': record.get('high_price'),
                        'low_price': record.get('low_price'),
                        'volume': record.get('volume'),
                        'average_price': record.get('average_price'),
                        'interval_volume': record.get('interval_volume'),
                        'timestamp': timestamp
                    }

                    # Publish on topic PRICE.asset_{id}_{segment}. The segment is
                    # part of the identity, not decoration — asset_id alone is
                    # reused across segments, so a topic without it would address
                    # two different instruments.
                    sym = underlying_symbol(asset_id, record.get('segment_code', ''))
                    topic = f"PRICE.{sym}"
                    self.zmq_publisher.send_string(f"{topic} {json.dumps(message)}")

                logger.debug(f"Published {len(records)} price updates via ZMQ")

        except zmq.ZMQError as e:
            if self.running:
                logger.error(f"ZMQ error publishing price updates: {e}")
        except Exception as e:
            logger.error(f"Error publishing price updates: {e}")

    def _fetch_loop(self):
        """Main fetch loop running in background thread"""
        while self.running:
            try:
                # Respect shared schedule window (same config as engine.py)
                if not self.schedule_manager.should_run_now():
                    logger.info("Outside collection window - sleeping for 60 seconds")
                    time.sleep(60)
                    continue

                start_time = time.time()

                if not self.grouped_assets:
                    logger.warning("No assets to fetch")
                    time.sleep(self.refresh_interval)
                    continue

                # Fetch quotes from API
                self.fetch_count += 1
                api_data = self.quote_fetcher.fetch_quotes(self.grouped_assets)

                if api_data:
                    # Process and publish the data
                    records = self._process_api_data(api_data)

                    if records:
                        self.success_count += 1
                        duration_ms = int((time.time() - start_time) * 1000)
                        logger.info(f"Fetch cycle completed: {len(records)} records in {duration_ms}ms")

                        # Heartbeat for the dashboard's aliveness dot. Never
                        # raises — see heartbeat.touch.
                        heartbeat.touch(heartbeat.OHLC)

                        # Publish price updates via ZMQ
                        self._publish_price_updates(records)
                    else:
                        self.error_count += 1
                        logger.warning("No records generated from API data")
                else:
                    self.error_count += 1
                    logger.error("Failed to fetch quotes from API")

                # Wait for next cycle
                elapsed = time.time() - start_time
                sleep_time = max(0, self.refresh_interval - elapsed)
                if sleep_time > 0:
                    time.sleep(sleep_time)

            except Exception as e:
                logger.error(f"Error in fetch loop: {e}")
                time.sleep(self.refresh_interval)

    def _process_api_data(self, api_data: Dict) -> List[Dict]:
        """Process API response into price records"""
        records = []

        try:
            for segment_code, securities in api_data.items():
                for asset_id_str, market_data in securities.items():
                    asset_id = int(asset_id_str)

                    # Get asset info
                    asset_info = get_asset(asset_id, segment_code)
                    if asset_info is None:
                        logger.warning(f"Asset info not found for ID {asset_id} segment {segment_code}")
                        continue

                    asset_name = asset_info.asset_name

                    # Extract price data
                    last_price = market_data.get('last_price', 0)
                    ohlc = market_data.get('ohlc', {})

                    record = {
                        'asset_id': asset_id,
                        'symbol': asset_name,
                        'segment_code': segment_code,
                        'last_price': round(last_price, 2) if last_price else 0,
                        'open_price': round(ohlc.get('open', 0), 2),
                        'high_price': round(ohlc.get('high', 0), 2),
                        'low_price': round(ohlc.get('low', 0), 2),
                        'volume': market_data.get('volume', 0),
                        'average_price': round(market_data.get('average_price', 0), 2) if market_data.get('average_price') else None,
                        'interval_volume': 0  # Placeholder - not calculated anymore
                    }

                    records.append(record)

            logger.debug(f"Processed {len(records)} records from API data")

        except Exception as e:
            logger.error(f"Error processing API data: {e}")

        return records

    def get_engine_status(self) -> Dict:
        """Get current engine status and statistics"""
        success_rate = 0
        if self.fetch_count > 0:
            success_rate = (self.success_count / self.fetch_count) * 100

        return {
            'running': self.running,
            'fetch_count': self.fetch_count,
            'success_count': self.success_count,
            'error_count': self.error_count,
            'success_rate': round(success_rate, 1),
            'refresh_interval': self.refresh_interval,
            'loaded_assets_count': len(self.assets) if self.assets else 0
        }

# ================================
# MAIN EXECUTION
# ================================

def signal_handler(signum, frame):
    """Handle shutdown signals gracefully"""
    logger.info(f"Received signal {signum} - shutting down gracefully")
    if 'engine' in globals():
        engine.stop()
        engine.cleanup()
    sys.exit(0)

def main():
    """Main entry point"""
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        logger.info("=== OHLC Data Publisher ===")
        logger.info(f"Configuration:")
        logger.info(f"  - Refresh interval: {REFRESH_INTERVAL_SECONDS} seconds")
        logger.info(f"  - API rate limit: {API_RATE_LIMIT_SECONDS} seconds")
        logger.info(f"  - ZMQ publish address: {ZMQ_PUBLISH_ADDRESS}")

        # Create and start engine
        global engine
        engine = OHLCEngine()

        sched_config = engine.schedule_manager.schedule_config
        logger.info("Schedule Configuration:")
        logger.info(f"  - Enabled: {sched_config['enabled']}")
        logger.info(f"  - Schedule Type: {sched_config['schedule_type']}")
        logger.info(f"  - Time Window: {sched_config['start_time']} - {sched_config['end_time']}")
        if not sched_config['enabled']:
            logger.warning("Scheduling is DISABLED - engine will run continuously without schedule restrictions")

        if engine.start():
            logger.info("Engine started successfully - press Ctrl+C to stop")

            # Keep main thread alive
            try:
                while engine.running:
                    time.sleep(1)
            except KeyboardInterrupt:
                logger.info("Keyboard interrupt received")
        else:
            logger.error("Failed to start engine")
            return 1

    except Exception as e:
        logger.error(f"Fatal error: {e}")
        return 1
    finally:
        if 'engine' in globals():
            engine.stop()
            engine.cleanup()

    return 0

if __name__ == "__main__":
    sys.exit(main())
