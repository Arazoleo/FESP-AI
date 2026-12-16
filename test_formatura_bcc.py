"""
Testes da auditoria de formatura do BCC (src/normas/formatura.py).

Histórico SINTÉTICO no formato do extrator de PDF, com nomes e notas fictícios.
Executa sem Ollama, LLM nem KG:

    python -m pytest test_formatura_bcc.py -q
"""

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
if "src" not in sys.modules:      # evita o src/__init__ (RAG inteiro)
    pkg = types.ModuleType("src")
    pkg.__path__ = [str(ROOT / "src")]
    sys.modules["src"] = pkg

from src import historico as h  # noqa: E402
from src.normas import ficha_aluno as fa  # noqa: E402
from src.normas import formatura as f  # noqa: E402
from src.normas.nomes_uc import chave  # noqa: E402

FIXAS = [(u["codigos"] or ["3491" if u["nome"] == "TCC I" else "3582"])[0:1] + [u["nome"], u["ch"]]
         for u in f.seed()["fixas"]]
TCC = {"TCC I": ("3491", "TRABALHO DE CONCLUSÃO DE CURSO I"),
       "TCC II": ("3582", "TRABALHO DE CONCLUSÃO DE CURSO II")}

INTER = [("9819", "INICIAÇÃO AOS PEPICT I", "182", "DE", 36, 36),
         ("9820", "INICIAÇÃO AOS PEPICT II", "182", "DE", 36, 36),
         ("8240", "PRÁTICA EM PROJETOS EXTENSIONISTAS I", "182", "DE", 72, 72),
         ("8051", "PRÁTICA EM PROJETOS EXTENSIONISTAS II", "182", "DE", 72, 72)]
G1 = [("4782", "ASPECTOS DE IMPLEMENTAÇÃO DE BANCO DE DADOS", "185", "DE", 72, 0),
      ("3050", "VALIDAÇÃO E VERIFICAÇÃO DE SOFTWARE", "185", "DE", 72, 0),
      ("4412", "INTRODUÇÃO À PESQUISA OPERACIONAL", "185", "DE", 72, 0)]
G2 = [("5414", "ALGORITMOS EM BIOINFORMÁTICA", "186", "DE", 72, 0),
      ("6050", "INTRODUÇÃO À LÓGICA FUZZY", "186", "DE", 72, 0)]
G3 = [("6076", "CULTURA DOS JOGOS DIGITAIS", "182", "DE", 36, 0)]
EXT = [("8536", "DESENVOLVIMENTO DE GAMES", "182", "DE", 72, 36)]
INFERENCIA = ("4401", "INFERÊNCIA E ANÁLISE DE REGRESSÃO", "102", "DE", 72, 0)
OTIMIZACAO = ("4148", "OTIMIZAÇÃO LINEAR", "102", "DE", 72, 6)


def texto(eletivas, em_curso=(), sem_fixas=(), ac=True, extras="", extensao=400):
    L = ["Curso: CIÊNCIA DA COMPUTAÇÃO - INTEGRAL", "Ano de ingresso: 2026",
         "Coeficiente de Rendimento (CR) Geral: 8.0",
         "ANO/SEM | 2025/1 Coeficiente de Rendimento (CR): 8.0"]
    fixas = eletivas_h = 0

    def linha(cod, nome, grupo, tipo, ch, ext):
        dados = f"Docente: FULANO DE TAL Titulação: Doutorado {grupo} {tipo} {ch} {ext or '-'} {ch // 18}"
        return [f"{cod} - {nome}", dados + (" EM CURSO" if cod in em_curso else " 90 8,0 APROVADO")]
    for cod, nome, ch in FIXAS:
        if nome in TCC:
            cod, nome_h = TCC[nome]
        else:
            nome_h = nome.upper()
        if nome in sem_fixas:
            continue
        L += linha(cod, nome_h, "121", "DF", ch, 0)
        fixas += 0 if cod in em_curso else ch
    for e in eletivas:
        L += linha(*e)
        eletivas_h += 0 if e[0] in em_curso else e[4]
    if ac:
        L += ["7467 - ATIVIDADES COMPLEMENTARES - BCC",
              "Docente: FULANO DE TAL Titulação: Doutorado 115 AC 144 - 8 - CUMPRIDO"]
    L += [extras, "185 UNIDADE CURRICULAR ELETIVA BCC - GRUPO I",
          "186 UNIDADE CURRICULAR ELETIVA BCC - GRUPO II", "RESUMO",
          f"FIXAS {fixas}", f"ELETIVAS {eletivas_h}",
          f"Carga horária extensionista: {extensao} horas do total cumprido pelo(a) estudante."]
    return "\n".join(L)


def hist(*a, **kw):
    return h.parsear_historico(texto(*a, **kw))


COMPLETO = INTER + G1 + G2 + G3 + EXT


# ------------------------------------------------------------------ parser

def test_parser_le_em_curso_ac_e_confere_horas():
    d = hist(COMPLETO, em_curso={"3582"},
             extras="9823 - ATIVIDADES COMPLEMENTARES EXTENSIONISTAS I\n"
                    "Docente: X Titulação: Doutorado 122 O 36 36 2 - CUMPRIDO\n"
                    "10127 - ATIVIDADES COMPLEMENTARES - BCT\n"
                    "Docente: X Titulação: Doutorado 122 O 312 - 17 - CUMPRIDO")
    tcc2 = next(x for x in d["disciplinas"] if x["codigo"] == "3582")
    assert tcc2["situacao"] == "EM CURSO" and tcc2["ch"] == 72 and tcc2["nota"] is None
    assert [(a["codigo"], a["ch"], a["chext"]) for a in d["atividades"]] == [
        ("7467", 144, 0), ("9823", 36, 36), ("10127", 312, 0)]
    assert d["horas_conferem"] is True and d["linhas_nao_lidas"] == []
    assert d["cr_confere"]
    assert d["grupos_desc"]["186"].endswith("GRUPO II")


def test_linha_ilegivel_e_denunciada():
    d = hist(COMPLETO, extras="1234 - UC ESTRANHA\nDocente: X Titulação: Doutorado ??? 9")
    assert d["linhas_nao_lidas"] == ["1234 - UC ESTRANHA"]
    assert "UC ESTRANHA" in f.formatar(f.auditar(d))


def test_ac_do_bct_nao_vale_como_ac_do_bcc():
    d = hist(COMPLETO, ac=False, extras="10127 - ATIVIDADES COMPLEMENTARES - BCT\n"
                                        "Docente: X Titulação: Doutorado 122 O 312 - 17 - CUMPRIDO")
    a = f.auditar(d)
    assert a["nivel"] == "nao_apto" and a["final"]["falta_h"] == {"ac": 144}


# ---------------------------------------------------------------- estrutura

def test_matriz_soma_a_carga_do_ppc():
    s = f.seed()
    assert (sum(u["ch"] for u in s["fixas"]) + f.INTER_H + f.AC_H + f.EXT_H
            + sum(g["minimo_h"] for g in s["grupos"].values())) == f.TOTAL_H


def test_nenhum_codigo_de_fixa_aparece_em_grupo_de_eletiva():
    s = f.seed()
    fixas = {c for u in s["fixas"] for c in u["codigos"] + u["equivalentes"]}
    for g in s["grupos"].values():
        for u in g["ucs"]:
            assert not fixas & set(u["codigos"] + u["equivalentes"]), u["nome"]


def test_nomes_equivalentes():
    assert chave("TCC I") == chave("Trabalho de Conclusão de Curso I")
    assert chave("TCC I") != chave("TCC II")
    assert chave("Interface Humano-Computador e Experiência do Usuário") == \
        chave("INTERAÇÃO HUMANO-COMPUTADOR E EXPERIÊNCIA DO USUÁRIO (UX)")
    assert chave("Álgebra Linear") != chave("Álgebra Linear II")


# ------------------------------------------------------------------ vereditos

def test_apto():
    a = f.auditar(hist(COMPLETO))
    assert a["nivel"] == "apto" and a["cumprido_h"] == f.TOTAL_H
    assert not a["concluir"] and not a["deferir"]


def test_apto_se_concluir():
    a = f.auditar(hist(COMPLETO, em_curso={"3582", "4412"}))
    assert a["nivel"] == "apto_se_concluir"
    assert set(a["concluir"]) == {"3582", "4412"}
    assert a["cumprido_h"] == f.TOTAL_H - 144


def test_fixa_faltando_impede():
    a = f.auditar(hist(COMPLETO, sem_fixas={"Compiladores"}))
    assert a["nivel"] == "nao_apto"
    assert "Compiladores" in f.formatar(a)


def test_reprovada_nao_conta():
    t = texto(COMPLETO).replace("2615 - COMPILADORES\nDocente: FULANO DE TAL Titulação: Doutorado 121 DF 72 - 4 90 8,0 APROVADO",
                                "2615 - COMPILADORES\nDocente: FULANO DE TAL Titulação: Doutorado 121 DF 72 - 4 90 3,0 REPROVADO")
    assert "REPROVADO" in t
    assert f.auditar(h.parsear_historico(t))["nivel"] == "nao_apto"


# ------------------------------------------------------------------ inferência

def test_eletiva_fora_da_lista_vira_condicao_nunca_certeza():
    a = f.auditar(hist(INTER + G1 + G2[:1] + G3 + EXT + [INFERENCIA]))
    assert a["nivel"] == "apto_se_deferir"
    assert a["deferir"] == [("4401", "g2")]
    assert a["cenarios"]["em_curso"]["falta_h"] == {"g2": 72}
    assert "Séries Temporais e Previsões" in f.formatar(a)


def test_otimizacao_linear_no_grupo_2():
    a = f.auditar(hist(INTER + G1 + G2[:1] + G3 + EXT + [OTIMIZACAO]))
    assert a["deferir"] == [("4148", "g2")]


def test_obrigatoria_nunca_e_inferida():
    a = f.auditar(hist(COMPLETO))
    fixas = {c for c in a["ucs"] if a["opcoes"].tem("e_fixa", f.clingo.String(c))}
    assert len(fixas) == len(f.seed()["fixas"])
    assert not fixas & {c for c, _ in a["vias"]} and not fixas & {c for c, _ in a["oficiais"]}


def test_grupo_1_e_fechado():
    a = f.auditar(hist(INTER + G1[:2] + G2 + G3 + EXT + [INFERENCIA, OTIMIZACAO]))
    assert a["nivel"] == "nao_apto" and a["final"]["falta_h"] == {"g1": 72}
    assert all(r != "g1" for _, r in a["vias"])


def test_excedente_do_grupo_1_fecha_o_grupo_2():
    extra = ("2199", "PARADIGMAS DE PROGRAMAÇÃO", "185", "DE", 72, 0)
    a = f.auditar(hist(INTER + G1 + [extra] + G2[:1] + G3 + EXT))
    assert a["nivel"] == "apto"


def test_uc_conta_em_um_componente_so():
    # Games serve à Extensionista; sozinha não pode fechar também as interdisciplinares
    a = f.auditar(hist(COMPLETO))
    cods = [c for c, *_ in a["final"]["alocacao"]]
    assert len(cods) == len(set(cods))


def test_oficial_tem_preferencia_sobre_inferida():
    a = f.auditar(hist(COMPLETO + [INFERENCIA, OTIMIZACAO]))
    assert a["nivel"] == "apto" and not a["deferir"]


def test_uc_de_outra_area_nao_e_inferida():
    extra = ("5773", "MATERIAIS CERÂMICOS", "102", "DE", 72, 0)
    extra = ("99999",) + extra[1:]
    a = f.auditar(hist(INTER + G1 + G2[:1] + G3 + EXT + [extra]))
    assert a["nivel"] == "nao_apto" and ("99999", "g2") not in a["vias"]


# ------------------------------------------------------------------ conversa

def _sessao():
    return hist(INTER + G1 + G2[:1] + G3 + EXT + [INFERENCIA], em_curso={"3582"})


def _confirma(d, pergunta):
    """Diz a decisão em texto livre e clica na confirmação oferecida."""
    antes = repr(d.get("formatura_decisoes"))
    r = f.responder(d, pergunta)
    assert repr(d.get("formatura_decisoes")) == antes, "texto livre gravou"
    frase = r["suggestions"][0]
    assert frase.startswith("Confirmar: ") and f"`{frase}`" in r["texto"]
    assert f.eh_pergunta(frase, d) and f.eh_confirmacao(frase, d)
    return f.responder(d, frase)


def test_detecta_perguntas_de_formatura():
    d = _sessao()
    for p in ("Esse aluno já pode se formar?", "quanto falta pra me formar", "ele está apto a colar grau?",
              "o que falta no grupo 2?", "quais eletivas faltam?", "quantas horas tem no eixo 2"):
        assert f.eh_pergunta(p, d), p
    for p in ("qual o meu CR?", "quem é o professor de compiladores?", "qual a ementa de Otimização Linear?",
              "como funciona o trancamento?", "quais as obrigatórias do BCC?"):
        assert not f.eh_pergunta(p, d), p
    assert not f.eh_pergunta("já posso me formar?", None)


def test_suposicao_nao_persiste_e_confirmacao_persiste():
    d = _sessao()
    r = f.responder(d, "E se a coordenação não aceitar Inferência e Análise de Regressão?")["texto"]
    assert "Supondo" in r and "72h no Grupo 2" in r
    assert not d.get("formatura_decisoes")
    _confirma(d, "Não aceito a de inferência no grupo 2.")
    assert d["formatura_decisoes"]["negadas"] == [("4401", "g2")]
    assert f.auditar(d, d["formatura_decisoes"])["nivel"] == "nao_apto"
    _confirma(d, "Pensando melhor, aceito inferência no grupo 2.")
    a = f.auditar(d, d["formatura_decisoes"])
    assert a["nivel"] == "apto_se_concluir" and d["formatura_decisoes"]["negadas"] == []


def test_replica_com_anafora_so_em_dialogo():
    d = _sessao()
    p = "e se eu não aceitar essa?"
    assert not f.eh_pergunta(p, d) and f.eh_pergunta(p, d, em_dialogo=True)
    assert "não aceitar Inferência" in f.responder(d, p)["texto"]


def test_pronome_retoma_a_uc_em_foco():
    d = _sessao()
    f.responder(d, "e se eu não aceitar a Inferência?")
    r = f.responder(d, "por que ela pode contar?")["texto"]
    assert r.startswith("**Inferência e Análise de Regressão**") and "pré-requisito" in r


def test_recusa_so_no_componente_citado():
    bio = ("5384", "BIOÉTICA E BIOSSEGURANÇA", "182", "DE", 36, 36)
    d = hist(INTER[1:] + G1 + G2 + G3 + EXT + [bio])
    _confirma(d, "não aceito Bioética e Biossegurança nas interdisciplinares")
    assert d["formatura_decisoes"]["negadas"] == [("5384", "inter")]


def test_decisao_sobre_uc_vale_fora_do_dialogo():
    d = _sessao()
    assert f.eh_pergunta("e se eu não aceitar a Inferência?", d)
    assert not f.eh_pergunta("Compiladores é difícil?", d)


def test_cr_em_terceira_pessoa():
    assert h.is_cr_request("qual o CR dele?") and h.is_cr_request("qual o CR desse aluno?")
    assert not h.is_cr_request("o que é o CR?")


def test_quadro_do_pdf_concorda_com_a_auditoria():
    a = f.auditar(_sessao())
    comps = f.quadro(a)["componentes"]
    assert sum(c["exigido"] for c in comps) == f.TOTAL_H
    assert sum(c["cumprido"] for c in comps) == a["cumprido_h"]
    g2 = next(c for c in comps if c["nome"].startswith("Grupo 2"))
    assert not g2["ok"] and "aceite da coordenação: Inferência" in g2["obs"]


def test_explica_por_que_conta():
    r = f.responder(_sessao(), "por que inferência pode contar no grupo 2?")["texto"]
    assert "pré-requisito oficial" in r and "Matemática Computacional" in r
    r = f.responder(_sessao(), "compiladores conta no grupo 2?")["texto"]
    assert "UC fixa" in r


ACE = "\n".join(f"{c} - ATIVIDADES COMPLEMENTARES EXTENSIONISTAS {r}\n"
                "Docente: X Titulação: Doutorado 122 O 36 36 2 - CUMPRIDO"
                for c, r in (("9823", "I"), ("9824", "II"), ("9825", "III")))


def test_ace_depende_da_coordenacao_e_aceite_coletivo_registra():
    # 108h oficiais + 108h de ACE
    d = hist([INTER[0], INTER[2]] + G1 + G2 + G3 + EXT, extras=ACE)
    a = f.auditar(d)
    assert a["nivel"] == "apto_se_deferir" and len(a["deferir"]) == 3
    _confirma(d, "aceito as atividades complementares extensionistas")
    assert len(d["formatura_decisoes"]["deferidas"]) == 3
    assert f.auditar(d, d["formatura_decisoes"])["nivel"] == "apto"


def test_decisao_sem_uc_identificada_e_avisada():
    d = _sessao()
    r = f.responder(d, "aceito a disciplina de vulcanologia")["texto"]
    assert "não registrei nenhuma" in r and not d.get("formatura_decisoes")


def test_pergunta_sobre_aceite_nao_e_decisao():
    d = _sessao()
    f.responder(d, "quais a coordenação precisa aceitar no grupo 2?")
    assert not d.get("formatura_decisoes")


# ------------------------------------------- revisão: decisões e captura

DUAS = [INFERENCIA, OTIMIZACAO]


def _duas():
    return hist(INTER + G1 + G3 + EXT + DUAS)


def _dec(d):
    x = d.get("formatura_decisoes") or {}
    return sorted(x.get("deferidas", [])), sorted(x.get("negadas", []))


INF, OTI = ("4401", "g2"), ("4148", "g2")


@pytest.mark.parametrize("p", [
    "a coordenação não vai aceitar a Inferência", "não pode aceitar Inferência",
    "não foi aceita a Inferência", "não quero que considere Inferência", "não aceito a Inferência",
    "a coordenação n aceitou Inferência", "a coordenação ñ aceitou Inferência",
    "a coordenação recusou a Inferência", "a Inferência não foi aceita", "indeferiram a Inferência"])
def test_recusa_e_gravada_como_recusa(p):
    d = _duas()
    _confirma(d, p)
    assert _dec(d) == ([], [INF]), p


@pytest.mark.parametrize("p", [
    "aceito a Inferência", "a coordenação aceitou a Inferência", "a Inferência foi aceita",
    "vou aceitar a Inferência", "pode aceitar a Inferência", "considere a Inferência no grupo 2",
    "deferiram a Inferência", "defiro a Inferência"])
def test_aceite_e_gravado_como_aceite(p):
    d = _duas()
    _confirma(d, p)
    assert _dec(d) == ([INF], []), p


@pytest.mark.parametrize("p", [
    "acho que não vão aceitar a Inferência", "ainda não validaram a Inferência", "não sei se aceitam a Inferência",
    "talvez aceitem a Inferência", "falta a coordenação aceitar a Inferência", "duvido que aceitem a Inferência",
    "a coordenação pode aceitar a Inferência", "não recuso a Inferência", "não posso deixar de aceitar a Inferência",
    "aceito todas menos a Inferência", "aceito Inferência, Otimização Linear não",
    "Inferência não e Otimização Linear aceito", "aceito Inferência ou Otimização Linear",
    "não aceito Inferência nem Otimização Linear", "de jeito nenhum aceito a Inferência",
    "em hipótese alguma aceito Inferência", "aceito Inferência coisa nenhuma",
    "é mentira que aceitaram a Inferência", "a coordenação dificilmente aceita Inferência",
    "a coordenação aceita Inferência só no BMC", "li que o BMC aceita Inferência",
    "a outra turma aceitou Inferência", "aceito Inferência no lugar de Otimização Linear",
    "aceito Inferência em vez de Otimização Linear",
    "confirmar: aceitar Inferência e Análise de Regressão no Grupo 2",
    "Confirmar: aceitar Inferência e Análise de Regressão no Grupo 2",
    "não, aceito a Inferência", "se aceitarem a Inferência, ele se forma",
    "aceito a Inferência e não aceito a Inferência", "sem o aceite da Inferência"])
def test_incerteza_ou_ambiguidade_nao_grava(p):
    d = _duas()
    f.responder(d, p)
    assert _dec(d) == ([], []), p


def test_hipotese_negada_supoe_recusa():
    r = f.responder(_duas(), "acho que não vão aceitar a Inferência")["texto"]
    assert r.startswith("**Supondo: não aceitar Inferência")


def test_pendencia_e_dita():
    assert "ainda não decidiu" in f.responder(_duas(), "ainda não validaram a Inferência")["texto"]


@pytest.mark.parametrize("p,esperado", [
    ("aceito Inferência e Análise de Regressão e não aceito Otimização Linear", ([INF], [OTI])),
    ("aceito Inferência e não aceito Otimização Linear", ([INF], [OTI])),
    ("não aceito Inferência, mas aceito Otimização Linear", ([OTI], [INF])),
    ("aceito Inferência e Otimização Linear", ([OTI, INF], [])),
    ("n aceito Inferência, aceito Otimização Linear", ([OTI], [INF]))])
def test_duas_ucs_na_mesma_frase(p, esperado):
    d = _duas()
    _confirma(d, p)
    assert _dec(d) == esperado


def test_nome_de_uc_com_cara_de_verbo():
    d = _duas()
    _confirma(d, "aceito Inferência e Validação e Verificação de Software")
    assert _dec(d) == ([INF], [])


@pytest.mark.parametrize("ano,avisa", [(2016, True), (2019, True), (2022, True), (2023, False), (2026, False)])
def test_ano_de_ingresso(ano, avisa):
    d = h.parsear_historico(texto(COMPLETO).replace("ingresso: 2026", f"ingresso: {ano}"))
    r = f.formatar(f.auditar(d))
    assert ("segue esta mesma matriz" in r) == avisa
    assert any("matriz" in c["obs"] for c in f.quadro(f.auditar(d))["componentes"]) == avisa


def test_leitura_que_nao_confere_nunca_da_apto():
    d = h.parsear_historico(re.sub(r"FIXAS \d+", "FIXAS 999", texto(COMPLETO)))
    assert d["horas_conferem"] is False
    a = f.auditar(d)
    assert a["nivel"] == "inconclusivo"
    r = f.formatar(a)
    assert "Não dá para confirmar" in r and "Apto(a) a colar grau" not in r and "não bate com o RESUMO" in r


@pytest.mark.parametrize("p", [
    "quantas vezes posso dar falta em uma disciplina?", "quanto falta para acabar o semestre?",
    "quais documentos preciso para pedir o diploma?", "quando é a colação de grau?",
    "quais disciplinas do grupo 2 são ofertadas no próximo semestre?",
    "quais os requisitos para me formar em matemática computacional?",
    "quanto custa a formatura?", "tem festa de formatura?", "como faço para colar grau antecipado?",
    "o que é integralização?", "o BCT exige o quê para se formar?", "tem vaga no grupo 2 de algoritmos?",
    "quais disciplinas têm falta de vagas?", "quantas faltas posso ter em Compiladores?", "quanto falta para as férias?",
    "tenho 40 horas de monitoria, quanto falta de atividades complementares?",
    "estou apto a cursar Compiladores?", "quais as eletivas do grupo 2 do BCC?"])
def test_nao_captura_outros_assuntos(p):
    d = _sessao()
    assert not f.eh_pergunta(p, d), p


@pytest.mark.parametrize("p", [
    "me formo esse semestre?", "dá pra eu me formar no fim do semestre?", "consigo terminar o curso esse semestre?",
    "to formando?", "se eu passar em TCC II eu me formo?", "ele cumpriu a extensão?", "o aluno concluiu o curso?",
    "o que falta?", "quanto falta pra ele?", "quantas horas faltam?", "o que falta para esse aluno?",
    "já posso pegar o diploma?", "posso colar grau?", "quantas disciplinas faltam para eu me formar?",
    "falta alguma eletiva?", "quais as pendências dele?", "o que é preciso para se formar no BCC?"])
def test_continua_capturando_formatura(p):
    assert f.eh_pergunta(p, _sessao()), p


def test_confirmacao_e_por_igualdade():
    d = _duas()
    frase = f.responder(d, "aceito a Inferência")["suggestions"][0]
    for quase in (frase.lower(), frase + "?", frase.replace("aceitar", "não aceitar"), "não " + frase,
                  frase + " e Otimização Linear no Grupo 2"):
        f.responder(d, quase)
        assert _dec(d) == ([], []), quase
    assert "não é igual" in f.responder(d, frase.replace("Inferência", "Vulcanologia"))["texto"]
    f.responder(d, f"  {frase}\n")
    assert _dec(d) == ([INF], [])


def test_confirmacao_antiga_nao_desfaz_a_decisao_sobre_outra_uc():
    d = _duas()
    velha = f.responder(d, "não aceito Otimização Linear")["suggestions"][0]
    _confirma(d, "aceito a Inferência")
    f.responder(d, velha)
    assert _dec(d) == ([INF], [OTI])


def test_apagar_decisoes_tambem_pede_confirmacao():
    d = _duas()
    assert "nenhuma decisão gravada" in f.responder(d, "zera as decisões")["texto"]
    _confirma(d, "aceito a Inferência")
    f.responder(d, "não esquece minhas decisões")
    assert _dec(d) == ([INF], [])
    f.responder(d, f.responder(d, "zera as decisões")["suggestions"][0])
    assert _dec(d) == ([], [])


def test_confirmacao_vale_so_na_conversa_que_a_ofereceu():
    frase = f.responder(_duas(), "aceito a Inferência")["suggestions"][0]
    outra = _duas()
    f.responder(outra, frase)
    assert _dec(outra) == ([], [])


# ------------------------------------------------ ficha do(a) estudante

@pytest.mark.parametrize("p,tipo", [
    ("ele tem alguma reprovação?", "reprovacoes"), ("o Pedro reprovou em alguma coisa?", "reprovacoes"),
    ("quantas horas de extensão ele tem?", "extensao"), ("ele já cumpriu as atividades complementares?", "ac"),
    ("quais eletivas ele fez?", "eletivas"), ("quais obrigatórias ele ainda não fez?", "fixas"),
    ("ele já fez o TCC I?", "tcc"), ("o que ele está cursando agora?", "cursando"),
    ("ele está dentro do prazo de integralização?", "prazo"), ("quantos semestres ele já cursou?", "prazo"),
    ("qual o prazo máximo para me formar?", "prazo"), ("ele precisa fazer estágio?", "estagio"),
    ("ele fez o ENADE?", "enade"), ("ele precisa de LIBRAS?", "libras"), ("quais foram as notas dele?", "notas"),
    ("qual a nota dele em Compiladores?", "uc"), ("ele fez Realidade Virtual e Aumentada?", "uc"),
    ("e se ele reprovar no TCC II?", "se_reprovar"), ("resuma a situação desse aluno", "resumo")])
def test_consulta_da_coordenacao(p, tipo):
    d = _sessao()
    assert fa.classificar(d, p) == tipo and f.eh_pergunta(p, d)
    assert f.responder(d, p)["texto"]


@pytest.mark.parametrize("p", [
    "ele pode trancar a matrícula?", "quem é o professor de Compiladores?", "quais as obrigatórias do BCC?",
    "o estágio é obrigatório na engenharia de computação?", "qual a ementa de Compiladores?",
    "a coordenação não aceitou a Inferência", "o que falta para ele se formar?"])
def test_consulta_nao_invade_outros_assuntos(p):
    assert fa.classificar(_sessao(), p) is None


def test_reprovacao_aparece_com_nota_e_recuperacao():
    t = texto(COMPLETO) .replace("RESUMO", "9999 - UC QUALQUER\nDocente: X Titulação: Doutorado 102 DE 72 - 4 90 3,0 REPROVADO\nRESUMO", 1)
    r = f.responder(h.parsear_historico(t), "ele tem reprovação?")["texto"]
    assert "1 reprovação" in r and "nota 3,0" in r and "não recuperada" in r
    assert "Nenhuma reprovação" in f.responder(_sessao(), "ele tem reprovação?")["texto"]


def test_supor_reprovacao_refaz_a_conta_sem_gravar():
    d = hist(COMPLETO, em_curso={"3582"})
    assert f.auditar(d)["nivel"] == "apto_se_concluir"
    r = f.responder(d, "e se ele reprovar no TCC II?")["texto"]
    assert "Supondo reprovação" in r and "inviável" in r and "TCC II" in r
    assert f.auditar(d)["nivel"] == "apto_se_concluir"


def test_reprovar_em_uc_que_sobra_nao_muda_a_formatura():
    d = hist(COMPLETO + [INFERENCIA], em_curso={"4401"})
    assert "não muda a situação" in f.responder(d, "e se ele reprovar em Inferência?")["texto"]


def test_quem_veio_do_bct_conta_desde_o_primeiro_semestre():
    d = h.parsear_historico(texto(COMPLETO).replace("ANO/SEM | 2025/1", "ANO/SEM | 2019/1"))
    assert d["ano_ingresso"] == 2026
    assert "Entrada em 2019" in f.formatar(f.auditar(d))
    r = f.responder(d, "ele está no prazo?")["texto"]
    assert "2019/1" in r and "2024/2" in r and "ingresso no BCT" in r


# ------------------------------------------------------ texto do PPC 2025

def _antigo(ano, nome="BIOÉTICA", ch=72):
    """Duas interdisciplinares SEM extensão, cursadas em `ano`, no lugar de 144h do PPC."""
    uc = [("77001", nome + " A", "182", "DE", ch, 0), ("77002", nome + " B", "182", "DE", ch, 0)]
    return h.parsear_historico(texto(INTER[:2] + uc + G1 + G2 + G3 + EXT).replace("2025/1", f"{ano}/1"))


def test_interdisciplinar_anterior_a_2023_pode_contar():
    a = f.auditar(_antigo(2021))
    assert a["nivel"] == "apto_se_deferir"
    assert a["deferir"] == [("77001", "inter"), ("77002", "inter")]
    assert "seção 7.4" in f.formatar(a) and "Composição" not in f.formatar(a)
    assert f.auditar(_antigo(2024))["nivel"] == "nao_apto"


def test_composicao_das_interdisciplinares():
    assert "Composição" not in f.formatar(f.auditar(hist(COMPLETO)))
    d = hist([INTER[0], INTER[2]] + G1 + G2 + G3 + EXT, extras=ACE)   # 36 + 72 + 3 x 36
    r = f.formatar(f.auditar(d))
    assert "duas de 72h" in r and "falta uma interdisciplinar de 72h" in r


def test_eletiva_extensionista_fora_das_citadas_pede_apreciacao():
    outra = ("77003", "UC EXTENSIONISTA QUALQUER", "102", "DE", 36, 20)
    assert "apreciação da comissão" in f.formatar(f.auditar(hist(INTER + G1 + G2 + G3 + [outra])))
    assert "apreciação da comissão" not in f.formatar(f.auditar(hist(COMPLETO)))


def test_ihc_antiga_vale_como_fixa():
    nome = next(u["nome"] for u in f.seed()["fixas"] if "Humano" in u["nome"])
    antiga = ("77004", "INTERFACE HUMANO-COMPUTADOR", "102", "DE", 72, 0)
    assert f.auditar(hist(COMPLETO + [antiga], sem_fixas={nome}))["nivel"] == "apto"


def test_grupo_4_e_a_extensionista():
    assert f.responder(_sessao(), "o que falta no grupo 4?")["texto"].startswith("### Eletiva Extensionista")
