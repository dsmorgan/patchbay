"""The key file, and what is encrypted with it (ADR-0005 rule 6).

The sources' credentials, the config backup logins' passwords, the SNMP
credentials' secrets (#354), and the alert webhook URLs are stored
encrypted. The key is a file beside the database, which `patchbay backup`
doesn't copy, so a stolen backup doesn't reveal them. It is no protection
from someone who can
read the data directory.

Three rules:

- A key is created only where there is no file, and only by `create`, which
  its callers run under the database's write lock. A file that is there but
  can't be used is never replaced. The one exception is a restore on the
  setup page (#360, `replace_key`): it replaces the whole install, the
  database with the key file that opens it.
- Nothing here removes or rewrites what it can't decrypt.
- A `KeyProblem` says what to do about the file. It never holds a secret.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
from typing import Any, Mapping

from cryptography.fernet import Fernet, InvalidToken

# what marks a stored value as encrypted: a webhook URL from before 0.30
# starts with http
SEALED = "sealed:"


class KeyProblem(Exception):
    """Something can't be encrypted or decrypted. The text is a sentence for
    the operator."""


def key_file(env: Mapping[str, str]) -> str:
    """PATCHBAY_KEY_FILE, or patchbay.key beside the database."""
    return env.get("PATCHBAY_KEY_FILE") or os.path.join(
        os.path.dirname(env.get("PATCHBAY_DB") or "patchbay.db"), "patchbay.key")


def is_sealed(stored: Any) -> bool:
    return isinstance(stored, str) and stored.startswith(SEALED)


def holds_sealed(conn: sqlite3.Connection) -> bool:
    """Whether anything in the database needs the key it was saved with. The
    tables may be missing: a dry run doesn't upgrade the database."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return any(table in tables and conn.execute(query).fetchone() for table, query in (
        ("source_credentials", "SELECT 1 FROM source_credentials"),
        ("login_secrets", "SELECT 1 FROM login_secrets"),
        ("snmp_secrets", "SELECT 1 FROM snmp_secrets"),
        ("alert_transports", f"SELECT 1 FROM alert_transports WHERE url LIKE '{SEALED}%'")))


class Vault:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.path = key_file(env)

    def exists(self) -> bool:
        return os.path.lexists(self.path)

    def _fernet(self) -> Fernet:
        try:
            with open(self.path, "rb") as f:
                raw = f.read(1000)
        except FileNotFoundError:
            raise KeyProblem(f"The key file {self.path} is missing.") from None
        except OSError as e:
            raise KeyProblem(f"patchbay can't read the key file {self.path}: "
                             f"{e.strerror}.") from None
        try:
            return Fernet(raw.strip())
        except ValueError:
            raise KeyProblem(f"{self.path} isn't a patchbay key file, or it's damaged. To use "
                             "another path, set PATCHBAY_KEY_FILE.") from None

    def check(self, *, creatable: bool = False) -> None:
        """Raise KeyProblem unless the key file can be used, or with
        `creatable`, could be made."""
        if not creatable or self.exists():
            self._fernet()
        elif not os.access(os.path.dirname(self.path) or ".", os.W_OK | os.X_OK):
            raise KeyProblem(f"patchbay can't create the key file {self.path}.")

    def create(self) -> None:
        """Make the key file if there is none, owner-only. It appears whole or
        not at all, and is on disk before anything encrypted with it is."""
        if self.exists():
            return
        tmp = f"{self.path}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(Fernet.generate_key() + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
                try:
                    os.link(tmp, self.path)         # fails if another one got there first
                except FileExistsError:
                    pass
                except OSError:                     # a filesystem without hard links
                    if not self.exists():
                        os.rename(tmp, self.path)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
            with contextlib.suppress(OSError):      # not every filesystem can
                folder = os.open(os.path.dirname(self.path) or ".", os.O_RDONLY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        except OSError as e:
            raise KeyProblem(f"patchbay can't create the key file {self.path}: "
                             f"{e.strerror}.") from None

    def seal(self, purpose: list[str | None], value: Any) -> str:
        """`value` encrypted. `open` gives it back only for the same purpose,
        so a credential can't be decrypted for another source or address."""
        return SEALED + self._fernet().encrypt(
            json.dumps([purpose, value]).encode()).decode("ascii")

    def open(self, purpose: list[str | None], stored: str) -> Any:
        fernet = self._fernet()
        try:
            was_for, value = json.loads(fernet.decrypt(stored.removeprefix(SEALED)))
        except (InvalidToken, ValueError, TypeError):
            raise KeyProblem(f"The key in {self.path} isn't the one that encrypted "
                             "it.") from None
        if was_for != purpose:
            raise KeyProblem("The saved credential is for another address.")
        return value

    def reveal(self, stored: str) -> tuple[Any, Any]:
        """`stored` decrypted, with the purpose it was encrypted for, which the
        caller checks: a login's password goes to the devices it was saved
        for, and to fewer after one leaves (settings_store.open_login)."""
        fernet = self._fernet()
        try:
            was_for, value = json.loads(fernet.decrypt(stored.removeprefix(SEALED)))
        except (InvalidToken, ValueError, TypeError):
            raise KeyProblem(f"The key in {self.path} isn't the one that encrypted "
                             "it.") from None
        return was_for, value


def parse_key(raw: bytes) -> bytes:
    """The key in a key file's bytes, as `create` writes it, or KeyProblem."""
    key = raw.strip()
    try:
        Fernet(key)
    except (ValueError, TypeError):
        raise KeyProblem("That isn't a patchbay key file, or it's damaged.") from None
    return key


def readable(conn: sqlite3.Connection, key: bytes | None) -> tuple[int, int]:
    """How many of the database's encrypted values `key` opens, and how many
    there are. Reads only; the tables may be missing."""
    fernet = Fernet(key) if key is not None else None
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    opened = total = 0
    for table, query in (
            ("source_credentials", "SELECT sealed FROM source_credentials"),
            ("login_secrets", "SELECT sealed FROM login_secrets"),
            ("snmp_secrets", "SELECT sealed FROM snmp_secrets"),
            ("alert_transports", f"SELECT url FROM alert_transports WHERE url LIKE '{SEALED}%'")):
        if table not in tables:
            continue
        for (stored,) in conn.execute(query):
            total += 1
            if fernet is None or not isinstance(stored, str):
                continue
            try:
                fernet.decrypt(stored.removeprefix(SEALED))
                opened += 1
            except InvalidToken:
                pass
    return opened, total


def replace_key(path: str, data: bytes, *, check: bool = True) -> None:
    """Put `data` in the key file at `path`, owner-only and whole: a new file
    renamed over the old one, then the folder synced. Only the setup page's
    restore calls it (#360). With `check`, `data` must be a key, and the file
    gets it as `create` writes one. Raises OSError, or KeyProblem."""
    if check:
        data = parse_key(data) + b"\n"
    folder = os.path.dirname(os.path.abspath(path))
    tmp = f"{path}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)    # whatever the umask did
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):      # not every filesystem can
        dirfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)


class Scratch(Vault):
    """A vault with a key of its own that is never saved, to work out what a
    change would do."""

    def __init__(self) -> None:
        self.path, self._key = "", Fernet(Fernet.generate_key())

    def _fernet(self) -> Fernet:
        return self._key


# --- webhook URLs ---------------------------------------------------------------

WEBHOOK = ["webhook"]
CLEANUP = "encrypt_cleanup"     # the app_state row: old copies may be in free pages


def protect_webhooks(conn: sqlite3.Connection, env: Mapping[str, str]) -> None:
    """Make the key file on the first start, and encrypt the webhook URLs that
    an earlier release stored as text. Raises KeyProblem with the URLs left as
    they are: alerts still go out. The caller has run db.init."""
    vault = Vault(env)
    plain = "SELECT id, url FROM alert_transports WHERE url NOT LIKE ?"
    if not conn.execute(plain, (SEALED + "%",)).fetchone() and (
            vault.exists() or holds_sealed(conn)):
        return
    conn.commit()
    conn.execute("PRAGMA secure_delete = ON")   # zeros what the update frees
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not holds_sealed(conn):
            vault.create()
        rows = conn.execute(plain, (SEALED + "%",)).fetchall()
        conn.executemany("UPDATE alert_transports SET url = ? WHERE id = ?",
                         [(vault.seal(WEBHOOK, url), tid) for tid, url in rows])
        if rows:
            conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, '1')",
                         (CLEANUP,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def clean_up(conn: sqlite3.Connection) -> None:
    """Rewrite the database once after encrypting its webhook URLs: a page
    that an earlier edit freed can still hold one as text. Raises
    sqlite3.Error when it can't, and the next start tries again."""
    if not conn.execute("SELECT 1 FROM app_state WHERE key = ?", (CLEANUP,)).fetchone():
        return
    conn.commit()
    conn.execute("VACUUM")
    # in WAL mode the old pages stay in both files until a full checkpoint
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise sqlite3.OperationalError("the database is in use")
    conn.execute("DELETE FROM app_state WHERE key = ?", (CLEANUP,))
    conn.commit()


def webhook_url(env: Mapping[str, str], stored: str) -> str:
    """A stored webhook URL as text, or KeyProblem."""
    return Vault(env).open(WEBHOOK, stored) if is_sealed(stored) else stored


def locked_webhooks(conn: sqlite3.Connection, env: Mapping[str, str]) -> dict[str, str]:
    """The webhooks whose URL can't be decrypted, each with why."""
    out = {}
    for name, url in conn.execute("SELECT name, url FROM alert_transports ORDER BY id"):
        try:
            webhook_url(env, url)
        except KeyProblem as e:
            out[name] = str(e)
    return out
