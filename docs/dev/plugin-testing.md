# Test a collector

How to test a collector without its source. This is part of the [plugin contract](../collectors.md).

1. Save an API answer as a JSON fixture, and **sanitize it**: made-up hostnames, RFC 5737 and RFC
   3849 addresses, and scrubbed serials. Never commit real site data
   ([CONTRIBUTING.md](../../CONTRIBUTING.md)).
1. Replace the HTTP layer with a stub that answers from the fixture.
1. Run `collect()` against an empty database, and check the rows, and not the internals.

To make an empty database, let patchbay create its tables:

```python
from patchbay import db

with db.connect(str(tmp_path / "patchbay.db")) as conn:
    db.init(conn)
    collector.collect(settings, conn)
```

Here, `settings` can be any object that has what your plugin uses of `values_for`, `verify_for`, and
`config_keep`. Only a test may read the tables, to check the result, and it can need a change with
any release.

To check that you fetch before you write, have the stub assert `not conn.in_transaction` on every
request, as `test_collectors_fetch_before_they_write` does.

These are worth copying:

- **In a plugin:** the [starter plugin's tests](../../examples/starter-plugin/tests/test_starter.py)
  use only commands. They set the plugin up with `patchbay settings import`, run `patchbay poll`,
  and read the result with `patchbay show`.
- **In this repository:** `tests/example_plugins.py` has a small plugin of each common kind, which
  use only what the contract describes and hold no SQL. `tests/` also has a fixture test for each
  built-in collector.
