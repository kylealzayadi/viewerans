# Arduino Uno R4 WiFi — LED matrix answer display

Shows each answer on the board's built-in 12x8 LED matrix over WiFi.
No wiring, no external LCD — just the board.

## What shows

- Letter + single-digit number when it fits: `4A`
- Otherwise just the letter: `A`
- Open-ended answer (no letter): the short answer text scrolls across

## One-time setup

1. **Install board support** (once): Arduino IDE > Tools > Board >
   Boards Manager > search "UNO R4" > install "Arduino UNO R4 Boards".

2. **Edit WiFi** in `viewer_matrix/viewer_matrix.ino` — set:
   ```cpp
   const char* WIFI_SSID = "YOUR_WIFI_NAME";
   const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";
   ```

3. **Upload**: open `viewer_matrix/viewer_matrix.ino`, pick
   Tools > Board > Arduino UNO R4 WiFi, pick Tools > Port, click Upload (→).

4. **Get the board's IP**: open Tools > Serial Monitor at 115200 baud.
   On boot it prints e.g. `Board IP: 192.168.1.42` and scrolls the same IP
   across the matrix.

5. **Tell the app the IP**: add a `board_ip` line to `telegram_config.json`
   (next to `main.py`):
   ```json
   {
     "bot_token": "...",
     "chat_id": "...",
     "board_ip": "192.168.1.42"
   }
   ```
   (Or set the env var `VIEWER_BOARD_IP` instead.)

6. Run the app. Each answer now also appears on the matrix.

## Notes

- Board and Mac must be on the **same WiFi network**.
- If the board's IP changes later (router reassigns it), update `board_ip`.
- If the board is off/unplugged, the app just skips it — nothing breaks.
- Quick test without the app (replace with your IP):
  `curl "http://192.168.1.42/?t=4A"`
