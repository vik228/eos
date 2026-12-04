#!/usr/bin/env bash
# Mocked validation of scripts/eos-sheets-bridge.gs. Loads the Apps Script
# source in a Node VM with in-memory stand-ins for SpreadsheetApp, ScriptApp,
# LockService, PropertiesService, UrlFetchApp and Utilities. No network and
# no real spreadsheet are touched.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! command -v node >/dev/null 2>&1; then
  echo "SKIP: node not found; Sheets bridge Apps Script test needs node"
  exit 0
fi

node - "$ROOT/scripts/eos-sheets-bridge.gs" <<'JS'
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const source = fs.readFileSync(process.argv[2], "utf8");

function makeEnv({ props = {}, lockFree = true, fetchImpl } = {}) {
  const state = { triggers: [], fetches: [], rows: [], lockHeld: false };

  const sheet = {
    getLastRow: () => state.rows.length,
    getRange: (row, col, numRows = 1, numCols = 1) => ({
      getValues: () =>
        Array.from({ length: numRows }, (_, r) =>
          Array.from({ length: numCols }, (_, c) => (state.rows[row - 1 + r] || [])[col - 1 + c] ?? "")
        ),
      setValues: (values) => {
        values.forEach((vals, r) => {
          const target = (state.rows[row - 1 + r] = state.rows[row - 1 + r] || []);
          vals.forEach((v, c) => (target[col - 1 + c] = v));
        });
      },
      setValue: (v) => {
        const target = (state.rows[row - 1] = state.rows[row - 1] || []);
        target[col - 1] = v;
      },
    }),
    setFrozenRows: () => {},
  };
  const spreadsheet = { getSheetByName: (n) => (n === "Requests" ? sheet : null), insertSheet: () => sheet };

  function triggerBuilder(handler) {
    const t = { handler, kind: null, minutes: null, getHandlerFunction: () => handler };
    return {
      forSpreadsheet: () => ({ onChange: () => ({ create: () => (t.kind = "onChange", state.triggers.push(t), t) }) }),
      timeBased: () => ({
        everyMinutes: (m) => ({ create: () => ((t.kind = "time"), (t.minutes = m), state.triggers.push(t), t) }),
      }),
    };
  }

  const context = {
    SpreadsheetApp: { getActiveSpreadsheet: () => spreadsheet, flush: () => {} },
    ScriptApp: {
      getProjectTriggers: () => state.triggers.slice(),
      deleteTrigger: (t) => (state.triggers = state.triggers.filter((x) => x !== t)),
      newTrigger: triggerBuilder,
    },
    LockService: {
      getScriptLock: () => ({
        tryLock: () => (lockFree && !state.lockHeld ? (state.lockHeld = true) : false),
        releaseLock: () => (state.lockHeld = false),
      }),
    },
    PropertiesService: { getScriptProperties: () => ({ getProperty: (k) => props[k] ?? null }) },
    UrlFetchApp: {
      fetch: (url, opts) => {
        state.fetches.push({ url, opts });
        return fetchImpl ? fetchImpl(url, opts) : { getResponseCode: () => 200, getContentText: () => '{"ok":true,"text":"OK done"}' };
      },
    },
    Utilities: { getUuid: () => "abcdef12-3456-7890" },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  return { ctx: context, state };
}

const PROPS = { EOS_BRIDGE_URL: "https://bridge.test/bridge/personal", EOS_BRIDGE_SECRET: "test-secret" };
const HEADER = ["id", "action", "payload", "status", "response", "updated_at"];

// 1. installTrigger registers exactly one onChange and one 1-minute time trigger,
//    stays idempotent on reinstall, and leaves unrelated triggers alone.
{
  const { ctx, state } = makeEnv({ props: PROPS });
  state.triggers.push({ handler: "somethingElse", kind: "time", getHandlerFunction: () => "somethingElse" });
  state.triggers.push({ handler: "onSheetChange", kind: "onChange", getHandlerFunction: () => "onSheetChange" }); // legacy install
  ctx.installTrigger();
  ctx.installTrigger();
  const mine = state.triggers.filter((t) => t.handler !== "somethingElse");
  assert.deepStrictEqual(
    mine.map((t) => [t.handler, t.kind, t.minutes]).sort(),
    [["onSheetChange", "onChange", null], ["processPendingRows", "time", 1]].sort()
  );
  assert.ok(state.triggers.some((t) => t.handler === "somethingElse"), "unrelated trigger must survive");
  console.log("ok - installTrigger is idempotent and installs onChange + 1-minute poll");
}

// 2. Polling processes API-appended rows (empty status) and pending rows; skips
//    done/error/processing rows; sends the secret header and the raw payload.
{
  const { ctx, state } = makeEnv({ props: PROPS });
  state.rows = [
    HEADER,
    ["", "kb_list_projects", "", "", "", ""], // values.append style: no id, no status
    ["r2", "kb_search", '{"query":"x"}', "pending", "", ""],
    ["r3", "kb_log", "{}", "done", "old", "t"],
    ["r4", "kb_log", "{}", "error", "old", "t"],
    ["r5", "agent_start", "{}", "processing", "", "t"], // stuck row: never retried
    ["r6", "", "{}", "", "", ""], // no action: ignored
  ];
  ctx.processPendingRows();
  assert.strictEqual(state.fetches.length, 2);
  for (const f of state.fetches) {
    assert.strictEqual(f.url, PROPS.EOS_BRIDGE_URL);
    assert.strictEqual(f.opts.method, "post");
    assert.strictEqual(f.opts.headers["X-EOS-Bridge-Secret"], "test-secret");
  }
  assert.deepStrictEqual(JSON.parse(state.fetches[0].opts.payload), { action: "kb_list_projects", payload: "{}" });
  assert.deepStrictEqual(JSON.parse(state.fetches[1].opts.payload), { action: "kb_search", payload: '{"query":"x"}' });
  assert.strictEqual(state.rows[1][0], "abcdef12", "missing id is filled");
  assert.strictEqual(state.rows[1][3], "done");
  assert.strictEqual(state.rows[1][4], "OK done");
  assert.strictEqual(state.rows[2][3], "done");
  assert.strictEqual(state.rows[3][3], "done");
  assert.strictEqual(state.rows[4][3], "error");
  assert.strictEqual(state.rows[5][3], "processing", "stuck processing rows are not retried");
  assert.strictEqual(state.lockHeld, false, "lock released");
  ctx.processPendingRows();
  assert.strictEqual(state.fetches.length, 2, "second poll does not re-send completed rows");
  console.log("ok - poll processes appended/pending rows once and skips others");
}

// 3. When another execution holds the lock, the run is a no-op; the next poll
//    picks the row up.
{
  const { ctx, state } = makeEnv({ props: PROPS });
  state.rows = [HEADER, ["", "kb_list_projects", "", "", "", ""]];
  state.lockHeld = true;
  ctx.processPendingRows();
  assert.strictEqual(state.fetches.length, 0);
  assert.strictEqual(state.rows[1][3], "");
  state.lockHeld = false;
  ctx.processPendingRows();
  assert.strictEqual(state.fetches.length, 1);
  assert.strictEqual(state.rows[1][3], "done");
  console.log("ok - busy lock skips the run and the next poll recovers");
}

// 4. Server errors and transport errors mark the row as error.
{
  const { ctx, state } = makeEnv({
    props: PROPS,
    fetchImpl: () => ({ getResponseCode: () => 401, getContentText: () => '{"ok":false,"error":"unauthorized"}' }),
  });
  state.rows = [HEADER, ["a", "kb_list_projects", "", "pending", "", ""]];
  ctx.processPendingRows();
  assert.strictEqual(state.rows[1][3], "error");
  assert.strictEqual(state.rows[1][4], "HTTP 401: unauthorized");

  const env2 = makeEnv({ props: PROPS, fetchImpl: () => { throw new Error("DNS failure"); } });
  env2.state.rows = [HEADER, ["b", "kb_list_projects", "", "", "", ""]];
  env2.ctx.processPendingRows();
  assert.strictEqual(env2.state.rows[1][3], "error");
  assert.match(env2.state.rows[1][4], /DNS failure/);
  console.log("ok - HTTP and transport failures mark the row as error");
}

// 5. onSheetChange ignores irrelevant change types; missing config fails loudly
//    without touching rows and still releases the lock.
{
  const { ctx, state } = makeEnv({ props: PROPS });
  state.rows = [HEADER, ["", "kb_list_projects", "", "", "", ""]];
  ctx.onSheetChange({ changeType: "FORMAT" });
  assert.strictEqual(state.fetches.length, 0);
  ctx.onSheetChange({ changeType: "INSERT_ROW" });
  assert.strictEqual(state.fetches.length, 1);

  const env2 = makeEnv({ props: {} });
  env2.state.rows = [HEADER, ["", "kb_list_projects", "", "", "", ""]];
  assert.throws(() => env2.ctx.processPendingRows(), /EOS_BRIDGE_URL and EOS_BRIDGE_SECRET/);
  assert.strictEqual(env2.state.rows[1][3], "");
  assert.strictEqual(env2.state.lockHeld, false);
  console.log("ok - change-type filter and missing-config guard");
}
JS
echo "sheets bridge tests passed"
