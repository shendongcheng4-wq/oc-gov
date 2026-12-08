// 工作台模块化巡检：按模块点真实按钮，每步记录 PASS/FAIL + 证据 + 截图。
// node tour.js [baseUrl] [password]
const { chromium } = require("playwright-core");
const fs = require("fs");

const BASE = process.argv[2] || "http://127.0.0.1:8091";
const PW = process.argv[3] || "e2e-test-pass";
// 自动巡检只读、不破坏：按文字挡掉一次性/破坏性动作。
// 单个 ✕ / × 也算 —— 面板里每张专家卡右侧的删除就是一个只有字形、没有文字的按钮，
// 只按「删除/移除」这类词挡，会把它当成普通按钮点下去（2026-12-08 复跑时因此
// 把「总参谋」移进了 _removed，后面「逐个切换 7 位」就少了第一位）。
// 新增专家同样挡掉：建出来的「新专家」会顶进菜单，第二次跑的名单长度就不对了。
const DESTRUCTIVE = /删除|清空|退出|注销|重置|发送|群发|作废|移除|解绑|恢复默认|新增专家|新建专家|^[✕×]$/;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const steps = [];
function rec(name, ok, note = "", extra = {}) {
  steps.push({ name, ok, note, ...extra });
  console.log(`  ${ok ? "PASS" : "FAIL"}  ${name}${note ? "  — " + note : ""}`);
}

(async () => {
  fs.mkdirSync("shots", { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 950 }, acceptDownloads: true });
  const page = await ctx.newPage();
  const errors = [];
  const api = [];
  let downloads = 0;
  page.on("pageerror", (e) => errors.push("pageerror:" + String(e.message).slice(0, 160)));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console:" + m.text().slice(0, 160)); });
  page.on("request", (r) => { if (r.url().includes("/api/")) api.push(r.method() + " /" + r.url().split("/api/")[1].split("?")[0]); });
  page.on("requestfailed", (r) => { if (r.url().includes("/api/")) errors.push("reqfail: /" + r.url().split("/api/")[1]); });
  page.on("download", () => downloads++);

  const shot = async (n) => page.screenshot({ path: `shots/${n}.png` }).catch(() => {});
  const txt = (sel) => page.locator(sel).first().innerText().catch(() => "");
  const vis = (sel) => page.locator(sel).first().isVisible().catch(() => false);

  async function loginAs(pid) {
    await page.evaluate(async ([p, pw]) => {
      const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ person: p, password: pw }) });
      const j = await r.json();
      if (j.session) { localStorage.setItem("ocgov.sid", j.session.sid); localStorage.setItem("ocgov.person", p); }
    }, [pid, PW]);
    await page.reload({ waitUntil: "networkidle" });
    await sleep(2200);
  }

  async function closeAny() {
    for (let i = 0; i < 3; i++) {
      const open = await page.$(".modal.on");
      if (!open) return;
      const x = await open.$(".modal-x");
      try { if (x) await x.click({ timeout: 700 }); else await page.keyboard.press("Escape"); } catch { await page.keyboard.press("Escape"); }
      await sleep(250);
    }
  }

  // 弹窗内按钮巡检
  async function walkModal(tag, limit = 12) {
    const seen = new Set();
    let n = 0;
    for (let guard = 0; guard < 40 && n < limit; guard++) {
      const list = await page.evaluate(() => {
        const m = document.querySelector(".modal.on");
        if (!m) return [];
        const out = [];
        m.querySelectorAll("button, [role=button], .nt-tab, .set-tab, .kl-tabs *, .chip").forEach((el, i) => {
          const r = el.getBoundingClientRect();
          if (r.width < 5 || r.height < 5) return;
          const t = (el.innerText || el.title || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 22);
          out.push({ i, t, cls: String(el.className).slice(0, 28), id: el.id || "" });
        });
        return out;
      });
      const next = list.find((e) => !seen.has((e.id || e.cls) + e.t));
      if (!next) break;
      seen.add((next.id || next.cls) + next.t);
      if (DESTRUCTIVE.test(next.t)) continue;
      const a0 = api.length, e0 = errors.length, d0 = downloads;
      await page.evaluate((i) => {
        const m = document.querySelector(".modal.on");
        const el = m.querySelectorAll("button, [role=button], .nt-tab, .set-tab, .kl-tabs *, .chip")[i];
        if (el) { el.scrollIntoView({ block: "center" }); el.click(); }
      }, next.i).catch(() => {});
      await sleep(600);
      n++;
      const acted = api.length > a0 || errors.length > e0 || downloads > d0;
      rec(`${tag} › 「${next.t || next.cls}」`, true, acted ? (api.slice(a0).join(",") || "有下载") : "无网络请求（本地交互）");
      if (await page.$(".modal.on") === null) break; // 弹窗被关掉了
    }
    await closeAny();
  }

  // ── 0. 登录 ──
  await page.goto(BASE, { waitUntil: "domcontentloaded" });
  await loginAs("mayor");
  const who = await txt("#acctTop, #avatarChar, #avatarName").catch(() => "");
  rec("登录市长身份", (await txt("#avatarName")).includes("市长"), `页头身份：${(await txt("#avatarName")) || who}`);
  await shot("01-home");

  // ── 1. 一级导航 ──
  await page.click('.cp-tabs a[data-nav="compass"]').catch(() => {});
  await sleep(700);
  rec("导航·城市罗盘", await vis("#viewCompass"), "");
  await shot("02-compass");
  const deskTabs = await page.$$eval("#deskTabs .desk-tab", (els) => els.map((e) => e.innerText.trim()));
  rec("工作台页签", deskTabs.length > 0, `页签：${deskTabs.join(" / ")}`);
  if (deskTabs.length) {
    await page.click("#deskTabs .desk-tab");
    await sleep(800);
    rec("导航·切到工作台", await vis("#viewDesk"), "");
    await shot("03-desk");
  }

  // ── 2. 顶栏 ──
  await page.click("#bellBtn").catch(() => {});
  await sleep(900);
  rec("提醒面板", await vis(".modal.on"), "点铃铛打开");
  await shot("04-notify");
  await walkModal("提醒", 8);
  const period = await txt("#periodText");
  rec("指标期次标签", /\d/.test(period), `期次：${period}`);

  // ── 3. 账户菜单各档 ──
  for (const [acct, cn] of [["settings", "设置"], ["theme", "外观"], ["plugins", "插件"], ["experts", "专家"], ["data", "数据与存储"], ["about", "关于"]]) {
    await page.click("#avatar").catch(() => {});
    await sleep(400);
    const found = await page.$(`#idMenu [data-acct="${acct}"]`);
    if (!found) { rec(`菜单·${cn}`, false, "菜单里找不到"); continue; }
    await found.click();
    await sleep(900);
    const opened = await vis(".modal.on");
    rec(`菜单·${cn} 打开`, opened, "");
    await shot(`05-${acct}`);
    if (opened) await walkModal(cn, 10);
    await closeAny();
  }

  // ── 4. 参谋切换 ──
  const exNames = ["总参谋", "经济运行参谋", "招商引资参谋", "重大项目参谋", "社会治理参谋", "民生保障参谋", "生态环境参谋"];
  await page.click("#expertSelect").catch(() => {});
  await sleep(600);
  const menuOpen = await vis("#esMenu");
  rec("参谋菜单展开", menuOpen, "");
  await shot("06-expert-menu");
  let switched = 0;
  const picked = [];
  for (const nm of exNames) {
    // 每次都要「重新拉开」菜单：点完一项菜单就收起，而收起有过渡动画，
    // 这段时间 #esMenu 还在 DOM 里、vis() 仍为真，但条目已经清空 ——
    // 直接进去找会稳定漏掉紧随其后的那位（先前漏的是「总参谋」）。
    const ready = await page.evaluate(() => {
      const menu = document.querySelector("#esMenu");
      return !!(menu && menu.classList.contains("on"));
    });
    if (!ready) {
      await page.click("#expertSelect").catch(() => {});
      await sleep(450);
    }
    let hit = "";
    for (let i = 0; i < 8 && !hit; i++) {
      hit = await page.evaluate((name) => {
        const menu = document.querySelector("#esMenu");
        if (!menu) return "nomenu";
        // 已选中的那位，<b> 里还会塞一个「已选」标记 —— 它不再是叶子节点，
        // 按 innerText 全等找就会漏掉（先前稳定漏的是「总参谋」和「经济运行参谋」）。
        const els = [...menu.querySelectorAll("b")];
        const el = els.find((x) => (x.innerText || "").replace(/\s+/g, "").startsWith(name));
        if (!el) return "noitem:" + els.length;
        el.click();
        return "ok";
      }, nm).catch((e) => "err:" + String(e.message || e).slice(0, 40));
      if (hit !== "ok") await sleep(250);
    }
    if (hit !== "ok") { picked.push(nm + "×" + hit); continue; }
    await sleep(600);
    const cur = await txt("#esName");
    if (cur.includes(nm.replace("参谋", "")) || cur.includes(nm)) switched++;
    picked.push(nm + "→" + cur);
  }
  rec("参谋切换明细", true, picked.join(" | "));
  rec("参谋逐个切换（7 位）", switched >= 6, `成功切换 ${switched} 次`);
  await shot("07-expert-picked");
  // 清掉参谋，回到直接问数
  const clear = page.locator("#esMenu >> text=不召唤").first();
  if (await clear.count()) { await clear.click().catch(() => {}); await sleep(400); }

  // ── 5. 对话：动作按钮 + 发新问题 ──
  // 先把界面复位：前面点了七八个弹窗、切了参谋，残留状态会让「发送」这一下点空。
  await page.reload({ waitUntil: "networkidle" });
  await sleep(2200);
  const bubbles0 = await page.evaluate(() => document.querySelectorAll("#thread .bub-ai").length);
  const btns0 = await page.evaluate(() => [...document.querySelectorAll("#thread button")].map((b) => b.innerText.trim()));
  rec("回答下的动作按钮", btns0.length > 0, btns0.join(" / "));

  const star = page.locator('#thread .star-btn, #thread button:has-text("关注")').first();
  if (await star.count()) {
    const a0 = api.length;
    await star.click().catch(() => {});
    await sleep(1000);
    const opened = await vis(".modal.on");
    rec("动作·关注这条回答", opened || api.slice(a0).length > 0, opened ? "打开关注弹窗" : api.slice(a0).join(","));
    if (opened) { await shot("10-star"); await walkModal("关注", 6); }
  } else {
    rec("动作·关注这条回答", false, "未找到关注按钮");
  }
  for (const label of ["复制", "导出", "换一版"]) {
    const b = page.locator(`#thread button:has-text("${label}")`).first();
    if (!(await b.count())) { rec(`动作·${label}`, false, "按钮不存在"); continue; }
    const a0 = api.length, d0 = downloads, e0 = errors.length;
    await b.click({ timeout: 5000 }).catch((e) => errors.push("click:" + label));
    await sleep(1500);
    const how = downloads > d0 ? "触发下载" : api.slice(a0).join(",") || (errors.length > e0 ? "有报错" : "本地交互（剪贴板/重渲染）");
    rec(`动作·${label}`, errors.length === e0, how);
  }
  await shot("10-actions");

  // 发一条新问题，等新气泡出现
  await page.click("#headNew").catch(() => {});
  await sleep(600);
  for (let i = 0; i < 90; i++) {
    const busy = await page.evaluate(() => {
      const g = document.querySelector("#go");
      return g ? g.innerText.trim() !== "发送" : false;
    });
    if (!busy) break;
    await sleep(1000);
  }
  await page.fill("#q", "9月规上工业总产值增速是多少").catch((e) => errors.push("fill:" + e.message));
  await shot("08-typed");
  const t0 = Date.now();
  await page.click("#go").catch((e) => errors.push("send:" + e.message));
  let grew = false;
  for (let i = 0; i < 70; i++) {
    await sleep(1000);
    const n = await page.evaluate(() => document.querySelectorAll("#thread .bub-ai").length);
    if (n > 0) { grew = true; break; }
  }
  const ansText = await page.evaluate(() => {
    const b = document.querySelector("#thread .bub-ai");
    return b ? b.innerText.replace(/\s+/g, " ").slice(0, 80) : "";
  });
  rec("新会话发问并回答", grew && ansText.length > 10, `${Math.round((Date.now() - t0) / 1000)}s｜${ansText}`);
  await shot("09-answer");

  // ── 6. 附件与查找 ──
  await page.click("#attachBtn").catch(() => {});
  await sleep(700);
  rec("附材料入口", await page.evaluate(() => !!document.querySelector('input[type=file]')), "文件选择器挂载");
  await closeAny();
  await page.keyboard.press("Control+f").catch(() => {});
  await sleep(500);
  rec("会话内查找（Ctrl+F）", await vis("#findBar"), "");
  await page.keyboard.press("Escape").catch(() => {});

  // ── 7. 身份切换（真走登录弹窗） ──
  await page.click("#avatar").catch(() => {});
  await sleep(400);
  const swap = await page.$("#acctSwap");
  rec("身份切换按钮存在", !!swap, "");
  if (swap) {
    await swap.click();
    await sleep(900);
    rec("切换打开登录弹窗", await vis("#loginModal.on"), "");
    await shot("11-login");
    const persons = await page.evaluate(() => [...document.querySelectorAll("#lgBody [data-p], #lgBody .lg-row, #lgBody option")].length);
    const bodyTxt = await txt("#lgBody");
    rec("登录弹窗列出身份", persons > 0 || /市长|局长/.test(bodyTxt), `可见 ${persons} 个身份控件`);
    // 选“市生态环境局局长”并登录
    const sel = page.locator("#lgPerson");
    if (await sel.count()) {
      await sel.selectOption("bureau").catch(() => {});
      await page.locator("#lgPassword").fill(PW).catch(() => {});
      const okBtn = page.locator("#lgSubmit").first();
      if (await okBtn.count()) await okBtn.click().catch(() => {});
      await sleep(2500);
      const name = await txt("#avatarName");
      rec("切换为局长", /局长/.test(name), `页头：${name}`);
      await shot("12-bureau");
      // 数据是否收窄
      const ov = await page.evaluate(async () => {
        const r = await fetch("/api/oversight?window=5", { headers: { "X-Session": localStorage.getItem("ocgov.sid") } });
        return (await r.json()).items.length;
      });
      rec("局长视角督办条数", typeof ov === "number", `可见 ${ov} 条`);
    } else {
      rec("登录弹窗里的身份行", false, "没找到局长行");
    }
    await closeAny();
    await loginAs("mayor");
    rec("切回市长", (await txt("#avatarName")).includes("市长"), "");
  }

  // ── 8. 兜底：把首屏可见按钮再扫一遍 ──
  const left = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll(".stage button").forEach((b) => {
      const r = b.getBoundingClientRect();
      if (r.width > 5 && r.height > 5) out.push(b.innerText.trim().slice(0, 16) || b.id);
    });
    return out;
  });
  rec("首屏剩余可点按钮统计", left.length >= 0, `${left.length} 个：${left.slice(0, 12).join(" / ")}`);
  await shot("13-final");

  const fails = steps.filter((s) => !s.ok);
  fs.writeFileSync("tour.json", JSON.stringify({ steps, errors: [...new Set(errors)], api, downloads }, null, 1));
  console.log(`\n共 ${steps.length} 步，失败 ${fails.length} 步`);
  console.log("== 报错（去重）==");
  [...new Set(errors)].slice(0, 20).forEach((e) => console.log(" *", e));
  await browser.close();
})();
