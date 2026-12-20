#!/usr/bin/env python3
"""Titik masuk bot cloud untuk EthioDeploy (otomatis jalan: python main.py)."""

from no_wick_bot import run


if __name__ == "__main__":
    run(source="oanda", env_file=".env.cloud", default_state="state_cloud.json", bot_name="Cloud Bot")
