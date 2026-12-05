#!/usr/bin/env python3
"""
Consulta Pagador Público
------------------------
Digite o CNPJ de um órgão público e veja o histórico de pagamentos
(restos a pagar), a nota CAPAG do Tesouro e a regularidade dos relatórios fiscais.

Como usar:
    python3 consulta_orgaos.py
O navegador abre em http://localhost:8000

Não precisa instalar nada além do Python 3.8+.
Chave do Portal da Transparência (opcional, só para órgãos federais):
    defina a variável PORTAL_TRANSPARENCIA_CHAVE ou digite a chave na página.

Fontes de dados (todas públicas):
    - BrasilAPI / Minha Receita: cadastro do CNPJ na Receita Federal
    - SICONFI (Tesouro Nacional): DCA Anexos I-F e I-G (execução de restos a pagar),
      extrato de entregas de relatórios
    - Tesouro Transparente: CAPAG (capacidade de pagamento) de estados e municípios
    - Portal da Transparência (com chave): despesas por órgão federal
"""
import csv
import io
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
SICONFI = "https://apidatalake.tesouro.gov.br/ords/siconfi/tt"
PORTAL = "https://api.portaldatransparencia.gov.br/api-de-dados"
CKAN = "https://www.tesourotransparente.gov.br/ckan/api/3/action/package_show?id="
PNCP = "https://pncp.gov.br/api/consulta/v1"
UA = "consulta-pagador-publico/1.0"

_cache = {}
_lock = threading.Lock()


# ----------------------------------------------------------------- utilidades
def http_get(url, headers=None, timeout=45, raw=False):
    h = {"User-Agent": UA, "Accept": "application/json, text/csv, */*"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if raw:
        return data
    if not data.strip():
        return None
    return json.loads(data.decode("utf-8"))


def cached(key, ttl, fn):
    now = time.time()
    with _lock:
        if key in _cache and now - _cache[key][0] < ttl:
            return _cache[key][1]
    v = fn()
    with _lock:
        _cache[key] = (now, v)
    return v


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.lower()).strip()


def digitos(s):
    return re.sub(r"\D", "", str(s or ""))


def to_num(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("R$", "").strip()
    if re.search(r",\d{1,2}$", s):
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def cnpj_valido(c):
    if len(c) != 14 or c == c[0] * 14:
        return False

    def dv(base, pesos):
        r = sum(int(a) * b for a, b in zip(base, pesos)) % 11
        return "0" if r < 2 else str(11 - r)

    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = dv(c[:12], p1)
    d2 = dv(c[:12] + d1, [6] + p1)
    return c[12:] == d1 + d2


def erro_txt(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"sem conexão ({e.reason})"
    return str(e)[:200]


# ----------------------------------------------------------------- CNPJ
def endereco(d):
    tipo, logr = str(d.get("descricao_tipo_de_logradouro") or ""), str(d.get("logradouro") or "")
    if tipo and norm(logr).startswith(norm(tipo)):
        tipo = ""
    rua = " ".join(x for x in (tipo, logr) if x)
    partes = [rua + (", " + str(d.get("numero")) if d.get("numero") else ""), str(d.get("bairro") or "")]
    return " - ".join(x for x in partes if x.strip())


def consulta_cnpj(c):
    erros = []
    for url in (f"https://brasilapi.com.br/api/cnpj/v1/{c}", f"https://minhareceita.org/{c}"):
        try:
            d = http_get(url)
            return {
                "cnpj": c,
                "razao_social": d.get("razao_social") or d.get("nome") or "",
                "nome_fantasia": d.get("nome_fantasia") or "",
                "natureza_juridica": d.get("natureza_juridica") or "",
                "codigo_natureza": digitos(d.get("codigo_natureza_juridica")),
                "municipio": d.get("municipio") or "",
                "uf": d.get("uf") or "",
                "codigo_ibge": digitos(d.get("codigo_municipio_ibge")),
                "situacao": d.get("descricao_situacao_cadastral") or "",
                "abertura": d.get("data_inicio_atividade") or "",
                "endereco": endereco(d),
                "telefone": d.get("ddd_telefone_1") or "",
                "email": d.get("email") or "",
                "efr": d.get("ente_federativo_responsavel") or "",
                "matriz": str(d.get("identificador_matriz_filial") or "1") == "1",
                "fonte": url.split("/")[2],
            }
        except Exception as e:  # tenta a próxima fonte
            erros.append(f"{url.split('/')[2]}: {erro_txt(e)}")
    raise RuntimeError("Não consegui consultar o CNPJ na Receita (" + "; ".join(erros) + ").")


def esfera_do_orgao(info):
    cod, txt = info["codigo_natureza"], norm(info["natureza_juridica"])
    if cod == "1341" or txt == "uniao":
        return "federal"
    if cod == "1236" or "estado ou distrito federal" in txt:
        return "estadual"
    if cod == "1244" or txt == "municipio":
        return "municipal"
    if "federal" in txt and "distrito federal" not in txt:
        return "federal"
    if "estadual" in txt or "distrito federal" in txt:
        return "estadual"
    if "municipal" in txt:
        return "municipal"
    if cod.startswith("1"):
        return "publico"
    if cod in ESTATAIS:
        return "estatal"
    return "privado"


# Empresa Pública, Sociedade de Economia Mista e equivalentes
ESTATAIS = {"2011", "2038", "2208"}
UFS = {"AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR",
       "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"}


def cnpj_matriz(c):
    base = c[:8] + "0001"

    def dv(b, pesos):
        r = sum(int(a) * p for a, p in zip(b, pesos)) % 11
        return "0" if r < 2 else str(11 - r)

    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = dv(base, p1)
    return base + d1 + dv(base + d1, [6] + p1)


def esfera_pelo_efr(efr):
    """Ente federativo responsável informado na Receita: 'UNIÃO', 'PE' ou 'RECIFE - PE'."""
    e = norm(efr)
    if not e:
        return None, None
    if e in ("uniao", "brasil", "uniao federal"):
        return "federal", {}
    if e.upper() in UFS:
        return "estadual", {"uf": e.upper()}
    m = re.match(r"^(.+?)\s*-\s*([a-z]{2})$", e)
    if m and m.group(2).upper() in UFS:
        return "municipal", {"municipio": m.group(1), "uf": m.group(2).upper(), "codigo_ibge": ""}
    return None, None


def esfera_da_estatal(info):
    """Descobre se a empresa estatal é federal, estadual ou municipal."""
    esf, base = esfera_pelo_efr(info.get("efr"))
    if esf:
        return esf, base, "pelo ente responsável informado na Receita Federal"
    sede = info
    if not info.get("matriz"):
        try:
            sede = consulta_cnpj(cnpj_matriz(info["cnpj"]))
            esf, base = esfera_pelo_efr(sede.get("efr"))
            if esf:
                return esf, base, "pelo ente responsável informado na Receita Federal"
        except Exception:
            sede = info
    nome = norm(info["razao_social"])
    uf = sede.get("uf", "")
    if "distrito federal" in nome:
        return "estadual", {"uf": "DF"}, "pelo nome da empresa"
    if "municipal" in nome or (sede.get("municipio") and norm(sede["municipio"]) in nome and uf != "DF"):
        return "municipal", {"municipio": sede.get("municipio", ""), "uf": uf,
                             "codigo_ibge": sede.get("codigo_ibge", "")}, "pelo nome e pela sede da empresa"
    if uf == "DF" or "federal" in nome or "brasil" in nome:
        return "federal", {}, "pela sede da empresa em Brasília"
    return "estadual", {"uf": uf}, f"pela sede da empresa ({uf})"


# ----------------------------------------------------------------- SICONFI
def siconfi(path, params):
    items, offset = [], 0
    while True:
        q = dict(params)
        if offset:
            q["offset"] = offset
        d = http_get(f"{SICONFI}/{path}?{urllib.parse.urlencode(q)}")
        it = d.get("items", [])
        items += it
        if not d.get("hasMore") or not it or offset > 60000:
            break
        offset += len(it)
    return items


def lista_entes():
    return cached("entes", 86400, lambda: siconfi("entes", {}))


def achar_ente(info, esf):
    entes = lista_entes()
    for e in entes:
        if digitos(e.get("cnpj")) == info["cnpj"]:
            return e, "CNPJ do próprio ente"
    if esf in ("municipal", "publico") and info["codigo_ibge"]:
        for e in entes:
            if str(e.get("cod_ibge")) == info["codigo_ibge"]:
                return e, "contas consolidadas do município onde o órgão está"
    if esf == "municipal" and info["municipio"]:
        for e in entes:
            if (e.get("esfera") == "M" and e.get("uf") == info["uf"]
                    and norm(e.get("ente")) == norm(info["municipio"])):
                return e, "contas consolidadas do município onde o órgão está"
    if esf == "estadual" and info["uf"]:
        for e in entes:
            if (e.get("esfera") in ("E", "D") and e.get("uf") == info["uf"]
                    and len(str(e.get("cod_ibge"))) <= 2):
                return e, "contas consolidadas do estado"
    return None, None


def resumo_rp(items):
    """Le o DCA Anexo I-F (linha Total Despesas) separando processados e nao processados."""
    linhas = {}
    for it in items:
        conta = norm(it.get("conta") or it.get("cod_conta") or "?")
        col = norm(it.get("coluna"))
        v = to_num(it.get("valor"))
        tipo = "np" if "nao processad" in col else "p" if "processad" in col else None
        if not tipo:
            continue
        l = linhas.setdefault(conta, {"p": {"inscritos": 0.0, "pagos": 0.0, "cancelados": 0.0, "liquidados": 0.0},
                                      "np": {"inscritos": 0.0, "pagos": 0.0, "cancelados": 0.0, "liquidados": 0.0}})
        d = l[tipo]
        if "inscrit" in col:
            d["inscritos"] += v
        elif "cancelad" in col:
            d["cancelados"] += v
        elif "liquidad" in col:
            d["liquidados"] += v
        elif "pago" in col:
            d["pagos"] += v
    if not linhas:
        return None
    total = next((v for k, v in linhas.items() if k.startswith("total")), None)
    if total is None:
        total = max(linhas.values(), key=lambda l: l["p"]["inscritos"] + l["np"]["inscritos"])
    return total


def dca_ano(id_ente, ano):
    item = {"ano": ano}
    try:
        r = resumo_rp(cached(f"dcaF{id_ente}{ano}", 21600, lambda: siconfi(
            "dca", {"an_exercicio": ano, "no_anexo": "DCA-Anexo I-F", "id_ente": id_ente})))
    except Exception as e:
        item["erro"] = erro_txt(e)
        return item
    if not r:
        return item
    p, np_ = r["p"], r["np"]
    if p["inscritos"] > 0:
        saldo = max(p["inscritos"] - p["pagos"] - p["cancelados"], 0)
        item.update(inscritos=p["inscritos"], pagos=p["pagos"], cancelados=p["cancelados"], saldo=saldo,
                    pct_pago=p["pagos"] / p["inscritos"] * 100,
                    pct_cancelado=p["cancelados"] / p["inscritos"] * 100)
    if np_["inscritos"] > 0:
        item["np"] = dict(np_)
        if np_["liquidados"] > 0:
            item["np"]["pct_pago_liquidado"] = np_["pagos"] / np_["liquidados"] * 100
    return item


def _rreo_fornecedores(items):
    """Soma liquidado e pago ATÉ o bimestre das despesas com fornecedores
    (Outras Despesas Correntes + Investimentos), sem salários e juros."""
    contas = {}
    for it in items:
        conta, col = norm(it.get("conta")), norm(it.get("coluna"))
        if not (conta.startswith("outras despesas correntes") or conta.startswith("investimentos")):
            continue
        if "intra" in conta:
            continue
        if "ate o bimestre" not in col and "ate o periodo" not in col:
            continue
        chave = "odc" if conta.startswith("outras") else "inv"
        c = contas.setdefault(chave, {"liq": 0.0, "pago": 0.0})
        v = to_num(it.get("valor"))
        if "liquidad" in col and "inscrit" not in col:
            c["liq"] = max(c["liq"], v)
        elif "paga" in col and "inscrit" not in col:
            c["pago"] = max(c["pago"], v)
    liq = sum(c["liq"] for c in contas.values())
    pago = sum(c["pago"] for c in contas.values())
    return liq, pago


def prazo_ente(id_ente):
    """Prazo médio estimado de pagamento a fornecedores, pelo último RREO entregue."""
    hoje = date.today()
    tentativas = [(hoje.year, n) for n in range(6, 0, -1)] + [(hoje.year - 1, 6)]
    for ano, per in tentativas:
        if ano == hoje.year and per * 2 > hoje.month + 1:
            continue  # bimestre ainda não terminou
        try:
            its = cached(f"rreo1{id_ente}{ano}{per}", 21600, lambda: siconfi("rreo", {
                "an_exercicio": ano, "nr_periodo": per, "co_tipo_demonstrativo": "RREO",
                "no_anexo": "RREO-Anexo 01", "id_ente": id_ente}))
        except Exception:
            continue
        if not its:
            continue
        liq, pago = _rreo_fornecedores(its)
        if liq <= 0 or pago <= 0:
            continue
        dias = round(per * 365 / 6)
        return {"dias": max(0, round((liq - pago) / (pago / dias))), "liquidado": liq, "pago": pago,
                "fila": max(liq - pago, 0), "ano": ano, "periodo": f"{per}º bimestre de {ano}",
                "fonte": "RREO (relatório bimestral do Tesouro), só despesas com fornecedores"}
    return None


def prazo_federal(fed=None):
    """Órgão federal: o Portal só tem o total com salários, que esconde a demora com fornecedores.
    Por isso usa o RREO da União (só fornecedores): é a média do Governo Federal."""
    pz = prazo_ente(1)
    if pz:
        pz["fonte"] = "RREO da União, só despesas com fornecedores (média do Governo Federal, não do órgão)"
        pz["periodo"] = pz["periodo"] + ", média do Governo Federal"
    return pz


def aplicar_prazo(av, pz):
    """Coloca o prazo na avaliação: etiqueta, motivo e um pequeno ajuste na nota."""
    if not av or not pz or av.get("score") is None:
        return
    d = pz["dias"]
    av["prazo"] = pz
    av["motivos"].append(f"Prazo médio estimado de pagamento: cerca de {d} dias ({pz['periodo']}).")
    if d > 60:
        av["alertas"] = (av.get("alertas") or []) + [{"texto": "Atrasa muito", "tipo": "ruim"}]
        av["score"] = max(0, av["score"] - 10)
    elif d > 30:
        av["alertas"] = (av.get("alertas") or []) + [{"texto": "Costuma atrasar", "tipo": "atencao"}]
        av["score"] = max(0, av["score"] - 5)
    else:
        av["alertas"] = (av.get("alertas") or []) + [{"texto": "Paga em até 30 dias", "tipo": "bom"}]
    av["nivel"] = nivel_do_score(av["score"])
    av["titulo"] = TITULOS[av["nivel"]]


def entregas(id_ente, ano):
    try:
        its = siconfi("extrato_entregas", {"id_ente": id_ente, "an_referencia": ano})
    except Exception as e:
        return {"ano": ano, "erro": erro_txt(e)}
    lista = []
    for i in its:
        lista.append({
            "relatorio": i.get("entregavel") or i.get("tipo_relatorio") or "",
            "periodo": i.get("periodo"),
            "status": {"HO": "Homologado", "RE": "Retificado", "RT": "Retificado", "EN": "Enviado"}.get(i.get("status_relatorio"), i.get("status_relatorio") or ""),
            "data": (i.get("data_status") or "")[:10],
        })
    lista.sort(key=lambda x: x["data"], reverse=True)
    return {"ano": ano, "total": len(lista), "itens": lista[:40]}


# ----------------------------------------------------------------- CAPAG
def ler_xlsx(raw):
    z = zipfile.ZipFile(io.BytesIO(raw))
    m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ss = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall(m + "si"):
            ss.append("".join(t.text or "" for t in si.iter(m + "t")))
    folhas = sorted((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                    key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    root = ET.fromstring(z.read(folhas[0]))
    rows = []
    for row in root.iter(m + "row"):
        vals = {}
        for c in row.findall(m + "c"):
            ref = re.match(r"[A-Z]+", c.get("r", "A"))
            idx = 0
            for ch in ref.group(0):
                idx = idx * 26 + ord(ch) - 64
            t, v = c.get("t"), c.find(m + "v")
            if t == "s" and v is not None:
                val = ss[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(m + "t"))
            else:
                val = v.text if v is not None else ""
            vals[idx - 1] = val
        if vals:
            rows.append([vals.get(i, "") for i in range(max(vals) + 1)])
    return rows


def ler_tabela(raw):
    if raw[:2] == b"PK":
        return ler_xlsx(raw)
    for enc in ("utf-8-sig", "latin-1"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    delim = ";" if txt.count(";") > txt.count(",") else ","
    return list(csv.reader(io.StringIO(txt), delimiter=delim))


def capag_tabela(tipo):
    def f():
        pk = http_get(CKAN + f"capag-{tipo}")
        res = pk["result"]["resources"]
        res = sorted(res, key=lambda r: (r.get("last_modified") or r.get("created") or ""), reverse=True)
        for r in res:
            fmt, url = (r.get("format") or "").lower(), r.get("url", "")
            if fmt in ("csv", "xlsx") or url.lower().endswith((".csv", ".xlsx")):
                try:
                    rows = ler_tabela(http_get(url, raw=True, timeout=120))
                    if len(rows) > 5:
                        return {"nome": r.get("name") or "", "url": url, "rows": rows}
                except Exception:
                    continue
        return None
    return cached("capag" + tipo, 86400, f)


def capag_do_ente(ente):
    cod = str(ente.get("cod_ibge"))
    tipo = "municipios" if len(cod) > 2 else "estados"
    t = capag_tabela(tipo)
    if not t:
        return None
    rows = t["rows"]
    hi = None
    for i, r in enumerate(rows[:30]):
        if any(norm(x) == "capag" for x in r):
            hi = i
            break
    if hi is None:
        return None
    hdr = [norm(x) for x in rows[hi]]
    orig = [str(x).strip() for x in rows[hi]]
    col_nota = hdr.index("capag")
    col_ibge = next((i for i, h in enumerate(hdr) if "ibge" in h or h.startswith("codigo") or h.startswith("cod")), None)
    col_uf = next((i for i, h in enumerate(hdr) if h in ("uf", "sigla", "sigla uf", "sigla_uf")), None)
    col_nome = next((i for i, h in enumerate(hdr) if "nome" in h or h in ("ente", "municipio", "estado")), None)

    def bate(r):
        if col_ibge is not None and col_ibge < len(r):
            v = digitos(str(r[col_ibge]).split(".")[0])
            if v and (v == cod or (len(cod) == 7 and v == cod[:6])):
                return True
        if tipo == "estados" and col_uf is not None and col_uf < len(r):
            if str(r[col_uf]).strip().upper() == ente.get("uf"):
                return True
        if col_nome is not None and col_nome < len(r) and norm(r[col_nome]) == norm(ente.get("ente")):
            return col_uf is None or str(r[col_uf]).strip().upper() == ente.get("uf")
        return False

    nomes = {"nota 1": "Endividamento", "nota 2": "Poupança corrente", "nota 3": "Liquidez",
             "observacao": "Observação", "origem da nota final": "Origem da nota"}
    for r in rows[hi + 1:]:
        if bate(r):
            det = {}
            for i, h in enumerate(hdr):
                if h in nomes and i < len(r) and str(r[i]).strip() and h not in [norm(k) for k in det]:
                    val = str(r[i]).strip()
                    if not (h == "observacao" and norm(val) == "nenhum"):
                        det[nomes[h]] = val
            return {"nota": str(r[col_nota]).strip(), "arquivo": t["nome"], "url": t["url"], "detalhes": det}
    return {"nota": "", "arquivo": t["nome"], "url": t["url"], "detalhes": {},
            "obs": "Ente não encontrado na planilha CAPAG mais recente."}


# ----------------------------------------------------------------- Federal (com chave)
PARADAS = {"de", "da", "do", "das", "dos", "e", "em", "para", "a", "o"}


def palavras(txt):
    return [w for w in re.findall(r"[a-z0-9]+", norm(txt)) if w not in PARADAS and len(w) > 1]


def parecido(a, b):
    """Semelhança entre nomes, tolerando abreviações do SIAFI (DESENV., CIA, S.FRANCISCO)."""
    A, B = palavras(a), palavras(b)
    if not A or not B:
        return 0.0
    sin = {"cia": "companhia", "univ": "universidade", "fed": "federal", "inst": "instituto", "min": "ministerio"}
    A = [sin.get(w, w) for w in A]
    B = [sin.get(w, w) for w in B]

    def casa(x, Y):
        return any(x == y or (len(x) >= 3 and len(y) >= 3 and (x.startswith(y) or y.startswith(x))) for y in Y)

    return (sum(casa(x, B) for x in A) / len(A) + sum(casa(y, A) for y in B) / len(B)) / 2


_orgaos = {"lista": None, "carregando": False, "paginas": 0, "erro": ""}
_orgaos_lock = threading.Lock()


def _baixar_orgaos(chave):
    H = {"chave-api-dados": chave}
    todos, pagina = [], 1
    try:
        while pagina <= 600:
            r = None
            for tentativa in range(4):
                try:
                    r = http_get(f"{PORTAL}/orgaos-siafi?pagina={pagina}", H)
                    break
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403):
                        raise
                    time.sleep(5 * (tentativa + 1))  # limite de requisições: espera e tenta de novo
            if not r:
                break
            todos += [c for c in r if c.get("codigo") and "codigo invalido" not in norm(c.get("descricao"))]
            _orgaos["paginas"] = pagina
            pagina += 1
            time.sleep(0.75)
        _orgaos["lista"] = todos
        _orgaos["erro"] = ""
    except Exception as e:
        _orgaos["erro"] = erro_txt(e)
    finally:
        _orgaos["carregando"] = False


def iniciar_lista_orgaos(chave):
    with _orgaos_lock:
        if _orgaos["lista"] is not None or _orgaos["carregando"]:
            return
        _orgaos["carregando"] = True
        _orgaos["paginas"] = 0
    threading.Thread(target=_baixar_orgaos, args=(chave,), daemon=True).start()


def lista_orgaos_siafi(chave, espera=25):
    iniciar_lista_orgaos(chave)
    fim = time.time() + espera
    while _orgaos["lista"] is None and _orgaos["carregando"] and time.time() < fim:
        time.sleep(1)
    return _orgaos["lista"]


def limpar_nome_siafi(d):
    return re.sub(r"\s*-\s*unidades com vinculo direto\s*$", "", norm(d))


def achar_orgao_siafi(info, chave):
    lista = lista_orgaos_siafi(chave)
    if lista is None:
        return "carregando", []
    nome = info["razao_social"]
    sigla = norm(info.get("nome_fantasia"))

    def nota(c):
        d = limpar_nome_siafi(c.get("descricao"))
        return parecido(nome, d) + (0.3 if sigla and len(sigla) >= 3 and re.search(r"\b" + re.escape(sigla) + r"\b", d) else 0)

    ordem = sorted(lista, key=nota, reverse=True)[:6]
    if not ordem:
        return None, []
    return (ordem[0] if nota(ordem[0]) >= 0.55 else None), ordem


def federal(info, chave):
    H = {"chave-api-dados": chave}
    nome = info["razao_social"]
    alvo, candidatos = achar_orgao_siafi(info, chave)
    if alvo == "carregando":
        if _orgaos["erro"]:
            return {"erro": f"Não consegui baixar a lista de órgãos do Portal da Transparência ({_orgaos['erro']})."}
        return {"erro": "Estou baixando a lista de órgãos federais do Portal da Transparência pela primeira vez "
                        f"(página {_orgaos['paginas']}). Isso leva de 1 a 3 minutos. Consulte de novo daqui a pouco."}
    if not alvo:
        parecidos = "; ".join(f"{c.get('codigo')} {c.get('descricao')}" for c in candidatos[:4])
        return {"erro": f"Não encontrei '{nome}' na lista de órgãos do SIAFI."
                        + (f" Nomes parecidos: {parecidos}." if parecidos else "")}
    cod = str(alvo["codigo"])
    ano_atual = date.today().year

    def um_ano(ano):
        linhas = []
        for param in ("orgao", "orgaoSuperior"):
            try:
                linhas = http_get(f"{PORTAL}/despesas/por-orgao?" + urllib.parse.urlencode(
                    {"ano": ano, param: cod, "pagina": 1}), H) or []
            except Exception:
                linhas = []
            if linhas:
                break
        liq = sum(to_num(l.get("liquidado")) for l in linhas)
        pago = sum(to_num(l.get("pago")) for l in linhas)
        emp = sum(to_num(l.get("empenhado")) for l in linhas)
        return {"ano": ano, "empenhado": emp, "liquidado": liq, "pago": pago,
                "pct_pago": (pago / liq * 100) if liq else None, "parcial": ano == ano_atual}

    with ThreadPoolExecutor(max_workers=3) as ex:  # poucos ao mesmo tempo, por causa do limite do Portal
        hist = list(ex.map(lambda a: cached(f"fed{cod}{a}", 6 * 3600, lambda: um_ano(a)), range(ano_atual - 5, ano_atual + 1)))
    return {"orgao_siafi": {"codigo": cod, "descricao": alvo.get("descricao")},
            "outros": [{"codigo": c.get("codigo"), "descricao": c.get("descricao")} for c in candidatos[:6]],
            "historico": hist}


# ----------------------------------------------------------------- PNCP
def _campo(d, *nomes):
    for n in nomes:
        v = d.get(n) if isinstance(d, dict) else None
        if v not in (None, ""):
            return v
    return None


def link_pncp(numero):
    """'00394460000141-2-000123/2024' -> página do contrato no PNCP."""
    m = re.match(r"^(\d{14})-\d+-(\d+)/(\d{4})$", str(numero or ""))
    if not m:
        return ""
    return f"https://pncp.gov.br/app/contratos/{m.group(1)}/{m.group(3)}/{int(m.group(2))}"


def pncp_pagina(cnpj, ini, fim, pagina, tamanho, timeout=40, tentativas=2):
    url = (f"{PNCP}/contratos?dataInicial={ini:%Y%m%d}&dataFinal={fim:%Y%m%d}"
           f"&cnpjOrgao={cnpj}&pagina={pagina}&tamanhoPagina={tamanho}")
    for tentativa in range(1, tentativas + 1):  # o PNCP às vezes demora: tenta de novo
        try:
            return http_get(url, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 204:
                return None
            if tentativa == tentativas or e.code < 500:
                raise
        except Exception:
            if tentativa == tentativas:
                raise
        time.sleep(2)


def pncp_contratos(cnpj, dias=None):
    """Tenta 12 meses; se o PNCP demorar (órgãos gigantes), tenta 90 e depois 30 dias."""
    if dias:
        return _pncp_contratos(cnpj, dias)
    ultimo = None
    for d, espera in ((365, 25), (90, 25), (30, 30)):
        try:
            r = _pncp_contratos(cnpj, d, espera)
            r["dias"] = d
            return r
        except Exception as e:
            ultimo = e
    raise ultimo


def _pncp_contratos(cnpj, dias=365, espera=40):
    """1º pede 50 contratos (rápido, já traz o total). Órgão até 2.000 contratos: lê todos.
    Órgão muito grande: lê uma amostra de até 500 contratos para somar valores e fornecedores."""
    fim = date.today()
    ini = fim - timedelta(days=dias)
    d = pncp_pagina(cnpj, ini, fim, 1, 50, timeout=espera, tentativas=1)
    itens = list((d or {}).get("data") or [])
    total = (d or {}).get("totalRegistros") or len(itens)
    if total > len(itens):
        if total <= 2000:
            tam, paginas = 500, range(1, (total + 499) // 500 + 1)
        else:
            tam, paginas = 50, range(2, 11)  # amostra: mais 9 páginas de 50
        extras = []
        with ThreadPoolExecutor(max_workers=4) as ex:
            futuros = [ex.submit(pncp_pagina, cnpj, ini, fim, pg, tam) for pg in paginas]
            for f in futuros:
                try:
                    extras += (f.result() or {}).get("data") or []
                except Exception:
                    pass  # se uma página falhar, fica com o que conseguiu
        if tam == 500 and extras:
            itens = extras
        else:
            itens += extras
    contratos, fornecedores = [], {}
    valor_total = 0.0
    for c in itens:
        valor = to_num(_campo(c, "valorGlobal", "valorInicial", "valorParcela"))
        valor_total += valor
        nome = _campo(c, "nomeRazaoSocialFornecedor", "nomeFornecedor") or "Não informado"
        doc = digitos(_campo(c, "niFornecedor", "cnpjFornecedor"))
        f = fornecedores.setdefault(doc or nome, {"nome": nome, "doc": doc, "contratos": 0, "valor": 0.0})
        f["contratos"] += 1
        f["valor"] += valor
        unidade = _campo(c.get("unidadeOrgao") or {}, "nomeUnidade")
        contratos.append({
            "assinatura": str(_campo(c, "dataAssinatura", "dataPublicacaoPncp") or "")[:10],
            "fim": str(_campo(c, "dataVigenciaFim") or "")[:10],
            "fornecedor": nome, "doc": doc,
            "objeto": str(_campo(c, "objetoContrato", "objeto") or "")[:400],
            "valor": valor,
            "tipo": _campo(c.get("tipoContrato") or {}, "nome") or "",
            "unidade": unidade or "",
            "link": link_pncp(_campo(c, "numeroControlePNCP")),
        })
    contratos.sort(key=lambda x: x["assinatura"], reverse=True)
    top = sorted(fornecedores.values(), key=lambda f: f["valor"], reverse=True)[:10]
    return {"cnpj": cnpj, "inicio": ini.isoformat(), "fim": fim.isoformat(), "total": total or len(itens),
            "somados": len(itens), "valor_total": valor_total, "contratos": contratos[:60], "fornecedores": top}


# ----------------------------------------------------------------- avaliação
TITULOS = {"bom": "Bom pagador", "regular": "Pagador regular", "ruim": "Mau pagador", "sem_dados": "Sem dados suficientes"}


def nivel_do_score(score):
    return "bom" if score >= 80 else "regular" if score >= 60 else "ruim"


def br(v, casas=0):
    return f"{v:.{casas}f}".replace(".", ",")


def avaliar_rp(hist, capag, entregas_lista=None):
    anos = sorted((h for h in hist if h.get("pct_pago") is not None), key=lambda h: h["ano"])
    if not anos:
        return {"nivel": "sem_dados", "titulo": TITULOS["sem_dados"], "score": None, "alertas": [],
                "resumo": "O ente não entregou ao Tesouro as declarações de contas anuais dos últimos anos, por isso não dá para medir como ele paga.",
                "motivos": ["Sem declarações de contas anuais (DCA) no SICONFI para os últimos anos."]}
    rec = anos[-3:]
    insc = sum(h["inscritos"] for h in rec)
    pct = sum(h["pagos"] for h in rec) / insc * 100
    canc = sum(h["cancelados"] for h in rec) / insc * 100
    periodo = f"{rec[0]['ano']}–{rec[-1]['ano']}" if len(rec) > 1 else str(rec[0]["ano"])
    motivos = [f"Pagou {br(pct)}% das contas já entregues e aprovadas que ficaram para o ano seguinte ({periodo})."]
    alertas = []

    pct_np = None
    np_rec = [h["np"] for h in rec if h.get("np") and h["np"].get("liquidados")]
    if np_rec:
        liq = sum(n["liquidados"] for n in np_rec)
        if liq:
            pct_np = sum(n["pagos"] for n in np_rec) / liq * 100
            motivos.append(f"Das despesas antigas que foram entregues e aprovadas durante o ano, pagou {br(pct_np)}%.")

    base = pct if pct_np is None else 0.7 * pct + 0.3 * pct_np
    score = base - 2 * canc

    if canc >= 1:
        motivos.append(f"Cancelou {br(canc, 1)}% dessas contas sem pagar.")
    if canc >= 5:
        alertas.append({"texto": "Cancela contas antigas", "tipo": "ruim"})

    tendencia = 0
    if len(anos) >= 2:
        tendencia = anos[-1]["pct_pago"] - anos[-2]["pct_pago"]
        if abs(tendencia) >= 5:
            motivos.append(f"Em {anos[-1]['ano']} o índice {'melhorou' if tendencia > 0 else 'piorou'} {br(abs(tendencia))} pontos em relação a {anos[-2]['ano']}.")
            alertas.append({"texto": "Melhorou no último ano" if tendencia > 0 else "Piorou no último ano",
                            "tipo": "bom" if tendencia > 0 else "atencao"})

    nota = (capag or {}).get("nota", "").strip().upper()
    if nota:
        ajuste = {"A": 5, "B": 0, "C": -10, "D": -20}.get(nota[0], 0)
        score += ajuste
        motivos.append(f"Nota CAPAG do Tesouro Nacional: {nota}.")
        if nota[0] == "A":
            alertas.append({"texto": f"CAPAG {nota}", "tipo": "bom"})
        elif nota[0] in "CD":
            alertas.append({"texto": f"CAPAG {nota}", "tipo": "ruim"})
        else:
            alertas.append({"texto": f"CAPAG {nota}", "tipo": "neutro"})

    if entregas_lista:
        atual = entregas_lista[0]
        if not atual.get("erro") and atual.get("total", 0) == 0 and date.today().month >= 3:
            alertas.append({"texto": "Relatórios do ano não entregues", "tipo": "atencao"})
            score -= 5

    if pct >= 95 and canc < 1:
        alertas.insert(0, {"texto": "Paga quase tudo", "tipo": "bom"})

    score = max(0, min(100, round(score)))
    nivel = nivel_do_score(score)

    if nivel == "bom":
        resumo = f"Paga em dia a grande maioria das contas com fornecedores: {br(pct)}% das contas que ficaram para o ano seguinte foram pagas."
    elif nivel == "regular":
        resumo = f"Paga a maior parte das contas, mas deixa uma fatia relevante para depois: só {br(pct)}% das contas que ficaram para o ano seguinte foram pagas."
    else:
        resumo = f"Atrasa ou deixa de pagar muitas contas: só {br(pct)}% das contas que ficaram para o ano seguinte foram pagas."
    if canc >= 5:
        resumo += f" Além disso, cancelou {br(canc, 1)}% dessas contas em vez de pagar."
    if nota and nota[0] in "CD":
        resumo += f" A nota CAPAG {nota} indica dificuldade financeira."

    return {"nivel": nivel, "titulo": TITULOS[nivel], "score": score, "pct_pago": pct, "pct_cancelado": canc,
            "pct_np": pct_np, "periodo": periodo, "motivos": motivos, "alertas": alertas, "resumo": resumo}


def avaliar_federal(fed):
    anos = [h for h in fed.get("historico", []) if h.get("pct_pago") is not None and not h.get("parcial")]
    if not anos:
        return None
    rec = anos[-3:]
    liq = sum(h["liquidado"] for h in rec)
    pct = sum(h["pago"] for h in rec) / liq * 100 if liq else 0
    score = max(0, min(100, round(pct)))
    nivel = nivel_do_score(score)
    periodo = f"{rec[0]['ano']}–{rec[-1]['ano']}"
    return {"nivel": nivel, "titulo": TITULOS[nivel], "score": score, "pct_pago": pct, "periodo": periodo, "alertas": [],
            "resumo": f"Pagou no mesmo ano {br(pct)}% do que foi entregue e aprovado entre {periodo}. O restante costuma ser pago no início do ano seguinte.",
            "motivos": [f"Pagou no mesmo ano {br(pct)}% do que liquidou (serviço entregue e aprovado) entre {periodo}."]}


# ----------------------------------------------------------------- consulta
def consultar(cnpj, chave=""):
    c = digitos(cnpj)
    if not cnpj_valido(c):
        raise ValueError("CNPJ inválido. Confira os 14 números.")
    info = consulta_cnpj(c)
    esf = esfera_do_orgao(info)
    out = {"orgao": info, "esfera": esf, "avisos": [], "consultado_em": time.strftime("%d/%m/%Y %H:%M")}
    if esf == "privado":
        out["avisos"].append(f"Este CNPJ não é de um órgão público (natureza jurídica: {info['natureza_juridica'] or 'não informada'}). "
                             "Esta ferramenta só analisa órgãos de governo.")
        return out

    base = info
    if esf == "publico":
        e2, b2 = esfera_pelo_efr(info.get("efr"))
        if e2:
            esf, base = e2, {**info, **b2}
    if esf == "estatal":
        esf, b2, motivo = esfera_da_estatal(info)
        base = {**info, **b2}
        nome_esf = {"federal": "federal", "estadual": "estadual", "municipal": "municipal"}[esf]
        out["esfera"] = esf
        out["tipo"] = f"Empresa estatal {nome_esf}"
        out["avisos"].append(
            f"É uma empresa estatal {nome_esf} ({info['natureza_juridica']}), identificada {motivo}. "
            "A análise usa as contas do governo a que ela pertence. Estatais que se sustentam com receita própria, "
            "como bancos e a Petrobras, não entram nesses relatórios e podem pagar de forma diferente.")
    else:
        out["esfera"] = esf

    ano = date.today().year
    anos = list(range(ano - 7, ano))
    ente, como = None, None
    try:
        if esf == "federal":
            ente, como = {"cod_ibge": 1, "ente": "União (Governo Federal)", "esfera": "U", "uf": "BR"}, \
                "órgão federal: o histórico abaixo é da União como um todo"
        else:
            ente, como = achar_ente(base, esf)
    except Exception as e:
        out["avisos"].append(f"Não consegui acessar o SICONFI do Tesouro ({erro_txt(e)}). Tente de novo em alguns minutos.")

    if esf == "federal":
        chave = chave or os.environ.get("PORTAL_TRANSPARENCIA_CHAVE", "")
        if chave:
            out["federal"] = federal(info, chave)
        else:
            out["avisos"].append("Para ver os pagamentos deste órgão federal específico, cadastre uma chave gratuita do "
                                 "Portal da Transparência e cole no campo \"Chave\". Sem ela, mostramos o histórico da União.")

    if ente:
        out["ente"] = {"nome": ente.get("ente"), "uf": ente.get("uf"), "cod_ibge": ente.get("cod_ibge"),
                       "populacao": ente.get("populacao"), "como": como}
        idt = ente.get("cod_ibge")
        with ThreadPoolExecutor(max_workers=8) as ex:
            f_hist = [ex.submit(dca_ano, idt, a) for a in anos]
            f_ent = [ex.submit(entregas, idt, a) for a in (ano, ano - 1)] if esf != "federal" else []
            f_cap = ex.submit(capag_do_ente, ente) if esf != "federal" else None
            f_prz = ex.submit(prazo_ente, idt) if esf != "federal" else None
            out["historico"] = [f.result() for f in f_hist]
            out["entregas"] = [f.result() for f in f_ent]
            if f_cap:
                try:
                    out["capag"] = f_cap.result()
                except Exception as e:
                    out["capag"] = {"nota": "", "obs": f"Não consegui baixar a planilha CAPAG ({erro_txt(e)})."}
        out["avaliacao"] = avaliar_rp(out["historico"], out.get("capag"), out.get("entregas"))
        if f_prz:
            try:
                aplicar_prazo(out["avaliacao"], f_prz.result())
            except Exception:
                pass
        falhas = [h for h in out["historico"] if h.get("erro")]
        if len(falhas) == len(anos):
            out["avisos"].append(f"O SICONFI não respondeu ({falhas[0]['erro']}). Tente de novo em alguns minutos.")
    elif esf != "federal" and not out["avisos"]:
        out["avisos"].append("Não encontrei o estado ou município deste órgão na base do Tesouro (SICONFI).")

    if out.get("federal") and not out["federal"].get("erro"):
        av = avaliar_federal(out["federal"])
        if av:
            aplicar_prazo(av, prazo_federal(out["federal"]))
            out["avaliacao"] = av
            if out.get("ente"):
                out["ente"]["nome"] = out["federal"]["orgao_siafi"]["descricao"]
                out["ente"]["como"] = ("a nota usa os pagamentos do próprio órgão, na aba Pagamentos federais; "
                                       "a aba Histórico mostra a União como um todo")

    ente_cnpj = digitos((ente or {}).get("cnpj")) if isinstance(ente, dict) else ""
    out["pncp_ente"] = ente_cnpj if ente_cnpj != c and esf != "federal" else ""
    return out


def pncp_do_orgao(cnpj, ente_cnpj=""):
    def f():
        r = pncp_contratos(cnpj)
        if r["total"] == 0 and ente_cnpj and ente_cnpj != cnpj:
            r2 = pncp_contratos(ente_cnpj)
            if r2["total"]:
                r2["obs"] = ("Este CNPJ não tem contratos próprios no PNCP. Mostramos os contratos publicados "
                             "pelo CNPJ principal do ente, que costuma contratar em nome das secretarias e fundos.")
                return r2
        return r
    try:
        return cached(f"pncp{cnpj}{ente_cnpj}", 6 * 3600, f)
    except Exception as e:
        return {"erro": f"O PNCP não respondeu ({erro_txt(e)}). Tente de novo em alguns minutos."}


def consultar_rapido(cnpj, chave=""):
    """Guarda o resultado por 6 horas; consultas repetidas aparecem na hora."""
    c = digitos(cnpj)
    chave_cache = f"consulta{c}{'k' if chave else ''}"
    with _lock:
        if chave_cache in _cache and time.time() - _cache[chave_cache][0] < 6 * 3600:
            return _cache[chave_cache][1]
    out = consultar(cnpj, chave)
    falhou = (any(h.get("erro") for h in out.get("historico", []))
              or (out.get("federal") or {}).get("erro")
              or any("não respondeu" in a or "Não consegui" in a for a in out.get("avisos", [])))
    if not falhou:
        with _lock:
            _cache[chave_cache] = (time.time(), out)
    return out


def diagnostico(ibge, ano):
    """Mostra os dados crus do SICONFI e da CAPAG para conferir a leitura."""
    linhas = [f"DIAGNOSTICO ente={ibge} ano={ano}", ""]
    for anexo in ("DCA-Anexo I-F",):
        its = siconfi("dca", {"an_exercicio": ano, "no_anexo": anexo, "id_ente": ibge})
        linhas.append(f"== {anexo}: {len(its)} itens")
        if its:
            linhas.append("campos: " + ", ".join(sorted(its[0].keys())))
        vistos = 0
        for it in its:
            linhas.append(" | ".join(str(it.get(k, "")) for k in ("instituicao", "cod_conta", "conta", "coluna", "valor")))
            vistos += 1
            if vistos >= 60:
                linhas.append("...")
                break
        linhas.append("")
    tipo = "municipios" if len(str(ibge)) > 2 else "estados"
    try:
        t = capag_tabela(tipo)
    except Exception as e:
        t = None
        linhas.append("CAPAG erro: " + erro_txt(e))
    linhas.append(f"== CAPAG {tipo}: " + (t["nome"] + " " + t["url"] if t else "nao encontrada"))
    if t:
        for i, r in enumerate(t["rows"][:8]):
            linhas.append(f"linha {i}: " + " | ".join(str(x) for x in r))
        for r in t["rows"]:
            if any(digitos(str(x).split(".")[0]) in (str(ibge), str(ibge)[:6]) for x in r):
                linhas.append("ENTE: " + " | ".join(str(x) for x in r))
                break
    return "\n".join(linhas)


def diagnostico_federal(cnpj):
    """Mostra o que o Portal da Transparência responde, sem expor a chave."""
    chave = os.environ.get("PORTAL_TRANSPARENCIA_CHAVE", "")
    if not chave:
        return "Sem chave configurada no servidor."
    H = {"chave-api-dados": chave}
    info = consulta_cnpj(digitos(cnpj))
    linhas = [f"DIAGNOSTICO FEDERAL {info['cnpj']} {info['razao_social']} ({info.get('nome_fantasia')})", ""]
    lista = lista_orgaos_siafi(chave, espera=20)
    linhas.append(f"Lista de órgãos: {'pronta, ' + str(len(lista)) + ' órgãos' if lista is not None else 'baixando'}"
                  f" (páginas lidas: {_orgaos['paginas']}) {('erro: ' + _orgaos['erro']) if _orgaos['erro'] else ''}")
    if lista is None:
        linhas.append("Abra esta página de novo em 1 ou 2 minutos.")
        return "\n".join(linhas)
    alvo, cands = achar_orgao_siafi(info, chave)
    linhas.append("ESCOLHIDO: " + (json.dumps(alvo, ensure_ascii=False) if alvo else "nenhum"))
    for c in cands:
        linhas.append(f"   {parecido(info['razao_social'], limpar_nome_siafi(c.get('descricao'))):.2f}  {c.get('codigo')} {c.get('descricao')}")
    if alvo:
        ano = date.today().year - 1
        for param in ("orgao", "orgaoSuperior"):
            url = f"{PORTAL}/despesas/por-orgao?" + urllib.parse.urlencode({"ano": ano, param: alvo["codigo"], "pagina": 1})
            try:
                r = http_get(url, H)
                linhas.append(f"== despesas/por-orgao {param}={alvo['codigo']} ano={ano}: {len(r or [])} itens")
                for c in (r or [])[:5]:
                    linhas.append("   " + json.dumps(c, ensure_ascii=False)[:400])
            except Exception as e:
                linhas.append(f"== despesas/por-orgao {param}: ERRO {erro_txt(e)}")
            time.sleep(0.5)
    return "\n".join(linhas)


# ----------------------------------------------------------------- servidor
# ================================================================ senha de acesso
# Usuário e senha ficam no Render (Environment → SITE_USUARIO e SITE_SENHA), iguais nos dois serviços
# (busca-licitacoes e consulta-orgaos).
# Assinantes entram pelo botão Score do NaMiraPregão (passe assinado, ver COOKIE_PASSE).
# Sem SITE_SENHA configurada, o site continua aberto como antes.
import hashlib
import hmac

COOKIE_ACESSO = "sl_acesso"
ABERTOS_SEM_SENHA = ("/entrar", "/sair", "/tarefa/email")


def _senha_site():
    return os.environ.get("SITE_SENHA", "").strip()


def _usuario_site():
    return os.environ.get("SITE_USUARIO", "").strip().lower()


LOGO_ENTRAR = "data:image/png;base64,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"


def _token_site():
    chave = (_usuario_site() + "\n" + _senha_site()).encode("utf-8")
    return hmac.new(chave, b"sigalicita-acesso-v1", hashlib.sha256).hexdigest()


def _host(handler):
    return (handler.headers.get("Host") or "").split(":")[0].lower()


# Assinantes do NaMiraPregão: o login deles (cookie sl_conta) vale aqui quando os dois sites estão no mesmo domínio.
# O Score pergunta ao NaMiraPregão se a conta está em dia (teste grátis ou assinatura paga) e guarda a resposta por 5 minutos.
COOKIE_CONTA = "sl_conta"
SIGALICITA_URL = os.environ.get("SIGALICITA_URL", "https://namirapregao.com.br").rstrip("/")
if "sigalicita.com.br" in SIGALICITA_URL:  # endereço antigo, que saiu do ar
    SIGALICITA_URL = "https://namirapregao.com.br"

# Passe: o botão Score do NaMiraPregão manda ?passe=<validade>.<assinatura> (vale 2 minutos).
# O Score confere com a mesma chave (SITE_USUARIO + SITE_SENHA, iguais nos dois serviços) e guarda o próprio cookie por 12 horas.
COOKIE_PASSE = "sl_passe"


def _assinar(tipo, exp):
    return hmac.new(_token_site().encode(), (tipo + "|" + str(exp)).encode(), hashlib.sha256).hexdigest()


def _passe_ok(valor, tipo):
    exp, _, sig = (valor or "").partition(".")
    return bool(_senha_site()) and exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _assinar(tipo, exp))


def _link_site(volta):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(volta or "/").query)
    cnpj = re.sub(r"\D", "", (q.get("cnpj") or [""])[0])[:14]
    return SIGALICITA_URL + "/score" + ("?cnpj=" + cnpj if cnpj else "")
_conta_ok = {}


def _conta_liberada(valor):
    c = _conta_ok.get(valor)
    if c and time.time() - c[0] < 300:
        return c[1]
    try:
        req = urllib.request.Request(SIGALICITA_URL + "/api/conta-ok", headers={"Cookie": f"{COOKIE_CONTA}={valor}", "User-Agent": "NaMiraScore"})
        with urllib.request.urlopen(req, timeout=10) as r:
            ok = bool(json.loads(r.read().decode() or "{}").get("ok"))
    except Exception:
        ok = bool(c and c[1])  # NaMiraPregão fora do ar: mantém a última resposta
    if len(_conta_ok) > 5000:
        _conta_ok.clear()
    _conta_ok[valor] = (time.time(), ok)
    return ok


def _logado(handler):
    if not _senha_site():
        return True
    for parte in (handler.headers.get("Cookie") or "").split(";"):
        nome, _, valor = parte.strip().partition("=")
        if nome == COOKIE_ACESSO and hmac.compare_digest(valor, _token_site()):
            return True
        if nome == COOKIE_PASSE and _passe_ok(valor, "score-cookie"):
            return True
        if nome == COOKIE_CONTA and valor.count(".") == 2 and _conta_liberada(valor):
            return True
    return False


def _cookie_acesso(handler, valor, segundos):
    host = _host(handler)
    extra = "; Domain=.sigalicita.com.br" if host.endswith("sigalicita.com.br") else ""
    if host.endswith("sigalicita.com.br") or host.endswith(".onrender.com"):
        extra += "; Secure"
    return f"{COOKIE_ACESSO}={valor}; Path=/; Max-Age={segundos}; HttpOnly; SameSite=Lax{extra}"


def _volta_segura(v):
    v = str(v or "/")
    return v if v.startswith("/") and not v.startswith("//") and "\n" not in v and "\r" not in v else "/"


def _pagina_entrar(volta="/", erro=False):
    from html import escape as e
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NaMiraScore · Entrar</title>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<meta name="robots" content="noindex">
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1422;color:#e8eef8;font:16px system-ui,-apple-system,"Segoe UI",sans-serif;padding:16px;box-sizing:border-box}}
.box{{width:100%;max-width:360px;background:#151f32;border:1px solid #26344f;border-radius:18px;padding:28px 24px;box-shadow:0 10px 30px rgba(0,0,0,.35)}}
.logo{{display:block;width:auto;height:72px;max-width:100%;margin:0 auto 14px}}
p{{margin:0 0 20px;color:#94a3bb;font-size:14px;text-align:center}}
label{{display:block;font-size:13px;font-weight:600;color:#94a3bb;margin-bottom:6px}}
input{{width:100%;box-sizing:border-box;font:inherit;padding:12px 14px;border-radius:10px;border:1px solid #31415f;background:#0d1422;color:#e8eef8}}
input:focus{{outline:2px solid #38bdf8;border-color:#38bdf8}}
input:-webkit-autofill,input:-webkit-autofill:hover,input:-webkit-autofill:focus{{-webkit-box-shadow:0 0 0 1000px #0d1422 inset!important;box-shadow:0 0 0 1000px #0d1422 inset!important;-webkit-text-fill-color:#e8eef8!important;caret-color:#e8eef8;transition:background-color 9999s ease-out 0s}}
html{{color-scheme:dark}}
.sw{{position:relative}} .sw input{{padding-right:48px}}
.olho{{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:38px!important;height:38px;margin:0!important;padding:0!important;border-radius:8px!important;background:transparent!important;font-size:18px;line-height:1;cursor:pointer}}
.olho:hover{{background:#26344f!important}}
.olho{{color:#c9d5ea;display:grid;place-items:center}}.olho:hover{{color:#fff}}.olho .f,.olho.on .a{{display:none}}.olho.on .f{{display:block}}
button{{width:100%;margin-top:14px;font:inherit;font-weight:800;padding:12px;border:0;border-radius:10px;background:#38bdf8;color:#06243a;cursor:pointer}}
.erro{{background:#371a1c;border:1px solid #7a2f2f;color:#f6766f;border-radius:10px;padding:10px 12px;font-size:14px;margin-bottom:14px}}
</style></head><body><form class="box" method="post" action="/entrar">
<img class="logo" src="{LOGO_ENTRAR}" alt="NaMiraPregão"><p>Área restrita. Entre com o seu e-mail e senha.</p>
{f'<div class="erro">{erro if isinstance(erro, str) else "E-mail ou senha incorretos. Tente de novo."}</div>' if erro else ''}
<label for="u">E-mail</label><input id="u" name="usuario" type="email" inputmode="email" autocomplete="username" autocapitalize="none" placeholder="seu@email.com" autofocus required>
<label for="s" style="margin-top:12px">Senha</label>
<div class="sw"><input id="s" name="senha" type="password" autocomplete="current-password" required>
<button type="button" class="olho" id="olho" aria-label="Mostrar senha" title="Mostrar senha" onclick="var s=document.getElementById('s'),v=s.type==='password';s.type=v?'text':'password';this.setAttribute('aria-label',v?'Esconder senha':'Mostrar senha');this.title=this.getAttribute('aria-label');this.classList.toggle('on',v);"><svg class="a" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg><svg class="f" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.6 5.1A10 10 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-2.6 3.5M6.6 6.6C3.7 8.4 2 12 2 12s3.5 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/><path d="M2 2l20 20"/></svg></button></div>
<input type="hidden" name="volta" value="{e(_volta_segura(volta))}">
<button type="submit">Entrar</button>
<p style="margin:16px 0 0">Assinante do NaMiraPregão? <a href="{e(_link_site(volta))}" style="color:#38bdf8;font-weight:700">Entre pelo NaMiraPregão</a></p></form></body></html>"""


def _barrar_sem_senha(handler, caminho):
    """Devolve True se respondeu (pediu a senha); False se pode seguir."""
    if caminho in ABERTOS_SEM_SENHA or _logado(handler):
        return False
    if caminho.startswith("/api/"):
        corpo = b'{"erro": "acesso restrito: entre com a senha"}'
        handler.send_response(401)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
    else:  # quem não entrou vai para o login do NaMiraPregão, que devolve para cá já com o passe
        _redirecionar(handler, _link_site(handler.path))
        return True
    handler.send_header("Content-Length", str(len(corpo)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(corpo)
    return True


def _enviar_html(handler, html):
    corpo = html.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(corpo)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(corpo)


def _redirecionar(handler, destino, cookie=None):
    handler.send_response(303)
    handler.send_header("Location", destino)
    for c in ([cookie] if isinstance(cookie, str) else cookie or []):
        handler.send_header("Set-Cookie", c)
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def _tratar_entrar_sair(handler):
    """POST /entrar (confere a senha) e GET /sair. Devolve True se tratou."""
    caminho = urllib.parse.urlparse(handler.path).path
    if handler.command == "GET" and caminho == "/sair":  # sai dos dois sites (o NaMiraPregão apaga o login de assinante)
        apaga = _cookie_acesso(handler, "", 0)
        _redirecionar(handler, SIGALICITA_URL + "/sair" if _host(handler).endswith("sigalicita.com.br") else "/", [apaga, apaga.replace(COOKIE_ACESSO + "=", COOKIE_PASSE + "=", 1)])
        return True
    if handler.command == "GET" and caminho == "/entrar":  # entrada pela senha do site (administração)
        if _logado(handler):
            _redirecionar(handler, "/")
        else:
            _enviar_html(handler, _pagina_entrar("/"))
        return True
    if handler.command == "POST" and caminho == "/entrar":
        tam = min(int(handler.headers.get("Content-Length") or 0), 4000)
        dados = urllib.parse.parse_qs(handler.rfile.read(tam).decode("utf-8", "replace"))
        senha = (dados.get("senha") or [""])[0]
        usuario = (dados.get("usuario") or [""])[0].strip().lower()
        volta = _volta_segura((dados.get("volta") or ["/"])[0])
        if _senha_site() and hmac.compare_digest(senha.strip(), _senha_site()) and (not _usuario_site() or hmac.compare_digest(usuario, _usuario_site())):
            _redirecionar(handler, volta, _cookie_acesso(handler, _token_site(), 30 * 86400))
        else:
            time.sleep(1.5)  # deixa tentativa por tentativa mais lenta
            corpo = _pagina_entrar(volta, erro=True).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(corpo)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            handler.wfile.write(corpo)
        return True
    return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("  " + (fmt % args) + "\n")

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def do_POST(self):
        if not _tratar_entrar_sair(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        # endereço antigo (.onrender.com): leva para o endereço novo (o e-mail diário continua no antigo)
        if _host(self).endswith(".onrender.com") and u.path in ("/", "/index.html", "/licitacao"):
            return _redirecionar(self, "https://score.sigalicita.com.br" + self.path)
        q_passe = [v for k, v in urllib.parse.parse_qsl(u.query) if k == "passe"]
        if q_passe:  # veio do botão Score do NaMiraPregão: guarda o login e tira o passe do endereço
            resto = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(u.query) if k != "passe"])
            destino = u.path + ("?" + resto if resto else "")
            if not _passe_ok(q_passe[0], "score-passe"):  # passe vencido ou chave diferente: mostra a entrada (sem voltar ao site, para não ficar em círculo)
                return _enviar_html(self, _pagina_entrar(destino, erro="O link de entrada venceu. Clique em Entre pelo NaMiraPregão para abrir de novo."))
            exp = int(time.time()) + 12 * 3600
            cookie = _cookie_acesso(self, f"{exp}.{_assinar('score-cookie', exp)}", 12 * 3600).replace(COOKIE_ACESSO + "=", COOKIE_PASSE + "=", 1)
            return _redirecionar(self, destino, cookie)
        if _tratar_entrar_sair(self) or _barrar_sem_senha(self, u.path):
            return
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGINA, "text/html; charset=utf-8")
        if u.path == "/diagnostico":
            q = urllib.parse.parse_qs(u.query)
            try:
                txt = diagnostico(q.get("ibge", ["3550308"])[0], q.get("ano", [str(date.today().year - 1)])[0])
            except Exception as e:
                txt = "ERRO: " + erro_txt(e)
            return self._send(200, txt, "text/plain; charset=utf-8")
        if u.path == "/diagnostico-federal":
            q = urllib.parse.parse_qs(u.query)
            try:
                txt = diagnostico_federal(q.get("cnpj", ["00399857000126"])[0])
            except Exception as e:
                txt = "ERRO: " + erro_txt(e)
            return self._send(200, txt, "text/plain; charset=utf-8")
        if u.path == "/diagnostico-prazo":
            q = urllib.parse.parse_qs(u.query)
            ibge = digitos(q.get("ibge", ["3550308"])[0])
            linhas = [f"DIAGNOSTICO PRAZO ente={ibge}"]
            try:
                pz = prazo_ente(ibge)
                linhas.append("resultado: " + json.dumps(pz, ensure_ascii=False))
                hoje = date.today()
                for ano, per in [(hoje.year, n) for n in range(6, 0, -1)] + [(hoje.year - 1, 6)]:
                    if ano == hoje.year and per * 2 > hoje.month + 1:
                        continue
                    its = siconfi("rreo", {"an_exercicio": ano, "nr_periodo": per, "co_tipo_demonstrativo": "RREO",
                                           "no_anexo": "RREO-Anexo 01", "id_ente": ibge})
                    linhas.append(f"== RREO {ano} bimestre {per}: {len(its)} itens")
                    if its:
                        for it in its:
                            cn = norm(it.get("conta"))
                            if cn.startswith(("outras despesas correntes", "investimentos", "despesas correntes", "total")):
                                linhas.append(f"   {it.get('conta')} | {it.get('coluna')} | {it.get('valor')}")
                        break
            except Exception as e:
                linhas.append("ERRO: " + erro_txt(e))
            return self._send(200, "\n".join(linhas[:200]), "text/plain; charset=utf-8")
        if u.path == "/diagnostico-pncp":
            q = urllib.parse.parse_qs(u.query)
            cn = digitos(q.get("cnpj", ["46395000000139"])[0])
            fim = date.today()
            linhas = [f"DIAGNOSTICO PNCP {cn}"]
            for dias in (365, 90, 30):
                t0 = time.time()
                try:
                    d = pncp_pagina(cn, fim - timedelta(days=dias), fim, 1, 10, timeout=60, tentativas=1)
                    linhas.append(f"{dias} dias: {time.time() - t0:.1f}s total={(d or {}).get('totalRegistros')} paginas={(d or {}).get('totalPaginas')}")
                except Exception as e:
                    linhas.append(f"{dias} dias: ERRO depois de {time.time() - t0:.1f}s: {erro_txt(e)}")
            return self._send(200, "\n".join(linhas), "text/plain; charset=utf-8")
        if u.path == "/api/consulta":
            q = urllib.parse.parse_qs(u.query)
            try:
                res = consultar_rapido(q.get("cnpj", [""])[0], q.get("chave", [""])[0].strip())
                return self._send(200, json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return self._send(400, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            except Exception as e:
                return self._send(502, json.dumps({"erro": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
        self._send(404, "não encontrado", "text/plain; charset=utf-8")


PAGINA = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NaMiraScore · Consulta Pagador Público</title>
<script>try{if(localStorage.getItem("score_tema")==="claro")document.documentElement.setAttribute("data-theme","light")}catch(e){}</script>
<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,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">
<link rel="apple-touch-icon" href="data:image/png;base64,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">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap">
<style>
/* Layout: painel escuro azul-marinho — busca no topo, ficha do órgão com números, abas, nota em círculo */
:root{
  --bg:#0d1422; --surface:#151f32; --surface2:#1b2740; --line:#26344f; --line2:#31415f;
  --ink:#e8eef8; --muted:#94a3bb; --dim:#6b7a93;
  --accent:#38bdf8; --accent-ink:#06243a; --accent-soft:#12324a;
  --good:#3ecf8e; --good-bg:#0f2e24; --good-line:#1f6b4c;
  --warn:#f5b94a; --warn-bg:#33270f; --warn-line:#6e5317;
  --bad:#f6766f; --bad-bg:#371a1c; --bad-line:#7a2f2f;
  --note:#f08a4b; --note-bg:#33201a; --note-line:#6b3a22;
  --font:"Plus Jakarta Sans",system-ui,-apple-system,"Segoe UI",sans-serif;
  --r:14px; color-scheme:dark;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--font);-webkit-font-smoothing:antialiased}
.wrap{max-width:1000px;margin:0 auto;padding-block:28px 64px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));display:grid;gap:20px}
a{color:var(--accent)}
button{font-family:inherit}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.num{font-variant-numeric:tabular-nums}

/* topo */
:root[data-theme="light"]{--bg:#f3f6fb;--surface:#ffffff;--surface2:#eef2f8;--line:#d8e0eb;--line2:#c5d0df;--ink:#132033;--muted:#526179;--dim:#7a889e;--accent:#0a7fc0;--accent-ink:#ffffff;--accent-soft:#e2f1fb;--good:#16803c;--good-bg:#e4f5ea;--good-line:#9fd5b3;--warn:#8a4b00;--warn-bg:#fdf1dc;--warn-line:#e8c27a;--bad:#c2302f;--bad-bg:#fde8e7;--bad-line:#f0aaa6;--note:#b04a12;--note-bg:#fdece2;--note-line:#efb592;color-scheme:light}
.marca.marca-clara{display:none}
:root[data-theme="light"] .marca{display:none}
:root[data-theme="light"] .marca.marca-clara{display:block}
.top{position:relative;padding-right:52px}
.tema{position:absolute;right:0;top:0;width:40px;height:40px;display:grid;place-items:center;border-radius:10px;border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer;padding:0}
.tema:hover{color:var(--ink);border-color:var(--muted)}
.top{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.marca{height:75px;width:auto;max-width:100%;display:block}
.top-t{border-left:1px solid var(--line2);padding-left:18px;min-width:0}
.logo{width:38px;height:38px;border-radius:10px;background:var(--accent-soft);display:grid;place-items:center;color:var(--accent);flex:none}
.top h1{font-size:20px;font-weight:800;margin:0;letter-spacing:-.01em}
.top p{margin:0;color:var(--muted);font-size:13px}

/* busca */
.busca{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:18px;display:grid;gap:12px}
.campo{display:flex;gap:10px;flex-wrap:wrap}
.campo .in{flex:1 1 280px;min-width:0;position:relative}
.campo svg{position:absolute;left:14px;top:50%;transform:translateY(-50%);color:var(--dim)}
input{width:100%;font:600 18px var(--font);font-variant-numeric:tabular-nums;padding:13px 14px 13px 44px;border:1px solid var(--line2);border-radius:10px;background:var(--bg);color:var(--ink)}
input::placeholder{color:var(--dim)}
input.chave{font-size:14px;font-weight:500;padding-left:14px}
.btn{font-weight:700;font-size:15px;padding:13px 24px;border-radius:10px;border:0;background:var(--accent);color:var(--accent-ink);cursor:pointer}
.btn:disabled{opacity:.6;cursor:wait}
.btn-o{font-weight:700;font-size:14px;padding:9px 16px;border-radius:10px;border:1px solid var(--accent);background:transparent;color:var(--accent);cursor:pointer}
.ex{display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:13px;color:var(--muted)}
.chip-ex{background:var(--surface2);border:1px solid var(--line2);color:var(--ink);padding:5px 12px;border-radius:999px;font-size:13px;font-weight:500;cursor:pointer}
.chip-ex:hover{border-color:var(--accent)}
details.chv summary{cursor:pointer;color:var(--muted);font-size:13px}
details.chv .campo{margin-top:10px}
.hint{font-size:13px;color:var(--muted);margin:6px 0 0}

/* ficha */
.ficha{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:22px;display:grid;gap:20px;min-width:0}
.cab{display:flex;gap:16px;justify-content:space-between;align-items:flex-start;flex-wrap:wrap}
.cab-t{min-width:0;flex:1 1 380px}
.cab h2{margin:0;color:var(--accent);font-size:17px;font-weight:800;text-transform:uppercase;line-height:1.35;text-wrap:balance}
.cab .sub{color:var(--muted);font-size:13px;margin-top:4px}
.badges{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;padding:5px 12px;border-radius:999px;background:var(--accent-soft);color:var(--accent);white-space:nowrap}
.badge.ok{background:var(--good-bg);color:var(--good)} .badge.no{background:var(--bad-bg);color:var(--bad)}
hr.sep{border:0;border-top:1px solid var(--line);margin:0}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:18px}
.stat .lb{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:13px}
.stat .v{font-size:22px;font-weight:800;margin-top:4px;line-height:1.2}
.stat .s{color:var(--muted);font-size:12.5px;margin-top:2px}
.c-bom{color:var(--good)} .c-regular{color:var(--warn)} .c-ruim{color:var(--bad)} .c-sem_dados{color:var(--muted)} .c-acc{color:var(--accent)}

/* abas */
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none}
.tab{background:none;border:0;color:var(--ink);font-weight:600;font-size:15px;padding:10px 14px 12px;cursor:pointer;border-bottom:2px solid transparent;white-space:nowrap}
.tab[aria-selected="true"]{color:var(--note);border-bottom-color:var(--note)}
.tab:hover{color:var(--accent)}
.painel{display:grid;gap:18px;min-width:0}

/* faixa */
.faixa{display:flex;gap:12px;align-items:flex-start;padding:14px 16px;border-radius:10px;border:1px solid var(--line-c);background:var(--bg-c)}
.faixa b{display:block;font-size:16px}
.faixa p{margin:2px 0 0}
.faixa svg{flex:none;margin-top:2px;color:var(--c)}
.t-bom{--c:var(--good);--bg-c:var(--good-bg);--line-c:var(--good-line)}
.t-regular,.t-atencao{--c:var(--warn);--bg-c:var(--warn-bg);--line-c:var(--warn-line)}
.t-ruim{--c:var(--bad);--bg-c:var(--bad-bg);--line-c:var(--bad-line)}
.t-sem_dados,.t-neutro{--c:var(--muted);--bg-c:var(--surface2);--line-c:var(--line2)}

/* score */
.sec-h{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.sec-h h3{margin:0;color:var(--accent);font-size:16px;font-weight:700}
.sec-h p{margin:2px 0 0;color:var(--muted);font-size:13px}
.score{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:20px;align-items:center}
.score-l{display:flex;gap:18px;align-items:center}
.gauge{position:relative;width:104px;height:104px;flex:none}
.gauge svg{transform:rotate(-90deg)}
.gauge .n{position:absolute;inset:0;display:grid;place-items:center;text-align:center;line-height:1}
.gauge .n b{font-size:30px;font-weight:800;display:block}
.gauge .n span{font-size:12px;color:var(--muted)}
.score-l .nv{font-size:26px;font-weight:800;line-height:1.1}
.score-l .det{font-size:13px;color:var(--muted);margin:4px 0 8px}
.score-l .det b{color:var(--ink)}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{font-size:12.5px;font-weight:600;padding:4px 10px;border-radius:999px;background:var(--bg-c);color:var(--c);border:1px solid var(--line-c)}
.nota{background:var(--note-bg);border:1px solid var(--note-line);border-radius:10px;padding:14px 16px}
.nota b{display:flex;gap:6px;align-items:center;color:var(--note);font-size:15px}
.nota p{margin:6px 0 0;font-size:14px;color:var(--ink)}
ul.porque{margin:0;padding-left:18px;display:grid;gap:4px;color:var(--ink)}
.box{background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}
.box h4{margin:0 0 10px;font-size:15px}

/* gráfico e tabelas */
svg text{fill:var(--muted);font:11px var(--font)}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{font-size:12px;font-weight:600;color:var(--muted)}
td.obj{white-space:normal;text-align:left;min-width:300px;max-width:440px;font-size:13px;color:var(--muted)}
td.forn{white-space:normal;text-align:left;min-width:200px;max-width:280px}
td.forn small{display:block;color:var(--dim);font-size:12px}
.resumo-pncp{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-weight:700;font-size:12.5px;background:var(--bg-c);color:var(--c)}
.capag-big{display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.capag-big .letra{width:84px;height:84px;border-radius:16px;display:grid;place-items:center;font-size:40px;font-weight:800;background:var(--bg-c);color:var(--c);border:1px solid var(--line-c)}
.grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.mini{background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:12px}
.mini span{display:block;font-size:12.5px;color:var(--muted)}
.mini b{font-size:20px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px 22px}
.meta div span{display:block;font-size:12px;color:var(--muted)}
.meta div{min-width:0;overflow-wrap:anywhere}

.aviso{background:var(--warn-bg);border:1px solid var(--warn-line);padding:12px 14px;border-radius:10px;font-size:14px}
.erro{background:var(--bad-bg);border:1px solid var(--bad-line);padding:14px 16px;border-radius:var(--r)}
.carregando{display:flex;gap:12px;align-items:center;color:var(--muted);background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:20px}
.spin{width:20px;height:20px;border:2px solid var(--line2);border-top-color:var(--accent);border-radius:50%;animation:g .8s linear infinite;flex:none}
@keyframes g{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation:none}}
.metodo{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:16px 18px;color:var(--muted);font-size:14px}
.metodo summary{cursor:pointer;color:var(--ink);font-weight:700}
.metodo p{margin:10px 0 0;max-width:75ch}
footer{font-size:12px;color:var(--dim)}

@media (max-width:760px){
  .stats{grid-template-columns:repeat(2,minmax(0,1fr))}
  td.obj{min-width:220px}
  .score{grid-template-columns:1fr}
  .badges{justify-content:flex-start}
}
@media (max-width:420px){.score-l{flex-direction:column;align-items:flex-start}}
@media (max-width:560px){.top-t{border-left:0;padding-left:0}.marca{height:60px}}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <img class="marca" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAsEAAADICAYAAAAJITyVAAAQAElEQVR4AeydCXxfRbXHz7lJ9yUJqEABKQ9oktKmKiCrQFW6JWkFQURB4CmK7FVQQIQiIqIgBRfAFdCniIBAkm6yPWRVn0hbm6SAiNKyCVnaplty5/0mbUqW/3LX//r7f+bk/u/cmTNnvjO599y5c+fvCD8kQAIkQAIkQAIkQAIkUGQE6AQXWYOzuiRAApYAhQRIgARIoNgJ0Aku9h7A+pMACZAACZAACRQHAdZyAAE6wQNwcIcESIAESIAESIAESKAYCNAJLoZWZh1JQIQMSIAESIAESIAE+hGgE9wPBr+SAAmQAAmQAAkUEgHWhQSSE6ATnJwNj5AACZAACZAACZAACRQoATrBBdqwrJYIGZAACZAACZAACZBAMgJ0gpORYTwJkAAJkAAJ5B8BWkwCJOCRAJ1gj6CYjARIgARIgARIgARIoHAI0AkunLYUYV1IgARIgARIgARIgAQ8EaAT7AkTE5EACZAACeQqAdpFAiRAAkEI0AkOQo15SIAESIAESIAESIAE8ppAnjvBec2expMACZAACZAACZAACWSJAJ3gLIFnsSRAAiQQmAAzkgAJkAAJhCZAJzg0QiogARIgARIgARIgARKIm0DU+ukER02U+kiABEiABEiABEiABHKeAJ3gnG8iGkgCJCBCBiRAAiRAAiQQLQE6wdHypDYSIAESIAESIAESiIYAtcRKgE5wrHipnARIgARIgARIgARIIBcJ0AnOxVahTSQgQgYkQAIkQAIkQAIxEqATHCNcqiYBEiABEiABEvBDgGlJIHME6ARnjjVLIgESIAESIAESIAESyBECdIJzpCFohggZkAAJkAAJkAAJkECmCNAJzhRplkMCJEACJEACQwkwhgRIIEsE6ARnCTyLJQESIAESIAESIAESyB4BOsHZYy/CskmABEiABEiABEiABLJCgE5wVrCzUBIgARIoXgKsOQmQAAnkAgE6wbnQCrSBBEiABEiABEiABEggowQy7ARntG4sjARIgARIgARIgARIgAQSEqATnBALI0mABEggQgJURQIkQAIkkHME6ATnXJPQIBIgARIgARIgARLIfwK5XgM6wbneQrSPBEiABEiABEiABEggcgJ0giNHSoUkQAIiZEACJEACJEACuU2ATnButw+tIwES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AiRAAiRAAlkmQCc4ZAPAsX0D8kNILWT6IJmL/R9D3ghZDLOTQKQEqIwESIAESIAEip0AneBi7wGsPwmQAAmQAAkUBwHWkgQGEKATPAAHd0iABEiABEiABEiABIqBAJ3gYmhl1lGEDEiABEiABEiABEigHwE6wf1g8CsJkAAJkAAJFBIB1oUESCA5ATrBydnwCAmQAAmQAAmQAAmQQIESoBNcoA0rwoqRAAmQAAmQAAmQAAkkI0AnOBkZxpMACZAACeQfAVpMAiRAAh4J0An2CIrJSIAESIAESIAESIAECodAITnBhdMqrAkJkAAJkAAJkAAJkECsBOgEx4qXykmABEggbgLUTwIkQAIkEIQAneAg1JiHBEiABEiABEiABEggewQiKJlOcAQQqYIESIAESIAESIAESCC/CNAJzq/2orUkQAIiZEACJEACJEACoQnQCQ6NkApIgARIgARIgARIIG4C1B81ATrBUROlPhIgARIgARIgARIggZwnQCc455uIBpKACBmQAAmQAAmQAAlES4BOcLQ8qY0ESIAESIAESCAaAtRCArESoBMcK14qJwESIAESIAESIAESyEUCdIJzsVVokwgZkAAJkAAJkAAJkECMBOgExwiXqkmABEiABEjADwGmJQESyBwBOsGZY82SSIAESIAESIAESIAEcoQAneAcaQgRGkICJEACJEACJEACJJApAnSCM0Wa5ZAACZAACQwlwBgSIAESyBIBOsFZAs9iSYAESIAESIAESIAEskcgm05w9mrNkkmABEiABEiABEiABIqaAJ3gom5+Vp4ESCDzBFgiCZAACZBALhCgE5wLrUAbSIAESIAESIAESKCQCeRg3egE52Cj0CQSIAESIAESIAESIIF4CdAJjpcvtZMACYiQAQmQAAmQAAnkHAE6wTnXJDSIBEiABEiABEgg/wmwBrlOgE5wrrcQ7SMBEiABEiABEiABEoicAJ3gyJFSIQmIkAEJkAAJkAAJkEBuE6ATnNvtQ+tIgARIgARIIF8I0E4SyCsCdILzqrloLAmQAAmQAAmQAAmQQBQE6ARHQZE6RMiABEiABEiABEiABPKIAJ3gPGosmkoCJEACJJBbBGgNCZBA/hKgE5y/bUfLSYAESIAESIAESIAEAhKgExwQnAgzkgAJkAAJkAAJkAAJ5CsBOsH52nK0mwRIgASyQYBlkgAJkECBEKATXCANyWqQAAmQAAmQAAmQAAl4J+DHCfaulSlJgARIgARIgARIgARIIIcJ0AnO4cahaSRAArlAgDaQAAmQAAkUIgE6wYXYqqwTCZAACZAACZAACYQhUAR56QQXQSOziiRAAiRAAiRAAiRAAgMJ/D8AAAD//0MZ7oQAAAAGSURBVAMAZ5Jt6n6I1sYAAAAASUVORK5CYII=" alt="NaMiraScore" width="264" height="75"><img class="marca marca-clara" src="data:image/png;base64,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" alt="NaMiraScore" width="264" height="75">
    <div class="top-t"><h1>Consulta Pagador Público</h1><p>Veja se um órgão do governo costuma pagar os fornecedores em dia</p></div>
    <button class="tema" id="tema" type="button" title="Versão clara / escura" aria-label="Trocar versão clara ou escura"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
  </div>

  <form class="busca" id="f" autocomplete="off">
    <div class="campo">
      <div class="in">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input id="cnpj" inputmode="numeric" placeholder="Digite o CNPJ do órgão" maxlength="18" aria-label="CNPJ do órgão" required>
      </div>
      <button class="btn" id="btn" type="submit">Consultar</button>
    </div>
    <div class="ex">Exemplos:
      <button type="button" class="chip-ex" data-cnpj="46395000000139">Prefeitura de São Paulo</button>
      <button type="button" class="chip-ex" data-cnpj="42498733000148">Prefeitura do Rio de Janeiro</button>
    </div>
    <details class="chv">
      <summary>Órgão federal? Informe a chave do Portal da Transparência (opcional)</summary>
      <div class="campo"><input id="chave" class="chave" placeholder="Cole aqui a chave de acesso" aria-label="Chave do Portal da Transparência"></div>
      <p class="hint">A chave é gratuita: cadastre-se em <a href="https://portaldatransparencia.gov.br/api-de-dados/cadastrar-email" target="_blank" rel="noopener">portaldatransparencia.gov.br/api-de-dados</a> com sua conta gov.br. Ela fica salva só neste navegador.</p>
    </details>
  </form>

  <main id="out" aria-live="polite" style="display:grid;gap:20px"></main>

  <details class="metodo">
    <summary>Como a nota é calculada</summary>
    <p><b>Contas que ficaram para o ano seguinte</b> (restos a pagar processados) são serviços e compras que o fornecedor já entregou e o órgão já aprovou, mas não pagou no ano. É a dívida mais direta com quem vende para o governo.</p>
    <p>A nota de 0 a 100 parte do percentual dessas contas que foi pago nos últimos 3 anos (Declaração de Contas Anuais, anexo I-F, no SICONFI). Ela também considera o pagamento de despesas antigas aprovadas durante o ano, desconta as contas canceladas sem pagar e ajusta pela nota CAPAG do Tesouro Nacional (A soma, C e D tiram pontos).</p>
    <p><b>80 ou mais:</b> bom pagador. <b>60 a 79:</b> regular. <b>Abaixo de 60:</b> mau pagador.</p>
    <p>Secretarias, autarquias e câmaras usam as contas do município ou estado a que pertencem. A nota é uma leitura dos dados públicos e não é uma certificação oficial.</p>
  </details>
  <footer>Dados: Receita Federal (via BrasilAPI), SICONFI e Tesouro Transparente (Tesouro Nacional), Portal da Transparência (CGU).</footer>
</div>

<script>
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const brl = v => v == null ? "—" : new Intl.NumberFormat("pt-BR",{style:"currency",currency:"BRL",notation:"compact",maximumFractionDigits:1}).format(v);
const pct = (v, d=1) => v == null ? "—" : v.toLocaleString("pt-BR",{maximumFractionDigits:d}) + "%";
const nivelAno = (p, c) => p == null ? "sem_dados" : (p >= 85 && (c||0) < 5) ? "bom" : (p >= 65 && (c||0) < 15) ? "regular" : "ruim";
const nivelCapag = n => !n ? "neutro" : n[0] === "A" ? "bom" : n[0] === "B" ? "neutro" : n[0] === "C" ? "atencao" : "ruim";
const mascara = v => { const d = v.replace(/\D/g,"").slice(0,14);
  return d.replace(/^(\d{2})(\d)/,"$1.$2").replace(/^(\d{2})\.(\d{3})(\d)/,"$1.$2.$3").replace(/\.(\d{3})(\d)/,".$1/$2").replace(/(\d{4})(\d)/,"$1-$2"); };
const data = s => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s || ""); return m ? `${m[3]}/${m[2]}/${m[1]}` : ""; };
const ESFERA = {municipal:"Órgão municipal", estadual:"Órgão estadual", federal:"Órgão federal", publico:"Órgão público", privado:"Não é órgão público"};
const ICON = {
  ok:'<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="12" r="10"/><path d="m8 12 3 3 5-6" stroke="var(--bg)" stroke-width="2.2" fill="none" stroke-linecap="round"/></svg>',
  alerta:'<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2 1 21h22L12 2z"/><path d="M12 9v5M12 17.5v.5" stroke="var(--bg)" stroke-width="2.2" stroke-linecap="round"/></svg>',
  escudo:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6l-8-3z"/></svg>',
  barras:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>',
  doc:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 3H6v18h12V7l-4-4z"/><path d="M9 13h6M9 17h6"/></svg>',
  moeda:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M15 9.5c-.5-1-1.6-1.5-3-1.5-1.7 0-3 .8-3 2s1.3 1.7 3 2 3 .8 3 2-1.3 2-3 2c-1.4 0-2.5-.5-3-1.5M12 6v12"/></svg>',
  predio:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 21h18M4 10h16M12 3l8 5H4l8-5zM6 10v8M10 10v8M14 10v8M18 10v8"/></svg>',
  contrato:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 3H6v18h12V7l-4-4z"/><path d="M14 3v4h4M9 12h6M9 16h4"/></svg>',
  brilho:'<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l1.8 5.2L19 9l-5.2 1.8L12 16l-1.8-5.2L5 9l5.2-1.8zM19 14l.9 2.1L22 17l-2.1.9L19 20l-.9-2.1L16 17l2.1-.9z"/></svg>'
};

try { const k = localStorage.getItem("chave-portal"); if (k) $("#chave").value = k; } catch(e) {}
$("#cnpj").addEventListener("input", e => e.target.value = mascara(e.target.value));
document.querySelectorAll(".chip-ex").forEach(b => b.addEventListener("click", () => { $("#cnpj").value = mascara(b.dataset.cnpj); $("#f").requestSubmit(); }));

// Abrir já consultando: ?cnpj=00000000000000 (com ou sem pontuação)
setTimeout(() => {
  let c = "";
  try { c = new URLSearchParams(location.search).get("cnpj") || ""; } catch (e) {}
  if (!c) { const m = /cnpj=([\d./-]+)/.exec(location.hash); if (m) c = m[1]; }
  c = c.replace(/\D/g, "");
  if (c.length === 14) { $("#cnpj").value = mascara(c); $("#f").requestSubmit(); }
}, 0);

$("#f").addEventListener("submit", async ev => {
  ev.preventDefault();
  const cnpj = $("#cnpj").value.replace(/\D/g,"");
  if (cnpj.length !== 14) { $("#out").innerHTML = `<div class="erro">O CNPJ precisa ter 14 números.</div>`; return; }
  try { history.replaceState(null, "", "?cnpj=" + cnpj); } catch (e) {}
  const chave = $("#chave").value.trim();
  try { chave ? localStorage.setItem("chave-portal", chave) : localStorage.removeItem("chave-portal"); } catch(e) {}
  $("#btn").disabled = true;
  $("#out").innerHTML = `<div class="carregando"><div class="spin"></div>Consultando Receita Federal e Tesouro Nacional…</div>`;
  try {
    const r = await fetch(`/api/consulta?cnpj=${cnpj}&chave=${encodeURIComponent(chave)}`);
    const d = await r.json();
    if (!r.ok) throw new Error(d.erro || "Falha na consulta.");
    if (d.esfera !== "privado") d.pncp = {carregando: true};
    render(d);
    if (d.pncp) carregarPncp(d, cnpj);
  } catch (e) {
    $("#out").innerHTML = `<div class="erro"><b>Não deu para consultar.</b> ${esc(e.message)}</div>`;
  } finally { $("#btn").disabled = false; }
});

let consultaAtual = 0;
async function carregarPncp(d, cnpj) {
  const minha = ++consultaAtual;
  try {
    const r = await fetch(`/api/pncp?cnpj=${cnpj}&ente=${d.pncp_ente || ""}`);
    d.pncp = await r.json();
  } catch (e) {
    d.pncp = {erro: "O PNCP não respondeu. Tente de novo em alguns minutos."};
  }
  if (minha !== consultaAtual) return;  // o usuário já fez outra consulta
  const aba = (document.querySelector('.tab[aria-selected="true"]') || {}).dataset?.tab;
  render(d, aba);
}

function gauge(score, nivel) {
  const r = 44, c = 2 * Math.PI * r, v = score == null ? 0 : score;
  const cor = {bom:"var(--good)", regular:"var(--warn)", ruim:"var(--bad)"}[nivel] || "var(--dim)";
  return `<div class="gauge"><svg width="104" height="104" viewBox="0 0 104 104">
    <circle cx="52" cy="52" r="${r}" fill="none" stroke="var(--line)" stroke-width="9"/>
    <circle cx="52" cy="52" r="${r}" fill="none" stroke="${cor}" stroke-width="9" stroke-linecap="round" stroke-dasharray="${c * v / 100} ${c}"/>
  </svg><div class="n"><div><b class="num">${score == null ? "—" : score}</b><span>/100</span></div></div></div>`;
}

function grafico(hist) {
  const anos = hist.filter(h => h.pct_pago != null);
  if (!anos.length) return `<p class="hint">Sem declarações de contas anuais disponíveis para estes anos.</p>`;
  const W = 680, H = 230, L = 42, R = 10, T = 18, B = 28, ih = H - T - B, iw = W - L - R;
  const bw = Math.min(54, iw / anos.length * 0.56), step = iw / anos.length;
  const y = v => T + ih - Math.min(v, 100) / 100 * ih;
  let s = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Percentual pago por ano">`;
  for (const t of [0, 25, 50, 75, 100]) s += `<line x1="${L}" x2="${W-R}" y1="${y(t)}" y2="${y(t)}" stroke="var(--line)"/><text x="${L-8}" y="${y(t)+4}" text-anchor="end">${t}%</text>`;
  for (const [t, c] of [[85,"var(--good)"],[65,"var(--warn)"]]) s += `<line x1="${L}" x2="${W-R}" y1="${y(t)}" y2="${y(t)}" stroke="${c}" stroke-opacity=".7" stroke-dasharray="4 5"/>`;
  anos.forEach((h, i) => {
    const x = L + step * i + (step - bw) / 2, n = nivelAno(h.pct_pago, h.pct_cancelado);
    const cor = {bom:"var(--good)", regular:"var(--warn)", ruim:"var(--bad)"}[n];
    const hc = Math.min(h.pct_cancelado, 100 - Math.min(h.pct_pago,100)) / 100 * ih;
    s += `<rect x="${x}" y="${y(h.pct_pago)}" width="${bw}" height="${T+ih-y(h.pct_pago)}" fill="${cor}" rx="4"><title>${h.ano}: ${pct(h.pct_pago)} pago</title></rect>`;
    if (hc > 0.5) s += `<rect x="${x}" y="${y(h.pct_pago)-hc}" width="${bw}" height="${hc}" fill="var(--dim)" rx="2"><title>${h.ano}: ${pct(h.pct_cancelado)} cancelado</title></rect>`;
    s += `<text x="${x+bw/2}" y="${y(h.pct_pago)-hc-6}" text-anchor="middle" style="fill:var(--ink);font-weight:700">${Math.round(h.pct_pago)}%</text>`;
    s += `<text x="${x+bw/2}" y="${H-8}" text-anchor="middle">${h.ano}</text>`;
  });
  return s + `</svg><div class="legend"><span><i style="background:var(--good)"></i>Pago</span><span><i style="background:var(--dim)"></i>Cancelado sem pagar</span><span>Linhas tracejadas: 85% (bom) e 65% (mínimo regular)</span></div>`;
}

function periodoPncp(p) { return !p.dias || p.dias >= 365 ? "12 meses" : "últimos " + p.dias + " dias"; }
function statPncp(p) {
  if (!p) return "";
  if (p.carregando) return `<div class="stat"><div class="lb">${ICON.contrato} Contratos no PNCP</div><div class="v c-acc" style="display:flex;align-items:center;gap:8px"><span class="spin" style="width:16px;height:16px"></span></div><div class="s">buscando no PNCP…</div></div>`;
  if (p.erro) return `<div class="stat"><div class="lb">${ICON.contrato} Contratos no PNCP</div><div class="v c-acc">—</div><div class="s">PNCP indisponível</div></div>`;
  return `<div class="stat"><div class="lb">${ICON.contrato} Contratos no PNCP</div><div class="v c-acc num">${(p.total || 0).toLocaleString("pt-BR")}</div><div class="s">${p.somados < p.total ? periodoPncp(p) : brl(p.valor_total) + " · " + periodoPncp(p)}</div></div>`;
}

function render(d, abaInicial) {
  const o = d.orgao || {}, a = d.avaliacao, h = d.historico || [], cap = d.capag;
  const nv = a ? a.nivel : "sem_dados";
  const ativa = /ativa/i.test(o.situacao || "");
  const sigla = o.nome_fantasia && o.nome_fantasia.length < 40 ? o.nome_fantasia : "";
  const sub = [sigla, mascara(o.cnpj || ""), [o.municipio, o.uf].filter(Boolean).join("/"), o.abertura ? "Aberto em " + data(o.abertura) : ""].filter(Boolean).map(esc).join(" · ");

  let html = `<section class="ficha">`;
  for (const av of d.avisos || []) html += `<div class="aviso">${esc(av)}</div>`;
  html += `<div class="cab"><div class="cab-t"><h2>${esc(o.razao_social)}</h2><div class="sub">${sub}</div></div>
    <div class="badges"><span class="badge">${esc(d.tipo || ESFERA[d.esfera] || "Órgão")} ${ICON.predio}</span>
    ${o.situacao ? `<span class="badge ${ativa ? "ok" : "no"}">${esc(o.situacao.toUpperCase())}</span>` : ""}</div></div>`;

  if (a) {
    html += `<hr class="sep"><div class="stats">
      <div class="stat"><div class="lb">${ICON.escudo} Parecer</div><div class="v c-${nv}">${esc(a.titulo)}</div><div class="s">pagamento a fornecedores</div></div>
      <div class="stat"><div class="lb">${ICON.barras} Nota do órgão</div><div class="v c-${nv} num">${a.score == null ? "—" : a.score + " · " + esc(a.titulo.split(" ")[0])}</div><div class="s">de 0 a 100</div></div>
      <div class="stat"><div class="lb">${ICON.doc} Nota CAPAG</div><div class="v c-acc">${esc((cap && cap.nota) || "—")}</div><div class="s">Tesouro Nacional</div></div>
      <div class="stat"><div class="lb">${ICON.moeda} Contas pagas</div><div class="v c-acc num">${pct(a.pct_pago)}</div><div class="s">${esc(a.periodo || "")}</div></div>
      ${a.prazo ? `<div class="stat"><div class="lb">${ICON.barras} Prazo de pagamento</div><div class="v num c-${a.prazo.dias > 60 ? "ruim" : a.prazo.dias > 30 ? "regular" : "bom"}">~${a.prazo.dias} dia${a.prazo.dias === 1 ? "" : "s"}</div><div class="s">${/Governo Federal/.test(a.prazo.periodo) ? "média do Governo Federal" : "média estimada"}</div></div>` : ""}
      ${statPncp(d.pncp)}
    </div><hr class="sep">`;
  } else if (d.pncp && !d.pncp.erro) {
    html += `<hr class="sep"><div class="stats">${statPncp(d.pncp)}</div><hr class="sep">`;
  }

  const abas = [["resumo","Resumo"]];
  if (h.length) abas.push(["historico","Histórico"]);
  if (d.federal) abas.push(["federal","Pagamentos federais"]);
  if (d.pncp) abas.push(["contratos","Contratos"]);
  if (cap) abas.push(["capag","Nota CAPAG"]);
  if ((d.entregas || []).some(e => !e.erro)) abas.push(["relatorios","Relatórios"]);
  abas.push(["cadastro","Cadastro"]);
  html += `<div class="tabs" role="tablist">${abas.map(([id, t], i) => `<button class="tab" role="tab" data-tab="${id}" aria-selected="${i === 0}">${t}</button>`).join("")}</div>`;

  // Resumo
  html += `<div class="painel" data-p="resumo">`;
  if (a) {
    html += `<div class="faixa t-${nv}">${nv === "bom" ? ICON.ok : ICON.alerta}<div><b style="color:var(--c)">${esc(a.titulo)}</b><p>${esc(a.resumo || "")}</p></div></div>
      <div class="sec-h"><div><h3>Nota do órgão</h3><p>Quanto maior a nota, menor o risco de atraso no pagamento.</p></div>
      ${h.length ? `<button class="btn-o" type="button" data-ir="historico">Ver histórico completo</button>` : ""}</div>
      <div class="score"><div class="score-l">${gauge(a.score, nv)}<div>
        <div class="nv c-${nv}">${esc(a.titulo)}</div>
        <div class="det">Contas pagas <b>${pct(a.pct_pago, 0)}</b>${a.pct_cancelado != null ? ` · Canceladas <b>${pct(a.pct_cancelado)}</b>` : ""}</div>
        <div class="chips">${(a.alertas || []).map(c => `<span class="chip t-${esc(c.tipo)}">${esc(c.texto)}</span>`).join("")}</div>
      </div></div>
      <div class="nota"><b>${ICON.brilho} Por que essa nota</b><ul class="porque" style="margin-top:6px">${(a.motivos || []).map(m => `<li>${esc(m)}</li>`).join("")}</ul></div></div>`;
  } else {
    html += `<div class="faixa t-sem_dados">${ICON.alerta}<div><b>Sem avaliação</b><p>Não há dados de pagamento para este CNPJ.</p></div></div>`;
  }
  if (d.ente) html += `<p class="hint" style="margin:0">Contas analisadas: <b style="color:var(--ink)">${esc(d.ente.nome)}${d.ente.uf && d.ente.uf !== "BR" && d.ente.cod_ibge > 99 ? "/" + esc(d.ente.uf) : ""}</b> (${esc(d.ente.como)}).</p>`;
  html += `</div>`;

  // Histórico
  if (h.length) {
    html += `<div class="painel" data-p="historico" hidden><div class="box"><h4>Contas pagas por ano</h4>${grafico(h)}</div>
      <div class="scroll"><table>
      <tr><th>Ano</th><th>Contas a pagar</th><th>Pago</th><th>Cancelado</th><th>Ficou para depois</th><th>% pago</th><th>Reservas antigas</th></tr>
      ${h.slice().reverse().map(x => x.erro ? `<tr><td>${x.ano}</td><td colspan="6" style="text-align:left;color:var(--muted)">não respondeu (${esc(x.erro)})</td></tr>`
        : x.pct_pago == null ? `<tr><td>${x.ano}</td><td colspan="6" style="text-align:left;color:var(--muted)">declaração não entregue ou sem contas pendentes</td></tr>`
        : `<tr><td>${x.ano}</td><td>${brl(x.inscritos)}</td><td>${brl(x.pagos)}</td><td>${brl(x.cancelados)}</td><td>${brl(x.saldo)}</td>
           <td><span class="pill t-${nivelAno(x.pct_pago, x.pct_cancelado)}">${pct(x.pct_pago)}</span></td><td>${x.np ? brl(x.np.inscritos) : "—"}</td></tr>`).join("")}
      </table></div>
      <p class="hint" style="margin:0">"Contas a pagar" são serviços já entregues e aprovados que ficaram para o ano seguinte. "Reservas antigas" é dinheiro reservado para serviços que ainda não tinham sido entregues. Fonte: SICONFI, Declaração de Contas Anuais, anexo I-F.</p></div>`;
  }

  // Federal
  if (d.federal) {
    const f = d.federal;
    html += `<div class="painel" data-p="federal" hidden>${f.erro ? `<div class="aviso">${esc(f.erro)}</div>` :
      `<p class="hint" style="margin:0">Órgão SIAFI ${esc(f.orgao_siafi.codigo)} · ${esc(f.orgao_siafi.descricao)}</p>
      <div class="scroll"><table><tr><th>Ano</th><th>Empenhado</th><th>Liquidado</th><th>Pago</th><th>% pago</th></tr>
      ${f.historico.map(x => `<tr><td>${x.ano}${x.parcial ? " (parcial)" : ""}</td><td>${brl(x.empenhado)}</td><td>${brl(x.liquidado)}</td><td>${brl(x.pago)}</td><td>${pct(x.pct_pago)}</td></tr>`).join("")}
      </table></div>`}</div>`;
  }

  // Contratos PNCP
  if (d.pncp) {
    const p = d.pncp;
    html += `<div class="painel" data-p="contratos" hidden>`;
    if (p.carregando) html += `<div class="carregando"><div class="spin"></div>Buscando os contratos no PNCP. Aparecem aqui em alguns segundos.</div>`;
    else if (p.erro) html += `<div class="aviso">${esc(p.erro)}</div>`;
    else if (!p.total) html += `<div class="faixa t-neutro">${ICON.alerta}<div><b>Nenhum contrato no PNCP</b><p>Este órgão não publicou contratos no Portal Nacional de Contratações Públicas entre ${esc(data(p.inicio))} e ${esc(data(p.fim))}.</p></div></div>`;
    else {
      html += `${p.obs ? `<div class="aviso">${esc(p.obs)}</div>` : ""}
      <div class="resumo-pncp">
        <div class="mini"><span>Contratos publicados</span><b class="num">${p.total.toLocaleString("pt-BR")}</b></div>
        <div class="mini"><span>Valor somado${p.somados < p.total ? ` (amostra de ${p.somados.toLocaleString("pt-BR")} contratos)` : ""}</span><b class="num">${brl(p.valor_total)}</b></div>
        <div class="mini"><span>Período</span><b style="font-size:15px">${esc(data(p.inicio))} a ${esc(data(p.fim))}</b></div>
      </div>
      <div class="box"><h4>Maiores fornecedores (por valor)</h4><div class="scroll"><table>
        <tr><th>Fornecedor</th><th>Contratos</th><th>Valor somado</th></tr>
        ${p.fornecedores.map(f => `<tr><td class="forn">${esc(f.nome)}${f.doc ? `<small>${esc(f.doc.length === 14 ? mascara(f.doc) : f.doc)}</small>` : ""}</td><td>${f.contratos}</td><td>${brl(f.valor)}</td></tr>`).join("")}
      </table></div></div>
      <div class="box"><h4>Contratos mais recentes</h4><div class="scroll"><table>
        <tr><th>Assinatura</th><th style="text-align:left">Fornecedor</th><th style="text-align:left">Objeto</th><th>Valor</th><th>Vigência até</th><th></th></tr>
        ${p.contratos.map(k => `<tr><td>${esc(data(k.assinatura))}</td><td class="forn">${esc(k.fornecedor)}</td><td class="obj">${esc(k.objeto)}</td><td>${brl(k.valor)}</td><td>${esc(data(k.fim))}</td>
          <td>${k.link ? `<a href="${esc(k.link)}" target="_blank" rel="noopener">Ver no PNCP</a>` : ""}</td></tr>`).join("")}
      </table></div></div>
      <p class="hint" style="margin:0">Fonte: PNCP, Portal Nacional de Contratações Públicas. Mostra os contratos publicados ${p.dias && p.dias < 365 ? "nos últimos " + p.dias + " dias (o PNCP demorou demais para responder sobre 12 meses deste órgão)" : "nos últimos 12 meses"}.</p>`;
    }
    html += `</div>`;
  }

  // CAPAG
  if (cap) {
    const nc = nivelCapag(cap.nota);
    html += `<div class="painel" data-p="capag" hidden>
      <div class="capag-big"><div class="letra t-${nc}">${esc(cap.nota || "—")}</div>
      <div style="flex:1 1 280px;min-width:0"><b style="font-size:17px">Capacidade de pagamento (CAPAG)</b>
      <p class="hint" style="margin-top:4px">Nota oficial do Tesouro Nacional. A é a melhor e D a pior. Estados e municípios com nota A ou B podem pegar empréstimos com garantia da União.</p></div></div>
      ${cap.obs ? `<div class="aviso">${esc(cap.obs)}</div>` : ""}
      ${Object.keys(cap.detalhes || {}).length ? `<div class="grid3">${Object.entries(cap.detalhes).map(([k,v]) => `<div class="mini"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("")}</div>` : ""}
      ${cap.url ? `<p class="hint" style="margin:0">Planilha oficial: <a href="${esc(cap.url)}" target="_blank" rel="noopener">${esc(cap.arquivo || "Tesouro Transparente")}</a></p>` : ""}</div>`;
  }

  // Relatórios
  const ents = (d.entregas || []).filter(e => !e.erro);
  if (ents.length) {
    html += `<div class="painel" data-p="relatorios" hidden><p class="hint" style="margin:0">Relatórios fiscais entregues ao Tesouro. Quem atrasa pode ficar impedido de receber transferências voluntárias.</p>
      ${ents.map(e => `<div class="box"><h4>${e.ano} · ${e.total} entrega${e.total === 1 ? "" : "s"}</h4>${e.total ? `<div class="scroll"><table><tr><th>Relatório</th><th>Período</th><th>Situação</th><th>Data</th></tr>
      ${e.itens.slice(0,12).map(i => `<tr><td>${esc(i.relatorio)}</td><td>${esc(i.periodo)}</td><td>${esc(i.status)}</td><td>${esc(data(i.data) || i.data)}</td></tr>`).join("")}</table></div>`
      : `<p class="hint" style="margin:0">Nenhum relatório entregue no SICONFI em ${e.ano}.</p>`}</div>`).join("")}</div>`;
  }

  // Cadastro
  const campos = [["Razão social", o.razao_social], ["Nome fantasia", o.nome_fantasia], ["CNPJ", mascara(o.cnpj || "")],
    ["Natureza jurídica", o.natureza_juridica], ["Situação na Receita", o.situacao], ["Data de abertura", data(o.abertura)],
    ["Endereço", o.endereco], ["Município", [o.municipio, o.uf].filter(Boolean).join(" / ")], ["Telefone", o.telefone], ["E-mail", o.email]];
  html += `<div class="painel" data-p="cadastro" hidden><div class="meta">${campos.filter(([,v]) => v).map(([k,v]) => `<div><span>${k}</span>${esc(v)}</div>`).join("")}</div>
    <p class="hint" style="margin:0">Fonte: Receita Federal, via ${esc(o.fonte || "BrasilAPI")}.</p></div>`;

  html += `</section><footer>Consultado em ${esc(d.consultado_em)}.</footer>`;
  $("#out").innerHTML = html;

  const abrir = id => {
    document.querySelectorAll(".tab").forEach(t => t.setAttribute("aria-selected", t.dataset.tab === id));
    document.querySelectorAll(".painel").forEach(p => p.hidden = p.dataset.p !== id);
  };
  document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => abrir(t.dataset.tab)));
  document.querySelectorAll("[data-ir]").forEach(b => b.addEventListener("click", () => abrir(b.dataset.ir)));
  if (abaInicial && document.querySelector(`.tab[data-tab="${abaInicial}"]`)) abrir(abaInicial);
}
</script>
<script>document.getElementById("tema").addEventListener("click",()=>{const claro=document.documentElement.getAttribute("data-theme")!=="light";if(claro)document.documentElement.setAttribute("data-theme","light");else document.documentElement.removeAttribute("data-theme");try{localStorage.setItem("score_tema",claro?"claro":"escuro")}catch(e){}});</script>
</body>
</html>
"""


def aquecer():
    """Baixa as listas grandes assim que o site liga e renova a cada 12 horas."""
    while True:
        for f in (lista_entes, lambda: capag_tabela("municipios"), lambda: capag_tabela("estados")):
            try:
                f()
            except Exception:
                pass
        time.sleep(12 * 3600)
        with _lock:
            for k in ("entes", "capagmunicipios", "capagestados"):
                _cache.pop(k, None)


def main():
    na_nuvem = "PORT" in os.environ or "--publico" in sys.argv
    srv = ThreadingHTTPServer(("0.0.0.0" if na_nuvem else "127.0.0.1", PORT), Handler)
    if os.environ.get("PORTAL_TRANSPARENCIA_CHAVE"):
        iniciar_lista_orgaos(os.environ["PORTAL_TRANSPARENCIA_CHAVE"])
    threading.Thread(target=aquecer, daemon=True).start()
    url = f"http://localhost:{PORT}"
    print(f"\n  Consulta Pagador Público rodando em {url}\n  (feche esta janela ou aperte Ctrl+C para parar)\n")
    if not na_nuvem and "--sem-navegador" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
