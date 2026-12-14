"""Small Modbus TCP client for Wavin Calefa."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
import socket
import struct
import time


class WavinCalefaError(Exception):
    """Base error for Wavin Calefa communication."""


class WavinCalefaConnectionError(WavinCalefaError):
    """Raised when the device cannot be reached."""


class WavinCalefaModbusError(WavinCalefaError):
    """Raised when the device returns a Modbus error."""


@dataclass(frozen=True)
class WavinCalefaClient:
    """Minimal synchronous Modbus TCP reader."""

    host: str
    port: int
    unit_id: int
    timeout: float = 3.0

    def _request(self, function_code: int, address: int, quantity: int = 1) -> bytes:
        transaction_id = (address + function_code * 10000) & 0xFFFF
        pdu = struct.pack(">BHH", function_code, address, quantity)
        mbap = struct.pack(">HHHB", transaction_id, 0, len(pdu) + 1, self.unit_id)
        request = mbap + pdu

        try:
            with socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            ) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(request)
                header = sock.recv(7)
                if len(header) != 7:
                    raise WavinCalefaConnectionError("Short Modbus TCP header")
                _, _, length, _ = struct.unpack(">HHHB", header)
                body = b""
                while len(body) < length - 1:
                    chunk = sock.recv(length - 1 - len(body))
                    if not chunk:
                        break
                    body += chunk
        except OSError as err:
            raise WavinCalefaConnectionError(str(err)) from err

        if not body:
            raise WavinCalefaConnectionError("Empty Modbus response")

        response_code = body[0]
        if response_code & 0x80:
            exception_code = body[1] if len(body) > 1 else 0
            raise WavinCalefaModbusError(
                f"Modbus exception {exception_code} at address {address}"
            )
        if response_code != function_code:
            raise WavinCalefaModbusError(
                f"Unexpected function code {response_code}, expected {function_code}"
            )
        return body

    def read_register(self, address: int, *, input_type: str = "input") -> int:
        """Read a single 16-bit register."""
        function_code = 4 if input_type == "input" else 3
        body = self._request(function_code, address, 1)
        byte_count = body[1]
        if byte_count < 2:
            raise WavinCalefaModbusError(f"No register data at address {address}")
        return struct.unpack(">H", body[2:4])[0]

    def write_register(self, address: int, value: int) -> None:
        """Write and verify the Modbus function 6 response."""
        if not 0 <= value <= 0xFFFF:
            raise ValueError(f"Register value outside uint16 range: {value}")

        body = self._request(6, address, value)
        if len(body) < 5:
            raise WavinCalefaModbusError(
                f"Short write response at address {address}"
            )
        response_address, response_value = struct.unpack(">HH", body[1:5])
        if response_address != address or response_value != value:
            raise WavinCalefaModbusError(
                f"Write response mismatch at address {address}"
            )

    def read_discrete_input(self, address: int) -> bool:
        """Read a single discrete input."""
        body = self._request(2, address, 1)
        if body[1] < 1:
            raise WavinCalefaModbusError(f"No bit data at address {address}")
        return bool(body[2] & 1)


def signed16(value: int) -> int:
    """Convert unsigned 16-bit integer to signed integer."""
    return value - 65536 if value >= 32768 else value


def candidate_ports(
    requested_port: int, candidates: Iterable[int]
) -> tuple[int, ...]:
    """Return ordered, deduplicated Modbus TCP candidate ports to probe."""
    ports: list[int] = []
    if requested_port:
        ports.append(requested_port)
    ports.extend(candidates)
    return tuple(dict.fromkeys(port for port in ports if 1 <= port <= 65535))


def probe_modbus_port(
    host: str, port: int, unit_id: int, timeout: float = 1.0
) -> str:
    """Probe a single TCP port and classify its response.

    Returns:
        "modbus": responded as a Modbus TCP slave (valid read or Modbus exception).
        "refused": host actively refused the connection (TCP RST).
        "other": port accepted TCP but did not speak valid Modbus TCP.
        "unreachable": timed out or otherwise could not reach host.
    """
    client = WavinCalefaClient(
        host=host,
        port=port,
        unit_id=unit_id,
        timeout=timeout,
    )
    try:
        client.read_register(10)
    except WavinCalefaConnectionError as err:
        if isinstance(err.__cause__, ConnectionRefusedError):
            return "refused"
        return "unreachable"
    except WavinCalefaModbusError as err:
        if str(err).startswith("Modbus exception "):
            return "modbus"
        return "other"
    return "modbus"


async def _scan_port_range_async(
    host: str,
    unit_id: int,
    range_start: int,
    range_end: int,
    skip_ports: set[int],
    *,
    connect_timeout: float,
    probe_timeout: float,
    concurrency: int,
    max_seconds: float,
) -> int | None:
    """Concurrently scan a port range for an open Modbus TCP endpoint."""
    ports_iter = iter(
        port for port in range(range_start, range_end + 1) if port not in skip_ports
    )
    deadline = time.monotonic() + max_seconds
    found_port: int | None = None
    consecutive_timeouts = 0
    max_consecutive_timeouts = max(concurrency * 2, 32)

    async def _worker() -> None:
        nonlocal found_port, consecutive_timeouts
        while found_port is None and time.monotonic() < deadline:
            if consecutive_timeouts >= max_consecutive_timeouts:
                return
            try:
                port = next(ports_iter)
            except StopIteration:
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            timeout = min(connect_timeout, remaining)
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port),
                    timeout=timeout,
                )
            except ConnectionRefusedError:
                consecutive_timeouts = 0
                continue
            except (TimeoutError, OSError):
                consecutive_timeouts += 1
                continue

            consecutive_timeouts = 0
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

            if found_port is not None:
                return

            result = await asyncio.to_thread(
                probe_modbus_port,
                host,
                port,
                unit_id,
                probe_timeout,
            )
            if result == "modbus" and found_port is None:
                found_port = port
                return

    worker_count = max(1, concurrency)
    await asyncio.gather(*(_worker() for _ in range(worker_count)))
    return found_port


def find_modbus_port(
    host: str,
    requested_port: int,
    unit_id: int,
    *,
    candidates: Iterable[int],
    probe_timeout: float = 1.0,
    range_start: int | None = None,
    range_end: int | None = None,
    range_timeout: float = 0.25,
    range_concurrency: int = 64,
    range_max_seconds: float = 8.0,
) -> int | None:
    """Find the first reachable Modbus TCP port on a host.

    Tries the requested port and known candidate ports first. If none speak
    Modbus TCP but the host actively refused connections (proving it is online
    on the LAN with fast TCP RST), falls back to scanning the dynamic Calefa
    port range.
    """
    tried: list[int] = []
    saw_refused = False

    for port in candidate_ports(requested_port, candidates):
        tried.append(port)
        result = probe_modbus_port(host, port, unit_id, timeout=probe_timeout)
        if result == "modbus":
            return port
        if result == "refused":
            saw_refused = True

    if (
        not saw_refused
        or range_start is None
        or range_end is None
        or range_start > range_end
    ):
        return None

    return asyncio.run(
        _scan_port_range_async(
            host,
            unit_id,
            max(1, range_start),
            min(65535, range_end),
            set(tried),
            connect_timeout=range_timeout,
            probe_timeout=probe_timeout,
            concurrency=range_concurrency,
            max_seconds=range_max_seconds,
        )
    )
