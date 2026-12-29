# Handover: `blood-net` (Transport-Agnostic Embedded TCP/IP Stack in Blood)

## Goal
Build a standalone, zero-allocation (`@budget(max_heap_allocs: 0)`), transport-agnostic L2/L3/L4 TCP/IP network stack in pure Blood to replace `lwIP` on embedded Blood targets (ESP32-S3, ESP32-C6, RP2350, Cortex-M, etc.).

## Core Design Principles
Modeled on **`smoltcp` / `embassy-rs/xarxa`** and **`embassy-net`** driver abstractions:

1. **Completely decoupled from Wi-Fi / ESP-IDF / any specific MCU:**
   - Core protocol package has **zero FFI** and **zero OS dependencies**.
   - Hardware transports plug into a minimal `NetDriver` (`RxToken` / `TxToken` / `Capabilities` / `LinkState`) trait so Ethernet, SLIP, WIZnet W5500 (`embassy-net-wiznet` style), `esp-hosted` (`embassy-net-esp-hosted` style), Linux `TAP`, loopback, and raw 802.11 MAC all work identically.
2. **Zero hidden heap allocations:**
   - Caller-owned packet and socket ring buffers.
   - Explicit monotonic timestamp driven `poll(now_ms, driver)` API.
   - Enforce `@budget(max_heap_allocs: 0)` on packet parsing, serialization, and socket state-machine hot paths.
3. **Pure wire codecs separated from state machines:**
   - Wire parsers/emitters operate on `[u8]` / `mut [u8]` slices with explicit bounds and checksum helpers.
   - State machines (ARP cache, DHCP client, TCP connection) stay pure and deterministic so they can be unit-tested in milliseconds on Linux and model-checked with `pkg/verify`.
4. **Blood idioms & invariants:**
   - Zero `unsafe`.
   - Explicit `pub` / `priv` visibility on all items and struct fields.
   - Read `/home/mutatrum/workspace-mut/blood/skills/blood/SKILL.md` for current Blood syntax, idioms, and CLI workflow (`blood test`, `blood check`, `blood lint`).

## Ecosystem Context
- **Compiler:** Stock host compiler at `~/.blood/bin/blood` for all host development and testing.
- **Upper layers already in Blood:** `std.crypto`, `pkg/tls`, `pkg/http`, `pkg/quic`, `pkg/ws` exist in `/home/mutatrum/workspace-mut/blood/`. Do not reimplement TLS or HTTP here; expose clean byte-stream / datagram socket handles that upper layers can ride on.
- **Related embedded work:**
  - Local ESP32-S3 staticlib toolchain & demo: `/home/mutatrum/workspace-mut/blood-esp32s3-demo/`
  - ESP32-S3 compiler worktree: `/home/mutatrum/workspace-mut/blood-esp32s3` (`mutatrum/blood@feat/target-xtensa-esp32s3`)
  - Upstream embedded threads: `anomalyco/blood#3561` (ESP-IDF / Xtensa), `#4598` (bare-metal RISC-V), `#1487` (Cortex-M33).
- **Future sibling layers (out of scope for this repo's initial phases):**
  - 802.11 MAC + WPA2/WPA3 (pure Blood over raw-frame radio trait).
  - BLE HCI + Host (`bt-hci` / `embassy-rs/trouble` model).
  - ESP32-S3 bare-metal PHY + MAC/BLE hardware driver (no `libphy.a` blob).

## Suggested Phased Roadmap

### Phase 1: Driver Trait + L2/L3/UDP Core (Host Unit-Tested)
- Initialize Blood package (`package.blood`) and repo layout (`src/wire/`, `src/iface/`, `src/socket/`, `src/driver/`).
- Define `NetDriver` (`Medium.Ethernet` and `Medium.Ip` for SLIP/TUN), `RxToken`, `TxToken`, `MacAddr`, `Ipv4Addr`, `Ipv4Cidr`.
- Implement wire codecs + RFC 1071 checksum:
  - Ethernet II frames
  - SLIP framing (RFC 1055)
  - ARP (IPv4-over-Ethernet) + fixed-size ARP neighbor cache
  - IPv4 packet parse/emit (header checksum, TTL, proto dispatch)
  - ICMPv4 (Echo Request / Echo Reply for `ping`)
  - UDP datagram parse/emit + fixed-size UDP socket ring buffer
- In-memory `LoopbackDriver` / `MockDriver` for deterministic `blood test` suites verifying full RX -> poll -> TX roundtrips under `@budget(max_heap_allocs: 0)`.

### Phase 2: DHCP + DNS + Live Linux TAP Interop
- DHCPv4 client state machine (Discover / Offer / Request / Ack + lease renewal).
- Minimal DNS client (A-record query/response).
- Separate Linux `TAP` harness (outside the core zero-FFI package) to verify `ping` and UDP echo against the real Linux kernel stack.

### Phase 3: TCP (RFC 793 / `smoltcp` State Machine)
- Fixed-size caller-owned RX/TX ring buffers per TCP socket.
- Full state machine (`Closed`, `Listen`, `SynSent`, `SynReceived`, `Established`, `FinWait1/2`, `CloseWait`, `Closing`, `LastAck`, `TimeWait`).
- Wrapping 32-bit sequence/ack arithmetic, MSS option, sliding receive window, retransmission timer (RTO), `RST` handling, and graceful `FIN` teardown.
- Live interop tests against Linux kernel TCP (`nc`, `curl`) over TAP, plus optional `pkg/verify` state-machine verification.

### Phase 4: Embedded Cross-Compile & First Hardware Drivers
- Cross-compile `blood-net` cleanly for `esp32s3` (using `/home/mutatrum/workspace-mut/blood-esp32s3-demo/bin/blood-esp32s3` or `adonm/blood`) and verify staticlib size and RAM usage.
- Add concrete driver implementations (e.g., SLIP over UART/USB-CDC, WIZnet W5500 SPI, or `esp-hosted`).

### Phase 5: IPv6 + 6LoWPAN (RFC 4944 / RFC 6282 / IEEE 802.15.4)
- Generalize L3 addressing (`IpAddr` = `Ipv4 | Ipv6`, `Ipv6Cidr`) and add `Medium.Ieee802154` (PAN ID, short 16-bit & extended EUI-64 addresses).
- Pure wire codecs + state machines for IPv6 (RFC 8200), ICMPv6 + Neighbor Discovery / SLAAC (RFC 4861 / RFC 4862).
- Zero-allocation 6LoWPAN adaptation layer:
  - RFC 6282 `LOWPAN_IPHC` (IPv6 header compression) and `LOWPAN_NHC` (UDP header compression) with static/stateful context tables.
  - RFC 4944 `FRAG1` / `FRAGN` link-layer fragmentation and fixed-slot reassembly (1280-byte IPv6 MTU over 127-byte IEEE 802.15.4 frames).
  - RFC 6775 6LoWPAN Neighbor Discovery optimizations and RFC 7668 IPv6-over-BLE compatibility.
- Target hardware: ESP32-C6 / ESP32-H2 native 802.15.4 radio and BLE L2CAP IPSP channels.

## First Action for the New Session
1. Run `git init` in `/home/mutatrum/workspace-mut/blood-net`.
2. Read `/home/mutatrum/workspace-mut/blood/skills/blood/SKILL.md`.
3. Propose the exact module layout and `NetDriver` / `Interface` / `SocketSet` API (via `/plan` if requested) before writing Phase 1 code.
