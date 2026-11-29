"""Split, embed and search documents (brochures, FAQs). pgvector, with keyword fallback."""
import io
import logging
import re

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session

from app import llm
from app.db import Scoped
from app.models import KBChunk

log = logging.getLogger("rag")


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        lines = []
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) for c in row if c is not None]
                if cells:
                    lines.append(" | ".join(cells))
        return "\n".join(lines)
    return data.decode("utf-8", errors="ignore")


def split_text(text: str, size: int = 800, overlap: int = 120) -> list[str]:
    text = re.sub(r"[ \t]+", " ", text).strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for p in paras:
        if len(buf) + len(p) + 1 <= size:
            buf = f"{buf}\n{p}" if buf else p
            continue
        if buf:
            chunks.append(buf)
        while len(p) > size:
            chunks.append(p[:size])
            p = p[size - overlap:]
        buf = p
    if buf:
        chunks.append(buf)
    return chunks


def index_document(s: Session, tenant_id: int, source: str, text: str) -> int:
    """Replace all chunks for `source` with freshly split and embedded ones."""
    s.execute(delete(KBChunk).where(KBChunk.tenant_id == tenant_id, KBChunk.source == source))
    chunks = split_text(text)
    sc = Scoped(s, tenant_id)
    for i in range(0, len(chunks), 64):
        batch = chunks[i:i + 64]
        vecs = None
        try:
            vecs = llm.embed(batch)
        except Exception as e:  # noqa: BLE001 - keyword search still works
            log.warning("embedding failed, storing without vectors: %s", e)
        for j, ch in enumerate(batch):
            sc.add(KBChunk(source=source, text=ch, embedding=vecs[j] if vecs else None))
    return len(chunks)


def search(s: Session, tenant_id: int, query: str, k: int = 4) -> list[dict]:
    sc = Scoped(s, tenant_id)
    if llm.embeddings_enabled():
        try:
            vec = llm.embed([query])[0]
            q = (sc.select(KBChunk, KBChunk.embedding.is_not(None))
                 .order_by(KBChunk.embedding.cosine_distance(vec)).limit(k)
                 .add_columns(KBChunk.embedding.cosine_distance(vec).label("dist")))
            rows = s.execute(q).all()
            hits = [{"source": r[0].source, "text": r[0].text, "score": round(1 - float(r[1]), 3)}
                    for r in rows if float(r[1]) < 0.6]
            if hits:
                return hits
        except Exception as e:  # noqa: BLE001
            log.warning("vector search failed, using keywords: %s", e)
    return keyword_search(s, tenant_id, query, k)


STOP = set("the a an is are of to and or for in on with what how much does do i my me you your it this that "
           "can please tell about".split())


def keyword_search(s: Session, tenant_id: int, query: str, k: int = 4) -> list[dict]:
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2 and w not in STOP][:8]
    if not words:
        return []
    rows = Scoped(s, tenant_id).all(KBChunk, or_(*[KBChunk.text.ilike(f"%{w}%") for w in words]), limit=200)
    scored = []
    for r in rows:
        t = r.text.lower()
        score = sum(t.count(w) for w in words) + 3 * sum(1 for w in words if w in t)
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [{"source": r.source, "text": r.text, "score": sc} for sc, r in scored[:k]]
