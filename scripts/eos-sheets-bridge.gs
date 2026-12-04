/**
 * EOS Personal KB Google Sheets Bridge (Apps Script).
 *
 * Connects apps that support Google Sheets (without custom MCP connectors)
 * to your local EOS Personal KB & remote coding-agent server over HTTPS.
 *
 * Setup:
 * 1. Create a private Google Sheet -> Extensions -> Apps Script -> paste this file.
 * 2. Project Settings -> Script Properties:
 *      EOS_BRIDGE_URL    = https://your-domain.example/bridge/personal
 *      EOS_BRIDGE_SECRET = <value of EOS_MCP_BRIDGE_SECRET from .eos.local>
 * 3. Run `setupBridgeSheet()` once to create headers on the `Requests` tab.
 * 4. Run `installTrigger()` once to register both the installable `onChange` trigger
 *    (instant on UI edits) and a 1-minute time-driven trigger (required because
 *    Google Sheets API `values.append` does not fire `onChange`).
 *
 * Sheet columns on `Requests`:
 *   A: id | B: action | C: payload (JSON) | D: status | E: response | F: updated_at
 *
 * Rows with an empty or `pending` status are processed. A row is marked
 * `processing` before its request is sent. If an execution dies mid-request
 * (for example the Apps Script time limit), the row stays `processing` and is
 * not retried automatically, because the action may already have run on the
 * server and actions such as `kb_log` or `agent_start` are not idempotent.
 * Check the server side, then set the status back to `pending` to retry.
 */

const SHEET_NAME = "Requests";
const HEADERS = ["id", "action", "payload", "status", "response", "updated_at"];

function setupBridgeSheet() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName(SHEET_NAME);
  if (!sheet) {
    sheet = ss.insertSheet(SHEET_NAME);
  }
  const firstRow = sheet.getRange(1, 1, 1, HEADERS.length).getValues()[0];
  if (firstRow[0] !== "id") {
    sheet.getRange(1, 1, 1, HEADERS.length).setValues([HEADERS]);
    sheet.setFrozenRows(1);
  }
}

function installTrigger() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const triggers = ScriptApp.getProjectTriggers();
  for (const t of triggers) {
    const fn = t.getHandlerFunction();
    if (fn === "onSheetChange" || fn === "processPendingRows") {
      ScriptApp.deleteTrigger(t);
    }
  }
  ScriptApp.newTrigger("onSheetChange").forSpreadsheet(ss).onChange().create();
  ScriptApp.newTrigger("processPendingRows").timeBased().everyMinutes(1).create();
}

function onSheetChange(e) {
  if (e && e.changeType && !["INSERT_ROW", "EDIT", "OTHER"].includes(e.changeType)) {
    return;
  }
  processPendingRows();
}

function processPendingRows() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) {
    return;
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const bridgeUrl = (props.getProperty("EOS_BRIDGE_URL") || "").trim();
    const bridgeSecret = (props.getProperty("EOS_BRIDGE_SECRET") || "").trim();
    if (!bridgeUrl || !bridgeSecret) {
      throw new Error("Set EOS_BRIDGE_URL and EOS_BRIDGE_SECRET in Script Properties.");
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = ss.getSheetByName(SHEET_NAME);
    if (!sheet || sheet.getLastRow() < 2) {
      return;
    }

    const range = sheet.getRange(2, 1, sheet.getLastRow() - 1, HEADERS.length);
    const rows = range.getValues();

    for (let i = 0; i < rows.length; i++) {
      const rowNum = i + 2;
      const [idVal, actionVal, payloadVal, statusVal] = rows[i];
      const action = String(actionVal || "").trim();
      const status = String(statusVal || "").trim().toLowerCase();

      if (!action || (status && status !== "pending")) {
        continue;
      }

      if (!idVal) {
        sheet.getRange(rowNum, 1).setValue(Utilities.getUuid().slice(0, 8));
      }
      sheet.getRange(rowNum, 4).setValue("processing");
      SpreadsheetApp.flush();

      const body = {
        action: action,
        payload: typeof payloadVal === "string" && payloadVal.trim() ? payloadVal.trim() : "{}",
      };

      let finalStatus = "done";
      let responseText = "";
      try {
        const resp = UrlFetchApp.fetch(bridgeUrl, {
          method: "post",
          contentType: "application/json",
          headers: { "X-EOS-Bridge-Secret": bridgeSecret },
          payload: JSON.stringify(body),
          muteHttpExceptions: true,
        });
        const code = resp.getResponseCode();
        const parsed = JSON.parse(resp.getContentText() || "{}");
        if (code >= 200 && code < 300 && parsed.ok) {
          responseText = String(parsed.text || "OK");
        } else {
          finalStatus = "error";
          responseText = "HTTP " + code + ": " + String(parsed.error || resp.getContentText());
        }
      } catch (err) {
        finalStatus = "error";
        responseText = String(err);
      }

      sheet.getRange(rowNum, 4, 1, 3).setValues([
        [finalStatus, responseText.slice(0, 45000), new Date().toISOString()],
      ]);
    }
  } finally {
    lock.releaseLock();
  }
}
