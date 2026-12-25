"""A fake monitoring engine for tests/test_engine_setup.py: one script that
acts as `lnms`, `mariadb`, `curl`, `chown`, `stat`, `flock`, and `php`, by the name
its wrapper passes first, over a JSON state file named by $FAKE_ENGINE. It answers only
the commands and statements that images/monitor/setup.sh sends, and fails
loudly on anything else, so a new command in the script needs a fake here."""

import json
import os
import re
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_ENGINE"])


def load():
    return json.loads(STATE.read_text())


def save(s):
    # replace, never truncate and write: the test reads the file while a
    # command saves it, and must never see it empty or half written
    tmp = STATE.with_name(STATE.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(s))
    os.replace(tmp, STATE)


def call(s, *what):
    s["calls"].append(list(what))


def lnms(args):
    s = load()
    call(s, "lnms", *args)
    cmd = args[0]
    if s.get("fail") == cmd:
        # a failing command: say something, including a token-shaped line
        print("Exception: something broke 9|Leakedsecretleakedsecret0000")
        save(s)
        return 1
    # `slow` in the state, or in a file that a test writes while commands
    # are saving the state (a save of the state would lose the edit)
    marker = STATE.with_name("slow-command")
    if s.get("slow") == cmd or (marker.exists() and marker.read_text() == cmd):
        # a long-running command, for a stop that arrives while it runs
        save(s)
        import time
        time.sleep(2)
        s = load()
    if cmd == "config:set":
        rest = [a for a in args[1:] if not a.startswith("-")]
        assert len(rest) == 2, "a config:set without a value asks for confirmation"
        if s.get("fail_config") == rest[0]:
            print("Failed to set the setting")
            save(s)
            return 1
        s["config"][rest[0]] = rest[1]
    elif cmd == "config:clear":
        pass
    elif cmd == "user:add":
        name = args[1]
        opts = dict(zip(args[2::2], args[3::2]))
        uid = max([u["user_id"] for u in s["users"]] + [0]) + 1
        s["users"].append({"user_id": uid, "username": name, "descr": opts.get("-s", ""),
                           "auth_type": "mysql",
                           "role": opts.get("-r"), "password": opts.get("-p"),
                           "given_password": opts.get("-p"),
                           # the engine checks a new password against the public breach
                           # list unless the setting is false (its default is true)
                           "breach_checked": s["config"].get("password.uncompromised") != "false"})
        print(f"User {name} created")
    elif cmd == "api:token-create":
        user = next((u for u in s["users"] if u["username"] == args[1]), None)
        if user is None:
            print(f"User {args[1]} not found")
            save(s)
            return 1
        s["next"] += 1
        tid = s["next"]
        secret = f"Secret{tid:04d}" + "x" * 30
        s["tokens"].append({"id": tid, "uid": user["user_id"], "secret": secret,
                            "name": args[args.index("--name") + 1]})
        print("API token created\n")
        print(f"{tid}|{secret}" if not s.get("garbled") else "no token here")
        print("\nSave this token")
    elif cmd == "api:token-revoke":
        tid = int(args[2])
        user = next(u for u in s["users"] if u["username"] == args[1])
        keep = [t for t in s["tokens"] if not (t["id"] == tid and t["uid"] == user["user_id"])]
        if len(keep) == len(s["tokens"]):
            save(s)
            return 1
        s["tokens"] = keep
    else:
        raise SystemExit(f"fake lnms: unexpected command {args}")
    save(s)
    return 0


def mariadb(args):
    s = load()
    sql = sys.stdin.read().strip()
    assert not any(s["db_password"] in a for a in args), "the password is in the arguments"
    call(s, "sql", sql)
    save(s)
    if s.get("db") == "down":
        print("ERROR 2002 (HY000): Can't connect to server", file=sys.stderr)
        return 1
    # the password goes in MYSQL_PWD, and only the database's own works
    if os.environ.get("MYSQL_PWD") != s["db_password"]:
        print("ERROR 1045 (28000): Access denied for user 'librenms'", file=sys.stderr)
        return 1
    if sql == "select 1":
        print(1)
    elif m := re.fullmatch(r"select 1 from config where config_name = '(\w+)'", sql):
        if m[1] in s["config"]:
            print(1)
    elif m := re.fullmatch(r"select user_id, ifnull\(auth_type, ''\), ifnull\(descr, ''\) "
                           r"from users where username = '(\w+)'", sql):
        for u in s["users"]:
            if u["username"] == m[1]:
                print(f"{u['user_id']}\t{u.get('auth_type', 'mysql')}\t{u['descr']}")
    elif sql == "select ifnull(config_value, '') from config where config_name = 'password.uncompromised'":
        print(s["config"].get("password.uncompromised", ""))
    elif sql == "delete from config where config_name = 'password.uncompromised'":
        s["config"].pop("password.uncompromised", None)
        save(s)
    elif m := re.fullmatch(r"update users set password = null where user_id = (\d+) and username = 'patchbay' "
                           r"and auth_type = 'mysql' and descr = 'made by the patchbay stack'", sql):
        for u in s["users"]:
            if u["user_id"] == int(m[1]) and u["username"] == "patchbay" and u["descr"] == "made by the patchbay stack":
                u["password"] = None
        save(s)
    elif m := re.fullmatch(r"select tokenable_id from personal_access_tokens where id = (\d+)", sql):
        for t in s["tokens"]:
            if t["id"] == int(m[1]):
                print(t["uid"])
    elif m := re.fullmatch(r"select id from personal_access_tokens where tokenable_id = (\d+) "
                           r"and tokenable_type like '%User' and name = '(.+)'", sql):
        for t in s["tokens"]:
            if t["uid"] == int(m[1]) and t.get("name") == m[2]:
                print(t["id"])
    elif m := re.fullmatch(r"select id from personal_access_tokens where tokenable_id = (\d+) "
                           r"and tokenable_type like '%User' and id <> (\d+)", sql):
        for t in s["tokens"]:
            if t["uid"] == int(m[1]) and t["id"] != int(m[2]):
                print(t["id"])
    else:
        raise SystemExit(f"fake mariadb: unexpected statement {sql!r}")
    return 0


def curl(args):
    s = load()
    header = Path(args[args.index("-H") + 1].lstrip("@")).read_text()
    assert not any("Secret" in a for a in args), "the token is in curl's arguments"
    m = re.match(r"X-Auth-Token: (\d+)\|(\S+)", header)
    call(s, "curl", "token" if m else "none")
    save(s)
    api = s["api"]
    if api == "down":
        print("000", end="")
        return 7
    if not m:
        print("401", end="")
    elif api == "error":
        print("500", end="")
    else:
        ok = any(t["id"] == int(m[1]) and t["secret"] == m[2] for t in s["tokens"])
        print("200" if ok else "401", end="")
    return 0


def chown(args):
    s = load()
    if s.get("chown_fails"):
        return 1
    if args[0] == "-h":     # the requests folder's (#671)
        args = args[1:]
    owner, path = args
    s["owners"][str(os.stat(path).st_ino)] = owner.replace(":", " ")
    call(s, "chown", owner, Path(path).name)
    save(s)
    return 0


def stat(args):
    s = load()
    assert args[:2] == ["-c", "%u %g %a"], args
    st = os.stat(args[2])
    owner = s["owners"].get(str(st.st_ino), f"{st.st_uid} {st.st_gid}")
    print(f"{owner} {st.st_mode & 0o7777:o}")
    return 0


def flock(args):
    return 1 if load().get("locked") else 0


def php(args):
    """rotate-db.php: the old and the new password on stdin. `php` in the
    state picks what happens: refuse, revert, or a stop before or after the
    change (no output, as a killed process)."""
    s = load()
    if args and args[0].endswith("rotate-snmp.php"):
        return rotate_snmp(s, args)
    assert args and args[0].endswith("rotate-db.php"), args
    old = sys.stdin.readline().rstrip("\n")
    new = sys.stdin.readline().rstrip("\n")
    assert re.fullmatch(r"[0-9a-f]{32}", new), "the new password is 32 hex digits"
    call(s, "php", "rotate")
    mode = s.get("php")
    if s.get("db") == "down" or old != s["db_password"]:
        save(s)
        print("unreachable 1045")
        return 1
    if mode == "die-before":
        save(s)
        return 137
    if mode == "refuse":
        save(s)
        print("refused 1044")
        return 1
    s["db_password"] = new
    s["history"] = s.get("history", []) + [new]
    if mode == "die-after":
        save(s)
        return 137
    if mode == "revert":
        s["db_password"] = old
        save(s)
        print("reverted")
        return 1
    save(s)
    print("changed")
    return 0


def rotate_snmp(s, args):
    """rotate-snmp.php (#415): the request on stdin, its nonce in the
    arguments. Each device in
    `snmp_devices` has its `secret` and the secrets it `answers` to; the
    change happens only when every device that the engine has answers to
    the new one. `snmp_php` picks a stop: "die-before", or "die-after" the
    change (no output, as a killed process). With `assign` in place of `snmp`
    (#748), the one device gets another credential."""
    assert len(args) == 2, "the request goes on stdin, never in the arguments: only its nonce"
    assert os.environ.get("RUN_AS") == "librenms:librenms", "the script runs as the engine's user"
    raw = sys.stdin.read()
    assert raw.count("\n") == 1 and raw.endswith("\n"), "one line: the request that setup.sh checked"
    req = json.loads(raw)
    assert req["nonce"] == args[1], "the nonce in the arguments is the request's"
    call(s, "php", "rotate-snmp", req["nonce"])
    assign = "assign" in req
    assert ("snmp" in req) != assign and (not assign or len(req["devices"]) == 1)
    snmp = {k: v for k, v in req["assign" if assign else "snmp"].items()}
    mode = s.get("snmp_php")
    if mode == "die-before":
        save(s)
        return 137
    have = s.setdefault("snmp_devices", {})
    found = [n for n in req["devices"] if n in have]
    absent = [n for n in req["devices"] if n not in have]
    new = [n for n in found if have[n]["secret"] != snmp]
    if assign and new and have[new[0]].get("address", req["address"]) != req["address"]:
        save(s)
        print("failed")
        print(f"The engine polls {new[0]} at another address than {req['address']}.")
        return 1
    silent = [n for n in new if snmp not in have[n].get("answers", [])]
    if assign and (silent or absent):
        save(s)
        print("failed")
        print(f"{silent[0]} didn't answer over SNMP with the credential {req['credential']}, so the "
              "engine kept the present one." if silent else
              f"The engine doesn't have {absent[0]}, so there was nothing to change.")
        return 1
    if silent:
        save(s)
        print("failed")
        print(", ".join(silent) + " didn't answer over SNMP with the new secret, so the engine "
              "kept the old one for every device.")
        return 1
    for n in new:
        have[n]["secret"] = snmp
    save(s)
    if mode == "die-after":
        return 137
    print("done")
    if assign:
        print(f"{found[0]} uses the SNMP credential {req['credential']} now.")
        return 0
    print(f"Changed it for {len(found)} devices." + (f" The engine doesn't have {', '.join(absent)}."
                                                    if absent else ""))
    return 0


if __name__ == "__main__":
    # each fake on PATH is `exec python fake_engine.py <name> "$@"`
    sys.exit({"lnms": lnms, "mariadb": mariadb, "curl": curl, "chown": chown,
              "stat": stat, "flock": flock, "php": php}[sys.argv[1]](sys.argv[2:]))
