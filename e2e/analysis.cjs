// Run with Node, Playwright (Chromium), React 18 and React DOM 18.
// No real Hermes installation, messages or LLM calls.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  try {
    const page = await browser.newPage({ viewport: { width: 980, height: 720 } });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.setContent('<div id="app"></div>');
    for (const name of ["react", "react-dom"]) {
      const root = path.dirname(require.resolve(name + "/package.json"));
      await page.addScriptTag({ path: path.join(root, "umd", name + ".production.min.js") });
    }
    await page.evaluate(() => {
      window.posts = 0;
      window.data = {
        gates: { observed_sessions: 7, detector: { open: true }, llm: { min_sessions: 10 } },
        suggestions: [{ id: 1, title: "Trim repeated tool output", risk: "low", category: "tool_results",
          evidence: "Tool results account for 55% of input.", plan_md: "1. Limit result size.", est_savings_pct: 7 }],
        analysis: { manual: "ready", mode: "automatic", next_in: 3 },
      };
      window.__HERMES_PLUGIN_SDK__ = {
        React, hooks: React, components: {},
        async fetchJSON(url, options) {
          if (options?.method === "POST") {
            window.posts++;
            window.data.refresh = { status: "pending" };
            window.data.analysis.manual = "busy";
            return { queued: true };
          }
          if (url.endsWith("/suggestions")) {
            if (window.fail) throw new Error("offline");
            return structuredClone(window.data);
          }
          return { has_any_data: true, cache_hit_rate: 0.4, categories: { tool_results: 500 }, total: 500 };
        },
      };
      window.__HERMES_PLUGINS__ = {
        register(_, Component) {
          ReactDOM.createRoot(document.getElementById("app")).render(React.createElement(Component));
        },
      };
    });
    await page.addScriptTag({ path: path.resolve(__dirname, "../dashboard/dist/index.js") });
    page.setDefaultTimeout(7000);
    const status = page.getByRole("status");
    const wait = text => status.filter({ hasText: text }).waitFor();
    const focus = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await wait("3 more recorded sessions");
    assert.equal(await page.getByText("Refresh suggestions").count(), 0);
    await page.evaluate(() => { data.gates.observed_sessions = 10; });
    await focus();
    await page.getByText("Refresh suggestions").click();
    await wait("Queued");
    await page.evaluate(() => {
      data.refresh.status = "running";
      data.analysis.latest = { run_id: 1, ts: 100, status: "running", stage: "evaluate", tokens_input: 300, tokens_output: 50 };
    });
    await wait("Checking evidence"); // poll, without focus or navigation
    assert.equal(await page.getByText("Analyzing…").isDisabled(), true);
    assert.equal(await page.getByText("Copy plan").isEnabled(), true);
    await page.evaluate(() => {
      data.refresh = null;
      Object.assign(data.analysis.latest, { status: "failed", error_type: "APITimeoutError" });
      data.analysis.manual = "ready";
    });
    await wait("timed out");
    await page.getByText("Analysis details").click();
    await page.getByText("350 tokens (partial)").waitFor();
    await page.setViewportSize({ width: 390, height: 840 });
    assert.equal(await page.evaluate(() => document.body.scrollWidth <= innerWidth), true);
    await page.getByText("Retry analysis").click();
    await wait("Queued");
    await page.evaluate(() => {
      data.refresh = { status: "done" };
      data.analysis.manual = "unchanged";
      data.analysis.latest = { run_id: 2, status: "done", ts: 101, completed_at: 102,
        candidate_count: 2, accepted_count: 1, tokens_input: 100, tokens_output: 60 };
      data.analysis.last_success = data.analysis.latest;
      data.suggestions[0].title = "Reduce repeated context";
    });
    await wait("1 of 2 passed review");
    await page.getByText("Reduce repeated context").waitFor();
    assert.equal(await page.evaluate(() => window.posts), 2);
    await page.evaluate(() => { window.fail = true; });
    await focus();
    await page.getByText("Check status").waitFor();
    assert.equal(await page.getByText("Copy plan").isEnabled(), true);
    assert.deepEqual(errors, []);
    console.log("Dashboard refresh scenario passed");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
