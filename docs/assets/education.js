"use strict";

const sources = {
  Hechinger: "The Hechinger Report",
  THE: "THE",
  UNESCO: "UNESCO · 全球教育监测报告",
  "World Bank": "世界银行 · 教育",
  RAND: "RAND · 研究报告",
};

function node(tag, style, text = "") {
  const el = document.createElement(tag);
  el.className = style;
  el.textContent = text;
  return el;
}

function renderNews({ date, items }) {
  const news = document.querySelector("#news");
  const summary = document.querySelector("#news-summary");
  summary.textContent = !date ? "等待首次邮件更新。" : items.length
    ? `近 7 天 · ${items.length} 条`
    : "近 7 天暂无更新";
  const days = new Map();
  for (const item of items) {
    if (!days.has(item.date)) days.set(item.date, []);
    days.get(item.date).push(item);
  }
  for (const [day, entries] of days) {
    const section = node("details", "news-day");
    section.open = day === items[0].date;
    const heading = node("summary", "", day);
    heading.append(node("small", "", `${entries.length} 条`));
    section.append(heading);
    for (const item of entries) section.append(newsItem(item));
    news.append(section);
  }
}

function newsItem(item) {
  const card = node("article", "news-item");
  const source = sources[item.source] || item.source;
  const section = item.section || (item.source === "THE" ? "Today’s essential reads" : "");
  const meta = node("div", "news-meta", section ? `${source} · ${section}` : source);
  const title = node("h3", "", item.title);
  if (/^https?:\/\//i.test(item.url)) {
    const link = node("a", "doi-link", item.search_link ? "检索原文 ↗" : "阅读原文 ↗");
    link.href = item.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    meta.append(link);
  }
  card.append(meta, title);
  return card;
}

fetch("data/education.json", { cache: "no-store" })
  .then(response => {
    if (!response.ok) throw new Error("Unavailable");
    return response.json();
  })
  .then(renderNews)
  .catch(() => {
    document.querySelector("#news-summary").textContent = "暂时无法读取订阅，请查看运行状态。";
  });
