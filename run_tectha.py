#!/usr/bin/env python
"""Tec Tha Lead Generation & Outreach Automation Runner.

Automatically loads .env configuration and executes OpenOutreach commands
with Tec Tha's campaign target and product documentation.
"""
import os
import sys
from pathlib import Path

# Load .env file if it exists
env_path = Path(__file__).resolve().parent / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip())

# Default to Tec Tha's custom documentation if not overridden
product_docs = Path(__file__).resolve().parent / "data" / "tec_tha" / "product_docs.md"
campaign_target = Path(__file__).resolve().parent / "data" / "tec_tha" / "campaign_target.md"

if product_docs.exists() and "OPENOUTFIND_PRODUCT_DOCS" not in os.environ:
    os.environ["OPENOUTFIND_PRODUCT_DOCS"] = product_docs.read_text(encoding="utf-8")
    os.environ["OUTSEND_PRODUCT_DOCS"] = os.environ["OPENOUTFIND_PRODUCT_DOCS"]

if campaign_target.exists() and "OPENOUTFIND_CAMPAIGN_TARGET" not in os.environ:
    os.environ["OPENOUTFIND_CAMPAIGN_TARGET"] = campaign_target.read_text(encoding="utf-8")
    os.environ["OUTSEND_CAMPAIGN_TARGET"] = os.environ["OPENOUTFIND_CAMPAIGN_TARGET"]

# Delegate to OpenOutreach CLI
from openoutreach.__main__ import main  # noqa: E402

if __name__ == "__main__":
    main()
