"""
Simplified Agentic RAG Implementation (Level 2)
Focuses on: Memory + Multi-tool + Better Context
"""

import os
import json
from typing import List, Dict
from datetime import datetime
import logging
import requests

from .database import get_db_cursor
from . import rag as traditional_rag
from . import knowledge_graph as kg
import redis

logger = logging.getLogger(__name__)

# Redis for session memory
redis_client = redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"))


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
            return "Nova konverzacija"
        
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
            summary_parts.append(f"Entiteti: {', '.join(list(all_entities)[:5])}")
        
        if all_topics:
            summary_parts.append(f"Teme: {', '.join(list(all_topics)[:3])}")
        
        return " | ".join(summary_parts) if summary_parts else "Nova konverzacija"


memory = ConversationMemory(redis_client)


# ============================================================================
# MULTI-TOOL SEARCH
# ============================================================================

def gather_context(question: str, session_id: str) -> Dict:
    """Gather context from multiple sources."""
    
    results = {
        "vector_results": [],
        "kg_results": [],
        "keyword_results": [],
        "entities_found": [],
        "thoughts": []
    }
    
    # 1. Vector search (semantic) - query database directly for QA pairs
    try:
        # Embed the question
        from . import rag as rag_module
        q_vec = rag_module._embed_texts([question], prefix="query")[0]
        qv_list = q_vec.tolist()
        
        # Query database for similar QA pairs
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT 
                    qa.id,
                    qa.question,
                    qa.answer,
                    e.title,
                    e.audio_path,
                    1 - (qa.embedding <=> %s::vector) as similarity
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE qa.embedding IS NOT NULL
                ORDER BY qa.embedding <=> %s::vector
                LIMIT 5
            """, (qv_list, qv_list))
            qa_results = cur.fetchall()
        
        for qa in qa_results:
            results["vector_results"].append({
                "question": qa['question'],
                "answer": qa['answer'],
                "title": qa['title'],
                "similarity": float(qa['similarity'])
            })
        
        results["thoughts"].append(f"Vector search: {len(results['vector_results'])} results")
    except Exception as e:
        logger.error(f"Vector search failed: {e}", exc_info=True)
        results["thoughts"].append(f"Vector search: failed ({str(e)})")
    
    # 2. Knowledge Graph search (entities)
    try:
        # Extract potential entities from question (capitalized words)
        words = question.split()
        capitalized = [w for w in words if w and w[0].isupper() and len(w) > 2]
        
        for entity_name in capitalized[:2]:  # Check first 2 capitalized words
            entities = kg.search_entities(entity_name, limit=1)
            if entities:
                entity = entities[0]
                results["entities_found"].append(entity['name'])
                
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
                        LIMIT 3
                    """, (entity['id'],))
                    relationships = cur.fetchall()
                
                results["kg_results"].append({
                    "entity": entity,
                    "relationships": relationships
                })
        
        results["thoughts"].append(f"KG search: {len(results['entities_found'])} entities")
    
    except Exception as e:
        logger.error(f"KG search failed: {e}")
        results["thoughts"].append(f"KG search: failed ({str(e)})")
    
    # 3. Keyword search (if question contains quotes or specific technical terms)
    # For now, skip to keep it simple
    
    return results


# ============================================================================
# ANSWER SYNTHESIS
# ============================================================================

def synthesize_answer(question: str, context: Dict, conversation_context: str) -> str:
    """Synthesize answer from gathered context using Ollama."""
    
    # Build prompt with all context
    context_parts = []
    
    # Add vector results
    for i, result in enumerate(context["vector_results"][:5], 1):
        context_parts.append(
            f"[IZVOR {i}] {result.get('title', 'Unknown')}\n"
            f"Pitanje: {result['question']}\n"
            f"Odgovor: {result['answer']}"
        )
    
    # Add KG results
    for kg_result in context["kg_results"][:2]:
        entity = kg_result['entity']
        context_parts.append(
            f"[ENTITET] {entity['name']} ({entity.get('entity_type', 'unknown')})"
        )
        if kg_result['relationships']:
            rels = ", ".join([
                f"{r['related_entity']} ({r['relationship_type']})" 
                for r in kg_result['relationships']
            ])
            context_parts.append(f"Povezan s: {rels}")
    
    sources_text = "\n\n".join(context_parts) if context_parts else "(nema dovoljno izvora)"
    
    # Build synthesis prompt
    prompt = f"""Na temelju prikupljenih informacija, odgovori na pitanje na hrvatskom jeziku.

Kontekst konverzacije: {conversation_context}

Pitanje: {question}

Dostupni izvori:
{sources_text}

Zahtjevi:
1. Odgovori jasno i sažeto (2-4 rečenice)
2. Koristi informacije iz izvora
3. Ako izvori nisu dovoljni, reci to iskreno
4. Citiraj izvore kao [IZVOR X]
5. Piši u stilu Korada: smireno, stručno, jasno

Odgovor:"""
    
    try:
        ollama_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
        model = os.getenv("OLLAMA_MODEL", "llama3.1:8b")
        timeout = int(os.getenv("OLLAMA_TIMEOUT_LARGE", "300"))
        
        logger.info(f"Calling Ollama at {ollama_url}/api/generate with model {model}")
        
        response = requests.post(
            f"{ollama_url}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": 0.2,
                    "num_predict": 512
                }
            },
            timeout=timeout
        )
        
        logger.info(f"Ollama response status: {response.status_code}")
        
        if response.status_code == 200:
            answer = response.json().get("response", "").strip()
            logger.info(f"Generated answer: {answer[:100]}...")
            return answer
        else:
            logger.error(f"Ollama error: {response.status_code}, body: {response.text[:200]}")
            return "Nisam mogao generirati odgovor zbog tehničkih poteškoća."
    
    except Exception as e:
        logger.error(f"Synthesis error: {e}", exc_info=True)
        return f"Došlo je do greške: {str(e)}"


# ============================================================================
# PUBLIC API
# ============================================================================

def ask_agentic(question: str, session_id: str = "default") -> Dict:
    """
    Ask a question using Agentic RAG (Level 2).
    
    Features:
    - Conversation memory
    - Multi-tool search (vector + KG)
    - Context-aware synthesis
    
    Args:
        question: User's question
        session_id: Session identifier for memory
    
    Returns:
        Dict with answer, sources, confidence, and reasoning steps
    """
    logger.info(f"Agentic RAG query: {question} (session={session_id})")
    
    try:
        # 1. Get conversation context
        conversation_context = memory.get_context_summary(session_id)
        
        # 2. Gather context from multiple tools
        context = gather_context(question, session_id)
        
        # 3. For now, use traditional RAG for answer generation (it's faster)
        # TODO: Once we have faster LLM or GPU, use custom synthesis
        trad_answer = traditional_rag.ask(question, korado_only=True)
        answer = trad_answer.get("answer", "")
        
        # 4. Build enhanced sources list with QA context
        sources = []
        for i, result in enumerate(context["vector_results"][:5], 1):
            sources.append({
                "rank": i,
                "title": result.get("title", "Unknown"),
                "question": result.get("question", ""),
                "answer": result.get("answer", ""),
                "score": float(result.get("similarity", 0)),
                "type": "vector_search"
            })
        
        # 5. Determine confidence
        total_results = len(context["vector_results"]) + len(context["kg_results"])
        if total_results >= 5:
            confidence = "visoko utemeljeno"
        elif total_results >= 3:
            confidence = "utemeljeno"
        else:
            confidence = "slabo utemeljeno"
        
        # 6. Save to memory
        memory.save_turn(
            session_id,
            question,
            answer,
            context["entities_found"],
            []  # topics - TODO: extract from question
        )
        
        # 7. Build response with agentic features
        return {
            "answer": answer,
            "sources": sources,
            "confidence": confidence,
            "thoughts": context["thoughts"] + [
                f"Used traditional RAG for answer generation",
                f"Conversation context: {conversation_context}"
            ],
            "entities_found": context["entities_found"],
            "conversation_context": conversation_context,
            "agentic_features": {
                "memory": "active",
                "multi_tool_search": True,
                "kg_integration": len(context["kg_results"]) > 0
            }
        }
    
    except Exception as e:
        logger.error(f"Agentic RAG error: {e}", exc_info=True)
        return {
            "answer": f"Došlo je do greške u obradi: {str(e)}",
            "sources": [],
            "confidence": "error",
            "thoughts": [f"Error: {str(e)}"]
        }
