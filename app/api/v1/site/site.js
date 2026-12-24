/* The bank API reference: menu, search, language tabs, copy, and "Try it". No library.
   The API key typed here lives in its input and goes out with the call, nowhere else. */
"use strict";
const $ = (q, el = document) => el.querySelector(q);
const $$ = (q, el = document) => [...el.querySelectorAll(q)];
const make = (tag, props = {}, ...inside) => { const el = Object.assign(document.createElement(tag), props); el.append(...inside); return el; };

/* Menu on a phone */
const menu = $("#menu"), nav = $("#nav");
menu.addEventListener("click", () => menu.setAttribute("aria-expanded", String(nav.classList.toggle("open"))));
$("[aria-current]", nav)?.scrollIntoView({ block: "nearest" });

/* Copy */
document.addEventListener("click", async (e) => {
  const button = e.target.closest?.(".copy");
  if (!button) return;
  const text = button.dataset.copy ?? $("[role=tabpanel]:not([hidden]) code, :scope > pre code", button.closest(".code")).textContent;
  let said = "Copied";
  try { await navigator.clipboard.writeText(text); } catch { said = "Select it"; }
  button.textContent = said;
  setTimeout(() => { button.textContent = "Copy"; }, 1500);
});

/* Language tabs. The choice is remembered, where the browser allows it. */
const tabs = $$("[role=tab]");
function choose(tab, focus = false) {
  for (const t of tabs) {
    const on = t === tab;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
  }
  if (focus) tab.focus();
  try { localStorage.setItem("language", tab.dataset.language); } catch { /* not kept */ }
}
if (tabs.length) {
  let kept = null;
  try { kept = localStorage.getItem("language"); } catch { /* not kept */ }
  choose(tabs.find((t) => t.dataset.language === kept) ?? tabs[0]);
  tabs.forEach((t, i) => {
    t.addEventListener("click", () => choose(t));
    t.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (step) choose(tabs[(i + step + tabs.length) % tabs.length], true);
    });
  });
}

/* A link to one event opens it */
function openLinked() {
  const el = location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
  if (el instanceof HTMLDetailsElement) { el.open = true; el.scrollIntoView(); }
}
addEventListener("hashchange", openLinked);
openLinked();

/* Search: every word must be in the title, the group or the text; a title counts most. */
const q = $("#q"), hits = $("#hits");
let index = null, at = -1;
async function find() {
  index ??= fetch(document.body.dataset.search).then((r) => r.json());
  const all = await index, words = q.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  at = -1;
  hits.replaceChildren();
  hits.hidden = !words.length;
  q.setAttribute("aria-expanded", String(!hits.hidden));
  q.removeAttribute("aria-activedescendant");
  if (!words.length) return;
  const found = all.map((p) => {
    const title = p.t.toLowerCase(), rest = `${title} ${p.g.toLowerCase()} ${p.w}`;
    if (!words.every((w) => rest.includes(w))) return null;
    return { p, score: words.filter((w) => title.includes(w)).length * 2 + (title.startsWith(words[0]) ? 1 : 0) };
  }).filter(Boolean).sort((a, b) => b.score - a.score).slice(0, 12);
  hits.append(...(found.length
    ? found.map(({ p }, i) => {
        const li = make("li", { id: `hit-${i}` }, make("a", { href: p.u, tabIndex: -1 }, p.t, make("span", { textContent: [p.g, p.m].filter(Boolean).join(" · ") })));
        li.setAttribute("role", "option");
        return li;
      })
    : [make("li", { className: "none", textContent: "Nothing found." })]));
}
function move(step) {
  const items = $$("[role=option]", hits);
  if (!items.length) return;
  at = (at + step + items.length) % items.length;
  items.forEach((li, i) => li.setAttribute("aria-selected", String(i === at)));
  items[at].scrollIntoView({ block: "nearest" });
  q.setAttribute("aria-activedescendant", items[at].id);
}
const close = () => { hits.hidden = true; q.setAttribute("aria-expanded", "false"); };
q.addEventListener("input", find);
q.addEventListener("focus", find);
q.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
  else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
  else if (e.key === "Enter") $$("[role=option] a", hits)[Math.max(at, 0)]?.click();
  else if (e.key === "Escape") close();
});
document.addEventListener("click", (e) => { if (!e.target.closest(".search")) close(); else if (e.target.closest("#hits a")) close(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)) { e.preventDefault(); q.focus(); }
});

/* Try it */
const form = $("#try");
form?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const send = $("button[type=submit]", form), result = $("#result");
  const headers = { Authorization: `Bearer ${form.elements.key.value.trim()}` };
  const query = new URLSearchParams();
  let path = form.dataset.path;
  for (const input of $$("[data-in]", form)) {
    const value = input.value.trim();
    if (input.dataset.in === "path") path = path.replace(`{${input.name}}`, encodeURIComponent(value));
    else if (value && input.dataset.in === "query") query.set(input.name, value);
    else if (value) headers[input.name] = value;
  }
  const url = path + (query.size ? `?${query}` : "");
  const body = form.elements.body?.value;
  if (body) headers["Content-Type"] = "application/json";
  send.disabled = true;
  result.hidden = false;
  result.replaceChildren(make("p", { textContent: "Sending…" }));
  const started = performance.now();
  try {
    const answer = await fetch(url, { method: form.dataset.method, headers, body: body || undefined, credentials: "omit", cache: "no-store" });
    const text = await answer.text();
    let shown = text;
    try { shown = JSON.stringify(JSON.parse(text), null, 2); } catch { /* not JSON: as it came */ }
    const id = answer.headers.get("X-Request-Id");
    result.replaceChildren(
      make("p", {}, make("b", { className: answer.ok ? "ok" : "bad", textContent: String(answer.status) }), ` in ${Math.round(performance.now() - started)} ms`, ...(id ? [" · Request id ", make("code", { textContent: id })] : [])),
      make("div", { className: "code" }, make("pre", { tabIndex: 0 }, make("code", { textContent: shown }))));
  } catch {
    result.replaceChildren(make("p", { className: "bad", textContent: "No answer. Check your connection and try again." }));
  } finally {
    send.disabled = false;
    result.scrollIntoView({ block: "nearest" });
  }
});
