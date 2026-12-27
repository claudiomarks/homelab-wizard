// Passos de configuração. Cada passo devolve os nós da tela e, se precisar, um `leave`
// que valida antes de avançar (retorna um erro em texto ou nada).
import { api, asyncButton, button, el, explain, field, note, serviceName, size, t } from "./lib.js";
import { rack } from "./rack.js";

const DRAFT = "homelab-wizard-draft";
// Tamanho típico de um filme de duas horas e de um episódio de 50 minutos, no meio da faixa que o texto informa.
const SIZES = {
  movies: { "720p": 4e9, "1080p": 9e9, "2160p": 27e9 },
  series: { "720p": 1.5e9, "1080p": 3e9, "2160p": 8e9 },
};
const ANIME_MODES = ["shows", "folder", "server"];
const animeMode = (c) => (c.services.sonarr_anime ? "server" : c.anime_folder ? "folder" : "shows");
const GPU_NAMES = { nvidia: "NVIDIA", intel: "Intel", amd: "AMD" };

export function setup(root, system, { onInstall, onCancel }) {
  const editing = system.applied;
  const saved = !editing && JSON.parse(sessionStorage.getItem(DRAFT) || "null");
  const config = { ...structuredClone(system.config), ...saved }; // o rascunho pode ser de antes de uma opção existir
  if (!editing && !saved) {
    if (config.timezone === "Etc/UTC") config.timezone = system.timezone;
    config.gpu = system.gpus.find((g) => g.ready || g.vendor === "nvidia")?.vendor || "none";
  }
  const animeBefore = editing && animeMode(config);
  // Senha e credenciais ficam só na memória desta aba.
  const secret = { password: "", current: "", vpn: {} };
  let storage = null;
  let preview = "";

  const steps = [
    { id: "server", draw: drawServer },
    { id: "media", draw: drawMedia, leave: leaveMedia },
    { id: "services", draw: drawServices, leave: leaveServices },
    { id: "vpn", draw: drawVpn, leave: leaveVpn },
    { id: "video", draw: drawVideo },
    { id: "account", draw: drawAccount, leave: leaveAccount },
    { id: "review", draw: drawReview },
  ];
  let index = editing ? 1 : 0;
  let reached = editing ? 5 : 0;

  const main = el("main", { oninput: () => main.querySelector(":scope > .problem")?.replaceChildren() });
  const aside = el("aside");
  const nav = el("ol", { class: "steps" });
  root.replaceChildren(
    el("header", { class: "top" }, el("span", { class: "brand" }, "Homelab Wizard"),
      el("nav", { "aria-label": t("steps.label") }, nav),
      editing && button(t("setup.cancel"), onCancel, "quiet small")),
    el("div", { class: "layout" }, main, aside));

  const keep = () => { if (!editing) sessionStorage.setItem(DRAFT, JSON.stringify(config)); };

  function refreshRack() {
    aside.replaceChildren(
      rack({ services: system.services, config, disk: storage?.data, showServices: index >= 2 }),
      el("p", { class: "legend" }, t(index >= 2 ? "rack.legend" : "rack.legend_start")));
  }

  function show(i) {
    index = i;
    reached = Math.max(reached, i);
    nav.replaceChildren(...steps.map((s, n) => el("li", n === index ? { "aria-current": "step" } : {},
      el("button", { type: "button", disabled: n > reached, onclick: () => show(n) }, t(`step.${s.id}`)))));
    const step = steps[index];
    const problem = el("div", { class: "problem" });
    const fail = (n) => { problem.replaceChildren(n); n.scrollIntoView({ block: "nearest" }); };
    const heading = el("h1", { tabindex: "-1" }, t(`${step.id}.title`));
    const next = step.id === "review" ? asyncButton(t(editing ? "review.apply" : "review.install"), t("review.starting"), async () => {
      await api("POST", "/api/install");
      sessionStorage.removeItem(DRAFT);
      onInstall();
    }, fail) : asyncButton(t("next"), t("checking"), async () => {
      problem.replaceChildren();
      const message = step.leave && await step.leave();
      if (message) return fail(note("bad", ...[message].flat()));
      keep();
      show(index + 1);
    }, fail);
    main.replaceChildren(
      el("div", { class: "intro" }, heading, el("p", {}, t(`${step.id}.intro`))),
      ...step.draw(fail), problem,
      el("div", { class: "actions" }, next, index > (editing ? 1 : 0) && button(t("back"), () => show(index - 1), "quiet")));
    refreshRack();
    scrollTo(0, 0);
    heading.focus({ preventScroll: true });
  }

  // ------------------------------------------------------------ servidor

  function drawServer() {
    const os = system.os;
    const old = os.id !== "ubuntu" || parseFloat(os.version) < 22.04;
    return [
      el("dl", { class: "summary" },
        el("dt", {}, t("server.name")), el("dd", {}, `${os.hostname} (${system.address})`),
        el("dt", {}, t("server.os")), el("dd", {}, os.name),
        el("dt", {}, t("server.hardware")), el("dd", {}, t("server.hardware_value", { cpus: os.cpus, memory: size(os.memory) })),
        el("dt", {}, t("server.gpu")), el("dd", {}, system.gpus.map((g) => g.name).join(", ") || t("server.no_gpu"))),
      old && note("", t("server.untested")),
      os.arch !== "x86_64" && note("", t("server.arch", { arch: os.arch })),
      os.memory < 3.5e9 && note("", t("server.low_memory")),
      system.foreign && note("bad", t("error.stack_foreign", { path: system.stack_dir })),
    ].filter(Boolean);
  }

  // ------------------------------------------------------------ mídias

  function suggested(mountpoint) {
    return mountpoint === "/" ? "/srv/media" : `${mountpoint}/data`;
  }

  let dropFacts = () => {};

  function drawMedia(fail) {
    const path = el("input", { type: "text", value: config.paths.data, spellcheck: "false", autocomplete: "off" });
    const facts = el("div", { class: "stack" });
    const list = el("div", { class: "choices" });
    const others = el("div", { class: "stack" });

    let latest = 0;
    dropFacts = () => { latest++; facts.replaceChildren(); };
    async function check() {
      const mine = ++latest;
      facts.replaceChildren();
      if (!path.value) return;
      config.paths.data = path.value.trim();
      try {
        const answer = await api("POST", "/api/storage", config.paths);
        if (mine !== latest) return; // a pasta mudou de novo enquanto o servidor respondia
        storage = answer;
        const d = storage.data;
        facts.append(note(d.free > 20e9 ? "good" : "", t(d.exists ? "media.exists" : "media.will_create", { path: d.path, size: size(d.free) })));
        if (d.system_disk) facts.append(note("", t("media.system_disk")));
        if (!d.hardlinks) facts.append(note("", t("media.no_hardlinks", { fs: d.fstype })));
      } catch (e) {
        if (mine !== latest) return;
        storage = null;
        facts.append(note("bad", explain(e)));
      }
      refreshRack();
    }

    function draw() {
      const { mounted, available } = system.disks;
      list.replaceChildren(...mounted.map((d) => el("label", { class: "choice" },
        el("input", {
          type: "radio", name: "disk",
          checked: d.mountpoint === "/" ? !!path.value && !mounted.some((m) => m.mountpoint !== "/" && path.value.startsWith(`${m.mountpoint}/`)) : path.value.startsWith(`${d.mountpoint}/`),
          onchange: () => { path.value = suggested(d.mountpoint); check(); },
        }),
        el("span", { class: "text" },
          el("strong", {}, d.system ? t("media.system") : d.label || d.model || d.mountpoint),
          el("span", { class: "hint" }, `${d.model && d.label ? `${d.model}, ` : ""}${d.mountpoint}`),
          el("span", { class: "meter", "aria-hidden": "true" }, bar(1 - d.free / d.size))),
        el("span", { class: "side" }, t("media.free_of", { free: size(d.free), size: size(d.size) })))));
      const ready = available.filter((d) => !d.needs_format);
      const blank = available.filter((d) => d.needs_format);
      others.replaceChildren(...[
        ready.length && el("h2", {}, t("media.unmounted")),
        ...ready.map((d) => mountForm(d)),
        blank.length && note("plain", t("media.blank", { disks: blank.map((d) => `${d.path} (${size(d.size)})`).join(", ") })),
      ].filter(Boolean));
    }

    function mountForm(d) {
      const name = el("input", { type: "text", value: (d.label || "midias").toLowerCase().replace(/[^a-z0-9_-]/g, "") || "midias" });
      return el("div", { class: "nested" },
        el("div", {}, el("strong", {}, d.label || d.model || d.path), el("div", { class: "hint" }, `${d.path}, ${size(d.size)}, ${d.fstype}`)),
        field(t("media.mount_name"), name, t("media.mount_hint")),
        el("div", {}, asyncButton(t("media.mount"), t("media.mounting"), async () => {
          const r = await api("POST", "/api/disks/mount", { uuid: d.uuid, name: name.value.trim() });
          system.disks = await api("GET", "/api/disks");
          path.value = suggested(r.path);
          draw();
          await check();
        }, fail, "small")));
    }

    path.addEventListener("change", () => { draw(); check(); });
    draw();
    check();
    const appdata = el("input", { type: "text", value: config.paths.appdata, spellcheck: "false", disabled: editing });
    appdata.addEventListener("change", () => { config.paths.appdata = appdata.value.trim(); check(); });
    const pathField = field(t("media.folder"), path, t("media.folder_hint"));
    const pathRow = el("div", { class: "with-button" });
    path.replaceWith(pathRow);
    pathRow.append(path, button(t("media.browse"), () => browse(path.value, (p) => { path.value = p; draw(); check(); }), "quiet"));
    return [list, others, pathField, facts,
      el("details", {}, el("summary", {}, t("media.advanced")),
        field(t("media.appdata"), appdata, t(editing ? "media.appdata_locked" : "media.appdata_hint")))];
  }

  async function leaveMedia() {
    if (!config.paths.data) return t("media.required");
    try {
      storage = await api("POST", "/api/storage", config.paths);
    } catch (e) {
      dropFacts(); // o mesmo erro já vai aparecer perto do botão
      throw e;
    }
  }

  // ------------------------------------------------------------ serviços

  function drawServices() {
    const all = Object.entries(system.services);
    const port = (id) => {
      if (id !== "torrent" && !system.services[id].port) return el("span", { class: "side hint" }, t("services.internal"));
      const input = el("input", { type: "number", class: "port", min: 1024, max: 65535, value: config.ports[id], "aria-label": t("services.port_of", { name: serviceName(id) }), id: `port-${id}` });
      input.addEventListener("change", () => { config.ports[id] = Number(input.value); input.removeAttribute("aria-invalid"); refreshRack(); });
      return el("span", { class: "number" }, input);
    };
    const text = (id) => el("span", { class: "text" }, el("strong", {}, serviceName(id)), el("span", { class: "hint" }, t(`about.${id}`)));
    const animeNotes = el("div", { class: "stack" });
    const explainAnime = () => {
      const mode = animeMode(config);
      animeNotes.replaceChildren(...[
        mode === "server" && note("plain", t("anime.server_note")), // o Seerr não escolhe sozinho entre dois Sonarr
        editing && mode !== animeBefore && note("plain", t(animeBefore === "server" ? "anime.left_server" : "anime.kept")),
      ].filter(Boolean));
    };
    explainAnime();
    const anime = (mode) => el("div", { class: "choice" },
      el("input", { type: "radio", name: "anime", id: `anime-${mode}`, checked: animeMode(config) === mode, onchange: () => {
        config.anime_folder = mode === "folder";
        config.services.sonarr_anime = mode === "server";
        explainAnime();
        refreshRack();
      } }),
      el("label", { for: `anime-${mode}`, class: "text" }, el("strong", {}, t(`anime.${mode}`)), el("span", { class: "hint" }, t(`anime.${mode}_hint`))),
      mode === "server" && port("sonarr_anime"));
    return [
      el("section", { class: "stack" }, el("h2", {}, t("services.base")),
        el("div", { class: "choices" }, all.filter(([, s]) => !s.optional).map(([id]) => el("div", { class: "choice" }, text(id), port(id))))),
      el("section", { class: "stack" }, el("h2", {}, t("anime.title")),
        el("div", { class: "choices", role: "radiogroup", "aria-label": t("anime.title") }, ANIME_MODES.map(anime)), animeNotes),
      el("section", { class: "stack" }, el("h2", {}, t("services.optional")),
        el("div", { class: "choices" }, all.filter(([id, s]) => s.optional && id !== "sonarr_anime").map(([id]) => {
          const box = el("input", { type: "checkbox", id: `s-${id}`, checked: config.services[id], onchange: () => { config.services[id] = box.checked; refreshRack(); } });
          const label = el("label", { for: `s-${id}`, class: "text" }, ...text(id).childNodes);
          return el("div", { class: "choice" }, box, label, port(id));
        }))),
      el("details", {}, el("summary", {}, t("services.torrent_summary")),
        el("div", { class: "choices" }, el("div", { class: "choice" }, text("torrent"), port("torrent")))),
      el("p", { class: "hint" }, t("services.ports_hint")),
    ];
  }

  async function leaveServices() {
    document.querySelectorAll("[id^=port-]").forEach((i) => i.removeAttribute("aria-invalid"));
    const { problems, suggestions } = await api("POST", "/api/ports", { ports: config.ports, services: config.services });
    const names = Object.keys(problems);
    names.forEach((n) => document.getElementById(`port-${n}`)?.setAttribute("aria-invalid", "true"));
    if (problems.torrent) document.getElementById("port-torrent").closest("details").open = true;
    document.getElementById(`port-${names[0]}`)?.focus();
    if (!names.length) return;
    return [
      el("p", {}, t("services.conflict", { names: names.map((n) => `${serviceName(n)} (${config.ports[n]})`).join(", ") })),
      button(t("services.fix_ports"), () => {
        Object.assign(config.ports, suggestions);
        show(index);
      }, "quiet small")];
  }

  // ------------------------------------------------------------ vpn

  function drawVpn(fail) {
    const v = config.vpn;
    const body = el("div", { class: "stack" });
    const mode = () => (v.enabled ? v.mode : "none");
    const options = el("div", { class: "choices" }, ["file", "provider", "none"].map((m) => el("label", { class: "choice" },
      el("input", { type: "radio", name: "vpn", checked: mode() === m, onchange: () => { v.enabled = m !== "none"; if (v.enabled) v.mode = m; draw(); refreshRack(); } }),
      el("span", { class: "text" }, el("strong", {}, t(`vpn.${m}`)), el("span", { class: "hint" }, t(`vpn.${m}_hint`))))));

    const bound = (key, type = "text") => {
      const input = el("input", { type, value: secret.vpn[key] || "", autocomplete: "off", spellcheck: "false" });
      input.addEventListener("input", () => { secret.vpn[key] = input.value.trim(); });
      return input;
    };

    function draw() {
      if (!v.enabled) return body.replaceChildren(note("", t("vpn.none_warning")));
      const result = el("div");
      const port = el("input", { type: "number", min: 1024, max: 65535, value: v.forwarded_port || "" });
      port.addEventListener("change", () => { v.forwarded_port = Number(port.value) || null; });
      const parts = v.mode === "file" ? fileFields() : providerFields();
      const portField = field(t("vpn.port"), port, t("vpn.port_hint"));
      body.replaceChildren(el("div", { class: "nested" }, system.has_vpn && note("plain", t("vpn.saved")), ...parts,
        el("details", {}, el("summary", {}, t("vpn.port_summary")), portField),
        el("div", {}, asyncButton(t("vpn.test"), t("vpn.testing"), async () => {
          result.replaceChildren();
          const r = await api("POST", "/api/vpn/test", { vpn: v, vpn_credentials: secret.vpn });
          result.replaceChildren(r.same ? note("", t("vpn.same", { ip: r.ip })) : note("good", t("vpn.works", { ip: r.ip || "?" })));
        }, (n) => result.replaceChildren(n), "quiet")), result));
    }

    function fileFields() {
      const area = el("textarea", { spellcheck: "false", placeholder: "[Interface]\nPrivateKey = …\nAddress = …\n\n[Peer]\nPublicKey = …\nEndpoint = …" });
      area.value = secret.vpn.conf || "";
      area.addEventListener("input", () => { secret.vpn = { conf: area.value }; });
      const file = el("input", { type: "file", accept: ".conf,text/plain", "aria-label": t("vpn.choose_file") });
      file.addEventListener("change", async () => {
        if (!file.files[0]) return;
        if (file.files[0].size > 20000) return fail(note("bad", t("error.vpn_conf_invalid")));
        area.value = await file.files[0].text();
        secret.vpn = { conf: area.value };
      });
      return [field(t("vpn.conf"), area, t("vpn.conf_hint")), file];
    }

    function providerFields() {
      const names = Object.keys(system.providers);
      if (!names.includes(v.provider)) v.provider = names[0];
      const kinds = system.providers[v.provider];
      if (!kinds.includes(v.type)) v.type = kinds.includes("wireguard") ? "wireguard" : kinds[0];
      const needs = system.wireguard_needs[v.provider] || [];
      delete secret.vpn.conf;
      const provider = el("select", { onchange: (e) => { v.provider = e.target.value; secret.vpn = {}; draw(); } },
        names.map((n) => el("option", { value: n }, t(`provider.${n}`))));
      provider.value = v.provider;
      const type = el("select", { onchange: (e) => { v.type = e.target.value; secret.vpn = {}; draw(); } },
        kinds.map((k) => el("option", { value: k }, k === "wireguard" ? "WireGuard" : "OpenVPN")));
      type.value = v.type;
      const countries = el("input", { type: "text", value: v.countries });
      countries.addEventListener("input", () => { v.countries = countries.value; });
      return [field(t("vpn.provider_name"), provider), field(t("vpn.protocol"), type),
        ...(v.type === "wireguard"
          ? [field(t("vpn.private_key"), bound("private_key", "password")),
            needs.includes("preshared_key") && field(t("vpn.preshared_key"), bound("preshared_key", "password")),
            needs.includes("addresses") && field(t("vpn.addresses"), bound("addresses"), t("vpn.addresses_hint"))]
          : [field(t("vpn.user"), bound("user"), t("vpn.user_hint")), field(t("vpn.password"), bound("password", "password"))]),
        field(t("vpn.countries"), countries, t("vpn.countries_hint"))].filter(Boolean);
    }

    draw();
    return [options, body];
  }

  function leaveVpn() {
    if (config.vpn.enabled && !system.has_vpn && !Object.values(secret.vpn).some(Boolean)) return t("error.vpn_missing");
  }

  // ------------------------------------------------------------ vídeo

  function drawVideo() {
    const warn = el("div");
    const update = () => {
      const heavy = config.gpu === "none" && [config.quality, config.series_quality].includes("2160p");
      warn.replaceChildren(...(heavy ? [note("", t("quality.4k_cpu"))] : []));
    };
    const room = (kind, q) => {
      const count = Math.floor(storage.data.free / SIZES[kind][q]);
      return t(`quality.${kind}_${count < 5 ? "few" : "fit"}`, { count: count.toLocaleString(document.documentElement.lang, { maximumSignificantDigits: 2 }) });
    };
    const choose = (kind, option) => el("section", { class: "stack" }, el("h2", {}, t(`quality.${kind}`)),
      el("div", { class: "choices", role: "radiogroup", "aria-label": t(`quality.${kind}`) }, system.qualities.map((q) => el("label", { class: "choice fold" },
        el("input", { type: "radio", name: option, checked: config[option] === q, onchange: () => { config[option] = q; update(); } }),
        el("span", { class: "text" }, el("strong", {}, t(`quality.${q}`)), el("span", { class: "hint" }, t(`quality.${kind}_${q}`))),
        storage && el("span", { class: "side" }, room(kind, q))))));
    const audioNotes = el("div", { class: "stack" });
    const explainAudio = () => audioNotes.replaceChildren(...[
      config.audio === "dubbed" ? note("plain", t("audio.sites")) : !config.services.bazarr && note("", t("audio.no_bazarr")),
    ].filter(Boolean));
    explainAudio();
    const gpu = drawGpu(update);
    update();
    return [
      editing && note("plain", t("video.editing")),
      choose("movies", "quality"),
      choose("series", "series_quality"),
      warn,
      el("section", { class: "stack" }, el("h2", {}, t("audio.title")), el("p", {}, t(editing ? "audio.intro_editing" : "audio.intro")),
        el("div", { class: "choices", role: "radiogroup", "aria-label": t("audio.title") }, system.audio.map((a) => el("label", { class: "choice" },
          el("input", { type: "radio", name: "audio", checked: config.audio === a, onchange: () => { config.audio = a; explainAudio(); } }),
          el("span", { class: "text" }, el("strong", {}, t(`audio.${a}`)), el("span", { class: "hint" }, t(`audio.${a}_hint`)))))),
        audioNotes),
      el("section", { class: "stack" }, el("h2", {}, t("gpu.title")), el("p", {}, t("gpu.intro")), gpu),
    ].filter(Boolean);
  }

  function drawGpu(changed) {
    const warn = el("div");
    const vendors = [...new Map(system.gpus.map((g) => [g.vendor, g])).values()];
    const update = () => {
      const g = vendors.find((x) => x.vendor === config.gpu);
      warn.replaceChildren(...(g && !g.ready ? [note("", t(g.vendor === "nvidia" ? (g.driver ? "gpu.needs_toolkit" : "gpu.needs_driver") : "gpu.no_device"))] : []));
    };
    if (config.gpu !== "none" && !vendors.some((g) => g.vendor === config.gpu)) config.gpu = "none";
    const option = (value, name, hint) => el("label", { class: "choice" },
      el("input", { type: "radio", name: "gpu", checked: config.gpu === value, onchange: () => { config.gpu = value; update(); changed(); } }),
      el("span", { class: "text" }, el("strong", {}, name), el("span", { class: "hint" }, hint)));
    update();
    return [!vendors.length && note("plain", t("gpu.not_found")),
      el("div", { class: "choices" },
        vendors.map((g) => option(g.vendor, t("gpu.use", { vendor: GPU_NAMES[g.vendor] }), g.name)),
        option("none", t("gpu.none"), t("gpu.none_hint"))), warn].filter(Boolean);
  }

  // ------------------------------------------------------------ conta

  function drawAccount() {
    if (editing) {
      const current = el("input", { type: "password", autocomplete: "current-password", value: secret.current });
      current.addEventListener("input", () => { secret.current = current.value; });
      return [field(t("account.current"), current, t("account.current_hint", { username: config.username }))];
    }
    const user = el("input", { type: "text", autocomplete: "username", value: config.username, spellcheck: "false", autocapitalize: "none" });
    user.addEventListener("input", () => { config.username = user.value.trim(); });
    const pass = el("input", { type: "password", autocomplete: "new-password", value: secret.password });
    pass.addEventListener("input", () => { secret.password = pass.value; });
    const passField = field(t("account.password"), pass, t("account.password_hint"));
    const toggle = button(t("account.show"), () => {
      pass.type = pass.type === "password" ? "text" : "password";
      toggle.textContent = t(pass.type === "password" ? "account.show" : "account.hide");
    }, "quiet");
    const row = el("div", { class: "with-button" });
    pass.replaceWith(row);
    row.append(pass, toggle);
    const zone = el("select", { onchange: (e) => { config.timezone = e.target.value; } },
      [...new Set([config.timezone, ...Intl.supportedValuesOf("timeZone")])].map((z) => el("option", { value: z }, z.replaceAll("_", " "))));
    zone.value = config.timezone;
    return [el("form", { class: "stack", onsubmit: (e) => e.preventDefault() }, field(t("account.username"), user, t("account.username_hint")), passField,
      field(t("account.timezone"), zone))];
  }

  async function leaveAccount() {
    const body = { ...config, vpn_credentials: secret.vpn };
    if (editing) body.current_password = secret.current;
    else if (secret.password || !system.has_password) body.password = secret.password;
    ({ compose: preview } = await api("PUT", "/api/config", body));
    if (config.vpn.enabled) system.has_vpn = true;
    if (secret.password) system.has_password = true;
  }

  // ------------------------------------------------------------ revisão

  function drawReview() {
    const on = Object.entries(system.services).filter(([id, s]) => !s.optional || config.services[id]).map(([id]) => serviceName(id));
    const rows = [["step.media", config.paths.data], ["step.services", on.join(", ")], ["anime.title", t(`anime.${animeMode(config)}`)],
      ["step.vpn", config.vpn.enabled ? t(config.vpn.mode === "file" ? "review.vpn_file" : "review.vpn_provider", { name: t(`provider.${config.vpn.provider}`) }) : t("vpn.none")],
      ["review.movies", t(`quality.${config.quality}`)], ["review.series", t(`quality.${config.series_quality}`)],
      ["review.audio", t(`audio.${config.audio}`)], ["gpu.title", GPU_NAMES[config.gpu] || t("gpu.none")], ["step.account", config.username]];
    return [
      el("dl", { class: "summary" }, rows.map(([label, value]) => [el("dt", {}, t(label)), el("dd", {}, value)])),
      el("details", {}, el("summary", {}, t("review.compose")), el("pre", { class: "code", tabindex: "0" }, preview)),
      el("p", { class: "hint" }, t("review.time")),
    ];
  }

  // Um recarregamento perde a senha e as credenciais; recomeçar do início com o rascunho é seguro.
  if (config.paths.data) api("POST", "/api/storage", config.paths).then((s) => { storage = s; refreshRack(); }).catch(() => {});
  show(index);
}

function bar(fraction) {
  const span = el("span");
  span.style.width = `${Math.round(Math.min(1, Math.max(0, fraction)) * 100)}%`;
  return span;
}

function browse(start, pick) {
  const list = el("div", { class: "list" });
  const where = el("strong");
  let current = start || "/mnt";
  const problem = el("div");
  const dialog = el("dialog", { "aria-label": t("browse.title"), onclose: () => dialog.remove() }, el("div", { class: "stack" },
    el("h2", {}, t("browse.title")), where, list, problem,
    el("div", { class: "actions" }, button(t("browse.use"), () => { pick(current); dialog.close(); }), button(t("browse.cancel"), () => dialog.close(), "quiet"))));
  async function open(path) {
    try {
      const r = await api("GET", `/api/browse?path=${encodeURIComponent(path)}`);
      current = r.path;
      where.textContent = r.path;
      problem.replaceChildren();
      list.replaceChildren(
        ...(r.parent ? [el("button", { type: "button", onclick: () => open(r.parent) }, t("browse.up"))] : []),
        ...r.dirs.map((d) => el("button", { type: "button", onclick: () => open(`${r.path === "/" ? "" : r.path}/${d}`) }, d)));
      if (!r.dirs.length) list.append(el("p", { class: "hint nested" }, t("browse.empty")));
    } catch (e) {
      if (path !== "/") return open("/");
      problem.replaceChildren(note("bad", explain(e)));
    }
  }
  document.body.append(dialog);
  dialog.showModal();
  open(current);
}
