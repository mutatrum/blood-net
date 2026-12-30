#!/usr/bin/env bash
set -euo pipefail

TAP_DEV="${1:-blood0}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${SCRIPT_DIR}/blood_net_tap"

if [[ ! -e /dev/net/tun ]]; then
    echo "error: /dev/net/tun is not available on this host." >&2
    exit 1
fi

if [[ ! -x "${BIN}" ]]; then
    echo "Building blood_net_tap..."
    HOST_CC="${BLOOD_CC:-}"
    if [[ -z "${HOST_CC}" ]]; then
        for cand in /usr/bin/clang /usr/bin/clang-20 /usr/bin/clang-19 /usr/bin/clang-18 /usr/bin/clang-17 /usr/bin/clang-16; do
            if [[ -x "${cand}" ]]; then
                HOST_CC="${cand}"
                break
            fi
        done
    fi
    (cd "${SCRIPT_DIR}/../.." && BLOOD_CC="${HOST_CC}" "${HOME}/.blood/bin/blood" build blood_net_tap.main -o "${BIN}")
fi

CREATED_TAP=0
if ! ip link show "${TAP_DEV}" >/dev/null 2>&1; then
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "TAP interface '${TAP_DEV}' does not exist and this script is running unprivileged."
        echo "Create it once (or re-run this script with sudo):"
        echo "  sudo ip tuntap add dev ${TAP_DEV} mode tap user ${USER}"
        echo "  sudo ip addr add 10.77.0.1/24 dev ${TAP_DEV}"
        echo "  sudo ip link set ${TAP_DEV} up"
        exit 0
    fi
    ip tuntap add dev "${TAP_DEV}" mode tap
    ip addr add 10.77.0.1/24 dev "${TAP_DEV}"
    ip link set "${TAP_DEV}" up
    CREATED_TAP=1
fi

cleanup() {
    if [[ -n "${TAP_PID:-}" ]]; then
        kill "${TAP_PID}" 2>/dev/null || true
        wait "${TAP_PID}" 2>/dev/null || true
    fi
    if [[ "${CREATED_TAP}" -eq 1 ]]; then
        ip link delete "${TAP_DEV}" 2>/dev/null || true
    fi
}
trap cleanup EXIT

"${BIN}" "${TAP_DEV}" &
TAP_PID=$!
sleep 0.3

echo "=== 1. Linux kernel ICMPv4 ping -> blood-net (10.77.0.2 via ${TAP_DEV}) ==="
ping -c 3 -W 1 10.77.0.2

echo "=== 2. Linux kernel ARP table entry ==="
ip neigh show dev "${TAP_DEV}"

echo "=== 3. Linux kernel UDP echo -> blood-net (10.77.0.2:7000) ==="
python3 - <<'PY'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2.0)
for msg in [b"hello-linux-tap!", b"blood-net-phase2-udp-echo", b"X" * 512]:
    s.sendto(msg, ("10.77.0.2", 7000))
    data, addr = s.recvfrom(2048)
    assert addr == ("10.77.0.2", 7000), f"unexpected peer {addr}"
    assert data == msg, f"mismatch {data!r} != {msg!r}"
    print(f"  UDP echo verified: {len(data)} bytes from {addr}")
s.close()
PY

echo "=== 4. Linux kernel TCP echo -> blood-net (10.77.0.2:7001, multi-segment) ==="
python3 - <<'PY'
import socket
s = socket.create_connection(("10.77.0.2", 7001), timeout=3.0)
s.settimeout(3.0)
payload = bytes((i * 13 + 5) % 251 for i in range(3200))
s.sendall(payload)
got = bytearray()
while len(got) < len(payload):
    chunk = s.recv(4096)
    assert chunk, f"unexpected EOF at {len(got)}/{len(payload)}"
    got.extend(chunk)
assert bytes(got) == payload
s.shutdown(socket.SHUT_WR)
eof = s.recv(64)
assert eof == b"", f"expected clean FIN EOF, got {eof!r}"
s.close()
print(f"  TCP echo verified: {len(got)} bytes across multiple MSS segments + clean FIN teardown")
PY

echo "ALL LINUX KERNEL TAP INTEROP TESTS PASSED!"
