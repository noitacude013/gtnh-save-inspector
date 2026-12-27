/* gtnh-save-inspector GUI — vanilla JS, no external dependencies. */
(() => {
  "use strict";

  const TOKEN = new URLSearchParams(location.search).get("token") || "";
  const $ = (id) => document.getElementById(id);
  const state = {
    config: {},
    worlds: [],
    worldsRequest: 0,
    world: null,
    entries: [],
    scanRequest: 0,
    scanWorld: null,
    scanParams: null,
    scanScope: null,
    jobId: null,
    jobTimer: null,
    snapshots: [],
    snapshotsRequest: 0,
    importRequest: 0,
    report: null,
    diff: null,
    diffRequest: 0,
    diffParams: null,
    diffEntry: null,
    historyRequest: 0,
    currentRequest: 0,
    live: null,
    liveTimer: null,
    liveRequest: 0,
    findRequest: 0,
    watchForm: null,
    inspectRequest: 0,
    liveBusy: false,
    cleanup: null,
    lang: "zh",
    theme: "light",
    selectedEntry: null,
    detailRequest: 0,
    worldsDir: "",
    settingsRequest: 0,
    settingsSaving: false,
    settingsBaseline: null,
    scanStatusKey: "",
    scanStatusExtra: "",
    scanStatusUnit: "",
    scanProfile: "",
    scanProfileSource: "",
    scanAmbiguous: 0,
    machineCandidates: new Set(),
    machines: [],
    profiles: [],
    version: "",
    sortKey: null,
    sortDir: null,
    sortedEntries: null,
    views: {},
  };

  const BUILTIN_MACHINE_CLASSES = [
    "MTEEyeOfHarmony",
    "PurificationUnit",
    "QuantumComputer",
    "DataBank",
    "ResearchStation",
    "GTMultiblock",
    "GTMachine",
  ];

  // ---------------------------------------------------------------- helpers
  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setScanStatus(key, extra = "", unit = "") {
    state.scanStatusKey = key;
    state.scanStatusExtra = extra;
    state.scanStatusUnit = unit;
    $("browse-status").textContent = key
      ? t(key) + (extra ? " " + extra : "") + (unit ? " " + t(unit) : "")
      : "";
  }

  function renderScanProfile() {
    const node = $("browse-profile");
    if (!node) return;
    if (state.scanProfile) {
      const suffix = state.scanProfileSource === "pinned"
        ? " (" + t("browse.profilePinned") + ")"
        : state.scanProfileSource === "detected" ? " (" + t("browse.profileDetected") + ")" : "";
      node.textContent = t("browse.profile") + ": GTNH " + state.scanProfile + suffix;
    } else if (state.scanAmbiguous) {
      node.textContent = state.scanAmbiguous + " " + t("browse.ambiguous");
    } else {
      node.textContent = "";
    }
  }

  function updateWorldsMessage() {
    if (state.worldsDir === null || state.worldsDir === undefined) return;
    const suffix = state.worldsDir ? " · " + state.worldsDir : "";
    $("worlds-message").textContent = state.worlds.length + " " + t("worlds.count") + suffix;
  }

  function toast(message, isError = false) {
    const box = $("toast");
    box.textContent = message;
    box.className = "toast" + (isError ? " err" : "");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => box.classList.add("hidden"), 4500);
  }

  async function api(path, options = {}) {
    const headers = Object.assign({ "X-GTNH-Token": TOKEN }, options.headers || {});
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(path, Object.assign({}, options, { headers }));
    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      if (response.ok) throw new Error(t("app.invalidJson"));
      payload = null;
    }
    if (!response.ok) {
      const message = payload && payload.error ? payload.error : "HTTP " + response.status;
      throw new Error(message);
    }
    // Only restore numbers explicitly marked by the server. Decimal strings
    // in machine fields may contain the very same digits as an integer.
    for (const keys of payload?.integer_paths || []) {
      let node = payload;
      for (const key of keys.slice(0, -1)) {
        if (!Object.prototype.hasOwnProperty.call(node, key)) throw new Error(t("app.invalidJson"));
        node = node[key];
      }
      const last = keys[keys.length - 1];
      if (!Object.prototype.hasOwnProperty.call(node, last)) throw new Error(t("app.invalidJson"));
      node[last] = BigInt(node[last]);
    }
    return payload;
  }

  function evidenceText(value, indent) {
    return JSON.stringify(value, (_, item) => {
      if (typeof item !== "bigint") return item;
      return JSON.rawJSON ? JSON.rawJSON(String(item)) : String(item) + "n";
    }, indent);
  }

  function triggerDownload(url, name) {
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  function download(name) {
    triggerDownload(
      "/api/download?name=" + encodeURIComponent(name) + "&token=" + encodeURIComponent(TOKEN),
      name
    );
  }

  function downloadPath(path, name) {
    triggerDownload(
      "/api/download?path=" + encodeURIComponent(path) + "&token=" + encodeURIComponent(TOKEN),
      name
    );
  }

  function asLines(value) {
    // Preserve quoted values such as machine!="a,b" for the CLI parser.
    return (String(value || "").match(/(?:[^,\n"']|"[^"]*"|'[^']*'|["'])+/g) || [])
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function scanDimensions() {
    return asLines($("browse-dims").value).map((dim) => dim.replace(/^"([^"]*)"$/, "$1"));
  }

  function validateSelectors(ids) {
    for (const id of ids) {
      const input = $(id);
      if (!input.value.trim()) continue;
      if (!input.value.replaceAll(",", "").trim() ||
          (id === "browse-dims" && scanDimensions().some((dim) => !dim.replaceAll(",", "").trim()))) {
        input.focus();
        toast(t("app.emptySelector"), true);
        return false;
      }
    }
    return true;
  }

  const integerText = /^[+-]?\d+$/;

  function validIntegers(ids) {
    for (const id of ids) {
      const input = $(id);
      if (input.validity.badInput || (input.value && !integerText.test(input.value))) {
        input.focus();
        toast(t("live.integerRequired"), true);
        return false;
      }
    }
    return true;
  }

  function validLiveSelectors() {
    return validIntegers(["live-max", "live-interval", "live-min-delta"]) &&
      validateSelectors(["live-machine", "live-dims", "live-where", "live-until"]);
  }

  function rememberMachineClasses(entries) {
    for (const entry of entries || []) {
      const name = entry && entry.machine;
      if (name && name !== "GTMachine") state.machineCandidates.add(name);
    }
  }

  async function loadCatalog() {
    try {
      const data = await api("/api/machines");
      state.machines = data.machines || [];
      state.profiles = data.profiles || [];
      state.profileOverride = data.profile_override || "";
    } catch (error) {
      state.machines = [];
      state.profiles = [];
    }
    refreshMachineCandidates();
    fillProfileSelect();
    renderProfileOverride();
  }

  function renderProfileOverride() {
    $("cfg-profile-hint").textContent = state.profileOverride
      ? t("settings.override") + " " + state.profileOverride : t("settings.profileHint");
  }

  function fillProfileSelect() {
    const select = $("cfg-profile");
    if (!select) return;
    const current = select.value;
    const options = ['<option value="">' + esc(t("settings.profileAuto")) + "</option>"];
    for (const profile of state.profiles) {
      options.push(
        '<option value="' + esc(profile.pack) + '">' + esc("GTNH " + profile.pack) + "</option>"
      );
    }
    select.innerHTML = options.join("");
    const wanted = state.config.profile || current || "";
    select.value = wanted;
  }

  function refreshMachineCandidates() {
    const classes = new Set(BUILTIN_MACHINE_CLASSES);
    for (const machine of state.machines) {
      if (machine.label) classes.add(machine.label);
      if (machine.name && machine.name !== machine.label) classes.add(machine.name);
    }
    for (const name of state.machineCandidates) classes.add(name);
    for (const id of ["live-machine", "browse-mte"]) {
      const element = $(id);
      if (!element) continue;
      for (const name of element.value.split(",")) {
        if (name.trim()) classes.add(name.trim());
      }
    }
    const options = [...classes].sort((a, b) => a.localeCompare(b));
    const markup = options
      .map((name) => '<option value="' + esc(name) + '"></option>')
      .join("");
    for (const id of ["live-machine-options", "browse-machine-options"]) {
      const element = $(id);
      if (element) element.innerHTML = markup;
    }
  }

  function field(entry, name) {
    return (entry && entry.fields ? entry.fields[name] : undefined);
  }

  function progressText(entry) {
    const current = field(entry, "progress");
    const maximum = field(entry, "max");
    if (current === undefined || current === null) return "";
    return maximum ? current + "/" + maximum : String(current);
  }

  function displayValue(value) {
    if (value === undefined) return "—";
    return typeof value === "object" ? evidenceText(value) : String(value);
  }

  function dimId(label) {
    const text = String(label ?? "").trim();
    if (/^(overworld|world)$/i.test(text)) return 0;
    const match = /^(?:PERSONAL_DIM_|DIM_?)?(-?\d+)$/i.exec(text);
    return match ? Number(match[1]) : null;
  }

  function position(entry) {
    return (entry?.pos || []).join(",");
  }

  function entryLabel(entry) {
    return [entry.dim, "(" + position(entry) + ")", entry.machine].join(" ");
  }

  function scopeText(scope) {
    const status = scope?.status || "unknown";
    const parts = [t("scope." + status)];
    for (const reason of (Array.isArray(scope?.reasons) ? scope.reasons : [])) {
      const key = "reason." + reason;
      let message = t(key) === key ? String(reason) : t(key);
      const detail = reason === "ambiguous_profile" ? scope.ambiguous_ids :
        reason === "incomplete_sample" ? scope.failed_dims : scope[reason];
      if (Array.isArray(detail) && detail.length) message += " (" + detail.join(", ") + ")";
      if (typeof detail === "number" && detail) message += " (" + detail + ")";
      parts.push(message);
    }
    if (scope?.kind === "live") parts.push(t("scope.loaded"));
    if (scope?.recorded_dims_only) {
      const saved = scope.recorded_dims_only;
      const labels = saved === true ? (scope.dims || []).join(", ") :
        Object.entries(saved).map(([side, dims]) =>
          side.toUpperCase() + " " + (Array.isArray(dims) ? dims.join(", ") : "")).join(" / ");
      parts.push(t("scope.recorded") + (labels ? " (" + labels + ")" : ""));
    }
    return parts.join(" · ");
  }

  function renderScope(id, scope) {
    const box = $(id);
    box.textContent = scope ? scopeText(scope) : "";
    box.className = scope && scope.status !== "complete" ? "warn" : "muted";
  }

  // PowerShell single-quoted strings keep paths and filter operators literal.
  function psLiteral(text) {
    return "'" + text.replace(/['\u2018-\u201b]/g, (quote) => quote + quote) + "'";
  }

  function psArgument(text) {
    if (/^[a-zA-Z0-9._-]+$/.test(text)) return text;
    if (!text.includes('"') && !(/\s/.test(text) && text.endsWith("\\"))) return psLiteral(text);
    // Both legacy binders rebuild a native command line. Supply outer quotes
    // ourselves and double backslashes before each quote, including the last.
    // 5.1 counts doubled quotes in pairs. PowerShell 7 Legacy skips \".
    const native = (quote) => psLiteral('"' + text
      .replace(/(\\*)"/g, (_, slashes) => slashes.repeat(2) + quote)
      .replace(/\\+$/, (slashes) => slashes.repeat(2)) + '"');
    return "$(if ($PSVersionTable.PSVersion.Major -eq 5) { " + native('""') +
      " } elseif ($PSVersionTable.PSVersion -lt [version]'7.3' -or " +
      "$PSNativeCommandArgumentPassing -eq 'Legacy') { " + native('\\"') +
      " } else { " + psLiteral(text) + " })";
  }

  // A negative X in --pos needs the --pos=... form for argparse.
  function option(name, value) {
    if (value == null || value === "") return "";
    let text = String(value);
    if (name === "where" || name === "until") {
      // Both delimiters force string comparison in parse_where. Prefer the
      // form requiring no native double quotes on either PowerShell version.
      text = text.replace(/^([^!<>=]+(?:!=|[<>=]=?)\s*)"([^"']*)"(\s*)$/,
        (_, prefix, body, suffix) => prefix + "'" + body + "'" + suffix);
    }
    return "--" + name + (text.startsWith("-") ? "=" : " ") + psArgument(text);
  }

  function command(...parts) {
    return ["gtnh-inspect", ...parts.flat()].filter(Boolean).join(" ");
  }

  function scanCommand() {
    const p = state.scanParams;
    return command("scan", option("world", p.world),
      p.dims.map((dim) => option("dim", dim)), option("machine", p.mte),
      p.all && "--all", p.fast && "--fast", option("jobs", p.jobs),
      p.where.map((rule) => option("where", rule)),
      option("profile", state.scanProfile || "auto"), "--json", "--stats");
  }

  function showCommand(entry, world, profile) {
    return command("show", option("world", world), option("dim", entry.dim),
      option("pos", position(entry)), option("profile", profile || "auto"), "--strict", "--json");
  }

  function diffCommand() {
    const p = state.diffParams;
    return command("diff", option("a", p.a), option("b", p.b), option("machine", p.machine),
      option("ignore", p.ignore.join(",")), p.allow_partial && "--allow-partial", "--json");
  }

  function watchForm(params) {
    return JSON.stringify([params, state.profileOverride || state.config.profile || "auto"]);
  }

  function recordedWatch() {
    // An unchanged stopped watch is still useful as evidence. Once the user
    // edits the form, copying must target the next watch, not the old PID.
    return state.live?.watch && (livePending(state.live) || state.watchForm === watchForm(liveParams()))
      ? state.live.watch : null;
  }

  function watchCommand() {
    const recorded = recordedWatch();
    const p = recorded || liveParams();
    const profile = recorded
      ? recorded.profile || state.live?.scope?.profile || "auto"
      : state.profileOverride || state.config.profile || "auto";
    return command("probe", "watch", option("pid", p.pid),
      // A watch without a world uses numeric dimension labels. Do not
      // silently reapply a saved world when pasting this command in a shell.
      !p.world && "--no-config", !p.world && option("java", state.config.java),
      option("world", p.world), option("machine", p.machine),
      p.dims.map((dim) => option("dim", dimId(dim) ?? dim)), option("max", p.max),
      option("interval", p.interval), p.all && "--all", p.changes && "--changes",
      p.changes && option("min-delta", p.min_delta),
      p.where.map((rule) => option("where", rule)),
      p.until.map((rule) => option("until", rule)),
      option("profile", profile),
      "--jsonl");
  }

  async function copyText(value) {
    if (!value) return toast(t("app.noData"), true);
    try {
      await navigator.clipboard.writeText(value);
      toast(t("copy.done"));
    } catch (error) {
      // Some native WebViews do not grant Clipboard API access.
      const box = $("copy-text");
      box.value = value;
      const dialog = $("copy-dialog");
      if (dialog.showModal) dialog.showModal();
      else dialog.setAttribute("open", "");
      box.select();
    }
  }

  // All three lists page the actual result in memory. Filtering must never
  // mutate the result used by the export, snapshot or CLI actions.
  function setupTable(name, render) {
    const root = $(name + "-controls");
    root.appendChild($("result-controls").content.cloneNode(true));
    const view = { root, pageIndex: 0, pages: 1, render };
    state.views[name] = view;
    for (const node of root.querySelectorAll("[data-part]")) {
      node.id = name + "-" + (node.dataset.part === "status" ? "filter-status" : node.dataset.part);
      view[node.dataset.part] = node;
    }
    const move = (page) => {
      view.pageIndex = page;
      $(name + "-table").parentElement.scrollTop = 0;
      render();
    };
    view.first.onclick = () => move(0);
    view.prev.onclick = () => move(view.pageIndex - 1);
    view.next.onclick = () => move(view.pageIndex + 1);
    view.last.onclick = () => move(view.pages - 1);
    view.search.oninput = view.dim.onchange = view.status.onchange = view.size.onchange = () => move(0);
    view.clear.onclick = () => {
      resetTable(name);
      render();
      view.search.focus();
    };
  }

  function resetTable(name) {
    const view = state.views[name];
    view.search.value = view.dim.value = view.status.value = "";
    view.pageIndex = 0;
    $(name + "-table").parentElement.scrollTop = 0;
  }

  function setOptions(select, label, choices) {
    const markup = '<option value="">' + esc(label) + "</option>" +
      choices.map(([value, text]) => '<option value="' + esc(value) + '">' + esc(text) + "</option>").join("");
    if (select._options === markup) return;
    const previous = select.value;
    select.innerHTML = markup;
    if (choices.some(([key]) => key === previous)) select.value = previous;
    select._options = markup;
  }

  function matchesStatus(row, status) {
    if (row.status) return row.status === status;
    if (status === "recipe") return [true, 1, "1", "true"].includes(field(row, "recipeRunning"));
    if (status === "shutdown") return Boolean(field(row, "shutdown"));
    const active = field(row, "active");
    if ([true, 1, "1", "true"].includes(active)) return status === "active";
    if ([false, 0, "0", "false"].includes(active)) return status === "inactive";
    return status === "unknown";
  }

  function fieldPaths(fields, prefix = "", paths = []) {
    if (fields && typeof fields === "object" && !Array.isArray(fields)) {
      for (const key of Object.keys(fields)) {
        const path = prefix + key;
        paths.push(path);
        fieldPaths(fields[key], path + ".", paths);
      }
    }
    return paths;
  }

  const searchIndex = new WeakMap();
  function searchRecord(entry) {
    if (!searchIndex.has(entry)) {
      const text = [entry.dim, position(entry), entry.machine, entry.machine_before, field(entry, "mID"),
        field(entry, "machineDisplay"), field(entry, "machineDisplayZh"), field(entry, "machineCategory"),
        field(entry, "shutdown"), field(entry, "checkRecipe"),
        entry.status ? changeText(entry) : fieldPaths(entry.fields).join(" ")]
        .map((item) => item == null ? "" : displayValue(item)).join(" ").toLowerCase();
      searchIndex.set(entry, text);
    }
    return searchIndex.get(entry);
  }

  function tablePage(name, all, changes = false) {
    const view = state.views[name];
    if (view.source !== all || view.lang !== state.lang || view.changes !== changes) {
      const dims = new Set(all.map((row) => row.dim).filter(Boolean));
      // Keep an explicitly filtered dimension through an empty live sample.
      if (view.dim.value) dims.add(view.dim.value);
      setOptions(view.dim, t("table.dim"), [...dims].sort().map((dim) => [dim, dim]));
      const statuses = changes ? ["added", "removed", "changed"] :
        ["active", "inactive", "recipe", "shutdown", "unknown"];
      setOptions(view.status, t("table.status"), statuses.map((status) =>
        [status, t((changes ? "snap." : "table.") + status)]));
      view.lang = state.lang;
      view.source = all;
      view.changes = changes;
    }
    const search = view.search.value.trim().toLowerCase();
    const coords = /^\(?\s*(-?\d+)[,\s，]+(-?\d+)[,\s，]+(-?\d+)\s*\)?$/.exec(search);
    const pos = coords && coords.slice(1).map(Number).join(",");
    const dim = view.dim.value;
    const status = view.status.value;
    const filtered = Boolean(search || dim || status);
    const matches = !filtered ? all : all.filter((row) =>
      (!dim || row.dim === dim) && (!status || matchesStatus(row, status)) &&
      (!search || (pos ? position(row) === pos : searchRecord(row).includes(search))));
    const size = Number(view.size.value);
    view.pages = Math.max(1, Math.ceil(matches.length / size));
    view.pageIndex = Math.max(0, Math.min(view.pageIndex, view.pages - 1));
    const start = view.pageIndex * size;
    const rows = matches.slice(start, start + size);
    view.root.classList.toggle("hidden", !all.length && !filtered);
    view.range.textContent = (matches.length ? (start + 1) + "–" + (start + rows.length) : "0") +
      " / " + matches.length + (filtered ? " · " + t("table.total") + " " + all.length : "");
    view.page.textContent = (view.pageIndex + 1) + " / " + view.pages;
    view.first.disabled = view.prev.disabled = view.pageIndex === 0;
    view.last.disabled = view.next.disabled = view.pageIndex === view.pages - 1;
    view.clear.disabled = !filtered;
    view.hint.classList.toggle("hidden", !filtered || name === "snap");
    return rows;
  }

  function renderRows(table, rows, markup, choose) {
    const body = table.querySelector("tbody");
    const focused = body.contains(document.activeElement) ? document.activeElement.rowIndex - 1 : -1;
    body.innerHTML = markup;
    const select = (event) => {
      const row = event.target.closest("tr");
      if (!row) return;
      if (event.type === "keydown") {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
      }
      body.querySelector(".selected")?.classList.remove("selected");
      row.classList.add("selected");
      choose(rows[row.sectionRowIndex]);
    };
    body.onclick = body.onkeydown = select;
    if (focused >= 0 && body.rows[focused]) body.rows[focused].focus({ preventScroll: true });
  }

  // ---------------------------------------------------------------- i18n / theme
  function applyLang() {
    window.GTNH_LANG = state.lang;
    document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
    document.querySelectorAll("[data-i18n]").forEach((node) => {
      const key = node.dataset.i18n;
      const text = t(key);
      if (text && text !== key) node.textContent = text;
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((node) => {
      node.placeholder = t(node.dataset.i18nPlaceholder);
    });
    document.querySelectorAll("[data-i18n-label]").forEach((node) => {
      node.title = t(node.dataset.i18nLabel);
      node.setAttribute("aria-label", node.title);
    });
    $("lang-toggle").textContent = state.lang === "zh" ? "EN" : "中";
    applyTheme();
    if (state.worlds.length) renderWorlds();
    if (state.scanParams) renderEntries();
    if (state.diff) renderDiff();
    renderSnapshotInfo();
    renderCurrentWorld();
    renderProfileOverride();
    renderCleanup();
    if (state.report) renderReport();
    if (state.live) renderLive();
    updateWorldsMessage();
    if (state.scanStatusKey) {
      setScanStatus(state.scanStatusKey, state.scanStatusExtra, state.scanStatusUnit);
    }
    renderScanProfile();
    renderScope("browse-scope", state.scanScope);
    if (!state.snapshots.length) $("snap-status").textContent = t("snap.none");
    if ($("cfg-profile").options.length) $("cfg-profile").options[0].textContent = t("settings.profileAuto");
    if (state.configPath) renderAbout();
  }

  function applyTheme() {
    document.body.dataset.theme = state.theme;
    const toggle = $("theme-toggle");
    toggle.textContent = state.theme === "dark" ? "◑" : "◐";
    toggle.title = t("app.theme");
  }

  // ---------------------------------------------------------------- tabs
  function showTab(name) {
    document.querySelectorAll(".tab").forEach((tab) => {
      const active = tab.dataset.tab === name;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "panel-" + name);
    });
    if (name === "snapshots") refreshSnapshots();
    if (name === "settings") loadSettings();
  }

  // ---------------------------------------------------------------- worlds
  async function loadWorlds(directory) {
    const request = ++state.worldsRequest;
    const dirInput = $("worlds-dir");
    const dir = directory !== undefined ? directory : dirInput.value.trim();
    $("worlds-message").textContent = t("app.loading");
    try {
      const preferredPath = directory !== undefined ? state.config.world : null;
      const data = await api("/api/worlds?dir=" + encodeURIComponent(dir) +
        (preferredPath ? "&preferred=" + encodeURIComponent(preferredPath) : ""));
      if (request !== state.worldsRequest) return;
      state.worlds = data.worlds || [];
      state.worldsDir = data.dir || dir;
      dirInput.value = state.worldsDir;
      const current = state.world && state.worlds.find((world) => world.path === state.world.path);
      const preferred = state.worlds.find((world) => world.path === (data.preferred || state.config.world));
      // An explicit default may point outside the listed saves. Never silently
      // substitute a different save when applying preferences.
      const fromSettings = directory !== undefined;
      if (fromSettings && state.config.world && !preferred) {
        selectWorld(null);
        $("worlds-message").textContent = t("worlds.outside") + " " + state.config.world;
      } else {
        selectWorld((fromSettings ? preferred : current || preferred) || state.worlds[0] || null);
      }
    } catch (error) {
      if (request !== state.worldsRequest) return;
      state.worldsDir = null;
      $("worlds-message").textContent = error.message + " — " + t("worlds.hint");
      toast(error.message, true);
    }
  }

  function renderWorlds() {
    const list = $("worlds-list");
    if (!state.worlds.length) {
      list.innerHTML = '<div class="card muted">' + esc(t("worlds.empty")) + "</div>";
      return;
    }
    list.innerHTML = state.worlds
      .map((world, index) => {
        const selected = state.world && state.world.path === world.path ? " selected" : "";
        const kind = world.kind === "zip-backup" || world.backup ? t("worlds.backup") : t("worlds.directory");
        const dimensions = world.dims.length + " " +
          t(world.dims.length === 1 ? "worlds.dimension" : "worlds.dimensions");
        return (
          '<div class="card world-card' + selected + '" role="button" tabindex="0" data-index="' + index + '">' +
          '<div class="name">' + esc(world.name) + "</div>" +
          '<div class="meta">' + esc(kind) + " · " + esc(dimensions) + "</div>" +
          '<div class="meta">' + esc(world.path) + "</div>" +
          "</div>"
        );
      })
      .join("");
    const choose = (card) => selectWorld(state.worlds[Number(card.dataset.index)]);
    list.querySelectorAll(".world-card").forEach((card) => {
      card.addEventListener("click", () => choose(card));
      card.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          choose(card);
        }
      });
    });
  }

  function selectWorld(world) {
    const changed = (state.world && state.world.path) !== (world && world.path);
    state.world = world;
    if (changed) {
      ++state.currentRequest;
      $("snap-current-result").textContent = "";
      renderCurrentWorld();
      const previous = resetScan();
      if (previous) cancelObsoleteJob(previous);
    }
    renderWorlds();
    fillWorldSelects();
    updateWatchHint();
    $("browse-dims-hint").textContent = world ? world.dims.map((dim) =>
      dim.includes(",") ? JSON.stringify(dim) : dim).join(", ") : "";
    updateWorldsMessage();
  }

  function fillWorldSelects() {
    const options = state.worlds
      .map((world) => '<option value="' + esc(world.path) + '">' + esc(world.name) + "</option>")
      .join("");
    for (const id of ["browse-world", "live-world"]) {
      const select = $(id);
      if (!select) continue;
      select.innerHTML = '<option value="">' + esc(t("app.noWorld")) + "</option>" + options;
      if (state.world) select.value = state.world.path;
    }
  }

  // ---------------------------------------------------------------- browse
  async function cancelObsoleteJob(jobId) {
    try {
      await api("/api/jobs/" + jobId + "/cancel", { method: "POST", body: "{}" });
    } catch (ignored) {
      /* the previous job may already be finished */
    }
  }

  function resetScan() {
    const previous = state.scanStatusKey === "browse.scanning" ? state.jobId : null;
    // Invalidate even the POST that may still be waiting for a job ID.
    ++state.scanRequest;
    clearTimeout(state.jobTimer);
    state.jobTimer = null;
    state.jobId = null;
    state.entries = [];
    state.sortedEntries = null;
    state.scanScope = null;
    state.scanParams = null;
    renderScope("browse-scope", null);
    resetTable("browse");
    for (const id of ["browse-copy", "export-csv", "export-snapshot"]) $(id).disabled = true;
    showEntryDetail(null);
    state.scanWorld = null;
    state.scanProfile = "";
    state.scanProfileSource = "";
    state.scanAmbiguous = 0;
    setScanStatus("");
    renderScanProfile();
    $("browse-progress").style.width = "0%";
    renderEntries();
    $("browse-count").textContent = "";
    return previous;
  }

  async function startScan() {
    if (!state.world) {
      toast(t("app.noWorld"), true);
      return;
    }
    if (!$("browse-jobs").reportValidity()) return;
    const previous = resetScan();
    if (!validateSelectors(["browse-dims", "browse-mte", "browse-where"])) {
      if (previous) await cancelObsoleteJob(previous);
      return;
    }
    const request = state.scanRequest;
    state.scanWorld = state.world.path;
    setScanStatus("browse.scanning");
    state.scanParams = {
      world: state.scanWorld,
      dims: scanDimensions(),
      mte: $("browse-mte").value.trim() || null,
      where: asLines($("browse-where").value),
      jobs: Number($("browse-jobs").value || 1),
      all: $("browse-all").checked,
      fast: $("browse-fast").checked,
    };
    const body = JSON.stringify(state.scanParams);
    if (previous) await cancelObsoleteJob(previous);
    if (request !== state.scanRequest) return;
    try {
      const job = await api("/api/jobs/scan", { method: "POST", body });
      if (request !== state.scanRequest) {
        if (job.id !== state.jobId) cancelObsoleteJob(job.id);
        return;
      }
      state.jobId = job.id;
      pollScanJob(request, job.id);
    } catch (error) {
      if (request !== state.scanRequest) return;
      setScanStatus("browse.scanFailed", ": " + error.message);
      toast(error.message, true);
    }
  }

  async function pollScanJob(request, jobId) {
    if (request !== state.scanRequest || jobId !== state.jobId) return;
    try {
      const job = await api("/api/jobs/" + jobId);
      if (request !== state.scanRequest || jobId !== state.jobId) return;
      const percent = Math.round((job.progress || 0) * 100);
      $("browse-progress").style.width = percent + "%";
      if (job.status === "running") {
        setScanStatus("browse.scanning", percent + "%");
        state.jobTimer = setTimeout(() => pollScanJob(request, jobId), 400);
        return;
      }
      if (job.status === "error") {
        state.jobId = null;
        setScanStatus("browse.scanFailed", ": " + (job.error || ""));
        toast(job.error || t("browse.scanFailed"), true);
        return;
      }
      if (job.status === "cancelled") {
        state.jobId = null;
        setScanStatus("");
        toast(t("live.cancelled"));
        return;
      }
      state.entries = (job.result && job.result.entries) || [];
      state.sortedEntries = null;
      state.scanProfile = (job.result && job.result.profile) || "";
      state.scanProfileSource = (job.result && job.result.profile_source) || "";
      state.scanAmbiguous = (job.result && job.result.ambiguous) || 0;
      state.scanScope = job.result?.scope || { status: "unknown" };
      renderScope("browse-scope", state.scanScope);
      for (const id of ["browse-copy", "export-csv", "export-snapshot"]) $(id).disabled = false;
      rememberMachineClasses(state.entries);
      refreshMachineCandidates();
      renderEntries();
      setScanStatus("browse.done", "· " + state.entries.length, "browse.entries");
      renderScanProfile();
    } catch (error) {
      if (request !== state.scanRequest || jobId !== state.jobId) return;
      setScanStatus("browse.scanFailed", "· " + error.message);
      toast(error.message, true);
    }
  }

  function sortValue(entry, key) {
    const value = field(entry, key);
    if (typeof value === "bigint") return value;
    if (typeof value === "string" && /^-?\d+$/.test(value)) return BigInt(value);
    return typeof value === "number" && Number.isFinite(value) ? value : null;
  }

  function displayedEntries() {
    if (!state.sortKey || !state.sortDir) return state.entries;
    if (state.sortedEntries) return state.sortedEntries;
    const rows = state.entries.slice();
    const factor = state.sortDir === "asc" ? 1 : -1;
    rows.sort((left, right) => {
      const a = sortValue(left, state.sortKey);
      const b = sortValue(right, state.sortKey);
      if (a === null && b === null) return 0;
      if (a === null) return 1;
      if (b === null) return -1;
      if (a === b || (a <= b && a >= b)) return 0;
      return a < b ? -factor : factor;
    });
    state.sortedEntries = rows;
    return state.sortedEntries;
  }

  function toggleSort(key) {
    state.sortedEntries = null;
    state.views.browse.pageIndex = 0;
    $("browse-table").parentElement.scrollTop = 0;
    if (state.sortKey !== key) {
      state.sortKey = key;
      state.sortDir = "asc";
    } else if (state.sortDir === "asc") {
      state.sortDir = "desc";
    } else {
      state.sortKey = null;
      state.sortDir = null;
    }
    renderEntries();
    $("browse-table").querySelector('th[data-sort="' + key + '"]').focus({ preventScroll: true });
  }

  function column(name) {
    const label = t("column." + name);
    return "<th>" + esc(label === "column." + name ? name : label) + "</th>";
  }

  function renderEntries() {
    const table = $("browse-table");
    const sortable = new Set(["progress", "totalRun"]);
    const columns = ["dim", "pos", "machine", "progress", "totalRun", "shutdown", "checkRecipe"];
    table.querySelector("thead").innerHTML =
      "<tr>" + columns.map((name) => {
        if (!sortable.has(name)) return column(name);
        const active = state.sortKey === name;
        const direction = active ? state.sortDir : null;
        const arrow = direction === "asc" ? "↓" : direction === "desc" ? "↑" : "↕";
        const aria = direction === "asc" ? "ascending" : direction === "desc" ? "descending" : "none";
        return '<th data-sort="' + name + '" class="sortable" role="button" tabindex="0" aria-sort="' +
          aria + '">' + esc(name) + '<span class="sort-indicator">' + arrow + "</span></th>";
      }).join("") + "</tr>";
    const rows = tablePage("browse", displayedEntries());
    if (state.selectedEntry && !rows.includes(state.selectedEntry)) showEntryDetail(null);
    const markup = rows
      .map((entry, index) => {
        const cells = [
          entry.dim,
          "(" + (entry.pos || []).join(",") + ")",
          entry.machine,
          progressText(entry),
          field(entry, "totalRun"),
          field(entry, "shutdown"),
          field(entry, "checkRecipe"),
        ];
        const selected = entry === state.selectedEntry ? ' class="selected"' : "";
        return (
          '<tr data-index="' + index + '" tabindex="0"' + selected + ">" +
          cells.map((cell) => "<td>" + esc(displayValue(cell ?? "")) + "</td>").join("") +
          "</tr>"
        );
      })
      .join("");
    renderRows(table, rows, markup, showEntryDetail);
    $("browse-count").textContent = state.entries.length + " " + t("browse.entries");
    table.querySelectorAll("th[data-sort]").forEach((header) => {
      const activate = () => toggleSort(header.dataset.sort);
      header.addEventListener("click", activate);
      header.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          activate();
        }
      });
    });
  }

  function showEntryDetail(entry) {
    // Even returning to the same entry must invalidate its old raw request.
    ++state.detailRequest;
    state.selectedEntry = entry;
    $("detail-actions").classList.toggle("hidden", !entry);
    $("detail-live").disabled = dimId(entry?.dim) === null;
    $("detail-raw-box").classList.add("hidden");
    $("detail-raw-box").textContent = "";
    if (!entry) {
      $("detail-pos").textContent = "";
      $("detail-body").innerHTML = '<span class="muted" data-i18n="browse.selectHint">' +
        esc(t("browse.selectHint")) + "</span>";
      return;
    }
    const fields = entry.fields || {};
    const display = fields.machineDisplay || "";
    const category = fields.machineCategory || "";
    $("detail-pos").textContent =
      entryLabel(entry) +
      (display && display !== entry.machine ? " · " + display : "") +
      (category ? " · " + category : "");
    const preferred = ["progress", "max", "totalRun", "lastWorkingTick", "idleSinceStop",
      "mEUT", "mEfficiency", "shutdown", "checkRecipe", "active", "works"];
    const rank = (key) => {
      const index = preferred.indexOf(key);
      return index === -1 ? preferred.length : index;
    };
    const keys = Object.keys(fields).sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
    const rows = keys
      .filter((key) => fields[key] !== undefined)
      .map(
        (key) =>
          '<div class="k">' + esc(key) + '</div><div class="v">' +
          esc(evidenceText(fields[key])) + "</div>"
      )
      .join("");
    const omitted = Object.keys(entry.preview_hashes || {});
    const notes = [
      entry.invalid_fields?.length ? t("reason.invalid_fields") + " · " + entry.invalid_fields.join(", ") : "",
      omitted.length ? t("browse.preview") + " · " + omitted.join(", ") : "",
    ].filter(Boolean).map((message) => '<div class="warn">' + esc(message) + "</div>").join("");
    $("detail-body").innerHTML = notes + '<div class="kv">' + rows + "</div>";
  }

  async function showRawNbt() {
    const entry = state.selectedEntry;
    if (!entry) return;
    const request = ++state.detailRequest;
    try {
      const worldPath = state.scanWorld || (state.world ? state.world.path : "");
      const detail = await api(
        "/api/entry?world=" + encodeURIComponent(worldPath) +
        "&dim=" + encodeURIComponent(entry.dim) +
        "&pos=" + encodeURIComponent((entry.pos || []).join(",")) +
        "&profile=" + encodeURIComponent(state.scanProfile || "unresolved")
      );
      if (request !== state.detailRequest) return;
      const box = $("detail-raw-box");
      box.textContent = rawPreview(detail);
      box.classList.toggle("hidden");
    } catch (error) {
      if (request !== state.detailRequest) return;
      // Never leave an old successful value visible after a failed re-read.
      const box = $("detail-raw-box");
      box.textContent = "";
      box.classList.add("hidden");
      toast(error.message, true);
    }
  }

  async function exportCurrent(format) {
    if (!state.jobId) {
      toast(t("browse.scan"), true);
      return;
    }
    try {
      const result = await api("/api/export", {
        method: "POST",
        body: JSON.stringify({ job_id: state.jobId, format }),
      });
      if (format === "snapshot") {
        await refreshSnapshots();
        toast(t("browse.saved") + (result.path ? ": " + result.path : ""));
      } else {
        toast(t("browse.exported") + ": " + (result.path || result.file));
        if (result.path) {
          downloadPath(result.path, result.file);
        } else {
          download(result.file);
        }
      }
    } catch (error) {
      toast(error.message, true);
    }
  }

  // ---------------------------------------------------------------- snapshots
  function selectedSnapshot(side) {
    const path = $("snap-" + side).value;
    return state.snapshots.find((snapshot) => snapshot.path === path);
  }

  function diffParams() {
    return {
      a: $("snap-a").value, b: $("snap-b").value, require_distinct: true,
      a_revision: selectedSnapshot("a")?.revision,
      b_revision: selectedSnapshot("b")?.revision,
      ignore: asLines($("snap-ignore").value),
      machine: $("snap-machine").value.trim() || null,
      allow_partial: $("snap-partial").checked,
    };
  }

  function renderSnapshotInfo() {
    for (const side of ["a", "b"]) {
      const snapshot = selectedSnapshot(side);
      const info = $("snap-info-" + side);
      const select = $("snap-" + side);
      $("snap-download-" + side).disabled = !snapshot;
      select.title = snapshot?.path || "";
      info.textContent = snapshot ? [
        snapshot.managed === false ? t("snap.external") : t("snap.kept"),
        snapshot.world || snapshot.source, snapshot.captured, scopeText(snapshot.scope || snapshot.meta?.scope),
      ].filter(Boolean).join(" · ") : "";
      $("snap-label-" + side).textContent = snapshot ?
        t("snap." + side) + " · " + snapshot.path.split(/[\\/]/).pop() : t("snap." + side);
    }
    const a = $("snap-a").value;
    const b = $("snap-b").value;
    $("snap-diff").disabled = !a || !b || a === b;
    if (state.snapshots.length && $("snap-diff").disabled) $("snap-status").textContent = t("snap.distinct");
  }

  function clearDiff() {
    ++state.diffRequest;
    state.diff = null;
    state.diffParams = null;
    $("snap-copy").disabled = $("snap-copy-summary").disabled = true;
    closeHistory();
    resetTable("snap");
    state.views.snap.source = null;
    $("snap-results").classList.add("hidden");
    $("snap-status").textContent = state.snapshots.length ? "" : t("snap.none");
    for (const id of ["snap-meta-body", "snap-summary", "snap-scope"]) $(id).textContent = "";
    $("snap-meta").open = false;
    $("snap-table").querySelector("tbody").replaceChildren();
    renderSnapshotInfo();
  }

  async function refreshSnapshots() {
    const request = ++state.snapshotsRequest;
    try {
      const data = await api("/api/snapshots");
      if (request !== state.snapshotsRequest) return;
      // Read the current selection *after* the fetch so a pending refresh
      // cannot revert a choice the user made while the list was loading.
      const before = diffParams();
      const previousCount = state.snapshots.length;
      state.snapshots = data.snapshots || [];
      const options = state.snapshots.map((snapshot) =>
        '<option value="' + esc(snapshot.path) + '">' +
        esc(snapshot.path.split(/[\\/]/).pop()) + " · " + esc(snapshot.entries) + "</option>"
      ).join("");
      for (const side of ["a", "b"]) {
        const select = $("snap-" + side);
        select.innerHTML = options;
        if (select.options.length) {
          // The second import can be the older file. Initialize *both*
          // sides from capture order when the first pair becomes available.
          const expand = previousCount < 2 && state.snapshots.length > 1;
          if (!expand && state.snapshots.some((snapshot) => snapshot.path === before[side])) {
            select.value = before[side];
          } else if (!expand && previousCount >= 2 && state.snapshots.length >= 2) {
            // Replacing a missing side with an arbitrary file changes the test.
            select.selectedIndex = -1;
          } else {
            select.selectedIndex = side === "a" ? 0 : select.options.length - 1;
          }
        }
      }
      if (!state.snapshots.length || JSON.stringify(before) !== JSON.stringify(diffParams())) clearDiff();
      else renderSnapshotInfo();
    } catch (error) {
      if (request === state.snapshotsRequest) toast(error.message, true);
    }
  }

  function downloadSnapshot(which) {
    const select = $(which === "a" ? "snap-a" : "snap-b");
    const path = select.value;
    if (!path) {
      toast(t("snap.none"), true);
      return;
    }
    const url = "/api/download?path=" + encodeURIComponent(path) +
      "&revision=" + encodeURIComponent(selectedSnapshot(which)?.revision || "") +
      "&token=" + encodeURIComponent(TOKEN);
    const link = document.createElement("a");
    link.href = url;
    link.download = path.split(/[\\/]/).pop();
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  function clearReport() {
    state.report = null;
    $("snap-report").classList.add("hidden");
    for (const id of ["report-summary", "report-path", "report-scope", "report-files", "report-body"]) {
      $(id).replaceChildren();
    }
  }

  async function importSnapshot() {
    const path = $("snap-import-path").value.trim();
    if (!path) return;
    const request = ++state.importRequest;
    clearReport();
    try {
      const data = await api("/api/snapshots/import", {
        method: "POST", body: JSON.stringify({ path }),
      });
      if (request !== state.importRequest) return;
      if ($("snap-import-path").value.trim() === path) $("snap-import-path").value = "";
      if (data.report) {
        state.report = data;
        renderReport();
        return;
      }
      await refreshSnapshots();
      toast(t("snap.imported"));
    } catch (error) {
      if (request === state.importRequest) {
        clearReport();
        toast(t("snap.importFailed") + " · " + error.message, true);
      }
    }
  }

  function renderReport() {
    const { path, report } = state.report;
    $("snap-report").classList.remove("hidden");
    $("report-summary").textContent = [report.command, report.status, report.reason,
      report.exit_code == null ? null : "exit " + report.exit_code, report.captured]
      .filter(Boolean).join(" · ");
    $("report-path").textContent = path;
    renderScope("report-scope", report.scope || null);
    // Report contents, including any paths, are untrusted text. Never open
    // a referenced file or change a comparison automatically.
    const files = $("report-files");
    files.replaceChildren();
    for (const key of ["snapshot", "a", "b", "history"]) {
      const target = report.evidence?.[key] ?? report[key];
      if (!target || typeof target !== "string") continue;
      const row = document.createElement("div");
      row.className = "row";
      const button = document.createElement("button");
      button.textContent = t("report.copyPath");
      button.onclick = () => copyText(target);
      row.append(key + " · " + target, button);
      files.appendChild(row);
    }
    $("report-body").textContent = evidenceText(report, 2);
  }

  async function runDiff() {
    clearDiff();
    if (!validateSelectors(["snap-machine", "snap-ignore"])) return;
    const params = diffParams();
    if (!params.a || !params.b || params.a === params.b) return toast(t("snap.distinct"), true);
    const request = state.diffRequest;
    const body = JSON.stringify(params);
    const current = () => request === state.diffRequest && body === JSON.stringify(diffParams());
    $("snap-status").textContent = t("app.loading");
    try {
      const result = await api("/api/diff", { method: "POST", body });
      if (!current()) return;
      state.diff = result;
      state.diffParams = params;
      $("snap-copy").disabled = $("snap-copy-summary").disabled = false;
      renderDiff();
    } catch (error) {
      if (!current()) return;
      $("snap-status").textContent = error.message;
      toast(error.message, true);
    }
  }

  function numericDelta(before, after) {
    const integer = (value) => Number.isSafeInteger(value) || typeof value === "bigint";
    if (integer(before) && integer(after)) return BigInt(after) - BigInt(before);
    return null;
  }

  function diffPath(parent, key) {
    // A literal "n.k" and two nested keys n → k may both change in one row.
    if (!key || /[.\[\]"\\\s]/.test(key)) return parent + "[" + JSON.stringify(key) + "]";
    return parent ? parent + "." + key : key;
  }

  function fieldLines(lines, path, before, after, delta, depth = 0, childDeltas) {
    if (before === after) return;
    const object = (value) => value !== null && typeof value === "object";
    const sameShape = object(before) && object(after) && Array.isArray(before) === Array.isArray(after);
    if (depth < 32 && (sameShape || (before == null && object(after)) || (after == null && object(before)))) {
      const keys = new Set([...Object.keys(before || {}), ...Object.keys(after || {})]);
      const value = (obj, key) =>
        obj && Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined;
      if (keys.size) {
        for (const key of keys) {
          const next = Array.isArray(before ?? after) ? path + "[" + key + "]" : diffPath(path, key);
          fieldLines(lines, next, value(before, key), value(after, key), childDeltas?.get(key), depth + 1);
        }
        return;
      }
      if (sameShape) return;
    }
    // Explicit null means the backend could not prove an exact difference.
    // Nested fields have no delta, so only derive exact integer differences.
    const difference = delta === undefined ? numericDelta(before, after) : delta;
    const known = typeof difference === "bigint" || Number.isFinite(difference);
    const suffix = known ? " (" + (difference > 0 ? "+" : "") + difference + ")" : "";
    const label = (value) => value === undefined ? t("snap.absentField") :
      typeof value === "string" ? JSON.stringify(value) : displayValue(value);
    lines.push(path + " " + label(before) + " → " + label(after) + suffix);
  }

  function mirroredChanges(fields) {
    // A flattened alias may contain literal dots. Render its actual child
    // once, preserving the backend delta even for fractional readings.
    const mirrored = new Set();
    const deltas = new Map();
    for (const [name, alias] of Object.entries(fields)) {
      if (!alias?.alias_of || !name.startsWith(alias.alias_of + ".")) continue;
      const parent = fields[alias.alias_of];
      if (!parent) continue;
      const key = name.slice(alias.alias_of.length + 1);
      const matches = ["before", "after"].every((side) => {
        const obj = parent[side];
        if (obj != null && (typeof obj !== "object" || Array.isArray(obj))) return false;
        const present = obj != null && Object.prototype.hasOwnProperty.call(obj, key);
        if (present) return alias[side + "_present"] !== false && obj[key] === alias[side];
        return alias[side + "_present"] !== true && alias[side] == null;
      });
      if (!matches) continue;
      mirrored.add(alias);
      if (!deltas.has(parent)) deltas.set(parent, new Map());
      deltas.get(parent).set(key, alias.delta);
    }
    return { mirrored, deltas };
  }

  function changeText(change) {
    const lines = [];
    if (change.selection_changed) {
      const match = (value) => t(value ? "snap.matched" : "snap.unmatched");
      lines.push(match(change.matched_before) + " → " + match(change.matched_after));
    }
    if (change.machine_before != null && change.machine_before !== change.machine_after) {
      lines.push("machine " + change.machine_before + " → " + change.machine_after);
    }
    if (change.runtime_class_before !== change.runtime_class_after) {
      fieldLines(lines, "runtime_class", change.runtime_class_before, change.runtime_class_after);
    }
    const raw = change.fields?.raw;
    const idField = change.fields?.mID || change.fields?.["raw.mID"];
    if (change.identity_changed && change.machine_id_before !== change.machine_id_after &&
        !idField && raw?.before?.mID === raw?.after?.mID) {
      lines.push("mID " + displayValue(change.machine_id_before) + " → " + displayValue(change.machine_id_after));
    }
    const { mirrored, deltas } = mirroredChanges(change.fields || {});
    for (const [name, values] of Object.entries(change.fields || {})) {
      if (!values || mirrored.has(values)) continue;
      if (values.preview_path) {
        lines.push(values.preview_path + " · " + t("snap.omitted"));
      } else {
        const before = values.before_present === false ? undefined : values.before;
        const after = values.after_present === false ? undefined : values.after;
        const path = values.preview_masks ? name : diffPath("", name);
        fieldLines(lines, path, before, after, values.delta, 0, deltas.get(values));
      }
    }
    return lines.join("\n");
  }

  function changeRows(table, rows, selected, choose) {
    table.querySelector("thead").innerHTML =
      "<tr>" + ["status", "dim", "pos", "machine", "fields"].map(column).join("") + "</tr>";
    const markup = rows.map((change) =>
      '<tr tabindex="0"' + (selected(change) ? ' class="selected"' : "") + ">" +
      '<td><span class="badge ' + esc(change.status) + '">' +
      esc(t("snap." + change.status)) + (change.uncertain ? " ?" : "") + "</span></td>" +
      "<td>" + esc(change.dim) + "</td><td>(" + esc(position(change)) + ")</td>" +
      "<td>" + esc(change.machine) + '</td><td class="change-fields">' +
      esc(changeText(change)) + "</td></tr>"
    ).join("");
    renderRows(table, rows, markup, choose);
  }

  function comparisonText(comparison, changes) {
    const info = comparison || { status: "unknown" };
    const parts = [scopeText(info)];
    if (info.preview_warning && !info.reasons?.includes("preview_unverified")) {
      const count = info.preview_unverified ? " (" + info.preview_unverified + ")" : "";
      parts.push(t("reason.preview_unverified") + count);
    }
    if (info.compared != null) parts.push(t("scope.compared") + " " + info.compared);
    const missing = info.unobserved || {};
    if (info.unobserved_fields) parts.push(t("scope.missingValues") + " " + info.unobserved_fields);
    if (missing.a_only || missing.b_only) {
      parts.push(t("scope.oneSide") + " A " + (missing.a_only || 0) + " / B " + (missing.b_only || 0));
    }
    if (info.status !== "comparable") {
      parts.push(changes.some((row) => row.uncertain) ? t("scope.caution") : t("scope.intersection"));
    }
    return parts.join(" · ");
  }

  function renderDiff() {
    const result = state.diff;
    if (!result) return;
    const changes = result.changes || [];
    const counts = { added: 0, removed: 0, changed: 0 };
    for (const change of changes) counts[change.status]++;
    $("snap-results").classList.remove("hidden");
    $("snap-summary").textContent = changes.length + " " + t("snap.summary") + " · " +
      Object.entries(counts).map(([status, count]) => count + " " + t("snap." + status)).join(" · ");
    $("snap-scope").className = result.comparison?.status === "comparable" && !result.comparison.preview_warning ? "muted" : "warn";
    $("snap-scope").textContent = comparisonText(result.comparison, changes);
    const metaDiff = result.meta_diff || {};
    $("snap-meta").classList.toggle("hidden", !Object.keys(metaDiff).length);
    $("snap-meta-body").textContent = evidenceText(metaDiff, 2);
    const rows = tablePage("snap", changes, true);
    if (state.diffEntry && !rows.includes(state.diffEntry)) closeHistory();
    changeRows($("snap-table"), rows, (entry) => entry === state.diffEntry, showHistory);
    let status = "";
    if (!changes.length) {
      status = result.comparison?.status !== "comparable" ? t("snap.noComparableDiff") :
        result.comparison.preview_warning ? t("snap.noPreviewDiff") :
        t(state.diffParams.ignore.length ? "snap.noDiffIgnore" : "snap.noDiff");
    }
    $("snap-status").textContent = status;
  }

  function closeHistory() {
    ++state.historyRequest;
    ++state.currentRequest;
    state.diffEntry = null;
    $("snap-detail").classList.add("hidden");
    $("snap-table").querySelector(".selected")?.classList.remove("selected");
    for (const id of ["snap-detail-pos", "snap-before", "snap-after", "snap-current-result"]) {
      $(id).textContent = "";
    }
  }

  function renderCurrentWorld() {
    $("snap-current-world").textContent = state.world?.path || t("app.noWorld");
    $("snap-current").disabled = $("snap-copy-show").disabled = !state.world;
  }

  function showHistory(entry) {
    const request = ++state.historyRequest;
    ++state.currentRequest;
    state.diffEntry = entry;
    $("snap-detail").classList.remove("hidden");
    $("snap-current-result").textContent = "";
    $("snap-detail-pos").textContent = entryLabel(entry);
    $("snap-live").disabled = dimId(entry.dim) === null;
    renderCurrentWorld();
    for (const side of ["a", "b"]) {
      const box = side === "a" ? $("snap-before") : $("snap-after");
      box.textContent = t("app.loading");
      const params = new URLSearchParams({
        path: state.diffParams[side], dim: entry.dim, pos: position(entry),
        revision: state.diff.revisions?.[side] || state.diffParams[side + "_revision"] || "",
      });
      api("/api/snapshots/entry?" + params).then((data) => {
        if (request !== state.historyRequest) return;
        box.textContent = data.entry ? evidenceText(data.entry, 2) : t("snap.absent");
      }).catch((error) => {
        if (request === state.historyRequest) box.textContent = t("app.error") + " · " + error.message;
      });
    }
    $("snap-detail").scrollIntoView?.({ block: "nearest" });
  }

  function rawPreview(detail) {
    const note = detail.position_scope === "chunk" ? t("browse.chunkPreview") + "\n\n" : "";
    return note + evidenceText(detail.raw, 2);
  }

  async function readCurrent() {
    const entry = state.diffEntry;
    if (!entry || !state.world) return;
    const request = ++state.currentRequest;
    const params = new URLSearchParams({
      world: state.world.path, dim: entry.dim, pos: position(entry),
    });
    const box = $("snap-current-result");
    box.textContent = t("app.loading");
    try {
      const result = await api("/api/entry?" + params);
      if (request === state.currentRequest) box.textContent = rawPreview(result);
    } catch (error) {
      if (request === state.currentRequest) box.textContent = t("app.error") + " · " + error.message;
    }
  }

  // ---------------------------------------------------------------- live
  async function findGames() {
    const request = ++state.findRequest;
    const original = $("live-pid").value;
    try {
      const data = await api("/api/probe/find?refresh=1");
      if (request !== state.findRequest) return;
      const games = data.games || [];
      const host = $("live-games");
      host.replaceChildren();
      if (!games.length) {
        host.textContent = t("live.noGame");
        return;
      }
      const label = (game) => "PID " + game.pid + " · " + (game.instance || "GTNH");
      if (games.length > 1) {
        const prompt = document.createElement("span");
        prompt.dataset.i18n = "live.chooseGame";
        prompt.textContent = t("live.chooseGame");
        host.appendChild(prompt);
        for (const game of games) {
          const choice = document.createElement("button");
          choice.type = "button";
          choice.className = "ghost";
          choice.textContent = label(game);
          choice.title = game.game_dir || "";
          choice.onclick = () => setLivePid(game.pid);
          host.appendChild(choice);
        }
        return;
      }
      host.textContent = label(games[0]);
      if (original === $("live-pid").value && !state.liveBusy && !livePending(state.live)) {
        setLivePid(games[0].pid);
      }
    } catch (error) {
      if (request === state.findRequest) toast(error.message, true);
    }
  }

  function setLivePid(pid) {
    if ($("live-pid").value === String(pid)) return;
    $("live-pid").value = String(pid);
    ++state.findRequest;
    resetInspection();
    updateWatchHint();
  }

  function liveInteger(id, fallback) {
    const raw = $(id).value;
    if (!raw) return fallback;
    // Validate the spelling before a fractional value can round to an integer.
    return integerText.test(raw) && Number.isSafeInteger(Number(raw)) ? Number(raw) : raw;
  }

  function liveParams() {
    return {
      pid: $("live-pid").value.trim() || "auto",
      world: $("live-world").value || null,
      machine: $("live-machine").value.trim() || null,
      dims: asLines($("live-dims").value),
      max: liveInteger("live-max", 200),
      interval: liveInteger("live-interval", 1000),
      all: $("live-all").checked,
      changes: $("live-changes").checked,
      min_delta: liveInteger("live-min-delta", 0),
      where: asLines($("live-where").value),
      until: asLines($("live-until").value),
    };
  }

  function setLiveBusy(busy) {
    const started = busy && !state.liveBusy;
    state.liveBusy = busy;
    if (started) {
      clearTimeout(state.liveTimer);
      ++state.liveRequest;
    }
    for (const id of ["live-connect", "live-stop", "inspect-chunk", "inspect-te"]) {
      $(id).disabled = busy || state.live?.status === "stopping";
    }
    $("live-changes").disabled = busy || livePending(state.live);
    $("live-save").disabled = busy || !state.live?.entries?.length || state.live?.status === "stopping";
  }

  async function connectLive() {
    if (!validLiveSelectors()) return;
    const params = liveParams();
    const form = watchForm(params);
    if (params.pid !== "auto" && !/^\d+$/.test(params.pid)) {
      return toast(t("live.pid") + " · " + params.pid, true);
    }
    refreshMachineCandidates();
    ++state.findRequest;
    setLiveBusy(true);
    try {
      state.live = await api("/api/probe/connect", {
        method: "POST", body: JSON.stringify(params),
      });
      state.watchForm = form;
      resetTable("live");
      resetInspection();
      renderLive();
    } catch (error) {
      toast(error.message, true);
    } finally {
      setLiveBusy(false);
      await pollLive({ retryOnError: true });
    }
  }

  const livePending = (data) =>
    data && ["running", "connecting", "no-server", "stopping"].includes(data.status);

  async function pollLive({ retryOnError = false } = {}) {
    clearTimeout(state.liveTimer);
    const request = ++state.liveRequest;
    const previous = state.live;
    try {
      const data = await api("/api/probe/state");
      if (request !== state.liveRequest) return;
      state.live = data;
      renderLive();
      if (livePending(data)) {
        state.liveTimer = setTimeout(pollLive, 1000);
      } else if (data.status === "disconnected" && livePending(previous)) {
        // Do not let a transient "disconnected" during inspect/attach freeze the UI.
        state.liveTimer = setTimeout(pollLive, 1500);
      }
    } catch (error) {
      if (request !== state.liveRequest) return;
      // A one-shot inspection can leave a pending stop even without a prior watch.
      if (retryOnError || livePending(previous)) state.liveTimer = setTimeout(pollLive, 1500);
      toast(error.message, true);
    }
  }

  function renderLive() {
    const data = state.live || { status: "disconnected" };
    const key = "live.status." + data.status;
    const translated = t(key);
    const label = translated === key ? data.status : translated;
    updateWatchHint();
    $("live-status").textContent =
      label + (data.tick !== undefined && data.tick !== null ? " · tick " + data.tick : "") +
      (data.pid ? " · pid " + data.pid : "") +
      (data.error ? " · " + data.error : "");
    setLiveBusy(state.liveBusy);
    renderScope("live-scope", data.scope);
    if (livePending(data) && data.watch?.profile &&
        data.watch.profile !== (state.profileOverride || state.config.profile || "auto")) {
      $("live-status").textContent += " · " + data.watch.profile + " · " + t("live.reconnect");
    }
    if (data.status !== "running" && data.entries?.length) {
      $("live-scope").className = "warn";
      $("live-scope").textContent = t("live.last") + " · " + $("live-scope").textContent;
    }
    const alert = $("live-alert");
    if (data.alert) {
      alert.classList.remove("hidden");
      alert.textContent = t("live.alert") + " · tick " + data.alert.tick +
        " · " + data.alert.count + " " + t("browse.entries");
      const hit = data.alert.machines?.[0];
      if (hit) {
        const evidence = Object.entries(hit.values || {}).map(([key, value]) =>
          key + "=" + (typeof value === "string" ? JSON.stringify(value) : displayValue(value)));
        alert.textContent += " · " + [entryLabel(hit), ...evidence].join(" · ");
      }
    } else {
      alert.classList.add("hidden");
    }
    const changes = data.changes || [];
    const entries = data.entries || [];
    rememberMachineClasses(entries);
    const table = $("live-table");
    const useChanges = data.changes_enabled !== undefined
      ? data.changes_enabled
      : $("live-changes").checked;
    const source = useChanges ? changes : entries;
    const rows = tablePage("live", source, useChanges);
    const selected = (entry) => String(dimId(entry.dim)) === $("inspect-dim").value &&
      position(entry) === $("inspect-pos").value;
    if (useChanges) {
      changeRows(table, rows, selected, jumpLive);
    } else {
      table.querySelector("thead").innerHTML =
        "<tr>" + ["dim", "pos", "machine", "progress", "totalRun", "shutdown"].map(column).join("") + "</tr>";
      const markup = rows.map((item) => {
        const cells = [item.dim, "(" + position(item) + ")", item.machine,
          progressText(item), field(item, "totalRun"), field(item, "shutdown")];
        return '<tr tabindex="0"' + (selected(item) ? ' class="selected"' : "") + ">" +
          cells.map((cell) => "<td>" + esc(displayValue(cell ?? "")) + "</td>").join("") + "</tr>";
      }).join("");
      renderRows(table, rows, markup, jumpLive);
    }
    $("live-count").textContent = source.length + " " +
      t(useChanges ? "live.changesCount" : "browse.entries") +
      (data.samples ? " · " + data.samples + " " + t("live.samples") : "");
  }

  function updateWatchHint() {
    const rules = recordedWatch()?.until || asLines($("live-until").value);
    $("live-until-hint").classList.toggle("hidden", rules.length === 0);
  }

  async function stopLive() {
    setLiveBusy(true);
    state.live = { ...state.live, status: "stopping" };
    renderLive();
    try {
      state.live = await api("/api/probe/stop", { method: "POST", body: "{}" });
      setLiveBusy(false);
      renderLive();
      if (livePending(state.live)) state.liveTimer = setTimeout(pollLive, 500);
    } catch (error) {
      setLiveBusy(false);
      toast(error.message, true);
      await pollLive();
    }
  }

  async function saveLive() {
    try {
      const result = await api("/api/probe/save", {
        method: "POST", body: JSON.stringify({ frame_id: state.live?.frame_id }),
      });
      await refreshSnapshots();
      toast(t("live.saved") + (result.path ? " · " + result.path : ""));
    } catch (error) {
      toast(error.message, true);
    }
  }

  function resetInspection() {
    ++state.inspectRequest;
    $("inspect-result").textContent = "";
  }

  function jumpLive(entry) {
    const dim = dimId(entry.dim);
    if (dim == null || entry.pos?.length !== 3) return toast(t("app.noData"), true);
    resetInspection();
    $("inspect-dim").value = dim;
    $("inspect-x").value = entry.pos[0];
    $("inspect-z").value = entry.pos[2];
    $("inspect-pos").value = position(entry);
    showTab("live");
    $("inspect-pos").focus();
  }

  async function inspect(kind) {
    const chunk = kind === "chunk";
    const dim = $("inspect-dim").value;
    const pos = $("inspect-pos").value.trim();
    const x = $("inspect-x").value;
    const z = $("inspect-z").value;
    if (!dim || (chunk ? !x || !z : !pos)) return toast(t("app.noData"), true);
    if (!validIntegers(chunk ? ["inspect-dim", "inspect-x", "inspect-z"] : ["inspect-dim"])) return;
    const request = ++state.inspectRequest;
    const body = JSON.stringify({
      pid: $("live-pid").value.trim() || "auto", dim: liveInteger("inspect-dim"),
      ...(chunk ? { x: liveInteger("inspect-x"), z: liveInteger("inspect-z") } : { pos }),
    });
    setLiveBusy(true);
    $("inspect-result").textContent = t("app.loading");
    try {
      const result = await api("/api/probe/" + kind, { method: "POST", body });
      if (request === state.inspectRequest) $("inspect-result").textContent = evidenceText(result, 2);
      if (result.watch_resumed) toast(t("live.watchResumed"));
      else if (result.watch_stopped) toast(t("live.watchStopped"), true);
    } catch (error) {
      if (request === state.inspectRequest) {
        $("inspect-result").textContent = t("app.error") + " · " + error.message;
        toast(error.message, true);
      }
    } finally {
      setLiveBusy(false);
      await pollLive({ retryOnError: true });
    }
  }

  // ---------------------------------------------------------------- settings
  function renderCleanup() {
    const data = state.cleanup;
    $("cfg-clean-preview").classList.toggle("hidden", !data);
    if (!data) return;
    const counts = data.counts;
    $("cfg-clean-stats").textContent = [
      data.workspace,
      t("cfg.remove") + " " + data.candidates + " · " +
        t("cfg.probe") + " " + counts.probe + " / " + t("cfg.inspect") + " " + counts.inspect +
        " / " + t("cfg.logs") + " " + counts.logs,
      t("cfg.keep") + " · JSON " + counts.snapshots + " / CSV " + counts.exports +
        " / " + t("cfg.active") + " " + counts.active,
    ].join("\n");
    $("cfg-clean").disabled = !data.candidates;
  }

  async function previewWorkspace() {
    $("cfg-preview").disabled = true;
    $("settings-status").textContent = "";
    try {
      state.cleanup = await api("/api/workspace");
      renderCleanup();
    } catch (error) {
      toast(error.message, true);
    } finally {
      $("cfg-preview").disabled = false;
    }
  }

  async function cleanWorkspace() {
    if (!state.cleanup?.candidates || !state.cleanup.revision) return;
    const revision = state.cleanup.revision;
    state.cleanup = null;
    renderCleanup();
    try {
      const result = await api("/api/workspace/clean", {
        method: "POST", body: JSON.stringify({ keep: 0, revision }),
      });
      $("settings-status").textContent = t("cfg.cleaned") + " " + result.removed + " / " + result.candidates;
    } catch (error) {
      toast(error.message, true);
    }
  }

  function lockSettings(locked) {
    for (const field of document.querySelectorAll("#panel-settings input, #cfg-profile, #cfg-save")) {
      field.disabled = locked;
    }
  }

  function fillSettings(config) {
    state.settingsBaseline = {};
    for (const key of ["world", "saves", "snapshot_dir", "csv_dir", "pid", "java", "profile"]) {
      const field = $("cfg-" + key.replace("_", "-"));
      field.value = config[key] ?? "";
      state.settingsBaseline[key] = field.value.trim();
    }
  }

  async function loadSettings() {
    if (state.settingsSaving) return;
    const request = ++state.settingsRequest;
    lockSettings(true);
    state.settingsBaseline = null;
    $("settings-status").textContent = "";
    try {
      const data = await api("/api/config");
      if (request !== state.settingsRequest) return;
      state.config = data.config || {};
      fillSettings(state.config);
      state.configPath = data.path;
      renderAbout();
      lockSettings(false);
    } catch (error) {
      if (request !== state.settingsRequest) return;
      $("settings-status").textContent = error.message;
      toast(error.message, true);
    }
  }

  function renderAbout() {
    $("about").innerHTML =
      "<strong>" + esc(t("settings.about")) + "</strong><br>" +
      "gtnh-save-inspector <span class='muted'>v" + esc(state.version) + "</span><br>" +
      "<span class='muted'>" + esc(state.configPath) + "</span>";
  }

  async function savePreference(key, value) {
    try {
      const body = {};
      body[key] = value;
      const data = await api("/api/config", { method: "POST", body: JSON.stringify(body) });
      state.config = data.config || state.config;
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function saveSettings() {
    if (!state.settingsBaseline || state.settingsSaving) return;
    const pidText = $("cfg-pid").value.trim().toLowerCase();
    if (pidText && pidText !== "auto" &&
        (!/^\d+$/.test(pidText) || Number(pidText) < 1 || Number(pidText) > 2147483647)) {
      toast(t("settings.pid") + ": " + pidText, true);
      return;
    }
    state.settingsSaving = true;
    lockSettings(true);
    try {
      const body = {
        world: $("cfg-world").value.trim(),
        saves: $("cfg-saves").value.trim(),
        snapshot_dir: $("cfg-snapshot-dir").value.trim(),
        csv_dir: $("cfg-csv-dir").value.trim(),
        pid: pidText === "auto" ? "auto" : pidText ? Number(pidText) : null,
        java: $("cfg-java").value.trim(),
        profile: $("cfg-profile") ? $("cfg-profile").value : "",
      };
      for (const key of Object.keys(body)) {
        if (String(body[key] ?? "") === state.settingsBaseline[key]) delete body[key];
      }
      const data = await api("/api/config", { method: "POST", body: JSON.stringify(body) });
      state.config = data.config || {};
      fillSettings(state.config);
      if ("world" in body || "saves" in body) {
        state.worlds = [];
        selectWorld(null);
        const dir = state.config.saves || "";
        $("worlds-dir").value = dir;
        await loadWorlds(dir);
      }
      if ("snapshot_dir" in body) await refreshSnapshots();
      if (!livePending(state.live)) setLivePid(state.config.pid || "auto");
      await loadCatalog();
      if (livePending(state.live)) renderLive();
      toast(t("settings.saved"));
    } catch (error) {
      toast(error.message, true);
    } finally {
      state.settingsSaving = false;
      lockSettings(false);
    }
  }

  // ---------------------------------------------------------------- boot
  async function boot() {
    if (!TOKEN) {
      toast(t("app.missingToken"), true);
      return;
    }
    try {
      const version = await api("/api/version");
      state.version = version.version;
    } catch (error) {
      toast(error.message, true);
      return;
    }
    try {
      const config = await api("/api/config");
      state.config = config.config || {};
      state.lang = state.config.language || "zh";
      state.theme = state.config.theme || "light";
    } catch (error) {
      $("settings-status").textContent = error.message;
      toast(error.message, true);
      state.lang = "zh";
      state.theme = "light";
    }
    applyLang();
    applyTheme();
    await loadCatalog();
    fillProfileSelect();
    const saves = state.config.saves || "";
    $("live-pid").value = state.config.pid || "auto";
    $("worlds-dir").value = saves;
    await Promise.all([loadWorlds(saves), refreshSnapshots(), pollLive()]);
  }

  // ---------------------------------------------------------------- events
  setupTable("browse", renderEntries);
  setupTable("snap", renderDiff);
  setupTable("live", renderLive);
  const tabs = Array.from(document.querySelectorAll(".tab"));
  tabs.forEach((tab, index) => {
    tab.id = "tab-" + tab.dataset.tab;
    tab.setAttribute("aria-controls", "panel-" + tab.dataset.tab);
    $("panel-" + tab.dataset.tab).setAttribute("aria-labelledby", tab.id);
    tab.addEventListener("click", () => showTab(tab.dataset.tab));
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const offset = event.key === "ArrowLeft" ? -1 : 1;
      const next = event.key === "Home" ? 0 : event.key === "End" ?
        tabs.length - 1 : (index + offset + tabs.length) % tabs.length;
      tabs[next].focus();
      tabs[next].click();
    });
  });
  for (const id of ["browse-world", "live-world"]) {
    $(id).addEventListener("change", () => {
      const found = state.worlds.find((world) => world.path === $(id).value);
      selectWorld(found || null);
    });
  }
  $("worlds-load").addEventListener("click", () => loadWorlds());
  $("lang-toggle").addEventListener("click", () => {
    state.lang = state.lang === "zh" ? "en" : "zh";
    applyLang();
    savePreference("language", state.lang);
  });
  $("theme-toggle").addEventListener("click", () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    applyTheme();
    savePreference("theme", state.theme);
  });
  $("browse-scan").addEventListener("click", startScan);
  $("browse-cancel").addEventListener("click", async () => {
    if (state.scanStatusKey !== "browse.scanning") return;
    if (!state.jobId) {
      resetScan();
      toast(t("live.cancelled"));
      return;
    }
    const request = state.scanRequest;
    const jobId = state.jobId;
    try {
      await api("/api/jobs/" + jobId + "/cancel", { method: "POST", body: "{}" });
      if (request === state.scanRequest && state.scanStatusKey === "browse.scanning") {
        toast(t("live.cancelling"));
      }
    } catch (error) {
      if (request === state.scanRequest) toast(error.message, true);
    }
  });
  $("detail-raw").addEventListener("click", showRawNbt);
  $("browse-copy").onclick = () => copyText(scanCommand());
  $("detail-copy-pos").onclick = () => copyText(position(state.selectedEntry));
  $("detail-copy-show").onclick = () =>
    copyText(showCommand(state.selectedEntry, state.scanWorld, state.scanProfile));
  $("detail-live").onclick = () => jumpLive(state.selectedEntry);
  $("export-csv").addEventListener("click", () => exportCurrent("csv"));
  $("export-snapshot").addEventListener("click", () => exportCurrent("snapshot"));
  $("snap-refresh").addEventListener("click", refreshSnapshots);
  $("snap-import").addEventListener("click", importSnapshot);
  $("snap-download-a").addEventListener("click", () => downloadSnapshot("a"));
  $("snap-download-b").addEventListener("click", () => downloadSnapshot("b"));
  $("snap-diff").addEventListener("click", runDiff);
  for (const id of ["snap-a", "snap-b", "snap-ignore", "snap-machine", "snap-partial"]) {
    $(id).addEventListener("input", clearDiff);
    $(id).addEventListener("change", clearDiff);
  }
  $("report-close").onclick = clearReport;
  $("report-copy").onclick = () => state.report && copyText([
    $("report-summary").textContent, state.report.path, $("report-scope").textContent,
    evidenceText(state.report.report.observations || {}),
  ].filter(Boolean).join("\n"));
  $("snap-copy").onclick = () => copyText(diffCommand());
  $("snap-copy-summary").onclick = () => copyText([
    "A · " + state.diffParams.a, "B · " + state.diffParams.b,
    $("snap-summary").textContent, $("snap-scope").textContent,
    state.diffEntry ? [entryLabel(state.diffEntry), changeText(state.diffEntry)].join("\n") : "",
  ].filter(Boolean).join("\n"));
  $("snap-copy-pos").onclick = () => copyText(position(state.diffEntry));
  $("snap-copy-show").onclick = () => copyText(showCommand(state.diffEntry,
    state.world.path, state.profileOverride || state.config.profile));
  $("snap-live").onclick = () => jumpLive(state.diffEntry);
  $("snap-current").onclick = readCurrent;
  $("snap-detail-close").onclick = closeHistory;
  $("live-find").addEventListener("click", findGames);
  $("live-connect").addEventListener("click", connectLive);
  $("live-machine").addEventListener("focus", refreshMachineCandidates);
  $("live-pid").addEventListener("input", () => { ++state.findRequest; });
  for (const id of ["live-pid", "live-machine", "live-dims", "live-max", "live-interval",
                    "live-all", "live-changes", "live-min-delta", "live-where", "live-until"]) {
    $(id).addEventListener("input", updateWatchHint);
  }
  $("browse-mte").addEventListener("focus", refreshMachineCandidates);
  $("live-stop").addEventListener("click", stopLive);
  $("live-save").addEventListener("click", saveLive);
  $("live-copy").onclick = () => {
    if ((livePending(state.live) && state.live.watch) || validLiveSelectors()) copyText(watchCommand());
  };
  $("live-copy-pos").onclick = () => copyText($("inspect-pos").value.trim());
  $("inspect-chunk").onclick = () => inspect("chunk");
  $("inspect-te").onclick = () => inspect("te");
  for (const id of ["inspect-dim", "inspect-x", "inspect-z", "inspect-pos", "live-pid"]) {
    $(id).addEventListener("input", resetInspection);
  }
  $("cfg-save").addEventListener("click", saveSettings);
  $("cfg-preview").onclick = previewWorkspace;
  $("cfg-clean").onclick = cleanWorkspace;
  $("cfg-cancel").onclick = () => {
    state.cleanup = null;
    renderCleanup();
  };

  window.addEventListener("beforeunload", () => {
    if (state.live && ["running", "connecting", "no-server"].includes(state.live.status)) {
      navigator.sendBeacon("/api/probe/stop?token=" + encodeURIComponent(TOKEN));
    }
  });

  refreshMachineCandidates();
  lockSettings(true);
  boot();
})();
