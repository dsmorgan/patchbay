# Alerts and notifications

patchbay checks your network at every poll and lists what's wrong on **Alerts**.
To hear about it elsewhere, add a *transport*, which is a webhook: an Uptime Kuma
push monitor or any URL that accepts JSON.

## Send alerts to Uptime Kuma

1. In Uptime Kuma, select **Add New Monitor**, and set **Monitor Type** to
   **Push**.
2. Set **Heartbeat Interval** to at least twice the poll cycle. patchbay pushes
   once per poll, so `600` suits the default 300 seconds between polls.
3. Choose who Kuma notifies, save the monitor, and copy the **Push URL**.
4. In patchbay, open **Alerts > Transports > Add a transport**. Enter a name,
   choose **Uptime Kuma push monitor**, paste the URL, and select **Add**.
5. Select **Test**. The last result starts with `test: HTTP 200`, and Kuma
   records a heartbeat whose message starts with `patchbay test:`.

The monitor is down while any active alert on its route is at or above the
route's severity, and its message names the worst one. It also goes down if
patchbay stops polling, because the pushes stop.

Kuma doesn't get one-time events, such as a failed snapshot or a changed config.
To hear about those, add a webhook.

To page for some rules and only record others, add two push monitors as two
transports, and choose one for each rule under **Routes**. A rule goes to one
transport only.

## Send alerts to a webhook

Add a transport and choose **generic webhook (JSON POST)**, for n8n, Home
Assistant, or your own script. patchbay sends one request when an alert raises,
escalates, reminds, or clears, and for each one-time event.

The body has these fields: `source`, `event` (`raise`, `escalate`, `remind`,
`clear`, `event`, or `test`), `transport`, `key`, `rule`, `category`,
`severity`, `text`, `href`, `url`, `raised_at`, `firing_s`, `sent_at`, and
`detail`. `severity` is `crit`, `warn`, or `info`. `raised_at` and `sent_at` are
Unix times in seconds.

The URL of a transport is a credential. patchbay encrypts it with
[the key file](backup.md), shows only the scheme and host after you save it, and
keeps it out of logs and snapshots. To change it, paste a new one in the
transport's **Edit** form.

## Choose what goes where

A route is a transport and the lowest severity that it gets. The first transport
you add becomes the default route, for warnings and above.
On **Alerts > Transports**, under **Routes**, you can change the default, send
one rule to another transport, or route it nowhere. Set **link base** to the
address your browser uses for patchbay, so that messages carry full links. Then
select **Save routes**.

A clear goes to every transport that got the alert, even if you changed the
route since.

## Alert rules

| Rule | Severity | Alerts when |
|---|---|---|
| `device-down` | Critical | A switch, AP, firewall, router, or hypervisor is down, or not reported for 2 hours |
| `link-down` | Warning | A port on a known cable is down while its device is up |
| `gateway-degraded` | Critical or warning | A gateway is down (critical), or loses more than 5% of packets (warning) |
| `expected-tunnel-missing` | Warning | A VPN tunnel that you declared is absent, not up, or not reported for 2 hours |
| `port-canary` | Warning | A port's error rate is at least 100 times its usual rate, and at least 50 per second, for 2 polls |
| `stale-source` | Warning | A data source hasn't answered for 15 minutes. It takes the severity of any device alerts it holds back |
| `engine-empty` | Warning | A monitoring or config backup engine that the stack runs lists no devices, though **Settings** has some |
| `ipam-drift` | Warning | IPAM and the network disagree |
| `librenms-pin` | Warning | A [LibreNMS pin](dns-outage.md) needs your attention |
| `snapshot-failed` | Warning | A [snapshot](snapshots.md) failed or wasn't delivered. One-time event |
| `transport-failing` | Warning | A transport failed on 3 polls in a row |
| `slow-link` | Critical or warning | A link runs at 100M or slower. Not sent by default |
| `config-changed` | Info | The config of an OPNsense firewall, or of a device that a plugin reports, changed. Not for Oxidized backups. One-time event, not sent by default |
| `chosen-role-missing` | Warning | A device role that you set names no device. Not sent by default |

A one-time event stays on the **Active** tab for 24 hours. While a device is
down, patchbay holds back the alerts about its cables, ports, and tunnels, so one
dead switch is one alert.

## Change a rule

On **Alerts > Rules**, each rule has an enable checkbox, a severity, and its own
limits, such as **device roles to watch** or **warn above this packet loss (%)**.
Select **Save**. Changes apply at the next poll.

- **polls in a row before alerting:** raise it to ignore short blips.
- **remind every (minutes, 0 = never):** repeats the message to a webhook while
  the alert stays active. A Kuma monitor stays down without reminders.

A disabled rule shows nowhere.

## Declare the VPN tunnels you expect

`expected-tunnel-missing` watches only the tunnels that you list. On
**Alerts > Tunnels**, enter the device, type, and name, and select **Add**. Never
enter keys. If a tunnel is often idle, set **count an idle tunnel as down** to no
on the rule.

## Monitor your gateways

`gateway-degraded` covers only the gateways that your firewall monitors. Others
show as "not monitored" on **Overview** and raise nothing. To monitor one, edit
it in OPNsense (**System > Gateways > Configuration**) or pfSense (**System >
Routing > Gateways**), and clear **Disable Gateway Monitoring**. OPNsense selects
that checkbox on a gateway you add.

A gateway that you mark as down in the firewall shows as "forced down" and raises
no alert. A pfSense WireGuard tunnel also needs monitoring, with a **Monitor IP**
at the far end, or it shows as "not monitored".

## Silence an alert

On the **Active** tab, select **Silence** beside an alert. Choose whether it
covers that alert, a device, a port, or a category, and for how long: 1 hour to
30 days, or permanent. The default is 24 hours.

A silenced alert moves to the **Silenced** tab, sends nothing, and no longer holds
a Kuma monitor down. If the problem
remains when the silence ends, it raises again. To end a silence early, use the
**Silences** tab.

If you removed a cable on purpose, select **Retire cable** on its alert. For a
cable that you declared, [delete the declaration](declarations.md) instead.
Otherwise a cable between switches, APs, firewalls, routers, or hypervisors
alerts for up to 30 days.

The **History** tab keeps 90 days of events, including each delivery.

## When delivery fails

The transport's **last result** shows the error. patchbay waits 5 seconds for
each request and doesn't follow redirects, so use the final URL. It retries a
failed webhook message at the next poll. A disabled transport gets no new alerts.
It keeps messages that were already waiting, and sends them when you enable it.

## Detect a stopped patchbay

If the poller stops, no alerts are raised. A Kuma push monitor notices when
the heartbeats stop. Without one, watch `/healthz`, which needs no sign-in:

| Response | Meaning |
|---|---|
| `200 ok` | The last poll finished within 3 poll intervals (15 minutes by default) |
| `503 stale` | No poll has finished for longer |

Before the first poll, a new install answers `200` for that long after it starts.

In Uptime Kuma, add an **HTTP(s)** monitor for
`http://<patchbay host>:8113/healthz`, with a heartbeat interval of 60 seconds.
With HTTPS or a reverse proxy, use the address that your browser uses, followed by
`/healthz`.
If you restrict [allowed hosts](https.md#limit-the-names-that-patchbay-answers-to), the monitor's address must be on the
list. An install with no data source never polls, so it reports `stale`.

`/healthz` says that polling works, not that your sources answer. The
`stale-source` rule covers that. Docker marks the web container `unhealthy` when
polling stops, but doesn't restart it.
