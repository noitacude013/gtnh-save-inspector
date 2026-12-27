/**
 * Headless DOM smoke test for the gtnh-save-inspector GUI.
 * Run with: node tests/frontend_smoke.mjs  (requires `npm install`)
 */
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const staticDir = path.join(root, "gtnh_save_inspector", "gui", "static");
const html = fs.readFileSync(path.join(staticDir, "index.html"), "utf-8");
const i18n = fs.readFileSync(path.join(staticDir, "i18n.js"), "utf-8");
const app = fs.readFileSync(path.join(staticDir, "app.js"), "utf-8");

const failures = [];
function check(name, condition, detail = "") {
  console.log(`${condition ? "PASS" : "FAIL"} ${name}${detail ? "  " + detail : ""}`);
  if (!condition) failures.push(name);
}
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(condition, timeout = 3000) {
  const deadline = Date.now() + timeout;
  while (!condition() && Date.now() < deadline) await wait(25);
  return condition();
}

function response(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => data,
    text: async () => JSON.stringify(data),
    blob: async () => new Blob([JSON.stringify(data)]),
  };
}

const dom = new JSDOM(html, {
  url: "http://127.0.0.1:1/?token=test-token",
  runScripts: "outside-only",
  pretendToBeVisual: true,
});
const { window } = dom;
const errors = [];
window.addEventListener("error", (event) => errors.push(String(event.error || event.message)));
window.addEventListener("unhandledrejection", (event) => errors.push(String(event.reason)));

let probeStatus = "disconnected";
const connectCalls = [];
const detailProfiles = [];
const requests = [];
const delayed = new Map();
const fixtures = new Map();
const copied = [];
Object.defineProperty(window.navigator, "clipboard", {
  value: { writeText: async (text) => copied.push(text) },
});
// Resolve a chosen response only after another action has completed.
function deferNext(route) {
  if (delayed.has(route)) throw new Error("Pending response was not requested for " + route);
  let deliver;
  delayed.set(route, new Promise((resolve) => { deliver = resolve; }));
  return (data, status) => deliver(response(data, status));
}

const doneJob = {
  id: "job-1",
  status: "done",
  progress: 1,
  message: "1 entries",
  result: {
    dims: ["overworld"],
    profile: "2.8.4",
    profile_source: "detected",
    ambiguous: 3,
    entries: [
      {
        dim: "overworld",
        pos: [10, 64, 10],
        machine: "DynamicProbeClass",
        chunk: [0, 0],
        fields: { progress: 12345, totalRun: "1152921504606846978" },
      },
      {
        dim: "overworld",
        pos: [1, 64, 1],
        machine: "MTEEyeOfHarmony",
        chunk: [0, 0],
        fields: { progress: 100, totalRun: "1152921504606846977" },
      },
    ],
  },
};

window.fetch = async (input, options) => {
  const raw = typeof input === "string" ? input : input.url;
  const url = new URL(raw, "http://127.0.0.1:1");
  const route = url.pathname;
  requests.push({ route, query: url.searchParams, body: options?.body ? JSON.parse(options.body) : null });
  if (delayed.has(route)) {
    const pending = delayed.get(route);
    delayed.delete(route);
    return pending;
  }
  if (fixtures.has(route)) return response(fixtures.get(route)(url));
  if (route === "/api/version") return response({ version: "test" });
  if (route === "/api/config") {
    return response({ config: { language: "zh", theme: "light" }, path: "/tmp/config.json" });
  }
  if (route === "/api/worlds") {
    return response({
      dir: "/saves",
      worlds: [
        {
          name: "Horizon",
          path: "/saves/Horizon",
          dims: ["overworld", "PERSONAL_DIM_180", "alpha,beta"],
          size: 1024,
          mtime: 1,
          backup: false,
        },
      ],
    });
  }
  if (route === "/api/snapshots") {
    return response({
      snapshots: [
        {
          path: "/tmp/a.json",
          captured: "2026-01-01T00:00:00",
          source: "a",
          world: "a",
          entries: 1,
          meta: {},
        },
      ],
    });
  }
  if (route === "/api/probe/state") {
    return response({
      status: probeStatus,
      samples: probeStatus === "running" ? 1 : 0,
      entries: [],
      changes: [],
      changes_enabled: false,
    });
  }
  if (route === "/api/probe/connect") {
    connectCalls.push(JSON.parse((options && options.body) || "{}"));
    probeStatus = "running";
    return response({ status: "running", samples: 1, entries: [], changes: [] });
  }
  if (route === "/api/probe/stop") {
    probeStatus = "stopping";
    return response({ status: probeStatus });
  }
  if (route === "/api/probe/find") return response({ games: [{ pid: 1, title: "GTNH" }] });
  if (route === "/api/jobs/scan") return response({ id: "job-1" }, 202);
  if (route === "/api/jobs/job-1") return response(doneJob);
  if (route.endsWith("/cancel")) return response({ status: "cancelling" });
  if (route === "/api/export") return response({ file: "export.csv" });
  if (route === "/api/entry") {
    detailProfiles.push(url.searchParams.get("profile"));
    return response({
      dim: "overworld",
      pos: [10, 64, 10],
      machine: "MTEEyeOfHarmony",
      fields: { progress: 12345 },
      raw: { mID: 790 },
      position_scope: "chunk",
    });
  }
  if (route === "/api/workspace/clean") return response({ removed: 0, kept: 0 });
  return response({}, 404);
};
try {
  Object.defineProperty(window.navigator, "sendBeacon", { value: () => true });
} catch (error) {
  /* jsdom may expose a read-only navigator */
}

window.eval(i18n);
window.eval(app);

await wait(900);
try {
  check("world cards rendered", window.document.querySelectorAll(".world-card").length === 1);
  check("Chinese directory and dimension counts",
    window.document.querySelector(".world-card").textContent.includes("目录 · 3 个维度"));
  check(
    "initial tab aria-selected",
    window.document.querySelector('[data-tab="worlds"]').getAttribute("aria-selected") === "true",
  );
  check(
    "header does not show version",
    !window.document.querySelector("#version") &&
      !window.document.querySelector(".title").textContent.includes("v1."),
  );
  window.document.querySelector('[data-tab="settings"]').click();
  await wait(400);
  check(
    "about shows version",
    window.document.getElementById("about").textContent.includes("vtest"),
  );
  window.document.querySelector('[data-tab="worlds"]').click();
  check(
    "labels associated",
    window.document.querySelectorAll("label[for]").length >= 20,
    String(window.document.querySelectorAll("label[for]").length),
  );

  const card = window.document.querySelector(".world-card");
  card.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
  window.document.querySelector('[data-tab="browse"]').click();
  check(
    "browse machine datalist has built-ins",
    [...window.document.querySelectorAll("#browse-machine-options option")].some(
      (option) => option.value === "MTEEyeOfHarmony",
    ),
  );
  window.document.getElementById("browse-mte").value = "MTEEyeOfHarmony";
  window.document.getElementById("browse-dims").value = "180";
  check("dimension hints quote names with commas",
    window.document.getElementById("browse-dims-hint").textContent.includes('"alpha,beta"'));
  window.document.getElementById("browse-scan").click();
  await wait(1400);

  let rows = window.document.querySelectorAll("#browse-table tbody tr");
  check("scan renders result rows", rows.length === 2, String(rows.length));
  check("a detected pack resolves individual machine ties",
    window.document.getElementById("browse-profile").textContent.includes("2.8.4 (自动识别)") &&
    !window.document.getElementById("browse-profile").textContent.includes("多个配置包"));
  check("Chinese column names keep technical field keys",
    window.document.querySelector("#browse-table thead").textContent.includes("维度坐标机器") &&
    window.document.querySelector("#browse-table thead").textContent.includes("totalRun"));
  check(
    "dynamic machine class merged into datalist",
    [...window.document.querySelectorAll("#live-machine-options option")].some(
      (option) => option.value === "DynamicProbeClass",
    ),
  );
  // progress header: asc -> desc -> unsorted
  let progressHeader = window.document.querySelector('#browse-table th[data-sort="progress"]');
  progressHeader.click();
  await wait(100);
  rows = window.document.querySelectorAll("#browse-table tbody tr");
  check(
    "progress header ascending",
    rows[0].textContent.includes("MTEEyeOfHarmony"),
    rows[0].textContent,
  );
  check(
    "ascending uses down arrow",
    window.document.querySelector('#browse-table th[data-sort="progress"]').textContent.includes("↓"),
  );
  progressHeader = window.document.querySelector('#browse-table th[data-sort="progress"]');
  progressHeader.click();
  await wait(100);
  rows = window.document.querySelectorAll("#browse-table tbody tr");
  check(
    "progress header descending",
    rows[0].textContent.includes("DynamicProbeClass"),
    rows[0].textContent,
  );
  check(
    "descending uses up arrow",
    window.document.querySelector('#browse-table th[data-sort="progress"]').textContent.includes("↑"),
  );
  progressHeader = window.document.querySelector('#browse-table th[data-sort="progress"]');
  progressHeader.click();
  await wait(100);
  rows = window.document.querySelectorAll("#browse-table tbody tr");
  check(
    "progress header unsorted returns original order",
    rows[0].textContent.includes("DynamicProbeClass") && rows[1].textContent.includes("MTEEyeOfHarmony"),
  );

  for (const expected of ["1152921504606846977", "1152921504606846978"]) {
    window.document.querySelector('#browse-table th[data-sort="totalRun"]').click();
    await wait(100);
    rows = window.document.querySelectorAll("#browse-table tbody tr");
    check("adjacent 64-bit integers sort exactly " + expected, rows[0].textContent.includes(expected));
  }
  rows[0].dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
  await wait(250);
  check(
    "entry detail rendered",
    window.document.getElementById("detail-pos").textContent.includes("DynamicProbeClass") &&
      window.document.getElementById("detail-body").textContent.includes("progress"),
  );

  window.document.getElementById("detail-raw").click();
  await wait(100);
  check("raw detail reuses the detected pack", detailProfiles[0] === "2.8.4");
  doneJob.result.profile = null;
  doneJob.result.profile_source = "auto";
  doneJob.result.scope = {status: "partial", reasons: ["ambiguous_profile"], ambiguous_ids: [790]};
  window.document.getElementById("browse-scan").click();
  check(
    "rescan clears the prior selection and raw NBT",
    !window.document.getElementById("detail-pos").textContent &&
      !window.document.getElementById("detail-raw-box").textContent &&
      window.document.getElementById("detail-raw-box").classList.contains("hidden"),
  );
  await wait(1400);
  window.document.getElementById("detail-raw").click();
  check("raw NBT requires a fresh selection", detailProfiles.length === 1);
  check("an unresolved machine reports the conflicting ID",
    window.document.getElementById("browse-scope").textContent.includes("790") &&
    window.document.getElementById("browse-profile").textContent.includes("多个配置包"));
  window.document.querySelector("#browse-table tbody tr").click();
  window.document.getElementById("detail-raw").click();
  await wait(100);
  check("detail keeps an unresolved scan unresolved", detailProfiles[1] === "unresolved");

  // language switch must re-render static labels, dynamic world count, status and tabs
  window.document.getElementById("lang-toggle").click();
  await wait(400);
  check(
    "language switch translates tabs",
    window.document.querySelector('[data-tab="browse"]').textContent.trim() === "Machines",
  );
  check(
    "language switch translates world count",
    window.document.getElementById("worlds-message").textContent.includes("worlds/backups"),
  );
  check(
    "language switch translates scan status",
    window.document.getElementById("browse-status").textContent.includes("Scan finished"),
  );
  rows = window.document.querySelectorAll("#browse-table tbody tr");
  check("language switch keeps the selected row", rows[0].classList.contains("selected"));
  const oldSelection = deferNext("/api/entry");
  window.document.getElementById("detail-raw").click();
  rows[1].click();
  check("changing rows clears old raw NBT", !window.document.getElementById("detail-raw-box").textContent);
  rows[0].click();
  window.document.getElementById("detail-raw").click();
  await wait(0);
  oldSelection({ raw: { mID: 999 } });
  await wait(0);
  const rawBox = window.document.getElementById("detail-raw-box");
  check(
    "returning to a row rejects its previous raw response",
    !rawBox.classList.contains("hidden") && rawBox.textContent.includes("790"),
  );

  // theme toggle should not be overwritten by the language switch
  window.document.getElementById("theme-toggle").click();
  await wait(100);
  const theme = window.document.body.getAttribute("data-theme");
  check("theme toggle works", theme === "dark" || theme === "light", String(theme));

  const el = (id) => window.document.getElementById(id);
  const firstRow = () => window.document.querySelector("#browse-table tbody tr");
  const select = (world) => {
    el("browse-world").value = world.path;
    el("browse-world").dispatchEvent(new window.Event("change", { bubbles: true }));
  };
  const worlds = [
    { name: "Horizon", path: "/saves/Horizon", dims: ["overworld"] },
    { name: "Other", path: "/saves/Other", dims: ["overworld"] },
    { name: "Reloaded", path: "/new-saves/Reloaded", dims: ["overworld"] },
  ];
  const loadTwo = deferNext("/api/worlds");
  el("worlds-load").click();
  loadTwo({ worlds: worlds.slice(0, 2) });
  await wait(0);
  const lateResult = deferNext("/api/jobs/job-1");
  el("browse-scan").click();
  await wait(0);
  select(worlds[1]);
  lateResult(doneJob);
  await wait(0);
  check(
    "switching worlds rejects a late scan result",
    el("browse-world").value === worlds[1].path && !firstRow() &&
      !el("browse-status").textContent && !el("browse-profile").textContent &&
      !el("detail-pos").textContent && el("browse-progress").style.width === "0%",
  );

  const lateStart = deferNext("/api/jobs/scan");
  el("browse-scan").click();
  select(worlds[0]);
  lateStart({ id: "abandoned" }, 202);
  await wait(0);
  check(
    "late scan creation is cancelled without polling it",
    requests.some((r) => r.route === "/api/jobs/abandoned/cancel") &&
      !requests.some((r) => r.route === "/api/jobs/abandoned"),
  );

  const earlier = deferNext("/api/jobs/job-1");
  el("browse-scan").click();
  await wait(0);
  const newerStart = deferNext("/api/jobs/scan");
  const newerResult = deferNext("/api/jobs/job-2");
  el("browse-scan").click();
  newerStart({ id: "job-2" }, 202);
  newerResult({
    id: "job-2", status: "done", progress: 1,
    result: {
      profile: "2.9.0", profile_source: "pinned",
      entries: [{ ...doneJob.result.entries[0], machine: "CurrentMachine" }],
    },
  });
  await wait(0);
  earlier(doneJob);
  await wait(0);
  el("export-snapshot").click();
  await wait(0);
  check(
    "late response leaves the newest table, profile and export together",
    firstRow()?.textContent.includes("CurrentMachine") &&
      el("browse-profile").textContent.includes("2.9.0") &&
      requests.some((r) => r.route === "/api/export" && r.body.job_id === "job-2"),
  );
  firstRow().click();
  const lateRaw = deferNext("/api/entry");
  el("detail-raw").click();
  const olderDirectory = deferNext("/api/worlds");
  el("worlds-load").click();
  const reload = deferNext("/api/worlds");
  el("worlds-load").click();
  reload({ dir: "/new-saves", worlds: [worlds[2]] });
  await wait(0);
  olderDirectory({ dir: "/saves", worlds: worlds.slice(0, 2) });
  lateRaw({ raw: { mID: 790 } });
  await wait(0);
  check(
    "late directory response cannot restore the old world list",
    el("worlds-dir").value === "/new-saves" && el("live-world").value === worlds[2].path &&
      el("browse-world").options.length === 2,
  );
  check(
    "directory reload clears results and ignores late raw NBT",
    el("browse-world").value === worlds[2].path && !firstRow() &&
      !el("browse-profile").textContent && !el("detail-pos").textContent &&
      !el("detail-raw-box").textContent && el("detail-raw-box").classList.contains("hidden"),
  );
  const cancelledStart = deferNext("/api/jobs/scan");
  el("browse-scan").click();
  el("browse-cancel").click();
  cancelledStart({ id: "cancelled-at-start" }, 202);
  await wait(0);
  check(
    "cancelling before a job ID arrives still cancels the job",
    requests.some((r) => r.route === "/api/jobs/cancelled-at-start/cancel") &&
      !requests.some((r) => r.route === "/api/jobs/cancelled-at-start") &&
      !el("browse-status").textContent && !firstRow(),
  );

  const snapTab = window.document.querySelector('[data-tab="snapshots"]');
  snapTab.click();
  await wait(200);
  check(
    "snapshot option rendered",
    window.document.querySelectorAll("#snap-a option").length >= 1,
  );

  window.document.querySelector('[data-tab="live"]').click();
  await wait(100);
  const controls = ["live-connect", "live-stop", "inspect-chunk", "inspect-te"];
  check("one-shot inspection starts disconnected", el("live-status").textContent === "disconnected");
  el("inspect-pos").value = "104,49,136";
  for (const kind of ["chunk", "te"]) {
    const failure = deferNext("/api/probe/" + kind);
    const firstState = deferNext("/api/probe/state");
    el("inspect-" + kind).click();
    failure({ error: "cannot write stop flag" }, 500);
    await wait(0);
    check(
      kind + " failure requests current probe state",
      el("inspect-result").textContent.includes("cannot write stop flag") &&
        !delayed.has("/api/probe/state"),
    );
    probeStatus = "stopping";
    if (kind === "te") {
      // A transient state read error must not strand a one-shot stop.
      firstState({ error: "temporary state error" }, 503);
    } else {
      firstState({ status: "stopping", pid: 42 });
    }
    check(
      kind + " stop blocks further controls",
      await waitFor(() => el("live-status").textContent.includes("stopping") &&
        controls.every((id) => el(id).disabled)),
    );
    const requestCount = requests.length;
    probeStatus = "stopped";
    check(
      kind + " stop acknowledgement restores controls",
      await waitFor(() => el("live-status").textContent === "stopped" &&
        controls.every((id) => !el(id).disabled) &&
        requests.slice(requestCount).some((r) => r.route === "/api/probe/state")),
    );
  }
  // R1: editable datalist, manual reconnect is required after changing a filter.
  check(
    "built-in machine classes available",
    [...window.document.querySelectorAll("#live-machine-options option")].some(
      (option) => option.value === "MTEEyeOfHarmony",
    ),
  );
  window.document.getElementById("live-machine").value = "MTEEyeOfHarmony";
  el("live-min-delta").value = "21";
  window.document.getElementById("live-connect").click();
  await wait(500);
  check("live connect sends selected class", connectCalls[0]?.machine === "MTEEyeOfHarmony");
  check("ordinary delta stays numeric", connectCalls[0]?.min_delta === 21);
  window.document.getElementById("live-machine").value = "NoSuchMachineManual";
  window.document.getElementById("live-machine").dispatchEvent(
    new window.Event("input", { bubbles: true }),
  );
  await wait(1400);
  check("filter change does not auto-connect", connectCalls.length === 1);
  el("live-min-delta").value = "1152921504606846977";
  const lateLive = deferNext("/api/probe/state");
  window.document.getElementById("live-connect").click();
  await wait(500);
  check("64-bit delta keeps every digit", connectCalls[1]?.min_delta === "1152921504606846977");
  check(
    "manual connect applies unmatched class",
    connectCalls.length >= 2 && connectCalls[connectCalls.length - 1].machine === "NoSuchMachineManual",
  );
  window.document.getElementById("live-stop").click();
  lateLive({ status: "running", tick: 555, entries: [] });
  await wait(100);
  check("late live response cannot restore a stopped watch", !el("live-status").textContent.includes("555"));
  check("reconnect disabled during stop", window.document.getElementById("live-connect").disabled);
  check("inspect disabled during stop", window.document.getElementById("inspect-te").disabled);
  probeStatus = "stopped";
  await wait(650);
  check("late stop acknowledgement re-enables connect", !window.document.getElementById("live-connect").disabled);

  // v1.3 local review must never edit the full result or the CLI arguments
  // captured by a completed job.
  const fire = (id, value, event = "input") => {
    el(id).value = value;
    el(id).dispatchEvent(new window.Event(event, { bubbles: true }));
  };
  const rowsIn = (id) => [...el(id + "-table").querySelectorAll("tbody tr")];
  const lastCopy = () => copied[copied.length - 1];
  const ids = [...window.document.querySelectorAll("[id]")].map((element) => element.id);
  check("dynamic controls have unique IDs", ids.length === new Set(ids).size);
  check("pager has accessible labels", el("browse-next").getAttribute("aria-label") === "Next page");
  const many = Array.from({ length: 616 }, (_, i) => ({
    dim: i === 615 ? "PERSONAL_DIM_180" : "overworld",
    pos: [i - 620, 67, 101],
    machine: "ReviewMachine" + i,
    fields: { active: i === 615 ? 1 : 0, progress: i, totalRun: i },
  }));
  Object.assign(many[615].fields, { mID: 15410, stored: { "fluid.hydrogen": 10 } });
  fixtures.set("/api/jobs/job-1", () => ({
    ...doneJob, result: {
      entries: many, profile: "2.9.0",
      scope: { status: "partial", reasons: ["missing_fields", "unverified_chunks"], missing_fields: ["typo"] },
    },
  }));
  window.document.querySelector('[data-tab="browse"]').click();
  for (const id of ["browse-dims", "browse-where", "browse-mte"]) {
    const before = requests.length;
    fire(id, ", ,");
    el("browse-scan").click();
    await wait(0);
    check(id + " rejects separators without starting a scan",
      !requests.slice(before).some((r) => r.route === "/api/jobs/scan") &&
      el("toast").classList.contains("err") && el("export-snapshot").disabled);
    fire(id, "");
  }
  fire("browse-dims", '"alpha,beta", DIM1');
  fire("browse-mte", "O'Brien");
  fire("browse-where", 'progress>1,active=1,machine!="a,b",extra.path=C:\\Game Dir\\');
  el("browse-all").checked = true;
  el("browse-scan").click();
  await wait(0);
  check("scope warning names missing scan fields", el("browse-scope").textContent.includes("typo"));
  check("nonempty partial scan warns about skipped chunks",
    el("browse-scope").classList.contains("warn") && el("browse-scope").textContent.includes("Rescan"));
  check("browse paginates all 616 records", rowsIn("browse").length === 50 &&
    el("browse-range").textContent.includes("/ 616"));
  check("quoted commas survive the scan parser",
    requests.some((r) => r.route === "/api/jobs/scan" && r.body?.where?.[2] === 'machine!="a,b"'));
  check("a quoted folder with commas is one dimension",
    requests.some((r) => r.route === "/api/jobs/scan" && r.body?.dims?.join("|") === "alpha,beta|DIM1"));
  fire("browse-mte", "draft");
  el("browse-copy").click();
  check("copy scan command uses the completed job and PowerShell quoting",
    lastCopy().includes("--machine 'O''Brien'") && !lastCopy().includes("draft") &&
    lastCopy().includes("--where 'progress>1' --where 'active=1'") &&
    lastCopy().includes("--where 'machine!=''a,b'''") &&
    lastCopy().includes("--all --fast --jobs 1") && lastCopy().endsWith("--json --stats"));
  check("PowerShell 5 preserves trailing backslashes on paths with spaces",
    lastCopy().includes("PSVersion.Major -eq 5") && lastCopy().includes('"extra.path=C:\\Game Dir\\\\"') &&
    lastCopy().includes("'extra.path=C:\\Game Dir\\'"));
  if (process.platform === "win32") {
    // Exercise native argument binding without running the inspector against
    // any files. In 5.1 a single final backslash used to swallow --json.
    const script = "& $env:GTNH_TEST_NODE -e 'console.log(JSON.stringify(process.argv.slice(1)))' -- " +
      lastCopy().slice("gtnh-inspect ".length);
    const input = Buffer.from(script, "utf16le").toString("base64");
    for (const shell of ["powershell.exe", "pwsh.exe"]) {
      const run = spawnSync(shell, ["-NoProfile", "-NonInteractive", "-EncodedCommand", input], {
        env: { ...process.env, GTNH_TEST_NODE: process.execPath }, encoding: "utf8",
        windowsHide: true, timeout: 15000,
      });
      if (run.error?.code === "ENOENT") continue;
      const args = run.status === 0 ? JSON.parse(run.stdout) : [];
      check(shell + " preserves the filter and all following arguments",
        args.includes("extra.path=C:\\Game Dir\\") && args.includes("alpha,beta") &&
        args.slice(-4).join(" ") === "--profile 2.9.0 --json --stats");
    }
  }
  el("browse-last").click();
  check("last page reaches all records after 500", rowsIn("browse").length === 16);
  for (const value of ["15410", "stored.fluid.hydrogen"]) {
    fire("browse-search", value);
    check("find field across pages " + value,
      rowsIn("browse").length === 1 && firstRow().textContent.includes("ReviewMachine615"));
  }
  fire("browse-search", "(-5, 67, 101)");
  check("coordinate search matches a complete triple on any page",
    rowsIn("browse").length === 1 && firstRow().textContent.includes("ReviewMachine615"));
  firstRow().dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  el("detail-copy-pos").click();
  check("keyboard selection copies signed coordinates", lastCopy() === "-5,67,101");
  el("detail-copy-show").click();
  check("strict show with a single negative --pos argument", lastCopy().includes("--strict") && lastCopy().includes("--pos='-5,67,101'") &&
    lastCopy().includes("--profile 2.9.0") && lastCopy().includes("--dim PERSONAL_DIM_180"));
  fire("browse-search", "");
  fire("browse-dim", "PERSONAL_DIM_180", "change");
  fire("browse-filter-status", "active", "change");
  check("dimension and active filters combine", rowsIn("browse").length === 1);
  fire("browse-filter-status", "inactive", "change");
  check("filtering a selection away clears details", !el("detail-pos").textContent);
  el("browse-clear").click();
  fire("browse-size", "100", "change");
  check("page size can change without rescanning", rowsIn("browse").length === 100);
  const changes = many.map((entry, i) => ({
    ...entry, status: i === 615 ? "removed" : i === 614 ? "added" : "changed",
    fields: {
      tank: { before: { amount: 10 }, after: { amount: 20, name: "<b>fluid</b>" } },
      stored: {
        before: { "fluid.hydrogen": "1152921504606846977", unchanged: 4 },
        after: { "fluid.hydrogen": "1152921504606846978", unchanged: 4 },
      },
    },
  }));
  const replacement = { identity_changed: true, machine_id_before: 160, machine_id_after: 161 };
  Object.assign(changes[0], replacement);
  Object.assign(changes[1], replacement);
  Object.assign(changes[2], replacement);
  Object.assign(changes[3], { selection_changed: true, matched_before: true, matched_after: false });
  Object.assign(changes[5], { runtime_class_before: "gt.MTEPipeData", runtime_class_after: "gt.MTEPipeBlockData" });
  const keyChanges = {
    "a.b": { before: null, after: null, before_present: true, after_present: false },
    "b.c": { before: null, after: null, before_present: false, after_present: true },
    "n.k": { before: 4, after: 5 },
    n: { before: { k: 2 }, after: { k: 3 } },
    tagged: { before: { "k[0]": null, k: [0] }, after: { k: [1] } },
    same: { before: null, after: null, before_present: true, after_present: true },
    "shutDownReason.n.k": { before: 1, after: 2, delta: 1, alias_of: "shutDownReason" },
    shutDownReason: {
      before: { "n.k": 1, n: { k: 6 }, chance: 0.1 },
      after: { "n.k": 2, n: { k: 7 }, chance: 0.3 },
    },
    "shutDownReason.chance": { before: 0.1, after: 0.3, delta: 0.2, alias_of: "shutDownReason" },
    "other.lone": { before: 8, after: 9, delta: 1, alias_of: "other" },
    "dropped.flag": { before: true, after: null, alias_of: "dropped" },
    dropped: { before: { flag: true, v: 0 }, after: { flag: true, v: 1 } },
  };
  Object.assign(changes[6].fields, keyChanges);
  Object.assign(changes[615].fields, keyChanges);
  changes[1].fields.mID = { before: 160, after: 161 };
  changes[2].fields.raw = { before: { mID: 160 }, after: { mID: 161 } };
  const digits = "1152921504606846976";
  changes[0].fields.counter = { before: digits, after: digits };
  changes[1].fields.extra = { before: [digits], after: [digits] };
  changes[2].fields.text = { before: digits, after: "1152921504606846977" };
  Object.assign(changes[4].fields, {
    chance: { before: 1e-17, after: 1, delta: null },
    noDelta: { before: 1, after: 2, delta: null },
    decimals: { before: { value: 0.1 }, after: { value: 0.3 } },
    overflow: { before: -1e308, after: 1e308 },
    exact: { before: 0.25, after: 0.75, delta: 0.5 },
  });
  const integerPaths = changes.flatMap((_, index) => ["before", "after"].map((side) =>
    ["changes", index, "fields", "stored", side, "fluid.hydrogen"]));
  integerPaths.push(["changes", 0, "fields", "counter", "before"],
    ["changes", 1, "fields", "extra", "after", 0]);
  const comparison = {
    status: "partial", reasons: ["sample_limit", "source_mismatch"],
    recorded_dims_only: { a: ["DIM1", "overworld"] },
    unobserved: { a_only: 4, b_only: 5 }, compared: 614, unobserved_fields: 8,
    preview_warning: "legacy omitted", preview_unverified: 3,
  };
  const snapshots = [
    { path: "/tmp/a.json", revision: "11", captured: "2026-01-01", entries: 616, managed: true },
    { path: "/tmp/b.json", revision: "22", captured: "2026-01-02", entries: 615, managed: false },
  ];
  fixtures.set("/api/snapshots", () => ({ snapshots: snapshots.map((snapshot) => ({ ...snapshot })) }));
  fixtures.set("/api/diff", () => ({
    changes: JSON.parse(JSON.stringify(changes)), comparison, revisions: { a: "11", b: "22" },
    integer_paths: integerPaths,
  }));
  fixtures.set("/api/snapshots/entry", (url) => ({
    entry: { source: url.searchParams.get("path"), amount: "1152921504606846977" },
    integer_paths: url.searchParams.get("path") === "/tmp/a.json" ? [["entry", "amount"]] : [],
  }));
  snapTab.click();
  await wait(0);
  check("managed and external snapshots are identified", el("snap-info-a").textContent.includes("Saved") &&
    el("snap-info-b").textContent.includes("External file"));
  let downloadRevision;
  const click = window.HTMLAnchorElement.prototype.click;
  window.HTMLAnchorElement.prototype.click = function () {
    downloadRevision = new URL(this.href).searchParams.get("revision");
  };
  el("snap-download-b").click();
  window.HTMLAnchorElement.prototype.click = click;
  check("snapshot download carries selected revision", downloadRevision === "22");
  for (const id of ["snap-ignore", "snap-machine"]) {
    const before = requests.length;
    fire(id, ",");
    el("snap-diff").click();
    await wait(0);
    check(id + " rejects separators without comparing",
      !requests.slice(before).some((r) => r.route === "/api/diff") && el("toast").classList.contains("err"));
    fire(id, "");
  }
  const staleDiff = deferNext("/api/diff");
  el("snap-diff").click();
  fire("snap-a", snapshots[1].path, "change");
  check("identical files cannot be compared", el("snap-diff").disabled);
  fire("snap-a", snapshots[0].path, "change");
  el("snap-diff").click();
  await wait(0);
  staleDiff({ changes: [] });
  await wait(0);
  check("late diff response cannot replace a newer comparison", rowsIn("snap").length === 50 &&
    el("snap-summary").textContent.includes("616"));
  check("machine filter membership is visible even with unchanged IDs",
    rowsIn("snap")[3].textContent.includes("Matches machine filter → Outside machine filter"));
  check("partial comparison states coverage and unknown cases",
    el("snap-scope").textContent.includes("Sample limit") && el("snap-scope").textContent.includes("A 4 / B 5") &&
    el("snap-scope").textContent.includes("8") && el("snap-scope").classList.contains("warn"));
  check("nested field paths and numeric deltas are escaped", rowsIn("snap")[0].textContent.includes("tank.amount 10 → 20 (+10)") &&
    !rowsIn("snap")[0].textContent.includes("[object Object]") && !rowsIn("snap")[0].querySelector("b"));
  check("nested 64-bit deltas keep every digit",
    rowsIn("snap")[0].textContent.includes('stored["fluid.hydrogen"] 1152921504606846977 → 1152921504606846978 (+1)') &&
    !rowsIn("snap")[0].textContent.includes("unchanged"));
  const keyText = rowsIn("snap")[6].textContent;
  check("F18 explicit null is distinct from absent in both directions",
    keyText.includes('["a.b"] null → absent') && keyText.includes('["b.c"] absent → null') &&
    !keyText.includes("same "));
  check("F18 literal paths cannot masquerade as nested fields or array indexes",
    keyText.includes('["n.k"] 4 → 5') && keyText.includes("n.k 2 → 3") &&
    keyText.includes('tagged["k[0]"] null → absent') && keyText.includes('tagged.k[0] 0 → 1'));
  function distinctAliases(text) {
    return text.includes('shutDownReason["n.k"] 1 → 2 (+1)') &&
      text.includes("shutDownReason.n.k 6 → 7 (+1)") &&
      text.includes("shutDownReason.chance 0.1 → 0.3 (+0.2)") &&
      text.match(/shutDownReason/g)?.length === 3 &&
      text.includes('["other.lone"] 8 → 9 (+1)') && text.includes('["dropped.flag"] true → null');
  }
  check("F18 aliases preserve literal child keys, exact deltas and independent changes", distinctAliases(keyText));
  check("O08 runtime replacements show both binary class names",
    rowsIn("snap")[5].textContent.includes('runtime_class "gt.MTEPipeData" → "gt.MTEPipeBlockData"'));
  check("O07 recorded dimensions are named for the affected side",
    el("snap-scope").textContent.includes("Recorded dimensions only (A DIM1, overworld)"));
  const readings = rowsIn("snap")[4].textContent;
  check("an explicit null delta keeps the values without an estimate",
    readings.includes("chance 1e-17 → 1") && !readings.includes("chance 1e-17 → 1 (") &&
    readings.includes("noDelta 1 → 2") && !readings.includes("noDelta 1 → 2 ("));
  check("fractional changes use only finite deltas supplied by the backend",
    readings.includes("decimals.value 0.1 → 0.3") && !readings.includes("0.3 (") &&
    readings.includes("overflow ") && !readings.includes("Infinity") &&
    readings.includes("exact 0.25 → 0.75 (+0.5)"));
  check("numeric and textual readings with identical digits stay distinct",
    rowsIn("snap")[0].textContent.includes('counter ' + digits + ' → "' + digits + '"') &&
    rowsIn("snap")[1].textContent.includes('extra[0] "' + digits + '" → ' + digits));
  check("decimal string changes do not invent a numeric delta",
    rowsIn("snap")[2].textContent.includes('text "' + digits + '" → "1152921504606846977"') &&
    !rowsIn("snap")[2].textContent.includes('"1152921504606846977" (+1)'));
  check("machine replacements show the ID once even when mID was ignored",
    rowsIn("snap").slice(0, 3).every((row) => row.textContent.match(/mID 160 → 161/g)?.length === 1));
  check("legacy preview warning explains omitted values",
    el("snap-scope").textContent.includes("lack fingerprints") &&
    !el("snap-scope").textContent.includes("legacy omitted"));
  el("snap-copy").click();
  check("copy diff names both inputs", lastCopy() === "gtnh-inspect diff --a '/tmp/a.json' --b '/tmp/b.json' --json");
  el("snap-last").click();
  check("diff can reach records after 500", rowsIn("snap").length === 16);
  fire("snap-filter-status", "removed", "change");
  check("diff status filter", rowsIn("snap").length === 1 && rowsIn("snap")[0].textContent.includes("ReviewMachine615"));
  rowsIn("snap")[0].click();
  await wait(0);
  check("historical details use both snapshot revisions",
    el("snap-before").textContent.includes("/tmp/a.json") && el("snap-after").textContent.includes("/tmp/b.json") &&
    requests.filter((r) => r.route === "/api/snapshots/entry").slice(-2)
      .map((r) => r.query.get("revision")).join(",") === "11,22");
  check("history details distinguish an integer and a string",
    !el("snap-before").textContent.includes('"1152921504606846977"') &&
    el("snap-after").textContent.includes('"1152921504606846977"'));
  el("snap-copy-summary").click();
  check("diff summary retains scope and selected location",
    lastCopy().includes("ReviewMachine615") && lastCopy().includes("Sample limit"));
  check("F18 copied summary preserves null removal and both key spellings",
    lastCopy().includes('["a.b"] null → absent') && lastCopy().includes('["n.k"] 4 → 5') &&
    lastCopy().includes("n.k 2 → 3"));
  check("F18 copied summary mirrors the same unambiguous alias changes", distinctAliases(lastCopy()));
  el("snap-current").click();
  await wait(0);
  check("current NBT stays distinct from historical values",
    el("snap-current-result").textContent.includes("790") &&
    el("snap-current-result").textContent.includes("Current chunk only") &&
    el("snap-before").textContent.includes("1152921504606846977") &&
    el("snap-current-world").textContent === worlds[2].path);
  const priorAttaches = requests.filter((r) => r.route.startsWith("/api/probe/")).length;
  el("snap-live").click();
  check("jump fills point inspection without attaching",
    el("inspect-dim").value === "180" && el("inspect-pos").value === "-5,67,101" &&
    el("inspect-x").value === "-5" && el("inspect-z").value === "101" &&
    requests.filter((r) => r.route.startsWith("/api/probe/")).length === priorAttaches);
  snapTab.click();
  await wait(0);
  const oldHistory = deferNext("/api/snapshots/entry");
  rowsIn("snap")[0].click();
  fire("snap-b", snapshots[0].path, "change");
  oldHistory({ entry: { stale: true } });
  await wait(0);
  check("switching B clears results and rejects old details", !rowsIn("snap").length &&
    !el("snap-before").textContent && !el("snap-current-result").textContent &&
    !el("snap-summary").textContent && !el("snap-scope").textContent);
  fire("snap-b", snapshots[1].path, "change");
  const superseded = deferNext("/api/diff");
  el("snap-diff").click();
  fire("snap-ignore", "mUpdate,progress");
  superseded({ error: "obsolete" }, 409);
  await wait(0);
  check("editing ignore rejects an old error", !el("snap-status").textContent.includes("obsolete"));
  el("snap-partial").click();
  el("snap-diff").click();
  await wait(0);
  el("snap-copy").click();
  check("explicit partial mode copied to CLI", lastCopy().includes("--allow-partial") &&
    lastCopy().includes("--ignore 'mUpdate,progress'"));
  snapshots[1].revision = "33";
  el("snap-refresh").click();
  await wait(0);
  check("refresh invalidates a changed file at the same path", !rowsIn("snap").length);
  const third = { ...snapshots[1], path: "/tmp/c.json", revision: "44" };
  fixtures.set("/api/snapshots", () => ({ snapshots: [...snapshots, third] }));
  el("snap-refresh").click();
  await wait(0);
  fire("snap-b", third.path, "change");
  fire("snap-a", snapshots[1].path, "change");
  fixtures.set("/api/snapshots", () => ({ snapshots }));
  el("snap-refresh").click();
  await wait(0);
  check("lost side is cleared instead of comparing B against itself",
    el("snap-a").value === snapshots[1].path && !el("snap-b").value && el("snap-diff").disabled);
  fixtures.set("/api/snapshots", () => ({ snapshots: snapshots.slice(1) }));
  el("snap-refresh").click();
  await wait(0);
  check("single snapshot disables comparison", el("snap-diff").disabled);
  fixtures.set("/api/snapshots", () => ({ snapshots }));
  el("snap-refresh").click();
  await wait(0);
  check("importing the older file second selects a distinct ordered pair",
    el("snap-a").value === snapshots[0].path && el("snap-b").value === snapshots[1].path);

  fixtures.set("/api/snapshots/import", () => ({
    path: "/tmp/report.json",
    integer_paths: [["report", "observations", "counter"]],
    report: { report_format: 1, status: "FAIL", command: "probe watch", reason: "timeout",
      observations: { count: 1, counter: digits, text: digits },
      evidence: { snapshot: "/external/path.json", samples: ["<img>"] } },
  }));
  const reportStart = requests.length;
  fire("snap-import-path", "/tmp/report.json");
  el("snap-import").click();
  await wait(0);
  check("report evidence shown as text without auto-import",
    requests.length === reportStart + 1 && el("report-summary").textContent.includes("FAIL") &&
    el("report-files").textContent.includes("/external/path.json") &&
    el("report-body").textContent.includes("<img>") && !el("report-body").querySelector("img"));
  el("report-copy").click();
  for (const text of [el("report-body").textContent, lastCopy()]) {
    const compact = text.replace(/\s/g, "");
    check("report preserves integer and text types",
      (compact.includes('"counter":' + digits) || compact.includes('"counter":"' + digits + 'n"')) &&
      compact.includes('"text":"' + digits + '"'));
  }
  const invalidReport = deferNext("/api/snapshots/import");
  fire("snap-import-path", "/tmp/invalid.json");
  el("snap-import").click();
  invalidReport({ error: "duplicate JSON key" }, 400);
  await wait(0);
  check("a rejected report never leaves an earlier verdict on screen",
    el("snap-report").classList.contains("hidden") && !el("report-summary").textContent &&
    !el("report-body").textContent && el("toast").classList.contains("err") &&
    el("toast").textContent.includes("duplicate JSON key"));
  window.document.querySelector('[data-tab="settings"]').click();
  await wait(0);
  fixtures.set("/api/workspace", () => ({
    workspace: "/scratch", revision: "one", candidates: 5,
    counts: { probe: 2, inspect: 2, logs: 1, snapshots: 345, exports: 7, active: 3 },
  }));
  el("cfg-preview").click();
  await wait(0);
  check("cleanup preview shows scope, categories and kept counts before removal",
    el("cfg-clean-stats").textContent.includes("/scratch") && el("cfg-clean-stats").textContent.includes("345") &&
    !requests.some((r) => r.route === "/api/workspace/clean"));
  el("cfg-cancel").click();
  el("cfg-clean").click();
  check("cancel does not delete anything", !requests.some((r) => r.route === "/api/workspace/clean"));
  el("cfg-preview").click();
  await wait(0);
  el("cfg-clean").click();
  await wait(0);
  check("cleanup confirmation sends preview revision",
    requests.some((r) => r.route === "/api/workspace/clean" && r.body.revision === "one"));

  window.document.querySelector('[data-tab="live"]').click();
  for (const [id, raw] of [["live-min-delta", "9007199254740990.1"], ["live-min-delta", "1e-500"],
                           ["live-max", "200.000000000000001"], ["live-interval", "1e3"]]) {
    const before = requests.length, copies = copied.length, initial = el(id).value;
    fire(id, raw);
    el("live-connect").click();
    el("live-copy").click();
    await wait(0);
    check(id + " rejects " + raw + " before conversion",
      !requests.slice(before).some((r) => r.route === "/api/probe/connect") &&
      el("toast").classList.contains("err") && copied.length === copies);
    fire(id, initial);
  }
  for (const id of ["live-machine", "live-dims", "live-where", "live-until"]) {
    const before = requests.length, copies = copied.length, initial = el(id).value;
    fire(id, ",");
    el("live-connect").click();
    el("live-copy").click();
    await wait(0);
    check(id + " rejects separators without connecting or copying a broader command",
      !requests.slice(before).some((r) => r.route === "/api/probe/connect") &&
      el("toast").classList.contains("err") && copied.length === copies);
    fire(id, initial);
  }
  for (const id of ["inspect-dim", "inspect-x", "inspect-z"]) {
    const before = requests.length;
    for (const target of ["inspect-dim", "inspect-x", "inspect-z"]) fire(target, "1");
    fire(id, "1e-500");
    el("inspect-chunk").click();
    await wait(0);
    check(id + " rejects a fractional coordinate instead of inspecting zero",
      !requests.slice(before).some((r) => r.route === "/api/probe/chunk") &&
      el("toast").classList.contains("err"));
  }
  const watch = {
    pid: 77, dims: [180], max: 1000, interval: 750, machine: "MTEReview",
    all: true, changes: false, where: ["active=1"], until: [],
  };
  const liveState = {
    status: "stopped", entries: many, changes: [], changes_enabled: false, samples: 1, watch,
    alert: { count: 1, tick: 12, machines: [{ ...many[0], values: { counter: digits, text: digits } }] },
    integer_paths: [["alert", "machines", 0, "values", "counter"]],
    frame_id: "shown-frame-42",
    scope: { kind: "live", status: "partial", reasons: ["sample_limit"] },
  };
  fixtures.set("/api/probe/state", () => liveState);
  el("live-connect").click();
  await wait(0);
  el("live-last").click();
  check("live alert distinguishes integers from identical digit strings",
    el("live-alert").textContent.includes("counter=" + digits) &&
    el("live-alert").textContent.includes('text="' + digits + '"'));
  check("live page reaches 616 and discloses sample limit",
    rowsIn("live").length === 16 && el("live-scope").textContent.includes("Sample limit"));
  fire("live-search", "ReviewMachine615");
  rowsIn("live")[0].click();
  check("live search and selection prefill TE", rowsIn("live").length === 1 &&
    el("inspect-pos").value === "-5,67,101");
  el("live-copy").click();
  check("copy watch includes the active sample arguments",
    lastCopy().includes("gtnh-inspect probe watch --pid 77") && lastCopy().includes("--dim 180") &&
    lastCopy().includes("--no-config") && !lastCopy().includes("--world") &&
    lastCopy().includes("--where 'active=1'") && lastCopy().endsWith("--jsonl"));
  liveState.changes = changes;
  liveState.changes_enabled = true;
  el("live-connect").click();
  await wait(0);
  fire("live-filter-status", "added", "change");
  check("live changes show actual nested field values", rowsIn("live").length === 1 &&
    rowsIn("live")[0].textContent.includes("tank.amount 10 → 20 (+10)"));
  fixtures.set("/api/probe/save", () => ({ path: "/tmp/saved.json" }));
  el("live-save").click();
  await wait(0);
  check("saving a stopped watch requests the displayed frame",
    requests.some((r) => r.route === "/api/probe/save" && r.body?.frame_id === "shown-frame-42"));
  fire("live-pid", "65550");
  fire("live-machine", "NewMachine");
  fire("live-until", "progress>2000");
  el("live-copy").click();
  check("edited watch form replaces the stopped PID, machine and alert",
    lastCopy().includes("--pid 65550") && lastCopy().includes("--machine NewMachine") &&
    lastCopy().includes("--until 'progress>2000'") && !el("live-until-hint").classList.contains("hidden"));
  const lateFind = deferNext("/api/probe/find");
  el("live-find").click();
  fire("live-pid", "123456");
  lateFind({ games: [{ pid: 222 }] });
  await wait(0);
  check("late game detection does not overwrite manual PID", el("live-pid").value === "123456");
  const multipleGames = deferNext("/api/probe/find");
  el("live-find").click();
  multipleGames({games: [{pid: 121, instance: "Alpha"}, {pid: 234, instance: "Beta"}]});
  await wait(0);
  const choices = el("live-games").querySelectorAll("button");
  check("multiple game candidates require a choice", choices.length === 2 &&
    choices[0].textContent.includes("Alpha") && el("live-pid").value === "123456");
  choices[1].click();
  check("the selected candidate sets the PID", el("live-pid").value === "234");
  el("inspect-result").textContent = "old target";
  el("live-find").click();
  await wait(0);
  check("switching game clears the previous inspection result",
    el("live-pid").value === "1" && !el("inspect-result").textContent);
  fire("cfg-pid", "auto");
  fire("cfg-csv-dir", "/tmp/csv");
  el("cfg-save").click();
  await wait(0);
  check("CLI auto PID does not block unrelated settings",
    requests.some((r) => r.route === "/api/config" && r.body?.pid === "auto" && r.body.csv_dir === "/tmp/csv"));
  check("browsing and selecting worlds do not persist CLI defaults",
    !requests.some((r) => r.route === "/api/config" && (r.body?.world || r.body?.saves)));
  const settingsTab = window.document.querySelector('[data-tab="settings"]');
  const firstSettings = deferNext("/api/config");
  settingsTab.click();
  const loadRequests = requests.length;
  el("cfg-save").click();
  check("no writes until preferences arrive", el("cfg-save").disabled &&
    el("cfg-pid").disabled && requests.length === loadRequests);
  const finalSettings = deferNext("/api/config");
  settingsTab.click();
  const config = { pid: 124, world: "/saves/a", saves: "/saves" };
  finalSettings({config});
  await wait(0);
  firstSettings({config: {pid: 987}});
  await wait(0);
  check("late settings response discarded", el("cfg-pid").value === "124" && !el("cfg-save").disabled);
  const update = deferNext("/api/config");
  const refresh = deferNext("/api/worlds");
  fire("cfg-world", "/saves/new");
  el("cfg-save").click();
  const patch = requests[requests.length - 1].body;
  check("only changed preferences sent", Object.keys(patch).join() === "world");
  update({ config: { ...config, world: "/saves/new" } });
  await wait(0);
  refresh({ worlds: [{ path: "/saves/new", name: "New", dims: ["overworld"] }] });
  await wait(0);
  check("saving reloads world choices", el("browse-world").value === "/saves/new" &&
    el("live-world").value === "/saves/new");
  check("all staged responses were requested", delayed.size === 0);
} catch (error) {
  failures.push("exception: " + error);
  console.error(error);
}

check("no runtime JS errors", errors.length === 0, errors.join("; "));
console.log(failures.length ? `\n${failures.length} frontend check(s) failed` : "\nall frontend checks passed");
process.exit(failures.length ? 1 : 0);
