# Keep monitoring through a DNS outage

If your DNS server is behind the part of the network that fails, monitoring can't
resolve names, and your whole site looks down. patchbay prevents that: it *pins*
each LibreNMS device to its IP address while DNS works, so LibreNMS keeps
checking it by address. patchbay also remembers the addresses of its own data
sources.

## What you have to do

For most installs, nothing. Pinning is on once LibreNMS is a data source. It
needs only LibreNMS and DNS. Act only in these cases:

- **DHCP assigns your management addresses:** on **Settings**, under **Polling**,
  set **Pin LibreNMS devices to their DNS addresses** to **Follow DNS**.
- **You connected your own LibreNMS with a read-only token**, such as a **Global
  Read** user: LibreNMS refuses the pins, and patchbay raises a `librenms-pin`
  alert. Give the token's user the right to edit devices, then select **Sync
  all** on **Ops > LibreNMS pins**. Or set the mode to `off`.
- **A data source runs on another host:** enter its full name, such as
  `librenms.example.net`, not a short name.
- **You want config backups to work during an outage** and run your own Oxidized:
  give it each device's address, or add the names to its host with `extra_hosts:`.

Don't add `extra_hosts:` entries for your devices to the patchbay services. They
replace your DNS server's answers, so pins would follow them.

## Pin modes

A change applies at the next poll. In the [settings file](settings-file.md), the
setting is `librenms_pin_ips`.

| Mode | What patchbay does |
|---|---|
| **Once** (`once`, the default) | Pins each device that has no IP override to its DNS address. Never changes a pin by itself afterward |
| **Follow DNS** (`follow`) | Also updates the pins that patchbay set when DNS changes |
| **Off** (`off`) | Never writes to LibreNMS |

patchbay changes only the IP override (`overwrite_ip`) in LibreNMS. It never
changes a network device, and it doesn't pin a name that DNS doesn't answer for.
Turning the mode off leaves existing pins in place.

## Your own overrides

An IP override that you set, or that you changed after patchbay set it, is yours.
No poll and no **Sync all** changes it. An override that already matches DNS
counts as patchbay's, so `follow` updates it.

To keep patchbay away from a device, turn on **don't pin** for it on **Ops >
LibreNMS pins**. To remove a pin, turn that on first, then clear the override in
LibreNMS. Otherwise the next poll pins the device again.

One exception: when you [rename a device](devices.md) in the monitoring engine
that the stack runs, and it has no override, patchbay sets one to the device's
address on **Settings**.

## Check the pins

**Ops > LibreNMS pins** lists each device with its DNS address, override, who set
it, and its status:

| Status | Meaning and what to do |
|---|---|
| `pinned`, `pinned this poll` | Nothing to do |
| `not pinned` | No pin yet, or a pin that's due to follow DNS. The next poll or a Sync sets it |
| `differs from DNS` | The override doesn't match DNS and won't change by itself. **Sync** it if DNS is right. If the override is right, turn on **don't pin** |
| `no DNS answer` | Fix the device's DNS record, or turn on **don't pin** |
| `monitored by address` | No pin needed |
| `don't pin` | You excluded it |
| `write refused` | The token can't edit devices. See above. patchbay retries once a day, and a Sync retries at once |
| `write failed` | LibreNMS returned an error or didn't answer. Check LibreNMS |

- **Sync all** pins unpinned devices and fixes pins that patchbay set. It leaves
  your overrides alone.
- A device's **Sync** pins that one device, **even over an override you set**.

Both show the changes and ask you to confirm. During a poll they write nothing,
so try again afterward.

**Drift** also lists pins that need a look, including a device whose DNS and IPAM
addresses disagree. Only DNS decides the pin.

## Pin from the command line

```sh
docker compose exec poller patchbay pin-ips                # show the plan; changes nothing
docker compose exec poller patchbay pin-ips --device sw1   # one device
docker compose exec poller patchbay pin-ips --apply        # write what Sync all would
```

`--apply` writes nothing while the mode is `off` or a poll is running.

## How patchbay reaches its data sources

When DNS doesn't answer for a data source's name, patchbay connects to the last
address it resolved, even after a restart. It still checks the certificate
against the name. **Ops** shows which sources it reached that way.

If patchbay never resolved the name, it can use the address that IPAM records for
that exact name, only over HTTPS with certificate checks on.

Only data sources get this fallback. Alert webhooks, single sign-on, and **Test
connection** need working DNS.

Oxidized resolves device names itself, so its backups can fail until DNS returns.
The backup engine that the stack runs gets addresses from patchbay and isn't
affected.
