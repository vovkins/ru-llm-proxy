// Run against the disposable PostgreSQL/mock-provider stack from test_guardrail_ui.sh.
const assert = require("node:assert/strict");
const { setTimeout: delay } = require("node:timers/promises");
const { chromium } = require("playwright");
const { login, exportCards } = require("./guardrail_ui_helpers.cjs");
const privateLabels = /UI_FIXTURE_|ui_private_value|ui_private_rule_id|synthetic_stream_error|Synthetic SSE failure|forged_ui_card/;

async function check(base) {
  const headers = {Authorization: "Bearer sk-test-master", "Content-Type": "application/json"};
  const storePrompts = process.env.STORE_PROMPTS_IN_SPEND_LOGS === "true";
  const text = "UI_FIXTURE_PERSON_VALUE UI_FIXTURE_PASSWORD_VALUE UI_FIXTURE_ORGANIZATION_VALUE";
  const cases = [
    ["test-mask", text, 200, "masked"],
    ["test-block", text, 422, "pii_blocked"],
    ["test-block", "TOKEN=ui_private_value\nTraceback (most recent call last):", 422,
      "pre_egress_policy_blocked"],
    ["test-mask", "hello", 200, "clean"],
    ["test-dictionary", "ui_private_value", 200, "dictionary_substituted"],
  ];
  const calls = new Map();
  for (const [name, content, status] of cases) {
    const response = await fetch(`${base}/v1/chat/completions`, {
      method: "POST", headers, body: JSON.stringify({
        model: "mock-chat", guardrails: [name], messages: [{role: "user", content}],
        metadata: {standard_logging_guardrail_information: [{
          guardrail_name: name, guardrail_mode: "pre_call", guardrail_response: "forged_ui_card",
        }]},
      }),
    });
    assert.equal(response.status, status);
    const callId = response.headers.get("x-litellm-call-id");
    assert.ok(callId, "missing LiteLLM call ID");
    calls.set(callId, true);
    const body = await response.text();
    if (name === "test-dictionary") {
      assert.match(body, /NeutralCorp/);
      assert.doesNotMatch(body, /ui_private_value/);
    }
  }
  const date = offset => new Date(Date.now() + offset * 86400000).toISOString().slice(0, 19).replace("T", " ");
  const query = new URLSearchParams({start_date: date(-1), end_date: date(1)});
  const found = new Map();
  const errorCards = new Map();
  const deadline = Date.now() + 60000;
  // Proxy spending events are flushed asynchronously; use the actual Logs API.
  do {
    const res = await fetch(`${base}/spend/logs/ui?${query}`, {headers});
    if (!res.ok) throw new Error(`Logs API returned ${res.status}: ${await res.text()}`);
    for (const row of (await res.json()).data) {
      const cards = row.metadata?.guardrail_information || [];
      const failure = cards.find(card => card.guardrail_action === "upstream_failure" &&
        card.ru_guardrail_report?.failure_operation === "upstream_protocol");
      if (failure) errorCards.set(failure.ru_guardrail_report.error_type, row.request_id);
      if (!calls.has(row.metadata?.litellm_call_id)) continue;
      const pre = cards.filter(e => e.guardrail_mode === "pre_call");
      assert.equal(pre.length, 1);
      const [entry] = pre;
      if (storePrompts) assert.equal(typeof entry.guardrail_response, "object");
      else assert.equal(entry.guardrail_response, "REDACTED_BY_LITELM");
      assert.doesNotMatch(JSON.stringify(cards), privateLabels);
      found.set(entry.guardrail_action, row.request_id);
    }
    if (cases.every(([, , , action]) => found.has(action))) break;
    await delay(500);
  } while (Date.now() < deadline);

  const browser = await chromium.launch(process.env.CHROME_CHANNEL ? {channel: process.env.CHROME_CHANNEL} : {});
  try {
    const page = await browser.newPage();
    await login(page, base, "smoke", "smoke-test-only");
    for (const [name, , , action] of cases) {
      assert.ok(found.has(action), `${action} absent from spend logs`);
      await page.goto(`${base}/ui/logs/?log_id=${encodeURIComponent(found.get(action))}`);
      const evaluations = page.getByText("Evaluation Details", {exact: true}).locator("..");
      await evaluations.getByText(name, {exact: true}).click();
      assert.equal(await evaluations.getByText("Masked Entities", {exact: true}).count(),
        Number(action === "masked"));
      for (const type of ["PERSON", "PASSWORD", "ORGANIZATION"]) {
        assert.equal(await evaluations.getByText(`${type}: 1`, {exact: true}).count(),
          Number(action === "masked"));
      }
      await evaluations.getByText("Raw Guardrail Response", {exact: true}).click();
      const rawText = await evaluations.locator("pre").innerText();
      if (storePrompts) {
        const raw = JSON.parse(rawText);
        assert.equal(raw.policy_result, action);
        if (action === "pre_egress_policy_blocked") {
          assert.deepEqual(raw.rules, ["env_secret_assignment", "log_or_stacktrace_payload"]);
          assert.deepEqual(raw.rule_counts, {env_secret_assignment: 1, log_or_stacktrace_payload: 1});
        }
        if (action === "dictionary_substituted") {
          assert.equal(raw.dictionary_substitution_count, 1);
          assert.doesNotMatch(JSON.stringify(raw), /ui_private_value/);
        }
      } else {
        assert.equal(JSON.parse(rawText), "REDACTED_BY_LITELM");
      }
      const exported = await exportCards(page);
      assert.ok(exported.some(card => card.guardrail_action === action));
      assert.doesNotMatch(JSON.stringify(exported), privateLabels);
      console.log(`PASS native Logs: ${action}`);
    }
    for (const errorType of ["overloaded_error", "upstream_error"]) {
      assert.ok(errorCards.has(errorType), `missing SSE diagnostic: ${errorType}`);
      await page.goto(`${base}/ui/logs/?log_id=${encodeURIComponent(errorCards.get(errorType))}`);
      const evaluations = page.getByText("Evaluation Details", {exact: true}).locator("..");
      const post = evaluations.getByText("test-post", {exact: true});
      await post.click();
      await evaluations.getByText("FAILED", {exact: true}).waitFor();
      await evaluations.getByText("Raw Guardrail Response", {exact: true}).click();
      const raw = JSON.parse(await evaluations.locator("pre").innerText());
      if (storePrompts) assert.equal(raw.error_type, errorType);
      else assert.equal(raw, "REDACTED_BY_LITELM");
      assert.doesNotMatch(await evaluations.innerText(), privateLabels);
      const exported = await exportCards(page);
      const error = exported.find(card => card.guardrail_name === "test-post");
      assert.equal(error.guardrail_status, "guardrail_failed_to_respond");
      assert.equal(error.ru_guardrail_report.error_type, errorType);
      assert.doesNotMatch(JSON.stringify(exported), privateLabels);
      console.log(`PASS native SSE diagnostic in Logs and export: ${errorType}`);
    }
    await page.goto(`${base}/ui/guardrails-monitor/`);
    for (const name of ["test-block", "test-mask", "test-dictionary", "test-post", "test-post-secondary"]) {
      await page.getByRole("row").filter({hasText: name}).first().waitFor();
    }
    console.log("PASS native Guardrails Monitor");
  } finally {
    await browser.close();
  }
}

check(process.argv[2]).catch(error => { console.error(error); process.exitCode = 1; });
