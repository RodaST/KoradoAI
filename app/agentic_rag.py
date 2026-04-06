"""
Agentic RAG Implementation with LangGraph
Level 2: Memory + Planning + Tool Selection
"""

import os
import json
from typing import List, Dict, Annotated, Literal, TypedDict
from datetime import datetime
import logging

from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from langchain_core.tools import tool

from .database import get_db_cursor
from . import rag as traditional_rag
from . import knowledge_graph as kg
import redis

logger = logging.getLogger(__name__)

# Redis for session memory
redis_client = redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"))

# ============================================================================
# STATE DEFINITION
# ============================================================================

class AgentState(TypedDict):
    """State that flows through the agent graph."""
    
    # User input
    question: str
    session_id: str
    
    # Conversation history
    messages: List[Dict]
    
    # Agent thinking
    thoughts: List[str]
    
    # Retrieval results
    vector_results: List[Dict]
    kg_results: List[Dict]
    keyword_results: List[Dict]
    
    # Context tracking
    entities_mentioned: List[str]
    topics_discussed: List[str]
    
    # Final output
    answer: str
    sources: List[Dict]
    confidence: str
    
    # Control flow
    next_action: str
    needs_more_info: bool
    max_iterations: int
    current_iteration: int


# ============================================================================
# MEMORY MANAGEMENT
# ============================================================================

class ConversationMemory:
    """Manages session-based conversation memory."""
    
    def __init__(self, redis_client, ttl=3600):
        self.redis = redis_client
        self.ttl = ttl  # 1 hour session timeout
    
    def save_turn(self, session_id: str, question: str, answer: str, 
                  entities: List[str], topics: List[str]):
        """Save a conversation turn."""
        key = f"session:{session_id}"
        
        turn_data = {
            "question": question,
            "answer": answer,
            "entities": entities,
            "topics": topics,
            "timestamp": datetime.now().isoformat()
        }
        
        # Append to list
        self.redis.rpush(key, json.dumps(turn_data))
        self.redis.expire(key, self.ttl)
        
        # Keep only last 10 turns
        self.redis.ltrim(key, -10, -1)
    
    def get_history(self, session_id: str) -> List[Dict]:
        """Get conversation history."""
        key = f"session:{session_id}"
        history = self.redis.lrange(key, 0, -1)
        return [json.loads(h) for h in history]
    
    def get_context_summary(self, session_id: str) -> str:
        """Get a summary of conversation context."""
        history = self.get_history(session_id)
        
        if not history:
            return "New conversation (no previous context)."
        
        # Extract entities and topics
        all_entities = set()
        all_topics = set()
        recent_questions = []
        
        for turn in history[-3:]:  # Last 3 turns
            all_entities.update(turn.get("entities", []))
            all_topics.update(turn.get("topics", []))
            recent_questions.append(turn["question"])
        
        summary_parts = []
        
        if recent_questions:
            summary_parts.append(f"Nedavna pitanja: {', '.join(recent_questions)}")
        
        if all_entities:
            summary_parts.append(f"Entiteti spomenuti: {', '.join(list(all_entities)[:5])}")
        
        if all_topics:
            summary_parts.append(f"Teme diskutirane: {', '.join(list(all_topics)[:3])}")
        
        return " | ".join(summary_parts) if summary_parts else "New conversation."


memory = ConversationMemory(redis_client)


# ============================================================================
# TOOLS (What the agent can use)
# ============================================================================

@tool
def vector_search_tool(query: str, top_k: int = 5) -> str:
    """
    Search podcast transcripts using semantic similarity (vector embeddings).
    Best for: "Što je X?", "Objasni Y", conceptual questions.
    
    Args:
        query: The search query
        top_k: Number of results to return (default 5)
    
    Returns:
        JSON string with search results
    """
    logger.info(f"Tool: vector_search({query}, top_k={top_k})")
    
    try:
        results = traditional_rag._vector_search(query, top_k=top_k)
        
        if not results:
            return json.dumps({"results": [], "count": 0, "message": "No results found"})
        
        formatted = {
            "results": [
                {
                    "question": r["question"],
                    "answer": r["answer"],
                    "title": r.get("title", "Unknown"),
                    "score": float(r.get("similarity", 0))
                }
                for r in results
            ],
            "count": len(results)
        }
        
        return json.dumps(formatted)
    
    except Exception as e:
        logger.error(f"Vector search error: {e}")
        return json.dumps({"error": str(e)})


@tool
def knowledge_graph_search_tool(entity_name: str) -> str:
    """
    Search the Knowledge Graph for entity information and relationships.
    Best for: "Tko je X povezan s Y?", "Koje su relacije između X i Y?"
    
    Args:
        entity_name: Name of entity to search for
    
    Returns:
        JSON string with entity info and relationships
    """
    logger.info(f"Tool: knowledge_graph_search({entity_name})")
    
    try:
        # Search for entity
        entities = kg.search_entities(entity_name, limit=1)
        
        if not entities:
            return json.dumps({"found": False, "message": f"Entity '{entity_name}' not found in KG"})
        
        entity = entities[0]
        
        # Get relationships
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT 
                    e2.name as related_entity,
                    rt.name as relationship_type,
                    er.weight
                FROM entity_relationships er
                JOIN entities e2 ON e2.id = er.target_entity_id
                JOIN relationship_types rt ON rt.id = er.relationship_type_id
                WHERE er.source_entity_id = %s
                ORDER BY er.weight DESC
                LIMIT 5
            """, (entity['id'],))
            relationships = cur.fetchall()
        
        result = {
            "found": True,
            "entity": {
                "name": entity['name'],
                "type": entity.get('entity_type', 'unknown'),
                "description": entity.get('description', '')
            },
            "relationships": [
                {
                    "related_to": r['related_entity'],
                    "type": r['relationship_type'],
                    "strength": float(r['weight'])
                }
                for r in relationships
            ]
        }
        
        return json.dumps(result)
    
    except Exception as e:
        logger.error(f"KG search error: {e}")
        return json.dumps({"error": str(e)})


@tool
def keyword_search_tool(keywords: str, exact_phrase: bool = False) -> str:
    """
    Search for exact keywords or phrases in transcripts.
    Best for: Finding specific quotes, technical terms, names mentioned.
    
    Args:
        keywords: Keywords to search for
        exact_phrase: If True, search for exact phrase; if False, search for any keyword
    
    Returns:
        JSON string with matching segments
    """
    logger.info(f"Tool: keyword_search({keywords}, exact={exact_phrase})")
    
    try:
        with get_db_cursor() as cur:
            if exact_phrase:
                # Exact phrase match
                cur.execute("""
                    SELECT 
                        s.text,
                        e.title,
                        s.start_time,
                        s.end_time,
                        ts_rank(s.text_tsvector, phraseto_tsquery('croatian', %s)) as rank
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.text_tsvector @@ phraseto_tsquery('croatian', %s)
                    ORDER BY rank DESC
                    LIMIT 5
                """, (keywords, keywords))
            else:
                # Any keyword match
                cur.execute("""
                    SELECT 
                        s.text,
                        e.title,
                        s.start_time,
                        s.end_time,
                        ts_rank(s.text_tsvector, plainto_tsquery('croatian', %s)) as rank
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.text_tsvector @@ plainto_tsquery('croatian', %s)
                    ORDER BY rank DESC
                    LIMIT 5
                """, (keywords, keywords))
            
            results = cur.fetchall()
        
        if not results:
            return json.dumps({"results": [], "count": 0, "message": "No matches found"})
        
        formatted = {
            "results": [
                {
                    "text": r['text'],
                    "episode": r['title'],
                    "start_time": float(r['start_time']),
                    "end_time": float(r['end_time']),
                    "relevance": float(r['rank'])
                }
                for r in results
            ],
            "count": len(results)
        }
        
        return json.dumps(formatted)
    
    except Exception as e:
        logger.error(f"Keyword search error: {e}")
        return json.dumps({"error": str(e)})


@tool
def episode_metadata_search_tool(search_type: Literal["guest", "date", "topic"], 
                                 search_value: str) -> str:
    """
    Search episodes by metadata (guest name, date, topic).
    Best for: "Epizode s gostom X", "Epizode iz mjeseca Y", "Epizode o temi Z"
    
    Args:
        search_type: Type of search - "guest", "date", or "topic"
        search_value: Value to search for
    
    Returns:
        JSON string with matching episodes
    """
    logger.info(f"Tool: episode_metadata_search(type={search_type}, value={search_value})")
    
    try:
        with get_db_cursor() as cur:
            if search_type == "guest":
                cur.execute("""
                    SELECT 
                        e.id,
                        e.title,
                        e.description,
                        p.guest_name,
                        e.duration_seconds,
                        e.created_at
                    FROM episodes e
                    JOIN podcasts p ON p.id = e.podcast_id
                    WHERE p.guest_name ILIKE %s
                    ORDER BY e.created_at DESC
                    LIMIT 10
                """, (f"%{search_value}%",))
            
            elif search_type == "date":
                cur.execute("""
                    SELECT 
                        e.id,
                        e.title,
                        e.description,
                        p.guest_name,
                        e.duration_seconds,
                        e.created_at
                    FROM episodes e
                    JOIN podcasts p ON p.id = e.podcast_id
                    WHERE e.created_at::date = %s::date
                    OR e.title ILIKE %s
                    ORDER BY e.created_at DESC
                    LIMIT 10
                """, (search_value, f"%{search_value}%"))
            
            else:  # topic
                cur.execute("""
                    SELECT DISTINCT
                        e.id,
                        e.title,
                        e.description,
                        p.guest_name,
                        e.duration_seconds,
                        e.created_at,
                        et.mention_count
                    FROM episodes e
                    JOIN podcasts p ON p.id = e.podcast_id
                    JOIN episode_topics et ON et.episode_id = e.id
                    JOIN topics t ON t.id = et.topic_id
                    WHERE t.name ILIKE %s
                    ORDER BY et.mention_count DESC, e.created_at DESC
                    LIMIT 10
                """, (f"%{search_value}%",))
            
            results = cur.fetchall()
        
        if not results:
            return json.dumps({"results": [], "count": 0, "message": f"No episodes found for {search_type}='{search_value}'"})
        
        formatted = {
            "results": [
                {
                    "id": r['id'],
                    "title": r['title'],
                    "description": r.get('description', ''),
                    "guest": r.get('guest_name', 'Unknown'),
                    "duration_minutes": int(r['duration_seconds'] / 60) if r.get('duration_seconds') else 0,
                    "date": r['created_at'].isoformat() if r.get('created_at') else None
                }
                for r in results
            ],
            "count": len(results)
        }
        
        return json.dumps(formatted)
    
    except Exception as e:
        logger.error(f"Metadata search error: {e}")
        return json.dumps({"error": str(e)})


# List of all tools
TOOLS = [
    vector_search_tool,
    knowledge_graph_search_tool,
    keyword_search_tool,
    episode_metadata_search_tool
]


# ============================================================================
# AGENT NODES (Graph steps)
# ============================================================================

def analyze_question_node(state: AgentState) -> AgentState:
    """Analyze the question and load conversation context."""
    logger.info(f"Node: analyze_question - {state['question']}")
    
    # Load conversation history
    context_summary = memory.get_context_summary(state['session_id'])
    
    state['thoughts'].append(f"Context: {context_summary}")
    
    # Add context to messages
    system_msg = f"""Ti si AI agent specijaliziran za pretraživanje hrvatskih podcast epizoda.

Tvoj zadatak:
1. Analiziraj korisničko pitanje
2. Odaberi najbolju strategiju pretraživanja
3. Koristi dostupne alate (tools) za prikupljanje informacija
4. Sintetiziraj sveobuhvatan odgovor

Kontekst konverzacije: {context_summary}

Dostupni alati:
- vector_search_tool: Semantička pretraga (najbolje za "Što je X?", "Objasni Y")
- knowledge_graph_search_tool: Pretraga entiteta i relacija (najbolje za "Tko je povezan s X?")
- keyword_search_tool: Točna pretraga fraza (najbolje za specifične citate)
- episode_metadata_search_tool: Pretraga po gostima, datumima, temama

Razmišljaj korak po korak (ReAct pattern):
Thought: Analiziraj pitanje
Action: Odaberi alat
Observation: Procijeni rezultate
... (ponovi ako treba)
Final Answer: Sintetiziraj odgovor"""
    
    state['messages'] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": state['question']}
    ]
    
    state['next_action'] = "plan"
    state['current_iteration'] += 1
    
    return state


def plan_actions_node(state: AgentState) -> AgentState:
    """Let the agent plan which tools to use."""
    logger.info("Node: plan_actions")
    
    # Simplified rule-based planning (v1 implementation)
    # TODO: In v2, integrate proper LLM-based planning with Ollama
    
    # Decision logic:
    # If no results yet → execute tools
    # If we have enough results (5+) → synthesize
    # If max iterations reached → synthesize
    
    total_results = len(state.vector_results) + len(state.kg_results) + len(state.keyword_results)
    
    if total_results >= 5 or state.current_iteration >= state.max_iterations:
        state.next_action = "synthesize"
        state.needs_more_info = False
        state.thoughts.append(f"Plan: Have {total_results} results, proceeding to synthesis")
    else:
        state.next_action = "execute_tools"
        state.needs_more_info = True
        state.thoughts.append(f"Plan: Have {total_results} results, gathering more information")
    
    return state


def execute_tools_node(state: AgentState) -> AgentState:
    """Execute the selected tools."""
    logger.info("Node: execute_tools")
    
    # For now, execute all relevant tools in parallel
    # (In production, this would be more selective based on planning)
    
    # Vector search
    if len(state.vector_results) == 0:
        try:
            vector_results_json = vector_search_tool.invoke({"query": state.question, "top_k": 5})
            vector_data = json.loads(vector_results_json)
            state.vector_results = vector_data.get("results", [])
            state.thoughts.append(f"Vector search: {len(state.vector_results)} results")
        except Exception as e:
            logger.error(f"Vector search failed: {e}")
    
    # Extract entities from question for KG search
    # (Simplified - in production use proper NER)
    words = state.question.split()
    capitalized_words = [w for w in words if w and w[0].isupper()]
    
    for entity in capitalized_words[:2]:  # Check first 2 capitalized words
        if len(state.kg_results) < 3:
            try:
                kg_results_json = knowledge_graph_search_tool.invoke({"entity_name": entity})
                kg_data = json.loads(kg_results_json)
                if kg_data.get("found"):
                    state.kg_results.append(kg_data)
                    state.entities_mentioned.append(entity)
                    state.thoughts.append(f"KG search for '{entity}': Found")
            except Exception as e:
                logger.error(f"KG search failed for {entity}: {e}")
    
    state.next_action = "plan"  # Go back to planning
    state.current_iteration += 1
    
    return state


def synthesize_answer_node(state: AgentState) -> AgentState:
    """Synthesize final answer from all gathered information."""
    logger.info("Node: synthesize_answer")
    
    # Use direct HTTP request to Ollama (same approach as traditional RAG)
    import requests
    
    # Build context from all results
    context_parts = []
    sources = []
    
    # Add vector search results
    for i, result in enumerate(state.vector_results[:5], 1):
        context_parts.append(f"[IZVOR {i}] {result['title']}\nPitanje: {result['question']}\nOdgovor: {result['answer']}")
        sources.append({
            "rank": i,
            "title": result['title'],
            "score": result.get('score', 0),
            "type": "vector_search"
        })
    
    # Add KG results
    for kg_result in state.kg_results[:2]:
        if kg_result.get("found"):
            entity = kg_result['entity']
            context_parts.append(f"[ENTITET] {entity['name']} ({entity['type']}): {entity.get('description', '')}")
            if kg_result.get('relationships'):
                rels = ", ".join([f"{r['related_to']} ({r['type']})" for r in kg_result['relationships'][:3]])
                context_parts.append(f"Povezan s: {rels}")
    
    context = "\n\n".join(context_parts) if context_parts else "(nema dovoljno izvora)"
    
    # Generate answer using Ollama HTTP API
    synthesis_prompt = f"""Na temelju prikupljenih informacija, odgovori na pitanje na hrvatskom jeziku.

Pitanje: {state.question}

Dostupni izvori:
{context}

Zahtjevi:
1. Odgovori jasno i sažeto
2. Koristi informacije iz izvora
3. Ako izvori nisu dovoljni, reci to iskreno
4. Citiraj izvore kao [IZVOR X]
5. Piši u stilu Korada: smireno, stručno, jasno

Odgovor:"""
    
    try:
        ollama_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
        model = os.getenv("OLLAMA_MODEL", "llama3.1:8b")
        timeout = int(os.getenv("OLLAMA_TIMEOUT_LARGE", "300"))
        
        response = requests.post(
            f"{ollama_url}/api/generate",
            json={
                "model": model,
                "prompt": synthesis_prompt,
                "stream": False,
                "options": {
                    "temperature": 0.2,
                    "num_predict": 512
                }
            },
            timeout=timeout
        )
        
        if response.status_code == 200:
            answer_text = response.json().get("response", "")
        else:
            logger.error(f"Ollama API error: {response.status_code}")
            answer_text = "Nisam mogao generirati odgovor zbog tehničkih poteškoća."
    
    except Exception as e:
        logger.error(f"Synthesis error: {e}")
        answer_text = f"Došlo je do greške pri generiranju odgovora: {str(e)}"
    
    # Determine confidence based on results
    total_results = len(state.vector_results) + len(state.kg_results)
    if total_results >= 5:
        confidence = "visoko utemeljeno"
    elif total_results >= 3:
        confidence = "utemeljeno"
    else:
        confidence = "slabo utemeljeno"
    
    state.answer = answer_text
    state.sources = sources
    state.confidence = confidence
    state.next_action = "end"
    
    # Save to memory
    memory.save_turn(
        state.session_id,
        state.question,
        answer_text,
        state.entities_mentioned,
        state.topics_discussed
    )
    
    return state


def should_continue(state: AgentState) -> str:
    """Decide whether to continue or end."""
    if state.next_action == "end" or state.current_iteration >= state.max_iterations:
        return "end"
    elif state.next_action == "synthesize":
        return "synthesize"
    elif state.next_action == "execute_tools":
        return "execute_tools"
    else:
        return "plan"


# ============================================================================
# BUILD AGENT GRAPH
# ============================================================================

def create_agent_graph():
    """Create the LangGraph agent workflow."""
    
    workflow = StateGraph(AgentState)
    
    # Add nodes
    workflow.add_node("analyze", analyze_question_node)
    workflow.add_node("plan", plan_actions_node)
    workflow.add_node("execute_tools", execute_tools_node)
    workflow.add_node("synthesize", synthesize_answer_node)
    
    # Set entry point
    workflow.set_entry_point("analyze")
    
    # Add edges
    workflow.add_edge("analyze", "plan")
    workflow.add_conditional_edges(
        "plan",
        should_continue,
        {
            "execute_tools": "execute_tools",
            "synthesize": "synthesize",
            "plan": "plan",
            "end": END
        }
    )
    workflow.add_edge("execute_tools", "plan")
    workflow.add_edge("synthesize", END)
    
    # Compile
    app = workflow.compile()
    
    return app


# Global agent instance
agent_graph = create_agent_graph()


# ============================================================================
# PUBLIC API
# ============================================================================

def ask_agentic(question: str, session_id: str = "default") -> Dict:
    """
    Ask a question using Agentic RAG (Level 2).
    
    Args:
        question: User's question
        session_id: Session identifier for memory
    
    Returns:
        Dict with answer, sources, confidence, and agent thoughts
    """
    logger.info(f"Agentic RAG query: {question} (session={session_id})")
    
    try:
        # Create initial state
        initial_state = AgentState(
            question=question,
            session_id=session_id
        )
        
        # Run agent
        final_state = agent_graph.invoke(initial_state)
        
        return {
            "answer": final_state.answer,
            "sources": final_state.sources,
            "confidence": final_state.confidence,
            "thoughts": final_state.thoughts,  # For debugging/transparency
            "entities_found": final_state.entities_mentioned,
            "topics_found": final_state.topics_discussed
        }
    
    except Exception as e:
        logger.error(f"Agentic RAG error: {e}", exc_info=True)
        return {
            "answer": f"Došlo je do greške u obradi: {str(e)}",
            "sources": [],
            "confidence": "error",
            "thoughts": [f"Error: {str(e)}"]
        }
