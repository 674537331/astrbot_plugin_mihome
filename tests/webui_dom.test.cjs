const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const { JSDOM, VirtualConsole } = require("jsdom");

const assets = join(__dirname, "../pages/mihome");
const tick = () => new Promise((resolve) => setImmediate(resolve));

async function openPage(t, api = {}) {
  const failures = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (error) => failures.push(error));
  const dom = new JSDOM(readFileSync(join(assets, "index.html"), "utf8"), {
    runScripts: "outside-only", virtualConsole,
  });
  t.after(() => {
    dom.window.close();
    assert.deepEqual(failures, []);
  });
  const { window } = dom;
  const find = (selector) => window.document.querySelector(selector);
  window.scrollTo = () => {};
  window.AstrBotPluginPage = {
    ready: async () => ({}),
    apiGet: async (endpoint, params) => {
      if (endpoint === "devices") {
        return { ok: true, revision: "revision", devices: [
          { did: "one", name: "未绑定温度计", online: false, suggested_category: "温湿度计类别" },
          { did: "two", name: "已绑定插座", online: true, model: "lumi.acpartner.mcn04",
            suggested_category: "插座类别", mappings: [
              { alias: "旧主别名", category: "无类别" }, { alias: "旧次别名", category: "插座类别" },
            ] },
          { did: "three", name: "同名设备", online: null, suggested_category: "插座类别" },
          { did: "four", name: "同名设备", online: false, suggested_category: "插座类别" },
        ] };
      }
      return api.get ? api.get(endpoint, params) : { ok: true, text: "功率：3 W" };
    },
    apiPost: api.post || (async () => ({ ok: true, revision: "revision" })),
  };
  window.eval(readFileSync(join(assets, "app.js"), "utf8"));
  await tick();
  find('[data-view="devices"]').click();
  await tick();
  return { find, window };
}

test("bulk alias and category suggestions obey the visible rows and skip duplicate cloud names", async (t) => {
  const { find, window } = await openPage(t);
  const filter = find("#device-filter");
  filter.value = "offline";
  filter.dispatchEvent(new window.Event("change"));
  find("#suggest-mappings").click();
  assert.equal(find('[data-device-alias="one"]').value, "未绑定温度计");
  assert.equal(find('[data-device-category="one"]').value, "温湿度计类别");
  assert.equal(find('[data-device-alias="four"]').value, "");

  filter.value = "online";
  filter.dispatchEvent(new window.Event("change"));
  find("#suggest-categories").click();
  assert.equal(find('[data-device-category="two"]').value, "插座类别");
  assert.equal(find('[data-device-alias="two"]').value, "旧主别名");

  filter.value = "unknown";
  filter.dispatchEvent(new window.Event("change"));
  assert.equal(find("#device-list [data-did]").dataset.did, "three");
  filter.value = "unmapped";
  filter.dispatchEvent(new window.Event("change"));
  find("#suggest-categories").click();
});

test("secondary alias editing and removal reach the existing mapping preview", async (t) => {
  const previews = [];
  const { find, window } = await openPage(t, {
    post: async (endpoint, payload) => {
      assert.equal(endpoint, "devices/mappings");
      previews.push(payload.mappings);
      return { ok: true, revision: "preview" };
    },
  });
  const input = find("[data-legacy-alias]");
  input.value = "新次别名";
  input.dispatchEvent(new window.Event("input", { bubbles: true }));
  find("#save-device-mappings").click();
  await tick();
  assert.ok(previews[0].some(({ alias }) => alias === "新次别名"));
  find("#dialog-cancel").click();
  await tick();
  find("[data-remove-legacy-alias]").click();
  find("#save-device-mappings").click();
  await tick();
  assert.deepEqual(Array.from(previews[1], ({ alias }) => alias), ["旧主别名"]);
  find("#dialog-cancel").click();
});

test("a pending history request cannot replace a newly selected source", async (t) => {
  let finish;
  const { find, window } = await openPage(t, {
    get: async (endpoint) => {
      if (endpoint === "devices/statistics") {
        return await new Promise((resolve) => { finish = resolve; });
      }
      return { ok: true, text: "功率：3 W" };
    },
  });
  find('[data-view-device-status="two"]').click();
  await tick();
  find("#device-history-load").click();
  const source = find("#device-history-source");
  source.value = "cloud";
  source.dispatchEvent(new window.Event("change"));
  finish({ source: "observed", points: [{ timestamp: 1796930000, values: { electric_power: "3 W" } }] });
  await tick();
  assert.equal(find("#device-history-results").textContent, "");
});
