"""Immutable BM25 posting lists with Flat or HNSW inner-product retrieval."""
from collections import defaultdict

import numpy as np
from rank_bm25 import BM25Okapi

ROUTE_DEPTH = 50


class RankingIndex:
    def __init__(self, ids, corpus, vectors=None, *, hnsw=False):
        self.ids = tuple(ids)
        self.flat = None if vectors is None else np.ascontiguousarray(vectors, dtype=np.float32)
        self.graph = None
        if hnsw and self.flat is not None and len(self.flat):
            import faiss
            self.graph = faiss.IndexHNSWFlat(self.flat.shape[1], 16, faiss.METRIC_INNER_PRODUCT)
            self.graph.hnsw.efConstruction = 64
            self.graph.hnsw.efSearch = 64
            self.graph.add(self.flat)
        self.postings = {}
        if not any(corpus):
            return
        bm25 = BM25Okapi(corpus)
        norms = bm25.k1 * (1 - bm25.b + bm25.b * np.asarray(bm25.doc_len) / bm25.avgdl)
        postings = defaultdict(list)
        for i, frequencies in enumerate(bm25.doc_freqs):
            for term, frequency in frequencies.items():
                impact = bm25.idf[term] * (frequency * (bm25.k1 + 1) / (frequency + norms[i]))
                postings[term].append((i, impact))
        for term, entries in postings.items():
            indices, impacts = zip(*entries)
            self.postings[term] = (np.array(indices, dtype=np.intp), np.array(impacts))

    def rank(self, query_tokens, vector, mode):
        if not query_tokens or not self.ids:
            return []
        scores = np.zeros(len(self.ids))
        matches = np.zeros(len(self.ids), dtype=int)
        for term in query_tokens:
            if term in self.postings:
                indices, impacts = self.postings[term]
                scores[indices] += impacts
        unique = set(query_tokens)
        for term in unique.intersection(self.postings):
            matches[self.postings[term][0]] += 1
        overlap = matches / len(unique)
        dense_scores = None
        if vector is not None:
            query = np.asarray(vector, dtype=np.float32)
            if self.graph is not None:
                values, indices = self.graph.search(query.reshape(1, -1), min(ROUTE_DEPTH, len(self.ids)))
                dense_scores = {int(i): float(v) for i, v in zip(indices[0], values[0]) if i >= 0}
            else:
                dense_scores = dict(enumerate(self.flat @ query))
        rankings = []
        if mode != "vector":
            rankings.append(sorted(np.flatnonzero(overlap >= 0.12),
                key=lambda i: (-scores[i], -overlap[i], self.ids[i])))
        if mode != "keyword" and dense_scores is not None:
            rankings.append(sorted((i for i, score in dense_scores.items() if float(score) >= 0.45),
                key=lambda i: (-dense_scores[i], self.ids[i])))
        fused = defaultdict(float)
        for ranking in rankings:
            if self.graph is not None:
                ranking = ranking[:ROUTE_DEPTH]
            for position, i in enumerate(ranking, 1):
                fused[int(i)] += 1 / (60 + position)
        return [
            dict(index=i, score=fused[i], lexical_score=float(scores[i]), overlap=float(overlap[i]),
                 vector_score=None if dense_scores is None or i not in dense_scores else float(dense_scores[i]))
            for i in sorted(fused, key=lambda i: (-fused[i], self.ids[i]))
        ]
