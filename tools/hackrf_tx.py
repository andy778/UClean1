#!/usr/bin/env python3
"""Build HackRF TX files that send a command frame to an Uponor Clean 1 outer unit.

The radio is an nRF905 at 868.2 MHz. This script builds the whole on-air frame
in software, so a HackRF (or any TX SDR) can stand in for the radio chip:

    [lead-in] [preamble 10 bits] [EA EA EA EA] [payload 32 B] [CRC-16 2 B]

- GFSK, +/-50 kHz deviation, 100 kchip/s (50 kbps data, Manchester-coded).
- Manchester: bit 1 = chips (low, high) in frequency, bit 0 = (high, low).
- Preamble bits 1111110101 and a ~300 us low-frequency lead-in, both read off
  a live capture of the outer unit (board B, 2026-12-07).
- Payload and both CRCs as in docs/rtl433-implementation-spec.md §2-§3.

The command set comes from the firmware dispatcher (FUN_d07a). Commands 3, 7,
8, 12 and 15 are confirmed on air (board B, 2026-12-08, spec §6); the rest are
static analysis. The unit needed -x 30 to be reached from indoors; -x 10 was
too weak. Only read commands are built by name. Anything else
needs --body plus --unsafe, because the radio has no authentication and write
commands can stop the plant, drive outputs, zero counters or re-pair the unit.

Usage:
    tools/hackrf_tx.py status                      # writes status.cs8, prints the hackrf_transfer line
    tools/hackrf_tx.py status --cu8 status.cu8     # also a 1 MS/s cu8 to check with rtl_433 -r
    tools/hackrf_tx.py --list
"""

import argparse
import sys

import numpy as np

ADDRESS = bytes.fromhex("EAEAEAEA")
PREAMBLE_BITS = [1, 1, 1, 1, 1, 1, 0, 1, 0, 1]
CHIP_RATE = 100_000
DEVIATION = 50_000
CARRIER = 868_200_000
LEAD_IN_CHIPS = 30  # ~300 us of low tone before the preamble, as on air

UNIT_ID = "c0234b"  # outer unit, board B
SENDER_ID = "5a5a01"  # made-up ID: not the panel's (800d6e), not FFFFFF

# name: (body, expected reply, description). Read-only commands only.
COMMANDS = {
    "identify": ([0x01], "0x41", "cmd 1, broadcast to FFFFFF: unit shows its ID on the display"),
    "status": ([0x03], "0x42 [service, cycle, phase, phase timer u32]", "cmd 3"),
    "inputs": ([0x07], "0x43 [J4 inputs]", "cmd 7"),
    "outputs": ([0x08], "0x44 [outputs]", "cmd 8"),
    "alarms": ([0x0A], "alarm frames", "cmd 10: re-send alarm states"),
    "batches": ([0x0C], "0x45 [batch counter u16, E021 batches u16]", "cmd 12"),
    "sludge": ([0x0F], "0x46 [sludge counter u16, limit u16]", "cmd 15"),
    "dosing": ([0x13], "0x4A [dosing repetitions]", "cmd 19"),
    "pinmix": ([0x14], "0x4B [pump-in mixing enable]", "cmd 20"),
    "sludgelimit": ([0x17], "0x4D [sludge limit u16]", "cmd 23"),
}
# Commands taking one parameter byte: name -> (cmd, reply, description)
PARAM_COMMANDS = {
    "alarmcount": (0x12, "0x48 [code, count u16, active]", "cmd 18, param = alarm code (0x15 = E021)"),
    "phasetime": (0x18, "0x4E [id, duration u32 s]", "cmd 24, param = phase id"),
    "param": (0x1D, "0x4F [index, value u16]", "cmd 29, param = parameter index 1-7"),
}
READ_CMDS = {b[0] for b, _, _ in COMMANDS.values()} | {c for c, _, _ in PARAM_COMMANDS.values()}


def crc16(data, crc=0xFFFF):
    """CRC-16/CCITT-FALSE."""
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def build_payload(dst, src, body, ctrl=0x4F):
    n = len(body)
    msg = bytes([12 + n, 0xCC, 0x6E, ctrl]) + bytes.fromhex(dst) + bytes.fromhex(src) + bytes([n]) + bytes(body)
    msg += crc16(msg[2:]).to_bytes(2, "big")
    if len(msg) > 32:
        raise ValueError("body too long for a 32-byte payload")
    return msg + bytes(32 - len(msg))


def build_frame(payload):
    frame = ADDRESS + payload
    return frame + crc16(frame).to_bytes(2, "big")


def frame_chips(frame):
    bits = PREAMBLE_BITS + [(b >> (7 - i)) & 1 for b in frame for i in range(8)]
    chips = [0] * LEAD_IN_CHIPS
    for bit in bits:
        chips += [0, 1] if bit else [1, 0]
    return chips


def modulate(chips, fs, offset, amplitude, gaussian_bt=0.5):
    sps = fs / CHIP_RATE
    if abs(sps - round(sps)) > 1e-9:
        raise ValueError("sample rate must be a multiple of 100 kHz")
    sps = int(round(sps))
    nrz = np.repeat(np.array(chips, dtype=np.float64) * 2 - 1, sps)
    # Gaussian pulse shaping (GFSK), BT 0.5 over one chip
    sigma = np.sqrt(np.log(2)) / (2 * np.pi * gaussian_bt) * sps
    t = np.arange(-3 * sps, 3 * sps + 1)
    g = np.exp(-0.5 * (t / sigma) ** 2)
    freq = np.convolve(nrz, g / g.sum(), "same") * DEVIATION + offset
    phase = 2 * np.pi * np.cumsum(freq) / fs
    iq = amplitude * np.exp(1j * phase)
    # short ramps so the burst does not splatter
    ramp = min(len(iq) // 10, 2 * sps)
    win = np.ones(len(iq))
    win[:ramp] = np.linspace(0, 1, ramp)
    win[-ramp:] = np.linspace(1, 0, ramp)
    return iq * win


def write_iq(path, iq, fs, unsigned, silence_s=0.02):
    pad = np.zeros(int(fs * silence_s), dtype=complex)
    iq = np.concatenate([pad, iq, pad])
    out = np.empty(2 * len(iq), dtype=np.float64)
    out[0::2], out[1::2] = iq.real, iq.imag
    if unsigned:
        np.clip(np.round(out + 127.5), 0, 255).astype(np.uint8).tofile(path)
    else:
        np.clip(np.round(out), -127, 127).astype(np.int8).tofile(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", help="command name (see --list)")
    ap.add_argument("param", nargs="?", help="parameter byte for alarmcount/phasetime/param (hex or decimal)")
    ap.add_argument("--list", action="store_true", help="list the commands")
    ap.add_argument("--dst", default=UNIT_ID, help=f"recipient node ID (default {UNIT_ID})")
    ap.add_argument("--src", default=SENDER_ID, help=f"sender node ID (default {SENDER_ID})")
    ap.add_argument("--body", help="raw body as hex, instead of a command name")
    ap.add_argument("--ack", action="store_true", help="build an ACK (ctrl 0x8F, empty body) instead")
    ap.add_argument("--unsafe", action="store_true", help="allow a --body that is not a read command")
    ap.add_argument("-o", "--out", help="output .cs8 (default <command>.cs8)")
    ap.add_argument("--fs", type=int, default=2_000_000, help="HackRF sample rate (default 2000000)")
    ap.add_argument("--offset", type=int, default=250_000,
                    help="put the signal this far above the HackRF centre, away from its LO leak (default 250000)")
    ap.add_argument("--cu8", help="also write a 1 MS/s cu8 centred at 868.05 MHz, for rtl_433 -r")
    args = ap.parse_args()

    if args.list:
        for name, (body, reply, desc) in COMMANDS.items():
            print(f"  {name:12} body {bytes(body).hex():6} -> {reply}   ({desc})")
        for name, (cmd, reply, desc) in PARAM_COMMANDS.items():
            print(f"  {name:12} body {cmd:02x}xx   -> {reply}   ({desc})")
        return 0

    dst = args.dst.lower()
    if args.ack:
        name, body, ctrl = "ack", [], 0x8F
    elif args.body:
        name, body, ctrl = "raw", list(bytes.fromhex(args.body)), 0x4F
        if not body or body[0] not in READ_CMDS:
            if not args.unsafe:
                sys.exit("refusing: that body is not a read command; add --unsafe if you really mean it")
    elif args.command in COMMANDS:
        name, ctrl = args.command, 0x4F
        body = COMMANDS[name][0]
        if name == "identify":
            dst = "ffffff"
    elif args.command in PARAM_COMMANDS:
        if args.param is None:
            sys.exit(f"{args.command} needs a parameter byte")
        name, ctrl = args.command, 0x4F
        body = [PARAM_COMMANDS[name][0], int(args.param, 0) & 0xFF]
    else:
        ap.error("give a command name, --body or --ack (see --list)")

    payload = build_payload(dst, args.src.lower(), body, ctrl)
    frame = build_frame(payload)
    chips = frame_chips(frame)
    print(f"payload: {payload.hex()}")
    print(f"frame:   {frame.hex()}")

    out = args.out or f"{name}.cs8"
    write_iq(out, modulate(chips, args.fs, args.offset, 100), args.fs, unsigned=False)
    centre = CARRIER - args.offset
    print(f"wrote {out}; send it with:")
    print(f"  hackrf_transfer -t {out} -f {centre} -s {args.fs} -x 30")

    if args.cu8:
        # rtl_433 convention for this decoder: -f 868.05M -s 1000k, signal +150 kHz
        write_iq(args.cu8, modulate(chips, 1_000_000, CARRIER - 868_050_000, 100), 1_000_000, unsigned=True)
        print(f"wrote {args.cu8}; check it with:")
        print(f"  rtl_433 -R 402 -s 1000k -f 868.05M -r {args.cu8}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
