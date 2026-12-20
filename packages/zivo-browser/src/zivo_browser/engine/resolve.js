// Zivo Browser's locator engine. Runs in the "zivo-browser" sandbox realm: the page
// shares the DOM with it but can never see these functions, so nothing here
// is a fingerprint. A locator is a chain of steps resolved fresh on every
// action (an element re-rendered by React is simply found again).
//
// step: {kind: "css"|"xpath"|"text"|"role"|"label"|"placeholder"|"alt"|"title"|"testid",
//        value, name?, exact?, hasText?, hasNotText?, has?, hasNot?, nth?, visible?}
(() => {
  if (window.__cb) return;
  const norm = (s) => (s || "").replace(/\s+/g, " ").trim();
  // Shorten without splitting an emoji: a cut between the halves of a UTF-16 surrogate pair
  // leaves text that no JSON encoder can send.
  const clip = (text, n) => { const out = String(text).slice(0, n); return /[\uD800-\uDBFF]$/.test(out) ? out.slice(0, -1) : out; };
  const matches = (text, value, exact) => {
    if (value && typeof value === "object" && value.regex !== undefined) {
      return new RegExp(value.regex, value.flags || "").test(text);
    }
    const t = norm(text), v = norm(String(value));
    return exact ? t === v : t.toLowerCase().includes(v.toLowerCase());
  };
  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    if (el.nodeType !== 1) el = el.parentElement;
    const style = getComputedStyle(el);
    // A display:contents wrapper (React apps use them everywhere) has no box of
    // its own: it is visible when something inside it is.
    if (style.display === "contents") {
      return [...el.children].some(visible) || [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    }
    if (style.visibility === "hidden" || style.visibility === "collapse") return false;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return false;
    return el.checkVisibility ? el.checkVisibility({ opacityProperty: false }) : true;
  };
  const IMPLICIT = {
    A: (e) => (e.hasAttribute("href") ? "link" : null), BUTTON: () => "button", SUMMARY: () => "button",
    H1: () => "heading", H2: () => "heading", H3: () => "heading", H4: () => "heading", H5: () => "heading", H6: () => "heading",
    IMG: (e) => (e.getAttribute("alt") === "" ? "presentation" : "img"), NAV: () => "navigation", MAIN: () => "main",
    UL: () => "list", OL: () => "list", LI: () => "listitem", TABLE: () => "table", TR: () => "row",
    TD: () => "cell", TH: () => "columnheader", SELECT: (e) => (e.multiple || e.size > 1 ? "listbox" : "combobox"),
    OPTION: () => "option", TEXTAREA: () => "textbox", DIALOG: () => "dialog", FORM: () => "form",
    PROGRESS: () => "progressbar", HR: () => "separator", ARTICLE: () => "article",
    INPUT: (e) => {
      const t = (e.getAttribute("type") || "text").toLowerCase();
      return ({ button: "button", submit: "button", reset: "button", image: "button", checkbox: "checkbox",
        radio: "radio", range: "slider", number: "spinbutton", search: e.hasAttribute("list") ? "combobox" : "searchbox",
        email: "textbox", tel: "textbox", text: e.hasAttribute("list") ? "combobox" : "textbox", url: "textbox",
        password: "textbox", hidden: null, file: null })[t] ?? "textbox";
    },
  };
  const roleOf = (el) => {
    const explicit = (el.getAttribute("role") || "").trim().split(/\s+/)[0];
    if (explicit) return explicit;
    const f = IMPLICIT[el.tagName];
    return f ? f(el) : null;
  };
  const hiddenFromAT = (el) => {
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      if (e.getAttribute("aria-hidden") === "true") return true;
    }
    return !visible(el);
  };
  const byIds = (el, attr) =>
    (el.getAttribute(attr) || "").split(/\s+/).map((id) => id && el.ownerDocument.getElementById(id)).filter(Boolean);
  const textOf = (node, seen) => {
    if (node.nodeType === 3) return node.textContent;
    if (node.nodeType !== 1 || seen.has(node)) return "";
    seen.add(node);
    if (node !== seen.root && hiddenFromAT(node)) return "";
    if (node !== seen.root) {
      const label = node.getAttribute("aria-label");
      if (label) return label;
    }
    if (node.tagName === "IMG") return node.getAttribute("alt") || "";
    if (node.tagName === "INPUT" && node !== seen.root) return node.value || "";
    let out = "";
    const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
    for (const c of kids) out += " " + textOf(c, seen);
    if (getComputedStyle(node).display !== "inline") out = " " + out + " ";
    return out;
  };
  // Accessible name, close enough to the spec for the controls we press.
  const nameOf = (el) => {
    const by = byIds(el, "aria-labelledby");
    if (by.length) return norm(by.map((e) => textOf(e, Object.assign(new Set(), { root: e }))).join(" "));
    const aria = el.getAttribute("aria-label");
    if (aria && norm(aria)) return norm(aria);
    if (el.labels && el.labels.length) return norm([...el.labels].map((l) => l.innerText).join(" "));
    if (el.tagName === "INPUT" && ["button", "submit", "reset"].includes(el.type)) return norm(el.value);
    if (el.tagName === "IMG" || (el.tagName === "INPUT" && el.type === "image")) return norm(el.getAttribute("alt"));
    const role = roleOf(el);
    const fromContent = ["button", "link", "heading", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
      "checkbox", "radio", "switch", "cell", "columnheader", "rowheader", "listitem", "treeitem", "tooltip", "row", "gridcell"];
    if (fromContent.includes(role) || !role) {
      const t = norm(textOf(el, Object.assign(new Set(), { root: el })));
      if (t) return t;
    }
    return norm(el.getAttribute("title") || el.getAttribute("placeholder") || "");
  };
  // Finding shadow roots means visiting every element, which on a 15,000-node
  // page cost more than the selector itself. The hosts under a root are
  // remembered for a second: a wait re-checks often, a page grows a new
  // shadow root rarely, and the fallback tick picks it up.
  const hostCache = new WeakMap();
  const shadowRootsOf = (root) => {
    const hit = hostCache.get(root);
    const now = performance.now();
    if (hit && now - hit.at < 1000) return hit.roots;
    const roots = [];
    const walk = (r) => {
      const it = (r.ownerDocument || r).createTreeWalker(r, NodeFilter.SHOW_ELEMENT);
      for (let el = it.nextNode(); el; el = it.nextNode()) {
        if (el.shadowRoot) { roots.push(el.shadowRoot); walk(el.shadowRoot); }
      }
    };
    walk(root);
    hostCache.set(root, { at: now, roots });
    return roots;
  };
  const deepAll = (root, selector) => {
    const out = [...root.querySelectorAll(selector)];
    for (const shadow of shadowRootsOf(root)) out.push(...shadow.querySelectorAll(selector));
    return out;
  };
  const all = (root) => deepAll(root, "*");
  const ROLE_CANDIDATES = {
    button: 'button, summary, input[type=button], input[type=submit], input[type=reset], input[type=image], [role~=button]',
    link: 'a[href], area[href], [role~=link]',
    textbox: 'input:not([type]), input[type=text], input[type=email], input[type=tel], input[type=url], input[type=password], textarea, [contenteditable=""], [contenteditable=true], [role~=textbox]',
    checkbox: 'input[type=checkbox], [role~=checkbox]',
    radio: 'input[type=radio], [role~=radio]',
    combobox: 'select, input[list], [role~=combobox]',
    heading: 'h1, h2, h3, h4, h5, h6, [role~=heading]',
    img: 'img, [role~=img]',
    option: 'option, [role~=option]',
    listbox: 'select, [role~=listbox]',
    dialog: 'dialog, [role~=dialog], [role~=alertdialog]',
    tab: '[role~=tab]',
    menuitem: '[role~=menuitem]',
    menuitemcheckbox: '[role~=menuitemcheckbox]',
    menuitemradio: '[role~=menuitemradio]',
    switch: '[role~=switch]',
    slider: 'input[type=range], [role~=slider]',
    progressbar: 'progress, [role~=progressbar]',
    navigation: 'nav, [role~=navigation]',
    searchbox: 'input[type=search], [role~=searchbox]',
  };
  const ownText = (el) => norm(el.innerText ?? el.textContent);

  // Playwright's CSS extensions, as the wrappers write them:
  // :visible, :has-text("x"), :text-is("x"), :text("x"), and :not() of any of them.
  const CUSTOM = /:(visible|has-text|text-is|text)\b|:not\(\s*:(visible|has-text|text-is|text)\b/;
  const splitTop = (s, seps) => {
    const out = []; let depth = 0, quote = null, cur = "";
    for (let i = 0; i < s.length; i++) {
      const c = s[i];
      if (quote) { cur += c; if (c === "\\") { cur += s[++i] ?? ""; } else if (c === quote) quote = null; continue; }
      if (c === '"' || c === "'") { quote = c; cur += c; continue; }
      if (c === "(" || c === "[") depth++;
      if (c === ")" || c === "]") depth--;
      if (depth === 0 && seps.includes(c)) { out.push(cur); out.push(c); cur = ""; continue; }
      cur += c;
    }
    out.push(cur);
    return out;
  };
  const unquote = (v) => {
    v = v.trim();
    if ((v[0] === '"' || v[0] === "'") && v[v.length - 1] === v[0]) return v.slice(1, -1).replace(/\\(.)/g, "$1");
    return v;
  };
  // One compound ("button.x:has-text('a'):visible") -> native CSS + filters.
  const parseCompound = (compound) => {
    const filters = []; let native = "", i = 0;
    const take = (name) => {
      // returns the argument of :name( ... ) starting at i, advancing i
      let depth = 0, quote = null, j = i + name.length + 2, start = j;
      for (; j < compound.length; j++) {
        const c = compound[j];
        if (quote) { if (c === "\\") j++; else if (c === quote) quote = null; continue; }
        if (c === '"' || c === "'") { quote = c; continue; }
        if (c === "(") depth++;
        else if (c === ")") { if (depth === 0) break; depth--; }
      }
      const arg = compound.slice(start, j);
      i = j + 1;
      return arg;
    };
    while (i < compound.length) {
      const rest = compound.slice(i);
      let m;
      if ((m = /^:visible(?![\w-])/.exec(rest))) { filters.push({ f: "visible" }); i += m[0].length; continue; }
      if ((m = /^:(has-text|text-is|text)\(/.exec(rest))) { filters.push({ f: m[1], v: unquote(take(m[1])) }); continue; }
      if (/^:not\(\s*:(visible|has-text|text-is|text)\b/.test(rest)) {
        const inner = take("not");
        const sub = parseCompound(inner.trim());
        filters.push({ f: "not", sub });
        continue;
      }
      native += compound[i++];
    }
    return { native: native.trim() || "*", filters };
  };
  const passes = (el, filters) => filters.every((x) => {
    if (x.f === "visible") return visible(el);
    if (x.f === "has-text") return matches(ownText(el), x.v, false);
    if (x.f === "text-is") return ownText(el) === norm(x.v);
    if (x.f === "text") return matches(ownText(el), x.v, false);
    if (x.f === "not") return !(el.matches(x.sub.native) && passes(el, x.sub.filters));
    return true;
  });
  const pwcss = (root, selector) => {
    if (!CUSTOM.test(selector)) return deepAll(root, selector);
    const out = [];
    for (const alt of splitTop(selector, ",").filter((p) => p !== ",")) {
      // descendant (" ") and child (">") combinators between compounds
      const parts = splitTop(alt.trim().replace(/\s*>\s*/g, ">").replace(/\s+/g, " "), " >");
      let current = [root], comb = " ";
      for (const part of parts) {
        if (part === " " || part === ">") { comb = part; continue; }
        if (!part) continue;
        const { native, filters } = parseCompound(part);
        const next = [];
        for (const r of current) {
          const found = r === root && comb === " " ? deepAll(r, native)
            : [...r.querySelectorAll((comb === ">" ? ":scope > " : ":scope ") + native)];
          for (const el of found) if (passes(el, filters)) next.push(el);
        }
        current = [...new Set(next)];
        comb = " ";
      }
      out.push(...current.filter((e) => e !== root));
    }
    const set = new Set(out);
    return all(root).filter((e) => set.has(e)); // document order, like querySelectorAll
  };
  const engines = {
    self: (root) => (root.nodeType === 1 ? [root] : []),
    // Playwright's `a.or_(b)`: either, in document order.
    or: (root, s) => {
      const found = new Set([...resolve(s.a, root), ...resolve(s.b, root)]);
      return all(root.nodeType === 9 ? root : root).filter((el) => found.has(el));
    },
    ref: (root, s) => { const el = byRef(s.value); return el ? [el] : []; },
    css: (root, s) => pwcss(root, s.value),
    xpath: (root, s) => {
      const doc = root.ownerDocument || root;
      const r = doc.evaluate(s.value, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
      const out = [];
      for (let i = 0; i < r.snapshotLength; i++) {
        const n = r.snapshotItem(i);
        out.push(n.nodeType === 1 ? n : n.parentElement);
      }
      return out;
    },
    // The smallest elements whose text matches: what Playwright's text= returns.
    text: (root, s) =>
      all(root).filter((el) => {
        if (["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "HEAD"].includes(el.tagName)) return false;
        // textContent costs nothing; innerText lays the page out. Only a node
        // whose raw text could match is measured.
        if (!s.exact && !(s.value && typeof s.value === "object") && !matches(el.textContent, s.value, false)) return false;
        if (!matches(ownText(el), s.value, s.exact)) return false;
        return ![...el.children].some((c) => matches(ownText(c), s.value, s.exact));
      }),
    // Candidates by selector first (a "button" search looks at buttons, not at
    // 15,000 nodes), then the cheap checks, then visibility - which reads
    // computed styles and was most of the cost.
    role: (root, s) =>
      (ROLE_CANDIDATES[s.value] ? deepAll(root, ROLE_CANDIDATES[s.value]) : all(root)).filter((el) => {
        if (roleOf(el) !== s.value) return false;
        if (s.name !== undefined && s.name !== null && !matches(nameOf(el), s.name, s.exact)) return false;
        if (!s.includeHidden && hiddenFromAT(el)) return false;
        if (s.checked !== undefined && (el.checked ?? el.getAttribute("aria-checked") === "true") !== s.checked) return false;
        if (s.disabled !== undefined && (el.disabled || el.getAttribute("aria-disabled") === "true") !== s.disabled) return false;
        if (s.selected !== undefined && (el.getAttribute("aria-selected") === "true") !== s.selected) return false;
        if (s.expanded !== undefined && (el.getAttribute("aria-expanded") === "true") !== s.expanded) return false;
        if (s.level !== undefined && Number(el.getAttribute("aria-level") || el.tagName.slice(1)) !== s.level) return false;
        return true;
      }),
    label: (root, s) =>
      all(root).filter((el) => {
        if (!/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) && !el.isContentEditable && !el.getAttribute("role")) return false;
        const aria = el.getAttribute("aria-label");
        if (aria && matches(aria, s.value, s.exact)) return true;
        if (byIds(el, "aria-labelledby").some((l) => matches(ownText(l), s.value, s.exact))) return true;
        return el.labels ? [...el.labels].some((l) => matches(ownText(l), s.value, s.exact)) : false;
      }),
    placeholder: (root, s) => deepAll(root, "[placeholder]").filter((el) => matches(el.getAttribute("placeholder"), s.value, s.exact)),
    alt: (root, s) => deepAll(root, "[alt]").filter((el) => matches(el.getAttribute("alt"), s.value, s.exact)),
    title: (root, s) => deepAll(root, "[title]").filter((el) => matches(el.getAttribute("title"), s.value, s.exact)),
    testid: (root, s) => deepAll(root, `[data-testid="${CSS.escape(s.value)}"]`),
  };
  const resolve = (chain, root) => {
    let current = [root || document];
    for (const step of chain) {
      let next = [];
      for (const r of current) next.push(...engines[step.kind](r, step));
      next = [...new Set(next)].filter(Boolean);
      if (step.hasText !== undefined) next = next.filter((el) => matches(ownText(el), step.hasText, false));
      if (step.hasNotText !== undefined) next = next.filter((el) => !matches(ownText(el), step.hasNotText, false));
      if (step.has) next = next.filter((el) => resolve(step.has, el).length > 0);
      if (step.hasNot) next = next.filter((el) => resolve(step.hasNot, el).length === 0);
      if (step.visible !== undefined) next = next.filter((el) => visible(el) === step.visible);
      if (step.nth !== undefined) next = step.nth < 0 ? next.slice(step.nth).slice(0, 1) : next.slice(step.nth, step.nth + 1);
      current = next;
    }
    return current;
  };
  const enabled = (el) => !(el.disabled || el.closest("[aria-disabled=true]") || el.closest("fieldset[disabled]"));
  const frame = () => new Promise((r) => requestAnimationFrame(() => r()));
  // Visible, enabled, still for two frames, and the topmost thing at its centre.
  const actionable = async (el, force) => {
    if (!visible(el)) return { wait: "not visible" };
    if (!force && !enabled(el)) return { wait: "not enabled" };
    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    const a = el.getBoundingClientRect();
    await frame(); await frame();
    const b = el.getBoundingClientRect();
    if (a.x !== b.x || a.y !== b.y || a.width !== b.width || a.height !== b.height) return { wait: "not stable" };
    const x = b.left + b.width / 2, y = b.top + b.height / 2;
    if (!force) {
      const top = document.elementFromPoint(x, y);
      if (top && top !== el && !el.contains(top) && !(top.getRootNode().host && el.contains(top.getRootNode().host))) {
        return { wait: "covered by " + describe(top) };
      }
    }
    return { x: Math.round(x), y: Math.round(y) };
  };
  const describe = (el) => {
    if (!el || el.nodeType !== 1) return String(el);
    let s = el.tagName.toLowerCase();
    if (el.id) s += "#" + el.id;
    const role = roleOf(el), name = nameOf(el);
    if (role) s += `[role=${role}]`;
    if (name) s += ` "${clip(name, 60)}"`;
    return s;
  };
  // The page as an agent reads it: one line per meaningful node, interactive
  // ones tagged [ref=eN]. Refs live in this sandbox only (a WeakMap and a Map),
  // never in the DOM, so the page cannot see that it was read.
  const refs = new Map(); const refOf = new WeakMap(); let nextRef = 0;
  const INTERACTIVE = new Set(["button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio", "switch",
    "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option", "slider", "spinbutton", "listbox", "treeitem"]);
  const ref = (el) => {
    let r = refOf.get(el);
    if (!r) { r = "e" + (++nextRef); refOf.set(el, r); refs.set(r, new WeakRef(el)); }
    return r;
  };
  const snapshot = (root, depth = 0, out = [], limit = 4000, opts = {}) => {
    for (const el of root.children || []) {
      if (out.length > limit) break;
      if (hiddenFromAT(el)) continue;
      const role = roleOf(el);
      const meaningful = role && !["generic", "presentation", "none", "list", "listitem", "row", "cell", "table"].includes(role);
      if (meaningful) {
        const name = nameOf(el);
        let line = `${"  ".repeat(depth)}- ${role}${name ? ` "${clip(name, 100)}"` : ""}`;
        if (INTERACTIVE.has(role) || el.isContentEditable || (el.tagName === "INPUT" && el.type === "file")) {
          line += ` [ref=${ref(el)}]`;
          if (!enabled(el)) line += " [disabled]";
          if (el.checked || el.getAttribute("aria-checked") === "true") line += " [checked]";
          if (el.getAttribute("aria-expanded") === "true") line += " [expanded]";
          if ("value" in el && el.value && role !== "button") line += ` value="${clip(el.value, 60)}"`;
        }
        out.push(line);
        snapshot(el.shadowRoot || el, depth + 1, out, limit, opts);
      } else {
        if (opts.text && !el.children.length) {
          const t = norm(el.textContent);
          if (t && t.length > 1) out.push(`${"  ".repeat(depth)}- text "${clip(t, 120)}"`);
        }
        snapshot(el.shadowRoot || el, depth, out, limit, opts);
      }
    }
    return out;
  };
  const byRef = (r) => { const el = refs.get(r)?.deref(); return el && el.isConnected ? el : null; };
    // Wait until `ok()` holds, checking only when the page changes (throttled)
  // plus a slow tick for what changes without a mutation (styles, timers).
  // Polling a full resolve every 50 ms cost 0.3-0.6 of a core on a Flow-sized
  // page while the page itself used 0.02 (2026-10-31).
  const until = (ok, ms) => new Promise((resolve) => {
    const end = performance.now() + ms;
    let timer = null, done = false;
    const finish = (value) => {
      if (done) return;
      done = true; observer.disconnect(); clearInterval(tick); clearTimeout(timer); resolve(value);
    };
    const check = () => {
      timer = null;
      let hit = false;
      try { hit = ok(); } catch (e) { hit = false; }
      if (hit) finish(true); else if (performance.now() > end) finish(false);
    };
    const observer = new MutationObserver(() => { if (!timer) timer = setTimeout(check, 250); });
    observer.observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
    const tick = setInterval(check, 1000);
    check();
  });
  window.__cb = { resolve, visible, enabled, actionable, describe, nameOf, roleOf, snapshot, norm, byRef, until };
})();
