#!/usr/bin/env python3
"""
serial_agent.py — own a USB serial port on the machine the board is plugged
into, and hand it to the esp-serial-relay as if it were a browser tab.

Why this exists (2026-12-08): Chrome's Web Serial detaches the Waveshare room
node (ESP32-S3 native USB-Serial-JTAG) seconds after opening it — Google's own
serial-terminal demo fails identically — while macOS `screen` holds the very
same board streaming indefinitely. So the port is fine and the browser is not;
this agent takes the browser out of the critical path. pyserial is the same
path `screen` and esptool already prove works.

It speaks the relay's page protocol:
  <->  hello   {t:'hello', baud, curBaud, pageV, windowId, device:{...}}
  ->   binary  device -> gateway (raw bytes)
  <-   binary  gateway -> device (raw bytes)
  <-   {t:'sig'}     dtr/rts/break        applied to the port
  <-   {t:'reopen'}  baud                 serial rate change
  <-   {t:'diag'|'baud'|...}              ignored

Usage
  python3 serial_agent.py --port /dev/cu.usbmodem1234 --relay ws://127.0.0.1:4002/relay
  python3 serial_agent.py --port AUTO --baud 115200          # pick the only board
  python3 serial_agent.py --port AUTO --name "room node"     # pick by description

Deps: pyserial, websockets   (python3 -m pip install --user pyserial websockets)
"""
import argparse
import asyncio
import json
import sys
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial missing:  python3 -m pip install --user pyserial")

try:
    import websockets
except ImportError:
    sys.exit("websockets missing:  python3 -m pip install --user websockets")

AGENT_VERSION = "1.0"
WINDOW_ID = "agent-" + str(int(time.time()))


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class _FakePort:
    """For --port on a path the OS does not enumerate (pty testing, symlinks)."""
    def __init__(self, device, vid, pid, desc=""):
        self.device, self.vid, self.pid = device, vid, pid
        self.description, self.serial_number, self.hwid = desc or device, None, device


def pick_port(pattern, name, vid=None, pid=None):
    """AUTO: the single port matching pattern/name, else a helpful error."""
    ports = list(list_ports.comports())
    if pattern and pattern != "AUTO":
        for p in ports:
            if p.device == pattern:
                return p
        import os
        if os.path.exists(pattern):
            return _FakePort(pattern, vid, pid)
        sys.exit("port %s not present. ports: %s" % (pattern, [p.device for p in ports]))
    if not ports:
        sys.exit("no serial ports found — is the board plugged in?")
    cand = [p for p in ports if not name or name.lower() in (p.description or "").lower()]
    if len(cand) == 1:
        return cand[0]
    if not cand:
        cand = ports
    listing = "\n".join("  %-28s %s [%s]" % (p.device, p.description, p.hwid) for p in cand)
    sys.exit("ambiguous — pass --port explicitly:\n" + listing)


def apply_sig(ser, m):
    """Mirror the relay's sig frame onto the real port.

    DTR+RTS together is the ESP32-S3 USB-Serial-JTAG reset combination, so a
    frame that does not explicitly ask for a value leaves that line alone.
    """
    try:
        if m.get("dtr") is not None:
            ser.dtr = bool(m["dtr"])
        if m.get("rts") is not None:
            ser.rts = bool(m["rts"])
    except Exception as e:  # a wedged port must not kill the agent
        log("  sig: %s" % e)


async def pump_serial(ser, ws):
    loop = asyncio.get_running_loop()
    first = True
    while True:
        chunk = await loop.run_in_executor(None, ser.read, 4096)
        if chunk:
            if first:
                first = False
                head = chunk[:200].decode("utf-8", "replace")
                if "ESP-ROM" in head or "rst:0x" in head:
                    log("  !! BOOT BANNER right after open — the open reset the board:")
                    log("     " + head.splitlines()[0][:110])
                else:
                    log("  first bytes (no boot banner): " + head.splitlines()[0][:90])
            await ws.send(chunk)


async def pump_ws(ser, ws):
    loop = asyncio.get_running_loop()
    async for msg in ws:
        if isinstance(msg, (bytes, bytearray)):
            await loop.run_in_executor(None, ser.write, bytes(msg))
            continue
        try:
            m = json.loads(msg)
        except Exception:
            continue
        t = m.get("t")
        if t == "sig":
            apply_sig(ser, m)
        elif t == "reopen":
            baud = int(m.get("baud") or ser.baudrate)
            if baud != ser.baudrate:
                await loop.run_in_executor(None, setattr, ser, "baudrate", baud)
                log("  reopen -> %d" % baud)
            # the relay expects an ack for its baud bookkeeping
            await ws.send(json.dumps({"t": "baud", "baud": baud, "path": "agent", "ok": True}))
        elif t == "reload-needed":
            log("  relay is newer (%s) — the agent is unaffected" % m.get("served"))


async def run_once(args, port_info):
    relay = args.relay
    ser = serial.Serial()
    ser.port = port_info.device
    ser.baudrate = args.baud
    ser.timeout = 0.5
    ser.write_timeout = 2
    # do NOT touch dtr/rts here: pyserial applies its own defaults on open,
    # and this agent mirrors what the relay asks for afterwards.
    ser.open()
    # 2026-12-09: THE OPEN ITSELF RESETS THE BOARD. Every host that opens this
    # device (screen, Chrome, Google's serial-terminal, esptool) asserts DTR+RTS
    # on open, and on an ESP32-S3 that pair IS the USB-Serial-JTAG reset
    # combination — the board then dies and the port vanishes. De-assert both
    # the instant the fd exists; if the chip still reboots, the assertion
    # happens in the kernel before we ever return, and the fix belongs in
    # firmware (disable the usb-jtag reset path or move the console to UART).
    try:
        ser.dtr = False
        ser.rts = False
        log("  dtr/rts de-asserted immediately after open (no reset combo)")
    except Exception as e:
        log("  could not de-assert dtr/rts: %s" % e)
    log("opened %s @ %d  (%s)" % (port_info.device, args.baud, port_info.description))
    try:
        async with websockets.connect(relay, max_size=None, ping_interval=20) as ws:
            hello = {
                "t": "hello",
                "baud": args.baud,
                "curBaud": ser.baudrate,
                "pageV": "agent-" + AGENT_VERSION,
                "windowId": WINDOW_ID,
                "device": {
                    "vendorId": port_info.vid,
                    "productId": port_info.pid,
                    "serialNumber": port_info.serial_number,
                },
            }
            await ws.send(json.dumps(hello))
            log("relay linked: %s  (vid=%s pid=%s)" % (relay, port_info.vid, port_info.pid))
            tasks = [asyncio.create_task(pump_serial(ser, ws)),
                     asyncio.create_task(pump_ws(ser, ws))]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc:
                    log("connection ended: %s" % exc)
    finally:
        try:
            ser.close()
        except Exception:
            pass


async def main(args):
    port_info = pick_port(args.port, args.name, args.vid, args.pid)
    delay = 1.0
    while True:
        try:
            await run_once(args, port_info)
        except Exception as e:
            log("error: %s" % e)
        if args.once:
            return
        log("reconnecting in %.0fs…" % delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 15)
        try:  # the device may have re-enumerated to a new node
            port_info = pick_port(args.port, args.name, args.vid, args.pid)
        except SystemExit:
            pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Own a serial port and bridge it to esp-serial-relay")
    ap.add_argument("--port", default="AUTO", help="/dev/cu.usbmodemXXXX, or AUTO")
    ap.add_argument("--name", default="", help="substring of the port description when --port AUTO")
    ap.add_argument("--relay", default="ws://127.0.0.1:4002/relay", help="relay /relay WebSocket URL")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--once", action="store_true", help="do not reconnect after the link ends")
    ap.add_argument("--vid", type=lambda v: int(v, 0), default=0x303A, help="USB vid to report when --port is a raw path")
    ap.add_argument("--pid", type=lambda v: int(v, 0), default=0x1001, help="USB pid to report when --port is a raw path")
    try:
        asyncio.run(main(ap.parse_args()))
    except KeyboardInterrupt:
        pass
