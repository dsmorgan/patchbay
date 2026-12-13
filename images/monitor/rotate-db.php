<?php
// patchbay-monitor (#353): changes the engine's own database password, for
// `patchbay-setup rotate-db`. The connection that makes the change stays open
// until a new connection with the new password works, so that a failed check
// can set the old password back on it.
//
// stdin:  the old password, then the new one, one a line
// stdout: one word: changed, reverted, unreverted, "refused <code>", or
//         "unreachable <code>"
//
// It never prints a password or an error's text, which can quote SQL: only a
// database error's number. The connection comes from the same DB_* variables
// that upstream's scripts read.
ini_set('display_errors', '0');
error_reporting(0);

// the account's stored form of a password (mysql_native_password), so the
// statement that the server sees, and may log, holds no plaintext
function stored(string $password): string
{
    return '*' . strtoupper(sha1(sha1($password, true)));
}

function code(Throwable $e): string
{
    $info = $e instanceof PDOException ? $e->errorInfo : null;
    if (is_array($info) && isset($info[1]) && is_int($info[1])) {
        return (string) $info[1];
    }
    return preg_replace('/[^0-9A-Z]/', '', (string) $e->getCode()) ?: '0';
}

$old = rtrim((string) fgets(STDIN), "\r\n");
$new = rtrim((string) fgets(STDIN), "\r\n");
if ($old === '' || !preg_match('/^[0-9a-f]{32}$/', $new)) {
    echo "refused input\n";
    exit(2);
}
$host = getenv('DB_HOST') ?: 'monitor-db';
$port = (int) (getenv('DB_PORT') ?: 3306);
$user = getenv('DB_USER') ?: 'librenms';
$name = getenv('DB_NAME') ?: 'librenms';
$dsn = "mysql:host=$host;port=$port;dbname=$name";
$options = [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_TIMEOUT => 10];

try {
    $db = new PDO($dsn, $user, $old, $options);
} catch (Throwable $e) {
    echo 'unreachable ', code($e), "\n";
    exit(1);
}
try {
    // the account the connection signed in as: the engine's own
    $db->exec('SET PASSWORD = ' . $db->quote(stored($new)));
} catch (Throwable $e) {
    echo 'refused ', code($e), "\n";
    exit(1);
}
for ($i = 0; $i < 5; $i++) {
    try {
        $check = new PDO($dsn, $user, $new, $options);
        $check->query('SELECT 1');
        $check = null;
        echo "changed\n";
        exit(0);
    } catch (Throwable $e) {
        sleep(1);
    }
}
try {
    $db->exec('SET PASSWORD = ' . $db->quote(stored($old)));
    echo "reverted\n";
} catch (Throwable $e) {
    echo "unreverted\n";
}
exit(1);
