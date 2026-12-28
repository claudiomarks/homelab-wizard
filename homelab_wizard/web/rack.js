// O desenho do servidor: cresce conforme as escolhas e vira indicador de estado depois.
import { el, serviceName, size, t } from "./lib.js";

const ORDER = ["seerr", "jellyfin", "bazarr", "sonarr", "sonarr_anime", "radarr", "lidarr", "watchtower"];
const TUNNEL = ["deluge", "prowlarr", "flaresolverr"];

function unit(id, services, ports, states) {
  const state = states && (states[id] || "off");
  return el("div", { class: `unit ${services[id]?.optional ? "optional" : ""}` },
    states && el("span", { class: `led ${state}` }),
    el("span", { class: "tape" }, serviceName(id)),
    ports[id] && el("span", { class: "meta" }, String(ports[id])));
}

export function rack({ services, config, disk, states, showServices = true }) {
  const on = (id) => services[id] && (!services[id].optional || config.services[id]);
  const draw = (id) => unit(id, services, config.ports, states);
  const box = el("div", { class: "rack", role: "img", "aria-label": t("rack.label") });
  if (showServices) {
    box.append(...ORDER.filter(on).map(draw));
    const group = TUNNEL.filter(on).map(draw);
    if (config.vpn.enabled) {
      box.append(el("div", { class: "tunnel" },
        el("div", { class: "unit" }, states && el("span", { class: `led ${states.gluetun || "off"}` }), t("rack.vpn")), group));
    } else {
      box.append(...group);
    }
  } else {
    for (let i = 0; i < 5; i++) box.append(el("div", { class: "unit empty" }));
  }
  box.append(disk
    ? el("div", { class: "unit disk" }, el("span", { class: "tape" }, t("rack.media")),
      el("span", { class: "meta" }, t("rack.free", { size: size(disk.free) })))
    : el("div", { class: "unit empty" }, t(states ? "rack.disk_gone" : "rack.no_disk")));
  return el("figure", {}, box);
}
