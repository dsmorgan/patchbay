"""A page's forms, as a browser fills and posts them: a test that hand-builds a
post can say what no page ever sends. Without a script, unless a test calls
`Form.pick_login`, which does what the page's own does."""

import re
from html.parser import HTMLParser

VOID = {"input", "br", "img", "hr"}


class Form:
    def __init__(self, attrs):
        self.id, self.action = attrs.get("id"), attrs.get("action")
        # what a submit posts: a list for a name that has checkboxes
        self.fields: dict[str, str | list[str]] = {}
        self.radios: dict[str, list[str]] = {}
        self.boxes: dict[str, list[str]] = {}
        self.buttons: list[tuple[str, str, str]] = []    # name, value, words
        self.focus = ""                         # the field or button that the page starts in
        self.asks: dict[str, str] = {}          # each login that the form offers -> its data-asks
        self.held: list[tuple[list[str], dict]] = []    # inputs in a data-for: those, attributes

    def put(self, a):
        """An input that isn't disabled."""
        name, kind = a["name"], a.get("type", "text")
        if kind in ("radio", "checkbox"):
            value = a.get("value", "on")
            (self.radios if kind == "radio" else self.boxes).setdefault(name, []).append(value)
            if "checked" in a and kind == "radio":
                self.fields[name] = value
            elif "checked" in a:
                self.fields.setdefault(name, []).append(value)
        else:
            self.fields[name] = a.get("value", "")

    def answers(self):
        """The answers to a question: value -> the button's words."""
        return {v: words for n, v, words in self.buttons if n == "use"}

    def pick_login(self, login):
        """Pick a login on a device's form with the page's script (_login_pick_script.html):
        only the inputs that the login asks for are there, and no password that was typed."""
        for _, a in self.held:
            for there in (self.fields, self.boxes):
                there.pop(a["name"], None)
        self.fields["login"], asks = login, set(self.asks[login].split(" "))
        for fors, a in self.held:
            if all(asks & set(f.split(" ")) for f in fors):
                self.put(a)
        return self

    def filled(self, button=None, **changes):
        """What the browser posts after you change fields and press `button`, a
        (name, value) that the form has, or the one without a name."""
        name, value = button or ("", "")
        assert (name, value) in [b[:2] for b in self.buttons], (button, self.buttons)
        for k, v in changes.items():
            offered = self.radios.get(k) or self.boxes.get(k)
            for one in v if isinstance(v, list) else [v]:
                assert one in offered if offered else k in self.fields, f"the form has no {k}={one}"
        return {**self.fields, **changes, **({name: value} if name else {})}


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms, self.form, self.button = [], None, None
        self.select, self.options, self.open = "", [], []

    def handle_starttag(self, tag, attrs):
        a = {k: v if v is not None else "" for k, v in attrs}
        if tag == "form":
            self.form, self.open = Form(a), []
            self.forms.append(self.form)
        if tag not in VOID:
            self.open.append((tag, a.get("data-for")))
        f, name = self.form, a.get("name", "")
        fors = [x for _, x in self.open if x is not None]
        if f is not None and tag == "input" and name and fors:
            f.held.append((fors, a))
        if f is None or "disabled" in a or "form" in a:
            return
        if "autofocus" in a:
            f.focus = name or a.get("type", tag)
        if tag == "input" and name:
            f.put(a)
        elif tag == "select":
            self.select, self.options = name, []
        elif tag == "option":
            self.options.append({"value": a.get("value"), "text": "", "on": "selected" in a})
            if self.select == "login":
                f.asks[a["value"]] = a.get("data-asks", "")
        elif tag == "button":
            self.button = [name, a.get("value", ""), ""]

    def handle_data(self, text):
        if self.button:
            self.button[2] += text
        elif self.select and self.options:
            self.options[-1]["text"] += text.strip()

    def handle_endtag(self, tag):
        if tag in [t for t, _ in self.open]:
            while self.open.pop()[0] != tag:
                pass
        if tag == "form":
            self.form = None
        elif tag == "select" and self.select:
            if self.options:
                o = next((o for o in self.options if o["on"]), self.options[0])
                self.form.fields[self.select] = o["text"] if o["value"] is None else o["value"]
            self.select = ""
        elif tag == "button" and self.button:
            self.form.buttons.append(tuple(self.button))
            self.button = None


def forms(html, action):
    """The page's forms that post to `action`, in the page's order."""
    parser = _Forms()
    for form in re.findall(r"<form\b.*?</form>", html, re.S):
        if f'action="{action}"' in form.partition(">")[0]:
            parser.feed(form)
    return parser.forms
