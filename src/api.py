#!/usr/bin/env python3
import warnings
import os
import re
import logging
from typing import List, Optional, Dict
from datetime import datetime, timedelta
from collections import OrderedDict
from uuid import uuid4

warnings.filterwarnings("ignore")
os.environ["PYTHONWARNINGS"] = "ignore"

try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.NotOpenSSLWarning)
except ImportError:
    pass

from pathlib import Path
import json
import asyncio
from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from .multi_agent_rag import MultiAgentRAG
from .planner import plan_curriculum, DEFAULT_MAX_CREDITOS
from .context_resolver import context_resolver
from .llm_judge import judge_answer
from langchain_ollama import OllamaLLM
from .llm_provider import provedor as provedor_llm, uso_snapshot

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="FESP-AI API", version="0.1.0")

cors_origins = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://frontend:3000",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "https://fesp-ai.vercel.app",
]
# origens extras via env (CORS_ORIGINS separadas por vírgula), sem mexer no código
cors_origins += [
    o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    # previews do Vercel (fesp-ai-<hash>-*.vercel.app) também liberados
    allow_origin_regex=r"https://fesp-ai-.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

rag: MultiAgentRAG = None


def ensure_ollama_model(ollama_url: str, model: str):
    """
    Garante que o modelo exista no Ollama.
    Se não existir, tenta fazer pull automaticamente.
    """
    if not model:
        return
    import requests

    try:
        show = requests.post(f"{ollama_url}/api/show", json={"name": model}, timeout=30)
        if show.status_code == 200:
            return
    except Exception:
        pass

    print(f"  - Baixando modelo no Ollama: {model}")
    r = requests.post(
        f"{ollama_url}/api/pull",
        json={"name": model, "stream": False},
        timeout=60 * 30,
    )
    r.raise_for_status()


MAX_CONVERSATIONS = 1000
CONVERSATION_TTL = timedelta(hours=24)

conversations: OrderedDict[str, List[dict]] = OrderedDict()
historicos: OrderedDict[str, Dict] = OrderedDict()
_MAX_HISTORICOS = 200
conversation_timestamps: Dict[str, datetime] = {}


def cleanup_old_conversations():
    """Remove conversas antigas e limita o número total de conversas."""
    now = datetime.now()
    
    expired = [
        cid for cid, ts in conversation_timestamps.items()
        if now - ts > CONVERSATION_TTL
    ]
    for cid in expired:
        conversations.pop(cid, None)
        conversation_timestamps.pop(cid, None)
    
    while len(conversations) > MAX_CONVERSATIONS:
        oldest_cid, _ = conversations.popitem(last=False)
        conversation_timestamps.pop(oldest_cid, None)
    
    if expired:
        logger.info(f"[CLEANUP] Removidas {len(expired)} conversas expiradas. Total: {len(conversations)}")


HISTORY_PROMPT_MAX_TURNS = 6
HISTORY_PROMPT_MAX_CHARS_PER_MSG = 350


def format_history_for_prompt(messages: List[dict]) -> str:
    """Formata as últimas trocas como "Aluno: ... / Assistente: ..." para o prompt."""
    import re as _re
    linhas = []
    for msg in messages[-HISTORY_PROMPT_MAX_TURNS:]:
        papel = "Aluno" if msg.get("role") == "user" else "Assistente"
        content = _re.sub(r"\s+", " ", str(msg.get("content", ""))).strip()
        if len(content) > HISTORY_PROMPT_MAX_CHARS_PER_MSG:
            content = content[:HISTORY_PROMPT_MAX_CHARS_PER_MSG].rsplit(" ", 1)[0] + "…"
        if content:
            linhas.append(f"{papel}: {content}")
    return "\n".join(linhas)


class Message(BaseModel):
    role: str
    content: str
    timestamp: Optional[str] = None


class ChatRequest(BaseModel):
    message: str
    conversation_id: Optional[str] = None
    include_history: bool = True
    max_history: int = 10


class ChatEvalRequest(BaseModel):
    message: str
    include_history: bool = False
    max_history: int = 0
    include_context: bool = True
    include_sources: bool = True


class ChatEvalResponse(BaseModel):
    response: str
    active_agent: str
    intent: str = "unknown"
    term: str = ""
    confidence: float = 0.0
    context: Optional[str] = None
    sources: Optional[List[str]] = None


class JudgeRequest(BaseModel):
    question: str
    answer: str
    evidence: str = ""
    judge_model: Optional[str] = None


class JudgeResponse(BaseModel):
    groundedness: int
    correctness: int
    completeness: int
    clarity: int
    unsupported_claims: int
    rationale: str


class AgentInfo(BaseModel):
    label: str
    description: str
    color: str
    icon: str


class ChatResponse(BaseModel):
    response: str
    conversation_id: str
    timestamp: str
    active_agent: str = "fallback"
    agent_info: Optional[AgentInfo] = None
    intent: Optional[str] = None
    plan_request: Optional[Dict] = None
    graph_data: Optional[Dict] = None
    list_data: Optional[Dict] = None
    ac_data: Optional[Dict] = None
    suggestions: Optional[List[str]] = None
    relatorio: Optional[bool] = None
    sources: Optional[List[Dict]] = None


class ConversationResponse(BaseModel):
    conversation_id: str
    messages: List[Message]


@app.on_event("startup")
async def startup_event():
    import requests
    import threading
    global rag
    print("Inicializando Multi-Agent RAG...")
    rag = MultiAgentRAG()

    try:
        ollama_url = rag.config.OLLAMA_BASE_URL or "http://ollama:11434"
        ensure_ollama_model(ollama_url, rag.config.EMBEDDING_MODEL)
        if provedor_llm() != "groq":
            ensure_ollama_model(ollama_url, rag.config.MODEL_NAME)
    except Exception as e:
        raise RuntimeError(
            f"Falha ao garantir modelos no Ollama ({rag.config.OLLAMA_BASE_URL}). "
            f"Verifique se o Ollama está acessível e faça pull do modelo. Erro: {e}"
        )

    rag.sync()
    print("Multi-Agent RAG inicializado e pronto!")
    
    def keep_warm_models():
        """
        Mantém os modelos quentes enquanto o backend estiver no ar.

        O Ollama descarrega um modelo local após `keep_alive` sem uso (1h):
        a primeira pergunta depois disso pagava a recarga do embedding e do
        roteador (mediana 3s → 9s no interactions.jsonl). Uma chamada mínima
        a cada FESPAI_KEEPWARM_S (default 240s; 0 = só o warmup inicial)
        renova o keep_alive. FESPAI_KEEPWARM_CLOUD=0 tira o LLM de nuvem.
        """
        import time
        ollama_url = rag.config.OLLAMA_BASE_URL or "http://ollama:11434"
        llm_url = (os.getenv("OLLAMA_LLM_BASE_URL") or "").strip() or ollama_url
        api_key = (os.getenv("OLLAMA_API_KEY") or "").strip()
        llm_headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        intervalo = int(os.getenv("FESPAI_KEEPWARM_S", "240") or 0)

        alvos = [("embed", ollama_url, rag.config.EMBEDDING_MODEL, {})]
        router_model = os.getenv("FESPAI_ROUTER_MODEL", "").strip()
        if router_model and provedor_llm() != "groq":
            alvos.append(("generate", ollama_url, router_model, {}))
        # No Groq não há o que aquecer (e cada ping gastaria cota do free tier).
        if os.getenv("FESPAI_KEEPWARM_CLOUD", "1") != "0" and provedor_llm() != "groq":
            alvos.append(("generate", llm_url, rag.config.MODEL_NAME, llm_headers))

        def _ping(tipo, url, modelo, headers):
            if tipo == "embed":
                body = {"model": modelo, "input": "aquecimento", "keep_alive": "1h"}
            else:
                body = {"model": modelo, "prompt": "oi", "stream": False,
                        "keep_alive": "1h", "options": {"num_predict": 1}}
            t0 = time.perf_counter()
            r = requests.post(f"{url}/api/{tipo}", json=body, headers=headers, timeout=60)
            r.raise_for_status()
            return time.perf_counter() - t0

        time.sleep(1)
        primeira = True
        while True:
            for tipo, url, modelo, headers in alvos:
                try:
                    dt = _ping(tipo, url, modelo, headers)
                    # Ping lento = o modelo tinha esfriado (recarregou agora).
                    if primeira or dt > 3:
                        print(f"Keep-warm: {modelo} pronto em {dt:.1f}s")
                except Exception as e:
                    print(f"Keep-warm: {modelo} falhou: {e}")
            primeira = False
            if intervalo <= 0:
                return
            time.sleep(intervalo)

    threading.Thread(target=keep_warm_models, daemon=True).start()

    def warmup_pyreason():
        """Pré-aquece o reasoner Datalog (PyReason) e seu JIT do numba.

        O primeiro `pr.reason()` paga ~20s compilando kernels do numba.
        Roda em background no startup para que a primeira query que
        precise de inferência transitiva não pague essa penalidade.
        Usa `_build_default_engine` para popular o cache global - todas
        as instâncias subsequentes de SymbolicValidator vão reutilizar
        o mesmo engine warmed-up.
        """
        import time
        time.sleep(2)
        try:
            if rag is None or rag.knowledge_graph is None:
                print("PyReason warmup: KG indisponível, pulando.")
                return
            print("PyReason warmup: pré-aquecendo reasoner Datalog...")
            from .neurosymbolic_validator import _build_default_engine
            engine = _build_default_engine(rag.knowledge_graph)
            if hasattr(engine, "_init_reasoner"):
                ok = engine._init_reasoner()
                print(f"PyReason warmup: reasoner pronto (ok={ok}).")
            else:
                print("PyReason warmup: usando engine Python (fallback).")
        except Exception as e:
            print(f"PyReason warmup falhou (não-fatal, fallback Python): {e}")

        # Raciocinador NSAI (crença, regras calibradas, tempo, prova,
        # inconsistências) - ~2 min de CPU, só no boot ou quando o KG muda.
        try:
            if os.getenv("FESPAI_NSAI", "1") != "0" and rag is not None and rag.knowledge_graph is not None:
                from .nsai_reasoner import construir
                r = construir(rag.knowledge_graph)
                print(f"NSAI reasoner: {json.dumps(r.resumo(), ensure_ascii=False)}")
        except Exception as e:
            print(f"NSAI reasoner falhou (não-fatal): {e}")

        # Caches lazy do KGCompletion (vetores NOME+EMENTA de todas as
        # disciplinas, usados por recommended_before/base_recomendada): sem
        # isso a 1ª pergunta de pré-requisito após cada restart pagava ~50s
        # de embeddings em lote. Roda o mesmo caminho de uma pergunta real.
        try:
            gr = getattr(rag, "graph_rag", None)
            if gr is not None:
                t0 = time.perf_counter()
                gr.query_graph("prerequisite_chain", "Compiladores")
                gr.query_graph("recommended_before", "Compiladores")
                print(f"KG warmup: caches de recomendação prontos em {time.perf_counter() - t0:.1f}s")
        except Exception as e:
            print(f"KG warmup falhou (não-fatal): {e}")

        # Pipeline completo: os classificadores semânticos (oferta, contatos,
        # roteador, eixos de AC) só se configuram na 1ª pergunta real, que
        # pagava ~10-16s após cada restart. Chama o pipeline direto (não o
        # /chat) para não gravar estes turnos no log de produção.
        try:
            t0 = time.perf_counter()
            for q in (
                "Quero chegar em Compiladores, já fiz Lógica de Programação",
                "E se eu reprovar em Matemática Discreta, o que atrasa?",
                "Tenho 40 horas de monitoria. Quanto falta de atividades complementares?",
            ):
                rag.query_with_metadata(q, history="", original_question=q, historico={})
            print(f"Pipeline warmup: caminhos de demo prontos em {time.perf_counter() - t0:.1f}s")
        except Exception as e:
            print(f"Pipeline warmup falhou (não-fatal): {e}")

    threading.Thread(target=warmup_pyreason, daemon=True).start()


@app.get("/")
async def root():
    return {
        "message": "FESP-AI API",
        "status": "running",
        "version": "0.1.0"
    }


@app.get("/telemetry")
async def telemetry():
    """Contadores do loop neurossimbólico (grounding, correções B1, reescritas)."""
    from .telemetry import snapshot
    return snapshot()


@app.get("/llm_usage")
async def llm_usage():
    """Chamadas e tokens do LLM desde o boot (por papel: geracao, aux, roteador)."""
    return {"provedor": provedor_llm(), **uso_snapshot()}


def _nsai_ou_503():
    from .nsai_reasoner import obter
    r = obter(rag.knowledge_graph if rag else None)
    if r is None:
        raise HTTPException(status_code=503, detail="Raciocinador NSAI ainda construindo")
    return r


@app.get("/nsai")
async def nsai_resumo():
    """Estado do raciocinador NSAI e as regras aprendidas com a calibração no held-out."""
    r = _nsai_ou_503()
    regras = [{k: v for k, v in g.items() if k in (
        "cabeca", "corpo", "confidence", "support", "confianca_calibrada", "precisao_holdout",
        "recall_holdout", "previsoes_holdout", "ativa", "variacao")} for g in r.regras]
    return {**r.resumo(), "regras": regras, "inferidas_amostra": r.inferidas[:20]}


@app.get("/nsai/inconsistencias")
async def nsai_inconsistencias():
    """Divergências entre fontes detectadas pelo PyReason (e códigos repetidos, pelo lint)."""
    r = _nsai_ou_503()
    return {"total": len(r.inconsistencias), "itens": r.inconsistencias}


@app.get("/nsai/explicar")
async def nsai_explicar(antes: str = Query(...), depois: str = Query(...)):
    """Prova (rule trace do PyReason) de que `antes` vem antes de `depois`."""
    r = _nsai_ou_503()
    return {"crenca": r.crenca_dependencia(antes, depois),
            "passos": r.explicar_dependencia(antes, depois)}


class ProjetarRequest(BaseModel):
    concluidas: List[str] = []
    alvo: str


@app.post("/nsai/projetar")
def nsai_projetar(req: ProjetarRequest):
    """Projeção semestre a semestre (PyReason temporal) até concluir `alvo`."""
    r = _nsai_ou_503()
    p = r.projetar(req.concluidas, req.alvo)
    if p is None:
        raise HTTPException(status_code=404, detail=f"Disciplina não encontrada: {req.alvo}")
    return p


@app.get("/misses")
async def misses(limit: int = Query(50, ge=1, le=50)):
    """
    Fila de casos "não encontrei": últimas respostas (pós-retry) que ainda
    indicaram falha - insumo de curadoria de conteúdo. Mais recentes primeiro.
    """
    from .misses_queue import read_misses
    itens = read_misses(limit=limit)
    return {"total": len(itens), "misses": itens}


@app.get("/health")
async def health():
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG nao inicializado")
    return {
        "status": "healthy",
        "rag_ready": rag.chain is not None,
        "multi_agent": rag._pipeline is not None,
        "model": getattr(rag.llm, "model", None) or rag.config.MODEL_NAME,
    }


@app.post("/chat", response_model=ChatResponse)
def chat(request: ChatRequest):
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG nao inicializado")

    import time as _time
    _t0 = _time.perf_counter()
    conversation_id = request.conversation_id or str(uuid4())
    
    cleanup_old_conversations()
    
    if conversation_id not in conversations:
        conversations[conversation_id] = []
        conversation_timestamps[conversation_id] = datetime.now()
    else:
        conversations.move_to_end(conversation_id)
        conversation_timestamps[conversation_id] = datetime.now()
    
    user_message = {
        "role": "user",
        "content": request.message,
        "timestamp": datetime.now().isoformat()
    }
    conversations[conversation_id].append(user_message)
    
    history_text = ""
    if request.include_history and len(conversations[conversation_id]) > 1:
        history = conversations[conversation_id][-request.max_history-1:-1]
        history_text = format_history_for_prompt(history)
        
        for msg in history:
            context_resolver.update_context(conversation_id, msg['content'], msg['role'])
        
        # sobre o histórico carregado, a auditoria lê a pergunta como foi feita:
        # reescrever "dele" só gastaria uma chamada de LLM
        _do_aluno = False
        try:
            from .normas import formatura as _formatura
            _h = historicos.get(conversation_id)
            _do_aluno = _formatura.eh_pergunta(
                request.message, _h, bool(_h) and _h.get("formatura_turno") == _h.get("_turno", 0))
        except Exception:
            pass
        enhanced_question, was_modified = (request.message, False) if _do_aluno else context_resolver.resolve_question(
            request.message, 
            conversation_id, 
            history
        )
        
        if not _do_aluno and not was_modified and context_resolver.is_ambiguous_question(request.message):
            if rag and rag.llm:
                enhanced_question = context_resolver.rewrite_with_llm(
                    request.message,
                    conversation_id,
                    history,
                    getattr(rag, "aux_llm", None) or rag.llm
                )
                if enhanced_question != request.message:
                    was_modified = True
        
        if was_modified:
            logger.info(f"[CONTEXT] Pergunta resolvida: '{request.message}' → '{enhanced_question}'")
    else:
        enhanced_question = request.message
    
    context_resolver.update_context(conversation_id, request.message, 'user')

    # Ponte: expõe ao pipeline as ENTIDADES de docentes já aterradas na conversa
    # (para anáfora de grupo "eles/elas") - não é texto, é a lista de docentes.
    _hist = historicos.setdefault(conversation_id, {})
    try:
        _ctx = context_resolver.get_context(conversation_id)
        _hist["_docentes_ativos"] = list(getattr(_ctx, "docentes_list", []) or [])
    except Exception:
        pass

    try:
        result = rag.query_with_metadata(
            enhanced_question,
            history=history_text,
            original_question=request.message,
            historico=_hist,
        )
        response_text = result["response"]
        active_agent = result.get("active_agent", "fallback")
        agent_metadata = result.get("agent_info") or result.get("agent_metadata", {})
        intent = result.get("intent")
        plan_request = result.get("plan_request")
        graph_data = result.get("graph_data")
        list_data = result.get("list_data")
        ac_data = result.get("ac_data")
        relatorio_flag = bool(result.get("relatorio"))
        suggestions = result.get("suggestions")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao processar pergunta: {str(e)}")
    
    assistant_message = {
        "role": "assistant",
        "content": response_text,
        "timestamp": datetime.now().isoformat()
    }
    conversations[conversation_id].append(assistant_message)
    
    context_resolver.update_context(conversation_id, response_text, 'assistant')

    # Captura por GROUNDING os docentes citados na resposta (prosa OU bullets) —
    # resolve a anáfora de grupo "eles" mesmo quando o LLM responde em prosa
    # corrida (o tracker lexical só pega listas com "- Nome").
    try:
        _kg = getattr(rag, "knowledge_graph", None)
        if _kg is not None:
            _ground = _kg.docentes_mencionados(response_text)
            if len(_ground) >= 2:
                context_resolver.get_context(conversation_id).docentes_list = _ground
    except Exception:
        pass

    logger.info(f"[AGENT] Agente ativo: {active_agent}")

    # Log de interações (post-hoc de uso): pergunta + roteamento + latência +
    # miss. Privacidade e à prova de falha dentro do módulo.
    try:
        from .interaction_log import log_turn
        from .workflow.second_chance import is_miss_response
        from .workflow.coverage import resumo_faltantes
        _cob = result.get("cobertura") or {}
        log_turn(conversation_id, request.message, active_agent, intent,
                 (_time.perf_counter() - _t0) * 1000.0,
                 is_miss_response(response_text)
                 or bool(_cob.get("ausencia_confessa")),
                 answer=response_text,
                 cobertura_faltante=resumo_faltantes(_cob))
    except Exception:
        pass

    agent_info = None
    if agent_metadata:
        agent_info = AgentInfo(
            label=agent_metadata.get("label", active_agent),
            description=agent_metadata.get("description", ""),
            color=agent_metadata.get("color", "#6b7280"),
            icon=agent_metadata.get("icon", "Bot"),
        )
    
    # Rodapé "Fontes": de onde veio a resposta (origem oficial, com link).
    # Só no texto devolvido ao aluno: o histórico guardado fica sem ele, para
    # não poluir o contexto que o LLM relê nos próximos turnos.
    fontes = []
    try:
        from .fontes import resolver_fontes, formatar_rodape
        from .workflow.second_chance import is_miss_response
        if not is_miss_response(response_text):
            fontes = resolver_fontes(result, request.message,
                                     getattr(rag, "knowledge_graph", None))
            response_text = response_text + formatar_rodape(fontes)
    except Exception as e:
        logger.warning(f"[FONTES] falha ao montar rodapé: {e}")

    return ChatResponse(
        response=response_text,
        conversation_id=conversation_id,
        timestamp=assistant_message["timestamp"],
        active_agent=active_agent,
        agent_info=agent_info,
        intent=intent if intent and intent != "unknown" else None,
        plan_request=plan_request,
        graph_data=graph_data,
        list_data=list_data,
        ac_data=ac_data,
        relatorio=relatorio_flag or None,
        suggestions=suggestions,
        sources=fontes or None,
    )


@app.post("/chat_eval", response_model=ChatEvalResponse)
def chat_eval(request: ChatEvalRequest):
    """
    Endpoint voltado para avaliação offline.
    Retorna (opcionalmente) contexto e fontes para permitir métricas de fidelidade/grounding.
    """
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG nao inicializado")

    enhanced_question = request.message
    try:
        result = rag.query_with_metadata(enhanced_question)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao processar pergunta: {str(e)}")

    return ChatEvalResponse(
        response=(result.get("response") or "").strip(),
        active_agent=result.get("active_agent", "fallback"),
        intent=result.get("intent", "unknown"),
        term=result.get("term", ""),
        confidence=float(result.get("confidence", 0.0) or 0.0),
        context=result.get("context") if request.include_context else None,
        sources=result.get("sources") if request.include_sources else None,
    )


@app.post("/llm_judge", response_model=JudgeResponse)
def llm_judge(request: JudgeRequest):
    """Executa LLM-as-a-Judge (opcionalmente com um modelo cloud alternativo)."""
    if rag is None or rag.llm is None:
        raise HTTPException(status_code=503, detail="LLM nao inicializado")

    try:
        llm = rag.llm
        if request.judge_model and request.judge_model.strip():
            ollama_url = rag.config.OLLAMA_BASE_URL or "http://ollama:11434"
            try:
                ensure_ollama_model(ollama_url, request.judge_model.strip())
            except Exception:
                pass
            llm = OllamaLLM(
                model=request.judge_model.strip(),
                base_url=ollama_url,
                temperature=0.0,
                num_predict=1024,
            )
        res = judge_answer(
            llm=llm,
            question=request.question,
            answer=request.answer,
            evidence=request.evidence,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro no judge: {str(e)}")

    d = res.to_dict()
    return JudgeResponse(**d)


class BaselineRequest(BaseModel):
    message: str
    system: str = "b2"


class BaselineResponse(BaseModel):
    response: str
    system: str
    latency_s: float


@app.post("/chat_baseline", response_model=BaselineResponse)
def chat_baseline(request: BaselineRequest):
    """
    Endpoint para avaliação dos baselines do benchmark.
    
    system="b2" → Standard RAG (só vector store, sem KG, sem validação simbólica)
    system="b3" → Graph-RAG (KG + vector store, sem validação neurossimbólica)
    """
    import time
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_core.output_parsers import StrOutputParser

    if rag is None:
        raise HTTPException(status_code=503, detail="RAG nao inicializado")
    if request.system not in ("b2", "b3"):
        raise HTTPException(status_code=400, detail="system deve ser 'b2' ou 'b3'")

    PROMPT = (
        "Você é um assistente acadêmico da UNIFESP ICT. Responda APENAS em português "
        "brasileiro usando SOMENTE as informações abaixo. Se não encontrar, diga que "
        "não tem a informação.\n\n"
        "{context}\n\nPergunta: {question}\n\nResposta:"
    )
    prompt = ChatPromptTemplate.from_template(PROMPT)
    chain = prompt | rag.llm | StrOutputParser()

    t0 = time.time()
    try:
        inner = rag._rag
        if request.system == "b2":
            docs = inner.retriever.invoke(request.message)
            context = inner._format_docs(docs)
        else:
            context_parts = []
            if inner.graph_rag:
                use_g, q_type, termo = inner.graph_rag.should_use_graph(request.message)
                if use_g and q_type and termo:
                    kg_resp = inner.graph_rag.query_graph(q_type, termo)
                    if kg_resp:
                        context_parts.append(kg_resp)
            docs = inner.retriever.invoke(request.message)
            context_parts.append(inner._format_docs(docs))
            context = "\n\n".join(context_parts)

        response = chain.invoke({"context": context, "question": request.message})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return BaselineResponse(
        response=response.strip(),
        system=request.system,
        latency_s=round(time.time() - t0, 2),
    )


@app.get("/conversations/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(conversation_id: str):
    if conversation_id not in conversations:
        raise HTTPException(status_code=404, detail="Conversa nao encontrada")
    
    messages = [
        Message(**msg) for msg in conversations[conversation_id]
    ]
    
    return ConversationResponse(
        conversation_id=conversation_id,
        messages=messages
    )


@app.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    if conversation_id not in conversations:
        raise HTTPException(status_code=404, detail="Conversa nao encontrada")
    
    del conversations[conversation_id]
    context_resolver.clear_context(conversation_id)
    return {"message": "Conversa deletada com sucesso"}


@app.post("/conversations")
async def create_conversation():
    conversation_id = str(uuid4())
    conversations[conversation_id] = []
    return {"conversation_id": conversation_id}


@app.get("/status")
async def status():
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG nao inicializado")
    
    counts = rag.list_sources()
    return {
        "rag_ready": rag.chain is not None,
        "sources": counts,
        "active_conversations": len(conversations),
        "total_messages": sum(len(msgs) for msgs in conversations.values())
    }


class ExtractRequest(BaseModel):
    text: str
    min_confidence: float = 0.6


class EnrichRequest(BaseModel):
    text: str
    min_confidence: float = 0.7


@app.post("/extract-relations")
def extract_relations(request: ExtractRequest):
    """
    Extrai relações de um texto sem adicionar ao grafo.
    Útil para preview antes de enriquecer o Knowledge Graph.
    """
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG não inicializado")
    
    if not rag.relation_extractor:
        raise HTTPException(status_code=503, detail="Extrator de relações não disponível")
    
    try:
        relations = rag.extract_relations(request.text, request.min_confidence)
        return {
            "relations": relations,
            "count": len(relations),
            "text_length": len(request.text)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro na extração: {str(e)}")


@app.post("/enrich-graph")
def enrich_graph(request: EnrichRequest):
    """
    Extrai relações de um texto e adiciona ao Knowledge Graph.
    Requer maior confiança por padrão (0.7).
    """
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG não inicializado")
    
    if not rag.graph_enricher:
        raise HTTPException(status_code=503, detail="Enriquecedor de grafo não disponível")
    
    try:
        stats = rag.enrich_graph_from_text(request.text, request.min_confidence)
        return {
            "success": True,
            "stats": stats
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro no enriquecimento: {str(e)}")


@app.get("/graph-stats")
async def graph_stats():
    """Retorna estatísticas do Knowledge Graph."""
    if rag is None or not rag.knowledge_graph:
        raise HTTPException(status_code=503, detail="Knowledge Graph não disponível")
    
    stats = rag.knowledge_graph.get_stats()
    
    if rag.graph_enricher:
        extraction_stats = rag.graph_enricher.get_extraction_stats()
        stats['extracted_relations'] = extraction_stats
    
    return stats


class RelatorioRequest(BaseModel):
    conversation_id: str
    nome: Optional[str] = None
    ra: Optional[str] = None
    curso: Optional[str] = None  # sigla; se ausente, deriva do histórico


@app.post("/relatorio")
def gerar_relatorio(req: RelatorioRequest):
    """
    Relatório de Progresso Acadêmico em PDF (não oficial), gerado do histórico
    carregado na conversa + regras do curso. Nada é armazenado além da sessão.
    """
    from fastapi.responses import Response
    from .relatorio_pdf import gerar_relatorio_graduacao
    from .historico import curso_sigla as historico_curso_sigla

    dados = historicos.get(req.conversation_id) or {}
    fluxo = dados.get("relatorio_fluxo") or {}
    nome_final = req.nome or fluxo.get("nome")
    ra_final = req.ra or fluxo.get("ra")
    curso = (req.curso or "").upper() or None
    if not curso and dados.get("curso"):
        try:
            curso = historico_curso_sigla(dados["curso"]) or None
        except Exception:
            curso = None
    curso = curso or "BCT"
    kg = rag.knowledge_graph if (rag and rag.knowledge_graph) else None
    try:
        pdf = gerar_relatorio_graduacao(kg, curso, dados, nome=nome_final, ra=ra_final)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"falha ao gerar PDF: {e}")
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition":
                 'attachment; filename="relatorio_progresso.pdf"'},
    )


@app.post("/historico")
async def carregar_historico(
    file: UploadFile = File(...),
    conversation_id: str = Form(...),
):
    """
    Recebe o Histórico Acadêmico (PDF) e o anexa à SESSÃO da conversa.
    Os dados ficam em memória por conversation_id e são descartados com ela.
    """
    from .historico import extrair_texto_pdf, parsear_historico, resumo_historico

    conteudo = await file.read()
    if not conteudo:
        raise HTTPException(status_code=400, detail="Arquivo vazio")
    try:
        if file.filename and file.filename.lower().endswith(".pdf"):
            texto = extrair_texto_pdf(conteudo)
        else:
            texto = conteudo.decode("utf-8", errors="ignore")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Não consegui ler o PDF: {e}")

    dados = parsear_historico(texto)
    if not dados:
        raise HTTPException(
            status_code=422,
            detail="Não reconheci o formato do histórico. Envie o PDF do "
                   "Histórico Acadêmico oficial da UNIFESP.",
        )

    sessao_previa = historicos.get(conversation_id) or {}
    if sessao_previa.get("cursando"):
        dados["cursando"] = sessao_previa["cursando"]
    historicos[conversation_id] = dados
    historicos.move_to_end(conversation_id)
    while len(historicos) > _MAX_HISTORICOS:
        historicos.popitem(last=False)

    resumo = resumo_historico(dados)
    if conversation_id in conversations:
        conversations[conversation_id].append({
            "role": "assistant",
            "content": resumo,
            "timestamp": datetime.now().isoformat(),
        })
    return {
        "conversation_id": conversation_id,
        "resumo": resumo,
        "disciplinas": len(dados.get("disciplinas", [])),
        "cr": dados.get("cr_geral") or dados.get("cr_calculado"),
        "suggestions": [
            "Qual meu CR?",
            "Quanto falta para me formar?",
            "Quantas interdisciplinares eu já fiz?",
        ],
        "relatorio": True,
    }


@app.get("/discipline-details")
async def discipline_details(nome: str):
    """Detalhes estruturados de uma disciplina direto do Knowledge Graph."""
    if rag is None or not rag.knowledge_graph:
        raise HTTPException(status_code=503, detail="Knowledge Graph não disponível")
    kg = rag.knowledge_graph
    node_id = kg._find_node(nome, "disciplina")
    if not node_id:
        raise HTTPException(status_code=404, detail=f"Disciplina não encontrada: {nome}")

    g = kg.graph
    data = g.nodes[node_id]
    nome_oficial = data.get("nome") or nome

    docentes, cursos, eletiva_em = set(), set(), set()
    prereqs, matrizes = {}, []
    for u, _, d in g.in_edges(node_id, data=True):
        rel = d.get("relacao")
        vizinho = g.nodes[u].get("nome") or u
        if rel == "LECIONA":
            docentes.add(vizinho)
        elif rel == "PREREQUISITO_DE":
            conf = float(d.get("confidence", 1.0))
            prereqs[vizinho] = max(conf, prereqs.get(vizinho, 0.0))
        elif rel == "OFERECE":
            cursos.add(vizinho)
        elif rel == "INCLUI":
            matrizes.append({
                "matriz": vizinho,
                "termo": d.get("termo"),
                "creditos": d.get("creditos"),
            })
        elif rel == "ELETIVA_DE":
            eletiva_em.add(vizinho)

    desbloqueia = sorted({
        g.nodes[v].get("nome") or v
        for _, v, d in g.out_edges(node_id, data=True)
        if d.get("relacao") == "PREREQUISITO_DE"
    })

    return {
        "nome": nome_oficial,
        "codigo": data.get("codigo") or None,
        "sigla": data.get("sigla") or None,
        "termo": data.get("termo") or None,
        "ementa": data.get("ementa") or None,
        "docentes": sorted(docentes),
        "prerequisitos": [
            {"nome": n, "confidence": c} for n, c in sorted(prereqs.items())
        ],
        "desbloqueia": desbloqueia,
        "cursos": sorted(cursos),
        "matrizes": matrizes,
        "eletiva_em": sorted(eletiva_em),
        "conceitos_abordados": kg.get_conceitos_abordados(nome_oficial),
        "base_recomendada": kg.get_base_recomendada(nome_oficial),
        "interdisciplinar": bool(data.get("interdisciplinar")),
        "paridade_oferta": kg.paridade_oferta(nome_oficial),
    }


@app.get("/docente-details")
async def docente_details(nome: str):
    """Detalhes estruturados de um docente direto do Knowledge Graph."""
    if rag is None or not rag.knowledge_graph:
        raise HTTPException(status_code=503, detail="Knowledge Graph não disponível")
    kg = rag.knowledge_graph
    node_id = kg._find_node(nome, "docente")
    if not node_id:
        raise HTTPException(status_code=404, detail=f"Docente não encontrado: {nome}")

    g = kg.graph
    data = g.nodes[node_id]
    nome_oficial = data.get("nome") or nome

    disciplinas, areas = set(), set()
    for _, v, d in g.out_edges(node_id, data=True):
        rel = d.get("relacao")
        vizinho = g.nodes[v].get("nome") or v
        if rel == "LECIONA":
            disciplinas.add(vizinho)
        elif rel == "ESPECIALISTA_EM":
            areas.add(vizinho)

    areas_str = data.get("areas") or ""
    if not areas and areas_str:
        areas = {a.strip() for a in areas_str.split(",") if a.strip()}

    return {
        "nome": nome_oficial,
        "email": data.get("email") or None,
        "sala": data.get("sala") or None,
        "areas": sorted(areas),
        "disciplinas": sorted(disciplinas),
    }


@app.get("/graph")
async def get_graph():
    """Retorna o Knowledge Graph completo para visualização (nodes + edges)."""
    if rag is None or not rag.knowledge_graph:
        raise HTTPException(status_code=503, detail="Knowledge Graph não disponível")
    return rag.knowledge_graph.export_for_visualization()


class ChatExplainRequest(BaseModel):
    message: str
    use_neurosymbolic: bool = True


class ChatExplainResponse(BaseModel):
    response: str
    active_agent: str
    intent: str
    term: str
    use_neurosymbolic: bool
    target_node_id: Optional[str] = None
    base_node_ids: List[str] = []
    inferred_node_ids: List[str] = []
    base_edges: List[Dict] = []
    inferred_edges: List[Dict] = []
    rules_applied: List[str] = []


def _disc_id(kg, nome: str) -> Optional[str]:
    return kg._find_node(nome, "disciplina")


def _compute_highlights(kg, intent: str, term: str) -> Dict:
    """
    Computa nós/arestas que o GraphRAG puro tocaria (base) e os extras
    que o InferenceEngine acrescentaria (inferred), por intent.
    """
    from .neurosymbolic_validator import InferenceEngine, _parse_trajectory_term

    base_nodes: List[str] = []
    inferred_nodes: List[str] = []
    base_edges: List[Dict] = []
    inferred_edges: List[Dict] = []
    rules: List[str] = []
    target_id: Optional[str] = None

    if not term:
        return {
            "target_node_id": None,
            "base_node_ids": [], "inferred_node_ids": [],
            "base_edges": [], "inferred_edges": [], "rules_applied": [],
        }

    engine = InferenceEngine(kg)

    if intent == "prerequisite_chain":
        target_id = _disc_id(kg, term)
        if target_id:
            base_nodes.append(target_id)
            direct = kg.get_prerequisite_chain(term, max_depth=0)
            direct_set = set(direct)
            for d in direct:
                nid = _disc_id(kg, d)
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": nid, "to": target_id, "label": "PREREQUISITO_DE"})

            all_anc = kg.get_all_ancestors(term)
            transitive = [a for a in all_anc if a not in direct_set]
            for d in transitive:
                nid = _disc_id(kg, d)
                if nid and nid not in base_nodes:
                    inferred_nodes.append(nid)
                    for succ_name in kg.get_dependent_disciplines(d):
                        succ_id = _disc_id(kg, succ_name)
                        if succ_id and (succ_id in base_nodes or succ_id in inferred_nodes):
                            inferred_edges.append({
                                "from": nid, "to": succ_id, "label": "PREREQUISITO_DE"
                            })
            if transitive:
                rules.append("prereq_transitivity")

            co = engine.find_co_prerequisites(term)
            for d in co:
                nid = _disc_id(kg, d)
                if nid and nid not in base_nodes and nid not in inferred_nodes:
                    inferred_nodes.append(nid)
            if co:
                rules.append("co_prerequisite")

            critical = dict(engine.critical_disciplines(min_dependents=3))
            for d in direct:
                if d in critical:
                    rules.append("critical_discipline")
                    break

    elif intent == "dependents":
        target_id = _disc_id(kg, term)
        if target_id:
            base_nodes.append(target_id)
            for d in kg.get_dependent_disciplines(term):
                nid = _disc_id(kg, d)
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": target_id, "to": nid, "label": "PREREQUISITO_DE"})

    elif intent == "trajectory_planning":
        if _disc_id(kg, term):
            completed, target = [], term
        else:
            completed, target = _parse_trajectory_term(term)
        if target:
            target_id = _disc_id(kg, target)
            if target_id:
                base_nodes.append(target_id)
                for d in kg.get_prerequisite_chain(target, max_depth=0):
                    nid = _disc_id(kg, d)
                    if nid:
                        base_nodes.append(nid)
                        base_edges.append({"from": nid, "to": target_id, "label": "PREREQUISITO_DE"})

                phases = engine.plan_minimal_path(target, completed) or []
                rules.append("minimal_path")
                for phase in phases:
                    for d in phase:
                        nid = _disc_id(kg, d)
                        if nid and nid not in base_nodes and nid not in inferred_nodes:
                            inferred_nodes.append(nid)
                            for succ_name in kg.get_dependent_disciplines(d):
                                succ_id = _disc_id(kg, succ_name)
                                if succ_id and (succ_id in base_nodes or succ_id in inferred_nodes):
                                    inferred_edges.append({
                                        "from": nid, "to": succ_id, "label": "PREREQUISITO_DE"
                                    })

                for c in completed:
                    nid = _disc_id(kg, c)
                    if nid and nid not in base_nodes:
                        base_nodes.append(nid)

    elif intent == "discipline_docentes":
        target_id = _disc_id(kg, term)
        if target_id:
            base_nodes.append(target_id)
            for d in kg.get_docentes_of_discipline(term):
                nid = kg._find_node(d, "docente")
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": nid, "to": target_id, "label": "LECIONA"})

    elif intent == "docente_disciplines":
        target_id = kg._find_node(term, "docente")
        if target_id:
            base_nodes.append(target_id)
            for d in kg.get_disciplines_of_docente(term):
                nid = _disc_id(kg, d)
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": target_id, "to": nid, "label": "LECIONA"})

    elif intent == "docente_areas":
        target_id = kg._find_node(term, "docente")
        if target_id:
            base_nodes.append(target_id)
            for a in kg.get_areas_of_docente(term):
                nid = kg._find_node(a, "area")
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": target_id, "to": nid, "label": "ESPECIALISTA_EM"})

    elif intent == "docentes_by_area":
        target_id = kg._find_node(term, "area")
        if target_id:
            base_nodes.append(target_id)
            for d in kg.get_docentes_by_area(term):
                nid = kg._find_node(d, "docente")
                if nid:
                    base_nodes.append(nid)
                    base_edges.append({"from": nid, "to": target_id, "label": "ESPECIALISTA_EM"})

    return {
        "target_node_id": target_id,
        "base_node_ids": list(dict.fromkeys(base_nodes)),
        "inferred_node_ids": list(dict.fromkeys(inferred_nodes)),
        "base_edges": base_edges,
        "inferred_edges": inferred_edges,
        "rules_applied": list(dict.fromkeys(rules)),
    }


@app.post("/chat_explain", response_model=ChatExplainResponse)
def chat_explain(request: ChatExplainRequest):
    """
    Endpoint de demonstração: roda a query e devolve, além da resposta,
    os nós do KG que o GraphRAG puro tocaria (base) e os extras que o
    reasoner neurossimbólico acrescenta (inferred). Permite visualizar
    no grafo o ganho informacional da camada simbólica.
    """
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG não inicializado")

    try:
        if request.use_neurosymbolic:
            result = rag.query_with_metadata(request.message)
            response_text = result.get("response", "")
            active_agent = result.get("active_agent", "fallback")
            intent = result.get("intent", "unknown")
            term = result.get("term", "")
        else:
            from langchain_core.prompts import ChatPromptTemplate
            from langchain_core.output_parsers import StrOutputParser
            inner = rag._rag
            intent, term = "unknown", ""
            context_parts: List[str] = []
            if inner.graph_rag:
                use_g, q_type, termo = inner.graph_rag.should_use_graph(request.message)
                if use_g and q_type:
                    intent = q_type
                    term = termo or ""
                    if termo:
                        kg_resp = inner.graph_rag.query_graph(q_type, termo)
                        if kg_resp:
                            context_parts.append(kg_resp)
            docs = inner.retriever.invoke(request.message)
            context_parts.append(inner._format_docs(docs))
            context = "\n\n".join(context_parts)
            PROMPT = (
                "Você é um assistente acadêmico da UNIFESP ICT. Responda APENAS em português "
                "brasileiro usando SOMENTE as informações abaixo. Se não encontrar, diga que "
                "não tem a informação.\n\n{context}\n\nPergunta: {question}\n\nResposta:"
            )
            chain = ChatPromptTemplate.from_template(PROMPT) | rag.llm | StrOutputParser()
            response_text = chain.invoke({"context": context, "question": request.message}).strip()
            active_agent = "baseline_b3"
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro: {str(e)}")

    hl = _compute_highlights(rag.knowledge_graph, intent, term)
    return ChatExplainResponse(
        response=response_text,
        active_agent=active_agent,
        intent=intent,
        term=term,
        use_neurosymbolic=request.use_neurosymbolic,
        **hl,
    )


@app.get("/graph-viewer")
async def graph_viewer_page():
    """Serve a página HTML que visualiza o grafo (mesma origem que /graph, evita CORS)."""
    path = Path(__file__).resolve().parent.parent / "graph_viewer.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="graph_viewer.html não encontrado")
    return FileResponse(path, media_type="text/html")


@app.get("/cursos")
async def listar_cursos():
    """Lista os cursos com matriz curricular (para o seletor do planejador)."""
    if rag is None or rag.knowledge_graph is None:
        raise HTTPException(status_code=503, detail="Knowledge Graph não inicializado")
    cursos = rag.knowledge_graph.get_all_cursos()
    vistos = set()
    saida = []
    for c in cursos:
        nome = (c.get("nome") or "").strip()
        sigla = (c.get("sigla") or "").strip()
        if not nome or not sigla or sigla in vistos:
            continue
        vistos.add(sigla)
        saida.append({
            "nome": nome,
            "sigla": sigla,
            "duracao_termos": c.get("duracao_termos", ""),
        })
    return {"cursos": sorted(saida, key=lambda x: x["nome"])}


@app.get("/plan")
async def plan_json(
    curso: str = Query("", description="Nome ou sigla do curso"),
    completed: str = Query("", description="Disciplinas cursadas, separadas por ';'"),
    max_creditos: int = Query(DEFAULT_MAX_CREDITOS, ge=1, le=60),
    conversation_id: str = Query("", description="Usa o histórico da sessão quando enviado"),
):
    """
    Grade planejada em JSON para o painel nativo do chat. Com conversation_id
    e histórico carregado na sessão, curso e cursadas vêm do histórico
    (aprovadas + UCs em curso contam como resolvidas).
    """
    if rag is None or rag.knowledge_graph is None:
        raise HTTPException(status_code=503, detail="Knowledge Graph não inicializado")

    cursadas = [c.strip() for c in completed.replace(",", ";").split(";") if c.strip()]
    usou_historico = False
    hist = historicos.get(conversation_id) if conversation_id else None
    if hist and hist.get("disciplinas"):
        from .historico import aprovadas as hist_aprovadas, curso_sigla
        if not cursadas:
            cursadas = hist_aprovadas(hist)
            cursadas += [c["nome"] for c in hist.get("cursando") or []]
            usou_historico = True
        if not curso:
            curso = curso_sigla(hist.get("curso", "")) or ""
    if not curso:
        raise HTTPException(
            status_code=422,
            detail="Informe o curso ou envie o Histórico Acadêmico na conversa.",
        )

    plan = plan_curriculum(
        rag.knowledge_graph, curso, cursadas, max_creditos=max_creditos
    )
    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"Não encontrei a matriz curricular de '{curso}'.",
        )
    plan["usou_historico"] = usou_historico
    return plan


def _sse(event: str, data: dict) -> str:
    """Formata um evento SSE."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.get("/plan/stream")
async def plan_stream(
    curso: str = Query(..., description="Nome ou sigla do curso"),
    completed: str = Query("", description="Disciplinas já cursadas, separadas por ';'"),
    max_creditos: int = Query(DEFAULT_MAX_CREDITOS, ge=1, le=60),
):
    """
    Transmite (SSE) a montagem da trajetória curricular, evento a evento, para o
    canvas desenhar ao vivo. O plano é calculado pelo módulo simbólico
    `plan_curriculum` (sem LLM, sem alucinação); o streaming apenas dá o ritmo.
    """
    if rag is None or rag.knowledge_graph is None:
        raise HTTPException(status_code=503, detail="Knowledge Graph não inicializado")

    raw = completed.replace(",", ";")
    cursadas = [c.strip() for c in raw.split(";") if c.strip()]

    plan = plan_curriculum(rag.knowledge_graph, curso, cursadas, max_creditos=max_creditos)

    async def gen():
        if plan is None:
            yield _sse("error", {
                "message": f"Não encontrei a matriz curricular de '{curso}'. "
                           "Confira o nome do curso e tente de novo."
            })
            yield _sse("done", {})
            return

        yield _sse("meta", {
            "curso": plan["curso"],
            "max_creditos": plan["max_creditos"],
            "total_semestres": plan["total_semestres"],
            "total_disciplinas": plan["total_disciplinas"],
            "total_creditos": plan["total_creditos"],
            "avisos": plan["avisos"],
        })
        await asyncio.sleep(0.3)

        incoming = {}
        for e in plan["edges"]:
            incoming.setdefault(e["to"], []).append(e["from"])

        cursadas_nodes = [n for n in plan["nodes"] if n.get("cursada")]
        if cursadas_nodes:
            yield _sse("narration", {
                "text": f"Beleza! Você já tem {len(cursadas_nodes)} disciplina(s) "
                        "no currículo. Vou partir delas. 👇"
            })
            await asyncio.sleep(0.4)
            for n in cursadas_nodes:
                yield _sse("node_added", n)
                await asyncio.sleep(0.08)

        for s in plan["semestres"]:
            nomes = ", ".join(d["nome"] for d in s["disciplinas"])
            yield _sse("narration", {
                "text": f"**Semestre {s['numero']}** ({s['creditos']} créditos): {nomes}."
            })
            await asyncio.sleep(0.5)
            for d in s["disciplinas"]:
                node = {
                    "id": d["nome"],
                    "label": d["nome"],
                    "semestre": s["numero"],
                    "creditos": d["creditos"],
                    "cursada": False,
                }
                yield _sse("node_added", node)
                await asyncio.sleep(0.22)
                for origem in incoming.get(d["nome"], []):
                    yield _sse("edge_added", {"from": origem, "to": d["nome"]})
                    await asyncio.sleep(0.08)
            yield _sse("phase_done", {"semestre": s["numero"], "creditos": s["creditos"]})
            await asyncio.sleep(0.25)

        for aviso in plan["avisos"]:
            yield _sse("narration", {"text": f"⚠️ {aviso}"})
            await asyncio.sleep(0.3)

        yield _sse("narration", {
            "text": f"Pronto! 🎉 Sua trajetória ficou em **{plan['total_semestres']} "
                    f"semestre(s)**, somando {plan['total_disciplinas']} disciplinas "
                    f"e {plan['total_creditos']} créditos."
        })
        yield _sse("done", {
            "total_semestres": plan["total_semestres"],
            "total_disciplinas": plan["total_disciplinas"],
            "total_creditos": plan["total_creditos"],
        })

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.get("/planner")
async def planner_page():
    """Serve a página HTML do planejador de trajetória (canvas ao vivo)."""
    path = Path(__file__).resolve().parent.parent / "planner.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="planner.html não encontrado")
    return FileResponse(path, media_type="text/html")


@app.get("/noticias")
async def noticias(limit: int = Query(8, ge=1, le=20), force: bool = False):
    """Retorna as últimas notícias oficiais da UNIFESP SJC (retrieval ao vivo)."""
    from .news_fetcher import fetch_news, NEWS_URL
    itens = fetch_news(limit=limit, force=force)
    return {"fonte": NEWS_URL, "total": len(itens), "noticias": itens}


@app.post("/crawl-sjc")
async def crawl_sjc_endpoint(max_pages: int = Query(400, ge=10, le=1000)):
    """
    (Re)rastreia o site do campus SJC e atualiza o corpus do agente Web SJC.
    Operação custosa: pode levar alguns minutos. Pensado para rodar sob demanda
    ou via agendamento.
    """
    from .site_crawler import crawl_sjc
    pages = crawl_sjc(max_pages=max_pages)
    return {"paginas_rastreadas": len(pages)}


@app.post("/reindex")
def reindex_endpoint():
    """
    Reindexa o corpus do RAG (sync incremental por md5: só (re)embeda arquivos
    novos/alterados). Barato e idempotente. Usado pelo ingestor de comunicados
    (gerar_email_ingest.py) após gravar novos .md, sem precisar reiniciar o backend.
    """
    if rag is None:
        raise HTTPException(status_code=503, detail="RAG ainda não inicializado")
    mudou = rag.sync()
    return {"reindexado": bool(mudou)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
