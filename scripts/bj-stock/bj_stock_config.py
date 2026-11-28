"""Shared Supabase config for BJ Stock scripts.

Secret resolution order:
1. ``BJ_STOCK_SUPABASE_KEY`` env var
2. ``BJ_STOCK_SUPABASE_CONFIG`` env var pointing to a chmod-600 file
3. ``<this_dir>/.supabase-key`` (chmod 600 recommended)

``BJ_STOCK_SUPABASE_BASE`` env var overrides the default base URL.
"""

import os
from pathlib import Path


DEFAULT_BASE = "https://ksecrddwowrswfcbdknf.supabase.co"


def get_supabase_config() -> tuple[str, str]:
    """Return ``(base_url, api_key)`` from environment or config file.

    Raises ``RuntimeError`` if neither is set.
    """
    key = os.environ.get("BJ_STOCK_SUPABASE_KEY")
    base = os.environ.get("BJ_STOCK_SUPABASE_BASE", DEFAULT_BASE)

    if not key:
        config_path_env = os.environ.get("BJ_STOCK_SUPABASE_CONFIG")
        if config_path_env:
            cf = Path(config_path_env)
            if cf.exists():
                key = cf.read_text().strip()

    if not key:
        default_path = Path(__file__).parent / ".supabase-key"
        if default_path.exists():
            key = default_path.read_text().strip()

    if not key:
        raise RuntimeError(
            "BJ Stock Supabase key not configured. "
            "Set BJ_STOCK_SUPABASE_KEY env var or create "
            f"{Path(__file__).parent / '.supabase-key'} (chmod 600)."
        )

    return base, key
