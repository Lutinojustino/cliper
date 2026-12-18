"""Busca em YouTube (yt-dlp), Twitch e Kick (APIs oficiais, com as chaves do próprio usuário)."""
import json, time, urllib.error, urllib.parse, urllib.request
import motor
from motor import Erro, DATA

APIS = DATA / "apis.json"
NOMES = {"youtube": "YouTube", "twitch": "Twitch", "kick": "Kick"}
URL_TOK = {"twitch": "https://id.twitch.tv/oauth2/token", "kick": "https://id.kick.com/oauth/token"}
_TOK = {}


def _cfg():
    try:
        return json.loads(APIS.read_text("utf-8"))
    except Exception:
        return {}


def status():
    c = _cfg()
    return {k: bool(c.get(k)) for k in ("twitch", "kick")}


def _http(url, headers=None, form=None):
    h = {"User-Agent": "Cliper/1.0", **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise Erro(f"A plataforma recusou a consulta (erro {e.code}). Confira as chaves na aba Contas.")
    except Exception as e:
        raise Erro(f"Falha de rede: {e}")


def _token(plat):
    c = _cfg().get(plat)
    if not c:
        raise Erro(f"Cadastre as chaves da {NOMES[plat]} na aba Contas.")
    t = _TOK.get(plat)
    if t and t[1] > time.time() + 60:
        return c["id"], t[0]
    j = _http(URL_TOK[plat], form={"client_id": c["id"], "client_secret": c["secret"],
                                   "grant_type": "client_credentials"})
    tok = j.get("access_token")
    if not tok:
        raise Erro(f"A {NOMES[plat]} não devolveu o acesso. Confira as chaves.")
    _TOK[plat] = (tok, time.time() + int(j.get("expires_in") or 3600))
    return c["id"], tok


def salvar(plat, cid, secret):
    if plat not in URL_TOK:
        raise Erro("Plataforma inválida.")
    cid, secret = (cid or "").strip(), (secret or "").strip()
    if not cid or not secret:
        raise Erro("Preencha o Client ID e o Client Secret.")
    antes = _cfg()
    novo = dict(antes)
    novo[plat] = {"id": cid, "secret": secret}
    APIS.write_text(json.dumps(novo), "utf-8")
    _TOK.pop(plat, None)
    try:
        _token(plat)  # valida as chaves
    except Erro:
        APIS.write_text(json.dumps(antes), "utf-8")
        raise


def remover(plat):
    c = _cfg()
    c.pop(plat, None)
    APIS.write_text(json.dumps(c), "utf-8")
    _TOK.pop(plat, None)


def _item(plat, titulo, canal, url, status, categoria=None, id=None, vods=False, duracao=None):
    return {"plataforma": plat, "titulo": titulo, "canal": canal, "url": url, "status": status,
            "categoria": categoria, "id": id, "vods": vods, "duracao": duracao}


# ---------- Twitch ----------
def _tw(path, **q):
    cid, tok = _token("twitch")
    return _http("https://api.twitch.tv/helix/" + path + "?" + urllib.parse.urlencode(q),
                 headers={"Client-Id": cid, "Authorization": "Bearer " + tok})


def busca_twitch(termo, so_lives=True):
    vistos, itens = set(), []

    def add(login, nome, titulo, live, cat, uid):
        if not login or login in vistos:
            return
        vistos.add(login)
        itens.append(_item("twitch", titulo or nome, nome, f"https://www.twitch.tv/{login}",
                           "is_live" if live else "off", cat, uid, True))

    cats = _tw("search/categories", query=termo, first=1).get("data", [])
    if cats:
        for s in _tw("streams", game_id=cats[0]["id"], first=10).get("data", []):
            add(s.get("user_login"), s.get("user_name"), s.get("title"), True, s.get("game_name"), s.get("user_id"))
    for c in _tw("search/channels", query=termo, first=15, live_only="true" if so_lives else "false").get("data", []):
        add(c.get("broadcaster_login"), c.get("display_name"), c.get("title"), c.get("is_live"),
            c.get("game_name"), c.get("id"))
    return itens


def vods_twitch(uid):
    out = []
    for v in _tw("videos", user_id=uid, type="archive", first=10).get("data", []):
        out.append(_item("twitch", v.get("title"), v.get("user_name"), v.get("url"), "vod",
                         None, v.get("id"), False, v.get("duration")))
    return out


# ---------- Kick ----------
def _kick(path, **q):
    _, tok = _token("kick")
    return _http("https://api.kick.com/public/v1/" + path + "?" + urllib.parse.urlencode(q),
                 headers={"Authorization": "Bearer " + tok, "Accept": "*/*"})


def busca_kick(termo):
    itens, ultimo = [], None
    try:
        cats = _kick("categories", q=termo).get("data") or []
    except Erro as e:
        cats, ultimo = [], e
    if cats:
        for s in _kick("livestreams", category_id=cats[0]["id"], limit=20, sort="viewer_count").get("data") or []:
            slug = s.get("slug")
            if slug:
                itens.append(_item("kick", s.get("stream_title") or slug, slug, f"https://kick.com/{slug}",
                                   "is_live", (s.get("category") or {}).get("name")))
    else:
        try:
            for c in _kick("channels", slug=termo).get("data") or []:
                slug = c.get("slug") or termo
                itens.append(_item("kick", c.get("stream_title") or slug, slug, f"https://kick.com/{slug}",
                                   "is_live" if (c.get("stream") or {}).get("is_live") else "off",
                                   (c.get("category") or {}).get("name")))
        except Erro as e:
            ultimo = ultimo or e
    if not itens and ultimo:
        raise ultimo
    return itens


# ---------- Tudo junto ----------
def buscar_todas(termo, so_lives=True, p="todas"):
    termo = (termo or "").strip()
    if not termo:
        raise Erro("Digite o que você quer procurar.")
    fontes = [("youtube", lambda: [dict(i, plataforma="youtube", categoria=None, id=None, vods=False, duracao=None)
                                   for i in motor.buscar(termo, so_lives)]),
              ("twitch", lambda: busca_twitch(termo, so_lives)),
              ("kick", lambda: busca_kick(termo))]
    itens, avisos = [], []
    for nome, fn in fontes:
        if p not in ("todas", nome):
            continue
        if nome != "youtube" and not status()[nome]:
            if p == "todas":
                avisos.append(f"{NOMES[nome]}: cadastre as chaves na aba Contas para buscar aqui.")
                continue
        try:
            itens += fn()
        except Erro as e:
            if p != "todas":
                raise
            avisos.append(f"{NOMES[nome]}: {e}")
    return {"itens": itens, "avisos": avisos}


def vods(plat, id):
    if plat == "twitch" and id:
        return vods_twitch(id)
    raise Erro("Esta plataforma não lista VODs por aqui. Cole o link do VOD.")
