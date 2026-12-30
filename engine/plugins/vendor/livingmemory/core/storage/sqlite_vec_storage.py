"""单库 SQLite 原生向量存储（sqlite-vec）与本机 llama-swap CPU Reranker 适配器。

将向量索引直接托管于 livingmemory.db / livingmemory_graph_documents.db 自身的
vec0 虚拟表（distance_metric=cosine）中，彻底替代外置 .index FAISS 文件，
消除跨文件不同步、非 ASCII 路径桥接补丁、整文件重写阻塞与孤儿向量隐患。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import struct
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import numpy as np

from astrbot.api import logger
from astrbot.core.db.vec_db.faiss_impl.document_storage import DocumentStorage

try:
    import sqlite_vec  # type: ignore
except Exception:  # noqa: BLE001
    sqlite_vec = None


def _pack_f32(vec: np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(arr))
    if norm > 0.0 and np.isfinite(norm):
        arr = arr / norm
    return struct.pack(f"<{arr.size}f", *arr.tolist())


def _connect_vec(db_path: str) -> sqlite3.Connection:
    if sqlite_vec is None:
        raise RuntimeError("sqlite-vec is not installed")
    con = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    return con


class _SqliteVecIndexProxy:
    """向后兼容 IndexValidator / VectorRetriever 对 storage.index 的属性与方法访问。"""

    def __init__(self, storage: "SqliteVecEmbeddingStorage"):
        self._storage = storage

    @property
    def ntotal(self) -> int:
        return self._storage.count()

    @property
    def d(self) -> int:
        return self._storage.dimension

    def get_ids(self) -> set[int]:
        return self._storage.get_all_ids()

    def reconstruct(self, doc_id: int) -> np.ndarray:
        vec = self._storage.reconstruct(int(doc_id))
        if vec is None:
            raise KeyError(f"vector not found for doc_id={doc_id}")
        return vec

    def search(self, matrix: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        return self._storage.search_batch_sync(matrix, k)


class SqliteVecEmbeddingStorage:
    """与 AstrBot EmbeddingStorage 接口完全兼容的单库 sqlite-vec 向量存储。"""

    is_sqlite_vec = True

    def __init__(self, db_path: str, dimension: int, table_name: str = "livingmemory_vec"):
        self.db_path = str(db_path)
        self.path = str(db_path)
        self.dimension = int(dimension)
        self.table_name = table_name
        self._lock = threading.RLock()
        self._conn = _connect_vec(self.db_path)
        self._ensure_schema()
        self.index = _SqliteVecIndexProxy(self)

    def _ensure_schema(self) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (self.table_name,),
            ).fetchone()
            if row and row[0]:
                # 维度不一致时重建虚拟表
                if f"float[{self.dimension}]" not in str(row[0]):
                    logger.warning(
                        f"[sqlite-vec] 表 {self.table_name} 维度变更，重建为 float[{self.dimension}]"
                    )
                    self._conn.execute(f"DROP TABLE IF EXISTS {self.table_name}")
            self._conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {self.table_name} "
                f"USING vec0(doc_id INTEGER PRIMARY KEY, embedding float[{self.dimension}] distance_metric=cosine)"
            )
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) FROM {self.table_name}").fetchone()
            return int(row[0]) if row else 0

    def get_all_ids(self) -> set[int]:
        with self._lock:
            rows = self._conn.execute(f"SELECT doc_id FROM {self.table_name}").fetchall()
            return {int(r[0]) for r in rows}

    def reconstruct(self, doc_id: int) -> np.ndarray | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT embedding FROM {self.table_name} WHERE doc_id = ?",
                (int(doc_id),),
            ).fetchone()
            if not row or row[0] is None:
                return None
            return np.frombuffer(row[0], dtype=np.float32).copy()

    def _insert_sync(self, vector: np.ndarray, doc_id: int) -> None:
        blob = _pack_f32(vector)
        did = int(doc_id)
        with self._lock:
            with self._conn:
                self._conn.execute(f"DELETE FROM {self.table_name} WHERE doc_id = ?", (did,))
                self._conn.execute(
                    f"INSERT INTO {self.table_name}(doc_id, embedding) VALUES (?, ?)",
                    (did, blob),
                )

    def _insert_batch_sync(self, vectors: np.ndarray, ids: list[int]) -> None:
        if len(ids) == 0:
            return
        pairs = [(int(did), _pack_f32(vectors[i])) for i, did in enumerate(ids)]
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    f"DELETE FROM {self.table_name} WHERE doc_id = ?",
                    [(did,) for did, _ in pairs],
                )
                self._conn.executemany(
                    f"INSERT INTO {self.table_name}(doc_id, embedding) VALUES (?, ?)",
                    pairs,
                )

    def _delete_sync(self, ids: list[int]) -> None:
        if not ids:
            return
        params = [(int(did),) for did in dict.fromkeys(ids)]
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    f"DELETE FROM {self.table_name} WHERE doc_id = ?",
                    params,
                )

    def _clear_sync(self) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(f"DELETE FROM {self.table_name}")

    def _replace_all_sync(self, vectors: np.ndarray, ids: list[int]) -> None:
        """单事务原子替换全部向量（P0-1：绝不在重建前先清空生产表）。"""
        arr = np.asarray(vectors, dtype=np.float32)
        if len(ids) > 0:
            if arr.ndim != 2 or arr.shape[0] != len(ids) or arr.shape[1] != self.dimension:
                raise ValueError(
                    f"replace_all vector shape mismatch: got {arr.shape}, expected ({len(ids)}, {self.dimension})"
                )
            if not np.all(np.isfinite(arr)):
                raise ValueError("replace_all received non-finite vector values (NaN/Inf)")
            pairs = [(int(did), _pack_f32(arr[i])) for i, did in enumerate(ids)]
        else:
            pairs = []
        with self._lock:
            with self._conn:
                self._conn.execute(f"DELETE FROM {self.table_name}")
                if pairs:
                    self._conn.executemany(
                        f"INSERT INTO {self.table_name}(doc_id, embedding) VALUES (?, ?)",
                        pairs,
                    )

    def _search_one_sync(self, vector: np.ndarray, k: int) -> tuple[list[float], list[int]]:
        blob = _pack_f32(vector)
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) FROM {self.table_name}").fetchone()
            total = int(row[0]) if row else 0
            eff_k = min(int(k), total)
            if eff_k <= 0:
                return [], []
            rows = self._conn.execute(
                f"SELECT doc_id, distance FROM {self.table_name} "
                f"WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (blob, eff_k),
            ).fetchall()
        # cosine distance d = 1 - cos_sim; 映射为 2*d 以精确对齐上游 similarity = 1 - score / 2
        scores = [float(r[1]) * 2.0 for r in rows]
        indices = [int(r[0]) for r in rows]
        return scores, indices

    def search_batch_sync(self, matrix: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        arr = np.asarray(matrix, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        n = arr.shape[0]
        scores_mat = np.full((n, max(1, k)), 2.0, dtype=np.float32)
        idx_mat = np.full((n, max(1, k)), -1, dtype=np.int64)
        for i in range(n):
            sc, ids = self._search_one_sync(arr[i], k)
            m = min(len(ids), k)
            if m > 0:
                scores_mat[i, :m] = sc[:m]
                idx_mat[i, :m] = ids[:m]
        return scores_mat, idx_mat

    async def insert(self, vector: np.ndarray, id: int) -> None:
        await asyncio.to_thread(self._insert_sync, vector, id)

    async def insert_batch(self, vectors: np.ndarray, ids: list[int]) -> None:
        await asyncio.to_thread(self._insert_batch_sync, vectors, ids)

    async def replace_all(self, vectors: np.ndarray, ids: list[int]) -> None:
        await asyncio.to_thread(self._replace_all_sync, vectors, ids)

    async def delete(self, ids: list[int]) -> None:
        await asyncio.to_thread(self._delete_sync, ids)

    async def clear(self) -> None:
        await asyncio.to_thread(self._clear_sync)

    async def search(self, vector: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        return await asyncio.to_thread(self.search_batch_sync, vector, k)

    def save_index(self) -> None:
        """sqlite-vec 每次写操作均已事务落盘，无需整文件刷盘。"""
        return

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


class SqliteVecDB:
    """替代 FaissVecDB 的单库 sqlite-vec 实现，100% 保留 DocumentStorage 与检索契约。"""

    is_sqlite_vec = True

    def __init__(
        self,
        doc_store_path: str,
        index_store_path: str,
        embedding_provider: Any,
        rerank_provider: Any = None,
    ):
        self.doc_store_path = str(doc_store_path)
        self.index_store_path = str(index_store_path)
        self.embedding_provider = embedding_provider
        self.rerank_provider = rerank_provider
        self.document_storage = DocumentStorage(self.doc_store_path)
        dim = int(embedding_provider.get_dim())
        self.embedding_storage = SqliteVecEmbeddingStorage(self.doc_store_path, dim)

    async def initialize(self) -> None:
        await self.document_storage.initialize()

    async def insert(
        self, content: str, metadata: dict[str, Any] | None = None, id: str | None = None
    ) -> int:
        doc_uuid = id or str(uuid.uuid4())
        vector = np.asarray(
            await self.embedding_provider.get_embedding(content), dtype=np.float32
        )
        if vector.ndim != 1 or vector.shape[0] != self.embedding_storage.dimension:
            raise ValueError(
                f"Embedding dimension mismatch: got {vector.shape}, expected {self.embedding_storage.dimension}"
            )
        if not np.isfinite(vector).all():
            raise ValueError("Embedding contains non-finite values")
        doc_id = await self.document_storage.insert_document(
            doc_uuid, content, metadata or {}
        )
        try:
            await self.embedding_storage.insert(vector, doc_id)
        except BaseException:
            await asyncio.shield(self.delete(doc_uuid))
            raise
        return doc_id

    async def insert_batch(
        self,
        contents: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> list[int]:
        if not contents:
            return []
        metadatas = metadatas or [{} for _ in contents]
        ids = ids or [str(uuid.uuid4()) for _ in contents]
        vectors = np.asarray(
            await self.embedding_provider.get_embeddings(contents), dtype=np.float32
        )
        if (
            vectors.ndim != 2
            or vectors.shape[0] != len(contents)
            or vectors.shape[1] != self.embedding_storage.dimension
        ):
            raise ValueError(
                f"Batch embedding shape mismatch: got {vectors.shape}, "
                f"expected ({len(contents)}, {self.embedding_storage.dimension})"
            )
        if not np.isfinite(vectors).all():
            raise ValueError("Batch embedding contains non-finite values")
        doc_ids: list[int] = []
        inserted_uuids: list[str] = []
        try:
            for doc_uuid, text, meta in zip(ids, contents, metadatas):
                did = await self.document_storage.insert_document(doc_uuid, text, meta)
                doc_ids.append(did)
                inserted_uuids.append(doc_uuid)
            await self.embedding_storage.insert_batch(vectors, doc_ids)
        except BaseException:
            for u in inserted_uuids:
                try:
                    await asyncio.shield(self.delete(u))
                except Exception:
                    pass
            raise
        return doc_ids

    async def delete(self, doc_id: str) -> None:
        doc = await self.document_storage.get_document_by_doc_id(doc_id)
        if doc is not None:
            await self.embedding_storage.delete([int(doc["id"])])
            await self.document_storage.delete_document_by_doc_id(doc_id)

    async def delete_documents(self, metadata_filters: dict[str, Any]) -> None:
        docs = await self.document_storage.get_documents(
            metadata_filters=metadata_filters, limit=10000
        )
        if not docs:
            return
        await self.embedding_storage.delete([int(d["id"]) for d in docs])
        for d in docs:
            if d.get("doc_id"):
                await self.document_storage.delete_document_by_doc_id(d["doc_id"])

    async def retrieve(
        self,
        query: str,
        k: int = 5,
        fetch_k: int = 20,
        rerank: bool = False,
        metadata_filters: dict[str, Any] | None = None,
    ) -> list[Any]:
        vec = np.asarray(
            await self.embedding_provider.get_embedding(query), dtype=np.float32
        )
        scores, indices = await self.embedding_storage.search(vec, max(fetch_k, k))
        ids = [int(v) for v in indices[0] if v >= 0]
        if not ids:
            return []
        docs = await self.document_storage.get_documents(
            metadata_filters=metadata_filters or {}, ids=ids, limit=len(ids)
        )
        by_id = {int(d["id"]): d for d in docs}
        results = []
        for score, did in zip(scores[0], indices[0]):
            did_int = int(did)
            if did_int not in by_id:
                continue
            results.append(
                SimpleNamespace(data=by_id[did_int], similarity=max(0.0, 1.0 - float(score) / 2.0))
            )
            if len(results) >= k:
                break
        return results

    async def count_documents(self) -> int:
        return await self.document_storage.count_documents()

    async def close(self) -> None:
        try:
            self.embedding_storage.close()
        except Exception:
            pass
        try:
            await self.document_storage.close()
        except Exception:
            pass


class LocalLlamaSwapReranker:
    """直连本机 11434 llama-swap CPU bge-reranker-v2-m3 (/v1/rerank) 的轻量重排适配器。"""

    def __init__(
        self,
        base_url: str | None = None,
        model: str = "bge-reranker-v2-m3",
        timeout: float = 8.0,
    ):
        self.base_url = (
            base_url or os.environ.get("DAFEIYU_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        ).strip().rstrip("/")
        self.model = model
        self.timeout = float(timeout)

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[Any]:
        if not query or not documents:
            return []
        import httpx

        payload: dict[str, Any] = {
            "model": self.model,
            "query": query[:1500],
            "documents": [str(doc or "")[:1500] for doc in documents],
        }
        if top_n is not None and top_n > 0:
            payload["top_n"] = int(top_n)
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(f"{self.base_url}/v1/rerank", json=payload)
            resp.raise_for_status()
            data = resp.json()
        import math

        raw_items = data.get("results") if isinstance(data, dict) else []
        out = []
        n_docs = len(documents)
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            idx = item.get("index")
            score = item.get("relevance_score")
            if idx is None or score is None:
                continue
            try:
                idx_i = int(idx)
                sc_f = float(score)
            except (TypeError, ValueError):
                continue
            if 0 <= idx_i < n_docs and math.isfinite(sc_f):
                out.append(SimpleNamespace(index=idx_i, relevance_score=sc_f))
        return out
