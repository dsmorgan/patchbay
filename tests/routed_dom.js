// Runs _routedmap.html's renderer outside a browser, for
// test_routed_drawing.py: a DOM with just what the script calls. Reads the
// script on stdin, takes the page's query string as an argument, and prints
// every drawn SVG element, in paint order, with its own tooltip (title) and
// its group's class and tooltip (parent, group), and the page that a
// double-click on it opens (opens).
const made = {};
function element(tag) {
  const e = {
    tag, attrs: {}, children: [], style: {}, dataset: {}, text: "",
    classList: { toggle() {} },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c) {           // the one caller moves a lane band to the back
      this.children = [c, ...this.children.filter(x => x !== c)];
    },
    get firstChild() { return this.children[0]; },
    set innerHTML(_) { this.children = []; },
    set textContent(t) { this.text = t; },
    handlers: {}, addEventListener(type, f) { this.handlers[type] = f; }, querySelectorAll() { return []; },
    getBBox() { return { x: 0, y: 0, width: 0, height: 0 }; },
    getBoundingClientRect() { return { x: 0, y: 0, width: 0, height: 0 }; },
  };
  e.parentNode = { querySelectorAll() { return []; } };
  return e;
}
globalThis.document = {
  getElementById: id => made[id] = made[id] || element(id),
  createElementNS: (_, tag) => element(tag),
  querySelectorAll: () => [],
};
globalThis.location = { search: process.argv[2] || "?view=routes", pathname: "/routed" };
globalThis.window = { scrollX: 0, scrollY: 0 };
globalThis.ResizeObserver = class { observe() {} };
globalThis.history = { replaceState() {} };
Object.defineProperty(globalThis, "localStorage",
  { value: { getItem: () => null, setItem() {} } });

(0, eval)(require("fs").readFileSync(0, "utf8"));

const tip = e => (e.children.find(x => x.tag === "title") || {}).text || "";
const opens = e => {
  delete location.href;
  if (e.handlers.dblclick) e.handlers.dblclick({ stopPropagation() {}, preventDefault() {} });
  return location.href || null;
};
const out = [];
(function walk(e) {
  for (const c of e.children) {
    if (c.tag !== "title")
      out.push({ tag: c.tag, cls: (c.attrs.class || "").split(" "), attrs: c.attrs,
                 title: tip(c), group: tip(e), opens: opens(c),
                 parent: (e.attrs.class || "").split(" ")[0] });
    walk(c);
  }
})(made.routed);
console.log(JSON.stringify(out));
