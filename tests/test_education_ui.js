const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

class Element {
  children = [];
  append(...nodes) { this.children.push(...nodes); }
}
const home = fs.readFileSync(path.join(__dirname, "../docs/index.html"), "utf8");
assert.match(home, /class="daily-layout"[\s\S]*id="today-list"[\s\S]*id="other-list"[\s\S]*<aside [^>]*news-sidebar[\s\S]*id="news"/);
assert.match(home, /assets\/education\.js/);
assert.doesNotMatch(home, /education\.html/);
const news = new Element();
const summary = new Element();
const document = {
  createElement: () => new Element(),
  querySelector: selector => ({ "#news": news, "#news-summary": summary })[selector],
};
const data = {
  date: "2026-12-12",
  items: [
    { date: "2026-12-12", source: "THE", title: "One full sentence", search_link: true, url: "https://www.google.com/search?q=example" },
    { date: "2026-12-12", source: "RAND", title: "Research brief", url: "http://www.rand.org/pubs/example?utm_source=mail&uid=123%2F456#content" },
    { date: "2026-12-12", source: "Hechinger", section: "Proof Points", title: "AI for teachers", url: "https://hechingerreport.bluelena.io/example" },
    { date: "2026-12-11", source: "THE", section: "Opinion", title: "A new opinion" },
    { date: "2026-12-11", source: "UNESCO", title: "Education report", url: "javascript:alert(1)" },
  ],
};
const script = fs.readFileSync(path.join(__dirname, "../docs/assets/education.js"), "utf8");
const fetch = async () => ({ ok: true, json: async () => data });
vm.runInNewContext(script, { document, fetch }).then(() => {
  assert.match(summary.textContent, /5 条/);
  assert.equal(news.children.length, 2);
  assert.equal(news.children[0].open, true);
  assert.equal(news.children[1].open, false);
  assert.equal(news.children[0].children[0].textContent, data.date);
  const all = el => [el, ...el.children.flatMap(all)];
  const links = all(news).filter(el => el.href);
  assert.deepEqual(links.map(el => el.textContent), ["检索原文 ↗", "阅读原文 ↗", "阅读原文 ↗"]);
  assert.ok(all(news).some(el => el.textContent === "The Hechinger Report · Proof Points"));
  assert.ok(all(news).some(el => el.textContent === "THE · Opinion"));
  assert.ok(all(news).some(el => el.textContent === "THE · Today’s essential reads"));
  assert.equal(links[2].href, data.items[2].url);
  assert.equal(links[1].href, data.items[1].url);
  assert.ok(links.every(el => el.rel === "noopener noreferrer"));
  console.log("Education UI checks passed");
});
