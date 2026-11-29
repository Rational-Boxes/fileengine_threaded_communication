# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""AI usage record for comment embeddings (PLAN_usage_accounting_api.md §5.3).

Discussion's embedder writes one public.llm_usage row per request, attributed to
the tenant with feature ``comment_index`` (indexing a comment) or ``query``
(embedding a search); a self-hosted Ollama model is marked ``hosting = self``."""
import io
import json
import pathlib

import pytest

from discussion import embeddings as emb
from discussion import usage_record as ur
from discussion.config import Config
from discussion.embeddings import HashEmbedder, HTTPEmbedder, build_embedder
from discussion.indexing import Indexer
from discussion.search import Searcher


@pytest.fixture
def rec():
    m = ur.MemoryRecorder()
    old = ur.recorder()
    ur.configure(m)
    yield m
    ur.configure(old)


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(usage, n=1, fail=False):
    def urlopen(req, timeout=None):
        if fail:
            raise OSError("endpoint down")
        body = json.loads(req.data.decode())
        data = {"data": [{"embedding": [0.0] * 4} for _ in body["input"]]}
        if usage is not None:
            data["usage"] = usage
        return Resp(json.dumps(data).encode())
    return urlopen


class Chunks:
    def __init__(self):
        self.replaced, self.removed = [], []

    def replace(self, tenant, comment_id, file_uid, thread_id, items):
        self.replaced.append((tenant, comment_id, len(items)))

    def remove(self, tenant, comment_id):
        self.removed.append((tenant, comment_id))

    def ann_search(self, tenant, qv, k):
        return []


def ollama_embedder():
    c = Config()
    c.embedding_provider, c.embedding_model = "ollama", "nomic-embed-text"
    c.embedding_dimension = 4
    return build_embedder(c)


def test_indexing_a_comment_records_comment_index_with_self_hosting(rec, monkeypatch):
    monkeypatch.setattr(emb.urllib.request, "urlopen",
                        fake_urlopen({"prompt_tokens": 12, "total_tokens": 12}))
    e = ollama_embedder()
    Indexer(e, Chunks()).index_comment("acme", comment_id="c1", file_uid="f1", thread_id="t1",
                                       text="The door rating looks wrong to me.")
    assert len(rec.rows) == 1
    r = rec.rows[0]
    assert (r["service"], r["tenant_id"], r["feature"], r["origin"]) == (
        "discussion", "acme", "comment_index", "tenant")
    assert (r["provider"], r["model"], r["hosting"]) == ("ollama", "nomic-embed-text", "self")
    assert (r["input_tokens"], r["output_tokens"], r["metered"], r["outcome"]) == (12, 0, True, "ok")
    assert r["input_chars"] > 0


def test_a_search_embedding_records_query(rec, monkeypatch):
    monkeypatch.setattr(emb.urllib.request, "urlopen", fake_urlopen({"prompt_tokens": 3}))
    Searcher(ollama_embedder(), Chunks(), permissions=None).retrieve("acme", "door rating")
    assert [(r["tenant_id"], r["feature"], r["input_tokens"]) for r in rec.rows] == [
        ("acme", "query", 3)]


def test_an_endpoint_that_reports_no_usage_is_unmetered_with_no_invented_tokens(rec, monkeypatch):
    monkeypatch.setattr(emb.urllib.request, "urlopen", fake_urlopen(None))
    Indexer(ollama_embedder(), Chunks()).index_comment(
        "acme", comment_id="c1", file_uid="f1", thread_id="t1", text="hello")
    r = rec.rows[0]
    assert r["metered"] is False and r["input_tokens"] == 0 and r["input_chars"] == len("hello")


def test_a_failing_endpoint_records_an_error_row(rec, monkeypatch):
    monkeypatch.setattr(emb.urllib.request, "urlopen", fake_urlopen(None, fail=True))
    with pytest.raises(OSError):
        Indexer(ollama_embedder(), Chunks()).index_comment(
            "acme", comment_id="c1", file_uid="f1", thread_id="t1", text="hello")
    assert [r["outcome"] for r in rec.rows] == ["error"]


def test_a_failed_insert_never_fails_indexing(rec, monkeypatch):
    class Broken:
        def write(self, row):
            raise OSError("database gone")
    ur.configure(Broken())
    before = ur.COUNTERS.write_failures
    monkeypatch.setattr(emb.urllib.request, "urlopen", fake_urlopen({"prompt_tokens": 1}))
    n = Indexer(ollama_embedder(), Chunks()).index_comment(
        "acme", comment_id="c1", file_uid="f1", thread_id="t1", text="hello")
    assert n == 1 and ur.COUNTERS.write_failures == before + 1


def test_the_hash_embedder_records_nothing(rec):
    Indexer(HashEmbedder(4), Chunks()).index_comment(
        "acme", comment_id="c1", file_uid="f1", thread_id="t1", text="hello")
    assert rec.rows == []


def test_provider_name_and_hosting_come_from_configuration():
    c = Config()
    c.embedding_provider, c.embedding_model = "openai", "text-embedding-3-small"
    c.embedding_base_url, c.embedding_dimension = "https://api.example/v1", 4
    e = build_embedder(c)
    assert isinstance(e, HTTPEmbedder)
    assert (e.usage_provider, e.usage_hosting, e.model_id) == ("openai", "external",
                                                               "text-embedding-3-small")
    c.embedding_provider_name, c.embedding_hosting = "deepinfra", "external"
    e = build_embedder(c)
    assert (e.usage_provider, e.usage_hosting) == ("deepinfra", "external")


def test_metrics_name_the_service():
    from discussion.metrics import render
    out = render("discussion", [ur.metrics_collector])
    assert "discussion_llm_usage_write_failures_total" in out


def test_table_definition_matches_csai_copy():
    """Both services write the same table the console reads; the DDL must not
    drift between the two copies of the module."""
    csai = (pathlib.Path(__file__).resolve().parents[3] / "convert_search_ai" / "src" /
            "convert_search_ai" / "usage_record.py")
    if not csai.exists():
        pytest.skip("convert_search_ai is not checked out beside this repo")
    ns: dict = {}
    src = csai.read_text()
    start = src.index('DDL = """')
    end = src.index('"""', start + 9) + 3
    exec(src[start:end], ns)
    assert ns["DDL"] == ur.DDL
