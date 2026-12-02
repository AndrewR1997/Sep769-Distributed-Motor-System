#!/usr/bin/env python3
"""Run the two-motor MQTT demo with no arguments, or configure a bench run."""
import argparse
import csv
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import signal
import sys
from threading import Event, Lock
import time
from uuid import uuid4

# BCM numbers. Encoder input is channel A, rising edge only.
MOTORS = {"A": (18, 24, 23, 17, 0), "B": (20, 12, 16, 27, 1)}
STANDBY = 25
PERIOD = 0.5  # control-loop period, seconds


class Thermocouple:
    def __init__(self, spi):
        self.spi = spi
        spi.mode = 1
        spi.max_speed_hz = 500_000
        # CR1 = Type K. CR0 = continuous, open-circuit detection, 60 Hz filter.
        spi.xfer2([0x81, 0x03])
        spi.xfer2([0x80, 0x90])
        if spi.xfer2([0x00, 0, 0])[1:] != [0x90, 0x03]:
            raise RuntimeError("MAX31856 configuration readback failed")

    def read(self):
        _, high, middle, low, status = self.spi.xfer2([0x0C, 0, 0, 0, 0])
        if status:
            return None, f"probe_fault_0x{status:02X}"
        temperature = (int.from_bytes(bytes([high, middle, low]),
                                      "big", signed=True) >> 5) / 128
        return temperature, None


class PulseCounter:
    def __init__(self, pin):
        self.count = 0
        self.lock = Lock()
        pin.when_activated = self.increment

    def increment(self):
        with self.lock:
            self.count += 1

    def snapshot(self):
        with self.lock:
            return self.count


def args_from_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", choices=["A", "B", "both"],
                        help="With explicit options, omit this flag to observe only")
    parser.add_argument("--duty", type=float, default=0.6, help="PWM fraction, 0–1")
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument("--seconds", type=float, default=20, help="Total run duration (default: 20)")
    duration.add_argument("--continuous", action="store_true", help="Run until interrupted")
    parser.add_argument("--limit-a", type=float, default=45)
    parser.add_argument("--limit-b", type=float, default=45)
    parser.add_argument("--counts-a", type=float, default=350)
    parser.add_argument("--counts-b", type=float, default=350)
    parser.add_argument("--csv", type=Path, default=Path("motor_log.csv"))
    parser.add_argument("--mqtt-host", help="Optional MQTT broker hostname")
    parser.add_argument("--remote-stop", action="store_true", help="Accept MQTT stop requests for this run")
    if len(sys.argv) == 1:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        parser.set_defaults(run="both", continuous=True, duty=0.40,
                            limit_a=40, limit_b=40, mqtt_host="127.0.0.1",
                            remote_stop=True, csv=Path(f"shutdown_remote_40pct_{timestamp}.csv"))
    args = parser.parse_args()
    if args.remote_stop and (not args.mqtt_host or not args.run):
        parser.error("--remote-stop requires --mqtt-host and --run")
    values = [args.duty, args.seconds, args.limit_a, args.limit_b, args.counts_a, args.counts_b]
    if (not all(math.isfinite(value) for value in values)
            or not 0 < args.duty <= 1 or args.seconds <= 0
            or min(args.counts_a, args.counts_b) <= 0):
        parser.error("Use finite settings, positive duration/counts, and duty in (0, 1].")
    return args


def stop_on_signal(signum, frame):
    raise KeyboardInterrupt


def main():
    args = args_from_cli()
    from gpiozero import DigitalInputDevice, DigitalOutputDevice, PWMOutputDevice
    import spidev

    signal.signal(signal.SIGTERM, stop_on_signal)
    limits = {"A": args.limit_a, "B": args.limit_b}
    counts = {"A": args.counts_a, "B": args.counts_b}
    requested = {"A", "B"} if args.run == "both" else {args.run}
    with ExitStack() as resources:
        standby = resources.enter_context(DigitalOutputDevice(STANDBY, initial_value=False))
        duty, sensors, encoders = {}, {}, {}
        for name, (pwm, in1, in2, encoder, cs) in MOTORS.items():
            duty[name] = resources.enter_context(PWMOutputDevice(pwm, frequency=500))
            resources.enter_context(DigitalOutputDevice(in1, initial_value=True))
            resources.enter_context(DigitalOutputDevice(in2, initial_value=False))
            pin = resources.enter_context(DigitalInputDevice(encoder, pull_up=True))
            encoders[name] = PulseCounter(pin)
            spi = spidev.SpiDev()
            resources.callback(spi.close)
            spi.open(0, cs)
            sensors[name] = Thermocouple(spi)

        log = resources.enter_context(args.csv.open("a", newline="", encoding="utf-8"))
        columns = ["timestamp_utc", "motor", "rpm", "case_temp_c", "pwm_duty", "state",
                   "stop_latency_ms", "release_lateness_ms", "prev_work_ms",
                   "prev_cpu_ms", "process_cpu_pct"]
        writer = csv.DictWriter(log, fieldnames=columns)
        if log.tell() == 0:
            writer.writeheader()
        mqtt_client = None
        run_id = uuid4().hex
        stop_requests = {name: Event() for name in MOTORS}
        stop_received = {}  # motor -> monotonic time the MQTT stop arrived
        if args.mqtt_host:
            import paho.mqtt.client as mqtt
            mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            if args.remote_stop:
                stop_topics = {f"cps/motors/{name}/stop/{run_id}": request
                               for name, request in stop_requests.items()}

                def subscribe_to_stops(client, userdata, flags, reason_code, properties):
                    if not reason_code.is_failure:
                        client.subscribe([(topic, 1) for topic in stop_topics])

                def receive_stop(client, userdata, message):
                    request = stop_topics.get(message.topic)
                    if request is not None and not message.retain and message.payload == b"stop":
                        name = message.topic.split("/")[2]
                        # Keep the first arrival time so latency covers the full wait.
                        stop_received.setdefault(name, time.monotonic())
                        request.set()

                mqtt_client.on_connect = subscribe_to_stops
                mqtt_client.on_message = receive_stop
            mqtt_client.connect(args.mqtt_host, 1883, 30)
            mqtt_client.loop_start()
            resources.callback(mqtt_client.loop_stop)
            resources.callback(mqtt_client.disconnect)

        # Register cleanup after acquiring resources, so outputs are disabled first.
        resources.callback(standby.off)
        time.sleep(0.5)
        previous_counts = {name: counter.snapshot() for name, counter in encoders.items()}
        start = previous_time = time.monotonic()
        started_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        deadline = None if args.continuous else start + args.seconds
        latched = {}
        running = False
        # Fixed-rate schedule: release k is at start + k * PERIOD, so sleep
        # overshoot does not accumulate. Timing is logged for the report.
        release, k, prev_work_ms, prev_cpu_ms, process_cpu_pct = start, 0, None, None, None
        timing = {"loops": 0, "missed_releases": 0, "max_work_ms": 0.0,
                  "total_work_ms": 0.0, "max_lateness_ms": 0.0,
                  "max_cpu_ms": 0.0, "total_cpu_ms": 0.0}
        # Whole-process CPU time also covers encoder callbacks and the MQTT thread.
        process_cpu_start = process_cpu_mark = time.process_time()
        wall_mark = start

        def print_summary():
            loops = max(timing["loops"], 1)
            wall = time.monotonic() - start
            summary = dict(timing,
                           total_work_ms=round(timing["total_work_ms"], 3),
                           mean_work_ms=round(timing["total_work_ms"] / loops, 3),
                           total_cpu_ms=round(timing["total_cpu_ms"], 3),
                           mean_cpu_ms=round(timing["total_cpu_ms"] / loops, 3),
                           loop_cpu_utilization=round(timing["total_cpu_ms"] / (1000 * wall), 5),
                           process_cpu_s=round(time.process_time() - process_cpu_start, 3),
                           wall_s=round(wall, 3),
                           process_cpu_utilization=round(
                               (time.process_time() - process_cpu_start) / wall, 5),
                           encoder_edges={name: counter.snapshot() for name, counter in encoders.items()})
            summary.update(run_id=run_id, csv=args.csv.name, duty=args.duty,
                           limits_c=limits, period_s=PERIOD, started_utc=started_utc,
                           ended_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
            line = json.dumps({"timing_summary": summary})
            print(line, flush=True)
            # Also save next to the CSV: one JSON line per run, so appended runs are kept.
            summary_path = args.csv.with_name(args.csv.stem + ".summary.json")
            try:
                with summary_path.open("a", encoding="utf-8") as out:
                    out.write(line + "\n")
                print(f"Timing summary saved to {summary_path}", flush=True)
            except OSError as error:
                print(f"Could not save timing summary: {error}", flush=True)

        resources.callback(print_summary)
        while True:
            sample_time = time.monotonic()
            cpu_start = time.thread_time()  # CPU time of this thread only (lecture's C)
            lateness_ms = round(1000 * (sample_time - release), 3)
            elapsed = sample_time - previous_time
            current_counts = {name: counter.snapshot() for name, counter in encoders.items()}
            readings = {name: sensor.read() for name, sensor in sensors.items()}
            finished = deadline is not None and time.monotonic() >= deadline
            rows = []
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            for name in MOTORS:
                temperature, fault = readings[name]
                if fault or temperature >= limits[name]:
                    latched.setdefault(name, fault or "overtemperature")
                stop_latency_ms = None
                if name in requested and stop_requests[name].is_set():
                    if name not in latched and name in stop_received:
                        # Time from MQTT arrival on the Pi to the PWM update below.
                        stop_latency_ms = round(1000 * (time.monotonic() - stop_received[name]), 1)
                    latched.setdefault(name, "remote_stop")
                state = latched.get(name)
                if state is None:
                    if name not in requested:
                        state = "observe"
                    else:
                        state = "time_complete" if finished else "running"
                commanded = args.duty if state == "running" else 0.0
                duty[name].value = commanded
                rpm = None
                if elapsed >= 0.05:
                    rpm = round(60 * (current_counts[name] - previous_counts[name])
                                / (elapsed * counts[name]), 1)
                rows.append(dict(timestamp_utc=timestamp, motor=name, rpm=rpm,
                                 case_temp_c=None if temperature is None else round(temperature, 2),
                                 pwm_duty=commanded, state=state,
                                 stop_latency_ms=stop_latency_ms,
                                 release_lateness_ms=lateness_ms, prev_work_ms=prev_work_ms,
                                 prev_cpu_ms=prev_cpu_ms, process_cpu_pct=process_cpu_pct))

            should_enable = any(row["pwm_duty"] > 0 for row in rows)
            if should_enable != running:
                standby.value = should_enable
                running = should_enable
            for row in rows:
                writer.writerow(row)
                print(json.dumps(row), flush=True)
                if mqtt_client:
                    payload = dict(row, stop_run_id=run_id) if args.remote_stop else row
                    mqtt_client.publish(f"cps/motors/{row['motor']}/telemetry", json.dumps(payload))
            log.flush()
            work_ms = 1000 * (time.monotonic() - sample_time)
            cpu_ms = 1000 * (time.thread_time() - cpu_start)
            prev_work_ms, prev_cpu_ms = round(work_ms, 3), round(cpu_ms, 3)
            now_cpu, now_wall = time.process_time(), time.monotonic()
            # First window spans one loop's work only, so leave it blank.
            process_cpu_pct = (None if timing["loops"] == 0 else
                               round(100 * (now_cpu - process_cpu_mark) / (now_wall - wall_mark), 2))
            process_cpu_mark, wall_mark = now_cpu, now_wall
            timing["total_cpu_ms"] += cpu_ms
            timing["max_cpu_ms"] = round(max(timing["max_cpu_ms"], cpu_ms), 3)
            timing["loops"] += 1
            timing["total_work_ms"] += work_ms
            timing["max_work_ms"] = round(max(timing["max_work_ms"], work_ms), 3)
            timing["max_lateness_ms"] = round(max(timing["max_lateness_ms"], lateness_ms), 3)
            if finished:
                break
            previous_counts, previous_time = current_counts, sample_time
            k += 1
            release = start + k * PERIOD
            now = time.monotonic()
            if now >= release + PERIOD:
                # A whole period was lost: skip to the next future release.
                missed = int((now - release) // PERIOD)
                timing["missed_releases"] += missed
                k += missed
                release = start + k * PERIOD
            if deadline is not None:
                release = min(release, deadline)
            time.sleep(max(0, release - time.monotonic()))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
