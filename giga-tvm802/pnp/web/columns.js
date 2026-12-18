// Column visibility for every data table: a "Columns" menu above each table lets the
// user hide and show columns. The choice is kept per table in localStorage, keyed by the
// table's header labels, so it survives reloads and re-rendered tables (e.g. bank lanes).
//
// Works with multi-row headers (rowspan / colspan, as in the board marks table): each
// body column gets a label from every header cell above it ("Mark 1 · Part"), group
// headers shrink their colspan as columns are hidden, and disappear when all are hidden.
// Body cells are hidden with a generated nth-child rule, so rows re-rendered by the other
// scripts are hidden too without any call from them. Body rows must not use colspan.
(() => {
  const STORE = "cols:";
  const styleEl = document.createElement("style");
  styleEl.id = "col-visibility";
  document.head.appendChild(styleEl);
  const rules = new Map(); // table key -> CSS text
  let nextId = 0;
  let openMenu = null;

  // Map the header rows onto a grid: for each leaf column, the header cells above it.
  function headerGrid(table) {
    const rows = table.tHead ? [...table.tHead.rows] : [];
    const grid = []; // grid[r][c] = cell
    rows.forEach((row, r) => {
      grid[r] = grid[r] || [];
      let c = 0;
      for (const cell of row.cells) {
        while (grid[r][c]) c++;
        const span = Number(cell.dataset.colspan || cell.colSpan) || 1;
        cell.dataset.colspan = span; // remember the authored span before we change it
        for (let dr = 0; dr < (cell.rowSpan || 1); dr++) {
          grid[r + dr] = grid[r + dr] || [];
          for (let dc = 0; dc < span; dc++) grid[r + dr][c + dc] = cell;
        }
        c += span;
      }
    });
    const ncols = Math.max(0, ...grid.map((g) => g.length));
    const cols = [];
    for (let c = 0; c < ncols; c++) {
      const cells = [...new Set(grid.map((g) => g[c]).filter(Boolean))];
      const parts = cells.map((x) => x.textContent.trim()).filter(Boolean);
      const leafEmpty = !cells.length || !cells[cells.length - 1].textContent.trim();
      let label = [...new Set(parts)].join(" · ");
      if (leafEmpty && parts.length) label += " · actions";
      // A column with no header text at all (row buttons) always stays visible.
      // <th data-col-default="hidden"> starts hidden until the user turns it on.
      const defaultHidden = cells.some((x) => x.dataset.colDefault === "hidden");
      cols.push({ index: c, label, cells, toggleable: parts.length > 0, defaultHidden });
    }
    return cols;
  }

  // No saved choice yet: start from the columns marked data-col-default="hidden".
  // A saved empty list means "show everything" and is kept, so defaults don't return.
  function load(key, cols) {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(STORE + key)); } catch (_) { /* fall through */ }
    if (Array.isArray(saved)) return new Set(saved);
    return new Set(cols.filter((c) => c.toggleable && c.defaultHidden).map((c) => c.label));
  }
  function save(key, hidden) {
    try { localStorage.setItem(STORE + key, JSON.stringify([...hidden])); }
    catch (_) { /* storage blocked: applies for this visit only */ }
  }

  function apply(table, state) {
    const { cols, hidden, id } = state;
    const off = cols.filter((c) => c.toggleable && hidden.has(c.label));
    // Body cells: one nth-child rule per hidden column.
    rules.set(id, off.map((c) =>
      `table[data-cols-id="${id}"] > tbody > tr > :nth-child(${c.index + 1}),` +
      `table[data-cols-id="${id}"] > tfoot > tr > :nth-child(${c.index + 1})`).join(",") +
      (off.length ? "{display:none}" : ""));
    styleEl.textContent = [...rules.values()].join("\n");
    // Header cells: shrink group spans, hide cells with nothing left under them.
    const offIdx = new Set(off.map((c) => c.index));
    const seen = new Map();
    for (const c of cols) for (const cell of c.cells) {
      const s = seen.get(cell) || { total: 0, shown: 0 };
      s.total++;
      if (!offIdx.has(c.index)) s.shown++;
      seen.set(cell, s);
    }
    for (const [cell, s] of seen) {
      cell.hidden = s.shown === 0;
      if (Number(cell.dataset.colspan) > 1) cell.colSpan = Math.max(1, s.shown);
    }
    const n = off.length;
    state.count.textContent = n ? `${n} hidden` : "";
    state.button.classList.toggle("has-hidden", n > 0);
  }

  function closeMenu() {
    if (!openMenu) return;
    openMenu.menu.hidden = true;
    openMenu.button.setAttribute("aria-expanded", "false");
    openMenu = null;
  }

  function buildMenu(table, state) {
    const { menu, cols, hidden } = state;
    menu.textContent = "";
    const head = document.createElement("div");
    head.className = "cols-menu-head";
    head.innerHTML = '<span>Show columns</span>';
    const all = document.createElement("button");
    all.type = "button";
    all.className = "btn btn-ghost btn-small";
    all.textContent = "Show all";
    all.addEventListener("click", () => {
      hidden.clear();
      save(state.key, hidden);
      apply(table, state);
      buildMenu(table, state);
    });
    head.appendChild(all);
    menu.appendChild(head);
    const list = document.createElement("div");
    list.className = "cols-menu-list";
    const toggleable = cols.filter((c) => c.toggleable);
    for (const c of toggleable) {
      const label = document.createElement("label");
      label.className = "cols-item";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = !hidden.has(c.label);
      box.addEventListener("change", () => {
        if (box.checked) hidden.delete(c.label);
        else hidden.add(c.label);
        // Keep at least one column visible.
        if (toggleable.every((t) => hidden.has(t.label))) {
          hidden.delete(c.label);
          box.checked = true;
          return;
        }
        save(state.key, hidden);
        apply(table, state);
      });
      label.append(box, document.createTextNode(c.label));
      list.appendChild(label);
    }
    menu.appendChild(list);
  }

  function setup(table) {
    if (table.dataset.colsId) return;
    const cols = headerGrid(table);
    if (cols.filter((c) => c.toggleable).length < 2) return; // nothing worth hiding
    const id = String(++nextId);
    table.dataset.colsId = id;
    const key = cols.map((c) => c.label).join("|");
    const anchor = table.parentElement.classList.contains("table-wrap") ? table.parentElement : table;

    // Reuse the bar if a script re-rendered just the table inside the same wrap.
    let bar = anchor.previousElementSibling;
    if (!bar || !bar.classList.contains("cols-bar")) {
      bar = document.createElement("div");
      bar.className = "cols-bar";
      anchor.before(bar);
    }
    bar.textContent = "";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-ghost btn-small cols-btn";
    button.setAttribute("aria-haspopup", "true");
    button.setAttribute("aria-expanded", "false");
    button.title = "Choose which columns this table shows";
    button.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-columns"/></svg>Columns';
    const count = document.createElement("span");
    count.className = "cols-count";
    button.appendChild(count);
    const menu = document.createElement("div");
    menu.className = "cols-menu";
    menu.hidden = true;
    menu.setAttribute("role", "group");
    menu.setAttribute("aria-label", "Visible columns");
    bar.append(button, menu);

    const state = { id, key, cols, hidden: load(key, cols), button, count, menu };
    // Forget saved labels that this table no longer has.
    for (const l of [...state.hidden]) if (!cols.some((c) => c.label === l)) state.hidden.delete(l);
    apply(table, state);

    button.addEventListener("click", (e) => {
      e.stopPropagation();
      const wasOpen = openMenu && openMenu.menu === menu;
      closeMenu();
      if (wasOpen) return;
      buildMenu(table, state);
      menu.hidden = false;
      button.setAttribute("aria-expanded", "true");
      openMenu = { menu, button };
      const first = menu.querySelector("input");
      if (first) first.focus();
    });
    menu.addEventListener("click", (e) => e.stopPropagation());
  }

  function scan(root) {
    if (root.matches && root.matches("table")) setup(root);
    if (root.querySelectorAll) for (const t of root.querySelectorAll("table")) setup(t);
  }

  // Drop CSS rules of tables that were removed (e.g. a bank re-rendered its lanes).
  function prune() {
    let changed = false;
    for (const id of [...rules.keys()]) {
      if (!document.querySelector(`table[data-cols-id="${id}"]`)) { rules.delete(id); changed = true; }
    }
    if (changed) styleEl.textContent = [...rules.values()].join("\n");
  }

  document.addEventListener("click", closeMenu);
  // Esc also closes the menu, but is never swallowed: it is the E-stop key in app.js.
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeMenu();
  }, true);

  scan(document.body);
  new MutationObserver((muts) => {
    let removed = false;
    for (const m of muts) {
      for (const n of m.addedNodes) if (n.nodeType === 1) scan(n);
      if (m.removedNodes.length) removed = true;
    }
    if (removed) prune();
  }).observe(document.body, { childList: true, subtree: true });
})();
