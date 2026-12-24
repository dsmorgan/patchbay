"""A page's forms, as a browser without a script fills and posts them: a test
that hand-builds a post can say what no page ever sends."""

import re
from html.parser import HTMLParser


class Form:
    def __init__(self, attrs):
        self.id, self.action = attrs.get("id"), attrs.get("action")
        self.fields: dict[str, str] = {}        # what a submit posts
        self.radios: dict[str, list[str]] = {}
        self.boxes: dict[str, list[str]] = {}
        self.buttons: list[tuple[str, str, str]] = []    # name, value, words
        self.focus = ""                         # the field or button that the page starts in

    def answers(self):
        """The answers to a question: value -> the button's words."""
        return {v: words for n, v, words in self.buttons if n == "use"}

    def filled(self, button=None, **changes):
        """What the browser posts after you change fields and press `button`, a
        (name, value) that the form has, or the one without a name."""
        name, value = button or ("", "")
        assert (name, value) in [b[:2] for b in self.buttons], (button, self.buttons)
        for k, v in changes.items():
            assert k in self.fields or v in self.radios.get(k, ()) or v in self.boxes.get(k, ()), (
                f"the form has no {k}={v}")
        return {**self.fields, **changes, **({name: value} if name else {})}


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms, self.form, self.button = [], None, None
        self.select, self.options = "", []

    def handle_starttag(self, tag, attrs):
        a = {k: v if v is not None else "" for k, v in attrs}
        if tag == "form":
            self.form = Form(a)
            self.forms.append(self.form)
        f, name = self.form, a.get("name", "")
        if f is None or "disabled" in a or "form" in a:
            return
        if "autofocus" in a:
            f.focus = name or a.get("type", tag)
        kind = a.get("type", "text")
        if tag == "input" and name and kind in ("radio", "checkbox"):
            value = a.get("value", "on")
            (f.radios if kind == "radio" else f.boxes).setdefault(name, []).append(value)
            if "checked" in a:
                f.fields[name] = value
        elif tag == "input" and name:
            f.fields[name] = a.get("value", "")
        elif tag == "select":
            self.select, self.options = name, []
        elif tag == "option":
            self.options.append({"value": a.get("value"), "text": "", "on": "selected" in a})
        elif tag == "button":
            self.button = [name, a.get("value", ""), ""]

    def handle_data(self, text):
        if self.button:
            self.button[2] += text
        elif self.select and self.options:
            self.options[-1]["text"] += text.strip()

    def handle_endtag(self, tag):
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
