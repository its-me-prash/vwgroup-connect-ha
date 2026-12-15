# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Companion transport that talks to the ADB Bridge add-on instead of a phone.

Why this exists: the direct transport (``NetworkAdbTransport``) speaks classic
ADB with the pure-python ``adb-shell`` library, which cannot do the TLS +
pairing handshake Android 11 and newer require for wireless debugging. On a
modern phone it reaches the port and fails. The add-on bundles the real ``adb``
binary, does the pairing, and exposes two endpoints:

    GET  /health  -> {"connected": bool, "serial": str|None, ...}
    POST /shell   -> body is a shell command, returns {"stdout", "stderr", "rc"}

Both take an ``X-Token`` header when the add-on has an ``api_token`` set.

Everything above the wire is unchanged: ``dump_ui``, ``foreground_app``,
``tap``, ``wake`` and the rest are all built on ``shell()`` in the base class,
so subclassing and replacing the four connection primitives is enough. The
screen parsing, the presets and the write quarantine never learn which
transport they are running on.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .transport import CompanionTransportError, NetworkAdbTransport

_LOGGER = logging.getLogger(__name__)

_DEFAULT_PORT = 8129
# How long an unload waits for /shell requests already sent to answer: the
# longest one is a 30 s resource read plus the 5 s HTTP margin.
_INFLIGHT_WAIT_S = 40.0


# What the add-on's adb error says, as a fixed description. Its own text can
# carry the phone's IP or serial, so it is never passed on.
_ADDON_REASONS = (
    ("unauthorized", "the phone has not authorised debugging for the add-on"),
    ("pair", "the phone needs to be paired with the add-on again"),
    ("offline", "the phone is offline to adb"),
    ("refused", "the phone refused the adb connection"),
    ("timed out", "the phone did not answer in time"),
    ("timeout", "the phone did not answer in time"),
)


def _addon_reason(error: object) -> str:
    text = str(error or "").casefold()
    if not text:
        return ""
    return next(
        (reason for key, reason in _ADDON_REASONS if key in text),
        "see the add-on log for the reason",
    )


# POST /pair — a fixed, user-readable reason per status. NEVER the add-on's own
# text (it can carry the phone's IP or serial). 202/200 = accepted.
_PAIR_REASONS = {
    400: "the add-on rejected the pairing request — the code must be exactly six digits",
    403: (
        "the add-on rejected the request; set api_token in the add-on "
        "configuration and enter the same token here"
    ),
    404: (
        "this ADB Bridge add-on is too old to pair from Home Assistant — "
        "update the add-on, then try again"
    ),
    409: (
        "the add-on already has a phone connected, or strict device selection "
        "is on; disconnect the phone or turn that off, then try again"
    ),
    413: "the pairing request was too large",
    500: (
        "the add-on could not read its own options; restart the ADB Bridge "
        "add-on and try again"
    ),
}

# GET /health — the add-on's phase fields and their known values. A value
# outside its set (a newer add-on) maps to "unknown" so the status sensor can
# never crash on it.
_HEALTH_PHASES = {
    "adb_server_phase": frozenset(
        {"starting", "ready", "timeout", "failed"}
    ),
    "pairing_phase": frozenset({
        "not_requested", "waiting", "pairing", "paired", "failed", "timeout",
        "expired", "needs_fresh_request", "ambiguous", "state_unavailable",
        "paired_identity_unavailable", "paired_needs_manual_address",
    }),
    "connection_phase": frozenset(
        {
            "waiting", "connected", "timeout", "failed",
            "waiting_for_adb_server", "awaiting_device",
        }
    ),
    "selection_phase": frozenset(
        {"compatible", "unselected", "manual", "bound", "ambiguous"}
    ),
}


class AddOnAdbTransport(NetworkAdbTransport):
    """Runs shell commands through the add-on's local HTTP API."""

    # The add-on API has no file push: the 4.8.1 departure editor helper cannot
    # be copied to the phone, so that edit is refused before the page is touched.
    can_read_hidden_nodes = False

    def __init__(
        self,
        host: str,
        port: int = _DEFAULT_PORT,
        *,
        token: str = "",
        session: object | None = None,
        wake_sleep: bool = False,
        close_app: bool = False,
    ) -> None:
        # The base class stores host/port and the wake_sleep/close_app opt-ins;
        # the adbkey path is meaningless here (the add-on owns the key), so blank.
        super().__init__(
            host, port or _DEFAULT_PORT, "",
            wake_sleep=wake_sleep, close_app=close_app,
        )
        self._token = token or ""
        self._session = session
        self._serial: str | None = None
        # The /shell requests in flight, so ``shutdown`` can wait for them.
        self._inflight: set[asyncio.Future[str]] = set()

    # -- helpers --------------------------------------------------------------

    @property
    def _base(self) -> str:
        return f"http://{self._host}:{self._port}"

    def _headers(self) -> dict[str, str]:
        return {"X-Token": self._token} if self._token else {}

    async def _get_session(self) -> object:
        if self._session is None:
            from aiohttp import ClientSession  # noqa: PLC0415

            self._session = ClientSession()
            self._owns_session = True
        return self._session

    # -- connection -----------------------------------------------------------

    async def connect(self, timeout_s: float = 10.0) -> None:
        """Ask the add-on whether it currently has a phone.

        There is no socket for us to open: the add-on holds the ADB connection.
        "Connected" therefore means the add-on reports a phone in device state,
        and the failure messages point at the add-on rather than at the phone,
        because that is where the user has to look.
        """
        from aiohttp import ClientError, ClientTimeout  # noqa: PLC0415

        self._refuse_if_shut_down()
        session = await self._get_session()
        try:
            async with session.get(  # type: ignore[attr-defined]
                f"{self._base}/health",
                headers=self._headers(),
                timeout=ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status == 403:
                    raise CompanionTransportError(
                        "the add-on rejected the token; check that the token "
                        "here matches api_token in the add-on configuration"
                    )
                if resp.status >= 400:
                    raise CompanionTransportError(
                        f"the add-on answered HTTP {resp.status} on /health"
                    )
                payload = await resp.json(content_type=None)
        except (TimeoutError, ClientError, OSError) as err:
            raise CompanionTransportError(
                f"could not reach the ADB Bridge add-on at {self._base} "
                f"({type(err).__name__}); check the add-on is started and that "
                "the host and port match its configuration"
            ) from err

        if not isinstance(payload, dict) or not payload.get("connected"):
            reason = ""
            if isinstance(payload, dict):
                reason = _addon_reason(payload.get("last_error"))
            raise CompanionTransportError(
                "the add-on is running but has no phone connected"
                + (f": {reason}" if reason else "")
            )
        self._serial = payload.get("serial") or None
        # The base class treats a non-None _device as "connected"; there is no
        # adb-shell device here, so the serial stands in for it.
        self._device = self._serial or True

    async def close(self) -> None:
        self._device = None
        self._serial = None
        if getattr(self, "_owns_session", False) and self._session is not None:
            try:
                await self._session.close()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            self._session = None
            self._owns_session = False

    async def shutdown(self) -> bool:
        """Close for good, once the /shell requests already sent have answered.

        A command the add-on accepted cannot be called back, so it is waited
        for rather than abandoned (bounded by the requests' own HTTP timeouts),
        and no further command is sent meanwhile. Returns False when one did
        not answer: the add-on may still be running it.
        """
        self._shut_down = True
        pending = list(self._inflight)
        answered = True
        if pending:
            done, still = await asyncio.wait(pending, timeout=_INFLIGHT_WAIT_S)
            answered = not still and all(
                not f.cancelled() and f.exception() is None for f in done
            )
        await super().shutdown()
        return answered

    @property
    def connected(self) -> bool:
        return self._device is not None

    # -- operations -----------------------------------------------------------

    async def shell(self, cmd: str, timeout_s: float = 10.0) -> str:
        """Run one shell command on the phone via the add-on.

        Returns stdout, matching the base class. A non-zero exit code is NOT an
        error here for the same reason it is not over raw ADB: several of the
        commands we run (``grep`` with no match, ``rm -f`` on a missing file)
        exit non-zero as a normal outcome, and the callers judge the output.
        """
        if self._device is None or self._shut_down:
            raise CompanionTransportError("not connected")
        req = asyncio.ensure_future(self._post_shell(cmd, timeout_s))
        self._inflight.add(req)
        req.add_done_callback(self._inflight.discard)
        return await req

    async def _post_shell(self, cmd: str, timeout_s: float) -> str:
        """One POST /shell; see ``shell``."""
        from aiohttp import ClientError, ClientTimeout  # noqa: PLC0415

        session = await self._get_session()
        try:
            async with session.post(  # type: ignore[attr-defined]
                f"{self._base}/shell",
                data=cmd.encode("utf-8"),
                headers=self._headers(),
                timeout=ClientTimeout(total=timeout_s + 5),
            ) as resp:
                if resp.status == 503:
                    # The add-on lost the phone underneath us.
                    self._device = None
                    raise CompanionTransportError(
                        "the add-on reports no phone connected"
                    )
                if resp.status == 403:
                    raise CompanionTransportError(
                        "the add-on rejected the token"
                    )
                if resp.status >= 400:
                    raise CompanionTransportError(
                        f"the add-on answered HTTP {resp.status} running a command"
                    )
                payload = await resp.json(content_type=None)
        except (TimeoutError, ClientError, OSError) as err:
            raise CompanionTransportError(
                f"the ADB Bridge add-on became unreachable ({type(err).__name__})"
            ) from err

        if not isinstance(payload, dict):
            raise CompanionTransportError(
                "the add-on returned an unexpected response running a command"
            )
        return str(payload.get("stdout") or "")

    # -- pairing + status -----------------------------------------------------

    async def pair(
        self, code: str, address: str = "", timeout_s: float = 20.0
    ) -> None:
        """Hand a wireless-debugging pairing code to the add-on (POST /pair).

        #968 companion pairing — the add-on performs the TLS/SPAKE2 pairing; HA
        only forwards the six-digit code, and the pairing ``IPv4:port`` when the
        add-on knows more than one endpoint. The add-on 202-accepts and pairs in
        the background (the caller watches the status sensor), so this returns on
        accept and otherwise raises ``CompanionTransportError`` with a FIXED
        reason — never the add-on's own text, which can carry an IP or serial.

        ``code`` and ``address`` are forwarded only; they are never logged,
        stored, or echoed in an error.
        """
        from aiohttp import ClientError, ClientTimeout  # noqa: PLC0415

        self._refuse_if_shut_down()
        body: dict[str, str] = {"code": code}
        if address:
            body["address"] = address
        session = await self._get_session()
        status = 0
        try:
            async with session.post(  # type: ignore[attr-defined]
                f"{self._base}/pair",
                json=body,
                headers=self._headers(),
                timeout=ClientTimeout(total=timeout_s),
            ) as resp:
                status = resp.status
        except (TimeoutError, ClientError, OSError) as err:
            raise CompanionTransportError(
                f"could not reach the ADB Bridge add-on at {self._base} "
                f"({type(err).__name__}); check it is started"
            ) from err
        if status in (200, 202):
            return
        raise CompanionTransportError(
            _PAIR_REASONS.get(
                status, f"the add-on answered HTTP {status} to the pairing request"
            )
        )

    async def health(self, timeout_s: float = 10.0) -> dict[str, Any]:
        """Return the add-on's /health phases for the status sensor.

        ``{connected: bool, token_required: bool|None, <phase>: <value|"unknown">}``.
        Each phase enum is sanitised to its known set — an unknown value from a
        newer add-on becomes ``"unknown"`` so the sensor can never crash on it,
        and a missing ``token_required`` (older add-on) becomes ``None``.

        Unlike ``connect``, a ``connected: false`` / ``waiting`` phase is a normal
        state the sensor shows, not an error — this raises
        ``CompanionTransportError`` only on a real failure (unreachable, bad
        token, HTTP error). It carries no add-on text, IP, serial or token out.
        """
        from aiohttp import ClientError, ClientTimeout  # noqa: PLC0415

        self._refuse_if_shut_down()
        session = await self._get_session()
        try:
            async with session.get(  # type: ignore[attr-defined]
                f"{self._base}/health",
                headers=self._headers(),
                timeout=ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status == 403:
                    raise CompanionTransportError(
                        "the add-on rejected the token; check that the token "
                        "here matches api_token in the add-on configuration"
                    )
                if resp.status >= 400:
                    raise CompanionTransportError(
                        f"the add-on answered HTTP {resp.status} on /health"
                    )
                payload = await resp.json(content_type=None)
        except (TimeoutError, ClientError, OSError) as err:
            raise CompanionTransportError(
                f"could not reach the ADB Bridge add-on at {self._base} "
                f"({type(err).__name__})"
            ) from err
        if not isinstance(payload, dict):
            raise CompanionTransportError(
                "the add-on returned an unexpected /health response"
            )
        out: dict[str, Any] = {"connected": bool(payload.get("connected"))}
        tok = payload.get("token_required")
        out["token_required"] = tok if isinstance(tok, bool) else None
        for key, allowed in _HEALTH_PHASES.items():
            val = payload.get(key)
            out[key] = val if isinstance(val, str) and val in allowed else "unknown"
        return out


async def probe_addon(
    host: str, port: int, token: str, *, session: object | None = None
) -> tuple[bool, str]:
    """Check an add-on address for the config flow. Returns (ok, reason).

    Never raises: the config flow turns the reason into a form error.
    """
    transport = AddOnAdbTransport(host, port, token=token, session=session)
    try:
        await transport.connect(timeout_s=10.0)
    except CompanionTransportError as err:
        return False, str(err)
    except Exception as err:  # noqa: BLE001 - a probe must never crash setup
        # class-only — a transport error's str() can carry the add-on host:port and,
        # depending on the transport, the auth token; keep it out of the DEBUG log
        # AND out of the reason string the config flow renders back to the user.
        _LOGGER.debug("Companion add-on probe failed (%s)", type(err).__name__)
        return False, type(err).__name__
    finally:
        with_close = transport.close()
        try:
            await asyncio.wait_for(with_close, timeout=5)
        except Exception:  # noqa: BLE001
            pass
    return True, ""
