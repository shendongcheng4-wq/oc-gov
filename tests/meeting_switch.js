// 使用页面原函数模拟慢响应与同编号再次选中，运行 node tests/meeting_switch.js。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const html = fs.readFileSync(path.join(__dirname, "../app/web/index.html"), "utf8");
const start = html.indexOf("async function selectMeeting(id)");
const end = html.indexOf("function renderMeetDetail(m)", start);
assert.ok(start >= 0 && end > start);

const requests = [];
const rendered = [];
const detail = {};
const env = {
  MT: { revision: 0 },
  $: () => detail,
  mtPlaceholder: text => text,
  refreshMeetList() {},
  authHeaders: () => ({}),
  renderMeetDetail: meeting => rendered.push(meeting.title),
  fetch: () => new Promise((resolve, reject) => requests.push({
    respond: (id, title) => resolve({ json: async () => ({ ok: true, meeting: { id, title } }) }),
    reject,
  })),
};
vm.runInNewContext(html.slice(start, end), env);

async function run() {
  const first = env.selectMeeting("A");
  const second = env.selectMeeting("B");
  requests[1].respond("B", "乙");
  await second;
  requests[0].respond("A", "甲");
  await first;
  assert.deepEqual(rendered, ["乙"]);
  const pending = ["A", "B", "A"].map(id => env.selectMeeting(id));
  requests[4].respond("A", "甲更新");
  requests[2].respond("A", "甲旧版");
  requests[3].reject(new Error("过期响应"));
  await Promise.all(pending);
  assert.deepEqual(rendered, ["乙", "甲更新"]);
  assert.doesNotMatch(detail.innerHTML, /读取失败/);
  console.log("会议切换乱序回归通过");
}

run().catch(error => { console.error(error); process.exitCode = 1; });
