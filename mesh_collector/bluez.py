"""Release a BLE link that BlueZ is still holding for a process that is gone.

**On Linux a BLE connection belongs to bluetoothd, not to the process that asked
for it.** When a collector leaves without closing its interface — the re-exec
after a device swap, a crash, a SIGKILL from a `systemctl stop` that ran out of
patience — bluetoothd keeps the link up. A node with a client attached stops
advertising, and `BLEInterface` opens with a scan, so every collector after that
scans for a node that cannot be seen and exits with `No Meshtastic device
answered`. systemd restarts it into the same wall, forever. Measured on the pi on
2026-12-01: the swap to a new node failed five starts in a row until a hand-typed
`bluetoothctl disconnect`. macOS tears a process's links down when it exits, which
is why none of the Mac's BLE testing ever met this.

So before every BLE open, this asks BlueZ whether it is still connected to the
configured node and, if it is, disconnects it. Any such link is by definition not
ours: the open that follows is about to make the only one this process will use.

**Best-effort by design.** Every failure here is logged and swallowed. The worst
this can do by failing is leave things as they were without it, which is the
library's own "not found" a few seconds later — never a new way for a connect to
fail.

`dbus_fast` is what bleak itself talks to BlueZ with, so on Linux it is already
installed wherever `meshtastic` is; there is no new dependency. The import is lazy
and the module is Linux-only, so a serial install and the Mac pay nothing.
"""

from __future__ import annotations

import asyncio
import logging
import sys


BLUEZ = "org.bluez"
DEVICE_INTERFACE = "org.bluez.Device1"

# Long enough for bluetoothd to answer two calls on a busy Pi, short enough that a
# wedged D-Bus costs a startup seconds rather than a hang. Disconnect is the slow
# one: BlueZ answers it after the link-layer teardown, typically well under a second.
TIMEOUT_SECONDS = 10




def release_stale_link(identifier: str) -> str | None:
  """Disconnect the BlueZ device matching `identifier` if it is connected.

  `identifier` is BLE_ADDRESS as configured: a MAC address or an advertised name,
  matched the same way `BLEInterface.find_device` matches it. Returns the address
  that was disconnected, or None if there was nothing to release or the attempt
  failed (which is logged).
  """
  if not sys.platform.startswith("linux"):
    return None

  try:
    return asyncio.run(asyncio.wait_for(_release(identifier), TIMEOUT_SECONDS))
  except Exception as error:
    logging.warning(
      "Could not ask BlueZ whether %s is still connected (%s); connecting anyway",
      identifier,
      error,
    )
    return None




async def _release(identifier: str) -> str | None:
  from dbus_fast import BusType, Message, MessageType
  from dbus_fast.aio import MessageBus

  wanted = identifier.strip().lower()
  bus = await MessageBus(bus_type=BusType.SYSTEM).connect()

  try:
    reply = await bus.call(
      Message(
        destination=BLUEZ,
        path="/",
        interface="org.freedesktop.DBus.ObjectManager",
        member="GetManagedObjects",
      )
    )
    if reply.message_type == MessageType.ERROR:
      raise RuntimeError(f"{reply.error_name}: {reply.body}")

    for path, interfaces in reply.body[0].items():
      device = interfaces.get(DEVICE_INTERFACE)
      if not device or not _value(device, "Connected"):
        continue

      address = _value(device, "Address") or ""
      names = {address, _value(device, "Name") or "", _value(device, "Alias") or ""}
      if wanted not in {name.lower() for name in names if name}:
        continue

      reply = await bus.call(
        Message(destination=BLUEZ, path=path, interface=DEVICE_INTERFACE, member="Disconnect")
      )
      if reply.message_type == MessageType.ERROR:
        raise RuntimeError(f"{reply.error_name}: {reply.body}")

      return address

    return None
  finally:
    bus.disconnect()




def _value(properties: dict, key: str):
  variant = properties.get(key)
  return variant.value if variant is not None else None
