"""Turns text into a fixed-size vector (an "embedding") so similar texts end up close together.

Method: feature hashing. Each word and each pair of neighbouring words is hashed into one of
256 slots; the slot's count goes up. Texts that share words share slots, so their vectors
point in a similar direction, which cosine similarity measures (1.0 = identical, 0 = unrelated).

Why not a neural embedding model? It needs ~1 GB of downloads and a GPU-friendly machine.
Hashing is instant, works offline, and is good enough for a few dozen incidents. The vector
size and the store do not care how vectors are made, so a neural model can replace this
function later without changing anything else.
"""
import hashlib
import math
import re

DIM = 256
STOPWORDS = {"the", "a", "an", "of", "in", "on", "to", "and", "or", "is", "was", "after", "with",
             "for", "at", "by", "from", "its", "it", "about", "than", "while", "all", "be"}


def tokens(text: str) -> list[str]:
    words = [w for w in re.findall(r"[a-z][a-z0-9_]+|\d+(?=\s*ms)", text.lower()) if w not in STOPWORDS]
    return words + [f"{a}_{b}" for a, b in zip(words, words[1:])]


def embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    for tok in tokens(text):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0 if (h >> 8) % 2 else -1.0   # the sign spreads out collisions
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    vec = [v / norm for v in vec]
    if not any(vec):          # Cassandra rejects all-zero vectors for cosine search
        vec[0] = 1.0
    return vec
