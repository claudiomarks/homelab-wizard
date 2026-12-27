// Depois das escolhas: acompanhar a instalação, escolher indexers e usar o painel.
import { api, asyncButton, button, el, explain, has, note, serviceName, size, t } from "./lib.js";
import { rack } from "./rack.js";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const stepName = (id) => (has(`task.${id}`) ? t(`task.${id}`) : t("task.configure", { name: serviceName(id) }));

function header(...extra) {
  return el("header", { class: "top" }, el("span", { class: "brand" }, "Homelab Wizard"), ...extra);
}

// Containers sobem juntos na etapa "start"; cada um acende quando a configuração dele termina.
function rackStates(steps, services) {
  const by = Object.fromEntries(steps.map((s) => [s.id, s.status]));
  const states = {};
  const led = { done: "on", running: "busy", failed: "fail" };
  for (const id of Object.keys(services)) {
    states[id] = by[id] ? led[by[id]] || (by.start === "done" ? "busy" : "off") : by.start === "done" ? "on" : "off";
  }
  states.gluetun = led[by.vpn] || "off";
  return states;
}

export async function installing(root, system, { onDone, onChange }) {
  const list = el("ol", { class: "progress" });
  const aside = el("aside");
  const result = el("div", { class: "stack", "aria-live": "polite" });
  const log = el("pre", { class: "code", tabindex: "0" });
  const title = el("h1", { tabindex: "-1" }, t("install.title"));
  const intro = el("p", {}, t("install.intro"));
  root.replaceChildren(header(), el("div", { class: "layout" },
    el("main", {}, el("div", { class: "intro" }, title, intro), list, result,
      el("details", {}, el("summary", {}, t("install.log")), log)), aside));
  title.focus();

  let seen = 0;
  const lines = [];
  let last = "";
  const disk = await api("POST", "/api/storage", system.config.paths).then((s) => s.data).catch(() => null);
  const retry = (label) => asyncButton(label, t("review.starting"), async () => {
    await api("POST", "/api/install");
    installing(root, system, { onDone, onChange });
  }, (n) => result.append(n));

  for (;;) {
    if (!list.isConnected) return;
    let s;
    try {
      s = await api("GET", `/api/install?since=${seen}`);
    } catch {
      result.replaceChildren(note("", t("install.offline")));
      await sleep(2000);
      continue;
    }
    if (s.log.length) {
      const stick = log.scrollTop + log.clientHeight > log.scrollHeight - 30;
      seen = s.log.at(-1)[0];
      lines.push(...s.log.map((l) => l[1]));
      lines.splice(0, Math.max(0, lines.length - 1500));
      log.textContent = lines.join("\n");
      if (stick) log.scrollTop = log.scrollHeight;
    }
    const key = JSON.stringify(s.steps);
    if (key !== last) {
      last = key;
      list.replaceChildren(...s.steps.map((step) => el("li", { class: step.status },
        el("span", { class: "led", "aria-hidden": "true" }), el("span", {}, stepName(step.id)),
        el("span", { class: "hint" }, t(`status.${step.status}`)),
        step.note && el("span", { class: "extra" }, t(`note.${step.note}`)))));
      aside.replaceChildren(rack({ services: system.services, config: system.config, disk, states: rackStates(s.steps, system.services) }));
    }
    if (s.running) {
      result.replaceChildren();
      await sleep(1000);
      continue;
    }
    if (s.phase === "done") {
      if (s.steps.length) await sleep(800);
      return onDone();
    }
    if (s.phase === "reboot") {
      title.textContent = t("reboot.title");
      intro.textContent = t("reboot.intro");
      result.replaceChildren(el("div", { class: "actions" }, asyncButton(t("reboot.now"), t("reboot.waiting"), async () => {
        await api("POST", "/api/reboot").catch((e) => { if (e.code !== "offline") throw e; });
        await sleep(20000);
        for (;;) { // volta sozinho quando o servidor responder; vai pedir o código de novo
          await sleep(3000);
          if (await fetch("/api/session").then((r) => r.ok, () => false)) location.reload();
        }
      }, (n) => result.append(n))));
      return;
    }
    const resuming = s.phase === "resume";
    title.textContent = t(resuming ? "resume.title" : "failed.title");
    intro.textContent = t(resuming ? "resume.intro" : "failed.intro");
    result.replaceChildren(...[
      s.error && note("bad", t(`error.${s.error.error}`, {
        ...s.error.params, app: serviceName(s.error.params.app || ""), service: serviceName(s.error.params.service || ""),
      })),
      el("div", { class: "actions" }, retry(t(resuming ? "resume.button" : "failed.retry")), button(t("failed.change"), onChange, "quiet")),
    ].filter(Boolean));
    return;
  }
}

export async function indexers(root, { onDone }) {
  const main = el("main");
  root.replaceChildren(header(button(t("indexers.skip"), onDone, "quiet small")), el("div", { class: "layout" }, main));
  const title = el("h1", { tabindex: "-1" }, t("indexers.title"));
  const body = el("div", { class: "stack" }, el("p", { class: "hint" }, t("indexers.loading")));
  main.append(el("div", { class: "intro" }, title, el("p", {}, t("indexers.intro"))), body);
  title.focus();

  let items;
  try {
    ({ indexers: items } = await api("GET", "/api/indexers"));
  } catch (e) {
    body.replaceChildren(note("bad", explain(e)), el("div", { class: "actions" }, button(t("retry"), () => indexers(root, { onDone })), button(t("indexers.skip"), onDone, "quiet")));
    return;
  }
  const chosen = new Set();
  const outcome = {};
  const names = new Intl.DisplayNames([document.documentElement.lang], { type: "language" });
  const languageName = (code) => { try { return names.of(code); } catch { return code; } };
  const search = el("input", { type: "search", oninput: () => draw() });
  const language = el("select", { onchange: () => draw() }, el("option", { value: "" }, t("indexers.all_languages")),
    [...new Set(items.map((i) => i.language))].sort().map((l) => el("option", { value: l }, languageName(l))));
  const list = el("div", { class: "choices pick" });
  const message = el("div");
  const add = asyncButton(t("indexers.add"), t("indexers.adding"), async () => {
    message.replaceChildren();
    if (!chosen.size) return message.replaceChildren(note("", t("indexers.none_chosen")));
    if (chosen.size > 10) return message.replaceChildren(note("bad", t("indexers.limit")));
    // Um pedido por site: cada teste pode demorar e a lista mostra o resultado na hora.
    for (const id of [...chosen]) {
      const { results } = await api("POST", "/api/indexers", { ids: [id] });
      outcome[id] = results[id];
      if (results[id].ok) items.find((i) => i.id === id).added = true;
      chosen.delete(id);
      draw();
    }
    const bad = Object.values(outcome).filter((r) => !r.ok).length;
    message.replaceChildren(note(bad ? "" : "good", t(bad ? "indexers.some_failed" : "indexers.added_all", { count: bad })));
  }, (n) => message.replaceChildren(n));

  function draw() {
    const q = search.value.toLowerCase();
    const found = items.filter((i) => (!language.value || i.language === language.value) && `${i.name} ${i.description}`.toLowerCase().includes(q));
    list.replaceChildren(...found.map((i) => el("label", { class: "choice" },
      el("input", { type: "checkbox", checked: i.added || chosen.has(i.id), disabled: i.added, onchange: (e) => { e.target.checked ? chosen.add(i.id) : chosen.delete(i.id); } }),
      el("span", { class: "text" }, el("strong", {}, i.name), el("span", { class: "hint" }, i.description),
        outcome[i.id] && !outcome[i.id].ok && el("span", { class: "hint" }, t("indexers.failed", { detail: outcome[i.id].detail }))),
      el("span", { class: "side hint" }, i.added ? t("indexers.ready") : languageName(i.language)))));
    if (!found.length) list.append(el("p", { class: "hint nested" }, t("indexers.no_match")));
  }
  draw();
  const filters = el("div", { class: "row" },
    el("div", { class: "field" }, el("label", { for: "ix-q" }, t("indexers.search")), search),
    el("div", { class: "field" }, el("label", { for: "ix-l" }, t("indexers.language")), language));
  search.id = "ix-q";
  language.id = "ix-l";
  body.replaceChildren(filters, list, message, el("div", { class: "actions" }, add, button(t("indexers.finish"), onDone, "quiet")),
    el("p", { class: "hint" }, t("indexers.private")));
}

export async function panel(root, system, { onChange, onIndexers, onLogout }) {
  const aside = el("aside");
  const apps = el("ul", { class: "apps" });
  const top = el("div", { class: "stack" });
  const message = el("div");
  const say = (n) => message.replaceChildren(n);
  const title = el("h1", { tabindex: "-1" }, t("panel.title"));
  const update = asyncButton(t("panel.update"), t("panel.updating"), async () => {
    await api("POST", "/api/panel/update");
    let s;
    do {
      await sleep(1500);
      s = await api("GET", "/api/install?since=999999999");
    } while (s.running);
    if (s.error) say(note("bad", t(`error.${s.error.error}`, s.error.params)));
    else say(note("good", t("panel.updated")));
    await refresh();
  }, say, "quiet small");
  root.replaceChildren(
    header(button(t("panel.indexers"), onIndexers, "quiet small"), button(t("panel.change"), onChange, "quiet small"), update, button(t("panel.logout"), onLogout, "quiet small")),
    el("div", { class: "layout" }, el("main", {}, el("div", { class: "intro" }, title, top), message, apps), aside));

  const led = (s) => (s.state !== "running" ? "fail" : s.health === "unhealthy" ? "fail" : s.health === "starting" ? "busy" : "on");
  const url = (port) => `http://${location.hostname}:${port}`;

  async function refresh() {
    const p = await api("GET", "/api/panel");
    const broken = p.services.filter((s) => led(s) === "fail");
    const vpn = p.services.find((s) => s.name === "gluetun");
    top.replaceChildren(...[
      broken.length ? note("bad", t("panel.broken", { names: broken.map((s) => serviceName(s.name)).join(", ") }))
        : el("p", {}, t("panel.all_good", { username: p.username })),
      p.vpn.enabled && (led(vpn) === "on" ? note("good", t("panel.vpn_on", { ip: p.vpn.ip || "?" })) : note("bad", t("panel.vpn_off"))),
      !p.vpn.enabled && note("", t("panel.no_vpn")),
      p.storage.free < 50e9 && note("", t("panel.low_space", { size: size(p.storage.free) })),
    ].filter(Boolean));
    if (!apps.contains(document.activeElement)) {
      apps.replaceChildren(...p.services.map((s) => el("li", {},
        el("div", { class: "what" }, s.port ? el("a", { href: url(s.port), target: "_blank", rel: "noopener" }, serviceName(s.name)) : el("strong", {}, serviceName(s.name)),
          el("span", { class: "hint" }, t(`about.${s.name}`))),
        el("span", { class: "state" }, el("span", { class: `led ${led(s)}` }), t(`state.${led(s)}`)),
        el("span", { class: "do" }, button(t("panel.logs"), () => logs(s.name), "quiet small"),
          asyncButton(t("panel.restart"), t("panel.restarting"), async () => { await api("POST", "/api/panel/restart", { service: s.name }); document.activeElement?.blur(); await refresh(); }, say, "quiet small")))));
    }
    aside.replaceChildren(rack({ services: system.services, config: system.config, disk: p.storage, states: Object.fromEntries(p.services.map((s) => [s.name, led(s)])) }),
      el("p", { class: "legend" }, t("panel.files", { path: p.stack_dir })));
  }

  async function logs(name) {
    const pre = el("pre", { class: "code", tabindex: "0" }, t("panel.loading"));
    const dialog = el("dialog", { "aria-label": t("panel.logs_of", { name: serviceName(name) }), onclose: () => dialog.remove() },
      el("div", { class: "stack" }, el("h2", {}, t("panel.logs_of", { name: serviceName(name) })), pre, el("div", {}, button(t("close"), () => dialog.close(), "quiet"))));
    document.body.append(dialog);
    dialog.showModal();
    try {
      pre.textContent = (await api("GET", `/api/panel/logs?service=${name}`)).log || t("panel.no_logs");
      pre.scrollTop = pre.scrollHeight;
    } catch (e) {
      pre.textContent = explain(e);
    }
  }

  title.focus();
  while (title.isConnected) {
    await refresh().catch((e) => top.replaceChildren(note("bad", explain(e))));
    await sleep(5000);
  }
}
