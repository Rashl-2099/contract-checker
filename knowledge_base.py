"""
قاعدة المعرفة القابلة للاسترجاع (RAG): تحويل القواعد النظامية إلى مستندات LangChain،
وفهرستها في FAISS عبر OpenAI Embeddings، ثم استرجاع أقرب القواعد لكل بند في العقد.
عند غياب المفتاح يُستخدم مسترجع كلمات محلي (BM25) على المستندات نفسها، فتبقى المنصة تعمل دون اتصال.
"""
import os
import re
from functools import lru_cache
from typing import Dict, List, Tuple

from langchain_core.documents import Document

from labor_law_data import CONTRACT_TYPES, type_info
from rules_engine import norm
from security import logger

TOP_N = 6            # عدد القواعد المسترجعة التي تُضاف إلى سياق النموذج
K_PER_CLAUSE = 4     # أقرب مستندات لكل بند (النسختان العربية والإنجليزية للقاعدة تُدمجان في نتيجة واحدة)
MAX_CLAUSES = 40     # حد أعلى لعدد البنود المرسلة للتضمين في كل فحص
MAX_CLAUSE_CHARS = 700


# ---------------------------------------------------------------------------
# 1. تقسيم القواعد إلى مستندات (قاعدة واحدة = مستند واحد بنسختيه)
# ---------------------------------------------------------------------------
def _split_rules(text: str) -> List[str]:
    """يقسم نص القواعد المرقّم إلى قواعد مستقلة، ويدمج الأسطر التابعة (- ...) مع قاعدتها."""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    items: List[str] = []
    for line in lines[1:]:  # السطر الأول عنوان المجموعة
        if re.match(r"^\d+\.", line):
            items.append(line)
        elif items:
            items[-1] += " " + line.lstrip("- ")
    return items


def _build_articles() -> Dict[str, dict]:
    articles = {}
    for ci, (category, info) in enumerate(CONTRACT_TYPES.items(), start=1):
        rules_ar, rules_en = _split_rules(info["rules"]), _split_rules(info["rules_en"])
        for n, (text_ar, text_en) in enumerate(zip(rules_ar, rules_en), start=1):
            articles[f"{ci}-{n}"] = {"category": category, "n": n, "ar": text_ar, "en": text_en}
    return articles


ARTICLES = _build_articles()


def article_text(article_id: str, lang: str) -> str:
    article = ARTICLES.get(article_id)
    return article["en" if lang == "en" else "ar"] if article else ""


def article_source(article_id: str, lang: str) -> str:
    article = ARTICLES.get(article_id)
    if not article:
        return ""
    name = type_info(article["category"], lang)["name"]
    return f"{name} — Rule {article['n']}" if lang == "en" else f"{name} — القاعدة {article['n']}"


@lru_cache(maxsize=1)
def _documents() -> Tuple[Document, ...]:
    return tuple(
        Document(page_content=article[lang], metadata={"id": aid, "lang": lang, "category": article["category"]})
        for aid, article in ARTICLES.items() for lang in ("ar", "en")
    )


# ---------------------------------------------------------------------------
# 2. تقسيم العقد إلى بنود
# ---------------------------------------------------------------------------
_CLAUSE_HEAD = re.compile(r"^(?:المادة|مادة|البند|بند|الفقرة|article|clause|section|\d+\s*[.\-)]|[٠-٩]+\s*[.\-)])", re.I)


def split_clauses(text: str) -> List[str]:
    """بند جديد عند سطر فارغ أو عنوان مرقّم؛ البنود الطويلة جداً (نص PDF بلا فواصل) تُقطّع."""
    clauses, current = [], []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            if current:
                clauses.append(" ".join(current))
                current = []
            continue
        if _CLAUSE_HEAD.match(s) and current and len(" ".join(current)) > 40:
            clauses.append(" ".join(current))
            current = []
        current.append(s)
    if current:
        clauses.append(" ".join(current))

    pieces = []
    for clause in clauses:
        while len(clause) > MAX_CLAUSE_CHARS:
            cut = max(clause.rfind(sep, 0, MAX_CLAUSE_CHARS) for sep in (". ", "، ", "؛ ", "; "))
            cut = cut + 1 if cut > MAX_CLAUSE_CHARS // 2 else MAX_CLAUSE_CHARS
            pieces.append(clause[:cut].strip())
            clause = clause[cut:].strip()
        pieces.append(clause)
    return [p for p in pieces if len(p) >= 30][:MAX_CLAUSES]


def _merge(best: Dict[str, Tuple[float, str]], top_n: int) -> List[dict]:
    ranked = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)[:top_n]
    return [{"id": aid, "score": round(score, 3), "clause": clause[:220]} for aid, (score, clause) in ranked]


# ---------------------------------------------------------------------------
# 3. الاسترجاع الدلالي: OpenAI Embeddings + FAISS
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _vector_store():
    """يُبنى الفهرس في الذاكرة مرة واحدة لكل عملية (لا تحميل لملفات pickle من القرص)."""
    from langchain_community.vectorstores import FAISS
    from langchain_community.vectorstores.utils import DistanceStrategy
    from langchain_openai import OpenAIEmbeddings

    embeddings = OpenAIEmbeddings(model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"))
    # متجهات OpenAI مطبّعة، فالضرب الداخلي يساوي تشابه جيب التمام (0..1)
    store = FAISS.from_documents(list(_documents()), embeddings, distance_strategy=DistanceStrategy.MAX_INNER_PRODUCT)
    return store, embeddings


def get_retriever(k: int = K_PER_CLAUSE):
    """مسترجع LangChain القياسي (للاستخدام داخل سلاسل LCEL أو للاختبار)."""
    return _vector_store()[0].as_retriever(search_kwargs={"k": k})


def _semantic_search(clauses: List[str], top_n: int) -> List[dict]:
    store, embeddings = _vector_store()
    vectors = embeddings.embed_documents(clauses)  # طلب واحد لكل بنود العقد
    best: Dict[str, Tuple[float, str]] = {}
    for clause, vector in zip(clauses, vectors):
        for doc, score in store.similarity_search_with_score_by_vector(vector, k=K_PER_CLAUSE):
            aid = doc.metadata["id"]
            if aid not in best or score > best[aid][0]:
                best[aid] = (float(score), clause)
    return _merge(best, top_n)


# ---------------------------------------------------------------------------
# 4. الاسترجاع المحلي دون اتصال: BM25 على الكلمات بعد تطبيع العربية
# ---------------------------------------------------------------------------
_PREFIXES = ("وال", "بال", "فال", "كال", "لل", "ال")


def _tokens(text: str) -> List[str]:
    out = []
    for word in re.findall(r"\w+", norm(text)):
        for prefix in _PREFIXES:
            if word.startswith(prefix) and len(word) - len(prefix) >= 3:
                word = word[len(prefix):]
                break
        if len(word) > 2:
            out.append(word)
    return out


@lru_cache(maxsize=1)
def _bm25():
    from rank_bm25 import BM25Okapi
    docs = _documents()
    return BM25Okapi([_tokens(d.page_content) for d in docs]), docs


def _keyword_search(clauses: List[str], top_n: int) -> List[dict]:
    index, docs = _bm25()
    best: Dict[str, Tuple[float, str]] = {}
    for clause in clauses:
        scores = index.get_scores(_tokens(clause))
        for i in sorted(range(len(docs)), key=lambda j: scores[j], reverse=True)[:K_PER_CLAUSE]:
            aid = docs[i].metadata["id"]
            if scores[i] > 0 and (aid not in best or scores[i] > best[aid][0]):
                best[aid] = (float(scores[i]), clause)
    # درجات BM25 غير محدودة؛ تُنسب إلى أعلى درجة لتُعرض كنسبة تطابق نسبية
    top = max((s for s, _ in best.values()), default=1.0) or 1.0
    return _merge({aid: (s / top, c) for aid, (s, c) in best.items()}, top_n)


# ---------------------------------------------------------------------------
# 5. الواجهة العامة
# ---------------------------------------------------------------------------
def retrieve_for_contract(contract_text: str, semantic: bool, top_n: int = TOP_N) -> dict:
    """يعيد {"method": "faiss" | "bm25" | "none", "matches": [{"id", "score", "clause"}]}."""
    clauses = split_clauses(contract_text)
    if not clauses:
        return {"method": "none", "matches": []}
    if semantic:
        try:
            return {"method": "faiss", "matches": _semantic_search(clauses, top_n)}
        except Exception:
            logger.exception("Semantic retrieval failed; falling back to BM25")
    return {"method": "bm25", "matches": _keyword_search(clauses, top_n)}


def format_for_prompt(retrieval: dict, lang: str) -> str:
    matches = retrieval.get("matches") or []
    if not matches:
        return "(none)" if lang == "en" else "(لا توجد)"
    return "\n".join(f"- [{article_source(m['id'], lang)}] {article_text(m['id'], lang)}" for m in matches)
