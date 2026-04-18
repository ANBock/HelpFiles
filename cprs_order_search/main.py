"""
CPRS Order Search — entry point.

Usage:
    python main.py [--config config.ini]

On first run (dev/test):
    Set env vars VISTA_ACCESS_CODE and VISTA_VERIFY_CODE.
    Edit config.ini with the VistA host and port.

For PIV-authenticated production use:
    Modify this file to call your PIV auth code and pass the resulting
    authenticated socket to VistASession(authenticated_socket=sock).
    See vista_rpc.py for the expected interface.
"""

import sys
import argparse
import configparser
import threading
import tkinter as tk
from tkinter import messagebox

from vista_rpc import VistASession, VistARPCError
from orderable_items import load_orderable_items, OrderableItemIndex
from gui import SearchWindow


def _load_config(path: str) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read(path)
    return cfg


def _connect(cfg: configparser.ConfigParser) -> VistASession:
    """
    Establish a VistA session.

    TO INTEGRATE PIV AUTH: replace this function body with your PIV auth code.
    Your code should return a VistASession built from an authenticated socket:

        sock = your_piv_auth_module.connect(host, port)
        session = VistASession(authenticated_socket=sock)
        session.set_context("OR CPRS GUI CHART")
        return session
    """
    return VistASession.from_config(cfg.get("DEFAULT", "config_path", fallback="config.ini"))


def main():
    parser = argparse.ArgumentParser(description="CPRS Order Search Tool")
    parser.add_argument("--config", default="config.ini", help="Path to config.ini")
    args = parser.parse_args()

    cfg = _load_config(args.config)
    host = cfg.get("vista", "host", fallback="")
    port = cfg.getint("vista", "port", fallback=9210)
    location_ien = cfg.get("location", "location_ien", fallback="1")

    if not host:
        print("ERROR: Set [vista] host in config.ini")
        sys.exit(1)

    # Splash / loading window while we connect + load orderable items
    splash = tk.Tk()
    splash.title("CPRS Order Search — Starting")
    splash.geometry("360x120")
    splash.resizable(False, False)
    splash.attributes("-topmost", True)
    status_var = tk.StringVar(value="Connecting to VistA…")
    tk.Label(splash, textvariable=status_var, font=("Arial", 11), pady=30).pack()
    splash.update()

    session = None
    index = None
    error = None

    def _startup():
        nonlocal session, index, error
        try:
            status_var.set("Connecting to VistA…")
            splash.update()

            # ── PIV auth hook ──────────────────────────────────────────
            # Replace the line below with your PIV auth call if needed.
            # See the docstring above _connect() for the expected interface.
            session = VistASession.from_config(args.config)
            # ──────────────────────────────────────────────────────────

            status_var.set("Loading orderable items…")
            splash.update()
            items = load_orderable_items(session, location_ien=location_ien)
            index = OrderableItemIndex(items)
            status_var.set(f"Loaded {len(items)} orderable items.")
            splash.update()
        except VistARPCError as e:
            error = str(e)
        except Exception as e:
            error = f"Unexpected error: {e}"

    # Run startup in the main thread (tkinter is not thread-safe for updates)
    _startup()

    splash.destroy()

    if error:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Connection Error", error)
        root.destroy()
        sys.exit(1)

    app = SearchWindow(session=session, index=index)
    app.mainloop()

    if session:
        session.close()


if __name__ == "__main__":
    main()
