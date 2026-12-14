"""python -m lv4 build|verify …（见 lv4/cli.py）。"""
import sys

from .cli import main

sys.exit(main())
