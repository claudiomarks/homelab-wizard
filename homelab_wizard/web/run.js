// Depois das escolhas: acompanhar a instalação, escolher indexers e usar o painel.
import { api, asyncButton, button, confirm, el, errorText, explain, has, note, serviceName, size, t } from "./lib.js";
import { rack } from "./rack.js";

const NTFY = { android: "https://play.google.com/store/apps/details?id=io.heckel.ntfy", iphone: "https://apps.apple.com/app/ntfy/id1625396347" };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const stepName = (id) => (has(`task.${id}`) ? t(`task.${id}`) : t("task.configure", { name: serviceName(id) }));

function header(...extra) {
  return el("header", { class: "top" }, el("span", { class: "brand" }, "Homelab Wizard"), ...extra);
}

// Containers sobem juntos na etapa "start"; cada um acende quando a configuração dele termina.
function rackStates({ steps, error }, services) {
  const by = Object.fromEntries(steps.map((s) => [s.id, s.status]));
  const silent = (error?.params?.services || "").split(" ");
  const led = { done: "on", running: "busy", failed: "fail" };
  const started = by.start === "done";
  // Numa atualização, tudo segue no ar até o backup começar, e volta se ele falhar.
  const untouched = ["pending", "failed"].includes(by.backup);
  const all = started ? (by.update_check === "running" ? "busy" : "on") : untouched ? "on" : "off";
  return Object.fromEntries([...Object.keys(services), "gluetun"].map((id) => {
    const own = by[id === "gluetun" ? "vpn" : id];
    return [id, silent.includes(id) ? "fail" : own ? led[own] || (started ? "busy" : "off") : all];
  }));
}

const restore = (id) => api("POST", "/api/panel/restore", { id });
const when = (backup) => new Date(backup.created * 1000).toLocaleString(document.documentElement.lang, { dateStyle: "long", timeStyle: "short" });

function askRestore(backup, onStart) {
  confirm(t("restore.ask", { date: when(backup) }), [t("restore.ask_text"), t("restore.ask_media")], t("backups.restore"), async () => {
    await restore(backup.id);
    onStart();
  });
}

// Acompanha a instalação, uma atualização ou a volta a um backup: são todas etapas do mesmo tipo.
export async function installing(root, system, { onDone, onChange, onPanel }) {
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
  const again = () => installing(root, system, { onDone, onChange, onPanel });
  const retry = (label) => asyncButton(label, t("review.starting"), async () => {
    await api("POST", "/api/install");
    again();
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
    const key = JSON.stringify([s.steps, s.error]);
    if (key !== last) {
      last = key;
      list.replaceChildren(...s.steps.map((step) => el("li", { class: step.status },
        el("span", { class: "led", "aria-hidden": "true" }), el("span", {}, stepName(step.id)),
        el("span", { class: "hint" }, t(`status.${step.status}`)),
        step.note && el("span", { class: "extra" }, t(`note.${step.note}`)))));
      aside.replaceChildren(rack({ services: system.services, config: system.config, disk, states: rackStates(s, system.services) }));
    }
    if (s.kind !== "install") {
      title.textContent = t(`${s.kind}.title`);
      intro.textContent = t(`${s.kind}.intro`);
    }
    if (s.running) {
      result.replaceChildren();
      await sleep(1000);
      continue;
    }
    if (s.kind !== "install" && s.error) {
      // Falhou antes de ligar as versões novas: tudo continua como estava.
      const changed = s.steps.some((step) => ["start", "update_check"].includes(step.id) && step.status === "failed");
      const { backups } = await api("GET", "/api/panel");
      title.textContent = t(`${s.kind}.failed`);
      intro.textContent = t(s.kind === "update" ? (changed ? "update.failed_after" : "update.failed_before") : "restore.failed_intro");
      result.replaceChildren(note("bad", errorText(s.error.error, s.error.params)),
        el("div", { class: "actions" },
          backups[0] && (changed || s.kind === "restore") && button(t("backups.restore_last"), () => askRestore(backups[0], again)),
          button(t("update.to_panel"), onPanel, "quiet")));
      return;
    }
    if (s.phase === "done") {
      if (s.steps.length) await sleep(800);
      if (s.kind === "install") return onDone();
      const idle = s.steps.some((step) => step.note === "up_to_date");
      const recovered = s.steps.some((step) => step.id === "recover");
      return onDone(t(idle ? "update.nothing" : recovered ? "update.recovered" : `${s.kind}.done`));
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
      s.error && note("bad", errorText(s.error.error, s.error.params)),
      el("div", { class: "actions" }, retry(t(resuming ? "resume.button" : "failed.retry")), button(t("failed.change"), onChange, "quiet")),
    ].filter(Boolean));
    return;
  }
}

export async function indexers(root, { dubbed, onDone }) {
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
    body.replaceChildren(note("bad", explain(e)), el("div", { class: "actions" }, button(t("retry"), () => indexers(root, { dubbed, onDone })), button(t("indexers.skip"), onDone, "quiet")));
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
  body.replaceChildren(...[dubbed && note("plain", t("indexers.dubbed"))].filter(Boolean), filters, list, message, el("div", { class: "actions" }, add, button(t("indexers.finish"), onDone, "quiet")),
    el("p", { class: "hint" }, t("indexers.private")));
}

export async function panel(root, system, { onChange, onIndexers, onLogout, onJob, message: arrived }) {
  const aside = el("aside");
  const apps = el("ul", { class: "apps" });
  const top = el("div", { class: "stack" });
  const message = el("div", {}, arrived && note("good", arrived));
  const say = (n) => message.replaceChildren(n);
  const alerts = el("section", { class: "stack" });
  const backups = el("section", { class: "stack" });
  const title = el("h1", { tabindex: "-1" }, t("panel.title"));
  const updating = button(t("panel.update"), () => confirm(t("update.ask"), [t("update.ask_text")], t("panel.update"), async () => {
    await api("POST", "/api/panel/update");
    onJob();
  }), "quiet small");
  root.replaceChildren(
    header(button(t("panel.indexers"), onIndexers, "quiet small"), button(t("panel.change"), onChange, "quiet small"), updating, button(t("panel.logout"), onLogout, "quiet small")),
    el("div", { class: "layout" }, el("main", {}, el("div", { class: "intro" }, title, top), message, apps, alerts, backups), aside));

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
      ...p.low_disks.map((d) => note("", t(`alert.${d.name}`, { size: size(d.free) }))),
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
    drawAlerts(p.alerts, p.vpn.enabled);
    drawBackups(p.backups);
  }

  let topic;
  let switched = false; // a pessoa acabou de ligar ou desligar os avisos nesta página
  function drawAlerts(current, vpn) {
    if (current === topic) return; // não fecha as instruções que a pessoa está lendo
    topic = current;
    const heading = el("h2", { tabindex: "-1" }, t("alerts.title"));
    const answer = el("div");
    const tell = (n) => answer.replaceChildren(n);
    const turn = async (on) => { await api("POST", "/api/panel/alerts", { on }); switched = true; await refresh(); };
    alerts.replaceChildren(...[heading, el("p", { class: "hint" }, t(`alerts.${topic ? "on" : "off"}${vpn ? "_vpn" : ""}`)),
      topic && el("details", { open: switched }, el("summary", {}, t("alerts.how")), el("div", { class: "stack" },
        el("ol", { class: "how" },
          el("li", {}, t("alerts.step_app"), " ", el("a", { href: NTFY.android, target: "_blank", rel: "noopener" }, "Android"), ", ", el("a", { href: NTFY.iphone, target: "_blank", rel: "noopener" }, "iPhone")),
          // O iPhone não tem um link que abra o aplicativo já no tópico.
          el("li", {}, t("alerts.step_topic"), " ", el("code", {}, topic), " ", /Android/.test(navigator.userAgent) && el("a", { href: `ntfy://ntfy.sh/${topic}` }, t("alerts.open_app"))),
          el("li", {}, t("alerts.step_test"))),
        el("p", { class: "hint" }, t("alerts.privacy")), el("p", { class: "hint" }, t("alerts.limit")))),
      answer,
      el("div", { class: "actions" }, ...(topic ? [
        asyncButton(t("alerts.test"), t("alerts.testing"), async () => { await api("POST", "/api/panel/alerts/test"); tell(note("good", t("alerts.tested"))); }, tell, "quiet small"),
        button(t("alerts.turn_off"), () => confirm(t("alerts.off_ask"), [t("alerts.off_text")], t("alerts.turn_off"), () => turn(false)), "quiet small"),
      ] : [asyncButton(t("alerts.turn_on"), t("alerts.turning_on"), () => turn(true), tell, "quiet small")]))].filter(Boolean));
    if (switched) setTimeout(() => heading.focus()); // o botão usado saiu da tela; espera a pergunta fechar
    switched = false;
  }

  let drawn = "";
  function drawBackups(items) {
    if (JSON.stringify(items) === drawn) return; // não troca o botão que a pessoa está usando
    drawn = JSON.stringify(items);
    backups.replaceChildren(...[el("h2", {}, t("backups.title")), el("p", { class: "hint" }, t(items.length ? "backups.intro" : "backups.empty")),
      items.length > 0 && el("ul", { class: "apps" }, items.map((b) => el("li", {},
        el("div", { class: "what" }, el("strong", {}, when(b)),
          el("span", { class: "hint" }, t("backups.about", { names: b.changed.map(serviceName).join(", "), size: size(b.size) }))),
        el("span", { class: "do" }, button(t("backups.restore"), () => askRestore(b, onJob), "quiet small")))))].filter(Boolean));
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
