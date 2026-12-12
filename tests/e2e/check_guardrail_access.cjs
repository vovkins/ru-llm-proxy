// Native LiteLLM authorization checks against disposable PostgreSQL fixtures.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { setTimeout: delay } = require("node:timers/promises");
const { chromium, errors } = require("playwright");
const { sessionKey, login, exportButton, exportCards } = require("./guardrail_ui_helpers.cjs");

const master = "sk-test-master";
const password = "Test-guardrail-access-only!451";
const person = "UI_FIXTURE_PERSON_VALUE";
const denied = response => [401, 403, 404].includes(response.status);

async function check(base, compose) {
  async function request(path, key, payload) {
    const headers = {"Content-Type": "application/json"};
    if (key) headers.Authorization = `Bearer ${key}`;
    return fetch(base + path, {
      headers, body: JSON.stringify(payload), method: payload ? "POST" : "GET", signal: AbortSignal.timeout(15000),
    });
  }
  async function manage(path, payload) {
    const response = await request(path, master, payload);
    assert.ok(response.ok, `${path}: HTTP ${response.status}`);
    return response.json();
  }
  function sql(input) {
    execFileSync(compose[0], [...compose.slice(1), "exec", "-T", "db",
      "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres"], {input, timeout: 15000});
  }

  const prefix = `gr-${randomUUID()}`;
  const orgA = `${prefix}-org-a`;
  const orgB = `${prefix}-org-b`;
  // Organization management is Enterprise-only. Seed existing schema rows
  // directly; every request and access check goes through native auth.
  sql(`
    INSERT INTO "LiteLLM_BudgetTable" (budget_id, created_by, updated_by)
    VALUES ('${prefix}', 'guardrail-e2e', 'guardrail-e2e');
    INSERT INTO "LiteLLM_OrganizationTable"
      (organization_id, organization_alias, budget_id, created_by, updated_by)
    VALUES
      ('${orgA}', '${orgA}', '${prefix}', 'guardrail-e2e', 'guardrail-e2e'),
      ('${orgB}', '${orgB}', '${prefix}', 'guardrail-e2e', 'guardrail-e2e');
  `);
  const teams = [
    {team_id: `${prefix}-team-a1`, organization_id: orgA},
    {team_id: `${prefix}-team-a2`, organization_id: orgA},
    {team_id: `${prefix}-team-b1`, organization_id: orgB},
  ];
  for (const team of teams) {
    await manage("/team/new", {
      ...team, team_alias: team.team_id, models: ["mock-chat"], team_member_permissions: ["/spend/logs"],
    });
  }

  async function user(label, {team, org, role = "internal_user", orgRole = role, visible = []} = {}) {
    const userId = `${prefix}-${label}`;
    const email = `${userId}@example.test`;
    await manage("/user/new", {user_id: userId, user_email: email, user_role: role,
      teams: team ? [team.team_id] : [], auto_create_key: false});
    if (team || org) {
      sql(`INSERT INTO "LiteLLM_OrganizationMembership" (user_id, organization_id, user_role)
           VALUES ('${userId}', '${team?.organization_id ?? org}', '${orgRole}');`);
    }
    const invitation = await manage("/invitation/new", {user_id: userId});
    const token = await request(`/onboarding/get_token?invite_link=${encodeURIComponent(invitation.id)}`);
    assert.ok(token.ok, `missing onboarding token for ${label}: ${token.status}`);
    const claim = await request("/onboarding/claim_token", sessionKey((await token.json()).token), {
      invitation_link: invitation.id, user_id: userId, password,
    });
    assert.ok(claim.ok, `could not set password for ${label}: ${claim.status}`);
    return {label, userId, email, team, org, visible};
  }
  const owner = await user("owner", {team: teams[0], visible: ["owner"]});
  const teammate = await user("team-reader", {team: teams[0], visible: ["owner"]});
  const sameOrg = await user("same-org-other-team", {team: teams[1], visible: ["same-org-other-team"]});
  const otherOrg = await user("other-org", {team: teams[2], visible: ["other-org", "other-org-block"]});
  const orgAdmin = await user("org-admin", {org: orgA, orgRole: "org_admin"});
  const admin = await user("proxy-admin", {role: "proxy_admin"});
  const viewer = await user("proxy-admin-viewer", {role: "proxy_admin_viewer"});
  const day = offset => new Date(Date.now() + offset * 86400000).toISOString().slice(0, 10);
  const query = new URLSearchParams({start_date: day(-1), end_date: day(1)});
  const logsQuery = new URLSearchParams({start_date: `${day(-1)} 00:00:00`, end_date: `${day(1)} 23:59:59`});
  const overviewPath = `/guardrails/usage/overview?${query}`;
  const monitorRow = (body, name) => body.rows.find(row => row.name === name);
  const before = await manage(overviewPath);

  async function inference(key, content, guardrail, expected) {
    const response = await request("/v1/chat/completions", key, {
      model: "mock-chat", guardrails: [guardrail], messages: [{role: "user", content}],
    });
    const callId = response.headers.get("x-litellm-call-id");
    await response.text();
    assert.equal(response.status, expected);
    assert.ok(callId, "missing call ID for the access fixture");
    return callId;
  }
  const fixtures = new Map();
  for (const principal of [owner, sameOrg, otherOrg]) {
    const {key} = await manage("/key/generate", {user_id: principal.userId, team_id: principal.team.team_id});
    fixtures.set(principal.label, {
      callId: await inference(key, principal === sameOrg ? "clean fixture" : person, "test-mask", 200),
      action: principal === sameOrg ? "clean" : "masked",
    });
    if (principal === otherOrg) {
      fixtures.set("other-org-block", {callId: await inference(key, person, "test-block", 422), action: "pii_blocked"});
    }
  }
  admin.visible = viewer.visible = [...fixtures.keys()];
  const {key: inferenceKey} = await manage("/key/generate", {key_type: "llm_api", models: ["mock-chat"]});
  await inference(inferenceKey, "inference-only control", "test-mask", 200);

  const listPath = `/spend/logs/ui?${logsQuery}`;
  const publicPath = `/spend/logs/v2?${logsQuery}`;
  const legacyPath = `/spend/logs?${query}&summarize=false`;
  let globalMask;
  let globalBlock;
  const deadline = Date.now() + 45000;
  do {
    for (const row of (await manage(listPath)).data) {
      const fixture = [...fixtures.values()].find(record => record.callId === row.metadata?.litellm_call_id);
      if (fixture) {
        assert.ok(row.metadata.guardrail_information.some(card => card.guardrail_action === fixture.action));
        fixture.id = row.request_id;
        fixture.cards = row.metadata.guardrail_information;
      }
    }
    const overview = await manage(overviewPath);
    globalMask = monitorRow(overview, "test-mask");
    globalBlock = monitorRow(overview, "test-block");
    if ([...fixtures.values()].every(row => row.id) &&
        globalMask.requestsEvaluated >= monitorRow(before, "test-mask").requestsEvaluated + 4 &&
        globalBlock.requestsEvaluated >= monitorRow(before, "test-block").requestsEvaluated + 1) break;
    assert.ok(Date.now() < deadline, "missing master-visible access fixtures or Monitor counts");
    await delay(500);
  } while (true);

  async function checkApi(principal, key) {
    const {label, visible, org} = principal;
    for (const path of [listPath, publicPath]) {
      const result = await request(path, key);
      if (["anonymous", "inference-only"].includes(label)) {
        assert.ok(denied(result), `${label}: ${path} returned ${result.status}`);
      } else {
        assert.ok(result.ok, `${label}: ${path} returned ${result.status}`);
        const rows = new Set((await result.json()).data.map(row => row.request_id));
        for (const [fixture, {id}] of fixtures) {
          assert.equal(rows.has(id), visible.includes(fixture), `${label}: ${path}, ${fixture}`);
        }
      }
    }
    for (const [fixture, {id}] of fixtures) {
      const detail = await request(`/spend/logs/ui/${encodeURIComponent(id)}?${logsQuery}`, key);
      if (visible.includes(fixture)) {
        assert.ok(detail.ok && await detail.json(), `${label}: no Logs detail for ${fixture}`);
      } else {
        assert.ok(denied(detail), `${label}: foreign Logs detail (${fixture}) returned ${detail.status}`);
      }
    }
    const legacy = await request(legacyPath, key);
    if (["anonymous", "inference-only"].includes(label)) {
      assert.ok(denied(legacy), `${label}: legacy Logs API returned ${legacy.status}`);
    } else {
      assert.ok(legacy.ok, `${label}: legacy Logs API returned ${legacy.status}`);
      const rows = new Set((await legacy.json()).map(row => row.request_id));
      for (const [fixture, {id}] of fixtures) {
        const owns = fixture === label || (principal === otherOrg && fixture === "other-org-block");
        assert.equal(rows.has(id), principal === admin || principal === viewer || owns,
          `${label}: legacy Logs API, ${fixture}`);
      }
    }
    const context = org ? `&organization_id=${encodeURIComponent(org)}` : "";
    const overview = await request(overviewPath + context, key);
    if (principal === admin || principal === viewer) {
      assert.equal(overview.status, 200);
      const data = await overview.json();
      assert.equal(monitorRow(data, "test-mask").requestsEvaluated, globalMask.requestsEvaluated);
      assert.equal(monitorRow(data, "test-block").requestsEvaluated, globalBlock.requestsEvaluated);
    } else if (principal === orgAdmin && overview.ok) {
      const data = await overview.json();
      const mask = monitorRow(data, "test-mask")?.requestsEvaluated;
      const block = monitorRow(data, "test-block")?.requestsEvaluated;
      if (mask === globalMask.requestsEvaluated && block === globalBlock.requestsEvaluated) {
        console.log(`FINDING org-admin Monitor overview exposes global counts: test-mask=${mask} test-block=${block}`);
      } else {
        assert.equal(mask, 2, "org-admin overview is neither global nor isolated to organization A");
        assert.equal(block ?? 0, 0, "org-admin overview included a foreign block");
      }
    } else {
      assert.ok(denied(overview), `${label}: Monitor overview returned ${overview.status}`);
    }
    const detail = await request(`/guardrails/usage/detail/${encodeURIComponent(globalMask.id)}?${query}${context}`, key);
    if (principal === admin || principal === viewer) {
      assert.equal(detail.status, 200);
      assert.equal((await detail.json()).requestsEvaluated, globalMask.requestsEvaluated);
    } else {
      assert.ok(denied(detail), `${label}: Monitor detail returned ${detail.status}`);
    }
    if (principal === viewer) {
      const change = await request("/team/update", key, {team_id: teams[0].team_id, team_alias: "viewer-mutation"});
      assert.ok(denied(change), `read-only admin could change a team: ${change.status}`);
    }
    console.log(`PASS ${label}: Logs list/API/detail, Monitor ${overview.status}/${detail.status}`);
  }

  const browser = await chromium.launch(process.env.CHROME_CHANNEL ? {channel: process.env.CHROME_CHANNEL} : {});
  try {
    for (const principal of [owner, teammate, sameOrg, otherOrg, orgAdmin, admin, viewer]) {
      const page = await browser.newPage();
      try {
        const key = await login(page, base, principal.email, password);
        await checkApi(principal, key);
        for (const label of [principal.visible[0], [...fixtures.keys()].find(label => !principal.visible.includes(label))]) {
          if (!label) continue;
          const fixture = fixtures.get(label);
          await page.goto(`${base}/ui/logs/?log_id=${encodeURIComponent(fixture.id)}`);
          if (principal.visible.includes(label)) {
            const cards = await exportCards(page);
            assert.deepEqual(cards, fixture.cards, `${principal.label}: wrong export for ${label}`);
          } else {
            try {
              await exportButton(page).waitFor({state: "visible", timeout: 1500});
              assert.fail(`${principal.label}: UI exports a foreign card`);
            } catch (error) {
              if (!(error instanceof errors.TimeoutError)) throw error;
            }
          }
        }
        console.log(`PASS ${principal.label}: UI export`);
      } finally {
        await page.context().close();
      }
    }
    const anonymous = await browser.newPage();
    await anonymous.goto(`${base}/ui/logs/?log_id=${encodeURIComponent(fixtures.get("owner").id)}`);
    await anonymous.getByPlaceholder("Enter your username").waitFor();
    assert.ok(!await exportButton(anonymous).isVisible(), "anonymous dashboard export");
  } finally {
    await browser.close();
  }
  await checkApi({label: "inference-only", visible: []}, inferenceKey);
  await checkApi({label: "anonymous", visible: []});
}

check(process.argv[2], process.argv.slice(3)).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
