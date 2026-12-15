"""
MultiAgentRAG - Entry point do sistema multi-agente FESP-AI.

Substitui o uso direto de RAGUnifesp.query() pela pipeline LangGraph,
mantendo compatibilidade total com a API existente.
"""

import os

from typing import Dict, Optional, List
from .rag import RAGUnifesp
from .config import Config


class MultiAgentRAG:
    """
    Wrapper sobre RAGUnifesp que adiciona a camada multi-agente via LangGraph.

    A lógica de sincronização, Knowledge Graph e embeddings é idêntica ao RAGUnifesp.
    A diferença está no método `query()`, que agora roteia para agentes especializados.
    """

    AGENT_METADATA = {
        "disciplinas": {
            "label": "Agente Disciplinas",
            "description": "Especialista em disciplinas, pré-requisitos e ementas",
            "color": "#10b981",
            "icon": "BookOpen",
        },
        "docentes": {
            "label": "Agente Docentes",
            "description": "Especialista em docentes, áreas e contatos",
            "color": "#8b5cf6",
            "icon": "Users",
        },
        "cursos": {
            "label": "Agente Cursos",
            "description": "Especialista em matrizes curriculares e estrutura dos cursos",
            "color": "#f59e0b",
            "icon": "GraduationCap",
        },
        "regimentos": {
            "label": "Agente Regimentos",
            "description": "Especialista em normas, regimentos e regulamentos",
            "color": "#ef4444",
            "icon": "FileText",
        },
        "conversa": {
            "label": "Assistente Conversacional",
            "description": "Saudações, agradecimentos e conversa do dia a dia",
            "color": "#22c55e",
            "icon": "MessageCircle",
        },
        "montar_grade": {
            "label": "Planejador de Trajetória",
            "description": "Monta sua grade semestre a semestre respeitando pré-requisitos",
            "color": "#a855f7",
            "icon": "Route",
        },
        "noticias": {
            "label": "Notícias UNIFESP",
            "description": "Notícias e novidades oficiais do campus (ao vivo)",
            "color": "#eab308",
            "icon": "Newspaper",
        },
        "web_sjc": {
            "label": "Site do Campus",
            "description": "Busca em qualquer página do site do campus SJC",
            "color": "#0ea5e9",
            "icon": "Globe",
        },
        "fallback": {
            "label": "Assistente Geral",
            "description": "Assistente geral UNIFESP ICT",
            "color": "#6b7280",
            "icon": "Bot",
        },
        "symbolic_kg": {
            "label": "Knowledge Graph",
            "description": "Resposta direta do Knowledge Graph - sem LLM, 0% alucinação",
            "color": "#0ea5e9",
            "icon": "Network",
        },
        "multi": {
            "label": "Resposta Combinada",
            "description": "Pergunta com mais de um pedido - cada parte respondida pelo agente certo",
            "color": "#14b8a6",
            "icon": "Layers",
        },
        "clarify": {
            "label": "Esclarecimento",
            "description": "Fontes em conflito ou pergunta ambígua - o assistente pergunta de volta",
            "color": "#f59e0b",
            "icon": "HelpCircle",
        },
        "comunicados": {
            "label": "Comunicados",
            "description": "Avisos enviados por email às listas institucionais, por data",
            "color": "#8b5cf6",
            "icon": "Mail",
        },
    }

    def __init__(self, config: Config = None):
        self.config = config or Config()
        self._rag = RAGUnifesp(config=self.config)
        self._pipeline = None
        self.llm = None
        self.chain = None
        self.knowledge_graph = None
        self.graph_rag = None
        self.relation_extractor = None
        self.graph_enricher = None

    def sync(self, force: bool = False) -> bool:
        """Inicializa o RAG e constrói a pipeline multi-agente."""
        result = self._rag.sync(force=force)

        self.llm = self._rag.llm
        self.chain = self._rag.chain
        self.knowledge_graph = self._rag.knowledge_graph
        self.graph_rag = self._rag.graph_rag
        self.relation_extractor = self._rag.relation_extractor
        self.graph_enricher = self._rag.graph_enricher

        if self.knowledge_graph is not None and getattr(self._rag, "embeddings", None):
            try:
                self.knowledge_graph.kgc.set_embeddings(self._rag.embeddings)
            except Exception:
                pass

        self._build_pipeline()

        return result

    def _build_pipeline(self):
        """Constrói a pipeline LangGraph com os agentes especializados."""
        try:
            from .workflow.pipeline import build_pipeline
            self._pipeline = build_pipeline(self._rag)
            print("Pipeline multi-agente inicializada!")
        except Exception as e:
            print(f"[MultiAgentRAG] Erro ao construir pipeline: {e}")
            self._pipeline = None

    def query(self, question: str, history: str = "") -> str:
        """
        Processa a pergunta pelo sistema multi-agente.
        Retorna apenas o texto da resposta (compatibilidade com api.py).
        """
        result = self.query_with_metadata(question, history=history)
        return result["response"]

    def query_with_metadata(
        self, question: str, history: str = "", original_question: str = None,
        historico: Optional[Dict] = None, _sub: bool = False,
    ) -> Dict:
        """
        Processa a pergunta e retorna resposta + metadados do agente ativo.

        `history`: últimas trocas formatadas ("Aluno: ...\nAssistente: ...") para
        continuidade de diálogo nos prompts dos agentes.
        `original_question`: pergunta como o aluno digitou (antes do
        ContextResolver) - registrada na fila de misses.
        `_sub`: True quando esta chamada é uma subpergunta de uma pergunta
        composta - desliga a decomposição (anti-recursão) e o offer de AC.
        """
        if not self._pipeline:
            response = self._rag.query(question)
            return {
                "response": response,
                "active_agent": "fallback",
                "agent_metadata": self.AGENT_METADATA["fallback"],
            }

        if not _sub and os.getenv("FESPAI_DECOMPOSE", "1") != "0":
            resultado_composto = self._maybe_responder_composta(
                original_question or question, history, historico
            )
            if resultado_composto is not None:
                return resultado_composto

        initial_state = {
            "question": question,
            "question_original": original_question or question,
            "enhanced_question": question,
            "history": history,
            "historico": historico,
            "active_agent": "fallback",
            "intent": "unknown",
            "term": "",
            "confidence": 0.0,
            "context": "",
            "response": "",
            "sources": [],
            "retry_count": 0,
        }

        try:
            from .workflow.second_chance import run_with_second_chance, is_miss_response
            from . import telemetry
            if os.getenv("FESPAI_SECOND_CHANCE", "1") == "0":
                final_state = self._pipeline.invoke(initial_state)
            else:
                final_state = run_with_second_chance(
                    self._pipeline.invoke, initial_state, telemetry.incr
                )
            if final_state.get("retry_from_agent"):
                print(
                    f"[SecondChance] retry recuperado: "
                    f"{final_state['retry_from_agent']} → "
                    f"{final_state.get('active_agent', '?')}"
                )
            active_agent = final_state.get("active_agent", "fallback")

            final_response = final_state.get("response", "")
            if is_miss_response(final_response):
                from .misses_queue import record_miss
                agentes = [active_agent]
                tried = final_state.get("retry_agent_tried")
                if tried and tried not in agentes:
                    agentes.append(tried)
                record_miss(
                    question=original_question or question,
                    enhanced_question=question,
                    agentes=agentes,
                    resposta=final_response,
                )
                telemetry.incr("miss_registrado")

            # Completude (Perceive/Evaluate do MetaKGRAG): entidade do KG citada
            # na pergunta e ausente da resposta. Fase 1: só observa e registra.
            cobertura = None
            if final_response and not is_miss_response(final_response):
                from .workflow.coverage import avaliar_cobertura
                cobertura = avaliar_cobertura(
                    self.knowledge_graph, original_question or question,
                    final_response, active_agent,
                    intent=final_state.get("intent", ""),
                )
                if cobertura and cobertura["faltantes"]:
                    telemetry.incr("cobertura_incompleta")
                    print(f"[Cobertura] {active_agent} não cobriu: "
                          f"{cobertura['faltantes']}")
                if cobertura and cobertura.get("atributos_faltantes"):
                    telemetry.incr("atributo_incompleto")
                    print(f"[Cobertura] {active_agent} omitiu atributo: "
                          f"{cobertura['atributos_faltantes']}")
                elif cobertura and cobertura.get("ausencia_confessa"):
                    telemetry.incr("ausencia_confessa")

            if final_response and not is_miss_response(final_response) and not _sub:
                from .atividades_complementares import maybe_append_offer
                offered = maybe_append_offer(
                    original_question or question, final_response
                )
                if offered != final_response:
                    final_state["response"] = offered
                    telemetry.incr("ac_offer_appended")

            # Clarify já traz suas próprias opções clicáveis (as interpretações em
            # conflito). Só gera followups normais quando não é esclarecimento.
            suggestions = final_state.get("suggestions")
            if not suggestions:
                from .followups import suggest_followups
                suggestions = suggest_followups(
                    final_state.get("intent", ""),
                    final_state.get("term", ""),
                    final_state.get("response", ""),
                    kg=self.knowledge_graph,
                )

            return {
                "response": final_state.get("response", ""),
                "active_agent": active_agent,
                "intent": final_state.get("intent", "unknown"),
                "term": final_state.get("term", ""),
                "confidence": final_state.get("confidence", 0.0),
                "context": final_state.get("context", ""),
                "sources": final_state.get("sources", []),
                "plan_request": final_state.get("plan_request"),
                "graph_data": final_state.get("graph_data"),
                "list_data": final_state.get("list_data"),
                "ac_data": final_state.get("ac_data"),
                "relatorio": final_state.get("relatorio"),
                "suggestions": suggestions,
                "cobertura": cobertura,
                "agent_metadata": self.AGENT_METADATA.get(
                    active_agent, self.AGENT_METADATA["fallback"]
                ),
            }
        except Exception as e:
            print(f"[MultiAgentRAG] Erro na pipeline: {e}")
            response = self._rag.query(question)
            return {
                "response": response,
                "active_agent": "fallback",
                "agent_metadata": self.AGENT_METADATA["fallback"],
            }


    def _maybe_responder_composta(
        self, pergunta_bruta: str, history: str, historico: Optional[Dict],
    ) -> Optional[Dict]:
        from .decomposer import (
            pode_ser_composta,
            decompor_pergunta,
            combinar_respostas,
        )
        from . import telemetry

        if not pode_ser_composta(pergunta_bruta):
            return None
        telemetry.incr("decompose_candidata")
        # confirmação da auditoria de formatura: frase exata, não se fatia
        try:
            from .normas.formatura import eh_confirmacao
            if eh_confirmacao(pergunta_bruta, historico):
                return None
        except Exception:
            pass
        subs = decompor_pergunta(pergunta_bruta, self.llm, telemetry.incr)
        if not subs:
            return None
        # Subperguntas todas sobre a formatura do histórico carregado são UMA
        # pergunta: a auditoria responde inteira, e fatiar perde o contexto.
        try:
            from .normas.formatura import eh_pergunta as _eh_formatura
            if (_eh_formatura(pergunta_bruta, historico)
                    and all(_eh_formatura(s, historico, True) for s in subs)):
                telemetry.incr("decompose_formatura_unica")
                return None
        except Exception:
            pass
        print(f"[Decomposer] pergunta composta -> {len(subs)} subperguntas: {subs}")

        resultados = []
        for sub in subs:
            resultados.append(
                self.query_with_metadata(
                    sub,
                    history=history,
                    original_question=sub,
                    historico=historico,
                    _sub=True,
                )
            )
        # a réplica à auditoria vale mesmo que outra subpergunta tenha vindo depois
        if isinstance(historico, dict) and any(
                r.get("intent") == "auditoria_formatura" for r in resultados):
            historico["formatura_turno"] = historico.get("_turno", 0)
        combinado = combinar_respostas(subs, resultados)
        from .workflow.coverage import combinar_coberturas
        combinado["cobertura"] = combinar_coberturas(
            [r.get("cobertura") for r in resultados]
        )
        combinado["agent_metadata"] = self.AGENT_METADATA.get(
            combinado["active_agent"], self.AGENT_METADATA["fallback"]
        )
        telemetry.incr("decompose_respondida")
        return combinado

    def list_sources(self) -> Dict[str, int]:
        return self._rag.list_sources()

    def extract_relations(self, text: str, min_confidence: float = 0.6) -> List[Dict]:
        return self._rag.extract_relations(text, min_confidence)

    def enrich_graph_from_text(self, text: str, min_confidence: float = 0.7) -> Dict:
        return self._rag.enrich_graph_from_text(text, min_confidence)
