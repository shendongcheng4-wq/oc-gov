const { chromium } = require("playwright-core");
const fs = require("fs");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const DESTRUCTIVE = /删除|清空|退出|注销|重置|发送|群发|作废|移除|解绑/;
(async () => {
  const b = await chromium.launch({ channel: "msedge", headless: true });
  const page = await (await b.newContext({ viewport: { width: 1600, height: 950 }, acceptDownloads: true })).newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror:" + e.message.slice(0, 140)));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console:" + m.text().slice(0, 140)); });
  page.on("requestfailed", (r) => { if (r.url().includes("/api/")) errors.push("reqfail:/" + r.url().split("/api/")[1]); });
  await page.goto("http://127.0.0.1:8091", { waitUntil: "domcontentloaded" });
  await page.evaluate(async () => { const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ person: "mayor", password: "e2e-test-pass" }) }); const j = await r.json(); localStorage.setItem("ocgov.sid", j.session.sid); localStorage.setItem("ocgov.person", "mayor"); });
  await page.reload({ waitUntil: "networkidle" }); await sleep(2500);

  const out = [];
  for (const label of ["会议助手", "AI日程", "材料助手", "知识库", "消息提醒"]) {
    const hit = await page.evaluate((lb) => {
      // 有未读时，图标后面会跟一个数字徽标（「消息提醒3」），全等比较就再也匹配不上。
      // 按前缀匹配，且只认最里面那个 span（外层 span 的 innerText 会把徽标也算进来）。
      const norm = (s) => (s || "").replace(/\s+/g, "");
      const span = [...document.querySelectorAll(".topbar span")]
        .filter((s) => norm(s.innerText).startsWith(norm(lb)))
        .sort((a, b) => norm(a.innerText).length - norm(b.innerText).length)[0];
      if (!span) return null;
      // 三枚图标（会议助手/AI日程/材料助手）没有 title，靠的是 span 上的 data-tool；
      // 只找 [title]/button 会落空，回落到 .tools 这层容器 —— 点容器什么都不会发生。
      // 所以 [data-tool] 必须进选择器：先把真正的动作面选中，再谈兜底。
      const target = span.closest("[data-tool], [title], button, .hd-btn, .icon-btn") || span.parentElement;
      target.click();
      return (target.className || "") + "|" + (target.title || "") + "|" + (target.dataset && target.dataset.tool || "");
    }, label);
    await sleep(1300);
    const opened = await page.evaluate(() => [...document.querySelectorAll(".modal.on")].map(m => m.id));
    const ok = opened.length > 0;
    out.push({ label, hit, opened, ok });
    console.log(`${ok ? "PASS" : "FAIL"}  ${label} → ${opened.join(",") || "无弹窗"}  (${hit})`);
    if (ok) {
      await page.screenshot({ path: `shots/panel-${opened[0]}.png` }).catch(() => {});
      // 面板内按钮抽样
      const clicked = [];
      for (let i = 0; i < 10; i++) {
        const t = await page.evaluate(() => {
          const m = document.querySelector(".modal.on");
          if (!m) return null;
          const list = [...m.querySelectorAll("button, .nt-tab, .kl-tabs > *, .set-tab")].filter(e => {
            const r = e.getBoundingClientRect();
            return r.width > 5 && r.height > 5 && !e.classList.contains("modal-x") && !e.dataset.hit;
          });
          const el = list[0];
          if (!el) return null;
          el.dataset.hit = "1";
          const txt = (el.innerText || el.title || "").replace(/\s+/g, " ").trim().slice(0, 16);
          el.click();
          return txt;
        });
        if (!t) break;
        await sleep(700);
        clicked.push(t);
        if (!(await page.$(".modal.on"))) break;
      }
      console.log("   点了：", clicked.filter(x => !DESTRUCTIVE.test(x)).join(" / "));
      out[out.length - 1].clicked = clicked;
      await page.screenshot({ path: `shots/panel-${opened[0]}-after.png` }).catch(() => {});
    }
    for (let i = 0; i < 3; i++) {
      const m = await page.$(".modal.on"); if (!m) break;
      const x = await m.$(".modal-x");
      try { if (x) await x.click({ timeout: 600 }); else await page.keyboard.press("Escape"); } catch { await page.keyboard.press("Escape"); }
      await sleep(250);
    }
    if (opened[0] === "ntModal") { await page.mouse.click(10, 500); await sleep(300); }
  }
  fs.writeFileSync("mod4.json", JSON.stringify({ out, errors: [...new Set(errors)] }, null, 1));
  console.log("报错：", [...new Set(errors)].slice(0, 8));
  await b.close();
})();
