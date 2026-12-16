% Integralização do BCC (PPC 2025, matriz 2023): que UC pode contar em que componente, e o
% que falta para colar grau.
%
% Avaliado em duas passadas por formatura.py:
%   1. opções: oficial/2 e pode_contar/3, com prova;
%   2. veredito: com as horas já alocadas (alocacao.lp: cada UC em UM
%      componente só), falta_fixa/1, falta_h/2, apto/0.
%
% Entradas:
%   uc(C) ace(C)               UC do histórico; Atividade Compl. Extensionista
%   ext(C,X)  ch(C,H)          horas de extensão e totais
%   corresponde(C,F)           C é a UC fixa F (código, equivalente ou nome)
%   lista(C,G)                 C está na lista do Grupo G no PPC/página do curso
%   registro(C,G)              o próprio histórico registra C no Grupo G
%   lista_inter(C)             C é uma das interdisciplinares extensionistas do PPC
%   interdisciplinar(C)        classificada interdisciplinar (histórico ou DAE)
%   no_catalogo(C)             consta no catálogo de UCs do ICT
%   prereq_de(C,D,G)           C é pré-requisito oficial de D, e D é da lista de G
%   fixa_bmc(C)                fixa específica da Matemática Computacional
%   afinidade(C,G,P) limiar(L) percentil da afinidade de ementa com o grupo G
%   antes_2023(C)              cursada antes de 2023 por quem entrou no BCT antes de 2023
%   negada(C,R) deferida(C,R)  decisão da coordenação informada na conversa
%   valida(C)                  concluída (ou em curso, no cenário que a supõe)
%   exigido(R,H) alocada(C,R,H)   componentes de eletivas
%   minimo(Comp,H) horas(Comp,H)  ac | extensao, lidos do resumo do histórico
% Componentes R: g1 g2 g3 ext inter.

%! fixa | PPC do BCC 2025, matriz curricular | UC obrigatória do BCC/BCT: nunca conta como eletiva.
e_fixa(C) :- corresponde(C, _).
eletiva(C) :- uc(C), not e_fixa(C).

%! lista_ppc | PPC do BCC 2025, listas dos Grupos 1 a 3 | A UC está na lista oficial do grupo.
oficial(C, G) :- eletiva(C), lista(C, G).

%! registro_hist | Histórico Acadêmico, código de grupo | O próprio histórico registra a UC nesse grupo do BCC.
oficial(C, G) :- eletiva(C), registro(C, G).

%! g1_em_g2 | Trajetória Acadêmica do BCC, Tabela 2 | O Grupo 2 aceita qualquer eletiva do Grupo 1.
oficial(C, g2) :- oficial(C, g1).

%! ext15 | PPC do BCC 2025, Eletiva Extensionista | Vale qualquer UC da UNIFESP com pelo menos 15h de extensão.
oficial(C, ext) :- eletiva(C), ext(C, X), X >= 15.

%! inter_ppc | PPC do BCC 2025, interdisciplinares extensionistas | A UC está entre as interdisciplinares extensionistas do PPC.
oficial(C, inter) :- eletiva(C), lista_inter(C).

%! deferida | (decisão da coordenação informada na conversa) | Enquadramento deferido.
oficial(C, R) :- deferida(C, R).

% ---------------------------------------------------- enquadramento inferido
% O Grupo 1 é lista FECHADA; só os Grupos 2 e 3 admitem "outra definida e
% validada pela comissão de curso que conste no catálogo geral do ICT".

%! clausula_aberta | Trajetória Acadêmica do BCC, Tabela 2 | Os Grupos 2 e 3 aceitam outra UC do catálogo do ICT validada pela comissão do curso.
aberto(g2).
aberto(g3).
em_lista(C) :- lista(C, _).
em_lista(C) :- registro(C, _).
em_lista(C) :- lista_inter(C).
candidata(C, G) :- eletiva(C), not em_lista(C), no_catalogo(C), aberto(G).

%! inf_prereq | (inferência: cadeia de pré-requisitos) | A UC é pré-requisito oficial de uma UC da lista do grupo.
pode_contar(C, G, prereq) :- candidata(C, G), prereq_de(C, _, G), not oficial(C, G), not negada(C, G).

%! inf_bmc | (inferência: matriz da Matemática Computacional) | A UC é fixa da formação específica do BMC, e o Grupo 2 é o de Matemática e Computação.
pode_contar(C, g2, bmc) :- candidata(C, g2), fixa_bmc(C), not oficial(C, g2), not negada(C, g2).

%! inf_ementa | (inferência: afinidade de ementa) | A ementa é tão próxima das UCs oficiais do grupo quanto a mediana delas entre si.
pode_contar(C, G, ementa) :- candidata(C, G), afinidade(C, G, P), limiar(L), P >= L, not oficial(C, G), not negada(C, G).

%! inter_pre2023 | PPC do BCC 2025, seção 7.4 | Entrada no BCT antes de 2023: interdisciplinares cursadas antes de 2023 podem ser consideradas extensionistas.
pode_contar(C, inter, ppc) :- eletiva(C), interdisciplinar(C), antes_2023(C), not oficial(C, inter), not negada(C, inter).

%! inf_inter | (inferência: classificação da DAE) | Interdisciplinar com carga 100% extensionista, mas fora das listadas no PPC.
pode_contar(C, inter, dae) :- eletiva(C), interdisciplinar(C), ext(C, H), ch(C, H), not oficial(C, inter), not negada(C, inter).

%! inf_ace | (inferência: horas extensionistas) | Atividade Complementar Extensionista: é extensão lançada como UC, mas o PPC pede UC interdisciplinar.
pode_contar(C, inter, ace) :- ace(C), not oficial(C, inter), not negada(C, inter).

% ------------------------------------------------------------------ veredito

%! exige_fixas | Art. 104; PPC do BCC 2025, matriz curricular | Toda UC fixa tem de ser cumprida.
fixa_cumprida(F) :- fixa(F), corresponde(C, F), valida(C).
falta_fixa(F) :- fixa(F), not fixa_cumprida(F).

%! exige_horas | Art. 104; PPC do BCC 2025, carga mínima por componente | Cada componente de eletivas tem de atingir a carga mínima.
falta_h(R, E - S) :- exigido(R, E), S = #sum { H, C : alocada(C, R, H) }, S < E.
falta_h(R, E - H) :- minimo(R, E), horas(R, H), H < E.

%! apto | Art. 160 | Cumpridas todas as exigências, o(a) estudante está apto(a) a colar grau.
pendente :- falta_fixa(_).
pendente :- falta_h(_, _).
apto :- not pendente.
