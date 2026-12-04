                      
"""
pipeline.py — Baixa os CSVs oficiais da Caixa (venda-imoveis.caixa.gov.br/listaweb)
por UF, converte para JSON e TOON e grava em data/{UF}/.

Regras de robustez (portal usa Radware Bot Manager):
  - Download via curl PURO (sem User-Agent de navegador): é o padrão comprovado
    que passa tanto de IP residencial quanto de runner do GitHub Actions.
    Headers "estilo navegador" são BLOQUEADOS (302 -> CAPTCHA).
  - Validação de conteúdo ANTES de gravar: assinatura "Lista de Im" + header
    reconhecível + >= 1 imóvel. UF inválida NÃO sobrescreve os arquivos bons.
  - Colunas mapeadas DINAMICAMENTE pelo nome do cabeçalho (normalizado, sem
    acento). Colunas desconhecidas entram como extras_... — se a Caixa mudar
    o layout, nada quebra e nada é perdido.

Saída por UF (sempre a versão mais recente, nomes fixos):
  data/{UF}/imoveis.csv   — CSV original, bytes intactos (Windows-1252)
  data/{UF}/imoveis.json — UTF-8, campos canonizados + extras
  data/{UF}/imoveis.toon — Token-Oriented Object Notation (tabular)
  data/_status.json      — resultado da última execução (por UF)
"""
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta, timezone
BR_TZ = timezone(timedelta(hours=-3))
BASE = "https://venda-imoveis.caixa.gov.br/listaweb"
DATA_DIR = "data"
STATE_DIR = ".github/state"
# O Radware devolve 302 para Chrome/Edge/Safari DESKTOP e para versões antigas
# (Firefox <125, Chrome mobile <127, Samsung <25); testado em 03-04/12/2026.
# Firefox novo, mobile novo, iOS e clientes HTTP passam. O pool é gerado por combinação. Se voltar a bloquear, testar UAs antes de mexer no resto.
def _gerar_uas():
    uas = []
    for v in range(125, 135):
        for so in ("X11; Linux x86_64", "X11; Ubuntu; Linux x86_64",
                   "Windows NT 10.0; Win64; x64", "Macintosh; Intel Mac OS X 10.15"):
            uas.append(f"Mozilla/5.0 ({so}; rv:{v}.0) Gecko/20100101 Firefox/{v}.0")
        uas.append(f"Mozilla/5.0 (Android 14; Mobile; rv:{v}.0) Gecko/{v}.0 Firefox/{v}.0")
    aparelhos = ["Pixel 7", "Pixel 8", "SM-S918B", "SM-A525M", "SM-G991B", "SM-A546E",
                 "Moto G54", "M2101K6G", "2201116SG", "CPH2481", "K"]
    for v in range(127, 135):
        for ap in aparelhos:
            uas.append(f"Mozilla/5.0 (Linux; Android {13 + v % 2}; {ap}) AppleWebKit/537.36 "
                       f"(KHTML, like Gecko) Chrome/{v}.0.0.0 Mobile Safari/537.36")
    for so in range(15, 19):
        for dev, tipo in (("iPhone; CPU iPhone OS", "iPhone"), ("iPad; CPU OS", "iPad")):
            for minor in range(0, 6):
                uas.append(f"Mozilla/5.0 ({dev} {so}_{minor} like Mac OS X) AppleWebKit/605.1.15 "
                           f"(KHTML, like Gecko) Version/{so}.{minor} Mobile/15E148 Safari/604.1")
    for v in range(25, 29):
        uas.append(f"Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 "
                   f"(KHTML, like Gecko) SamsungBrowser/{v}.0 Chrome/121.0.0.0 Mobile Safari/537.36")
    uas += [f"Wget/1.{m}" for m in ("20.3", "21", "21.2", "21.4 (linux-gnu)")]
    uas += [f"curl/7.{m}" for m in (81.0, 88.1)] + [f"curl/8.{m}" for m in (2.1, 5.0, 7.1)]
    uas += [f"okhttp/4.{m}" for m in ("9.3", "11.0", "12.0")]
    return uas
UAS = _gerar_uas()
DELAY_S = 3                                           
TIMEOUT_S = 120
RETRY_MAX = 4                                                                 
RETRY_BACKOFF_S = 20                                                           
CSV_SIGNATURE = b"Lista de Im"                                             
DATA_GERACAO_RE = re.compile(
    rb"Data de gera\xe7\xe3o:;\s*(\d{2}/\d{2}/\d{4})")
UFS = ["AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS",
       "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC",
       "SP", "SE", "TO"]
FIELD_MAP = {
    "no do imovel": "id",
    "n do imovel": "id",
    "numero do imovel": "id",
    "uf": "uf",
    "cidade": "cidade",
    "bairro": "bairro",
    "endereco": "endereco",
    "preco": "preco",
    "valor de avaliacao": "valor_avaliacao",
    "desconto": "desconto",
    "financiamento": "financiamento",
    "descricao": "descricao",
    "modalidade de venda": "modalidade",
    "link de acesso": "link",
    "link": "link",
}
MONEY_FIELDS = {"preco", "valor_avaliacao"}
NUM_FIELDS = {"desconto"}
ID_FROM_LINK = re.compile(r"(?:txtImovel|hdnimovel)=(\d+)")
def agora_br() -> str:
    return datetime.now(BR_TZ).strftime("%d/%m/%Y %H:%M")
def norm(s: str) -> str:
    """Normaliza um texto: sem acento, minúsculo, espaços colapsados."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().lower()
def split_linha(linha: str):
    """Split por ';' respeitando aspas duplas."""
    out, cur, inq = [], [], False
    for ch in linha:
        if ch == '"':
            inq = not inq
        elif ch == ";" and not inq:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out
def parse_valor(txt: str):
    """'68.240,92' -> 68240.92 | '47.51' -> 47.51 | inválido -> None."""
    t = (txt or "").strip()
    if not t:
        return None
    t = t.replace(".", "").replace(",", ".") if t.count(",") >= 1 else t
    try:
        return float(t)
    except ValueError:
        return None
def baixar(uf: str, dest: str):
    """curl com UA aleatório do pool UAS. Retorna (http_code, erro_ou_None)."""
    url = f"{BASE}/Lista_imoveis_{uf}.csv"
    r = subprocess.run(
        ["curl", "-sS", "--compressed", "--max-time", str(TIMEOUT_S), "-A", random.choice(UAS),
         "-H", "Accept: text/csv,text/html,application/xhtml+xml,*/*;q=0.8",
         "-H", "Accept-Language: pt-BR,pt;q=0.9,en;q=0.5",
         "-H", "Referer: https://venda-imoveis.caixa.gov.br/sistema/download-lista.asp",
         "-o", dest, "-w", "%{http_code}", url],
        capture_output=True, text=True,
    )
    code = r.stdout.strip()
    if r.returncode != 0:
        return code or "ERR", f"curl falhou: {r.stderr.strip()[:120]}"
    return code, None
def achar_header(linhas):
    """Procura (dentro das primeiras linhas) a linha de cabeçalho real."""
    for i, linha in enumerate(linhas[:20]):
        n = norm(linha)
        if "cidade" in n and ("preco" in n or "link" in n or "imovel" in n):
            if len(split_linha(linha)) >= 5:
                return i
    return None
def mapear_colunas(header_linha):
    """Retorna [(indice, chave_canonica)] a partir do cabeçalho."""
    cols = split_linha(header_linha)
    mapa = []
    for idx, raw in enumerate(cols):
        nome = norm(raw)
        if not nome:
            continue
        chave = FIELD_MAP.get(nome)
        if chave is None:
            chave = "extra_" + re.sub(r"[^a-z0-9]+", "_", nome).strip("_")
        mapa.append((idx, chave))
    return mapa, cols
def extrair_id(link: str, fallback: str):
    m = ID_FROM_LINK.search(link or "")
    if m:
        return m.group(1)
    t = (fallback or "").strip()
    return t if t.isdigit() else None
def extrair_tipo(descricao: str):
    """'Casa, 65.47 de área...' -> 'casa' (primeiro token antes da vírgula,
    normalizado). Retorna None se vazio."""
    t = (descricao or "").split(",", 1)[0].strip()
    return norm(t) if t else None
def processar_linhas(linhas, uf):
    """Parse de linhas de CSV (com header na posição 0 da lista).
    Retorna (imoveis, chaves). Levanta ValueError se layout desconhecido."""
    hidx = achar_header(linhas)
    if hidx is None:
        raise ValueError("cabeçalho não reconhecido (layout mudou?)")
    mapa, cols = mapear_colunas(linhas[hidx])
    imoveis, chaves_vistas = [], []
    for linha in linhas[hidx + 1:]:
        if not linha.strip():
            continue
        cvals = split_linha(linha)
        if len(cvals) < max(idx for idx, _ in mapa) + 1:
            continue                   
        obj = {}
        for idx, chave in mapa:
            v = (cvals[idx] if idx < len(cvals) else "").strip()
            if chave in MONEY_FIELDS or chave in NUM_FIELDS:
                obj[chave] = parse_valor(v)
            else:
                obj[chave] = v if v else None
        obj["id"] = extrair_id(obj.get("link") or "", str(obj.get("id") or ""))
        obj["tipo"] = extrair_tipo(obj.get("descricao"))
        if obj.get("desconto") is None and obj.get("preco")                and obj.get("valor_avaliacao") and obj["valor_avaliacao"] > obj["preco"]:
            obj["desconto"] = round(
                (1 - obj["preco"] / obj["valor_avaliacao"]) * 100, 2)
        if not obj.get("id"):
            continue                                            
        if not chaves_vistas:
            chaves_vistas = [c for _, c in mapa]
        imoveis.append(obj)
    return imoveis, chaves_vistas
def processar(raw_bytes: bytes, uf: str):
    """Valida e converte o CSV. Levanta ValueError se o conteúdo for lixo."""
    if CSV_SIGNATURE not in raw_bytes:
        raise ValueError("assinatura 'Lista de Im' ausente (CAPTCHA/bloqueio?)")
    if len(raw_bytes) < 500:
        raise ValueError(f"arquivo muito pequeno: {len(raw_bytes)} bytes")
    texto = raw_bytes.decode("cp1252", errors="replace")
    linhas = texto.replace("\r", "").split("\n")
    imoveis, chaves_vistas = processar_linhas(linhas, uf)
    if not imoveis:
        raise ValueError("nenhum imóvel extraído (CSV vazio ou bloqueado)")
    m = DATA_GERACAO_RE.search(raw_bytes)
    data_geracao = m.group(1).decode("ascii") if m else None
    if not data_geracao:
        raise ValueError("data de geração da Caixa ausente no CSV (layout mudou?)")
    return imoveis, chaves_vistas, data_geracao
def toon_cell(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dict):
        if "lat" in v:
            return f"{v.get('lat')},{v.get('lng')};{v.get('fonte','')}"
        return '"' + json.dumps(v, ensure_ascii=False,
                                separators=(",", ":")).replace('"', '""') + '"'
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v == int(v) else repr(v)
    s = str(v)
    if s == "" or s != s.strip() or any(c in s for c in ',\n"'):
        return '"' + s.replace('"', '""') + '"'
    return s
def gerar_toon(uf, imoveis, chaves, data_geracao, fonte):
    chaves = [c for c in chaves if c != "id"] or list(imoveis[0].keys())
    campos = ["id"] + chaves
    linhas = [
        f"meta{{uf,data_geracao_caixa,total,fonte}}:",
        f"  {uf},{toon_cell(data_geracao)},{len(imoveis)},{fonte}",
        f"imoveis[{len(imoveis)}]{{{','.join(campos)}}}:",
    ]
    for im in imoveis:
        linhas.append("  " + ",".join(toon_cell(im.get(c)) for c in campos))
    return "\n".join(linhas) + "\n"
def rodar_uf(uf: str, status: dict):
    """Baixa a UF com retry/backoff. Sucesso só depois de validado."""
    tmpdir = tempfile.mkdtemp(prefix=f"caixa_{uf}_")
    tmp_csv = os.path.join(tmpdir, "raw.csv")
    last_err = None
    for tentativa in range(1, RETRY_MAX + 1):
        code, err = baixar(uf, tmp_csv)
        try:
            if code != "200":
                raise ValueError(f"HTTP {code}")
            with open(tmp_csv, "rb") as f:
                raw = f.read()
            imoveis, chaves, data_geracao = processar(raw, uf)                   
        except ValueError as e:
            last_err = str(e)
            if tentativa < RETRY_MAX:
                wait = RETRY_BACKOFF_S * tentativa + random.uniform(0, 5)
                print(f"[{uf}] tentativa {tentativa}/{RETRY_MAX} falhou "
                      f"({last_err}) — aguardando {wait:.1f}s")
                time.sleep(wait)
                continue
            break
        uf_dir = os.path.join(DATA_DIR, uf)
        os.makedirs(uf_dir, exist_ok=True)
        shutil.copyfile(tmp_csv, os.path.join(uf_dir, "imoveis.csv"))
        with open(os.path.join(uf_dir, "imoveis.json"), "w", encoding="utf-8") as f:
            json.dump({
                "uf": uf,
                "data_geracao_caixa": data_geracao,
                "coletado_em": agora_br(),
                "fonte": f"{BASE}/Lista_imoveis_{uf}.csv",
                "total": len(imoveis),
                "colunas": chaves,
                "imoveis": imoveis,
            }, f, ensure_ascii=False, indent=1)
        with open(os.path.join(uf_dir, "imoveis.toon"), "w", encoding="utf-8") as f:
            f.write(gerar_toon(uf, imoveis, chaves, data_geracao,
                               f"{BASE}/Lista_imoveis_{uf}.csv"))
        status[uf] = {"ok": True, "total": len(imoveis),
                      "bytes_csv": len(raw), "gerado_em": data_geracao}
        print(f"[{uf}] ✅ {len(imoveis)} imóveis ({len(raw):,} bytes)")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return True
    status[uf] = {"ok": False, "erro": last_err or "falha"}
    print(f"[{uf}] ❌ {status[uf]['erro']} — arquivos anteriores PRESERVADOS")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return False
def main():
    args = sys.argv[1:]
    alvo = [uf.upper() for uf in args if uf.upper() in UFS]
    alvo = alvo or UFS
    print(f"=== Pipeline Caixa CSV→JSON+TOON | {agora_br()} | UFs: {len(alvo)} ===")
    status = {}
    ok = 0
    for i, uf in enumerate(alvo):
        if rodar_uf(uf, status):
            ok += 1
        if i < len(alvo) - 1:
            time.sleep(DELAY_S)
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "_status.json"), "w", encoding="utf-8") as f:
        json.dump({
            "executado_em": agora_br(),
            "modo": "ufs",
            "ufs_ok": ok,
            "ufs_falha": len(alvo) - ok,
            "status": status,
        }, f, ensure_ascii=False, indent=1)
    print(f"=== Fim: {ok}/{len(alvo)} UFs OK ===")
    if ok == 0:
        sys.exit(1)

if __name__ == "__main__":
    main()
