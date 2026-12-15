"""
Gera src/normas/bcc_seed.json: a estrutura do PPC do BCC em forma auditável
pela auditoria de formatura (src/normas/formatura.py).

  - UCs fixas, TCC, grupos de eletivas e interdisciplinares extensionistas, com
    os códigos (quadro da DAE + ementas) e os códigos equivalentes;
  - pré-requisitos que apontam para UCs oficiais dos grupos (evidência
    ESTRUTURAL de afinidade);
  - afinidade SEMÂNTICA de cada UC do catálogo com os Grupos 2 e 3, medida
    contra as ementas das UCs oficiais de cada grupo.

A afinidade é pré-calculada porque embedar o catálogo leva minutos em CPU; em
produção a auditoria só lê o JSON (determinística e testável sem Ollama).

    python gerar_formatura_bcc.py [--cache embeddings.json]
"""

import argparse
import glob
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from normas.nomes_uc import chave  # noqa: E402

SAIDA = ROOT / "src/normas/bcc_seed.json"
MATRIZ = ROOT / "markdown_cursos/matriz_curricular_bcc.md"
BMC = ROOT / "markdown_cursos/matriz_curricular_bmc.md"
PPC = ROOT / "jsons_regimentos/projeto_pedagogico_bcc_2023.json"
DAE = ROOT / "markdown_regimentos/quadro_ucs_bct_dae.md"
VIZINHOS = 3
ROMANOS = ("I", "II", "III", "IV", "V")


def ler_catalogo():
    """{codigo: {nome, prereqs, equivalentes, interdisciplinar, ext}} (quadro da DAE)."""
    cat, secao = {}, ""
    # há linhas de tabela quebradas no meio da célula de pré-requisitos
    texto = re.sub(r"\n(?=\d{4}[ \n|])", " ", DAE.read_text(encoding="utf-8"))
    for linha in texto.splitlines():
        if linha.startswith("## "):
            secao = linha
            continue
        cel = [c.strip() for c in linha.strip().strip("|").split("|")]
        if len(cel) < 6 or not re.fullmatch(r"\d{4,5}", cel[1]):
            continue
        uc = cat.setdefault(cel[1], {"nome": cel[2].title(), "prereqs": [], "equivalentes": [],
                                     "interdisciplinar": False, "ext": 0})
        ext = "Extensionista" in secao
        uc["prereqs"] = sorted(set(uc["prereqs"]) | set(re.findall(r"\d{4,5}", cel[-2])))
        uc["equivalentes"] = sorted(set(uc["equivalentes"]) | set(re.findall(r"\d{4,5}", cel[-1])))
        if ext:
            uc["ext"] = int(re.sub(r"\D", "", cel[4]) or 0)
        if "Interdisc" in secao:
            uc["interdisciplinar"] = True
    return cat


def ler_ementas():
    saida = []
    for f in sorted(glob.glob(str(ROOT / "markdown_disciplinas/*.md"))):
        t = Path(f).read_text(encoding="utf-8", errors="ignore")
        nome = re.search(r"^# (.+)$", t, re.M)
        if not nome:
            continue
        cod = re.search(r"\*\*C[óo]digo:\*\*\s*(\d+)", t)
        em = re.search(r"^## Ementa.*?\n(.*?)(?=\n## |\Z)", t, re.S | re.M)
        cursos = re.search(r"\*\*Curso\(s\):\*\*\s*(.+)", t)
        saida.append({"nome": nome.group(1).strip(), "codigo": cod.group(1) if cod else None,
                      "ementa": re.sub(r"[\s*#]+", " ", em.group(1)).strip()[:900] if em else "",
                      "cursos": cursos.group(1).strip() if cursos else ""})
    return saida


def ler_grupos():
    md = MATRIZ.read_text(encoding="utf-8")
    grupos = {}
    for g in "123":
        bloco = re.search(rf"## Eletivas do Grupo {g}.*?\n(.*?)\n---", md, re.S).group(1)
        minimo = int(re.search(r"mínima:\*\*\s*(\d+)h", bloco).group(1))
        nomes = []
        for n in re.findall(r"^- (.+)$", bloco, re.M):
            m = re.match(r"(.+?) I, II", n)     # "Tópicos em X I, II, III, IV e V"
            if m:
                qtd = len(re.findall(r"\b[IV]+\b", n[len(m.group(1)):]))
                nomes += [f"{m.group(1)} {r}" for r in ROMANOS[:qtd]]
            else:
                nomes.append(n.strip())
        grupos[g] = {"minimo_h": minimo, "nomes": nomes}
    return grupos


def embedar(textos, cache_path):
    cache = {}
    if cache_path and Path(cache_path).exists():
        cache = json.loads(Path(cache_path).read_text())
    faltam = [t for t in dict.fromkeys(textos) if t not in cache]
    url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434") + "/api/embed"
    modelo = os.getenv("EMBEDDING_MODEL", "embeddinggemma")
    for i in range(0, len(faltam), 16):
        lote = faltam[i:i + 16]
        req = urllib.request.Request(url, json.dumps({"model": modelo, "input": lote}).encode(),
                                     {"Content-Type": "application/json"})
        cache.update(zip(lote, json.load(urllib.request.urlopen(req, timeout=900))["embeddings"]))
        print(f"  embeddings {min(i + 16, len(faltam))}/{len(faltam)}", flush=True)
        if cache_path:
            Path(cache_path).write_text(json.dumps(cache))
    return np.array([cache[t] for t in textos]), modelo


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache")
    args = ap.parse_args()

    catalogo, ementas, grupos = ler_catalogo(), ler_ementas(), ler_grupos()
    ppc = json.loads(PPC.read_text(encoding="utf-8"))

    # O quadro da DAE manda. O código da ementa só entra quando a DAE não tem a
    # UC e não atribui esse código a outra (há ementas com o código do pré-requisito
    # no lugar do da própria UC: Algoritmos em Bioinformática trazia 9394, que é
    # Lógica de Programação).
    codigos = {}
    for c, u in catalogo.items():
        codigos.setdefault(chave(u["nome"]), set()).add(c)
    da_dae = set(codigos)
    for e in ementas:
        k = chave(e["nome"])
        if not e["codigo"] or k in da_dae:
            continue
        if e["codigo"] in catalogo:
            print(f"código {e['codigo']} da ementa de {e['nome']} é de "
                  f"{catalogo[e['codigo']]['nome']} na DAE: ignorado")
            continue
        codigos.setdefault(k, set()).add(e["codigo"])

    def uc(nome, **kw):
        cods = sorted(codigos.get(chave(nome), ()))
        eq = sorted({q for c in cods for q in catalogo.get(c, {}).get("equivalentes", [])} - set(cods))
        return {"nome": nome, "codigos": cods, "equivalentes": eq, **kw}

    fixas = []
    for s in ppc["matriz_curricular"]["semestres"]:
        for d in s["disciplinas"]:
            if d["tipo"] in ("BCT Fixa", "BCC Fixa", "TCC"):
                fixas.append(uc(d["nome"], ch=d["carga_horaria"], termo=s["termo"],
                                nucleo=d["tipo"].split()[0]))
    for g in grupos.values():
        g["ucs"] = [uc(n) for n in g.pop("nomes")]
    inter_ext = [uc(d["nome"]) for d in ppc["eletivas_interdisciplinares_extensionistas_bct"]]

    # UCs fixas da formação específica do BMC (termo 4 em diante): evidência de
    # que a UC é "de Matemática e Computação", o tema do Grupo 2
    fixas_bmc, termo = [], 0
    for linha in BMC.read_text(encoding="utf-8").splitlines():
        m = re.match(r"### Termo (\d)", linha)
        termo = int(m.group(1)) if m else (0 if linha.startswith("## ") else termo)
        m = re.match(r"\| ([^|]+?) \| \d+ \|", linha)
        if termo >= 4 and m and not re.search(r"Eletiva|Trabalho de Grad", m.group(1)):
            fixas_bmc.append(m.group(1).replace("Eq. Dif", "Equações Dif"))

    # ---------------------------------------------- afinidade semântica
    itens, vistos = [], set()
    for e in ementas:
        itens.append({**e, "texto": f"{e['nome']}. {e['ementa']}", "base": "ementa"})
        vistos.add(chave(e["nome"]))
    nomes_oficiais = [(u["nome"], None) for g in grupos.values() for u in g["ucs"]]
    for nome, cod in nomes_oficiais + [(u["nome"], c) for c, u in catalogo.items()]:
        if chave(nome) not in vistos:
            vistos.add(chave(nome))
            itens.append({"nome": nome, "codigo": cod, "texto": nome, "base": "nome", "cursos": ""})
    X, modelo = embedar([i["texto"] for i in itens], args.cache)
    # centraliza por tipo de texto: nome solto e ementa têm vieses diferentes
    for b in ("ementa", "nome"):
        idx = [k for k, i in enumerate(itens) if i["base"] == b]
        X[idx] -= X[idx].mean(0)
    X /= np.linalg.norm(X, axis=1, keepdims=True)
    S = X @ X.T
    chaves = [chave(i["nome"]) for i in itens]
    membros = {g: {chave(u["nome"]) for u in grupos[g]["ucs"]} for g in grupos}
    # Grupo 2 aceita "qualquer eletiva do Grupo 1": as do G1 também o exemplificam
    exemplos = {"2": membros["1"] | membros["2"], "3": membros["3"]}

    def afinidade(k, g):
        viz = sorted(((float(S[k, j]), itens[j]["nome"]) for j in range(len(itens))
                      if chaves[j] in exemplos[g] and chaves[j] != chaves[k]), reverse=True)[:VIZINHOS]
        return sum(v for v, _ in viz) / len(viz), [n for _, n in viz]

    bruto = {g: [afinidade(k, g) for k in range(len(itens))] for g in exemplos}
    # calibração: cada UC oficial do grupo medida contra as DEMAIS (leave-one-out)
    ref = {g: sorted(bruto[g][k][0] for k in range(len(itens)) if chaves[k] in exemplos[g])
           for g in exemplos}
    fora = [k for k, i in enumerate(itens) if i["base"] == "ementa" and i["cursos"]
            and not re.search(r"Comput|Interdisciplinar|Tecnologia(?!s)", i["cursos"])
            and chaves[k] not in membros["1"] | membros["2"] | membros["3"]]

    def pct(v, g):
        return round(100 * sum(1 for r in ref[g] if r <= v) / len(ref[g]))

    tabela = {}
    for k, i in enumerate(itens):
        tabela[chaves[k]] = {
            "nome": i["nome"], "codigo": i["codigo"], "base": i["base"],
            "pct": {g: pct(bruto[g][k][0], g) for g in exemplos},
            "vizinhos": {g: bruto[g][k][1] for g in exemplos},
        }
    calib = {g: {"oficiais": len(ref[g]), "de_outros_cursos": len(fora),
                 "pct_outros_cursos_acima_de": {
                     str(t): round(100 * sum(1 for k in fora if pct(bruto[g][k][0], g) >= t) / max(1, len(fora)))
                     for t in (20, 30, 40, 50)}} for g in exemplos}

    json.dump({
        "fonte": ["PPC do BCC 2023", "Trajetória Acadêmica (página oficial do BCC)",
                  "Quadro de UCs da DAE-SJC"],
        "modelo_embedding": modelo, "calibracao": calib,
        "fixas": fixas, "grupos": grupos, "inter_ext": inter_ext, "fixas_bmc": fixas_bmc,
        "catalogo": catalogo, "afinidade": tabela,
    }, open(SAIDA, "w", encoding="utf-8"), ensure_ascii=False, indent=1, sort_keys=True)
    print(json.dumps(calib, indent=1))
    print("fixas sem código:", [f["nome"] for f in fixas if not f["codigos"]])
    print("horas fixas:", sum(f["ch"] for f in fixas))


if __name__ == "__main__":
    main()
