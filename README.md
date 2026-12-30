# blood-net

A standalone, zero-allocation, zero-FFI, transport-agnostic L2/L3/L4 TCP/IP network stack written in pure [Blood](https://github.com/anomalyco/blood), designed to replace `lwIP` on embedded targets (ESP32-S3, ESP32-C6, RP2350, Cortex-M, RISC-V) and bare-metal systems.

Modeled on `smoltcp` and `embassy-net`, the core `blood_net` package declares `caps: []` and `test_caps: []`, uses zero `unsafe`, and enforces `@budget(max_heap_allocs: 0)` on packet parsing, serialization, and `Interface.poll` hot paths.

## Highlights

- **Static DMA / buffer safety via Blood linear types:** `NetDriver` hands out `linear struct RxToken` and `linear struct TxToken`, statically preventing leaked RX descriptors (must call `rx_release`) or abandoned TX descriptors (must call `tx_consume` or `tx_cancel`).
- **Transport-agnostic `NetDriver` trait:** Supports both `Medium.Ethernet` (Ethernet II + ARP, e.g., Wi-Fi raw 802.3, wired Ethernet, Linux TAP) and `Medium.Ip` (raw IPv4 without Ethernet/ARP, e.g., RFC 1055 SLIP, TUN).
- **Zero hidden allocations:** Pre-allocated, caller-sized `PacketRing` (UDP) and `ByteRing` (TCP) buffers per socket, deterministic monotonic `now_ms`-driven `Interface.poll`, and zero dynamic allocations on the hot path.
- **Proven on real ESP32-S3-WROOM-1 hardware with zero `lwIP`:** Running live DHCPv4, ARP, RFC 1035 DNS, ICMPv4 ping, UDP echo, multi-segment TCP echo, and real-internet `HTTP/1.0 GET` (Cloudflare `200 OK`) directly over raw 802.3 Wi-Fi frames and USB-Serial-JTAG SLIP.

## Implemented Protocols

| Layer | Modules | Details |
| --- | --- | --- |
| **L2** | `src/wire/ethernet.blood`, `src/wire/slip.blood` | Ethernet II frames, RFC 1055 SLIP streaming encoder/decoder |
| **L2.5** | `src/wire/arp.blood`, `src/iface/arp_cache.blood` | RFC 826 ARP IPv4-over-Ethernet, fixed-size neighbor cache with TTL expiry and request rate-limiting |
| **L3** | `src/wire/ipv4.blood`, `src/wire/icmpv4.blood`, `src/wire/checksum.blood` | RFC 791 IPv4 parse/emit, RFC 1071 ones'-complement checksum, ICMPv4 Echo Request/Reply |
| **L4 UDP** | `src/wire/udp.blood`, `src/socket/udp.blood`, `src/socket/ring.blood` | UDP parse/emit with pseudo-header checksum, configurable fixed-capacity datagram ring buffers |
| **L4 TCP** | `src/wire/tcp.blood`, `src/socket/tcp.blood`, `src/socket/byte_ring.blood` | Full 11-state RFC 793 state machine (`Closed` through `TimeWait`), wrapping 32-bit sequence arithmetic, strict TCP option walker (MSS clamping, NOP/EOL/unknown option skip), sliding receive window, RTO with exponential backoff, duplicate ACK on OOO segments, stateless `RST`, graceful `FIN` teardown |
| **Bootstrap & Naming** | `src/wire/dhcpv4.blood`, `src/socket/dhcp.blood`, `src/wire/dns.blood`, `src/socket/dns.blood` | RFC 2131/2132 DHCPv4 client (`Discover`/`Offer`/`Request`/`Ack`, T1/T2 renewal, `0.0.0.0` port-68 RX, broadcast flag), RFC 1035 DNS A-record client (loop-bounded pointer decompression, caller-seeded `tx_id`) |
| **Interface & Drivers** | `src/iface/interface.blood`, `src/driver/` | `Interface.poll`, `NetDriver`, `LoopbackDriver`, `MockDriver`, `SlipLoopbackDriver`, `SocketSet` |

## Repository Layout

```text
blood-net/
├── package.blood                 # Core blood_net package (caps: [], test_caps: [], zero FFI)
├── workspace.blood               # Workspace listing core package + examples
├── src/
│   ├── wire/                     # Pure slice-based wire codecs + *_tests.blood
│   ├── driver/                   # NetDriver trait, linear tokens, loopback/mock/SLIP drivers
│   ├── socket/                   # PacketRing, ByteRing, UdpSocket, TcpSocket, DhcpClient, DnsClient, SocketSet
│   └── iface/                    # ArpCache, Interface.poll
└── examples/
    ├── linux-tap/                # Linux TAP interop harness (ping, UDP, TCP, DHCP/DNS against Linux kernel)
    ├── esp32s3-slip/             # ESP32-S3 USB-Serial-JTAG SLIP (Medium.Ip) firmware + host test script
    └── esp32s3-wifi/             # ESP32-S3 raw-L2 Wi-Fi (Medium.Ethernet, bypassing lwIP) + interactive console
```

## Quick Start (Host)

Requires the Blood toolchain (`blood >= 0.0.25`). All 52 core and formal-verification tests run deterministically on both the VM and native backends with zero OS or network capabilities:

```bash
blood check
blood lint
blood test
blood test --engine native
```

*(If ESP-IDF's cross-only `esp-clang` is ahead of your host Clang on `PATH`, pass `BLOOD_CC=/usr/bin/clang-18` for native host builds.)*

## Examples & Live Interop

### 1. Linux TAP (`examples/linux-tap/`)

Runs `blood_net` directly against the Linux kernel network stack over a `tap0` interface (`ping`, UDP `:7000` echo, TCP `:7001` echo, optional `dnsmasq` DHCP/DNS):

```bash
BLOOD_CC=/usr/bin/clang-18 blood build blood_net_tap.main -o examples/linux-tap/blood_net_tap
examples/linux-tap/test_tap_interop.sh
```

### 2. ESP32-S3 Raw-L2 Wi-Fi, Bypassing `lwIP` (`examples/esp32s3-wifi/`)

Connects `WifiDriver` (`Medium.Ethernet`) directly to ESP-IDF's `esp_wifi_internal_reg_rxcb` / `esp_wifi_internal_tx` without initializing `esp_netif` or `lwIP`. Includes an interactive USB-Serial-JTAG console (`help`, `status`, `wifi <ssid> [password]`, `dhcp`, `dns <domain>`, `http <host> [port] [path]`) so no Wi-Fi credentials ever need to be committed.

```bash
# 1. Cross-compile the Blood staticlib (using -mtext-section-literals wrapper for Xtensa l32r reach)
BLOOD_CC=$PWD/examples/esp32s3-slip/esp-clang-xtensa.sh \
BLOOD_STD_STORE=/path/to/esp32s3/std-store \
  blood-esp32s3 build blood_net_wifi --release --target esp32s3 \
  --emit staticlib \
  --emit-header examples/esp32s3-wifi/blood_net_wifi.h \
  -o examples/esp32s3-wifi/libblood_net_wifi.a

# 2. Build, flash, and open serial console (exit monitor with Ctrl+])
CMAKE_BUILD_PARALLEL_LEVEL=4 idf.py -C examples/esp32s3-wifi/idf_app -p /dev/ttyACM0 flash monitor
```

### 3. ESP32-S3 USB-Serial-JTAG SLIP (`examples/esp32s3-slip/`)

Runs `blood_net` over `Medium.Ip` (RFC 1055 SLIP on USB-Serial-JTAG) with an on-chip self-test (`mask=0x7f`) plus live ICMP ping, UDP `:7000` echo, DNS query, and TCP `:7001` echo verified by `examples/esp32s3-slip/host_slip_test.py`.

## Measured ESP32-S3-WROOM-1 Results (ESP-IDF v6.0.3)

| Target Example | Linked Blood Staticlib | IRAM Used | Full Image Size | Verified Live on Hardware |
| --- | --- | --- | --- | --- |
| `esp32s3-slip` (`Medium.Ip`) | `107.9 KiB` (`103.5 KiB` text, `5.7 KiB` rodata/tdata, `1.1 KiB` bss) | `0 B` | `284 KiB` (`73%` free on 1 MiB) | On-chip selftest (`15.1 ms`), ICMP ping (`0.8 ms`), UDP echo (`1.6 ms`), DNS (`4.1 ms`), multi-segment TCP echo (`10.2 ms`) |
| `esp32s3-wifi` (`Medium.Ethernet`, zero `lwIP`) | `133.6 KiB` (`126.5 KiB` text, `6.0 KiB` rodata/tdata, `1.1 KiB` bss) | `0 B` | `778 KiB` (`24%` free on 1 MiB, includes Wi-Fi PHY/MAC/WPA) | WPA2-PSK associate, pure-Blood DHCPv4 lease (`~50 ms`), ARP, DNS, real-internet `HTTP/1.1 200 OK` (`888 B`), ICMP ping (`4.8 ms`), UDP echo (`12.0 ms`), 3x `2000 B` TCP echo (`tx_drop=0`) |

## Roadmap

- **Phases 1 to 4 + Formal Verification (Complete):** Core `NetDriver` + linear tokens, Ethernet II, SLIP, ARP, IPv4, ICMPv4, UDP, DHCPv4, DNS, 11-state RFC 793 TCP, exhaustive BFS + SUT conformance verification (TCP 11-state & DHCPv4 5-state + backward liveness), `ByteRing`/`PacketRing` differential oracles, zero-alloc wire-codec fuzzing, Linux TAP harness, and ESP32-S3 SLIP & raw-L2 Wi-Fi hardware verification.
- **Phase 5 (Planned):** IPv6 (RFC 8200, ICMPv6 / NDP / SLAAC, link-local `fe80::` over Wi-Fi) + 6LoWPAN (RFC 6282 `LOWPAN_IPHC`/`NHC`, RFC 4944 `FRAG1`/`FRAGN`, IEEE 802.15.4 & BLE IPSP RFC 7668).
- **Future:** Pure-Blood TLS 1.3 (`pkg/tls`) over `blood_net` TCP and separate external driver packages (W5500 SPI, `esp-hosted`).

## License

Licensed under the [MIT License](LICENSE).
