"use strict";
// Description builder: edit BBCode templates, preview them live, keep presets per category.
// Uses the helpers from app.js (h, api, guard, toast, enc, $). All DOM is built with h() / textContent, and
// the BBCode preview builds elements itself (never innerHTML), so descriptions can never inject markup.

(() => {
  const B = {
    el: {}, built: false,
    meta: null, store: { presets: [], assignments: {} },
    category: "movie", presetId: "",
    mode: "sample", ctx: {}, ctxLabel: "Sample data",
    view: "rendered", images: true, bg: "dark", allVars: false,
    result: null, seq: 0, timer: null,
  };

  const clip = (s, n) => (s.length > n ? s.slice(0, n - 1) + "…" : s);
  const presetsOf = (cat) => B.store.presets.filter((p) => p.category === cat);
  const currentPreset = () => B.store.presets.find((p) => p.id === B.presetId) || null;
  const catLabel = (c) => B.meta.categories[c] || c;

  /* ------------------------------------------------------------------ BBCode -> DOM */

  const URL_OK = /^https?:\/\/[^\s"'<>]+$/i;
  const COLOR_OK = /^(#[0-9a-f]{3,8}|[a-z]{3,20})$/i;
  const FONT_OK = /^[\w \-]{1,40}$/;
  const SIMPLE = { b: "strong", i: "em", u: "u", s: "s", sup: "sup", sub: "sub" };
  const ALIGN = new Set(["center", "left", "right", "justify"]);
  const CHOMP = new Set(["center", "left", "right", "justify", "quote", "spoiler", "list", "*"]);
  const SIZE_SCALE = [10, 13, 16, 18, 24, 32, 48];   // legacy [size=1..7]

  function imageNode(url, arg, loadImages) {
    if (!URL_OK.test(url)) return document.createTextNode(`[img]${url}[/img]`);
    const holder = (what) => h("span", { class: "bd-imgph", title: url }, `${what}: ${clip(url, 60)}`);
    if (!loadImages) return holder("image");
    const img = h("img", { src: url, alt: "", loading: "lazy" });
    img.referrerPolicy = "no-referrer";
    const w = /^(\d{1,4})(?:x\d*)?$/.exec(arg || "");
    if (w) img.style.maxWidth = w[1] + "px";
    img.addEventListener("error", () => img.replaceWith(holder("image not loaded")));
    return img;
  }

  function bbToDom(src, loadImages) {
    const frag = document.createDocumentFragment();
    const stack = [{ name: "", box: frag }];
    const top = () => stack[stack.length - 1];
    const addText = (t) => { if (t) top().box.append(document.createTextNode(t)); };
    const open = (name, el, box = el) => {
      top().box.append(el);
      const frame = { name, box, el };
      stack.push(frame);
      return frame;
    };
    const popTo = (index) => {      // close every frame above `index`, tidying the newline before each close tag
      while (stack.length > index) {
        const f = stack.pop();
        if (CHOMP.has(f.name)) {
          const last = f.box.lastChild;
          if (last && last.nodeType === 3 && last.data.endsWith("\n")) last.data = last.data.slice(0, -1);
        }
        if (f.name === "url" && f.auto) {
          const t = f.box.textContent.trim();
          if (URL_OK.test(t)) f.box.href = t;
        }
      }
    };
    const re = /\[(\/?)([a-z*]+)(?:=([^\]]*))?\]/gi;
    let pos = 0, m;
    const skipNewline = () => { if (src[pos] === "\n") { pos++; re.lastIndex = pos; } };
    const lower = src.toLowerCase();

    while ((m = re.exec(src))) {
      addText(src.slice(pos, m.index));
      pos = re.lastIndex;
      const closing = m[1] === "/", name = m[2].toLowerCase(), arg = m[3];
      if (closing) {
        let idx = -1;
        for (let i = stack.length - 1; i > 0; i--) if (stack[i].name === name) { idx = i; break; }
        if (idx < 0) addText(m[0]); else popTo(idx);
        continue;
      }
      if (SIMPLE[name]) { open(name, h(SIMPLE[name])); continue; }
      if (ALIGN.has(name)) { open(name, h("div", { style: `text-align:${name}` })); skipNewline(); continue; }
      switch (name) {
        case "size": {
          const n = parseInt(arg, 10);
          if (!(n >= 1 && n <= 99)) { addText(m[0]); break; }
          const px = n <= 7 ? SIZE_SCALE[n - 1] : Math.min(48, Math.max(8, n));
          open(name, h("span", { style: `font-size:${px}px` }));
          break;
        }
        case "color":
          if (COLOR_OK.test(arg || "")) open(name, h("span", { style: `color:${arg}` })); else addText(m[0]);
          break;
        case "font":
          if (FONT_OK.test(arg || "")) open(name, h("span", { style: `font-family:'${arg}',sans-serif` })); else addText(m[0]);
          break;
        case "quote":
          open(name, h("blockquote", {}, arg ? h("cite", {}, arg + " wrote:") : null));
          skipNewline();
          break;
        case "spoiler": {
          const box = h("div", { class: "bd-spoiler-body" });
          open(name, h("details", { class: "bd-spoiler" }, h("summary", {}, arg || "Spoiler"), box), box);
          skipNewline();
          break;
        }
        case "list":
          open(name, h(arg && /^[1aA]$/.test(arg) ? "ol" : "ul"));
          skipNewline();
          break;
        case "*": {
          const listAt = stack.map((f) => f.name).lastIndexOf("list");
          if (listAt < 0) { addText(m[0]); break; }
          popTo(listAt + 1);
          open("*", h("li"));
          break;
        }
        case "hr":
          top().box.append(h("hr"));
          break;
        case "code":
        case "pre": {
          const end = lower.indexOf(`[/${name}]`, pos);
          const body = end < 0 ? src.slice(pos) : src.slice(pos, end);
          pos = end < 0 ? src.length : end + name.length + 3;
          re.lastIndex = pos;
          top().box.append(h("pre", { class: "bd-code" }, body.replace(/^\n/, "").replace(/\n$/, "")));
          break;
        }
        case "img": {
          const end = lower.indexOf("[/img]", pos);
          if (end < 0) { addText(m[0]); break; }
          const url = src.slice(pos, end).trim();
          pos = end + 6;
          re.lastIndex = pos;
          top().box.append(imageNode(url, arg, loadImages));
          break;
        }
        case "url": {
          const a = h("a", { rel: "noopener noreferrer", target: "_blank" });
          const frame = open(name, a);
          if (arg === undefined) frame.auto = true;
          else if (URL_OK.test(arg.trim())) a.href = arg.trim();
          break;
        }
        default:
          addText(m[0]);          // [FLAC], [2019] and friends are plain text
      }
    }
    addText(src.slice(pos));
    popTo(1);
    return frag;
  }

  /* ------------------------------------------------------------------ shared pieces */

  function noteNode(n) {
    return h("div", { class: "bd-note " + n.level }, h("strong", {}, { error: "Error", warn: "Warning", info: "Note" }[n.level] || "Note"), " ", n.message);
  }

  function notesFor(result) {
    if (!result || !result.ok) return [];
    const out = result.notes.map(noteNode);
    if (result.empty.length) {
      out.push(noteNode({ level: "info", message: "No data for: " + result.empty.map((k) => `{{${k}}}`).join(", ") + " - lines that only held these are left out." }));
    }
    return out;
  }

  function previewInto(box, text, loadImages) {
    box.replaceChildren(bbToDom(text, loadImages));
  }

  function copyText(text) {
    const done = () => toast("Copied");
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, () => toast("Copy failed", true));
    else {
      const ta = h("textarea", { value: text });
      document.body.append(ta); ta.select();
      try { document.execCommand("copy"); done(); } catch (_) { toast("Copy failed", true); }
      ta.remove();
    }
  }

  async function render(template, category, context) {
    try { return await api("POST", "/api/builder/render", { template, category, context }); }
    catch (e) { return { ok: false, error: e.message }; }
  }

  /* ------------------------------------------------------------------ editor actions */

  const isDirty = () => {
    const p = currentPreset();
    return !p || p.template !== B.el.template.value || p.name !== B.el.name.value.trim();
  };
  const confirmDiscard = () => !isDirty() || window.confirm("Discard your unsaved changes to this template?");

  function edit(fn) {
    const ta = B.el.template, s = ta.selectionStart, e = ta.selectionEnd;
    const { text, from, to } = fn(ta.value.slice(s, e));
    const expected = ta.value.slice(0, s) + text + ta.value.slice(e);
    ta.focus();
    ta.setSelectionRange(s, e);
    // insertText participates in the browser's native undo history; setRangeText does not.
    if (typeof document.execCommand !== "function" || !document.execCommand("insertText", false, text)
        && ta.value !== expected) {
      ta.setRangeText(text, s, e, "end");
    }
    if (from != null) ta.setSelectionRange(s + from, s + to);
    ta.focus();
    onTemplateInput();
  }
  const wrapSel = (open, close, placeholder) => () => edit((sel) => {
    const inner = sel || placeholder;
    return { text: open + inner + close, from: open.length, to: open.length + inner.length };
  });
  const insertText = (text) => edit(() => ({ text }));

  function onTemplateInput() {
    updateButtons();
    scheduleRender(false);
  }

  function scheduleRender(now) {
    clearTimeout(B.timer);
    B.timer = setTimeout(doRender, now ? 0 : 250);
  }

  async function doRender() {
    const seq = ++B.seq;
    const result = await render(B.el.template.value, B.category, B.ctx);
    if (seq !== B.seq) return;
    B.result = result;
    drawPreview();
  }

  function loadPreset(id) {
    const p = B.store.presets.find((x) => x.id === id) || presetsOf(B.category)[0];
    B.presetId = p.id;
    B.el.name.value = p.name;
    B.el.template.value = p.template;
    syncPresetSelect();
    updateButtons();
    scheduleRender(true);
  }

  function setCategory(cat) {
    B.category = cat;
    B.mode = "sample";
    B.ctx = B.meta.samples[cat];
    B.ctxLabel = "Sample data";
    B.el.query.value = "";
    palette();
    drawSource();
    loadPreset(B.store.assignments[cat] || (presetsOf(cat)[0] || {}).id);
  }

  const applyStore = (res) => { B.store = { presets: res.presets, assignments: res.assignments }; };

  const savePreset = (asNew) => guard(async () => {
    const p = currentPreset();
    const name = B.el.name.value.trim();
    const res = await api("POST", "/api/builder/presets", {
      id: asNew || !p || p.builtin ? undefined : p.id,
      name: asNew && p && name === p.name ? name + " (copy)" : name,
      category: B.category, template: B.el.template.value,
    });
    applyStore(res);
    B.presetId = res.preset.id;
    B.el.name.value = res.preset.name;
    syncPresetSelect();
    updateButtons();
    toast("Preset saved");
  });

  const deletePreset = guard(async () => {
    const p = currentPreset();
    if (!p || p.builtin || !window.confirm(`Delete the preset "${p.name}"?`)) return;
    applyStore(await api("DELETE", `/api/builder/presets/${enc(p.id)}`, {}));
    loadPreset((presetsOf(B.category)[0] || {}).id);
    toast("Preset deleted");
  });

  const toggleAssign = guard(async () => {
    const p = currentPreset();
    if (!p) return;
    const inUse = B.store.assignments[B.category] === p.id;
    applyStore(await api("PUT", "/api/builder/assignments", { category: B.category, preset_id: inUse ? "" : p.id }));
    syncPresetSelect();
    updateButtons();
    toast(inUse ? "Using the standard description for new uploads" : `"${p.name}" will be used for new ${catLabel(B.category)} uploads`);
  });

  const importFile = guard(async (file) => {
    if (!file) return;
    let data;
    try { data = JSON.parse(await file.text()); } catch (_) { throw new Error("That file is not valid JSON"); }
    const res = await api("POST", "/api/builder/import", data);
    applyStore(res);
    syncPresetSelect();
    toast(`Imported ${res.added.length} preset${res.added.length === 1 ? "" : "s"}`);
  });

  const lookup = guard(async () => {
    const query = B.el.query.value.trim();
    if (!query) throw new Error("Enter something to look up");
    B.el.fetch.disabled = true;
    try {
      const res = await api("POST", "/api/builder/lookup", { category: B.category, query, release: B.el.release.value.trim() });
      B.ctx = res.context;
      B.ctxLabel = res.label;
      B.mode = "lookup";
      drawSource();
      scheduleRender(true);
    } finally { B.el.fetch.disabled = false; }
  });

  /* ------------------------------------------------------------------ drawing */

  const QUERY_HINT = {
    movie: "Title (year) or TMDB id", moviepack: "Pack title or TMDB id",
    tv: "Show title (year) or TMDB id", anime: "Anime show title or TMDB id",
    animemovie: "Anime movie title or TMDB id", animemoviepack: "Anime movie pack title or TMDB id",
    music: "Artist - Album (Year) or MusicBrainz release id", audiobook: "Author - Title or ISBN", book: "Author - Title or ISBN",
  };

  function syncPresetSelect() {
    const sel = B.el.preset, assigned = B.store.assignments[B.category];
    sel.replaceChildren(presetsOf(B.category).map((p) =>
      h("option", { value: p.id }, p.name + (p.builtin ? " (built-in)" : "") + (assigned === p.id ? "   ★ used for new uploads" : ""))));
    sel.value = B.presetId;
    B.el.category.value = B.category;
  }

  function updateButtons() {
    const p = currentPreset(), dirty = isDirty();
    const inUse = p && B.store.assignments[B.category] === p.id;
    B.el.save.disabled = !p || p.builtin || !dirty;
    B.el.save.title = p && p.builtin ? "Built-in presets are read-only - use “Save as new”" : "";
    B.el.saveNew.disabled = !B.el.name.value.trim();
    B.el.del.disabled = !p || p.builtin;
    B.el.assign.disabled = !p || dirty;
    B.el.assign.title = dirty ? "Save the preset first" : "";
    B.el.assign.textContent = inUse ? "Stop using for new uploads" : "Use for new uploads";
    B.el.dirty.hidden = !dirty;
    const using = B.store.assignments[B.category];
    const usedName = using ? (B.store.presets.find((x) => x.id === using) || {}).name : "";
    B.el.status.textContent = using
      ? `New ${catLabel(B.category)} uploads use the preset “${usedName}”. The field checkboxes in Settings are ignored for them.`
      : `New ${catLabel(B.category)} uploads use the standard generator (Settings → Generated description). Pick a preset and choose “Use for new uploads” to switch.`;
  }

  function drawSource() {
    B.el.srcSample.classList.toggle("on", B.mode === "sample");
    B.el.srcLookup.classList.toggle("on", B.mode === "lookup");
    B.el.query.placeholder = QUERY_HINT[B.category];
    B.el.release.hidden = false;
    B.el.srcLabel.textContent = "Previewing: " + B.ctxLabel;
  }

  function drawPreview() {
    const r = B.result, el = B.el;
    el.error.hidden = !(r && !r.ok);
    el.error.textContent = r && !r.ok ? r.error : "";
    el.view.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.view === B.view));
    el.preview.className = "bd-preview " + B.bg + (B.view === "rendered" ? "" : " plain") + (r && !r.ok ? " stale" : "");
    if (!r || !r.ok) { el.notes.replaceChildren(); return; }
    el.count.textContent = `${r.length.toLocaleString()} characters`;
    el.notes.replaceChildren(notesFor(r));
    if (B.view === "rendered") previewInto(el.preview, r.text, B.images);
    else if (B.view === "source") el.preview.replaceChildren(h("pre", { class: "bd-source" }, r.text));
    else el.preview.replaceChildren(variablesTable());
  }

  function variablesTable() {
    const rows = B.meta.variables.filter((v) => B.allVars || v.categories.includes(B.category)).map((v) => {
      const value = B.ctx[v.key] || "";
      return h("tr", { class: value ? "" : "none" },
        h("td", {}, h("button", { class: "link", type: "button", title: "Insert into the template", onclick: () => insertText(`{{${v.key}}}`) }, `{{${v.key}}}`)),
        h("td", { class: "muted" }, v.label),
        h("td", { class: "val", title: value }, value ? clip(value.replace(/\s+/g, " "), 140) : "(empty)"));
    });
    return h("table", { class: "bd-vars" }, rows);
  }

  function palette() {
    const groups = new Map();
    for (const v of B.meta.variables) {
      if (!B.allVars && !v.categories.includes(B.category)) continue;
      if (!groups.has(v.group)) groups.set(v.group, []);
      groups.get(v.group).push(v);
    }
    B.el.palette.replaceChildren([...groups].map(([group, vars]) =>
      h("div", { class: "bd-group" }, h("span", { class: "bd-gname" }, group),
        vars.map((v) => h("button", { class: "bd-chip", type: "button", title: v.label, onclick: () => insertText(`{{${v.key}}}`) }, v.key)))));
  }

  function build() {
    const E = B.el;
    const btn = (label, onclick, attrs = {}) => h("button", { class: "btn small", type: "button", onclick, ...attrs }, label);
    const tool = (label, title, fn, cls = "") => h("button", { class: "btn small bd-tool " + cls, type: "button", title, onclick: fn }, label);

    E.category = h("select", { onchange: (e) => { if (!confirmDiscard()) { e.target.value = B.category; return; } setCategory(e.target.value); } },
      Object.entries(B.meta.categories).map(([k, v]) => h("option", { value: k }, v)));
    E.preset = h("select", { onchange: (e) => { if (!confirmDiscard()) { e.target.value = B.presetId; return; } loadPreset(e.target.value); } });
    E.name = h("input", { type: "text", maxLength: 80, placeholder: "Preset name", oninput: onTemplateInput });
    E.dirty = h("span", { class: "tag", hidden: true }, "unsaved changes");
    E.save = btn("Save", savePreset(false), { class: "btn small primary" });
    E.saveNew = btn("Save as new", savePreset(true));
    E.del = btn("Delete", deletePreset, { class: "btn small danger" });
    E.assign = btn("Use for new uploads", toggleAssign);
    E.status = h("div", { class: "muted small" });
    const file = h("input", { type: "file", accept: "application/json,.json", hidden: true, onchange: (e) => { importFile(e.target.files[0]); e.target.value = ""; } });

    E.template = h("textarea", { class: "bd-template", rows: 26, oninput: onTemplateInput });
    E.template.setAttribute("spellcheck", "false");
    E.palette = h("div", { class: "bd-palette" });
    E.error = h("div", { class: "bd-error", hidden: true });

    const sizes = h("select", { class: "bd-tool", title: "Wrap in [size]", onchange: (e) => { if (e.target.value) wrapSel(`[size=${e.target.value}]`, "[/size]", "text")(); e.target.value = ""; } },
      h("option", { value: "" }, "Size"), [12, 14, 16, 18, 20, 24, 26, 30].map((n) => h("option", { value: String(n) }, n + "px")));
    const color = h("input", { type: "color", class: "bd-color", title: "Wrap in [color]", value: "#2be598", onchange: (e) => wrapSel(`[color=${e.target.value}]`, "[/color]", "text")() });
    const toolbar = h("div", { class: "bd-toolbar" },
      tool("B", "Bold", wrapSel("[b]", "[/b]", "bold"), "b"), tool("I", "Italic", wrapSel("[i]", "[/i]", "italic"), "i"),
      tool("U", "Underline", wrapSel("[u]", "[/u]", "underline"), "u"), tool("S", "Strikethrough", wrapSel("[s]", "[/s]", "text"), "s"),
      sizes, color,
      tool("Center", "Center", wrapSel("[center]\n", "\n[/center]", "text")),
      tool("Quote", "Quote", wrapSel("[quote]\n", "\n[/quote]", "text")),
      tool("Spoiler", "Spoiler (collapsed)", wrapSel("[spoiler=Title]\n", "\n[/spoiler]", "text")),
      tool("Code", "Fixed-width block (NFO style)", wrapSel("[code]\n", "\n[/code]", "text")),
      tool("Img", "Image", wrapSel("[img]", "[/img]", "https://")),
      tool("URL", "Link", wrapSel("[url=https://]", "[/url]", "text")),
      tool("List", "Bullet list", wrapSel("[list]\n[*]", "\n[/list]", "item")),
      h("span", { class: "bd-sep" }),
      tool("{{#if}}", "Show a block only when a variable has a value", () => edit((sel) => ({ text: `{{#if variable}}\n${sel}\n{{/if}}`, from: 6, to: 14 }))),
      tool("{{else}}", "Alternative branch", () => insertText("{{else}}")));

    E.srcSample = btn("Sample data", () => { B.mode = "sample"; B.ctx = B.meta.samples[B.category]; B.ctxLabel = "Sample data"; drawSource(); scheduleRender(true); });
    E.srcLookup = btn("Look up", () => E.query.focus());
    E.query = h("input", { type: "text", class: "grow", onkeydown: (e) => { if (e.key === "Enter") lookup(); } });
    E.release = h("input", { type: "text", class: "grow", placeholder: "Release name (optional: fills source, resolution, group…)", onkeydown: (e) => { if (e.key === "Enter") lookup(); } });
    E.fetch = btn("Fetch", lookup, { class: "btn small primary" });
    E.srcLabel = h("div", { class: "muted small" });

    E.view = h("div", { class: "seg" },
      ...[["rendered", "Preview"], ["source", "BBCode"], ["vars", "Variables"]].map(([k, label]) =>
        h("button", { class: "btn small", type: "button", "data-view": k, onclick: () => { B.view = k; drawPreview(); } }, label)));
    E.count = h("span", { class: "muted small" });
    const imgToggle = h("label", { class: "chk small" }, h("input", { type: "checkbox", checked: B.images, onchange: (e) => { B.images = e.target.checked; drawPreview(); } }), "Load images");
    const bgSel = h("select", { onchange: (e) => { B.bg = e.target.value; drawPreview(); } }, h("option", { value: "dark" }, "Dark page"), h("option", { value: "light" }, "Light page"));
    const allToggle = h("label", { class: "chk small" }, h("input", { type: "checkbox", onchange: (e) => { B.allVars = e.target.checked; palette(); drawPreview(); } }), "All variables");
    E.notes = h("div", { class: "bd-notes" });
    E.preview = h("div", { class: "bd-preview dark" });

    const help = h("details", { class: "bd-help" }, h("summary", {}, "Template syntax"),
      h("p", { class: "small" }, "A template is BBCode with placeholders. ", h("code", {}, "{{title_year}}"), " prints a value. Lines whose placeholders are all empty are dropped automatically, so ",
        h("code", {}, "[b]Label:[/b] {{label}}"), " vanishes when the API has no label."),
      h("ul", { class: "small" },
        h("li", {}, h("code", {}, "{{#if a}}…{{/if}}"), ", ", h("code", {}, "{{#unless a}}…{{/unless}}"), ", ", h("code", {}, "{{else}}"), ", ", h("code", {}, "{{#if a or b}}"), " / ", h("code", {}, "and")),
        ...B.meta.filters.map((f) => h("li", {}, h("code", {}, "{{x|" + f.name + "}}"), " - ", f.help)),
        h("li", {}, "Text from the APIs is defanged: BBCode inside a synopsis is shown as text, never applied.")));

    E.root = h("div", { class: "bd" },
      h("div", { class: "panel bd-top" },
        h("div", { class: "row" },
          h("div", { class: "f" }, h("label", {}, "Category"), E.category),
          h("div", { class: "f grow" }, h("label", {}, "Preset"), E.preset),
          h("div", { class: "f grow" }, h("label", {}, "Name"), E.name), E.dirty),
        h("div", { class: "row" }, E.save, E.saveNew, E.del, E.assign, h("span", { class: "grow" }),
          h("a", { class: "btn small", href: "/aaodf-api/api/builder/export", download: "aaodf-description-presets.json", title: "Download your saved presets" }, "Export"),
          btn("Import", () => file.click()), file),
        E.status),
      h("div", { class: "bd-grid" },
        h("div", { class: "panel" }, h("h2", {}, "Template"), toolbar, E.template, E.error,
          h("details", { class: "bd-vardetails", open: true }, h("summary", {}, "Variables (click to insert)", " ", allToggle), E.palette), help),
        h("div", { class: "panel" }, h("h2", {}, "Preview"),
          h("div", { class: "row" }, E.srcSample, E.srcLookup, E.query, E.fetch),
          E.release, E.srcLabel,
          h("div", { class: "row bd-viewbar" }, E.view, imgToggle, bgSel, h("span", { class: "grow" }), E.count,
            btn("Copy BBCode", () => B.result && B.result.ok ? copyText(B.result.text) : toast("Nothing to copy", true))),
          E.notes, E.preview)));
    $("#tab-builder").replaceChildren(E.root);
  }

  async function show() {
    if (!B.built) {
      B.built = (async () => {
        const [meta, store] = await Promise.all([api("GET", "/api/builder/meta"), api("GET", "/api/builder/presets")]);
        B.meta = meta;
        applyStore(store);
        B.ctx = meta.samples[B.category];
        build();
        setCategory(B.category);
      })();
      B.built.catch(() => { B.built = false; });
    }
    try { await B.built; } catch (e) { toast(e.message, true); return; }
    palette();
    drawPreview();
  }

  /* ------------------------------------------------------------------ pre-upload picker */

  // Opened from the upload form: pick a preset for this job, see it filled with the job's real
  // variables, and hand the text back through apply(text).
  async function openForJob(job, apply) {
    let data;
    try { data = await api("GET", `/api/builder/job/${enc(job.id)}`); } catch (e) { toast(e.message, true); return; }
    if (!data.presets.length) { toast("No presets for this category yet", true); return; }

    let chosen = data.assigned || data.presets[0].id, last = null, seq = 0;
    const preview = h("div", { class: "bd-preview dark" });
    const notes = h("div", { class: "bd-notes" });
    const error = h("div", { class: "bd-error", hidden: true });
    const count = h("span", { class: "muted small" });
    let showImages = true;
    const select = h("select", { onchange: (e) => { chosen = e.target.value; draw(); } },
      data.presets.map((p) => h("option", { value: p.id }, p.name + (p.builtin ? " (built-in)" : "") + (p.id === data.assigned ? "  ★" : ""))));
    select.value = chosen;

    async function draw() {
      const mine = ++seq;
      const preset = data.presets.find((p) => p.id === chosen);
      const res = await render(preset.template, data.category, data.context);
      if (mine !== seq) return;
      last = res.ok ? res.text : null;
      error.hidden = res.ok;
      error.textContent = res.ok ? "" : res.error;
      apply$.disabled = !res.ok;
      if (!res.ok) { notes.replaceChildren(); return; }
      count.textContent = `${res.length.toLocaleString()} characters`;
      notes.replaceChildren(notesFor(res));
      previewInto(preview, res.text, showImages);
    }

    const close = () => { overlay.remove(); document.removeEventListener("keydown", onKey); };
    const onKey = (e) => { if (e.key === "Escape") close(); };
    const apply$ = h("button", { class: "btn primary", type: "button", onclick: () => { if (last == null) return; apply(last); close(); toast("Description replaced - review it, then upload"); } }, "Use this description");
    const overlay = h("div", { class: "picker-backdrop", onclick: (e) => { if (e.target === overlay) close(); } },
      h("div", { class: "panel picker bd-modal" },
        h("div", { class: "row" }, h("h2", { class: "grow" }, "Build the description: " + (data.release || catLabel(data.category))),
          h("button", { class: "btn small", type: "button", onclick: close }, "Close")),
        h("div", { class: "row" }, h("div", { class: "f grow" }, h("label", {}, "Preset"), select),
          h("label", { class: "chk small" }, h("input", { type: "checkbox", checked: true, onchange: (e) => { showImages = e.target.checked; draw(); } }), "Load images")),
        h("div", { class: "muted small" }, "Filled with this upload's own data (TMDB / MusicBrainz / Open Library, screenshots, release tags). It replaces the description box in the upload form; nothing is sent until you upload."),
        error, notes, preview,
        h("div", { class: "row" }, apply$, h("button", { class: "btn", type: "button", onclick: close }, "Cancel"), h("span", { class: "grow" }), count,
          h("button", { class: "btn small", type: "button", onclick: () => { close(); switchTab("builder"); } }, "Edit presets…"))));
    document.addEventListener("keydown", onKey);
    document.body.append(overlay);
    draw();
  }

  window.DescBuilder = { show, openForJob, bbToDom };
})();
