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
        return { ok: true, revision: "revision", devices: api.devices || [
          { did: "one", name: "未绑定温度计", online: false, suggested_category: "温湿度计类别" },
          { did: "two", name: "已绑定插座", online: true, model: "lumi.acpartner.mcn04",
            cloud_energy_supported: true,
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

test("bulk alias suggestions obey the visible rows and skip duplicate cloud names", async (t) => {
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
  find("#suggest-mappings").click();
  assert.equal(find('[data-device-alias="two"]').value, "旧主别名");

  filter.value = "unknown";
  filter.dispatchEvent(new window.Event("change"));
  assert.equal(find("#device-list [data-did]").dataset.did, "three");
});

const classificationDevices = [
  {
    did: "living", name: "客厅米家空调", online: true, suggested_category: "空调类别",
    mappings: [{ alias: "客厅空调", category: "无类别" }, { alias: "客厅冷气", category: "无类别" }],
  },
  {
    did: "bedroom", name: "卧室米家空调", online: false, suggested_category: "空调类别",
    mappings: [{ alias: "卧室空调", category: "开关类别" }, { alias: "卧室冷气", category: "无类别" }],
  },
  {
    did: "unknown", name: "未知设备",
    mappings: [{ alias: "未知设备", category: "无类别" }],
  },
  {
    did: "missing", name: "失联设备", missing_from_cloud: true, suggested_category: "插座类别",
    mappings: [{ alias: "失联设备", category: "无类别" }],
  },
  { did: "unmapped", name: "未绑定空调", suggested_category: "空调类别" },
];

for (const mode of ["all", "remaining"]) {
  test("category recognition previews all aliases and saves only after confirmation: " + mode, async (t) => {
    const submissions = [];
    const { find, window } = await openPage(t, {
      devices: classificationDevices,
      post: async (endpoint, payload) => {
        assert.equal(endpoint, "devices/mappings");
        submissions.push(payload);
        return payload.confirm
          ? { ok: true, revision: "updated", tool_revision: "tool-revision" }
          : { ok: true, revision: "preview" };
      },
    });
    const filter = find("#device-filter");
    filter.value = "online";
    filter.dispatchEvent(new window.Event("change"));
    assert.equal(find('[data-did="bedroom"]'), null);
    const living = find('[data-device-category="living"]');
    living.value = "开关类别";
    living.dispatchEvent(new window.Event("change", { bubbles: true }));
    const manualCategory = mode === "all" ? "空调类别" : "开关类别";
    const button = () => find(`#recognize-${mode}-categories`);
    button().click();
    await tick();

    assert.equal(submissions.length, 1);
    assert.equal(submissions[0].revision, "revision");
    assert.equal(submissions[0].confirm, undefined);
    assert.deepEqual(Object.fromEntries(submissions[0].mappings.map(({ alias, category }) => [alias, category])), {
      客厅空调: manualCategory, 客厅冷气: "空调类别",
      卧室空调: manualCategory, 卧室冷气: "空调类别",
      未知设备: "无类别", 失联设备: "无类别",
    });
    assert.match(find("#dialog-summary").textContent, new RegExp(`补充 2 项，覆盖 ${mode === "all" ? 2 : 0} 项，无法识别 2 项`));
    find("#dialog-cancel").click();
    await tick();
    assert.equal(submissions.length, 1);
    assert.equal(find('[data-device-category="living"]').value, "开关类别");
    assert.equal(find('[data-did="living"] [data-legacy-category]').value, "无类别");

    button().click();
    await tick();
    find("#dialog-confirm").click();
    await tick();
    assert.equal(submissions.length, 3);
    assert.equal(submissions[2].confirm, true);
    assert.equal(submissions[2].revision, "preview");
    assert.deepEqual(submissions[2].mappings, submissions[1].mappings);
    assert.equal(find('[data-device-category="living"]').value, manualCategory);
    assert.equal(find('[data-did="living"] [data-legacy-category]').value, "空调类别");
    assert.equal(find("#mapping-save-dock").hidden, true);
    filter.value = "all";
    filter.dispatchEvent(new window.Event("change"));
    assert.equal(find('[data-device-category="bedroom"]').value, manualCategory);
    assert.equal(find('[data-did="bedroom"] [data-legacy-category]').value, "空调类别");
  });
}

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
  assert.equal(source.querySelector('option[value="cloud"]').disabled, false);
  source.value = "cloud";
  source.dispatchEvent(new window.Event("change"));
  finish({ source: "observed", points: [{ timestamp: 1796930000, values: { electric_power: "3 W" } }] });
  await tick();
  assert.equal(find("#device-history-results").textContent, "");
});

test("secondary aliases participate in search, mapped filters and bulk suggestions", async (t) => {
  const { find, window } = await openPage(t);
  const input = find('[data-device-alias="two"]');
  input.value = "";
  input.dispatchEvent(new window.Event("input", { bubbles: true }));
  const search = find("#device-search");
  search.value = "旧次别名";
  search.dispatchEvent(new window.Event("input"));
  const filter = find("#device-filter");
  filter.value = "mapped";
  filter.dispatchEvent(new window.Event("change"));
  assert.equal(find("[data-did]").dataset.did, "two");
  find("#suggest-mappings").click();
  assert.equal(find('[data-device-alias="two"]').value, "");
  assert.equal(find('[data-view-device-status="two"]').disabled, false);
  filter.value = "unmapped";
  filter.dispatchEvent(new window.Event("change"));
  assert.equal(find("#device-list [data-did]"), null);
});

test("device search batches re-renders and bulk alias suggestions use the latest query", async (t) => {
  const { find, window } = await openPage(t);
  const search = find("#device-search");
  const list = find("#device-list");
  let renders = 0;
  const observer = new window.MutationObserver((mutations) => { renders += mutations.length; });
  observer.observe(list, { childList: true });
  const type = (value) => {
    search.value = value;
    search.dispatchEvent(new window.Event("input"));
  };
  type("未");
  type("未绑");
  type("未绑定温度计");
  assert.equal(list.children.length, 4);
  await new Promise((resolve) => setTimeout(resolve, 200));
  assert.equal(renders, 1);
  assert.equal(list.children.length, 1);

  type("不存在的设备");
  find("#suggest-mappings").click();
  assert.equal(list.children.length, 0);
  type("未绑定温度计");
  find("#suggest-mappings").click();
  assert.equal(find('[data-device-alias="one"]').value, "未绑定温度计");
  observer.disconnect();
});

const speaker = {
  did: "speaker", name: "测试音箱", speaker_broadcast_supported: true,
  mappings: [{ alias: "原别名", category: "音箱类别" }],
};

for (const previous of ["revision", "external-revision"]) {
  test("apply speaker save revision only to a matching device mapping: " + previous, async (t) => {
    let preview;
    const { find, window } = await openPage(t, {
      devices: [speaker],
      get: async (endpoint) => endpoint === "devices/speaker/settings"
        ? { ok: true, supported: true, account_ready: true, authorized: false, revision: "speaker-old" }
        : { ok: true, text: "音量 50" },
      post: async (endpoint, payload) => {
        if (endpoint === "devices/speaker/settings") {
          return {
            ok: true, supported: true, account_ready: true, authorized: true, revision: "speaker-new",
            previous_mapping_revision: previous, mapping_revision: "new-mapping",
          };
        }
        assert.equal(endpoint, "devices/mappings");
        preview = payload;
        return { ok: true, revision: payload.revision };
      },
    });
    const alias = find('[data-device-alias="speaker"]');
    alias.value = "未保存的新别名";
    alias.dispatchEvent(new window.Event("input", { bubbles: true }));
    find('[data-view-device-status="speaker"]').click();
    await tick();
    assert.equal(find("#speaker-panel").hidden, false);
    find("#speaker-settings-load").click();
    await tick();
    find("#speaker-authorize").click();
    find("#dialog-confirm").click();
    await tick();
    assert.equal(find("#speaker-authorize").textContent, "撤销播报授权");
    find(".device-drawer [data-close-device-detail]").click();
    find("#save-device-mappings").click();
    await tick();
    assert.equal(preview.revision, previous === "revision" ? "new-mapping" : "revision");
    assert.equal(preview.mappings[0].alias, "未保存的新别名");
    find("#dialog-cancel").click();
  });
}

test("speaker validation and cloud errors appear near the send button", async (t) => {
  let sends = 0;
  const { find } = await openPage(t, {
    devices: [speaker],
    get: async (endpoint) => endpoint === "devices/speaker/settings"
      ? { ok: true, supported: true, account_ready: true, authorized: true, revision: "speaker" }
      : { ok: true, text: "音量 50" },
    post: async (endpoint) => {
      assert.equal(endpoint, "devices/speaker/broadcast");
      sends += 1;
      return { ok: false, error: "同一音箱至少间隔 10 秒。" };
    },
  });
  find('[data-view-device-status="speaker"]').click();
  await tick();
  find("#speaker-settings-load").click();
  await tick();
  find("#speaker-text").value = "第一行\n第二行";
  find("#speaker-send").click();
  await tick();
  assert.match(find("#speaker-result").textContent, /单行纯文本/);
  assert.equal(sends, 0);
  find("#speaker-text").value = "It's 8pm";
  find("#speaker-send").click();
  find("#dialog-confirm").click();
  await tick();
  assert.match(find("#speaker-result").textContent, /10 秒/);
  assert.equal(find("#device-extra-message").textContent, "");
  assert.equal(sends, 1);
});

test("activity checks are explicit and untrusted labels remain text", async (t) => {
  let checks = 0;
  const { find, window } = await openPage(t, {
    get: async () => ({ ok: true }),
    post: async (endpoint) => {
      assert.equal(endpoint, "activity/check");
      checks += 1;
      return { ok: true, enabled: true, total: 2, checked_at: "2026-12-15 08:00:00",
        devices: [{ device: "<img onerror=alert(1)>", online: false, issues: ["离线"] },
          { device: "温度计", online: true, issues: ["低电量 17%"] }],
        changes: [{ device: "温度计", detail: "新增 1 项", time: "昨天" }],
        records: [
          { device: "客厅灯", operation: "开关", status: "cloud_confirmed", readback: "different", duration_ms: 260 },
          { device: "插座", operation: "开关", status: "cloud_confirmed", readback: "matched", duration_ms: 200 },
        ] };
    },
  });
  find('[data-view="activity"]').click();
  await tick();
  assert.equal(checks, 0);
  find("#scan-home").click();
  await tick();
  assert.equal(checks, 1);
  assert.equal(find("#activity-devices img"), null);
  assert.match(find("#activity-devices").textContent, /低电量 17%/);
  assert.match(find("#activity-changes").textContent, /新增/);
  assert.match(find("#activity-summary").textContent, /2 台异常/);
  const filter = find("#activity-filter");
  filter.value = "attention";
  filter.dispatchEvent(new window.Event("change"));
  assert.match(find("#activity-records").textContent, /回读不一致.*260 ms/);
  assert.doesNotMatch(find("#activity-records").textContent, /插座/);
});
