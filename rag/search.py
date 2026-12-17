"""
Semantic Search — Hybrid Retrieval (Vector Similarity + Full-Text/Title Boost).

How it works:
  1. Extract meaningful keywords (filtering English & Hinglish stopwords)
  2. Run PGVector cosine distance search for semantic matches
  3. Run PostgreSQL Full-Text + title keyword search in parallel to catch
     title-heavy notes and Hinglish queries
  4. Merge, filter noise, re-rank with semantic + keyword + recency scoring
"""

import logging
import operator
import re
from functools import reduce

from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db.models import Q
from django.utils import timezone
from pgvector.django import CosineDistance

from .embeddings import generate_query_embedding
from .models import Chunk

logger = logging.getLogger(__name__)

# Filter ultra-common English + Hinglish filler words so keyword matching
# focuses on topic/domain terms rather than grammar particles.
SEARCH_STOPWORDS = {
    # English
    'a', 'an', 'the', 'is', 'are', 'am', 'was', 'were', 'be', 'been', 'being',
    'have', 'has', 'had', 'do', 'does', 'did', 'will', 'would', 'should', 'could',
    'can', 'may', 'might', 'must', 'what', 'which', 'who', 'whom', 'when', 'where',
    'why', 'how', 'this', 'that', 'these', 'those', 'i', 'me', 'my', 'mine', 'we',
    'our', 'you', 'your', 'he', 'she', 'it', 'they', 'them', 'in', 'on', 'at', 'by',
    'for', 'with', 'about', 'against', 'between', 'into', 'through', 'during',
    'before', 'after', 'above', 'below', 'to', 'from', 'up', 'down', 'of', 'off',
    'over', 'under', 'again', 'further', 'then', 'once', 'here', 'there', 'all',
    'any', 'both', 'each', 'few', 'more', 'most', 'other', 'some', 'such', 'no',
    'nor', 'not', 'only', 'own', 'same', 'so', 'than', 'too', 'very', 'just',
    'now', 'need', 'tell', 'explain', 'give', 'show', 'list', 'find', 'please',
    # Hinglish / Romanized Hindi
    'mein', 'mai', 'main', 'mujhe', 'mujhko', 'mera', 'meri', 'mere', 'hum', 'hume',
    'hamara', 'tum', 'tumhe', 'aap', 'apna', 'apne', 'apni', 'kya', 'kyun', 'kyu',
    'kaise', 'kab', 'kahan', 'kaun', 'kis', 'kisko', 'kiska', 'kiske', 'kiski',
    'karna', 'karni', 'karne', 'karu', 'karo', 'kare', 'karke', 'krna', 'ha', 'hai',
    'hain', 'ho', 'hoga', 'hogi', 'honge', 'tha', 'thi', 'the', 'ko', 'ka', 'ki',
    'ke', 'se', 'pe', 'par', 'per', 'aur', 'ya', 'bhi', 'toh', 'hi', 'ye', 'yeh',
    'vo', 'woh', 'wo', 'iss', 'uss', 'jo', 'jab', 'tab', 'tak', 'baare', 'bare',
    'wala', 'wali', 'wale', 'bata', 'batao', 'btana', 'btado', 'de', 'dena', 'dedo',
    'lo', 'le', 'lena', 'rha', 'raha', 'rahi', 'rahe', 'hua', 'hui', 'hue', 'kuch',
    'sab', 'sabhi', 'liye', 'chahiye',
}

MIN_KEYWORD_SEMANTIC_SCORE = 0.12


def _extract_keywords(query: str) -> list[str]:
    """Extract unique meaningful keywords (>= 2 chars) from an English/Hinglish query."""
    tokens = re.findall(r'[a-z0-9]+', query.lower())
    seen = set()
    keywords = []
    for tok in tokens:
        if len(tok) >= 2 and tok not in SEARCH_STOPWORDS and tok not in seen:
            seen.add(tok)
            keywords.append(tok)
    return keywords


def _keyword_matches(keyword: str, text_lower: str, allow_substring: bool = False) -> bool:
    """
    Match keyword against lowercased text, handling simple plural 's' stems
    and avoiding accidental short-token substring false positives.
    """
    if not text_lower:
        return False

    candidates = [keyword]
    if len(keyword) > 3 and keyword.endswith('s'):
        candidates.append(keyword[:-1])

    for cand in candidates:
        if allow_substring and len(cand) >= 4 and cand in text_lower:
            return True
        if re.search(rf'\b{re.escape(cand)}\w*', text_lower):
            return True

    return False


def _fetch_keyword_candidates(user, keywords: list[str], query_embedding, limit: int) -> list:
    """Find chunks matching meaningful query keywords via PostgreSQL FTS or source_title."""
    if not keywords:
        return []

    fts_vector = (
        SearchVector('source_title', weight='A', config='english')
        + SearchVector('content', weight='B', config='english')
    )
    fts_query = reduce(operator.or_, [SearchQuery(kw, config='english') for kw in keywords])
    title_q = reduce(operator.or_, [Q(source_title__icontains=kw) for kw in keywords])

    return list(
        Chunk.objects
        .filter(user=user)
        .select_related('content_type')
        .annotate(
            search=fts_vector,
            fts_rank=SearchRank(fts_vector, fts_query),
            distance=CosineDistance('embedding', query_embedding),
        )
        .filter(Q(search=fts_query) | title_q)
        .order_by('-fts_rank', 'distance')
        [:limit]
    )


def semantic_search(query, user, top_k=None):
    """
    Hybrid search for chunks similar to the query (PGVector + FTS/Title boost).

    Returns a list of dicts with chunk metadata, distance, score, and final_score.
    """
    if top_k is None:
        top_k = settings.RAG_CONFIG['SEARCH_TOP_K']

    if not query.strip():
        return []

    # Step 1: Convert query text to vector
    logger.info(f"Semantic search: '{query}' (top_k={top_k})")
    query_embedding = generate_query_embedding(query)

    # Step 2: Candidate Retrieval (PGVector + Hybrid Keyword/Title Search)
    threshold = settings.RAG_CONFIG.get('SIMILARITY_THRESHOLD', 0.50)
    max_distance = 1.0 - threshold
    candidate_pool_size = top_k * 2

    vector_results = list(
        Chunk.objects
        .filter(user=user)
        .select_related('content_type')
        .annotate(distance=CosineDistance('embedding', query_embedding))
        .filter(distance__lte=max_distance)
        .order_by('distance')
        [:candidate_pool_size]
    )

    keywords = _extract_keywords(query)
    keyword_results = _fetch_keyword_candidates(user, keywords, query_embedding, candidate_pool_size)

    # Deduplicate merged candidates by chunk ID while preserving FTS rank metadata
    candidates_by_id = {chunk.id: chunk for chunk in vector_results}
    for chunk in keyword_results:
        if chunk.id not in candidates_by_id:
            candidates_by_id[chunk.id] = chunk
        else:
            candidates_by_id[chunk.id].fts_rank = getattr(chunk, 'fts_rank', 0.0)

    # Step 3: Filter noise and Re-rank (Semantic + Keyword/Title + Recency)
    now = timezone.now()
    formatted = []

    for chunk in candidates_by_id.values():
        distance = float(chunk.distance)
        similarity_score = max(0.0, 1.0 - distance)

        title_lower = (chunk.source_title or '').lower()
        content_lower = (chunk.content or '').lower()

        if keywords:
            title_hits = sum(
                1 for kw in keywords if _keyword_matches(kw, title_lower, allow_substring=True)
            )
            any_hits = sum(
                1 for kw in keywords
                if _keyword_matches(kw, title_lower, allow_substring=True)
                or _keyword_matches(kw, content_lower, allow_substring=False)
            )
            title_coverage = title_hits / len(keywords)
            overall_coverage = any_hits / len(keywords)
        else:
            title_hits = 0
            any_hits = 0
            title_coverage = 0.0
            overall_coverage = 0.0

        passes_semantic = similarity_score >= threshold
        passes_keyword = (
            any_hits > 0
            and similarity_score >= MIN_KEYWORD_SEMANTIC_SCORE
            and (title_hits >= 2 or title_coverage >= 0.5 or overall_coverage >= 0.5)
        )

        if not (passes_semantic or passes_keyword):
            continue

        age_days = (now - chunk.created_at).days
        recency_score = max(0.0, 1.0 - (age_days / 365.0))
        keyword_boost = min(0.25, (title_coverage * 0.18) + (overall_coverage * 0.07))

        final_score = min(1.0, (similarity_score * 0.80) + (recency_score * 0.10) + keyword_boost)

        formatted.append({
            'chunk_id': chunk.id,
            'content': chunk.content,
            'source_title': chunk.source_title,
            'source_type': chunk.content_type.model,  # 'note' or 'document'
            'source_id': chunk.object_id,
            'chunk_index': chunk.chunk_index,
            'metadata': chunk.metadata,
            'created_at': chunk.created_at.strftime('%d %b %Y'),
            'distance': round(distance, 4),
            'score': round(similarity_score, 4),
            'final_score': round(final_score, 4),
        })

    # Sort by final_score descending and take top_k
    formatted.sort(key=lambda x: x['final_score'], reverse=True)
    formatted = formatted[:top_k]

    logger.info(f"Found {len(formatted)} results after hybrid re-ranking")
    return formatted


def get_context_for_chat(query, user, top_k=5):
    """
    Get relevant chunks formatted as context for the LLM.
    Used by the Chat API (Step 8).

    Returns:
        tuple: (context_text, sources)
            - context_text: formatted string to inject into LLM prompt
            - sources: list of source citations
    """
    results = semantic_search(query, user, top_k=top_k)

    if not results:
        return "", []

    # Build context string for LLM
    context_parts = []
    sources = []

    for i, result in enumerate(results, 1):
        source_label = f"[Source {i}: {result['source_title']} (Added: {result['created_at']})"
        if result['metadata'].get('page_num'):
            source_label += f", Page {result['metadata']['page_num']}"
        source_label += "]"

        context_parts.append(f"{source_label}\n{result['content']}")

        sources.append({
            'chunk_id': result['chunk_id'],
            'source_title': result['source_title'],
            'source_type': result['source_type'],
            'source_id': result['source_id'],
            'snippet': result['content'][:200],  # first 200 chars as preview
            'page_num': result['metadata'].get('page_num'),
            'score': result['score'],
        })

    context_text = "\n\n---\n\n".join(context_parts)
    return context_text, sources
