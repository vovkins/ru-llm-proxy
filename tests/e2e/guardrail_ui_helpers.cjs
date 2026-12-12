const assert = require("node:assert/strict");
const { readFile } = require("node:fs/promises");

function sessionKey(token) {
  return JSON.parse(Buffer.from(token.split(".")[1], "base64url")).key;
}

async function login(page, base, username, password) {
  await page.goto(`${base}/ui/logs/`);
  await page.getByPlaceholder("Enter your username").fill(username);
  await page.getByPlaceholder("Enter your password").fill(password);
  const [response] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === "/v2/login"),
    page.getByRole("button", {name: "Login", exact: true}).click(),
  ]);
  assert.equal(response.status(), 200, `UI login failed: ${username}`);
  await page.waitForURL("**/ui/logs/**");
  const cookies = await page.context().cookies(`${base}/ui/logs/`);
  const token = cookies.find(cookie => cookie.name === "token");
  assert.ok(token, `missing UI session: ${username}`);
  return sessionKey(token.value);
}

function exportButton(page) {
  return page.getByRole("button", {name: "Export Compliance Log", exact: true});
}

async function exportCards(page) {
  const [download] = await Promise.all([page.waitForEvent("download"), exportButton(page).click()]);
  const cards = JSON.parse(await readFile(await download.path(), "utf8"));
  assert.ok(Array.isArray(cards) && cards.length > 0, "missing cards in the native JSON export");
  return cards;
}

module.exports = {sessionKey, login, exportButton, exportCards};
