"""Motor do Cliper: baixa o áudio da live, acha os momentos (geral, engraçado, tenso,
informativo), baixa só esses trechos, aplica o formato escolhido (9:16) e gera título/legenda."""
import hashlib, importlib.util, json, os, re, shutil, subprocess, sys, threading, time, unicodedata, wave
from pathlib import Path
from urllib.parse import quote
import numpy as np

HOME = Path(os.environ.get("CLIPER_HOME") or Path.home() / "Cliper")
DATA, OUT, TMP = HOME / "dados", HOME / "cortes", HOME / "temp"
COOKIES = DATA / "cookies.txt"
for _d in (DATA, OUT, TMP):
    _d.mkdir(parents=True, exist_ok=True)

NOWIN = 0x08000000 if os.name == "nt" else 0
AGE_MSGS = ("confirm your age", "age-restricted", "age restricted", "inappropriate for some users")
TIPOS = {"geral": "Geral (mais animado)", "engracado": "Engraçado", "tenso": "Tenso", "informativo": "Informativo"}
LAYOUTS = ("padrao", "streamer", "podcast_duo", "podcast_solo")
HASHTAGS = {"geral": "", "engracado": " #engraçado #funny", "tenso": " #tenso", "informativo": " #informativo"}
JOB = {"ativo": False, "etapa": "", "pct": 0, "erro": None, "aviso": None, "login": False}
LOCK = threading.Lock()
_WHISPER = None

# Palavras (sem acento, minúsculas) que reforçam cada tipo. Português e inglês.
LEX = {
    "engracado": r"k{3,}|\bha(?:ha)+|\bhe(?:he)+|risada|rindo|\brir\b|engracad|\bmorri\b|me mata|nao acredito|"
                 r"que isso|meu deus|piada|zoeira|\blol\b|lmao|funny|laugh|bruh|no way|\bwtf\b|what the|"
                 r"nao creio|socorro|que (?:vergonha|mico)",
    "tenso": r"cuidado|\bcorre\b|\bfoge\b|fugir|atras|socorro|ajuda|vai morrer|morreu|ultima vida|clutch|"
             r"perigo|inimigo|\btiros?\b|policia|\bfogo\b|me pegou|nao da|\brun\b|behind|watch out|\bhelp\b|"
             r"careful|\bdead\b|last life|enemy|shoot|they.?re coming|esta vindo|ta vindo",
    "informativo": r"porque|ou seja|por exemplo|importante|\bdica\b|informac|novidade|confirmad|anunci|"
                   r"lancamento|\bdata\b|trailer|atualizac|como funciona|significa|explic|vamos falar|"
                   r"segundo|because|for example|important|\btip\b|announce|release|update|explain|"
                   r"means|according|news|\d+",
}


class Erro(Exception):
    pass


def ffmpeg():
    try:
        p = json.loads((DATA / "config.json").read_text("utf-8-sig")).get("ffmpeg")
        if p and Path(p).exists():
            return p
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=NOWIN)


def _idade(txt):
    t = txt.lower()
    return any(m in t for m in AGE_MSGS)


def ytdlp(args, login_flag=None):
    base = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--ffmpeg-location", ffmpeg()]
    if any("kick.com" in str(a) for a in args) and importlib.util.find_spec("curl_cffi"):
        base += ["--impersonate", "chrome"]  # a Kick usa Cloudflare
    r = run(base + args)
    if r.returncode != 0 and _idade(r.stderr + r.stdout):
        if not COOKIES.exists():
            raise Erro("O YouTube pediu confirmação de idade. Envie o cookies.txt na aba Contas.")
        if login_flag is not None:
            login_flag["login"] = True
        r = run(base + ["--cookies", str(COOKIES)] + args)
    if r.returncode != 0:
        linhas = [l for l in (r.stderr or r.stdout).splitlines() if l.strip()]
        raise Erro(linhas[-1] if linhas else "Falha ao executar o yt-dlp.")
    return r.stdout


def slug(s):
    return re.sub(r"[^\w\-]+", "-", s or "", flags=re.U).strip("-")[:50] or "live"


def hms(s, sep=":"):
    s = int(s)
    return f"{s // 3600:02d}{sep}{s % 3600 // 60:02d}{sep}{s % 60:02d}"


# ---------------- análise de áudio ----------------
def analisar(wav):
    """Devolve (sub, sr): volume (RMS) a cada 100 ms, em matriz [segundos x 10]."""
    partes = []
    with wave.open(str(wav)) as w:
        sr = w.getframerate()
        while True:
            b = w.readframes(sr * 60)
            if not b:
                break
            x = np.frombuffer(b, dtype=np.int16).astype(np.float32) / 32768
            n = len(x) // sr
            if n:
                x = x[: n * sr].reshape(n, 10, sr // 10)
                partes.append(np.sqrt((x ** 2).mean(axis=2)))
    if not partes:
        raise Erro("Não consegui ler o áudio da live.")
    return np.concatenate(partes), sr


def caracteristicas(sub):
    rms = np.sqrt((sub ** 2).mean(axis=1))
    din = sub.std(axis=1) / (sub.mean(axis=1) + 1e-6)
    k = 120
    pad = np.pad(rms, (k // 2, k // 2), mode="edge")
    base = np.convolve(pad, np.ones(k) / k, mode="valid")[: len(rms)] + 1e-6
    rel = np.clip(rms / base, 0, 4)
    return rms, rel, din


def _wm(a, k):
    cs = np.concatenate([[0], np.cumsum(a)])
    return (cs[k:] - cs[:-k]) / k


def pontuar(tipo, F, k):
    rms, rel, din = F
    if tipo == "engracado":  # explosões de volume repentinas (risada, gritos)
        return _wm(np.clip(rel - 1, 0, 3) * np.clip(din, 0, 3), k)
    if tipo == "tenso":      # volume alto sustentado e crescendo
        a = np.clip(rel - 1, 0, 3)
        base, k3 = _wm(a, k), k // 3
        if k3 >= 1 and len(a) >= 3 * k3:
            w3, m = _wm(a, k3), len(base)
            return base + 0.5 * np.clip(w3[2 * k3: 2 * k3 + m] - w3[:m], 0, None)
        return base
    if tipo == "informativo":  # fala contínua e estável
        pos = rms[rms > 0]
        voz = (rms > 0.3 * (np.median(pos) if len(pos) else 0)).astype(np.float32)
        return _wm(voz * np.exp(-np.abs(rel - 1) * 2), k)
    return _wm(rms, k)  # geral


def candidatos(score, k, K):
    s = score.astype(np.float64).copy()
    out = []
    for _ in range(K):
        i = int(np.argmax(s))
        if not np.isfinite(s[i]) or s[i] <= 0:
            break
        out.append((i, float(s[i])))
        s[max(0, i - k // 2): i + k // 2 + 1] = -np.inf
    return out


def _norm(x):
    x = np.asarray(x, dtype=np.float64)
    return (x - x.min()) / (x.max() - x.min()) if len(x) and x.max() > x.min() else np.full(len(x), 0.5)


def _sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if unicodedata.category(c) != "Mn")


def pontuar_texto(tipo, txt, dur):
    t = _sem_acento(txt)
    w = max(1, len(t.split()))
    dens = len(re.findall(LEX[tipo], t)) / w * 10
    ritmo = w / max(1, dur)
    return dens + ritmo * (0.5 if tipo == "informativo" else 0.3 if tipo == "tenso" else 0)


def tem_whisper():
    return importlib.util.find_spec("faster_whisper") is not None


def _modelo():
    global _WHISPER
    try:
        from faster_whisper import WhisperModel
        if _WHISPER is None:
            _WHISPER = WhisperModel("base", device="cpu", compute_type="int8")
        return _WHISPER
    except Exception:
        return None


def transcrever(alvo):
    """alvo: caminho do arquivo ou array float32 de 16 kHz."""
    m = _modelo()
    if m is None:
        return ""
    try:
        segs, _ = m.transcribe(alvo if not isinstance(alvo, Path) else str(alvo), vad_filter=True)
        return " ".join(s.text.strip() for s in segs).strip()
    except Exception:
        return ""


def trecho_audio(wav, s, dur):
    with wave.open(str(wav)) as w:
        sr = w.getframerate()
        w.setpos(min(int(s * sr), w.getnframes()))
        b = w.readframes(int(dur * sr))
    return np.frombuffer(b, dtype=np.int16).astype(np.float32) / 32768


def escolher(tipo, F, wav, n, dur, a, b, usar_txt):
    """Devolve [(início_em_segundos, texto)] do melhor para o pior (candidatos podem se sobrepor)."""
    k = int(dur)
    sc = pontuar(tipo, [x[a:b] for x in F], k)
    cand = candidatos(sc, k, min(24, max(n * 3, n + 3)))
    if not cand:
        return []
    textos = {}
    if usar_txt and tipo != "geral":
        for j, (i, _) in enumerate(cand, 1):
            _et(f"Ouvindo candidatos ({TIPOS[tipo]}): {j} de {len(cand)}", 30 + int(10 * j / len(cand)))
            textos[i] = transcrever(trecho_audio(wav, a + i, k))
    an = _norm([c[1] for c in cand])
    if textos:
        tn = _norm([pontuar_texto(tipo, textos[c[0]], k) for c in cand])
        w = 0.7 if tipo == "informativo" else 0.5
        final = (1 - w) * an + w * tn
    else:
        final = an
    return [(a + cand[j][0], textos.get(cand[j][0], "")) for j in np.argsort(-final)]


# ---------------- detecção automática da webcam ----------------
def tem_opencv():
    return importlib.util.find_spec("cv2") is not None


def _pico(perf, a, b, k=2.2, minimo=5.0):
    """Posição do maior pico do perfil de bordas em [a, b); None se não houver borda marcante."""
    a, b = max(0, int(a)), min(len(perf), int(b))
    if b - a < 3:
        return None
    suave = np.convolve(perf, np.ones(3) / 3, mode="same")
    i = a + int(np.argmax(suave[a:b]))
    return i if suave[i] > max(minimo, k * float(np.mean(suave))) else None


def _cascatas(perfil=False):
    import cv2
    caminho = getattr(getattr(cv2, "data", None), "haarcascades", "")
    nomes = ("haarcascade_frontalface_alt2.xml", "haarcascade_frontalface_default.xml")
    if perfil:
        nomes += ("haarcascade_profileface.xml",)
    return [cv2.CascadeClassifier(caminho + n) for n in nomes]


def _detectar(g, cascs, relaxado, min_lado, espelho=False):
    """Rostos (x, y, w, h) de um quadro em tons de cinza; para na primeira cascata que achar."""
    import cv2
    eq = cv2.equalizeHist(g)
    esc, viz = (1.05, 3) if relaxado else (1.1, 5)
    for c in cascs:
        if c.empty():
            continue
        r = c.detectMultiScale(eq, esc, viz, minSize=(min_lado, min_lado))
        if len(r):
            return [tuple(int(v) for v in x) for x in r]
        if espelho:  # perfil virado para o outro lado
            r = c.detectMultiScale(cv2.flip(eq, 1), esc, viz, minSize=(min_lado, min_lado))
            if len(r):
                return [tuple(int(v) for v in x) for x in r]
    return []


def _rostos_quadros(gs, W):
    """Rostos achados em cada quadro: lista (um item por quadro) de [(x, y, w, h)]."""
    cascs = _cascatas()
    return [_detectar(g, cascs, False, max(20, W // 40)) for g in gs]


def _rostos(gs, W):
    """Todos os rostos de todos os quadros, numa lista só (cascata Haar do OpenCV)."""
    return [r for fs in _rostos_quadros(gs, W) for r in fs]


def _tem_rosto_em(g, ret, cascs):
    """Procura um rosto (busca mais sensível, inclui perfil) só dentro de ret=(x0, y0, x1, y1) em pixels."""
    import cv2
    H, W = g.shape
    x0, y0, x1, y1 = ret
    mx, my = 0.15 * (x1 - x0), 0.15 * (y1 - y0)
    x0, y0, x1, y1 = int(max(0, x0 - mx)), int(max(0, y0 - my)), int(min(W, x1 + mx)), int(min(H, y1 + my))
    rec = g[y0:y1, x0:x1]
    if rec.shape[0] < 12 or rec.shape[1] < 12:
        return False
    f = max(1.0, 320 / rec.shape[1])
    if f > 1.0:
        rec = cv2.resize(rec, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    return bool(_detectar(rec, cascs, True, max(24, rec.shape[1] // 8), espelho=True))


def achar_webcam(imgs):
    """Recebe quadros (BGR, cv2) do mesmo vídeo e devolve {x,y,w,h} em frações (0-1) da webcam, ou None.
    1) acha o rosto que fica parado na mesma posição em vários quadros; 2) estica o retângulo até as
    bordas retas da moldura (bordas que se repetem em todos os quadros) ou até a borda do vídeo."""
    import cv2
    if not imgs:
        return None
    H0, W0 = imgs[0].shape[:2]
    f = 960 / W0 if W0 > 960 else 1.0
    gs = [cv2.cvtColor(cv2.resize(i, None, fx=f, fy=f) if f != 1.0 else i, cv2.COLOR_BGR2GRAY) for i in imgs]
    H, W = gs[0].shape
    faces = _rostos(gs, W)
    if not faces:
        return None
    # agrupa rostos que se repetem no mesmo lugar (a webcam é fixa; rostos do jogo se mexem)
    grupos = []
    for (x, y, w, h) in faces:
        cx, cy = x + w / 2, y + h / 2
        for gr in grupos:
            if abs(cx - gr["cx"]) < 0.6 * gr["w"] and abs(cy - gr["cy"]) < 0.6 * gr["w"] and 0.6 < w / gr["w"] < 1.6:
                gr["n"] += 1
                gr["l"].append((x, y, w, h))
                break
        else:
            grupos.append({"cx": cx, "cy": cy, "w": w, "n": 1, "l": [(x, y, w, h)]})
    minimo = 1 if len(gs) < 3 else max(2, int(len(gs) * 0.3))
    grupos = [g for g in grupos if g["n"] >= minimo]
    if not grupos:
        return None
    gr = max(grupos, key=lambda g: (g["n"], g["w"]))
    fx, fy, fw, fh = [int(np.median([r[i] for r in gr["l"]])) for i in range(4)]

    x0, y0, x1, y1 = _moldura(gs, fx, fy, fw, fh)
    return {"x": round(x0 / W, 4), "y": round(y0 / H, 4),
            "w": round((x1 - x0) / W, 4), "h": round((y1 - y0) / H, 4)}


def _moldura(gs, fx, fy, fw, fh):
    """Estica o retângulo ao redor do rosto (fx, fy, fw, fh) até as bordas retas da moldura da webcam.
    Devolve (x0, y0, x1, y1) em pixels dos quadros gs."""
    import cv2
    H, W = gs[0].shape
    # mapa de bordas que persistem entre os quadros
    gx = np.mean([np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)) for g in gs], axis=0)
    gy = np.mean([np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) for g in gs], axis=0)
    cols = gx[max(0, fy):min(H, fy + fh), :].mean(axis=0)
    lins = gy[:, max(0, fx):min(W, fx + fw)].mean(axis=1)

    def lado(perf, face_ini, face_fim, tam):
        """(início, fim) do retângulo ao longo de um eixo. Webcam colada na borda do vídeo vai até a borda."""
        t = face_fim - face_ini
        if face_ini < 1.3 * t:
            ini = 0
        else:
            ini = _pico(perf, face_ini - 2.2 * t, face_ini - 0.15 * t)
            if ini is None:
                ini = face_ini - 0.9 * t
        if tam - face_fim < 1.3 * t:
            fim = tam
        else:
            fim = _pico(perf, face_fim + 0.15 * t, face_fim + 2.2 * t)
            if fim is None:
                fim = face_fim + 0.9 * t
        return ini, fim

    x0, x1 = lado(cols, fx, fx + fw, W)
    y0, y1 = lado(lins, fy, fy + fh, H)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(W, x1), min(H, y1)
    # trava de segurança: webcam gigante provavelmente é engano; volta para a área ao redor do rosto
    if (x1 - x0) > 0.55 * W or (y1 - y0) > 0.7 * H:
        x0, x1 = max(0, fx - 0.8 * fw), min(W, fx + 1.8 * fw)
        y0, y1 = max(0, fy - 0.6 * fh), min(H, fy + 1.8 * fh)
    return x0, y0, x1, y1


def detectar_webcam(video, a_cada=5, ini=0):
    """Tira alguns quadros do vídeo e procura a webcam. Devolve {x,y,w,h} ou None."""
    if not tem_opencv():
        return None
    import cv2
    pref = TMP / f"det-{abs(hash(str(video)))}-{int(time.time())}"
    try:
        run([ffmpeg(), "-y", "-i", str(video), "-vf", f"fps={1 / a_cada:g},scale=960:-2", "-frames:v", "10",
             "-q:v", "3", f"{pref}-%02d.jpg"])
        imgs = [cv2.imread(str(f)) for f in sorted(TMP.glob(pref.name + "-*.jpg"))]
        return achar_webcam([i for i in imgs if i is not None])
    except Exception:
        return None
    finally:
        for f in TMP.glob(pref.name + "-*.jpg"):
            f.unlink(missing_ok=True)


# ---------------- webcam que muda ao longo do corte ----------------
FPS_CENAS = 1.0        # quadros analisados por segundo
ROSTO_GRANDE = 0.26    # rosto com altura >= 26% da altura do vídeo = cena só com a webcam (tela cheia)
FOLGA_CAM = 6          # segundos que a webcam pode "piscar" (olhar pro lado, rosto não achado) sem contar como sumida
FOLGA_SO_CAM = 4       # idem para a cena só com a webcam
SEG_MIN = 2            # menor trecho (em quadros/segundos) que vira troca de layout; menores são absorvidos


def _runs(rot):
    """[[rotulo, inicio, tamanho]] de trechos consecutivos com o mesmo rótulo."""
    runs = []
    for i, r in enumerate(rot):
        if runs and runs[-1][0] == r:
            runs[-1][2] += 1
        else:
            runs.append([r, i, 1])
    return runs


def _preencher(idx, folga, n):
    """Completa buracos de até `folga` quadros entre dois quadros do conjunto idx."""
    out, ord_ = set(idx), sorted(idx)
    for a, b in zip(ord_, ord_[1:]):
        if 1 < b - a <= folga + 1:
            out.update(range(a + 1, b))
    return out


def _cenas(gs, conhecidas=()):
    """Decide, quadro a quadro, o que aparece no vídeo e devolve (segmentos, cams_achadas).
    segmento = (ini_s, fim_s ou None, modo, dado):
      'cam'  -> webcam + gameplay (dado = {x,y,w,h} da webcam, em frações);
      'jogo' -> sem webcam, gameplay em tela cheia (dado = None);
      'so'   -> só a webcam em tela cheia (dado = {'cx': centro do rosto, em fração da largura})."""
    n = len(gs)
    H, W = gs[0].shape
    rostos = _rostos_quadros(gs, W)
    grandes = [[r for r in fs if r[3] >= ROSTO_GRANDE * H] for fs in rostos]
    pequenos = [[r for r in fs if r[3] < ROSTO_GRANDE * H] for fs in rostos]
    minimo = 2 if n < 20 else 3

    # 1) rostos pequenos que se repetem no mesmo lugar = webcam (rostos do jogo se mexem)
    grupos = []
    for i, fs in enumerate(pequenos):
        for (x, y, w, h) in fs:
            cx, cy = x + w / 2, y + h / 2
            for gr in grupos:
                if abs(cx - gr["cx"]) < 0.6 * gr["w"] and abs(cy - gr["cy"]) < 0.6 * gr["w"] and 0.6 < w / gr["w"] < 1.6:
                    gr["l"].append((i, x, y, w, h))
                    break
            else:
                grupos.append({"cx": cx, "cy": cy, "w": w, "l": [(i, x, y, w, h)]})
    cams = []  # {"ret": (x0,y0,x1,y1) px, "fr": set(quadros)}
    for gr in grupos:
        fr = {m[0] for m in gr["l"]}
        if len(fr) < minimo:
            continue
        fx, fy, fw, fh = [int(np.median([m[k] for m in gr["l"]])) for k in (1, 2, 3, 4)]
        sub = [gs[i] for i in sorted(fr)[:: max(1, len(fr) // 12)]]
        ret = _moldura(sub, fx, fy, fw, fh)
        if (ret[2] - ret[0]) * (ret[3] - ret[1]) > 0.5 * W * H:  # moldura quase do tamanho do vídeo = cena só webcam
            continue
        cams.append({"ret": ret, "fr": fr})
    # 2) posições onde a webcam estava nos cortes anteriores (a webcam pode não ter sido achada aqui)
    cascs_p = _cascatas(perfil=True)
    for c in conhecidas:
        ret = (c["x"] * W, c["y"] * H, (c["x"] + c["w"]) * W, (c["y"] + c["h"]) * H)
        cx, cy = (ret[0] + ret[2]) / 2, (ret[1] + ret[3]) / 2
        if any(a["ret"][0] <= cx <= a["ret"][2] and a["ret"][1] <= cy <= a["ret"][3] for a in cams):
            continue
        fr = {i for i in range(n) if _tem_rosto_em(gs[i], ret, cascs_p)}
        if len(fr) >= minimo:
            cams.append({"ret": ret, "fr": fr})
    # uma webcam por vez: grupos que aparecem junto com um maior são rostos do jogo (HUD, personagem...)
    cams.sort(key=lambda c: -len(c["fr"]))
    aceitas, usados = [], set()
    for c in cams:
        if len(c["fr"] & usados) <= 0.3 * len(c["fr"]):
            aceitas.append(c)
            usados |= c["fr"]
    # 3) completa quadros em que o rosto não foi achado, mas a webcam provavelmente continua lá
    for c in aceitas:
        ord_ = sorted(c["fr"])
        perto = lambda i: any(abs(i - j) <= 4 for j in ord_)
        for i in range(ord_[0], ord_[-1] + 1):
            if i not in c["fr"] and perto(i) and _tem_rosto_em(gs[i], c["ret"], cascs_p):
                c["fr"].add(i)
        c["fr"] = _preencher(c["fr"], FOLGA_CAM, n)

    # 4) rótulo de cada quadro: None = só gameplay; ("cam", k); ("so",)
    rot = [None] * n
    so = _preencher({i for i in range(n) if grandes[i]}, FOLGA_SO_CAM, n)
    for i in so:
        rot[i] = ("so",)
    for k, c in enumerate(aceitas):
        for i in c["fr"]:
            if 0 <= i < n:
                rot[i] = ("cam", k)

    # 5) trechos curtos demais (piscadas) são absorvidos pelo vizinho maior
    runs = _runs(rot)
    while len(runs) > 1:
        k = next((k for k, r in enumerate(runs) if r[2] < SEG_MIN), None)
        if k is None:
            break
        j = max((j for j in (k - 1, k + 1) if 0 <= j < len(runs)), key=lambda j: runs[j][2])
        for i in range(runs[k][1], runs[k][1] + runs[k][2]):
            rot[i] = runs[j][0]
        runs = _runs(rot)

    # 6) monta os segmentos (a troca acontece no meio entre dois quadros)
    dt = 1.0 / FPS_CENAS
    segs = []
    for r, ini, tam in runs:
        t0 = 0.0 if ini == 0 else (ini - 0.5) * dt
        t1 = None if ini + tam >= n else (ini + tam - 0.5) * dt
        if r is None:
            segs.append((t0, t1, "jogo", None))
        elif r[0] == "cam":
            x0, y0, x1, y1 = aceitas[r[1]]["ret"]
            segs.append((t0, t1, "cam", {"x": round(x0 / W, 4), "y": round(y0 / H, 4),
                                         "w": round((x1 - x0) / W, 4), "h": round((y1 - y0) / H, 4)}))
        else:
            cs = [(f[0] + f[2] / 2) / W for i in range(ini, ini + tam) for f in grandes[i]]
            cs = cs or [(f[0] + f[2] / 2) / W for fs in grandes for f in fs] or [0.5]
            segs.append((t0, t1, "so", {"cx": round(float(np.median(cs)), 4)}))
    achadas = [{"x": round(c["ret"][0] / W, 4), "y": round(c["ret"][1] / H, 4),
                "w": round((c["ret"][2] - c["ret"][0]) / W, 4), "h": round((c["ret"][3] - c["ret"][1]) / H, 4)}
               for c in aceitas]
    return segs, achadas


def detectar_cenas(video, conhecidas=()):
    """Olha o corte inteiro (1 quadro por segundo) e devolve (segmentos, cams_achadas), ou None se não der."""
    if not tem_opencv():
        return None
    import cv2
    pref = TMP / f"cenas-{abs(hash(str(video)))}-{int(time.time())}"
    try:
        run([ffmpeg(), "-y", "-i", str(video), "-vf", f"fps={FPS_CENAS:g},scale=960:-2", "-q:v", "3",
             f"{pref}-%04d.jpg"])
        gs = []
        for f in sorted(TMP.glob(pref.name + "-*.jpg")):
            g = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
            if g is None and gs:
                g = gs[-1]
            if g is not None:
                gs.append(g)
        return _cenas(gs, conhecidas) if gs else None
    except Exception:
        return None
    finally:
        for f in TMP.glob(pref.name + "-*.jpg"):
            f.unlink(missing_ok=True)


def descrever_cenas(segs):
    nome = {"cam": "webcam + gameplay", "jogo": "só gameplay", "so": "só webcam"}
    return " → ".join(f"{hms(a)[3:]} {nome[m]}" for a, _, m, _ in segs)


def _lembrar(lista, cam):
    """Guarda posições de webcam já vistas (sem repetir posições parecidas)."""
    if not any(abs(c["x"] - cam["x"]) < 0.05 and abs(c["y"] - cam["y"]) < 0.05 for c in lista):
        lista.append(cam)
        del lista[:-4]


# ---------------- formatos (layouts) ----------------
def _cadeia(layout, cam, jogo, ent="0:v", sai="v", p=""):
    """Cadeia do ffmpeg de um layout. ent/sai = rótulos de entrada e saída; p = prefixo dos rótulos internos
    (permite usar vários layouts no mesmo filtro)."""
    if layout == "streamer":
        x, y, w, h = cam["x"], cam["y"], cam["w"], cam["h"]
        if jogo == "preencher":
            return (f"[{ent}]split=2[{p}c][{p}g];"
                    f"[{p}c]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=1080:700:force_original_aspect_ratio=increase,crop=1080:700[{p}cam];"
                    f"[{p}g]scale=1080:1220:force_original_aspect_ratio=increase,crop=1080:1220[{p}game];"
                    f"[{p}cam][{p}game]vstack=inputs=2,setsar=1[{sai}]")
        return (f"[{ent}]split=3[{p}c][{p}g1][{p}g2];"
                f"[{p}c]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=1080:700:force_original_aspect_ratio=increase,crop=1080:700[{p}cam];"
                f"[{p}g1]scale=1080:1220:force_original_aspect_ratio=increase,crop=1080:1220,boxblur=30:5[{p}gbg];"
                f"[{p}g2]scale=1080:-2[{p}gfg];[{p}gbg][{p}gfg]overlay=(W-w)/2:(H-h)/2[{p}game];"
                f"[{p}cam][{p}game]vstack=inputs=2,setsar=1[{sai}]")
    if layout == "podcast_duo":
        return (f"[{ent}]split=2[{p}l][{p}r];"
                f"[{p}l]crop=iw/2:ih:0:0,scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960[{p}a];"
                f"[{p}r]crop=iw/2:ih:iw/2:0,scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960[{p}b];"
                f"[{p}a][{p}b]vstack=inputs=2,setsar=1[{sai}]")
    if layout == "podcast_solo":
        return (f"[{ent}]crop=trunc(ih*9/16/2)*2:ih:(iw-trunc(ih*9/16/2)*2)/2:0,scale=1080:1920,setsar=1[{sai}]")
    return (f"[{ent}]split=2[{p}a][{p}b];"
            f"[{p}a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5[{p}bg];"
            f"[{p}b]scale=1080:-2[{p}fg];[{p}bg][{p}fg]overlay=(W-w)/2:(H-h)/2,setsar=1[{sai}]")


def filtro_layout(layout, cam, jogo):
    return _cadeia(layout, cam, jogo)


def _cadeia_modo(modo, dado, jogo, ent, sai, p):
    if modo == "cam":      # webcam em cima + gameplay embaixo
        return _cadeia("streamer", dado, jogo, ent, sai, p)
    if modo == "so":       # só a webcam: tela cheia, centralizada no rosto
        cx = round(dado["cx"], 4)
        return (f"[{ent}]crop=w=trunc(ih*9/16/2)*2:h=ih:x='min(max(0,iw*{cx}-ow/2),iw-ow)':y=0,"
                f"scale=1080:1920,setsar=1[{sai}]")
    if jogo == "preencher":  # sem webcam: gameplay ocupando a tela toda (corta as laterais)
        return f"[{ent}]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1[{sai}]"
    return _cadeia("padrao", None, jogo, ent, sai, p)  # sem webcam: gameplay inteira com fundo desfocado


def filtro_cenas(segs, jogo):
    """Um layout diferente para cada trecho do corte, tudo num filtro só (o áudio segue direto)."""
    n = len(segs)
    if n == 1:
        return _cadeia_modo(segs[0][2], segs[0][3], jogo, "0:v", "v", "s0")
    g = [f"[0:v]split={n}" + "".join(f"[e{k}]" for k in range(n))]
    for k, (ini, fim, modo, dado) in enumerate(segs):
        corte = f"trim=start={ini:.3f}" + (f":end={fim:.3f}" if fim is not None else "")
        g.append(f"[e{k}]{corte},setpts=PTS-STARTPTS[t{k}]")
        g.append(_cadeia_modo(modo, dado, jogo, f"t{k}", f"o{k}", f"s{k}"))
    g.append("".join(f"[o{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=0[v]")
    return ";".join(g)


def vertical(src, dst, layout="padrao", cam=None, jogo="inteira", segs=None):
    cam = cam or {"x": 0.76, "y": 0.69, "w": 0.22, "h": 0.29}
    fc = filtro_cenas(segs, jogo) if segs else filtro_layout(layout, cam, jogo)
    r = run([ffmpeg(), "-y", "-i", str(src), "-filter_complex", fc,
             "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(dst)])
    if r.returncode != 0 or not Path(dst).exists():
        linhas = [l for l in r.stderr.splitlines() if l.strip()]
        raise Erro("Falha ao converter o corte com o ffmpeg." + (f" ({linhas[-1]})" if linhas else ""))


# ---------------- legenda queimada (palavra por palavra) ----------------
CORES = {"vermelho": "2020FF", "amarelo": "00E5FF", "verde": "50E050", "branco": "FFFFFF"}  # BGR p/ ASS
POS_LEG = {"meio": 1010, "baixo": 1340, "topo": 330}  # centro vertical da legenda em 1080x1920


def palavras(arq):
    """Transcreve o corte e devolve [(inicio, fim, palavra)]."""
    m = _modelo()
    if m is None:
        return []
    try:
        segs, _ = m.transcribe(str(arq), vad_filter=True, word_timestamps=True)
        return [(w.start, w.end, w.word.strip()) for s in segs for w in (s.words or []) if w.word.strip()]
    except Exception:
        return []


def _t(x):
    x = max(0.0, x)
    return f"{int(x // 3600)}:{int(x % 3600 // 60):02d}:{x % 60:05.2f}"


def gerar_ass(pals, dst, pos="baixo", cor="vermelho", por_grupo=3, tam=96):
    """Legenda estilo Shorts: caixa alta, branca com contorno preto, palavra falada em destaque."""
    hi = CORES.get(cor, CORES["vermelho"])
    y = POS_LEG.get(pos, POS_LEG["baixo"])
    cab = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n\n"
           "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
           "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
           f"Style: Leg,Impact,{tam},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,1,0,1,7,3,5,40,40,0,1\n\n"
           "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    linhas = []
    grupos = [pals[i:i + por_grupo] for i in range(0, len(pals), por_grupo)]
    for g in grupos:
        for k, (ini, fim, _) in enumerate(g):
            # cada palavra fica na tela até a próxima começar (sem piscar); a última segura um pouco
            nxt = g[k + 1][0] if k + 1 < len(g) else fim + 0.35
            txt = " ".join((f"{{\\c&H{hi}&}}{w.upper()}{{\\c&HFFFFFF&}}" if j == k else w.upper())
                            for j, (_, _, w) in enumerate(g))
            linhas.append(f"Dialogue: 0,{_t(ini)},{_t(max(nxt, ini + 0.08))},Leg,,0,0,0,,{{\\an5\\pos(540,{y})}}{txt}")
    Path(dst).write_text(cab + "\n".join(linhas) + "\n", "utf-8-sig")
    return bool(linhas)


def queimar_legenda(mp4, o):
    """Transcreve o corte pronto e grava a legenda dentro do vídeo. Devolve (ok, texto_completo)."""
    pals = palavras(mp4)
    if not pals:
        return False, ""
    ass = mp4.with_suffix(".ass")
    gerar_ass(pals, ass, o["leg_pos"], o["leg_cor"], o["leg_n"])
    tmp = mp4.with_name(mp4.stem + "-leg.mp4")
    # roda dentro da pasta do corte e usa caminho relativo: evita problemas de "C:\\" no filtro do ffmpeg
    r = subprocess.run([ffmpeg(), "-y", "-i", mp4.name, "-vf", f"ass={ass.name}", "-c:v", "libx264", "-preset", "veryfast",
                        "-crf", "21", "-c:a", "copy", "-movflags", "+faststart", tmp.name],
                       cwd=str(mp4.parent), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NOWIN)
    ass.unlink(missing_ok=True)
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        linhas = [l for l in r.stderr.splitlines() if l.strip()]
        raise Erro("Falha ao gravar a legenda no vídeo." + (f" ({linhas[-1]})" if linhas else ""))
    tmp.replace(mp4)
    return True, " ".join(w for _, _, w in pals)


# ---------------- título e descrição com créditos ----------------
EMOJI = {"geral": "🔥", "engracado": "😂", "tenso": "😱", "informativo": "📢"}
GANCHO = {"geral": "Momento INSANO", "engracado": "Isso foi hilário", "tenso": "Que momento tenso",
          "informativo": "Você precisa saber disso"}
TAGS_TIPO = {"geral": ["clips", "melhoresmomentos"], "engracado": ["engracado", "funny"],
             "tenso": ["tenso", "clutch"], "informativo": ["informativo", "novidades"]}
ENCHIMENTO = r"^(?:ent[aã]o|tipo|n[eé]|a[ií]|bom|ent[aã]o,|so|so que|mas|e|ah|uh|um|well|so|like|okay|ok)\b[,\s]*"


def _limpa_frase(f):
    f = re.sub(r"\s+", " ", f).strip(" -–,;:")
    for _ in range(2):
        f = re.sub(ENCHIMENTO, "", f, flags=re.I).strip()
    return f


def _corta(f, n=58):
    if len(f) <= n:
        return f
    c = f[:n].rsplit(" ", 1)[0].rstrip(",;:-– ")
    return (c or f[:n]) + "…"


def gerar_titulos(txt, tipo, canal, jogo=None, k=3):
    """Até k títulos curtos, do melhor para o pior, a partir da fala do corte."""
    emo = EMOJI.get(tipo, "🔥")
    frases = [_limpa_frase(f) for f in re.split(r"(?<=[.!?…])\s+|\n", txt or "")]
    cand = []
    for i, f in enumerate(frases):
        n = len(f.split())
        if n < 3 or n > 18:
            continue
        sc = 0.0
        sc += len(re.findall(LEX.get(tipo, LEX["engracado"]), _sem_acento(f))) * 2.0
        sc += 1.0 if f.endswith("!") else 0.6 if f.endswith("?") else 0
        sc += 1.0 - abs(n - 8) / 10          # prefere frases de ~8 palavras
        sc += 0.3 if i < 3 else 0           # o começo do corte costuma ter o gancho
        sc += 0.5 if f.isupper() else 0
        cand.append((sc, f))
    cand.sort(key=lambda c: -c[0])
    tits, vistos = [], set()
    for _, f in cand:
        f = f[0].upper() + f[1:]
        f = _corta(f.rstrip(".,;:"))
        if f.lower() in vistos:
            continue
        vistos.add(f.lower())
        tits.append(f"{emo} {f}")
        if len(tits) == k:
            break
    base = f"{canal} - {jogo}" if jogo else canal
    extras = [f"{emo} {GANCHO.get(tipo, 'Momento INSANO')} na live de {canal}",
              f"{emo} {_corta(base, 40)}: {GANCHO.get(tipo, 'Momento INSANO').lower()}",
              f"{emo} Olha o que rolou na live de {canal}"]
    for e in extras:
        if len(tits) >= k:
            break
        tits.append(e)
    return tits[:k]


def link_tempo(url, s):
    """Link da live já no minuto do corte (YouTube e Twitch); outras plataformas ficam como estão."""
    s = int(s)
    u = url.split("#")[0]
    if re.search(r"youtube\.com|youtu\.be", u):
        u = re.sub(r"[?&]t=[^&]*", "", u)
        return u + ("&" if "?" in u else "?") + f"t={s}s"
    if "twitch.tv/videos" in u:
        u = re.sub(r"[?&]t=[^&]*", "", u)
        return u + ("&" if "?" in u else "?") + f"t={s // 3600:02d}h{s % 3600 // 60:02d}m{s % 60:02d}s"
    return u


def _tag(t):
    t = re.sub(r"[^0-9A-Za-zÀ-ÿ]", "", unicodedata.normalize("NFC", t or ""))
    return t if 2 <= len(t) <= 30 else ""


def gerar_descricao(tit, tipo, canal, canal_url, plataforma, titulo_live, url, s, e, jogo=None, extras=()):
    tags = []
    for t in [canal, jogo, *TAGS_TIPO.get(tipo, []), "clips", "live", *extras]:
        t = _tag(t)
        if t and t.lower() not in [x.lower() for x in tags]:
            tags.append(t)
    linhas = [tit, "",
              f"🎮 Clipe da live de {canal}" + (f" ({plataforma})" if plataforma else ""),
              f"📺 Live completa: {link_tempo(url, s)}"]
    if canal_url:
        linhas.append(f"➕ Canal: {canal_url}")
    linhas += [f"⏱️ Trecho: {hms(s)} – {hms(e)}", f"📝 Live original: {titulo_live}", "",
               f"Todos os créditos para {canal}. Conteúdo original do streamer, apenas um recorte. "
               "Se quiser a remoção, é só avisar.", "",
               " ".join("#" + t for t in tags[:8])]
    return "\n".join(linhas)


# ---------------- trabalho principal ----------------
def _et(msg, pct):
    JOB["etapa"], JOB["pct"] = msg, pct


def _trabalho(url, o):
    falhas, wav, ultima_cam, cams_vistas = [], None, None, []
    n, dur = o["n"], o["dur"]
    try:
        _et("Lendo informações do vídeo", 3)
        info = json.loads(ytdlp(["-J", "--no-playlist", url], JOB))
        if info.get("live_status") in ("is_live", "is_upcoming"):
            raise Erro("A live ainda está no ar (ou não começou). Espere terminar para cortar.")
        vid, canal, titulo = info["id"], info.get("channel") or info.get("uploader") or "canal", info.get("title") or "live"
        canal_url = info.get("channel_url") or info.get("uploader_url") or ""
        plataforma = {"youtube": "YouTube", "twitch": "Twitch", "kick": "Kick"}.get(
            (info.get("extractor") or "").split(":")[0].lower(), info.get("extractor_key") or "")
        jogo = next(iter((info.get("categories") or [])), None) if plataforma != "YouTube" else None
        jogo = jogo or info.get("game") or None
        extras = [t for t in (info.get("tags") or []) if " " not in t][:2]
        total = int(info.get("duration") or 0)
        pasta = OUT / f"{slug(canal)}-{slug(titulo)}-{hashlib.sha1(vid.encode()).hexdigest()[:6]}"
        pasta.mkdir(parents=True, exist_ok=True)

        _et("Baixando o áudio para achar os melhores momentos", 8)
        wav = TMP / f"{vid}.wav"
        if not wav.exists():
            ytdlp(["--no-playlist", "-f", "bestaudio/best", "-x", "--audio-format", "wav",
                   "--postprocessor-args", "ffmpeg:-ac 1 -ar 16000",
                   "-o", str(TMP / f"{vid}.%(ext)s"), url], JOB)
        _et("Analisando o áudio", 25)
        sub, _ = analisar(wav)
        F = caracteristicas(sub)
        total = total or len(F[0])
        a = max(0, int(o["ini"]))
        b = min(len(F[0]), int(o["fim"]) if o["fim"] else len(F[0]))
        if b - a < dur:
            raise Erro("O trecho analisado é menor que a duração do corte.")

        usar_txt = tem_whisper()
        if not usar_txt and any(t in ("tenso", "engracado", "informativo") for t in o["tipos"]):
            JOB["aviso"] = ("A transcrição (faster-whisper) não está instalada: os momentos foram escolhidos só "
                            "pelo áudio, o que é menos preciso (principalmente no informativo).")
        escolhidos = []
        for tipo in o["tipos"]:
            achou = 0
            for s, txt in escolher(tipo, F, wav, n, dur, a, b, usar_txt):
                if all(abs(s - p[0]) >= dur for p in escolhidos):
                    escolhidos.append((s, tipo, txt))
                    achou += 1
                    if achou == n:
                        break
            if not achou:
                falhas.append(f"não achei momentos do tipo {TIPOS[tipo]}")
        if not escolhidos:
            raise Erro("Não encontrei momentos para cortar. " + " | ".join(falhas))
        escolhidos.sort()

        for idx, (s, tipo, txt) in enumerate(escolhidos, 1):
            e = min(s + dur, total) if total else s + dur
            base = f"corte-{idx:02d}-{tipo}_{hms(s, '')}-{hms(e, '')}"
            mp4, meta = pasta / f"{base}.mp4", pasta / f"{base}.json"
            _et(f"Cortando {idx} de {len(escolhidos)} ({hms(s)})", 45 + int(50 * (idx - 1) / len(escolhidos)))
            try:
                if meta.exists():
                    meta.unlink()  # apaga a marca de "pronto" antes de refazer
                raw = TMP / f"{vid}-{s}-{e}.mp4"
                ytdlp(["--no-playlist", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                       "--download-sections", f"*{hms(s)}-{hms(e)}", "--force-keyframes-at-cuts",
                       "--merge-output-format", "mp4", "-o", str(raw), url], JOB)
                if not raw.exists():
                    cand = list(TMP.glob(f"{raw.stem}*"))
                    if not cand:
                        raise Erro("O trecho não foi baixado.")
                    raw = cand[0]
                cam, segs = o["cam"], None
                if o["layout"] == "streamer" and o["cam_auto"]:
                    _et(f"Procurando a webcam ({idx} de {len(escolhidos)})", 45 + int(50 * (idx - 0.7) / len(escolhidos)))
                    if o["cam_dinamica"]:
                        res = detectar_cenas(raw, cams_vistas)
                        if res:
                            segs, achadas = res
                            for c in achadas:
                                _lembrar(cams_vistas, c)
                            if len(segs) > 1:
                                falhas.append(f"corte {idx}: o layout muda no meio ({descrever_cenas(segs)})")
                            elif segs[0][2] == "jogo":
                                falhas.append(f"corte {idx}: sem webcam nesse trecho, gameplay em tela cheia")
                    if segs is None:  # análise por cena indisponível: procura uma webcam só, como antes
                        achada = detectar_webcam(raw)
                        if achada:
                            cam = ultima_cam = achada
                        elif ultima_cam:
                            cam = ultima_cam
                        else:
                            falhas.append(f"corte {idx}: não achei a webcam, usei a posição marcada na tela")
                vertical(raw, mp4, o["layout"], cam, o["jogo"], segs)
                raw.unlink(missing_ok=True)
                legendado = False
                if o["legenda"]:
                    _et(f"Legendando {idx} de {len(escolhidos)}", 45 + int(50 * (idx - 0.4) / len(escolhidos)))
                    legendado, fala = queimar_legenda(mp4, o)
                    txt = txt or fala
                    if not legendado:
                        falhas.append(f"corte {idx}: sem fala detectada para legendar")
                if not txt and tipo == "geral":
                    txt = transcrever(mp4)
                tits = gerar_titulos(txt, tipo, canal, jogo)
                tit = tits[0]
                desc = gerar_descricao(tit, tipo, canal, canal_url, plataforma, titulo, url, s, e, jogo, extras)
                meta.write_text(json.dumps({
                    "arquivo": mp4.name, "pasta": pasta.name, "titulo": tit, "titulos": tits, "descricao": desc,
                    "tipo": tipo, "layout": o["layout"], "cenas": descrever_cenas(segs) if segs else "", "legendado": legendado, "legenda": f"{tit}\n\n{desc}",
                    "canal": canal, "inicio": hms(s), "fim": hms(e), "origem": url, "video_id": vid,
                    "idade": bool(JOB["login"]), "criado": time.time()}, ensure_ascii=False), "utf-8")
            except Exception as ex:
                falhas.append(f"corte {idx}: {ex}")
        if falhas:
            JOB["erro"] = "Avisos: " + " | ".join(falhas)
        _et("Pronto", 100)
    except Exception as ex:
        JOB["erro"] = str(ex)
    finally:
        if wav:
            wav.unlink(missing_ok=True)
        for f in TMP.glob("*"):
            if f.suffix in (".part", ".ytdl") or (f.name.endswith(".mp4") and not f.name.startswith("previa-")):
                f.unlink(missing_ok=True)
        JOB["ativo"] = False


def _fr(v, padrao):
    try:
        return max(0.0, min(1.0, float(v)))
    except Exception:
        return padrao


def iniciar(url, d):
    if not re.match(r"^https?://", url or ""):
        raise Erro("Cole um link válido (começa com http).")
    cam = d.get("cam") or {}
    c = {"x": _fr(cam.get("x"), 0.76), "y": _fr(cam.get("y"), 0.69),
         "w": max(0.05, _fr(cam.get("w"), 0.22)), "h": max(0.05, _fr(cam.get("h"), 0.29))}
    c["x"], c["y"] = min(c["x"], 1 - c["w"]), min(c["y"], 1 - c["h"])
    tipos = [t for t in (d.get("tipos") or ["geral"]) if t in TIPOS] or ["geral"]
    o = {"n": max(1, min(int(d.get("n", 5)), 20)), "dur": max(10, min(int(d.get("dur", 45)), 180)),
         "ini": int(d.get("ini") or 0), "fim": int(d.get("fim") or 0), "tipos": list(dict.fromkeys(tipos)),
         "layout": d.get("layout") if d.get("layout") in LAYOUTS else "padrao", "cam": c,
         "jogo": "preencher" if d.get("jogo") == "preencher" else "inteira",
         "cam_auto": d.get("cam_auto", True) is not False,
         "cam_dinamica": d.get("cam_dinamica", True) is not False,
         "legenda": bool(d.get("legenda", True)),
         "leg_pos": d.get("leg_pos") if d.get("leg_pos") in POS_LEG else "baixo",
         "leg_cor": d.get("leg_cor") if d.get("leg_cor") in CORES else "vermelho",
         "leg_n": max(1, min(int(d.get("leg_n") or 3), 5))}
    if o["layout"] == "streamer" and o["cam_auto"] and not tem_opencv():
        raise Erro("A detecção automática da webcam precisa do OpenCV. Rode o instalador de novo ou escolha "
                   "\"Manual\" na webcam.")
    if o["legenda"] and not tem_whisper():
        raise Erro("Para legendar é preciso a transcrição (faster-whisper). Rode o instalador de novo ou "
                   "desmarque \"Legendar\".")
    with LOCK:
        if JOB["ativo"]:
            raise Erro("Já existe um trabalho em andamento.")
        JOB.update(ativo=True, etapa="Começando", pct=0, erro=None, aviso=None, login=False)
    threading.Thread(target=_trabalho, args=(url, o), daemon=True).start()


def previa(url, minuto):
    """Baixa 3 s do vídeo e devolve um quadro (jpg) para posicionar a webcam."""
    if JOB["ativo"]:
        raise Erro("Espere o trabalho terminar para gerar a prévia.")
    if not re.match(r"^https?://", url or ""):
        raise Erro("Cole o link do vídeo primeiro.")
    for f in TMP.glob("previa-*"):
        f.unlink(missing_ok=True)
    s, tag = max(0, int(float(minuto or 0) * 60)), int(time.time())
    raw, jpg = TMP / f"previa-{tag}.mp4", TMP / f"previa-{tag}.jpg"
    ytdlp(["--no-playlist", "-f", "b[height<=720]/bv*[height<=720]+ba/b", "--download-sections",
           f"*{hms(s)}-{hms(s + 3)}", "--merge-output-format", "mp4", "-o", str(raw), url], {})
    if not raw.exists():
        cand = list(TMP.glob(f"previa-{tag}*.mp4"))
        if not cand:
            raise Erro("Não consegui baixar o trecho da prévia (a live pode ainda estar no ar).")
        raw = cand[0]
    run([ffmpeg(), "-y", "-i", str(raw), "-frames:v", "1", "-q:v", "3", str(jpg)])
    cam = detectar_webcam(raw, a_cada=0.5)
    raw.unlink(missing_ok=True)
    if not jpg.exists():
        raise Erro("Não consegui extrair o quadro da prévia.")
    return jpg.name, cam


def cortes():
    res = []
    for j in OUT.glob("*/*.json"):
        try:
            m = json.loads(j.read_text("utf-8"))
        except Exception:
            continue
        if j.with_suffix(".mp4").exists():
            m["url"] = f"/cortes/{quote(j.parent.name)}/{quote(m['arquivo'])}"
            res.append(m)
    return sorted(res, key=lambda m: m.get("criado", 0), reverse=True)


def salvar_cookies(txt):
    linhas = ["# Netscape HTTP Cookie File"]
    for l in txt.splitlines():
        campos = l.strip().replace("#HttpOnly_", "", 1).split("\t")
        if len(campos) >= 7 and ("youtube.com" in campos[0] or "google.com" in campos[0]):
            linhas.append(l.strip())
    if len(linhas) == 1:
        raise Erro("Não achei cookies do YouTube nesse arquivo.")
    COOKIES.write_text("\n".join(linhas) + "\n", "utf-8")


def remover_cookies():
    if JOB["ativo"]:
        raise Erro("Espere o trabalho terminar para remover a conta.")
    COOKIES.unlink(missing_ok=True)


def buscar(termo, so_lives=True):
    termo = (termo or "").strip()
    if not termo:
        raise Erro("Digite o que você quer procurar.")
    if so_lives and "live" not in termo.lower():
        termo += " live"
    out = ytdlp(["--flat-playlist", "--dump-json", f"ytsearchdate15:{termo}"])
    itens = []
    for l in out.splitlines():
        try:
            j = json.loads(l)
        except Exception:
            continue
        itens.append({"titulo": j.get("title"), "canal": j.get("channel") or j.get("uploader"),
                      "url": j.get("url") or j.get("webpage_url"), "status": j.get("live_status")})
    return itens
