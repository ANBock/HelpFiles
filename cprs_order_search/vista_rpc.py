"""
VistA RPC Broker connection module.

Supports two connection modes:
  1. PIV-authenticated: pass an already-authenticated socket
     session = VistASession(authenticated_socket=sock)

  2. Access/Verify code (dev/test):
     session = VistASession.connect(host, port, access_code, verify_code)

After construction, call session.rpc(name, *params) to invoke any RPC.
The session sets context to OR CPRS GUI CHART automatically.
"""

import socket
import re
import configparser
import os
from typing import Optional


# ---------------------------------------------------------------------------
# Wire-protocol helpers (XWB RPC Broker protocol)
# ---------------------------------------------------------------------------

_HEADER = b"[XWB]"
_EOT = b"\x04"
_NUL = b"\x00"


def _encode_string(s: str) -> bytes:
    """Encode a string parameter: length-prefix as 3-char decimal, then value."""
    encoded = s.encode("latin-1", errors="replace")
    return f"{len(encoded):03d}".encode() + encoded


def _build_rpc_packet(rpc_name: str, params: list) -> bytes:
    """
    Build an XWB RPC request packet.

    Format (simplified XWB 1.1 wire protocol):
        [XWB]  version  rpc-name  param-count  params...  EOT
    """
    parts = [_HEADER, b"10304\x0a"]  # header + version tag

    # RPC name
    parts.append(b"\x02")  # literal type indicator
    parts.append(_encode_string(rpc_name))

    # Parameters
    if params:
        parts.append(b"\x05")  # param block start
        for p in params:
            if isinstance(p, dict):
                # Array/list parameter
                parts.append(b"\x04")  # array type
                for k, v in p.items():
                    parts.append(_encode_string(str(k)))
                    parts.append(_encode_string(str(v)))
                parts.append(b"\xff")  # array end
            else:
                # Literal string parameter
                parts.append(b"\x01")  # literal type
                parts.append(_encode_string(str(p) if p is not None else ""))
    else:
        parts.append(b"\x04\xff")  # empty param block

    parts.append(_EOT)
    return b"".join(parts)


def _recv_response(sock: socket.socket) -> str:
    """Read a full RPC response (terminated by EOT or \x00\x00)."""
    buf = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if buf.endswith(_EOT) or buf.endswith(b"\x00\x00"):
            break
    return buf.rstrip(b"\x04\x00").decode("latin-1", errors="replace")


# ---------------------------------------------------------------------------
# VistASession
# ---------------------------------------------------------------------------

class VistARPCError(Exception):
    """Raised when VistA returns an error response."""


class VistASession:
    """
    Thin wrapper around an authenticated VistA RPC Broker TCP connection.

    Usage (PIV-authenticated — caller provides socket):
        session = VistASession(authenticated_socket=sock)

    Usage (Access/Verify code — dev/test):
        session = VistASession.connect(host, port, access_code, verify_code)

    Then:
        result = session.rpc("ORWU USERINFO")
        rows   = session.rpc_list("ORWDX WRLST", location_ien)
    """

    CONTEXT = "OR CPRS GUI CHART"

    def __init__(self, authenticated_socket: socket.socket):
        self._sock = authenticated_socket
        self._sock.settimeout(30)

    # ------------------------------------------------------------------
    # Factory: Access/Verify code connection (dev/test only)
    # ------------------------------------------------------------------

    @classmethod
    def connect(
        cls,
        host: str,
        port: int,
        access_code: str,
        verify_code: str,
        context: str = CONTEXT,
    ) -> "VistASession":
        """
        Open a new RPC Broker connection using Access/Verify codes.
        For production use, supply an already-authenticated socket instead.
        """
        sock = socket.create_connection((host, port), timeout=15)
        sock.settimeout(30)

        # Initiation handshake
        sock.sendall(
            b"[XWB]10304\x0aTCPCONNECT50013"
            + host.encode()
            + b"f"
            + str(port).encode()
            + b"f"
        )
        _recv_response(sock)  # discard ack

        session = cls(sock)

        # Negotiate signon
        session._raw_send("XUS SIGNON SETUP", [])
        _recv_response(sock)

        # Authenticate
        av = f"{access_code};{verify_code}"
        result = session.rpc("XUS AV CODE", av)
        if "FAILED" in result.upper() or result.startswith("0"):
            sock.close()
            raise VistARPCError(f"Authentication failed: {result}")

        # Set context
        session.set_context(context)
        return session

    # ------------------------------------------------------------------
    # Factory: load from config.ini + env vars (dev/test)
    # ------------------------------------------------------------------

    @classmethod
    def from_config(cls, config_path: str = "config.ini") -> "VistASession":
        cfg = configparser.ConfigParser()
        cfg.read(config_path)
        host = cfg.get("vista", "host")
        port = cfg.getint("vista", "port", fallback=9210)
        access_code = os.environ.get("VISTA_ACCESS_CODE", "")
        verify_code = os.environ.get("VISTA_VERIFY_CODE", "")
        if not access_code or not verify_code:
            raise VistARPCError(
                "Set VISTA_ACCESS_CODE and VISTA_VERIFY_CODE environment variables "
                "for dev/test connections (PIV auth supplies its own socket)."
            )
        return cls.connect(host, port, access_code, verify_code)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def set_context(self, context: str) -> None:
        result = self.rpc("XWB CREATE CONTEXT", context)
        if result and result != "1":
            raise VistARPCError(f"Could not set context '{context}': {result}")

    def rpc(self, name: str, *params) -> str:
        """Call an RPC and return the raw response string."""
        self._raw_send(name, list(params))
        return _recv_response(self._sock)

    def rpc_list(self, name: str, *params) -> list[str]:
        """Call an RPC and split the response into lines."""
        raw = self.rpc(name, *params)
        return [line for line in raw.split("\r\n") if line]

    def close(self) -> None:
        try:
            self._sock.sendall(b"[XWB]10304\x0aSYSTEM CLOSE50013f")
        except OSError:
            pass
        self._sock.close()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _raw_send(self, name: str, params: list) -> None:
        packet = _build_rpc_packet(name, params)
        self._sock.sendall(packet)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
