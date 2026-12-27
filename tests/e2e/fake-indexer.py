#!/usr/bin/env python3
"""Indexer falso (Torznab): devolve sempre os mesmos lançamentos e registra o que foi pesquisado.

Serve para ver, sem baixar nada, o que o Sonarr e o Radarr escolheriam. Roda em um container na rede
da stack; `releases.json`, na pasta /data, traz {"movie": [nomes], "tv": [nomes]}.
"""
import hashlib
import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

SIZES = {2000: 8000000000, 5000: 1500000000}
CAPS = """<?xml version="1.0" encoding="UTF-8"?><caps><server title="falso"/><limits max="100" default="100"/>
<searching><search available="yes" supportedParams="q"/><tv-search available="yes" supportedParams="q,season,ep"/>
<movie-search available="yes" supportedParams="q"/></searching><categories><category id="2000" name="Movies"/>
<category id="5000" name="TV"/><category id="5070" name="Anime"/></categories></caps>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        kind = q.get("t")
        if kind == "caps":
            return self.reply(CAPS)
        with open("/data/searches.log", "a") as f:
            f.write(json.dumps(q, ensure_ascii=False) + "\n")
        with open("/data/releases.json") as f:
            releases = json.load(f)["movie" if kind == "movie" or q.get("cat", "").startswith("2") else "tv"]
        category = 2000 if kind == "movie" or q.get("cat", "").startswith("2") else 5000
        items = "".join(f"""<item><title>{escape(r)}</title><guid>{hashlib.sha1(r.encode()).hexdigest()}</guid>
<link>magnet:?xt=urn:btih:{hashlib.sha1(r.encode()).hexdigest()}</link><pubDate>Sat, 20 Dec 2025 00:00:00 +0000</pubDate>
<size>{SIZES[category]}</size><enclosure url="magnet:?xt=urn:btih:{hashlib.sha1(r.encode()).hexdigest()}" length="{SIZES[category]}"
 type="application/x-bittorrent"/><torznab:attr name="category" value="{category}"/>
<torznab:attr name="seeders" value="50"/><torznab:attr name="peers" value="60"/></item>""" for r in releases)
        self.reply(f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"
 xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><title>falso</title>{items}</channel></rss>""")

    def reply(self, text):
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("", 9117), Handler).serve_forever()
