#!/usr/bin/env python3
"""
Automation Recorder — entry point.

Usage:
    python main.py

Install dependencies first:
    pip install playwright pynput
    playwright install chromium

    # Windows desktop automation (optional):
    pip install pywinauto comtypes
"""
import sys
import os

# Ensure the recorder package directory is on the path so all local modules
# resolve regardless of where the script is invoked from.
sys.path.insert(0, os.path.dirname(__file__))

import tkinter as tk
from gui import RecorderApp


def main():
    root = tk.Tk()
    app = RecorderApp(root)
    app.run()


if __name__ == "__main__":
    main()
