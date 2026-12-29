"""BI Piaseg — servidor (local e web).

Login com o mesmo usuário/senha do Portal do Franqueado (piaseg_usuarios em get_data.php, senha em sha256).
Cada login só recebe os dados do(s) próprio(s) franqueado(s); gestores (admins) escolhem qualquer um.
Na campanha, o franqueado vê só a própria posição no ranking — nenhum número de outro franqueado sai do servidor.

Local:  python3 server.py            -> http://localhost:8020
Web:    PORT, DATA_DIR, SECRET_KEY, BI_VINCULOS_JSON, GOOGLE_SERVICE_ACCOUNT_JSON (Render)
"""

import base64
import sqlite3
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.request
from collections import defaultdict, deque

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import atualizador
from build_data import carregar_vinculos

BASE = os.path.dirname(os.path.abspath(__file__))
PORTAL_DATA_URL = os.environ.get("PORTAL_DATA_URL", "https://www.piaseg.com.br/get_data.php")
PORTA = int(os.environ.get("PORT") or os.environ.get("BI_PORTA") or "8020")
NA_WEB = bool(os.environ.get("PORT"))
SECRET_KEY = (os.environ.get("SECRET_KEY") or secrets.token_hex(32)).encode()
SESSAO_HORAS = 12
TODOS = "__TODOS__"
TREINAMENTO = "__TREINAMENTO__"  # unidade fictícia p/ ensinar; só o gestor abre (2026-10-15), nunca somada às reais
# media_rede_repasses NÃO vai para o franqueado (pedido de 2026-10-14: ele compara só com a própria média)
COMUM = ("gerado_em", "atualizado", "fontes", "meta_minima_campanha", "meses_campanha", "trimestres_campanha", "campanha_anos",
         "posicao_repasses")

app = FastAPI(title="BI Piaseg", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def cabecalhos_seguranca(request: Request, call_next):
    r = await call_next(request)
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    if NA_WEB:
        r.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/api/"):
        r.headers["Cache-Control"] = "no-store"
    return r


# ------------------------------------------------------------------ dados (com cache pela data do arquivo)

_cache = {"mtime": None, "dados": None}


def dados():
    try:
        mt = os.path.getmtime(atualizador.ARQ_DADOS)
    except OSError:
        raise HTTPException(503, "Os dados do BI estão sendo carregados pela primeira vez. Tente novamente em alguns minutos.")
    if _cache["mtime"] != mt:
        with open(atualizador.ARQ_DADOS, encoding="utf-8") as fh:
            _cache.update(dados=json.load(fh), mtime=mt)
    return _cache["dados"]


# ------------------------------------------------------------------ login

ARQ_USUARIOS = os.path.join(atualizador.DATA_DIR, "usuarios_portal.json")   # última lista boa de logins do Portal


def _guardar_usuarios(lista):
    """Cópia só do necessário para o login (usuário, nome e senha já codificada), legível só pelo servidor."""
    novo = f"{ARQ_USUARIOS}.{secrets.token_hex(4)}.tmp"
    try:
        copia = [{k: u.get(k) for k in ("u", "h", "nome")} for u in lista]
        with os.fdopen(os.open(novo, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
            json.dump(copia, fh, ensure_ascii=False)
        os.replace(novo, ARQ_USUARIOS)
    except Exception as e:
        print("AVISO: não foi possível guardar a cópia dos logins do Portal:", type(e).__name__)


def usuarios_portal():
    """Logins do Portal. Se o site estiver fora do ar, usa a última cópia boa; sem cópia, devolve None."""
    req = urllib.request.Request(PORTAL_DATA_URL, headers={"User-Agent": "piaseg-bi"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            lista = json.load(r).get("piaseg_usuarios")
        if not isinstance(lista, list) or not any(isinstance(u, dict) and u.get("u") and u.get("h") for u in lista):
            raise ValueError("lista de logins vazia")
        lista = [u for u in lista if isinstance(u, dict)]
        _guardar_usuarios(lista)
        return lista
    except Exception as e:
        print("AVISO: Portal indisponível para login:", type(e).__name__)
    try:
        with open(ARQ_USUARIOS, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


# Acesso de emergência do gestor: senha própria do BI, que não depende do Portal (PBKDF2).
# BI_EMERGENCIA_JSON = {"admin": {"sal": "...", "hash": "..."}}  (só vale para quem é gestor em BI_VINCULOS_JSON)

def senha_emergencia_ok(usuario, senha):
    try:
        u = json.loads(os.environ.get("BI_EMERGENCIA_JSON") or "{}").get(usuario)
        if not u or usuario not in [a.lower() for a in carregar_vinculos()["admins"]]:
            return None
        h = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(u["sal"]), 200_000).hex()
        return {"nome": u.get("nome") or "Admin"} if hmac.compare_digest(h, u["hash"]) else None
    except Exception:
        return None


# ------------------------------------------------------------------ painéis privados (Clessio)
# BI_PRIVADOS_JSON = {"unidades": {"CLESSIO": ["clessio@piaseg.com.br", "clessio"]},
#                     "usuarios": {"clessio": {"nome": "...", "sal": "...", "hash": "..."}}}   (senha própria, PBKDF2)
# Quem entra por um desses logins vê SÓ o painel privado; o admin NÃO vê (nem no seletor, nem por URL, nem nos acessos).

def privados_cfg():
    try:
        return json.loads(os.environ.get("BI_PRIVADOS_JSON") or "{}")
    except Exception:
        return {}


def unidades_privadas_de(usuario):
    return sorted(u for u, logins in (privados_cfg().get("unidades") or {}).items() if usuario in [l.lower() for l in logins])


def senha_privada_ok(usuario, senha):
    u = (privados_cfg().get("usuarios") or {}).get(usuario)
    if not u:
        return None
    h = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(u["sal"]), 200_000).hex()
    return u if hmac.compare_digest(h, u["hash"]) else None


def perfil(usuario, nome):
    privadas = unidades_privadas_de(usuario)
    if privadas:
        return {"usuario": usuario, "nome": nome, "admin": False, "franqueados": privadas, "privado": True}
    cfg = carregar_vinculos()
    admin = usuario in [a.lower() for a in cfg["admins"]]
    meus = sorted(f for f, logins in cfg["vinculos"].items() if usuario in [l.lower() for l in logins])
    return {"usuario": usuario, "nome": nome, "admin": admin, "franqueados": meus}


def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def criar_token(usuario, nome):
    sid = secrets.token_hex(8)  # identifica a sessão no registro de acessos
    corpo = _b64(json.dumps({"u": usuario, "n": nome, "s": sid, "exp": int(time.time()) + SESSAO_HORAS * 3600}).encode())
    return corpo + "." + _b64(hmac.new(SECRET_KEY, corpo.encode(), hashlib.sha256).digest())


def sessao(authorization: str):
    token = authorization.removeprefix("Bearer ").strip()
    try:
        corpo, assinatura = token.split(".")
        ok = hmac.compare_digest(assinatura, _b64(hmac.new(SECRET_KEY, corpo.encode(), hashlib.sha256).digest()))
        d = json.loads(base64.urlsafe_b64decode(corpo + "=" * (-len(corpo) % 4)))
        if not ok or d["exp"] < time.time():
            raise ValueError
    except Exception:
        raise HTTPException(401, "Sessão expirada. Faça login novamente.")
    p = perfil(d["u"], d["n"])
    p["_sid"] = d.get("s") or ""
    return p


# ------------------------------------------------------------------ registro de acessos (entrada / saída)

ARQ_ACESSOS = os.path.join(atualizador.DATA_DIR, "acessos.db")
INATIVO_MIN = 30   # sem sinal por mais que isso = a visita terminou; o próximo sinal abre uma visita nova
_acessos_trava = threading.Lock()


def _db():
    os.makedirs(os.path.dirname(ARQ_ACESSOS), exist_ok=True)
    con = sqlite3.connect(ARQ_ACESSOS, timeout=10)
    con.execute("""create table if not exists visitas (id integer primary key autoincrement, sid text, usuario text, nome text,
                   unidades text, entrada text, ultimo text, saida text)""")
    con.execute("create index if not exists ix_visitas_sid on visitas(sid)")
    return con


def _agora_iso():
    return atualizador.agora().isoformat(timespec="seconds")


def registrar_sinal(p, sair=False):
    """Abre a visita na entrada, renova a cada sinal da página e fecha no "Sair" (ou pelo último sinal)."""
    if not p.get("_sid") or p.get("privado"):
        return  # painel privado não aparece no registro de acessos do admin
    unidades = "Gestor" if p["admin"] else "; ".join(p["franqueados"])
    agora = _agora_iso()
    limite = (atualizador.agora() - atualizador.timedelta(minutes=INATIVO_MIN)).isoformat(timespec="seconds")
    with _acessos_trava, _db() as con:
        v = con.execute("select id from visitas where sid=? and saida is null and ultimo>=? order by id desc limit 1",
                        (p["_sid"], limite)).fetchone()
        if v:
            con.execute("update visitas set ultimo=?" + (", saida=?" if sair else "") + " where id=?",
                        (agora, agora, v[0]) if sair else (agora, v[0]))
        elif not sair:
            con.execute("insert into visitas (sid, usuario, nome, unidades, entrada, ultimo) values (?,?,?,?,?,?)",
                        (p["_sid"], p["usuario"], p["nome"], unidades, agora, agora))
        con.execute("delete from visitas where entrada < ?", ((atualizador.agora() - atualizador.timedelta(days=400)).isoformat(),))


# limite de tentativas de senha: 8 erros em 15 min por IP (e por usuário) bloqueiam por 15 min
_erros = defaultdict(deque)
_erros_trava = threading.Lock()


def _bloqueado(chave):
    with _erros_trava:
        fila = _erros[chave]
        while fila and fila[0] < time.time() - 900:
            fila.popleft()
        return len(fila) >= 8


def _registrar_erro(*chaves):
    with _erros_trava:
        for c in chaves:
            _erros[c].append(time.time())


class LoginIn(BaseModel):
    usuario: str
    senha: str


@app.post("/api/login")
def login(d: LoginIn, request: Request):
    usuario = d.usuario.strip().lower()[:200]
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if _bloqueado("ip:" + ip) or _bloqueado("u:" + usuario):
        raise HTTPException(429, "Muitas tentativas. Aguarde 15 minutos e tente novamente.")
    h = hashlib.sha256(d.senha.encode("utf-8")).hexdigest()
    lista = usuarios_portal()
    u = next((u for u in lista or [] if str(u.get("u", "")).strip().lower() == usuario and hmac.compare_digest(str(u.get("h", "")), h)), None)
    if not u:
        u = senha_privada_ok(usuario, d.senha) or senha_emergencia_ok(usuario, d.senha)   # senhas próprias do BI
    if not u:
        _registrar_erro("ip:" + ip, "u:" + usuario)
        if lista is None:
            raise HTTPException(503, "O site da Piaseg está fora do ar e não foi possível conferir o seu acesso. Tente novamente mais tarde.")
        raise HTTPException(401, "Usuário ou senha incorretos. Use o mesmo acesso do Portal do Franqueado.")
    p = perfil(usuario, u.get("nome") or usuario)
    if not p["admin"] and not p["franqueados"]:
        raise HTTPException(403, "Seu login ainda não está vinculado a nenhuma unidade. Fale com a franqueadora.")
    return {"token": criar_token(usuario, p["nome"]), **p}


@app.get("/api/me")
def me(authorization: str = Header(default="")):
    p = sessao(authorization)
    p.pop("_sid", None)
    if p["admin"]:
        p["opcao_treinamento"] = TREINAMENTO
        p["todos"] = sorted(dados()["franqueados"])
        p["opcao_todos"] = TODOS
    return p


_meses_rede = {"mtime": None, "valor": None}


def meses_producao_rede(base):
    """{ano: [meses]} com produção em QUALQUER unidade da rede (sem nomes nem valores). Serve para a unidade que zerou
    num mês ainda ver o mês no filtro, com R$ 0 e a comparação com o ano anterior (pedido de 29/12/2026)."""
    if _meses_rede["mtime"] != _cache["mtime"]:
        m = {}
        for f in base.get("franqueados", {}).values():
            for r in f.get("producao") or []:
                m.setdefault(str(r["ano"]), set()).add(int(r["mes"]))
        _meses_rede.update(mtime=_cache["mtime"], valor={a: sorted(v) for a, v in sorted(m.items())})
    return _meses_rede["valor"]


@app.get("/api/painel")
def painel(franqueado: str, authorization: str = Header(default="")):
    p = sessao(authorization)
    base = dados()
    privados = base.get("privados") or {}
    if franqueado in privados or p.get("privado"):
        # painel privado: só o login dono (nem o admin); e o dono não vê nenhuma outra unidade
        if franqueado not in privados or franqueado not in p["franqueados"]:
            raise HTTPException(403, "Você não tem acesso a esta unidade.")
        return {**{k: base.get(k) for k in ("atualizado",)}, "rede_conversao": [], **privados[franqueado]}
    if franqueado == TREINAMENTO:
        if not p["admin"]:
            raise HTTPException(403, "O exemplo de treinamento é exclusivo do gestor.")
        return {**{k: base.get(k) for k in COMUM}, **base["treinamento"]}  # inclui a própria "média da rede" fictícia
    if franqueado == TODOS:
        if not p["admin"]:
            raise HTTPException(403, "A visão de todos os franqueados é exclusiva do gestor.")
        return {**{k: base.get(k) for k in COMUM}, "rede_conversao": base["rede_conversao"], "todos": True, "meses_producao_rede": meses_producao_rede(base), "membros": base["franqueados"]}
    if not p["admin"] and franqueado not in p["franqueados"]:
        raise HTTPException(403, "Você não tem acesso a esta unidade.")
    f = base["franqueados"].get(franqueado)
    if not f:
        raise HTTPException(404, "Ainda não há dados para esta unidade.")
    return {**{k: base.get(k) for k in COMUM}, "rede_conversao": base["rede_conversao"], "meses_producao_rede": meses_producao_rede(base), **f}


# ------------------------------------------------------------------ gestor: status e atualização manual

class AtualizarIn(BaseModel):
    modo: str = "mensal"


@app.get("/api/admin/status")
def status(authorization: str = Header(default="")):
    if not sessao(authorization)["admin"]:
        raise HTTPException(403, "Exclusivo do gestor.")
    return atualizador.ler_status()


@app.post("/api/admin/atualizar")
def atualizar_agora(d: AtualizarIn, authorization: str = Header(default="")):
    if not sessao(authorization)["admin"]:
        raise HTTPException(403, "Exclusivo do gestor.")
    if not os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"):
        raise HTTPException(400, "Atualização automática só funciona no servidor (no Mac, use o Abrir BI.command).")
    modo = "diario" if d.modo == "diario" else "mensal"
    threading.Thread(target=atualizador.atualizar, args=(modo,), daemon=True).start()
    return {"ok": True, "mensagem": "Atualização iniciada. Leva alguns minutos."}


@app.post("/api/acesso/sinal")
def sinal(authorization: str = Header(default="")):
    registrar_sinal(sessao(authorization))
    return {"ok": True}


@app.post("/api/acesso/sair")
def sair(authorization: str = Header(default="")):
    registrar_sinal(sessao(authorization), sair=True)
    return {"ok": True}


@app.get("/api/admin/acessos")
def acessos(dias: int = 90, authorization: str = Header(default="")):
    p = sessao(authorization)
    if not p["admin"]:
        raise HTTPException(403, "Exclusivo do gestor.")
    desde = (atualizador.agora() - atualizador.timedelta(days=max(1, min(dias, 400)))).isoformat()
    with _db() as con:
        linhas = con.execute("select usuario, nome, unidades, entrada, coalesce(saida, ultimo), saida is not null "
                             "from visitas where entrada >= ? order by entrada desc", (desde,)).fetchall()
    visitas = [{"usuario": u, "nome": n, "unidades": un, "entrada": e, "saida": s, "saiu_pelo_botao": bool(b)}
               for u, n, un, e, s, b in linhas]
    return {"visitas": visitas, "unidades": sorted(carregar_vinculos()["vinculos"]), "dias": dias}


# ------------------------------------------------------------------ gestor: SSS (Same Store Sales, 07/12/2026)
# Datas de Início/Fim da Operação vêm do cadastro do sistema Piaseg Franqueados (API pública interna).
# Se o cadastro não responder, usa a última cópia salva em DATA_DIR.

CADASTRO_URL = os.environ.get("CADASTRO_URL", "https://piaseg-franqueados-backend.onrender.com/franqueados")
ARQ_CADASTRO = os.path.join(atualizador.DATA_DIR, "cadastro_franqueados.json")
# nome da unidade no BI -> nome fantasia no cadastro (quando os nomes não batem sozinhos)
ALIAS_CADASTRO = {
    "PASQUALATO": "RAFAEL BON RIBEIRO", "JOAO A P BOEIRA": "JOAO ANTONIO BOEIRA", "LJKL NEGOCIOS": "LUCAS MUN WUON JIKAL",
    "MARVSEGUROS": "MARLI CANDIDA DE OLIVEIRA", "VGS PROTECAO": "VGS MONITORAMENTO ONLINE LTDA",
    "CAMBARA SEGUROS": "CAMBARA ADMINISTRADORA DE SEGUROS LTDA", "JIMMY CRISTIAN ALEGRE": "CONECTA",
    "INFINITY SEG": "JULIANO ROCHA BRAGA", "VALE REPRESENTACOES": "DIOGO FELIPE BONFIM",
    "MANO MOTORS": "SCHEILA CRISTINA MARCOS REINIS", "ARRUDA & OURIQUES": "BRUNO HENRIQUE NOIA ARRUDA",
    "TERRA": "TERRA ASSESSORIA IMOBILIARIA LTDA", "AGUILERA": "THIAGO DE MORAES AGUILERA",
    "FRUTUOSO": "CYNTHIA FRUTUOSO CERQUEIRA RODRIGUES",
}
_cad = {"em": 0, "lista": None, "obtido": None}


def _tokens(s):
    import re, unicodedata
    s = unicodedata.normalize("NFD", str(s or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9& ]", " ", s).split()


def _cadastro():
    if _cad["lista"] is None or time.time() - _cad["em"] > 3600:
        try:
            with urllib.request.urlopen(CADASTRO_URL, timeout=60) as r:
                lista = json.load(r)
            if isinstance(lista, list) and lista:
                _cad.update(lista=lista, em=time.time(), obtido=atualizador.agora().isoformat(timespec="minutes"))
                with open(ARQ_CADASTRO, "w", encoding="utf-8") as fh:
                    json.dump({"obtido": _cad["obtido"], "lista": lista}, fh, ensure_ascii=False)
        except Exception:
            if _cad["lista"] is None and os.path.exists(ARQ_CADASTRO):
                with open(ARQ_CADASTRO, encoding="utf-8") as fh:
                    salvo = json.load(fh)
                _cad.update(lista=salvo["lista"], obtido=salvo["obtido"] + " (cópia salva)", em=time.time() - 3000)
    return _cad["lista"] or [], _cad["obtido"]


def _casar(nome, cad):
    alvo = " ".join(_tokens(ALIAS_CADASTRO.get(nome, "")))
    if alvo:
        for c in cad:
            if alvo in " ".join(_tokens(c.get("nome_fantasia"))):
                return c
    t = [x for x in _tokens(nome) if len(x) >= 3]
    hits = [c for c in cad if t and all(x in _tokens(c.get("nome_fantasia")) + _tokens(c.get("razao_social")) for x in t)]
    return hits[0] if len(hits) == 1 else None


@app.get("/api/admin/sss")
def sss(authorization: str = Header(default="")):
    if not sessao(authorization)["admin"]:
        raise HTTPException(403, "Exclusivo do gestor.")
    cad, obtido = _cadastro()
    unidades = []
    for nome, f in sorted(dados()["franqueados"].items()):
        mensal = defaultdict(lambda: [0.0, 0])
        for r in f.get("producao") or []:
            grupo = "fin" if " ".join(_tokens(r.get("ramo"))) in ("CONSORCIO", "FINANCIAMENTO") else "seg"
            m = mensal[(r["ano"], r["mes"], grupo)]
            m[0] += r["valor"]; m[1] += r["qtd"]
        c = _casar(nome, cad)
        unidades.append({"nome": nome, "cadastro": c.get("nome_fantasia", "").strip() if c else None,
                         "inicio": c.get("inicio_operacao") if c else None, "fim": c.get("fim_operacao") if c else None,
                         "status": c.get("status") if c else None,
                         "producao": [{"ano": a, "mes": m, "grupo": g, "valor": round(v[0], 2), "qtd": v[1]} for (a, m, g), v in sorted(mensal.items())]})
    return {"unidades": unidades, "cadastro_obtido": obtido, "cadastro_ok": bool(cad)}


@app.get("/saude")
def saude():
    return {"ok": True, "dados": os.path.exists(atualizador.ARQ_DADOS)}


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "static", "index.html"))


app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")


@app.on_event("startup")
def _inicio():
    atualizador.iniciar_agenda()


if __name__ == "__main__":
    print(f"BI Piaseg rodando em http://localhost:{PORTA}")
    uvicorn.run(app, host="0.0.0.0" if NA_WEB else "127.0.0.1", port=PORTA, log_level="warning")
