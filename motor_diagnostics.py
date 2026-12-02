#!/usr/bin/env python3
"""Compare CSV runs or monitor live MQTT telemetry and request motor stops."""
import argparse
import csv
import json
import math
import re
from collections import Counter
from pathlib import Path
from statistics import median

# Mean running RPM at 40% PWM before the first stop, run of 2026-11-25 18:54 UTC.
BUILT_IN_BASELINE_RPM = {"A": {0.40: 37.8}, "B": {0.40: 43.2}}


def load_run(path):
    with path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        required = {"motor", "rpm", "case_temp_c", "pwm_duty", "state"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(f"{path}: expected motor_demo.py CSV columns")
        return list(reader)


def running_groups(rows):
    groups = {}
    previous_key = None
    for row in rows:
        if row["state"] != "running":
            previous_key = None
            continue
        key = float(row["pwm_duty"])
        if key != previous_key:
            groups.setdefault(key, []).append([])
        groups[key][-1].append(row)
        previous_key = key
    return {
        duty: [float(row["rpm"]) for run in runs for row in run[2:] if row["rpm"]]
        for duty, runs in groups.items()
    }


def report_temperature_trip(observations, peer_rows):
    trip_index = next((index for index, row in enumerate(observations)
                       if row["state"] in {"overtemperature", "remote_stop"}), None)
    if trip_index is None:
        return

    trip = observations[trip_index]
    timestamp = trip.get("timestamp_utc")
    label = "Remote stop" if trip["state"] == "remote_stop" else "Temperature trip"
    print(f"  {label} at {timestamp or 'unknown time'}"
          f" (case {trip['case_temp_c'] or 'unknown'} C, PWM {float(trip['pwm_duty']):.0%})")
    later = observations[trip_index + 1:]
    stopped = [row for row in later
               if row["state"] == trip["state"] and float(row["pwm_duty"]) == 0
               and row["rpm"] and float(row["rpm"]) == 0]
    print("  Zero RPM after trip: " + ("observed" if stopped else "unconfirmed"))

    peer_running = {row.get("timestamp_utc") for row in peer_rows
                    if row.get("timestamp_utc") and row["state"] == "running"
                    and float(row["pwm_duty"]) > 0}
    continued = any(row.get("timestamp_utc") in peer_running for row in later)
    print("  Other motor commanded to run after trip: "
          + ("observed" if continued else "unconfirmed"))


def monitor_mqtt(args, baseline):
    import paho.mqtt.client as mqtt

    references = BUILT_IN_BASELINE_RPM
    if baseline is not None:
        references = {}
        for motor in BUILT_IN_BASELINE_RPM:
            groups = running_groups([row for row in baseline if row["motor"] == motor])
            references[motor] = {duty: median(samples) for duty, samples in groups.items()
                                 if len(samples) >= 3}

    def subscribe(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print(f"MQTT connection refused: {reason_code}", flush=True)
        else:
            client.subscribe("cps/motors/+/telemetry")

    def monitor(client, userdata, message):
        try:
            row = json.loads(message.payload)
            motor, state = row["motor"], row["state"]
            if motor not in references or message.topic != f"cps/motors/{motor}/telemetry":
                return
            temperature, rpm = row["case_temp_c"], row["rpm"]
            duty = float(row["pwm_duty"])
            run_id = row.get("stop_run_id")
            hot = temperature is not None and math.isfinite(temperature) and temperature >= args.stop_temp
        except (ValueError, TypeError, KeyError):
            return
        reference = references[motor].get(duty)
        reference_text = f", baseline {reference:.1f} RPM" if reference is not None else ""
        print(f"Motor {motor}: {temperature} C, {rpm} RPM, {duty:.0%} PWM, "
              f"{state}{reference_text}", flush=True)
        if (not message.retain and state == "running" and hot
                and isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id)):
            topic = f"cps/motors/{motor}/stop/{run_id}"
            if client.publish(topic, "stop", qos=1).rc == mqtt.MQTT_ERR_SUCCESS:
                print(f"Motor {motor}: stop requested at {temperature:.2f} C", flush=True)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = subscribe
    client.on_message = monitor
    client.connect(args.mqtt_host, args.mqtt_port, 30)
    try:
        client.loop_forever()
    finally:
        client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, nargs="?", help="Optional baseline CSV")
    parser.add_argument("test", type=Path, nargs="?", help="Test CSV for offline comparison")
    parser.add_argument("--drop-percent", type=float, default=20)
    parser.add_argument("--mqtt-host", help="Live broker host (default: 127.0.0.1)")
    parser.add_argument("--mqtt-port", type=int,
                        help="Live broker port (default: 18883 for the SSH tunnel, 1883 with --mqtt-host)")
    parser.add_argument("--stop-temp", type=float, default=30, help="Laptop trip temperature in Celsius")
    args = parser.parse_args()
    if args.test and (args.mqtt_host or args.mqtt_port is not None):
        parser.error("MQTT options are only available in live mode")
    if args.mqtt_port is None:
        args.mqtt_port = 1883 if args.mqtt_host else 18883
    if args.mqtt_host is None:
        args.mqtt_host = "127.0.0.1"
    if not math.isfinite(args.stop_temp) or not 1 <= args.mqtt_port <= 65535:
        parser.error("Use a finite stop temperature and an MQTT port between 1 and 65535")
    if not math.isfinite(args.drop_percent) or not 0 < args.drop_percent < 100:
        parser.error("--drop-percent must be between 0 and 100")
    try:
        baseline = load_run(args.baseline) if args.baseline is not None else None
        if args.test is None:
            monitor_mqtt(args, baseline)
            return
        test = load_run(args.test)
        for motor in ("A", "B"):
            reference = running_groups([row for row in baseline if row["motor"] == motor])
            observations = [row for row in test if row["motor"] == motor]
            if not observations:
                print(f"Motor {motor}: no test rows")
                continue

            states = Counter(row["state"] for row in observations)
            print(f"Motor {motor}: " + ", ".join(f"{state}={n}" for state, n in states.items()))
            temperatures = [float(row["case_temp_c"]) for row in observations if row["case_temp_c"]]
            if temperatures:
                print(f"  Peak recorded case temperature: {max(temperatures):.1f} C")
            report_temperature_trip(observations, [row for row in test if row["motor"] != motor])
            for duty, measured in running_groups(observations).items():
                if len(measured) < 3:
                    print(f"  PWM {duty:.0%}: too few steady samples")
                    continue
                speed = median(measured)
                units = f"PWM {duty:.0%}, median {speed:.1f} RPM"
                if speed == 0:
                    print(f"  {units}: no sustained speed feedback (check motor motion and encoder)")
                elif len(reference.get(duty, [])) < 3 or median(reference[duty]) <= 0:
                    print(f"  {units}: no usable baseline at this duty")
                else:
                    expected = median(reference[duty])
                    drop = 100 * (expected - speed) / expected
                    status = "low speed" if drop >= args.drop_percent else "no low-speed flag"
                    print(f"  {units}, baseline {expected:.1f} RPM, drop {drop:.1f}%: {status}")
    except KeyboardInterrupt:
        print("\nStopped.")
    except (ImportError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
