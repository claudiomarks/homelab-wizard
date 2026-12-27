"""Sonarr, Radarr, Lidarr e Prowlarr: a mesma família de API."""

from collections import Counter

from ..catalog import QUALITIES, profile_name
from ..errors import WizardError
from . import audio_rules
from .http import Client, retry

VERSION = {"sonarr": "v3", "sonarr_anime": "v3", "radarr": "v3", "lidarr": "v1", "prowlarr": "v1"}
CATEGORY_FIELD = {"sonarr": "tvCategory", "sonarr_anime": "tvCategory", "radarr": "movieCategory",
                  "lidarr": "musicCategory"}
LABEL = {"sonarr": "Sonarr", "sonarr_anime": "Sonarr Animes", "radarr": "Radarr", "lidarr": "Lidarr"}
FLARE_TAG = "flaresolverr"
FORMS = {"authenticationMethod": "forms", "authenticationRequired": "enabled"}
ANY = -1  # "qualquer idioma", no perfil do Radarr


class Arr(Client):
    def __init__(self, name, port, key):
        super().__init__(name, port, f"/api/{VERSION[name]}", {"X-Api-Key": key})

    def upsert(self, resource, implementation, name, fields, **top):
        """Cria ou atualiza um item com base no esquema que o próprio app publica."""
        current = next((i for i in self.get(f"/{resource}") if i["name"] == name), None)
        item = current or next((i for i in self.get(f"/{resource}/schema")
                                if i["implementation"] == implementation), None)
        if not item:
            raise WizardError("app_rejected", 502, app=self.app, http=200, detail=f"{resource}/{implementation}")
        item.pop("presets", None)
        known = {f["name"]: f for f in item["fields"]}
        missing = set(fields) - set(known)
        if missing:
            raise WizardError("app_rejected", 502, app=self.app, http=200, detail=f"{resource}: {missing}")
        for key, value in fields.items():
            known[key]["value"] = value
        item.update(name=name, **top)
        if current:
            return self.put(f"/{resource}/{item['id']}", item)
        return self.post(f"/{resource}", item)

    def set_login(self, username, password, **method):
        """Sem `method`, fica o tipo de login que a pessoa tiver escolhido no app."""
        host = self.get("/config/host")
        host.update(method, username=username, password=password, passwordConfirmation=password)
        self.put(f"/config/host/{host['id']}", host)


def wait_ready(name, port, key):
    app = Arr(name, port, key)
    app.wait("/system/status")
    return app


def profile_items(items, accept):
    """Qualidades do perfil, da pior para a melhor, e o id daquela que encerra a busca."""
    def sample(item):
        return item.get("quality") or item["items"][0]["quality"]

    def resolution(item):
        q = sample(item)
        return q["resolution"] or (480 if q["source"] == "dvd" else 0)  # o Radarr não informa a do DVD

    def wanted(item):
        q = sample(item)
        # Cópias integrais de disco passam de 30 GB por filme; as demais são gravações ruins.
        full_disc = q["source"].endswith("Raw") or q.get("modifier") not in (None, "none")
        return resolution(item) in accept and not full_disc

    for item in items:
        item["allowed"] = wanted(item)
        for child in item["items"]:
            child["allowed"] = item["allowed"]
    chosen = sorted((i for i in items if i["allowed"]), key=resolution)
    # Os grupos são sempre os lançamentos da web: parar neles evita baixar de novo só pelo Blu-ray.
    cutoff = next(i["id"] for i in chosen if i["items"] and resolution(i) == accept[0])
    return [i for i in items if not i["allowed"]] + chosen, cutoff


def single_group(items):
    """Junta as qualidades aceitas em um grupo só, para a pontuação decidir entre elas."""
    chosen = [child for i in items if i["allowed"] for child in (i["items"] or [i])]
    group = {"id": 1 + max(i.get("id", 1000) for i in items), "name": "Qualidades aceitas", "allowed": True,
             "items": chosen}
    return [i for i in items if not i["allowed"]] + [group], group["id"]


def ensure_format(app, name, conditions):
    """Cria a regra de pontuação e devolve o número dela. `conditions`: ver `audio_rules.rules`."""
    current = next((f for f in app.get("/customformat") if f["name"] == name), None)
    if current:
        return current["id"]
    # Para os apps, condições do mesmo tipo são alternativas, a não ser as marcadas como obrigatórias.
    choices = Counter(kind for _, kind, _, negate in conditions if not negate)
    return app.post("/customformat", {"name": name, "includeCustomFormatWhenRenaming": False, "specifications": [
        {"name": label, "implementation": f"{kind}Specification", "negate": negate,
         "required": negate or choices[kind] == 1, "fields": [{"name": "value", "value": value}]}
        for label, kind, value, negate in conditions]})["id"]


def ensure_profile(app, quality, audio, language):
    """Um perfil por escolha: mudar não rebaixa nem baixa de novo o que já está na biblioteca."""
    name = profile_name(quality, audio)
    current = next((p for p in app.get("/qualityprofile") if p["name"] == name), None)
    if current and (current["cutoffFormatScore"] or any(f["score"] for f in current["formatItems"])):
        return
    accept = QUALITIES[quality]["accept"]
    ids = {i["name"]: i["id"] for i in app.get("/language")}
    rules = audio_rules.rules(app.app, audio, language, ids, accept[0])
    if current and not rules:
        return
    scores = {ensure_format(app, rule, conditions): points for rule, (points, conditions) in rules.items()}
    # Lido só agora: os apps põem cada regra nova em todos os perfis, com nota zero.
    profile = app.get(f"/qualityprofile/{current['id']}" if current else "/qualityprofile/schema")
    for rule in profile["formatItems"]:
        rule["score"] = scores.get(rule["format"], 0)
    if rules:
        profile["cutoffFormatScore"] = audio_rules.ENOUGH[audio]
    if current:  # criado antes de existir esta escolha: ganha as regras, e as qualidades ficam como estão
        app.put(f"/qualityprofile/{current['id']}", profile)
        return
    items, cutoff = profile_items(profile["items"], accept)
    if audio == "dubbed":
        items, cutoff = single_group(items)  # em português com menos resolução é melhor que em inglês com mais
        if "language" in profile:
            profile["language"] = {"id": ANY, "name": "Any"}
    profile.update(name=name, upgradeAllowed=True, cutoff=cutoff, items=items)
    app.post("/qualityprofile", profile)


def configure(name, port, key, folders, quality, audio, language, deluge, username, password):
    app = wait_ready(name, port, key)
    if name != "lidarr":
        ensure_profile(app, quality, audio, language)
    existing = [r["path"].rstrip("/") for r in app.get("/rootfolder")]
    for folder in [f for f in folders if f not in existing]:
        body = {"path": folder}
        if name == "lidarr":
            body.update(name="Music", defaultMetadataProfileId=app.get("/metadataprofile")[0]["id"],
                        defaultQualityProfileId=app.get("/qualityprofile")[0]["id"],
                        defaultMonitorOption="all", defaultNewItemMonitorOption="all", defaultTags=[])
        app.post("/rootfolder", body)
    app.upsert("downloadclient", "Deluge", "Deluge", enable=True, fields={
        "host": deluge, "port": 8112, "password": password, CATEGORY_FIELD[name]: name.replace("_", "-")})
    app.set_login(username, password, **FORMS)


def password_change(name, port, key, username, new, deluge):
    """Confere que o app responde e devolve a função que troca a senha dele e a que ele usa no Deluge."""
    app = wait_ready(name, port, key)

    def change():
        for client in app.get("/downloadclient"):
            fields = {f["name"]: f for f in client["fields"]}
            # O nosso, mesmo que a pessoa tenha mudado o nome ou o endereço dele.
            if client["implementation"] == "Deluge" and (client["name"] == "Deluge" or fields["host"].get("value") == deluge):
                fields["password"]["value"] = new
                # Sem `forceSave`, um problema que não é da senha deixaria a troca pela metade.
                app.put(f"/downloadclient/{client['id']}?forceSave=true", client)
        app.set_login(username, new)
    return change


def flare_tag(prowlarr):
    tag = next((t for t in prowlarr.get("/tag") if t["label"] == FLARE_TAG), None)
    return (tag or prowlarr.post("/tag", {"label": FLARE_TAG}))["id"]


def configure_prowlarr(port, key, url, flare_url, targets, username, password):
    """`targets`: {nome: (url interna, chave)} dos apps que recebem os indexers."""
    app = wait_ready("prowlarr", port, key)
    # Ao salvar, o Prowlarr testa a conexão com o FlareSolverr.
    tags = [flare_tag(app)]
    retry(lambda: app.upsert("indexerProxy", "FlareSolverr", "FlareSolverr", {"host": flare_url}, tags=tags))
    for name, (target, target_key) in targets.items():
        implementation = "Sonarr" if name == "sonarr_anime" else LABEL[name]
        app.upsert("applications", implementation, LABEL[name], syncLevel="fullSync",
                   fields={"prowlarrUrl": url, "baseUrl": target, "apiKey": target_key})
    for old in app.get("/applications"):
        # Serviço opcional desligado: sem isso o Prowlarr ficaria acusando erro.
        if old["name"] in LABEL.values() and old["name"] not in [LABEL[n] for n in targets]:
            app.request("DELETE", f"/applications/{old['id']}")
    app.set_login(username, password, **FORMS)


def _adult_only(indexer):
    """Sites só de conteúdo adulto (categoria 6000) não entram na lista sugerida."""
    categories = [c["id"] for c in (indexer.get("capabilities") or {}).get("categories") or []]
    return bool(categories) and all(6000 <= c < 7000 for c in categories if c < 100000)


def public_indexers(port, key):
    app = Arr("prowlarr", port, key)
    added = {i.get("definitionName") for i in app.get("/indexer")}
    out = [{"id": i["definitionName"], "name": i["name"], "language": i.get("language") or "",
            "description": i.get("description") or "", "added": i["definitionName"] in added}
           for i in app.get("/indexer/schema")
           if i.get("privacy") == "public" and i.get("protocol") == "torrent" and i.get("definitionName")
           and not _adult_only(i)]
    return sorted(out, key=lambda i: i["name"].lower())


def add_indexers(port, key, ids):
    """Adiciona um a um; um site fora do ar não impede os outros."""
    app = Arr("prowlarr", port, key)
    tag = flare_tag(app)
    schema = {i.get("definitionName"): i for i in app.get("/indexer/schema") if i.get("privacy") == "public"}
    profile = app.get("/appprofile")[0]["id"]
    results = {}
    for wanted in ids:
        item = schema.get(wanted)
        if not item:
            results[wanted] = {"ok": False, "detail": "?"}
            continue
        item.update(enable=True, appProfileId=profile, tags=[tag])
        try:
            app.post("/indexer", item, timeout=60)
            results[wanted] = {"ok": True}
        except WizardError as e:
            results[wanted] = {"ok": False, "detail": e.params.get("detail", e.code)}
    return results
