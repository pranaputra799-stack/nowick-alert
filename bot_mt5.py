#!/usr/bin/env python3
"""Bot No-Wick untuk MT5 lokal (laptop Windows)."""

from no_wick_bot import run

if __name__ == "__main__":
    run(source="mt5", env_file=".env.mt5", default_state="state_mt5.json", bot_name="MT5 Bot")
