// 逐个点击页面上的 data-* 动作面，记录效果（弹窗/列表变化/接口调用/报错）
const { chromium } = require("playwright-core");
const fs = require("fs");
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
(async () => {
  const b = await chromium.launch({ channel: "msedge", headless: true });
  const page = await (await b.newContext({ viewport: { width: 1600, height: 950 }, acceptDownloads: true })).newPage();
  const errs = [], api = [];
  page.on("pageerror", e => errs.push("pageerror:" + e.message.slice(0, 120)));
  page.on("console", m => { if (m.type() === "error") errs.push("console:" + m.text().slice(0, 120)); });
  page.on("request", r => { if (r.url().includes("/api/")) api.push(r.method() + " /" + r.url().split("/api/")[1].split("?")[0]); });
  await page.goto("http://127.0.0.1:8091", { waitUntil: "domcontentloaded" });
  await page.evaluate(async () => { const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ person: "mayor", password: "e2e-test-pass" }) }); const j = await r.json(); localStorage.setItem("ocgov.sid", j.session.sid); localStorage.setItem("ocgov.person", "mayor"); });
  await page.reload({ waitUntil: "networkidle" }); await sleep(2500);

  const attrs = ["data-tool", "data-cardrule", "data-focus", "data-coordfilter", "data-item", "data-metric", "data-nav"];
  const res = [];
  for (const attr of attrs) {
    const vals = await page.evaluate((a) => [...new Set([...document.querySelectorAll("[" + a + "]")].map(e => e.getAttribute(a)))], attr);
    for (const v of vals) {
      if (!v) continue;
      const before = await page.evaluate(() => ({ m: [...document.querySelectorAll(".modal.on")].map(x => x.id).join(","), n: document.querySelectorAll("[class*=ov-list] > *, .follow > *, .kpis > *").length, len: document.body.innerText.length }));
      const a0 = api.length, e0 = errs.length;
      let clickErr = "";
      // 同一个 data-* 值可能同时落在一个 0×0 的模板节点上（例如关注卡的 ✕ 占位），
      // 直接按选择器点会命中那个不可见的，报「Element is not visible」——
      // 这不是页面坏了，是巡检点错了对象：先挑第一个真有尺寸的，挑不到就记为跳过。
      const idx = await page.evaluate(({ a, v }) => {
        const els = [...document.querySelectorAll("[" + a + "]")].filter(e => e.getAttribute(a) === v);
        for (let i = 0; i < els.length; i++) {
          const r = els[i].getBoundingClientRect();
          if (r.width > 5 && r.height > 5) return i;
        }
        return -1;
      }, { a: attr, v });
      if (idx < 0) {
        res.push({ attr, v, ok: true, skipped: true });
        console.log(`SKIP  ${attr}=${v.slice(0, 20)}  无可点尺寸（0×0 模板/隐藏节点）`);
        continue;
      }
      try {
        await page.locator(`[${attr}="${v.replace(/"/g, '\\"')}"]`).nth(idx).click({ force: true, timeout: 4000 });
      } catch (e) { clickErr = String(e.message).slice(0, 60); }
      await sleep(1200);
      const after = await page.evaluate(() => ({ m: [...document.querySelectorAll(".modal.on")].map(x => x.id).join(","), n: document.querySelectorAll("[class*=ov-list] > *, .follow > *, .kpis > *").length, len: document.body.innerText.length }));
      const r = {
        attr, v, clickErr,
        modal: after.m, opened: after.m && after.m !== before.m,
        api: api.slice(a0), errs: errs.slice(e0),
        changed: Math.abs(after.len - before.len) > 10 || after.n !== before.n,
      };
      r.ok = !clickErr && !r.errs.length && (r.opened || r.api.length > 0 || r.changed);
      res.push(r);
      console.log(`${r.ok ? "PASS" : "FAIL"}  ${attr}=${v.slice(0, 20)}  ${r.opened ? "弹窗 " + after.m : ""}${r.api.length ? " api " + r.api.join(",") : ""}${r.changed ? " 列表变化" : ""}${clickErr ? " err " + clickErr : ""}`);
      // 关掉弹层
      for (let i = 0; i < 3; i++) {
        const m = await page.$(".modal.on"); if (!m) break;
        const x = await m.$(".modal-x");
        try { if (x) await x.click({ timeout: 600 }); else await page.keyboard.press("Escape"); } catch { await page.keyboard.press("Escape"); }
        await sleep(200);
      }
    }
  }
  fs.writeFileSync("surface.json", JSON.stringify({ res, errs: [...new Set(errs)] }, null, 1));
  console.log(`\n共 ${res.length} 个动作面，异常 ${res.filter(r => !r.ok).length}`);
  console.log("报错:", [...new Set(errs)].slice(0, 10));
  await b.close();
})();
