% Cada UC conta em UM componente só. Entre as alocações possíveis, escolhe a que
% (4) deixa menos horas faltando, (3) depende de menos enquadramentos inferidos,
% (2) usa os de evidência mais forte e (1) ocupa menos UCs. O nível 0 só desempata,
% para a resposta ser sempre a mesma.
%   opcao(C,R,H,M,Peso)   M: oficial | inferido
%   exigido(R,E)  ordem(C,N)
{ aloca(C, R, H, M, W) : opcao(C, R, H, M, W) } 1 :- opcao(C, _, _, _, _).
soma(R, S) :- exigido(R, _), S = #sum { H, C : aloca(C, R, H, _, _) }.
falta(R, E - S) :- exigido(R, E), soma(R, S), S < E.
#minimize { D@4, R : falta(R, D) }.
#minimize { 1@3, C : aloca(C, _, _, inferido, _) }.
#minimize { 100 - W@2, C : aloca(C, _, _, inferido, W) }.
#minimize { 1@1, C : aloca(C, _, _, _, _) }.
#minimize { N@0, C : aloca(C, _, _, _, _), ordem(C, N) }.
#show aloca/5.
