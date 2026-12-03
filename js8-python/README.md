# OpenX6X00 JS8Spotter TCP Bridge (`js8-bridge`)

A lightweight, zero-dependency Python bridge that connects **[JS8Spotter](https://kf7mix.com)** (or any JS8Call TCP JSON API client) directly to **[OpenX6X00](https://github.com)** firmware on the Xiegu X6100 and X6200.

## How It Works

OpenX6X00 decodes and transmits JS8 natively inside `x6100_gui` and exposes its remote control and message stream over an internal WebSocket server (`ws://127.0.0.1:50002`), whereas JS8Spotter expects a JS8Call-compatible newline-delimited JSON API over TCP (port `2442`).

`js8-bridge.py` runs directly on the radio and translates between both protocols in real time:
* **Radio -> JS8Spotter (RX):** Connects to `ws://127.0.0.1:50002`, listens for live `js8r` decode events, filters out self-TX echoes and incomplete multi-frame fragments, deduplicates reconnect history, and broadcasts standard `RX.DIRECTED` and `RX.ACTIVITY` JSON packets to connected TCP clients on port `2442`.
* **JS8Spotter -> Radio (TX):** Listens for `TX.SEND_MESSAGE` commands from JS8Spotter, opens the JS8 app if needed (`js8 open`), claims panel control (`control take`), and queues the message on the radio (`js8 send <MESSAGE>`).
* **Station & Rig Queries:** Answers `STATION.GET_CALLSIGN`, `STATION.GET_GRID`, `RIG.GET_FREQ`, `MODE.GET_SPEED`, and `INBOX.GET_MESSAGES` using live state from the radio.

---

## Requirements

* Xiegu **X6100** or **X6200** running **OpenX6X00** (`v0.3.13` or newer with built-in JS8 support).
* SSH access to the radio (configured via the OpenX6X00 web configurator under **System > SSH**).
* **JS8Spotter** running on a PC, tablet, or Raspberry Pi on the same network (or connected over Tailscale).
* No third-party Python packages are required—`js8-bridge.py` uses only Python 3.11 standard library modules.

---

## Installation

### 1. Copy `js8-bridge.py` to `/mnt`
Placing the script on `/mnt` ensures it survives weekly OpenX6X00 firmware updates (which overwrite the root filesystem while preserving the SD card's `DATA` partition).

```bash
scp js8-bridge.py root@x6200.local:/mnt/js8-bridge.py
ssh root@x6200.local "chmod +x /mnt/js8-bridge.py"
```

### 2. One-Time Pairing with the Radio
OpenX6X00 requires remote control clients on port `50002` to pair once using a 6-digit PIN displayed on the radio's screen.

1. Run the bridge interactively over SSH for the first time:
   ```bash
   python3 -u /mnt/js8-bridge.py
   ```
2. Watch the radio's screen for the **6-digit pairing code**, type the 6 digits into your SSH terminal, and press **Enter**.
3. The bridge will authenticate, take control, and save its pairing token to `/mnt/js8_bridge_token.txt`. All future starts will authenticate automatically without prompting.
4. Press `Ctrl+C` to stop the interactive test session once pairing is saved.

### 3. Install the Auto-Start Boot Script
Create `/mnt/S99js8bridge` and symlink it into `/etc/init.d/` so the bridge starts automatically whenever the radio boots:

```bash
cat << 'EOF' > /mnt/S99js8bridge
#!/bin/sh

NAME="js8-bridge"
SCRIPT="/mnt/js8-bridge.py"
PIDFILE="/var/run/\${NAME}.pid"
LOGFILE="/tmp/\${NAME}.log"

start() {
    if [ -f "\$PIDFILE" ] && kill -0 "(cat "PIDFILE")" 2>/dev/null; then
        echo "\$NAME is already running"
        return 0
    fi
    echo "Starting \$NAME..."
    start-stop-daemon -S -b -m -p "\$PIDFILE" -x /bin/sh -- -c "exec /usr/bin/python3 -u SCRIPT > LOGFILE 2>&1"
}

stop() {
    echo "Stopping \$NAME..."
    start-stop-daemon -K -q -p "\$PIDFILE"
    rm -f "\$PIDFILE"
}

case "\$1" in
    start)
        start
        ;;
    stop)
        stop
        ;;
    restart)
        stop
        sleep 1
        start
        ;;
    *)
        echo "Usage: \$0 {start|stop|restart}"
        exit 1
        ;;
esac
EOF

chmod +x /mnt/S99js8bridge
ln -sf /mnt/S99js8bridge /etc/init.d/S99js8bridge
/etc/init.d/S99js8bridge start
```

Verify that it is running and connected:

```bash
cat /tmp/js8-bridge.log
```

---

## Configuring JS8Spotter

1. Open **APP > Modes > JS8** on the radio (or let the bridge open it automatically on first transmit).
2. In **JS8Spotter**, open **Settings**:
   * **TCP Hostname:** Your radio's hostname or IP address (e.g., `x6200.local`, `x6100.local`, or `192.168.1.x`).
   * **TCP Port:** `2442`
3. Save settings and connect. Incoming decodes (`RX.DIRECTED` / `RX.ACTIVITY`) and outbound forms, heartbeats, and `@GROUP` messages (such as `@SITREP`) will now flow automatically between JS8Spotter and your radio.

---

## Updating OpenX6X00 Firmware

When you install an OpenX6X00 firmware update, `/mnt/js8-bridge.py`, `/mnt/js8_bridge_token.txt`, and `/mnt/S99js8bridge` remain intact on `/mnt`, while `/etc/init.d/` is reset. After updating, re-enable the boot symlink in one command:

```bash
ln -sf /mnt/S99js8bridge /etc/init.d/S99js8bridge && /etc/init.d/S99js8bridge start
```

---

## Troubleshooting

* **Check live logs:**
  ```bash
  tail -f /tmp/js8-bridge.log
  ```
* **Radio does not key on TX:**
  * Ensure no other browser tab currently holds active Panel control on `http://x6200.local`.
  * Verify `cat /tmp/js8-bridge.log` shows `role operate` and `'mine': True` under `[CONTROL]`.
  * Confirm the radio is tuned to a valid amateur band with TX enabled and is not currently busy receiving/transmitting another frame.
* **Re-pairing from scratch:**
  If you revoke the `JS8Spotter` session from the radio's web UI (**Sessions**), delete the old token and run interactively once to pair again:
  ```bash
  /etc/init.d/S99js8bridge stop
  rm -f /mnt/js8_bridge_token.txt
  python3 -u /mnt/js8-bridge.py
  ```
