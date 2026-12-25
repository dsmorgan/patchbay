<?php
// patchbay-monitor (#415): changes the secret of an SNMP credential for the
// devices that use it, for `patchbay-setup rotate-snmp`, through LibreNMS's
// own models: each device keeps its id, and with it its graphs, ports, event
// log, and alert history.
//
// stdin:  patchbay's request, format 1: the credential's name, the devices
//         that use it, and the new secret, as setup.sh read and checked it
//         from the one descriptor it opened; the script never opens the file
// argv:   the request's nonce, which the request on stdin must carry
// stdout: two lines: "done" or "failed", then what happened, in this
//         script's own words and the devices' names
//
// It never prints a secret, or an error's text, which can quote one: only an
// exception's class. It runs as the engine's own user, as lnms does.
//
// First it checks each device that the engine has over SNMP with the new
// secret. Only when every one of them gives a valid answer does it change
// anything: for all of them, in one transaction. A device keeps its own
// secret row when no other device uses that row; one that shares its row with
// a device that isn't in the request, or with the engine's default
// credentials, moves to a new row, so nothing outside the request changes. A
// device that already has the new secret needs no check: a run that a stop cut
// off after its commit ends as done the next time.
//
// A request with `assign` in place of `snmp` (#748) gives its one device
// another of patchbay's credentials, which can be of another version. The
// steps are the same, but nothing is sent when the engine polls the device at
// another address than the request's `address`, which the form showed. The
// engine's API can change a device's credential too (PATCH /devices), but
// without a check, so a wrong one would stop the graphs.
ini_set('display_errors', '0');
error_reporting(0);

const MOST_BYTES = 262144;

function answer(string $result, string $text): never
{
    echo $result, "\n", preg_replace('/[\r\n]+/', ' ', $text), "\n";
    exit($result === 'done' ? 0 : 1);
}

function short(Throwable $e): string
{
    $name = get_class($e);
    $at = strrpos($name, '\\');

    return $at === false ? $name : substr($name, $at + 1);
}

// printable text of at most $most characters, as patchbay checks it
function text(mixed $v, int $most, int $least = 1): bool
{
    return is_string($v) && preg_match('/^[^\p{C}\p{Zl}\p{Zp}]+$/u', $v) === 1
        && mb_strlen($v, 'UTF-8') >= $least && mb_strlen($v, 'UTF-8') <= $most;
}

function key_of(mixed $name): string
{
    return is_string($name) ? strtolower(rtrim(trim($name), '.')) : '';
}

// one address in two spellings, such as IPv6 with its zeros written out; a name
// is never an address, whatever it resolves to
function same_address(mixed $a, mixed $b): bool
{
    foreach ([$a, $b] as $v) {
        if (! is_string($v) || filter_var($v, FILTER_VALIDATE_IP) === false) {
            return false;
        }
    }

    return inet_pton($a) === inet_pton($b);
}

function names(array $names): string
{
    $shown = array_slice($names, 0, 10);
    $more = count($names) - count($shown);

    return implode(', ', $shown) . ($more > 0 ? " and $more more" : '');
}

$nonce = $argv[1] ?? '';
$raw = stream_get_contents(STDIN, MOST_BYTES + 1);
if (! is_string($raw) || strlen($raw) > MOST_BYTES || preg_match('/^[0-9a-f]{32}$/', $nonce) !== 1) {
    answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
}
$request = json_decode($raw, true, 8);
$assign = is_array($request) && array_key_exists('assign', $request);
$snmp = is_array($request) ? ($request[$assign ? 'assign' : 'snmp'] ?? null) : null;
$devices = is_array($request) ? ($request['devices'] ?? null) : null;
if (! is_array($request) || ($request['format'] ?? null) !== 1 || ($request['rotate'] ?? null) !== 'monitor-snmp'
        || ! text($request['credential'] ?? null, 64) || ! is_array($snmp) || ! is_array($devices)
        || ! array_is_list($devices) || count($devices) === 0 || count($devices) > 5000
        || ($request['nonce'] ?? null) !== $nonce
        || ($assign && (array_key_exists('snmp', $request) || count($devices) !== 1
            || ! same_address($request['address'] ?? null, $request['address'] ?? null)))) {
    answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
}
foreach ($devices as $name) {
    if (! text($name, 253) || preg_match('/\s/', $name)) {
        answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
    }
}
$credential = $request['credential'];
$version = $snmp['version'] ?? null;
if ($version === 'v2c') {
    if (! text($snmp['community'] ?? null, 128)) {
        answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
    }
} elseif ($version === 'v3') {
    $parts = ['noAuthNoPriv' => [], 'authNoPriv' => ['auth'], 'authPriv' => ['auth', 'privacy']][$snmp['level'] ?? ''] ?? null;
    if ($parts === null || ! text($snmp['user'] ?? null, 128)) {
        answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
    }
    foreach ($parts as $part) {
        if (! text($snmp[$part . '_protocol'] ?? null, 16) || ! text($snmp[$part . '_password'] ?? null, 128, 8)) {
            answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
        }
    }
} else {
    answer('failed', "The engine couldn't read patchbay's request. Nothing changed.");
}

// the engine's own code, as its command line loads it
$init_modules = [];
try {
    require '/opt/librenms/includes/init.php';
} catch (Throwable $e) {
    answer('failed', "The engine couldn't load its own code (" . short($e) . '). Nothing changed.');
}
ini_set('display_errors', '0');
error_reporting(0);

use App\Facades\LibrenmsConfig;
use App\Models\Device;
use App\Models\DevicePollingMethod;
use App\Models\Secret;
use Illuminate\Support\Facades\DB;
use LibreNMS\Enum\PollingMethodType;
use LibreNMS\Enum\SecretType;
use LibreNMS\Polling\Method\PollingMethodRegistry;
use LibreNMS\Polling\Secrets\Data\SnmpCommunitySecretData;
use LibreNMS\Polling\Secrets\Data\SnmpV3SecretData;
use LibreNMS\Polling\Secrets\Definitions\SnmpV3SecretDefinition;

try {
    // the secret as the engine's add makes it from the same fields
    // (LegacyDeviceCreator): what patchbay sends for a device it adds
    if ($version === 'v2c') {
        $type = SecretType::SnmpCommunity;
        $data = (new SnmpCommunitySecretData($snmp['community']))->toArray();
    } else {
        $type = SecretType::SnmpV3;
        $data = (new SnmpV3SecretData(
            authname: $snmp['user'],
            authlevel: $snmp['level'],
            authpass: $snmp['auth_password'] ?? null,
            authalgo: ($snmp['auth_protocol'] ?? null) ?: SnmpV3SecretDefinition::DEFAULT_AUTHALGO,
            cryptoalgo: ($snmp['privacy_protocol'] ?? null) ?: SnmpV3SecretDefinition::DEFAULT_CRYPTOALGO,
            cryptopass: $snmp['privacy_password'] ?? null,
        ))->toArray();
    }
    ksort($data);
    $same = function (?Secret $secret) use ($type, $data): bool {
        if ($secret === null || $secret->secret_type !== $type) {
            return false;
        }
        $have = $secret->data;
        ksort($have);

        return $have === $data;
    };

    $method = app(PollingMethodRegistry::class)->get(PollingMethodType::Snmp);
    $found = [];      // method by device name
    $absent = [];
    $done = [];       // already have the new secret
    foreach ($devices as $name) {
        // a hostname as patchbay compares it: case and a trailing dot ignored
        $bare = rtrim($name, '.');
        $matches = Device::whereIn('hostname', [$bare, "$bare."])->get()
            ->filter(fn ($d) => key_of($d->hostname) === key_of($name))->values();
        if ($matches->count() > 1) {
            answer('failed', "The engine has $name more than once, so it changed nothing.");
        }
        $device = $matches->first();
        if ($device === null) {
            if ($assign) {
                answer('failed', "The engine doesn't have $name, so there was nothing to change. patchbay adds "
                    . 'a missing device at the next poll. If the engine refuses it with its present '
                    . 'credential, delete it on Settings and add it again.');
            }
            $absent[] = $name;
            continue;
        }
        $dpm = DevicePollingMethod::with('secret')->where('device_id', $device->device_id)
            ->where('method_type', PollingMethodType::Snmp->value)->first();
        if ($dpm === null) {
            answer('failed', "$name has no SNMP in the engine, so the engine changed nothing.");
        }
        if (! $assign && $dpm->secret !== null && $dpm->secret->secret_type !== $type) {
            answer('failed', "$name uses another kind of SNMP credential in the engine, so the engine changed nothing.");
        }
        if ($same($dpm->secret)) {
            $done[] = $name;
            continue;
        }
        if ($assign && ! same_address($device->pollerTarget(), $request['address'])) {
            if (! $device->overwrite_ip && filter_var($bare, FILTER_VALIDATE_IP) === false) {
                answer('failed', "$name has no IP override in the engine, so the engine polls it at the address that "
                    . "its name has in DNS, which can be another one than $request[address], the one on Settings. The "
                    . "engine sent nothing and changed nothing. Set the device's IP override in the engine to "
                    . "$request[address], or delete the device on Settings and add it again.");
            }
            answer('failed', "The engine polls $name at another address than $request[address], the one on Settings, "
                . "so it sent nothing and changed nothing. Check the device's IP override in the engine, or delete "
                . 'the device on Settings and add it again.');
        }
        if ($assign && $version === 'v2c' && ($dpm->settings['version'] ?? null) === 'v1') {
            // set by hand for the credential before: patchbay's are never v1
            $dpm->settings = [...$dpm->settings, 'version' => 'v2c'];
        }
        $found[$name] = [$device, $dpm];
    }

    // every device gives a valid answer with the new secret before anything changes
    $silent = [];
    $refused = [];    // answered, but only with an error, or with nothing
    foreach ($found as $name => [$device, $dpm]) {
        $candidate = $dpm->replicate();
        $candidate->setRelation('secret', new Secret(['secret_type' => $type, 'description' => $credential, 'data' => $data]));
        try {
            $probe = $method->probe($device, $method->config($device, $candidate));
            $ok = $probe->isSuccess();
        } catch (Throwable $e) {
            $ok = false;
        }
        if (! $ok) {
            $silent[] = $name;
            continue;
        }
        // the engine takes an SNMP error, such as authorizationError, as an
        // answer: with such a credential, the device's graphs would stop
        if ($probe->stat('response')?->isValid() !== true) {
            $refused[] = $name;
        }
    }
    if ($silent || $refused) {
        $with = $assign ? "the credential $credential" : 'the new secret';
        $said = $silent ? names($silent) . " didn't answer over SNMP with $with. " : '';
        if ($refused) {
            $said .= names($refused) . " answered over SNMP with $with, but only with an error, or with nothing: "
                . 'check what the credential may read there. ';
        }
        answer('failed', $said . 'Nothing changed: the engine kept the ' . ($assign ? 'present one.' : 'old one for every device.'));
    }

    if ($found) {
        $defaults = array_map('intval', (array) LibrenmsConfig::get('snmp.default_credentials', []));
        $ids = array_map(fn ($pair) => $pair[1]->id, array_values($found));
        $changed = DB::transaction(function () use ($found, $ids, $defaults, $type, $data, $credential, $assign): bool {
            // the check takes a while: a device can be deleted meanwhile
            if (DevicePollingMethod::whereIn('id', $ids)->lockForUpdate()->get()->count() !== count($ids)) {
                return false;
            }
            $bySecret = [];
            foreach ($found as [$device, $dpm]) {
                $bySecret[$dpm->secret_id ?? 0][] = $dpm;
            }
            foreach ($bySecret as $secretId => $methods) {
                $secret = $secretId ? Secret::lockForUpdate()->find($secretId) : null;
                $others = $secret === null ? 1 : DevicePollingMethod::where('secret_id', $secretId)
                    ->whereNotIn('id', $ids)->count();
                if ($secret !== null && $others === 0 && ! in_array((int) $secretId, $defaults, true)) {
                    // only these devices use it: the row itself changes
                    $secret->secret_type = $type;
                    $secret->data = $data;
                    $secret->save();
                    foreach ($methods as $dpm) {
                        $dpm->save();
                    }
                    continue;
                }
                // shared with a device outside the request, or with the
                // default credentials, or none at all: a row of their own
                $own = new Secret([
                    'secret_type' => $type,
                    // a device's own row has the device's name, as the engine's add gives it
                    'description' => Secret::uniqueDescription('SNMP ' . ($assign ? array_key_first($found) : $credential)),
                    'data' => $data,
                ]);
                $own->save();
                foreach ($methods as $dpm) {
                    $dpm->secret_id = $own->id;
                    $dpm->save();
                }
            }

            return true;
        }, 3);   // the pollers keep running: try again after a deadlock
        if (! $changed) {
            answer('failed', 'A device was deleted from the engine meanwhile, so the engine changed nothing.');
        }
    }
} catch (Throwable $e) {
    answer('failed', 'The engine couldn\'t change it (' . short($e) . '). Nothing changed.');
}

if ($assign) {
    answer('done', "$devices[0] uses the SNMP credential $credential now.");
}
$changed = count($found) + count($done);
$said = $changed === 1 ? 'Changed it for 1 device.' : "Changed it for $changed devices.";
if ($absent) {
    $said .= ' The engine doesn\'t have ' . names($absent) . '.';
}
answer('done', $said);
