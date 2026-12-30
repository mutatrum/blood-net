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


def build_tcp(
    src_ip: bytes,
    dst_ip: bytes,
    src_port: int,
    dst_port: int,
    seq: int,
    ack: int,
    flags: int,
    window: int = 4096,
    options: bytes = b"",
    payload: bytes = b"",
) -> bytes:
    hdr_len = 20 + len(options)
    data_off = (hdr_len // 4) << 4
    tcp_no_csum = struct.pack("!HHIIBBHHH", src_port, dst_port, seq & 0xFFFFFFFF, ack & 0xFFFFFFFF, data_off, flags, window, 0, 0) + options + payload
    pseudo = struct.pack("!4s4sBBH", src_ip, dst_ip, 0, 6, len(tcp_no_csum))
    csum = internet_checksum(pseudo + tcp_no_csum)
    return struct.pack("!HHIIBBHHH", src_port, dst_port, seq & 0xFFFFFFFF, ack & 0xFFFFFFFF, data_off, flags, window, csum, 0) + options + payload


def parse_tcp_ipv4(pkt: bytes):
    ver_ihl, _, total_len, _, _, _, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", pkt[:20])
    ihl = (ver_ihl & 0x0F) * 4
    assert internet_checksum(pkt[:ihl]) == 0, "Bad IPv4 checksum"
    assert src == ESP_IP and dst == HOST_IP and proto == 6
    seg = pkt[ihl:total_len]
    pseudo = struct.pack("!4s4sBBH", src, dst, 0, 6, len(seg))
    assert internet_checksum(pseudo + seg) == 0, "Bad TCP checksum"
    sport, dport, seq, ack, data_off, flags, win, _, _ = struct.unpack("!HHIIBBHHH", seg[:20])
    hdr_len = (data_off >> 4) * 4
    return sport, dport, seq, ack, flags, win, seg[hdr_len:]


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


def write_all(fd: int, data: bytes, timeout_s: float = 2.0) -> None:
    view = memoryview(data)
    sent = 0
    deadline = time.monotonic() + timeout_s
    while sent < len(data):
        rem = max(0.01, deadline - time.monotonic())
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out writing SLIP bytes ({sent}/{len(data)})")
        _, w, _ = select.select([], [fd], [], rem)
        if not w:
            continue
        try:
            n = os.write(fd, view[sent:])
            if n > 0:
                sent += n
        except BlockingIOError:
            continue


class SlipReader:
    """Stateful RFC 1055 SLIP reader that preserves leftover bytes across back-to-back frames."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._pending = bytearray()
        self._buf = bytearray()
        self._escaped = False

    def clear(self) -> None:
        self._pending.clear()
        self._buf.clear()
        self._escaped = False

    def _feed_pending(self) -> bytes | None:
        i = 0
        n = len(self._pending)
        while i < n:
            b = self._pending[i]
            i += 1
            if b == SLIP_END:
                if len(self._buf) >= 20 and (self._buf[0] >> 4) == 4 and (self._buf[0] & 0x0F) >= 5:
                    ihl = (self._buf[0] & 0x0F) * 4
                    if len(self._buf) >= ihl and internet_checksum(bytes(self._buf[:ihl])) == 0:
                        frame = bytes(self._buf)
                        self._buf.clear()
                        self._escaped = False
                        del self._pending[:i]
                        return frame
                self._buf.clear()
                self._escaped = False
            elif self._escaped:
                self._escaped = False
                if b == SLIP_ESC_END:
                    self._buf.append(SLIP_END)
                elif b == SLIP_ESC_ESC:
                    self._buf.append(SLIP_ESC)
                else:
                    self._buf.clear()
            elif b == SLIP_ESC:
                self._escaped = True
            else:
                self._buf.append(b)
        self._pending.clear()
        return None

    def read_frame(self, timeout_s: float = 2.0) -> bytes:
        frame = self._feed_pending()
        if frame is not None:
            return frame
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rem = max(0.01, deadline - time.monotonic())
            r, _, _ = select.select([self.fd], [], [], rem)
            if not r:
                continue
            try:
                chunk = os.read(self.fd, 512)
            except BlockingIOError:
                continue
            if not chunk:
                continue
            self._pending.extend(chunk)
            frame = self._feed_pending()
            if frame is not None:
                return frame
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
        write_all(fd, bytes([SLIP_END]))
        time.sleep(0.05)
        while select.select([fd], [], [], 0.05)[0]:
            try:
                if not os.read(fd, 1024):
                    break
            except BlockingIOError:
                break
        reader = SlipReader(fd)

        # 1. ICMPv4 Echo Request (ping) x 3
        print("\n=== ICMPv4 Ping 10.0.0.2 (ESP32-S3 via SLIP) ===")
        for seq in range(1, 4):
            payload = f"blood-ping-{seq}".encode()
            pkt = build_ipv4(1, HOST_IP, ESP_IP, build_icmp_echo(0xBEEF, seq, payload), ident=seq)
            t0 = time.monotonic()
            write_all(fd, slip_encode(pkt))
            reply = reader.read_frame(timeout_s=2.0)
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
            write_all(fd, slip_encode(pkt))
            reply = reader.read_frame(timeout_s=2.0)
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
        write_all(fd, slip_encode(build_ipv4(17, HOST_IP, ESP_IP, udp_trig, ident=200)))

        # Expect ESP32-S3 to emit a real RFC 1035 DNS query to 10.0.0.1:53
        dns_req_pkt = reader.read_frame(timeout_s=2.0)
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
        write_all(fd, slip_encode(build_ipv4(17, HOST_IP, ESP_IP, dns_rep_udp, ident=201)))

        # Expect ESP32-S3 to parse the compressed DNS reply and return `OK:<4-byte-ip>` on UDP
        final_pkt = reader.read_frame(timeout_s=2.0)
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

        # 4. Live TCP 3-way handshake + multi-segment echo + 4-way FIN teardown on port 7001
        print("\n=== Live TCP Echo 10.0.0.2:7001 (ESP32-S3 via SLIP) ===")
        cport = 51000
        cseq = 0x11223344
        # Linux-style SYN options: MSS=256 + SACK Permitted + NOP + NOP
        syn_opts = struct.pack("!BBHBBBB", 2, 4, 256, 4, 2, 1, 1)
        t0 = time.monotonic()
        syn = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, 0, 0x02, options=syn_opts)
        write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, syn, ident=300)))
        sport, dport, sseq, sack, sflags, swin, _ = parse_tcp_ipv4(reader.read_frame(timeout_s=2.0))
        assert sport == 7001 and dport == cport and sflags == 0x12 and sack == cseq + 1
        cseq += 1
        s_next = sseq + 1
        # Complete 3-way handshake with ACK
        ack_hs = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, s_next, 0x10)
        write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, ack_hs, ident=301)))

        # Send 400-byte payload (> negotiated MSS=256) and receive multi-segment echo!
        tcp_msg = b"ESP32-S3-TCP-STREAM:" + bytes((i * 11 + 3) % 251 for i in range(380))
        for off in range(0, len(tcp_msg), 200):
            chunk = tcp_msg[off:off + 200]
            seg = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, s_next, 0x18, payload=chunk)
            cseq += len(chunk)
            write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, seg, ident=302 + off)))

        echoed = bytearray()
        segs_rx = 0
        deadline = time.monotonic() + 3.0
        while len(echoed) < len(tcp_msg) and time.monotonic() < deadline:
            sp, dp, rq, ra, rf, _, rdata = parse_tcp_ipv4(reader.read_frame(timeout_s=2.0))
            assert sp == 7001 and dp == cport
            if rdata:
                assert rq == s_next, f"expected seq {s_next}, got {rq}"
                echoed.extend(rdata)
                s_next += len(rdata)
                segs_rx += 1
                ack_d = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, s_next, 0x10)
                write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, ack_d, ident=350 + segs_rx)))
        assert bytes(echoed) == tcp_msg, f"TCP echo mismatch ({len(echoed)}/{len(tcp_msg)})"

        # Graceful FIN teardown
        fin_seg = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, s_next, 0x11)
        cseq += 1
        write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, fin_seg, ident=400)))
        got_fin = False
        while not got_fin:
            sp, dp, rq, ra, rf, _, _ = parse_tcp_ipv4(reader.read_frame(timeout_s=2.0))
            assert sp == 7001 and dp == cport
            if rf & 0x01:
                s_next = rq + 1
                got_fin = True
                fin_ack = build_tcp(HOST_IP, ESP_IP, cport, 7001, cseq, s_next, 0x10)
                write_all(fd, slip_encode(build_ipv4(6, HOST_IP, ESP_IP, fin_ack, ident=401)))
        rtt_ms = (time.monotonic() - t0) * 1000.0
        print(f"  TCP echo verified: {len(echoed)} bytes across {segs_rx} segment(s) + clean FIN teardown ({rtt_ms:.2f} ms)")

        print("\nALL LIVE ESP32-S3 HARDWARE SLIP PING + UDP ECHO + DNS + TCP TESTS PASSED!")
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
