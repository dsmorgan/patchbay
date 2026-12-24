"""What **Add a device**'s form sends to the engine (#673, device_form.py). Every
post here is a form that a page drew, filled in as a browser does it. Every
name and address is invented (RFC 5737/3849)."""

import random
import re

import pytest

from patchbay import name_lookup
from tests.page_forms import forms
from tests.test_devices import (  # noqa: F401
    SAME, V2C, V3, engine, form_credential, signed_in, stored)
from tests.test_name_lookup import DNS, dns, internet, seeded_page, tried  # noqa: F401

ADD, LOOK_UP = None, ("do", "lookup")
PATH = "/settings/devices/add"
QUESTION = "Which one is right?"


class Browser:
    """One person at the form: what the page shows, and what they do to it."""

    def __init__(self, client, page=None, row=None):
        self.client = client
        self.html = page or client.get("/settings/devices").text
        found = forms(self.html, PATH)
        self.form = found[-1] if row is None else next(
            f for f in found if "host" not in f.fields and f.fields["name"] == row)
        self.submits = 0

    def press(self, button=ADD, **changes):
        r = self.client.post(PATH, data=self.form.filled(button, **changes), headers=SAME)
        self.status, self.html = r.status_code, r.text
        self.submits += 1
        self.form = next(iter(forms(r.text, PATH)), None)
        return self

    def look_up(self, **changes):
        return self.press(LOOK_UP, **changes)

    def answer(self, value, **changes):
        return self.press(("use", value), **changes)

    @property
    def asks(self):
        return QUESTION in self.html

    def shows(self, *names):
        return tuple(self.form.fields.get(n, "") for n in names or ("host", "name", "address"))


@pytest.fixture()
def start(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    return lambda **kw: Browser(signed_in, **kw)


# --- the three that review found --------------------------------------------------------

def test_a_question_then_the_first_hostname_again_sends_nothing(engine, start):
    b = start().press(host="sw2")
    assert b.press(host="sw1.example.net", address="192.0.2.99").asks
    assert b.press(host="sw2").asks and tried(engine) == []
    assert b.shows("host", "address") == ("sw2", "192.0.2.99")
    b.answer("192.0.2.20").press()
    assert tried(engine) == [("sw2", "192.0.2.20")]


def test_look_up_then_add_without_an_answer_sends_nothing(engine, start):
    b = start().press(host="sw1.example.net")
    assert b.look_up(address="192.0.2.99").asks
    for _ in range(3):
        assert b.press().asks and tried(engine) == []
    b.answer("192.0.2.99").press()
    assert tried(engine) == [("sw1.example.net", "192.0.2.99")]


@pytest.mark.parametrize("row", [False, True])
def test_a_pick_and_a_typed_address_send_nothing_until_you_say_which(engine, signed_in, start, row):
    if row:
        b = Browser(signed_in, seeded_page(signed_in, "core1"), "core1")
        b.press(address="two.example.net")
    else:
        b = start().press(host="two.example.net")
    b.press(pick="192.0.2.31", address="192.0.2.99")
    for _ in range(3):
        assert b.asks and tried(engine) == []
        # still there, as you left it
        assert b.shows("pick", "address") == ("192.0.2.31", "192.0.2.99")
        b.press()
    assert b.form.answers() == {"192.0.2.31": "Use 192.0.2.31", "192.0.2.99": "Use 192.0.2.99"}
    b.answer("192.0.2.31")
    assert not b.asks and tried(engine) == [] and b.shows("address") == ("192.0.2.31",)
    b.press()
    assert tried(engine) == [("core1" if row else "two.example.net", "192.0.2.31")]


# --- ordinary use: no question, and no extra submit ------------------------------------

def test_an_edited_name_is_sent_at_once(engine, start):
    b = start().press(host="sw1.example.net").press(name="closet")
    assert tried(engine) == [("closet", "192.0.2.10")] and b.submits == 2


def test_an_edited_address_is_sent_at_once_with_or_without_a_name(engine, start):
    start().press(host="sw1.example.net").press(address="192.0.2.12")
    start().press(host="sw1.example.net").press(name="closet", address="192.0.2.13")
    assert tried(engine) == [("sw1.example.net", "192.0.2.12"), ("closet", "192.0.2.13")]


def test_a_pick_and_another_name_are_sent_at_once(engine, start):
    b = start().press(host="two.example.net").press(name="closet", pick="192.0.2.31")
    assert tried(engine) == [("closet", "192.0.2.31")] and b.submits == 2


def test_a_picked_address_is_the_pages_until_you_change_it(engine, start):
    engine.refuse = (400, "no")
    b = start().press(host="two.example.net").press(pick="192.0.2.30")
    b.look_up()
    assert b.shows("pick", "address") == ("192.0.2.30", "") and not b.asks
    b.press()                                   # as the page shows it
    b.look_up().press(address="192.0.2.99")     # typed later than the pick, which can't be cleared
    b.look_up()                                 # .99 was the page's by now: DNS's replace it
    assert b.shows("pick", "address") == ("", "")
    assert [a for _, a in tried(engine)] == ["192.0.2.30", "192.0.2.30", "192.0.2.99"]


def test_a_lookup_that_fails_keeps_what_the_page_showed(engine, start, monkeypatch):
    b = start().press(host="sw1.example.net")

    def no_answer(name):
        raise OSError
    monkeypatch.setattr(name_lookup, "_resolve", no_answer)
    b.look_up()
    assert not b.asks and "The address here is still 192.0.2.10." in b.html
    b.look_up(address="192.0.2.12")             # nothing says it is wrong
    assert not b.asks and "The address here is still 192.0.2.12." in b.html
    b.look_up(host="sw2")                       # but not for another main field
    assert b.shows() == ("sw2", "sw2", "")


def test_a_mistyped_address_is_corrected_without_a_question(engine, start):
    b = start().press(host="none.example.net").press(address="192.0.2.999")
    assert b.status == 400 and "Address takes" in b.html
    b.press(address="192.0.2.9")
    assert tried(engine) == [("none.example.net", "192.0.2.9")]


def test_a_hostname_in_address_moves_the_main_field_and_keeps_the_name(engine, start):
    b = start().press(host="sw1.example.net").press(address="sw2")
    assert tried(engine) == [] and not b.asks
    assert b.shows() == ("sw2", "sw1.example.net", "192.0.2.20")
    b.press()
    assert tried(engine) == [("sw1.example.net", "192.0.2.20")]


def test_the_same_hostname_in_both_fields_is_one_answer(engine, start):
    b = start().press(host="sw2").press(host="sw1.example.net", address="192.0.2.99")
    assert b.asks and not b.press(address="SW1.example.net.").asks
    assert b.shows() == ("sw1.example.net", "sw1.example.net", "192.0.2.10") and tried(engine) == []


def test_a_name_from_reverse_dns_goes_with_its_address(engine, start):
    for where in ("host", "address"):
        b = start().press(host="192.0.2.10")
        assert b.shows("name") == ("sw1.example.net",)
        b.press(**{where: "192.0.2.12"})
        assert tried(engine) == [] and b.shows() == ("192.0.2.12", "", "192.0.2.12")
        assert "Enter a name" in b.html


# --- what is never sent --------------------------------------------------------------------

@pytest.mark.parametrize("typed", [{}, {"name": "sw2"}, {"address": "192.0.2.99"}])
def test_an_emptied_main_field_is_an_error_and_not_a_row(engine, start, typed):
    b = start().press(host="sw1.example.net").press(host="", **typed)
    assert b.status == 400 and "Enter a hostname" in b.html and tried(engine) == []
    # the address that the page had filled in went with its hostname
    assert b.shows("address") == (typed.get("address", ""),)
    b.press()
    assert tried(engine) == []
    b.press(host="sw1.example.net")
    assert tried(engine) == [] and b.asks == ("address" in typed)


def test_an_error_after_both_fields_changed_forgets_the_page_before(engine, start):
    b = start().press(host="sw2").press(host="sw1.example.net", address="192.0.2.999")
    assert b.status == 400
    assert b.press(host="sw2", address="192.0.2.99").asks and tried(engine) == []


def test_an_error_about_the_main_field_leaves_no_address_behind(engine, start):
    b = start().press(host="sw2").press(host="sw1 example")
    assert b.status == 400 and "sw1 example is neither a hostname nor" in b.html
    assert b.press(host="sw1.example.net").shows() == ("sw1.example.net", "sw1.example.net", "192.0.2.10")
    b.press(host="sw1 example", address="192.0.2.99").press(host="sw1.example.net")
    assert b.asks and tried(engine) == []


@pytest.mark.parametrize("data", [
    {"settled": "sw1.example.net 192.0.2.99"}, {"settled": "sw1.example.net 192.0.2.10"},
    {"settled": "sw1.example.net"}])
def test_a_forged_marker_sends_only_the_posters_own_address(engine, signed_in, start, data):
    form = {"host": "sw1.example.net", "name": "core1", "address": "192.0.2.77", "snmp": "switches"}
    signed_in.post(PATH, data={**form, **data}, headers=SAME)
    assert tried(engine) == [("core1", "192.0.2.77")]
    signed_in.post(PATH, data={**form, **data, "do": "lookup"}, headers=SAME)
    signed_in.post(PATH, data={**form, **data, "use": "192.0.2.77"}, headers=SAME)
    assert len(tried(engine)) == 1


def test_a_row_with_an_address_for_a_name_is_shown_first(engine, signed_in, start):
    page = seeded_page(signed_in, "core1")
    b = Browser(signed_in, page, "core1").press(name="192.0.2.50")
    assert tried(engine) == [] and b.shows() == ("192.0.2.50", "192.0.2.50", "192.0.2.50")
    b.press()
    b = Browser(signed_in, page, "core1").press(name="192.0.2.10")
    assert b.shows("name") == ("sw1.example.net",)      # reverse DNS has a better one
    b = Browser(signed_in, page, "core1").press(name="192.0.2.51", address="192.0.2.52")
    assert b.status == 400 and "Name says 192.0.2.51, and the address is 192.0.2.52" in b.html
    assert tried(engine) == [("192.0.2.50", "192.0.2.50")]


@pytest.mark.parametrize("address", ["224.0.0.5", "239.1.1.1", "255.255.255.255", "240.0.0.1", "0.0.0.0",
                                     "0.1.2.3", "127.0.0.1", "169.254.1.1", "ff0e::1", "fe80::1", "::1",
                                     "::ffff:127.0.0.1", "4000::1"])
def test_an_address_that_no_device_has_is_refused_without_a_box(engine, signed_in, start, address):
    row = seeded_page(signed_in, "core1")
    for b in (start().press(host=address), start().look_up(host=address),
              start().press(host="sw2").press(address=address),
              start().press(host="192.0.2.66").press(name="closet", address=address),
              Browser(signed_in, row, "core1").press(address=address)):
        assert b.status == 400 and "own address" in b.html
        assert tried(engine) == [] and not b.form.boxes


@pytest.mark.parametrize("typo", ["192.0.2.999", "192.0.2. 9", "224.0.0.5"])
@pytest.mark.parametrize("where", ["address", "host"])
def test_a_rows_mistyped_address_takes_one_correction(engine, signed_in, start, typo, where):
    b = Browser(signed_in, seeded_page(signed_in, "core1"), "core1").press(address=typo)
    assert b.status == 400 and b.shows() == (typo, "core1", typo)
    b.press()                                   # as it was: the same error, and both fields again
    assert b.status == 400 and b.shows() == (typo, "core1", typo) and tried(engine) == []
    b.press(**{where: "192.0.2.9"})
    assert tried(engine) == [("core1", "192.0.2.9")]


@pytest.mark.parametrize("host, address, says", [
    ("192.0.2.9", "192.0.2.888", "Address takes an IPv4 or IPv6 address"),
    ("192.0.2.888", "192.0.2.9", "192.0.2.888 is neither a hostname nor"),
    ("192.0.2.777", "192.0.2.888", "192.0.2.777 is neither a hostname nor"),
])
def test_a_second_value_that_cant_be_used_is_an_error_and_never_dropped(
        engine, signed_in, start, host, address, says):
    b = Browser(signed_in, seeded_page(signed_in, "core1"), "core1").press(address="192.0.2.999")
    b.press(host=host, address=address)
    assert b.status == 400 and says in b.html and b.shows("host", "address") == (host, address)
    b.press()                                   # as it was: still an error, and nothing is sent
    assert b.status == 400 and says in b.html and tried(engine) == []
    b.press(host="192.0.2.9", address="192.0.2.999")    # the row's own typo is dropped
    assert tried(engine) == [("core1", "192.0.2.9")]


def test_one_new_value_that_cant_be_used_takes_the_typos_place(engine, signed_in, start):
    b = Browser(signed_in, seeded_page(signed_in, "core1"), "core1").press(address="192.0.2.999")
    b.press(host="192.0.2.888")
    assert b.status == 400 and b.shows("host", "address") == ("192.0.2.888",) * 2
    b.press(address="192.0.2.9")
    assert tried(engine) == [("core1", "192.0.2.9")]


def test_a_rows_two_corrections_that_differ_are_a_question(engine, signed_in, start):
    page = seeded_page(signed_in, "core1")
    b = Browser(signed_in, page, "core1").press(address="192.0.2.999")
    b.press(host="192.0.2.8", address="192.0.2.9")
    assert b.asks and b.press().asks and tried(engine) == []
    b = Browser(signed_in, page, "core1").press(address="192.0.2.999")
    b.press(address="sw2")
    assert b.shows() == ("sw2", "core1", "192.0.2.20") and tried(engine) == []


# --- the page: where it starts ----------------------------------------------------------------

def test_the_page_starts_in_the_next_thing_to_fill_in(engine, signed_in, start, internet, monkeypatch):
    monkeypatch.setitem(DNS, "pub.example.net", ["203.0.113.7"])
    form_credential(signed_in, V3)              # two credentials: none is picked for you
    b = start().press(host="sw1.example.net")
    assert b.form.focus == "snmp"
    assert b.look_up(snmp="switches").form.focus == "submit"        # Add this device
    assert b.look_up(host="none.example.net").form.focus == "address"
    assert b.look_up(host="two.example.net").form.focus == "pick"
    assert b.look_up(host="192.0.2.77").form.focus == "name"
    assert b.look_up(host="pub.example.net").form.focus == "confirm_public"
    assert b.look_up(host="sw2", confirm_public="203.0.113.7").form.focus == "submit"
    b.press(host="sw1.example.net", address="192.0.2.99")
    assert b.asks and b.form.focus == ""        # a second Enter answers nothing


# --- any order of edits ------------------------------------------------------------------

HOSTS = ("sw1.example.net", "sw2", "sw2", "two.example.net", "two.example.net", "none.example.net",
         "192.0.2.66", "192.0.2.99", "", "not a name")
ADDRESSES = ("192.0.2.20", "192.0.2.30", "192.0.2.66", "192.0.2.99", "192.0.2.99", "192.0.2.99",
             "sw2", "224.0.0.5", "192.0.2.999", "")
NAMES = ("closet", "sw2", "192.0.2.66", "")
UNUSABLE = ("224.0.0.5", "192.0.2.999", "not a name")


def is_ip(text):
    return re.fullmatch(r"192\.0\.2\.\d{1,2}|2001:db8::\d+", text) is not None


def meant(kind, was, now, typo=""):
    """The one address that a person means who had `was` on the page and posts
    `now`, or None. This is the test's own rule, from what they saw and what they changed:
    it reads no marker and calls no code of device_form's."""
    changed = {k for k in now if now[k] != was.get(k, "")}
    if kind == "row":
        return now["address"] if is_ip(now["address"]) else None
    host, address, pick = now["host"], now["address"], now.get("pick", "")
    if kind == "typo":          # a row's Address that can't be used: only that text is dropped
        if {host, address} & set(UNUSABLE) - {"", typo}:
            return None
        said = {v for v in (host, address) if v and v not in UNUSABLE}
        return said.pop() if len(said) == 1 and is_ip(min(said)) else None
    if kind == "settled" and "host" not in changed:
        # the page showed this main field's address, and what they changed since is later
        later = {now[k] for k in ("address", "pick") if k in changed and now[k]}
        if len(later) > 1:
            return None
        said = later.pop() if later else address or pick or host
        return said if is_ip(said) else None
    # nothing on the page holds: only a main field that is an address says one by itself
    rest = [now.get(k, "") for k in ("address", "pick") if k in changed or kind != "settled"]
    return host if is_ip(host) and all(a in ("", host) for a in rest) else None


def walk(client, engine, first, rng, down):
    """One person who changes and submits the form at random. Yields what is wrong, and what they
    did to get there."""
    form, kind, log = first, "row" if "host" not in first.fields else "first", []
    typo = ""
    hosts = []
    for _ in range(rng.randint(3, 5)):
        down[0] = rng.random() < 0.08
        was = {k: v for k, v in form.fields.items() if k in ("host", "name", "address", "pick")}
        edits = {k: rng.choice(among) for k, among in (
            ("host", HOSTS), ("address", ADDRESSES), ("name", NAMES))
            if k in was and rng.random() < (0.4 if kind != "first" else 1)}
        if form.radios and rng.random() < 0.6:
            edits["pick"] = rng.choice(form.radios["pick"])
        button = rng.choice([ADD, ADD, LOOK_UP, *(("use", v) for v in form.answers())])
        if kind == "question" and rng.random() < 0.6:       # no answer, or back to an earlier try
            button, edits = ADD, rng.choice([{}, {"host": rng.choice(hosts)}])
        if button == LOOK_UP and LOOK_UP not in [b[:2] for b in form.buttons]:
            button = ADD
        edits = {k: v for k, v in edits.items() if v != was.get(k)}
        now = {**was, **edits}
        hosts.append(now.get("host") or "sw2")
        if kind == "row" and not now["name"]:
            now["name"] = edits["name"] = "closet"      # the field is required there
        engine.seen.clear()
        r = client.post(PATH, data=form.filled(button, **edits), headers=SAME)
        sent = [address for _, address in tried(engine)]
        log.append(f"{kind} {was} -> {button[1] if button else 'add'} {edits}: sent {sent}")
        says = {**{"address": ""}, **now}
        address = meant(kind, was, says, typo) if kind != "first" else None
        if sent and (button or address != sent[0]):
            yield f"sent an address that nobody meant, from a {kind} page", log
        if kind == "typo" and {now["host"], now["address"]} & set(UNUSABLE) - {"", typo} and (
                "Nothing was saved" not in r.text):
            yield "dropped a second value that can't be used", log
        name = now.get("name", "")
        filled = kind == "settled" and "name" not in edits and is_ip(now["host"])
        if (not sent and not button and address and name and not filled and (
                kind == "typo" or kind in ("row", "settled") and "host" not in edits) and name != "192.0.2.66"):
            yield "asked again about a plain edit", log
        form = forms(r.text, PATH)[0]
        shown = {k: form.fields.get(k, "") for k in ("host", "address")}
        if sent:
            kind = "settled"
        elif QUESTION in r.text:
            kind = "question"
        elif "Nothing was saved" in r.text and "Name says" not in r.text:
            # what the page showed holds only while its main field is there
            kind = ("settled" if kind == "settled" and "host" not in edits else
                    "typo" if kind in ("row", "typo") else "error")
            if kind == "typo" and shown["host"] == shown["address"]:
                typo = shown["host"]
        elif "address" not in form.fields:
            kind = "first"
        else:
            # what a page shows as settled is what the next Add sends: it is an
            # answer, the address meant, or DNS's or the main field's own
            ok = {"", shown["host"], *DNS.get(shown["host"], ()), address}
            ok |= {button[1]} if button and button[0] == "use" else set()
            ok |= {was["address"]} if kind == "settled" and "host" not in edits else set()
            if shown["address"] not in ok:
                yield "showed an address from somewhere else", log
            kind = "settled"


def test_no_order_of_edits_sends_an_address_that_nobody_meant(engine, signed_in, dns, monkeypatch):
    down = [False]

    def resolve(name):
        if down[0]:
            raise OSError
        return DNS.get(name, [])
    monkeypatch.setattr(name_lookup, "_resolve", resolve)
    page = seeded_page(signed_in, "core1", "sw2", "two.example.net", "none.example.net")
    starts = forms(page, PATH)
    assert ["host" in f.fields for f in starts] == [False] * 4 + [True]
    engine.refuse = (400, "no")         # nothing is saved, so every walk starts alike
    rng, wrong = random.Random(3), {}
    for _ in range(150):
        for what, log in walk(signed_in, engine, rng.choice(starts + starts[-1:] * 3), rng, down):
            if what not in wrong or len(log) < len(wrong[what]):
                wrong[what] = list(log)
    assert not wrong, "\n".join(f"{what}:\n  " + "\n  ".join(log) for what, log in wrong.items())
