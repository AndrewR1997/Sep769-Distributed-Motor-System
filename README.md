# Distributed Motor Monitoring and Selective Shutdown

SEP 769 Cyber-Physical Systems course project, McMaster University.

A two-motor cyber-physical prototype in which a **laptop diagnostic node** watches each motor's case temperature over MQTT and requests a **motor-specific stop**. A **Raspberry Pi 4** controls both motors, applies the stop, and keeps the other motor running. The Pi also applies its own local temperature limit as a fallback if the laptop or network fails.

## How it works

```
 Motor bench                 Raspberry Pi 4                       Laptop
 ───────────                 ──────────────                       ──────
 encoders, thermocouples ──► motor_demo.py                        motor_diagnostics.py
                             · 500 ms fixed-rate control loop     · subscribes to telemetry
                             · publishes telemetry (MQTT) ──────► · checks each motor ≥ 30 °C
 TB6612FNG driver ◄───────── · applies stop, latches PWM = 0 ◄──── · publishes a stop request
                             · local fallback limit (40 °C)
                             · Mosquitto broker
                                        ▲
                                        └── laptop connects through an SSH tunnel
```

| File | Runs on | Purpose |
|---|---|---|
| `motor_demo.py` | Raspberry Pi | Drives both motors, reads encoders and thermocouples, logs to CSV, publishes telemetry, applies stop requests and the local limit, and measures loop timing. |
| `motor_diagnostics.py` | Laptop | Live mode: monitors telemetry and requests a stop when a running motor reaches 30 °C. Offline mode: compares a test CSV with a baseline CSV. |

## Hardware

| Part | Qty |
|---|---|
| Raspberry Pi 4 | 1 |
| 6 V N20 gearmotor with encoder (350 counts per output revolution, channel A rising edges) | 2 |
| TB6612FNG dual motor driver | 1 |
| MAX31856 thermocouple interface (SPI) | 2 |
| Type K thermocouple | 2 |
| 6 V power supply, breadboard and jumper wires | 1 set |

### Wiring (BCM pin numbers)

| Signal | Motor A | Motor B |
|---|---|---|
| PWM | GPIO 18 | GPIO 20 |
| IN1 / IN2 | GPIO 24 / GPIO 23 | GPIO 12 / GPIO 16 |
| Encoder channel A | GPIO 17 | GPIO 27 |
| MAX31856 chip select | SPI0 CE0 | SPI0 CE1 |
| Driver standby (STBY) | GPIO 25 (shared) | |

Enable SPI on the Pi with `sudo raspi-config` → Interface Options → SPI.

## Software setup

**Raspberry Pi** (Raspberry Pi OS):

```bash
sudo apt install mosquitto python3-gpiozero python3-lgpio python3-spidev
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install "paho-mqtt>=2"
```

**Laptop:**

```bash
pip install "paho-mqtt>=2"
```

## Running the demo

1. **Laptop: open the SSH tunnel** to the Pi's broker. Keep this terminal open.
   ```bash
   ssh -N -L 18883:localhost:1883 sep769@<pi-host>
   ```
2. **Laptop: start the diagnostics.** It connects to `127.0.0.1:18883` through the tunnel.
   ```bash
   python3 motor_diagnostics.py
   ```
3. **Pi: start the motors.**
   ```bash
   python3 motor_demo.py
   ```
   With no arguments this runs both motors at 40% PWM until Ctrl+C, accepts MQTT stop requests, uses a 40 °C local limit, and writes `shutdown_remote_40pct_<timestamp>.csv`.
4. **Warm one thermocouple** (a fingertip is enough to pass 30 °C). The laptop prints `stop requested`, and that motor stops while the other keeps running.
5. **Stop with Ctrl+C.** The timing summary is printed and saved to `<csv name>.summary.json`.

Other options: `python3 motor_demo.py --help` (motor selection, duty, duration, limits, encoder counts, CSV path).
Offline comparison: `python3 motor_diagnostics.py baseline.csv test.csv`.

## MQTT topics

| Topic | Direction | QoS | Payload |
|---|---|---|---|
| `cps/motors/{A\|B}/telemetry` | Pi → laptop | 0 | JSON: timestamp, motor, rpm, case_temp_c, pwm_duty, state, stop_run_id |
| `cps/motors/{A\|B}/stop/{run_id}` | laptop → Pi | 1 | `stop` |

Each run uses a new random `run_id`, so a stop request from an earlier run cannot stop a motor in the current one. Retained messages are ignored.

## Logged data

Each CSV row (one per motor per 500 ms loop) contains:

| Column | Meaning |
|---|---|
| `timestamp_utc`, `motor`, `rpm`, `case_temp_c`, `pwm_duty` | Measurements and command |
| `state` | `running`, `remote_stop` (laptop request), `overtemperature` (local limit), `probe_fault_…`, `observe`, `time_complete` |
| `stop_latency_ms` | Time from the stop request arriving on the Pi to the PWM being set to 0 |
| `release_lateness_ms` | How late the loop started compared with its scheduled release |
| `prev_work_ms` / `prev_cpu_ms` | Wall-clock work time / CPU time of the previous loop |
| `process_cpu_pct` | CPU use of the whole program over the previous period |

## Results (2 Dec 2026 run, 40% PWM)

- Motor A was stopped by a laptop request while Motor B kept running for 9.0 s, until its own probe was heated and it was stopped too.
- Each stop took effect one 500 ms period after the first reading at or above 30 °C. The network round trip was about 80–120 ms.
- Control loop: 233 loops, 0 missed releases, no drift. Maximum CPU time per loop 2.54 ms, maximum response time 7.39 ms against a 500 ms deadline, loop utilization 0.3%.

## Limitations

- The 40 °C local fallback is not reached by finger heating. The same local-stop logic was verified at a 32 °C setting.
- A stop request waits up to one loop period before it is applied.
- A latched stop clears only when the script is restarted.
- This is a course prototype. A software stop is not a certified safety function.

## Links

- Presentation and report: *(add links)*
- Video demonstration: *(add link)*
