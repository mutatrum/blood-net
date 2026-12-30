#!/usr/bin/env python3
"""Live host <-> ESP32-S3 RFC 1055 SLIP ping (ICMPv4) + UDP echo test over /dev/ttyACM0."""

import os
import select
import struct
import sys
import termios
import time

SLIP_END = 0xC0
SLIP_ESC = 0xDB
SLIP_ESC_END = 0xDC
SLIP_ESC_ESC = 0xDD

HOST_IP = bytes([10, 0, 0, 1])
ESP_IP = bytes([10, 0, 0, 2])


def internet_checksum(data: bytes) -> int:
    if len(data) % 2 == 1:
        data += b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def slip_encode(pkt: bytes) -> bytes:
    out = bytearray([SLIP_END])
    for b in pkt:
        if b == SLIP_END:
            out.extend([SLIP_ESC, SLIP_ESC_END])
        elif b == SLIP_ESC:
            out.extend([SLIP_ESC, SLIP_ESC_ESC])
        else:
            out.append(b)
    out.append(SLIP_END)
    return bytes(out)


def build_ipv4(proto: int, src: bytes, dst: bytes, payload: bytes, ident: int = 1) -> bytes:
    total_len = 20 + len(payload)
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total_len, ident, 0x4000, 64, proto, 0, src, dst)
    csum = internet_checksum(hdr)
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total_len, ident, 0x4000, 64, proto, csum, src, dst)
    return hdr + payload


def build_icmp_echo(ident: int, seq: int, payload: bytes) -> bytes:
    hdr = struct.pack("!BBHHH", 8, 0, 0, ident, seq) + payload
    csum = internet_checksum(hdr)
    return struct.pack("!BBHHH", 8, 0, csum, ident, seq) + payload


def build_udp(src_ip: bytes, dst_ip: bytes, src_port: int, dst_port: int, payload: bytes) -> bytes:
    length = 8 + len(payload)
    udp_no_csum = struct.pack("!HHHH", src_port, dst_port, length, 0) + payload
    pseudo = struct.pack("!4s4sBBH", src_ip, dst_ip, 0, 17, length)
    csum = internet_checksum(pseudo + udp_no_csum)
    if csum == 0:
        csum = 0xFFFF
    return struct.pack("!HHHH", src_port, dst_port, length, csum) + payload


def open_raw_serial(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    # Raw 8N1 mode
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


def read_slip_frame(fd: int, timeout_s: float = 2.0) -> bytes:
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    escaped = False
    while time.monotonic() < deadline:
        rem = max(0.01, deadline - time.monotonic())
        r, _, _ = select.select([fd], [], [], rem)
        if not r:
            continue
        chunk = os.read(fd, 512)
        if not chunk:
            continue
        for b in chunk:
            if b == SLIP_END:
                if len(buf) >= 20 and (buf[0] >> 4) == 4 and (buf[0] & 0x0F) >= 5:
                    return bytes(buf)
                buf.clear()
                escaped = False
            elif escaped:
                escaped = False
                if b == SLIP_ESC_END:
                    buf.append(SLIP_END)
                elif b == SLIP_ESC_ESC:
                    buf.append(SLIP_ESC)
                else:
                    buf.clear()
            elif b == SLIP_ESC:
                escaped = True
            else:
                buf.append(b)
    raise TimeoutError("Timed out waiting for SLIP IPv4 reply from ESP32-S3")


def drain_banner(fd: int, wait_s: float = 2.2) -> str:
    deadline = time.monotonic() + wait_s
    out = bytearray()
    while time.monotonic() < deadline:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                data = os.read(fd, 512)
                if data:
                    out.extend(data)
                    if b"BLOOD_NET_ESP32S3_SLIP_READY" in out:
                        time.sleep(0.2)
                        break
            except BlockingIOError:
                pass
    return out.decode("utf-8", errors="replace")


def main() -> int:
    port = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyACM0"
    fd = open_raw_serial(port)
    try:
        banner = drain_banner(fd, wait_s=0.3)
        if banner.strip():
            print("--- ESP32-S3 boot/selftest output ---")
            for line in banner.splitlines():
                if "BLOOD_NET" in line:
                    print(line)
        # Flush any leftover text bytes on the serial line before SLIP framing
        os.write(fd, bytes([SLIP_END]))
        time.sleep(0.05)
        while select.select([fd], [], [], 0.05)[0]:
            os.read(fd, 1024)

        # 1. ICMPv4 Echo Request (ping) x 3
        print("\n=== ICMPv4 Ping 10.0.0.2 (ESP32-S3 via SLIP) ===")
        for seq in range(1, 4):
            payload = f"blood-ping-{seq}".encode()
            pkt = build_ipv4(1, HOST_IP, ESP_IP, build_icmp_echo(0xBEEF, seq, payload), ident=seq)
            t0 = time.monotonic()
            os.write(fd, slip_encode(pkt))
            reply = read_slip_frame(fd, timeout_s=2.0)
            rtt_ms = (time.monotonic() - t0) * 1000.0

            ver_ihl, _, total_len, _, _, ttl, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", reply[:20])
            ihl = (ver_ihl & 0x0F) * 4
            assert internet_checksum(reply[:ihl]) == 0, "Bad IPv4 header checksum"
            assert src == ESP_IP and dst == HOST_IP and proto == 1
            icmp = reply[ihl:total_len]
            assert internet_checksum(icmp) == 0, "Bad ICMPv4 checksum"
            icmp_type, icmp_code, _, r_ident, r_seq = struct.unpack("!BBHHH", icmp[:8])
            r_payload = icmp[8:]
            assert icmp_type == 0 and icmp_code == 0 and r_ident == 0xBEEF and r_seq == seq
            assert r_payload == payload
            print(f"  reply from 10.0.0.2: icmp_seq={r_seq} ttl={ttl} bytes={len(r_payload)} rtt={rtt_ms:.2f} ms")

        # 2. UDP Echo (port 7000) including SLIP special bytes (0xC0, 0xDB)
        print("\n=== UDP Echo 10.0.0.2:7000 (ESP32-S3 via SLIP) ===")
        messages = [
            b"Hello ESP32-S3 from pure Blood blood-net!",
            bytes([0xC0, 0xDB, 0xDC, 0xDD]) + b"slip-escape-stress-test" + bytes([0xC0, 0xDB]),
            b"A" * 512,
        ]
        for idx, msg in enumerate(messages, start=1):
            udp = build_udp(HOST_IP, ESP_IP, 40000 + idx, 7000, msg)
            pkt = build_ipv4(17, HOST_IP, ESP_IP, udp, ident=100 + idx)
            t0 = time.monotonic()
            os.write(fd, slip_encode(pkt))
            reply = read_slip_frame(fd, timeout_s=2.0)
            rtt_ms = (time.monotonic() - t0) * 1000.0

            ver_ihl, _, total_len, _, _, _, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", reply[:20])
            ihl = (ver_ihl & 0x0F) * 4
            assert internet_checksum(reply[:ihl]) == 0
            assert src == ESP_IP and dst == HOST_IP and proto == 17
            udp_seg = reply[ihl:total_len]
            src_p, dst_p, u_len, u_csum = struct.unpack("!HHHH", udp_seg[:8])
            pseudo = struct.pack("!4s4sBBH", src, dst, 0, 17, u_len)
            assert internet_checksum(pseudo + udp_seg[:u_len]) == 0, "Bad UDP checksum"
            r_payload = udp_seg[8:u_len]
            assert src_p == 7000 and dst_p == 40000 + idx and r_payload == msg
            print(f"  udp echo #{idx}: {len(r_payload)} bytes verified (csum=0x{u_csum:04x}) rtt={rtt_ms:.2f} ms")

        # 3. Live RFC 1035 DNS A-record query driven by ESP32-S3 DnsClient over SLIP
        print("\n=== Live DNS Client Query (ESP32-S3 DnsClient -> 10.0.0.1:53 -> ESP32-S3) ===")
        trigger = b"resolve:blood-lang.org"
        udp_trig = build_udp(HOST_IP, ESP_IP, 45000, 7000, trigger)
        t0 = time.monotonic()
        os.write(fd, slip_encode(build_ipv4(17, HOST_IP, ESP_IP, udp_trig, ident=200)))

        # Expect ESP32-S3 to emit a real RFC 1035 DNS query to 10.0.0.1:53
        dns_req_pkt = read_slip_frame(fd, timeout_s=2.0)
        ver_ihl, _, total_len, _, _, _, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", dns_req_pkt[:20])
        ihl = (ver_ihl & 0x0F) * 4
        assert internet_checksum(dns_req_pkt[:ihl]) == 0
        assert src == ESP_IP and dst == HOST_IP and proto == 17
        q_udp = dns_req_pkt[ihl:total_len]
        q_sport, q_dport, q_ulen, _ = struct.unpack("!HHHH", q_udp[:8])
        assert q_dport == 53, f"expected DNS port 53, got {q_dport}"
        dns_q = q_udp[8:q_ulen]
        tx_id = struct.unpack("!H", dns_q[:2])[0]
        print(f"  received DNS query from ESP32-S3 (tx_id=0x{tx_id:04x}, len={len(dns_q)} B, sport={q_sport})")

        # Reply with a compressed RFC 1035 A record: blood-lang.org -> 93.184.216.34
        resolved_ip = bytes([93, 184, 216, 34])
        dns_ans = bytearray(dns_q)
        struct.pack_into("!H", dns_ans, 2, 0x8180)  # QR=1, RD=1, RA=1, NOERROR
        struct.pack_into("!H", dns_ans, 6, 1)       # ANCOUNT=1
        dns_ans.extend(struct.pack("!HHHLH4s", 0xC00C, 1, 1, 120, 4, resolved_ip))
        dns_rep_udp = build_udp(HOST_IP, ESP_IP, 53, q_sport, bytes(dns_ans))
        os.write(fd, slip_encode(build_ipv4(17, HOST_IP, ESP_IP, dns_rep_udp, ident=201)))

        # Expect ESP32-S3 to parse the compressed DNS reply and return `OK:<4-byte-ip>` on UDP
        final_pkt = read_slip_frame(fd, timeout_s=2.0)
        rtt_ms = (time.monotonic() - t0) * 1000.0
        ver_ihl, _, total_len, _, _, _, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", final_pkt[:20])
        ihl = (ver_ihl & 0x0F) * 4
        assert internet_checksum(final_pkt[:ihl]) == 0
        f_udp = final_pkt[ihl:total_len]
        f_sport, f_dport, f_ulen, _ = struct.unpack("!HHHH", f_udp[:8])
        f_payload = f_udp[8:f_ulen]
        assert f_sport == 7000 and f_dport == 45000
        assert f_payload == b"OK:" + resolved_ip, f"unexpected DNS result payload {f_payload!r}"
        ip_str = ".".join(str(b) for b in f_payload[3:7])
        print(f"  ESP32-S3 resolved blood-lang.org -> {ip_str} (end-to-end rtt={rtt_ms:.2f} ms)")

        print("\nALL LIVE ESP32-S3 HARDWARE SLIP PING + UDP ECHO + DNS TESTS PASSED!")
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
