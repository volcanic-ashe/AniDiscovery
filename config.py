# Secret storage split:
#   .env file   -> TMDB_API_KEY, DB_PATH 

import argparse
import getpass
import logging
import os
import sys

import keyring
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ── .env values ───────────────────────────────────────────────────────────────
def load_env_config() -> dict:
    """
    Returns non-sensitive config loaded from .env.
    Exits with a clear message if required values are missing.
    """
    tmdb_key = os.getenv("TMDB_API_KEY")
    db_path  = os.getenv("DB_PATH", "anidiscovery.db")

    if not tmdb_key:
        logger.error("TMDB_API_KEY is not set. Add it to your .env file.")
        sys.exit(1)

    return {
        "tmdb_api_key": tmdb_key,
        "db_path":      db_path,
    }
