# Rates and boot times

How a collector reports traffic, port errors, and restarts, and how the **port-canary** alert reads
them. This is part of the [plugin contract](../collectors.md). All of it is optional: a collector
that never writes a rate loses neither its devices nor its links.

## Report port rates

Rates feed the load view of the maps and the port canaries, which flag a port whose error rate jumps
far above its own past:

```python
db.record_rates(conn, device, iface,
                in_bps=…, out_bps=…,
                in_errors=…, out_errors=…,
                in_discards=…, out_discards=…,   # every figure optional
                speed_bps=…)                     # the port's speed this poll
```

Call it once per port per poll, inside `collect()`. It returns `False` and writes nothing when every
figure is `None`.

- **Units are per second.** `in_bps` and `out_bps` are bits per second, as integers: multiply bytes
  by 8. Errors and discards are events per second, as floats. `in` is traffic that the port
  receives, and `out` is traffic that it sends.
- **Counters are not rates.** Divide the difference between two polls by the seconds between them.
  Report nothing for the first poll, for a negative difference (a wrap or a restart), and for a gap
  of several missed polls. To keep the last poll's counters, see [Keep something for the next
  poll](plugin-model.md#keep-something-for-the-next-poll).
- **Omit what you don't know, and everything when the port isn't live.** Pass `None` for a figure
  that your source doesn't report. A source that caches the last reading of a device that is off, or
  of a down port, must pass `None` for all six: a stale rate shows a dead link as busy, and a
  repeated error reading counts as a fresh sample. Zero is a measurement, and not an omission.
- **Pass the port's speed.** `speed_bps` is the physical speed as this poll reports it, never a
  provisioned rate. `record_rates` stores `None` for a bit rate more than 10% above it, and for an
  error rate or inbound discard rate above the most frames that the speed can carry. Outbound
  discards stay, because other ports can offer a port more than its line rate. A speed that isn't a
  real link rate bounds nothing. A virtual adapter that reports less than it carries loses those
  samples.
- **Leave untrusted figures out.** If your source can tell that a poll returned partial data, pass
  `None` for that poll's bit rates and for the next sample's, whose rates span it.
- **Use the same names** for `device` and `iface` as in `upsert_device` and `upsert_interface`. The
  views and rules join on them.
- **Also set the port's current rate**, `in_bps` and `out_bps` on `db.upsert_interface`. The load
  view reads the current load from there, and its 24-hour peak from the samples. Both divide by the
  port's `speed_bps`, or by the real speed that someone declares on **Settings**, so a port with no
  speed shows no load. The peak ignores a rate more than 10% above `speed_bps`, and neither figure
  shows above 100%.
- **Samples age out after 7 days.** You never delete them.

Record discards whenever your source has them, even though no page or alert reads them.

## Report boot times

A collector that can read a device's uptime or boot time calls this once per device per poll, and
only for a device that is up:

```python
db.record_boot(conn, device, NAME, uptime_s=…)      # seconds; or booted_at=…, in epoch seconds
```

It returns the boot time, or `None`. When the uptime fell, or the boot time moved forward, it
records one `rebooted` event in the alert history. A 32-bit counter's wrap doesn't count, as long as
a poll read the uptime in the two hours before it. A source is compared only with its own last
report. A figure that you don't pass changes nothing.

| Optional argument | Value |
|---|---|
| `ref` | your source's own id for the device. It keeps two devices with one name apart |
| `as_of` | when your source read the uptime, in epoch seconds. patchbay uses it only if it's at most 30 minutes old. An uptime that falls to a boot time before the previous report is a dip, and not a restart |

A port's last change is the `last_change` field of `db.upsert_interface`, in epoch seconds, or
`None` to leave the stored one. If your source gives it as a system uptime, as SNMP's `ifLastChange`
does, add it to the boot time of the same clock.

## How the canaries read the samples

The `port-canary` rule judges `in_errors` and `out_errors`, one at a time, on each port whose newest
sample with an error reading is under 15 minutes old. **Alerts > Rules** has the parameters:

| Parameter | On the page | Default |
|---|---|---|
| `for` | polls in a row before alerting | 2 |
| `floor` | lowest error rate that alerts | 50 per second |
| `multiplier` | alert at (times the usual rate) | 100 |
| `clear` | clear below (times the usual rate) | 10 |
| `warmup_h` | hours to learn the usual rate | 24 |

- **Baseline:** the 95th percentile of that counter over the past 7 days, without the last hour, so
  that a flood never becomes its own baseline. Only samples where you reported the counter count. So
  omit a counter that you can't read: `0.0` teaches the baseline that the port is quiet.
- **Discards** never raise, hold, or clear a canary.
- **Warm-up:** while the counter's first sample is younger than `warmup_h`, the port is judged
  against `floor` alone.
- **Raise:** the rate is at least `floor`, and at least `multiplier` times the effective baseline.
  That's the larger of the baseline and `floor ÷ multiplier`, so a port whose baseline is zero still
  needs `floor`.
- **Clear:** an alert that was announced holds until the rate falls below `clear` times the
  effective baseline, which is 5 per second on a quiet port. One that is still pending must meet the
  raise bar again on every poll.
- **Two looks:** the alert needs `for` polls that each judged a newer sample. If your source
  refreshes its figures less often than patchbay polls, record a sample only when the figures are
  new: the same reading stored twice counts as two looks.
