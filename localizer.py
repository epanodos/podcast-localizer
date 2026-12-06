#!/usr/bin/env python3
"""Convenience entrypoint for Podcast Localizer V2 (`python localizer.py <command>`)."""
import sys

from pipeline.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
