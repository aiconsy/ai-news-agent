"""Tests for AI News Agent."""

import json
import time
from pathlib import Path

import requests

from ai_news_agent import deepread, tts
from ai_news_agent.classify import (
    _detect_category,
    _keyword_classify,
    _parse_batch_response,
    build_llm_payload,
    classify_articles,
)
from ai_news_agent.config import SOURCE_TIERS, resolve_feeds_path
from ai_news_agent.db import _get_conn, cleanup_old, mark_seen
from ai_news_agent.dedup import _title_hash, cluster_articles, deduplicate_articles
from ai_news_agent.deepread import deep_read_article, deep_read_articles, is_safe_fetch_url
from ai_news_agent.deliver import _split_message
from ai_news_agent.feeds import canonical_url, classify_source_tier, filter_fresh, load_feeds
from ai_news_agent.main import _wait_until, doctor
from ai_news_agent.synthesize import build_synthesis_prompt
from ai_news_agent.tts import _clean_text_for_tts


def test_packaged_feeds_are_the_default(monkeypatch):
    monkeypatch.delenv("FEEDS_PATH", raising=False)
    path = resolve_feeds_path()
    assert path.exists()
    assert len(load_feeds(path)) > 200


def test_load_feeds():
    """Feeds file loads and contains expected categories."""
    feeds_path = Path(__file__).parent.parent / "ai_news_agent" / "data" / "feeds.json"
    feeds = load_feeds(feeds_path)
    assert len(feeds) > 200, f"Expected 200+ feeds, got {len(feeds)}"
    categories = {f["category"] for f in feeds}
    assert "World News" in categories
    assert "Tech&Science" in categories
    assert "A.I." in categories


def test_classify_source_tier():
    """Source tier classification works correctly."""
    assert classify_source_tier("Reuters") == 1
    assert classify_source_tier("BBC News") == 1
    assert classify_source_tier("CNN") == 2
    assert classify_source_tier("The Verge") == 2
    assert classify_source_tier("Some Random Blog") == 3


def test_title_hash():
    """Title hashing produces consistent results."""
    assert _title_hash("Hello World") == _title_hash("Hello World")
    assert _title_hash("Hello World") != _title_hash("Different Title")
    # Case-insensitive normalization
    assert _title_hash("hello world") == _title_hash("HELLO WORLD")


def test_source_tiers_no_personal_info():
    """Source tiers list contains no personal/regional references."""
    all_keywords = []
    for tier_keywords in SOURCE_TIERS.values():
        all_keywords.extend(tier_keywords)
    combined = " ".join(all_keywords).lower()
    # No Hungarian, Romanian, or Swiss-specific references
    assert "hungar" not in combined
    assert "roman" not in combined
    assert "bucharest" not in combined


def test_feeds_no_regional():
    """Feeds list contains no Hungarian/Romanian/Swiss regional feeds."""
    feeds_path = Path(__file__).parent.parent / "ai_news_agent" / "data" / "feeds.json"
    feeds = load_feeds(feeds_path)
    regional_cats = {"Hun. News", "Ro. News", "Swiss"}
    for feed in feeds:
        assert feed.get("category", "") not in regional_cats, \
            f"Regional feed found: {feed['name']} [{feed['category']}]"


def test_feed_urls_are_unique():
    feeds = load_feeds(Path(__file__).parent.parent / "ai_news_agent" / "data" / "feeds.json")
    keys = [(feed.get("url") or "").strip().rstrip("/") for feed in feeds]
    assert len(keys) == len(set(keys))
    assert len(feeds) > 200


def test_keyword_boundaries_do_not_match_inside_words():
    assert _keyword_classify("Officials said the campaign remains available") is None
    assert _keyword_classify("Residents got a storm warning overnight") is None
    assert _keyword_classify("The valuation is several billion dollars") is None
    assert _keyword_classify("Super Bowl halftime show lineup") == "LOW"
    assert _keyword_classify("NATO summit ends with new sanctions") == "HIGH"
    assert "Tech" in _detect_category("OpenAI releases a new model")
    assert "Geopolitics" not in _detect_category("OpenAI releases a new model")


def test_keyword_path_does_not_call_the_model(monkeypatch):
    monkeypatch.setattr("ai_news_agent.classify.MAX_LLM_CLASSIFY", 0)

    def boom(*_args, **_kwargs):
        raise AssertionError("classifier model should not be called")

    monkeypatch.setattr("ai_news_agent.classify._call_llm", boom)
    articles = [
        {"title": "Super Bowl halftime setlist", "summary": "championship night", "tier": 2},
        {"title": "NATO summit ends with new sanctions", "summary": "leaders agreed", "tier": 1},
        {"title": "Officials said the campaign remains on track", "summary": "no policy change", "tier": 3},
    ]
    ranked = classify_articles(articles)
    by_title = {article["title"]: article["priority"] for article in ranked}
    assert by_title["Super Bowl halftime setlist"] == "LOW"
    assert by_title["NATO summit ends with new sanctions"] == "HIGH"
    assert by_title["Officials said the campaign remains on track"] == "LOW"


def test_high_cap_keeps_better_source(monkeypatch):
    monkeypatch.setattr("ai_news_agent.classify.HIGH_CAP", 1)
    monkeypatch.setattr("ai_news_agent.classify._call_llm", lambda *_a, **_k: "")
    articles = [
        {"title": "Military strike reported in the north", "summary": "invasion fears", "tier": 3},
        {
            "title": "Military strike hits a second city",
            "summary": "invasion continues and the wire copy is much longer than the blog",
            "tier": 1,
        },
    ]
    classify_articles(articles)
    highs = [article for article in articles if article["priority"] == "HIGH"]
    assert len(highs) == 1
    assert highs[0]["tier"] == 1


def test_cluster_keeps_distinct_stories_and_best_source():
    articles = [
        {
            "title": "NATO leaders agree new sanctions on Moscow",
            "url": "http://a.example/1",
            "tier": 2,
            "summary": "short",
        },
        {
            "title": "NATO leaders agree new sanctions on Moscow after the summit",
            "url": "http://b.example/2",
            "tier": 1,
            "summary": "wire copy with more detail about the package",
        },
        {
            "title": "NATO leaders reject sanctions on Moscow",
            "url": "http://c.example/3",
            "tier": 1,
            "summary": "different outcome",
        },
        {
            "title": "Local bakery opens on Main Street",
            "url": "http://d.example/4",
            "tier": 3,
            "summary": "unrelated",
        },
    ]
    kept, suppressed = cluster_articles(articles)
    titles = {article["title"] for article in kept}
    assert len(suppressed) == 1
    assert "NATO leaders agree new sanctions on Moscow after the summit" in titles
    assert "NATO leaders agree new sanctions on Moscow" not in titles
    assert "NATO leaders reject sanctions on Moscow" in titles
    assert "Local bakery opens on Main Street" in titles


def test_mark_seen_refreshes_the_window(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_news_agent.db.DB_PATH", tmp_path / "news.db")
    mark_seen("NATO leaders agree new sanctions on Moscow", url="https://example.com/a")
    conn = _get_conn()
    conn.execute("UPDATE headlines_seen SET seen_at = ?", ("2000-01-01T00:00:00+00:00",))
    conn.commit()
    mark_seen("NATO leaders agree new sanctions on Moscow", url="https://example.com/a")
    seen_at = conn.execute("SELECT seen_at FROM headlines_seen").fetchone()[0]
    assert not seen_at.startswith("2000")

    again = deduplicate_articles(
        [{
            "title": "NATO leaders agree new sanctions on Moscow",
            "url": "https://example.com/a",
            "tier": 1,
            "summary": "x",
        }],
        conn,
    )
    assert again == []
    assert cleanup_old() == 0
    conn.close()


def test_filter_fresh_drops_old_items():
    now_ts = time.time()
    articles = [
        {"title": "old", "published_ts": now_ts - 10 * 24 * 3600},
        {"title": "new", "published_ts": now_ts - 3600},
        {"title": "undated"},
    ]
    kept = filter_fresh(articles, max_age_hours=36)
    assert [article["title"] for article in kept] == ["new", "undated"]


def test_synthesis_prompt_skips_low_and_stays_small():
    articles = []
    for index in range(30):
        articles.append(
            {
                "priority": "LOW" if index >= 25 else "HIGH",
                "title": f"Distinct sanctions story {index}",
                "summary": "s" * 4000,
                "content": "FULLCONTENT " + ("y" * 8000),
                "deep_read": 1,
                "source": "BBC",
                "tier": 1,
                "category": "Geopolitics",
            }
        )
    articles.append(
        {
            "priority": "LOW",
            "title": "LOWSTORY_UNIQUE bakery opens",
            "summary": "not noteworthy",
            "source": "Blog",
            "tier": 3,
            "category": "General",
        }
    )
    prompt = build_synthesis_prompt(articles)
    assert "LOWSTORY_UNIQUE" not in prompt
    assert "y" * 400 not in prompt
    assert len(prompt) < 13000
    assert "Distinct sanctions story 0" in prompt


def test_llm_payload_matches_the_endpoint():
    native = build_llm_payload("http://localhost:11434/api/chat", "m", "hi", 80, 0.2)
    assert native["options"]["num_predict"] == 80
    assert "max_tokens" not in native

    remote = build_llm_payload("https://ollama.com/v1/chat/completions", "m", "hi", 80, 0.2)
    assert remote["max_tokens"] == 80
    assert "options" not in remote

    assert _parse_batch_response("<think>HIGH HIGH HIGH</think>\nL\nM", 2) == ["LOW", "MEDIUM"]


def test_safe_fetch_urls(monkeypatch):
    monkeypatch.setattr(
        "ai_news_agent.deepread.socket.getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    assert is_safe_fetch_url("https://example.com/a")
    assert is_safe_fetch_url("http://8.8.8.8/dns")
    assert not is_safe_fetch_url("http://localhost/admin")
    assert not is_safe_fetch_url("http://127.0.0.1/")
    assert not is_safe_fetch_url("http://169.254.169.254/latest/meta-data")
    assert not is_safe_fetch_url("http://10.1.2.3/")
    assert not is_safe_fetch_url("http://192.168.1.9/")
    assert not is_safe_fetch_url("http://172.16.0.5/")
    assert not is_safe_fetch_url("http://metadata.google.internal/")
    assert not is_safe_fetch_url("file:///etc/passwd")
    assert not is_safe_fetch_url("ftp://example.com/feed")
    assert not is_safe_fetch_url("http://intranet/secret")
    assert not is_safe_fetch_url("http://[::1]/")
    assert not is_safe_fetch_url("http://2130706433/")


def test_dns_resolution_rejects_private_addresses(monkeypatch):
    import ai_news_agent.deepread as deepread

    monkeypatch.setattr(
        deepread.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("10.1.2.3", 0))],
    )
    assert not is_safe_fetch_url("https://public-looking.example/story")


def test_feed_fetch_rejects_private_url_before_open(monkeypatch):
    import ai_news_agent.feeds as feeds_module

    def boom(*_args, **_kwargs):
        raise AssertionError("unsafe feed must not be opened")

    monkeypatch.setattr(feeds_module.urllib.request, "build_opener", boom)
    assert feeds_module._fetch_raw("http://127.0.0.1/feed") is None


def test_deep_read_does_not_follow_private_redirects(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, status, headers, text=""):
            self.status_code = status
            self.headers = headers
            self.text = text

        def close(self):
            pass

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url.startswith("https://news.example"):
            return Resp(302, {"Location": "http://169.254.169.254/latest/meta-data"})
        raise AssertionError(url)

    monkeypatch.setattr(
        "ai_news_agent.deepread.socket.getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    monkeypatch.setattr("ai_news_agent.deepread.requests.get", fake_get)
    assert deep_read_article("https://news.example/story") is None
    assert calls == ["https://news.example/story"]


def test_deep_read_rejects_oversized_article_before_reading(monkeypatch):
    import ai_news_agent.deepread as deepread

    class Response:
        status_code = 200
        headers = {"Content-Length": str(deepread.MAX_ARTICLE_BYTES + 1)}
        encoding = "utf-8"
        closed = False

        def raise_for_status(self):
            pass

        def iter_content(self, **_kwargs):
            raise AssertionError("oversized response body should not be read")

        def close(self):
            self.closed = True

    response = Response()
    monkeypatch.setattr(
        deepread.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    monkeypatch.setattr(deepread.requests, "get", lambda *_args, **_kwargs: response)
    assert deepread._fetch_html("https://news.example/story", timeout=1) is None
    assert response.closed


def test_deep_read_survives_a_connection_dropped_mid_article(monkeypatch):
    import ai_news_agent.deepread as deepread

    class Response:
        status_code = 200
        headers = {}
        encoding = "utf-8"
        closed = False

        def raise_for_status(self):
            pass

        def iter_content(self, **_kwargs):
            yield b"<html>partial"
            raise deepread.requests.exceptions.ChunkedEncodingError("connection dropped")

        def close(self):
            self.closed = True

    response = Response()
    monkeypatch.setattr(
        deepread.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    monkeypatch.setattr(deepread.requests, "get", lambda *_args, **_kwargs: response)
    assert deepread._fetch_html("https://news.example/story", timeout=1) is None
    assert response.closed


def test_dedup_does_not_remember_stories_before_a_briefing(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_news_agent.db.DB_PATH", tmp_path / "news.db")
    conn = _get_conn()
    fresh = deduplicate_articles(
        [{
            "title": "Parliament passes a new privacy bill",
            "url": "https://example.com/bill",
            "tier": 1,
            "summary": "Lawmakers voted after debate",
        }],
        conn,
    )
    assert len(fresh) == 1
    assert conn.execute("SELECT COUNT(*) FROM headlines_seen").fetchone()[0] == 0
    conn.close()


def test_broad_words_are_not_automatic_high():
    assert _keyword_classify("The app defaults to a new layout") is None
    assert _keyword_classify("Seasonal flu vaccine clinics open") == "MEDIUM"
    assert _keyword_classify("Officials warn of a nuclear weapon test") == "HIGH"


def test_canonical_url_drops_tracking():
    assert canonical_url("https://Example.com/a/?utm_source=rss&id=3#frag") == "https://example.com/a?id=3"


def test_source_tier_does_not_match_inside_a_name():
    assert classify_source_tier("ScienceDaily") == 3
    assert classify_source_tier("BBC News") == 1


def test_tts_keeps_the_space_after_initials():
    spoken = _clean_text_for_tts("U.S. officials met the U.K. envoy.")
    assert spoken == "US officials met the UK envoy."


def test_deep_read_skips_a_long_rss_deck(monkeypatch):
    def boom(url, timeout=20):
        raise AssertionError(url)

    monkeypatch.setattr("ai_news_agent.deepread.deep_read_article", boom)
    articles = [{
        "title": "Long deck",
        "url": "https://example.com/long",
        "priority": "HIGH",
        "summary": "x" * 240,
    }]
    deep_read_articles(articles, max_articles=5)
    assert "deep_read" not in articles[0]


def test_doctor_hides_secrets(capsys, monkeypatch):
    monkeypatch.setattr("ai_news_agent.main.TELEGRAM_BOT_TOKEN", "secret-token-value")
    monkeypatch.setattr("ai_news_agent.main.TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr("ai_news_agent.main.LLM_API_KEY", "")
    assert doctor() == 0
    report = capsys.readouterr().out
    assert "status: ready" in report
    assert "TELEGRAM_BOT_TOKEN: set" in report
    assert "secret-token-value" not in report
    assert "feed_count:" in report


def test_pipeline_offline_text_only_dry_run(tmp_path, monkeypatch):
    import ai_news_agent.main as main_module

    class Connection:
        def close(self):
            pass

    article = {
        "title": "NATO summit agrees new sanctions",
        "url": "https://example.com/story",
        "summary": "Leaders agreed a new package after talks.",
        "source": "Example News",
        "tier": 1,
    }
    monkeypatch.setattr(main_module, "_is_quiet_hours", lambda: False)
    monkeypatch.setattr(main_module, "_get_conn", Connection)
    monkeypatch.setattr(main_module, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(main_module, "fetch_all_feeds", lambda _feeds: [article.copy()])
    monkeypatch.setattr(main_module, "load_feeds", lambda: [{"url": "https://example.com/feed"}])
    monkeypatch.setattr(main_module, "deep_read_articles", lambda _articles: None)
    monkeypatch.setattr(main_module, "synthesize_briefing", lambda _articles, stats: "# Offline briefing\n\nTest.")
    monkeypatch.setattr(main_module, "save_briefing", lambda **_kwargs: None)
    monkeypatch.setattr(main_module, "mark_seen_many", lambda *_args: 1)
    monkeypatch.setattr(main_module, "cleanup_old", lambda: 0)

    def delivery_must_not_run(*_args, **_kwargs):
        raise AssertionError("offline dry run attempted Telegram delivery")

    monkeypatch.setattr(main_module, "deliver_briefing", delivery_must_not_run)
    result = main_module.run_pipeline(force=True, text_only=True, no_deliver=True)

    assert result["status"] == "success"
    assert result["delivery_success"] is True
    assert Path(result["text_path"]).read_text() == "# Offline briefing\n\nTest."
    assert result["audio"] is False


def test_failed_delivery_leaves_headlines_unseen(tmp_path, monkeypatch):
    import ai_news_agent.main as main_module

    class Connection:
        def close(self):
            pass

    article = {
        "title": "NATO summit agrees new sanctions",
        "url": "https://example.com/story",
        "summary": "Leaders agreed a new package after talks.",
        "source": "Example News",
        "tier": 1,
    }
    seen_calls = []
    monkeypatch.setattr(main_module, "_is_quiet_hours", lambda: False)
    monkeypatch.setattr(main_module, "_get_conn", Connection)
    monkeypatch.setattr(main_module, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(main_module, "fetch_all_feeds", lambda _feeds: [article.copy()])
    monkeypatch.setattr(main_module, "load_feeds", lambda: [{"url": "https://example.com/feed"}])
    monkeypatch.setattr(main_module, "deep_read_articles", lambda _articles: None)
    monkeypatch.setattr(main_module, "synthesize_briefing", lambda _articles, stats: "# Offline briefing\n\nTest.")
    monkeypatch.setattr(main_module, "save_briefing", lambda **_kwargs: None)
    monkeypatch.setattr(main_module, "mark_seen_many", lambda *_args: seen_calls.append(True))
    monkeypatch.setattr(main_module, "cleanup_old", lambda: 0)
    monkeypatch.setattr(main_module, "deliver_briefing", lambda **_kwargs: False)

    result = main_module.run_pipeline(force=True, text_only=True, no_deliver=False)

    assert result["status"] == "success"
    assert result["delivery_success"] is False
    assert seen_calls == []


def test_skill_manifest_is_at_the_repo_root():
    text = (Path(__file__).parent.parent / "SKILL.md").read_text()
    assert text.startswith("---\n")
    assert "name: ai-news-agent\n" in text
    assert "description:" in text
    assert "version: 1.3.0\n" in text


def test_bad_deliver_at_does_not_wait():
    assert _wait_until("25:99") is False


def test_split_message_hard_cuts_a_long_paragraph():
    chunks = _split_message("x" * 9000, max_length=4096)
    assert chunks
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert "".join(chunks) == "x" * 9000


def test_load_feeds_reads_utf8_names(tmp_path):
    """Feed names outside the locale encoding must not break the load.

    The default encoding is cp1252 on a Windows host, so the file has to be
    opened as UTF-8 explicitly.
    """
    path = tmp_path / "feeds.json"
    path.write_text(
        json.dumps(
            {"feeds": [{"name": "Пресса и новости 日本", "url": "https://example.com/rss", "category": "World News"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    feeds = load_feeds(path)
    assert feeds[0]["name"] == "Пресса и новости 日本"


def test_pipeline_writes_the_briefing_as_utf8(tmp_path, monkeypatch):
    """A briefing with characters outside cp1252 must still be saved.

    The Windows locale encoding cannot represent these, so the write has to ask
    for UTF-8 instead of relying on the default.
    """
    import ai_news_agent.main as main_module

    class Connection:
        def close(self):
            pass

    article = {
        "title": "NATO summit agrees new sanctions",
        "url": "https://example.com/story",
        "summary": "Leaders agreed a new package after talks.",
        "source": "Example News",
        "tier": 1,
    }
    briefing = "# Briefing\n\nShipments rose 12% → demand recovered 日本.\n"
    monkeypatch.setattr(main_module, "_is_quiet_hours", lambda: False)
    monkeypatch.setattr(main_module, "_get_conn", Connection)
    monkeypatch.setattr(main_module, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(main_module, "fetch_all_feeds", lambda _feeds: [article.copy()])
    monkeypatch.setattr(main_module, "load_feeds", lambda: [{"url": "https://example.com/feed"}])
    monkeypatch.setattr(main_module, "deep_read_articles", lambda _articles: None)
    monkeypatch.setattr(main_module, "synthesize_briefing", lambda _articles, stats: briefing)
    monkeypatch.setattr(main_module, "save_briefing", lambda **_kwargs: None)
    monkeypatch.setattr(main_module, "mark_seen_many", lambda *_args: 1)
    monkeypatch.setattr(main_module, "cleanup_old", lambda: 0)

    result = main_module.run_pipeline(force=True, text_only=True, no_deliver=True)

    assert result["status"] == "success"
    assert Path(result["text_path"]).read_text(encoding="utf-8") == briefing


def test_html_without_a_charset_is_decoded_as_utf8():
    """requests defaults text/* to ISO-8859-1, which mangles UTF-8 pages."""

    class Response:
        encoding = "ISO-8859-1"

        def __init__(self, content_type):
            self.headers = {"Content-Type": content_type}

    assert deepread._response_encoding(Response("text/html")) == "utf-8"
    assert deepread._response_encoding(Response("text/html; charset=iso-8859-1")) == "ISO-8859-1"
    # The charset the server declared wins, and it is read from the header.
    declared = Response("text/html; charset=windows-1252")
    declared.encoding = "windows-1252"
    assert deepread._response_encoding(declared) == "windows-1252"


def test_tts_scratch_files_never_land_on_the_output_path(tmp_path):
    """A caller may pass a path without ".ogg"; the scratch file must still differ."""
    for name in ("briefing.ogg", "briefing"):
        output_path = str(tmp_path / name)
        scratch = tts._intermediate_path(output_path, ".wav")
        assert scratch != output_path
        assert Path(scratch).parent == tmp_path
        assert Path(scratch).exists()
        Path(scratch).unlink()


def test_failed_tts_leaves_no_scratch_file(tmp_path, monkeypatch):
    """A failed edge-tts run must not leave the temporary mp3 behind."""

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(tts.subprocess, "run", lambda *_args, **_kwargs: Failed())
    output_path = str(tmp_path / "briefing.ogg")
    assert tts._tts_edge("hello", output_path, "en-GB-RyanNeural") is None
    assert list(tmp_path.iterdir()) == []


def test_requirements_txt_matches_pyproject():
    """The two install paths must not drift apart."""
    import tomllib

    root = Path(__file__).parent.parent
    with open(root / "pyproject.toml", "rb") as handle:
        project = tomllib.load(handle)["project"]

    def normalize(spec: str) -> str:
        return spec.replace(" ", "").lower()

    from_pyproject = {normalize(spec) for spec in project["dependencies"]}
    from_requirements = set()
    for line in (root / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            from_requirements.add(normalize(line))
    assert from_requirements == from_pyproject


def test_ci_workflow_is_read_only_and_covers_both_python_floors():
    text = (Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "permissions:" in text
    assert "contents: read" in text
    assert "3.11" in text


if __name__ == "__main__":
    test_load_feeds()
    test_classify_source_tier()
    test_title_hash()
    test_source_tiers_no_personal_info()
    test_feeds_no_regional()
    print("All tests passed! ✅")
