// EOS prod write guard for opencode 2.x. Installed by scripts/eos-prod-guard-install; do not edit.
//
// Every tool call is sent to the root-owned hook before it runs. The hook
// answers {} (go on) or {"decision": "deny", "reason": ...}. Anything else, a
// missing install included, blocks the call. The hook may take hours: it waits
// for the phone approval, and the call then simply continues.
import { spawn } from "node:child_process";

const HOOK = "__HOOK__";
const PROFILE = "__PROFILE__";

// opencode can load this file from the global and a profile folder. One call must
// be judged once, and the profile copy knows the profile (the global one has none).
const shared = (globalThis[Symbol.for("eos-prod-guard")] ??= { judged: new Map(), profile: "" });
const judged = shared.judged;

const ask = payload => new Promise((resolve, reject) => {
  const fail = why => reject(new Error(`PROD WRITE GUARD: ${why}; failing closed`));
  const child = spawn(HOOK, ["--harness", "opencode"], {
    stdio: ["pipe", "pipe", "pipe"], env: { ...process.env, EOS_AGENT_PROFILE_NAME: shared.profile || process.env.EOS_AGENT_PROFILE_NAME || "default" } });
  let out = "", err = "";
  child.stdout.on("data", part => { out += part; });
  child.stderr.on("data", part => { err += part; });
  child.stdin.on("error", () => {});
  child.on("error", error => fail(`the hook did not start (${error.message})`));
  child.on("close", code => {
    if (code !== 0) return fail(err.trim() || `the hook ended with ${code}`);
    let answer;
    try { answer = JSON.parse(out); } catch { return fail("the hook gave no answer"); }
    if (answer && answer.decision === "deny") return reject(new Error(answer.reason));
    if (answer && Object.keys(answer).length === 0) return resolve();
    fail("the hook gave an unknown answer");
  });
  child.stdin.end(JSON.stringify(payload));
});

export default {
  id: "eos-prod-guard",
  setup: async ctx => {
    shared.profile ||= PROFILE;
    await ctx.tool.hook("execute.before", async event => {
      const key = JSON.stringify([event.sessionID, event.id, event.tool, event.input]);
      if (!judged.has(key)) {
        let cwd = ctx.location?.directory;
        try { cwd = (await ctx.session.get({ sessionID: event.sessionID })).location.directory ?? cwd; } catch { /* keep the project folder */ }
        // Another copy may have started while the session was read.
        if (!judged.has(key)) {
          judged.set(key, ask({ tool: event.tool, input: event.input, session: event.sessionID, cwd }));
          const forget = () => setTimeout(() => judged.delete(key), 60000).unref?.();
          judged.get(key).then(forget, forget);
        }
      }
      await judged.get(key);
    });
  },
};
