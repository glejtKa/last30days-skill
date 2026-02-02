"""
last30days - Streamlit in Snowflake edition.

Research a topic from the last 30 days on Reddit + X, with scoring,
deduplication, and engagement enrichment.

Requirements:
  - External Access Integration for: api.openai.com, api.x.ai, www.reddit.com
  - Snowflake Secrets for OPENAI_API_KEY and XAI_API_KEY
  - See SNOWFLAKE_SETUP.md for configuration instructions.
"""

import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse

import streamlit as st

# ---------------------------------------------------------------------------
# Snowflake secret helpers
# ---------------------------------------------------------------------------

def _get_secret(name: str) -> Optional[str]:
    """Read a Snowflake secret. Returns None if unavailable."""
    try:
        import _snowflake
        return _snowflake.get_generic_secret_string(name)
    except Exception:
        return None


def _get_config() -> Dict[str, Any]:
    """Build config dict from Snowflake secrets."""
    return {
        "OPENAI_API_KEY": _get_secret("openai_api_key"),
        "XAI_API_KEY": _get_secret("xai_api_key"),
        "OPENAI_MODEL_POLICY": "auto",
        "OPENAI_MODEL_PIN": None,
        "XAI_MODEL_POLICY": "latest",
        "XAI_MODEL_PIN": None,
    }


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only, no threads)
# ---------------------------------------------------------------------------

_USER_AGENT = "last30days-skill/1.0 (Streamlit-in-Snowflake)"
_MAX_RETRIES = 3
_RETRY_DELAY = 1.0


class HTTPError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, body: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _http_request(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    json_data: Optional[Dict[str, Any]] = None,
    timeout: int = 120,
    retries: int = _MAX_RETRIES,
) -> Dict[str, Any]:
    headers = headers or {}
    headers.setdefault("User-Agent", _USER_AGENT)
    data = None
    if json_data is not None:
        data = json.dumps(json_data).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    last_error = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            body = None
            try:
                body = e.read().decode("utf-8")
            except Exception:
                pass
            last_error = HTTPError(f"HTTP {e.code}: {e.reason}", e.code, body)
            if 400 <= e.code < 500 and e.code != 429:
                raise last_error
            if attempt < retries - 1:
                time.sleep(_RETRY_DELAY * (attempt + 1))
        except urllib.error.URLError as e:
            last_error = HTTPError(f"URL Error: {e.reason}")
            if attempt < retries - 1:
                time.sleep(_RETRY_DELAY * (attempt + 1))
        except json.JSONDecodeError as e:
            raise HTTPError(f"Invalid JSON response: {e}")
        except (OSError, TimeoutError, ConnectionResetError) as e:
            last_error = HTTPError(f"Connection error: {type(e).__name__}: {e}")
            if attempt < retries - 1:
                time.sleep(_RETRY_DELAY * (attempt + 1))
    if last_error:
        raise last_error
    raise HTTPError("Request failed with no error details")


def _http_get(url: str, headers: Optional[Dict[str, str]] = None, **kw) -> Dict[str, Any]:
    return _http_request("GET", url, headers=headers, **kw)


def _http_post(url: str, json_data: Dict[str, Any], headers: Optional[Dict[str, str]] = None, **kw) -> Dict[str, Any]:
    return _http_request("POST", url, headers=headers, json_data=json_data, **kw)


def _get_reddit_json(path: str) -> Dict[str, Any]:
    if not path.startswith("/"):
        path = "/" + path
    path = path.rstrip("/")
    if not path.endswith(".json"):
        path += ".json"
    url = f"https://www.reddit.com{path}?raw_json=1"
    return _http_get(url, headers={"Accept": "application/json"})


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def _get_date_range(days: int = 30) -> Tuple[str, str]:
    today = datetime.now(timezone.utc).date()
    from_date = today - timedelta(days=days)
    return from_date.isoformat(), today.isoformat()


def _timestamp_to_date(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    except (ValueError, TypeError, OSError):
        return None


def _get_date_confidence(date_str: Optional[str], from_date: str, to_date: str) -> str:
    if not date_str:
        return "low"
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        start = datetime.strptime(from_date, "%Y-%m-%d").date()
        end = datetime.strptime(to_date, "%Y-%m-%d").date()
        if start <= dt <= end:
            return "high"
        return "low"
    except ValueError:
        return "low"


def _days_ago(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        return (datetime.now(timezone.utc).date() - dt).days
    except ValueError:
        return None


def _recency_score(date_str: Optional[str], max_days: int = 30) -> int:
    age = _days_ago(date_str)
    if age is None:
        return 0
    if age < 0:
        return 100
    if age >= max_days:
        return 0
    return int(100 * (1 - age / max_days))


# ---------------------------------------------------------------------------
# Schema (dataclasses)
# ---------------------------------------------------------------------------

@dataclass
class Engagement:
    score: Optional[int] = None
    num_comments: Optional[int] = None
    upvote_ratio: Optional[float] = None
    likes: Optional[int] = None
    reposts: Optional[int] = None
    replies: Optional[int] = None
    quotes: Optional[int] = None

    def to_dict(self) -> Optional[Dict[str, Any]]:
        d = {}
        for k in ("score", "num_comments", "upvote_ratio", "likes", "reposts", "replies", "quotes"):
            v = getattr(self, k)
            if v is not None:
                d[k] = v
        return d or None


@dataclass
class Comment:
    score: int
    date: Optional[str]
    author: str
    excerpt: str
    url: str

    def to_dict(self):
        return {"score": self.score, "date": self.date, "author": self.author, "excerpt": self.excerpt, "url": self.url}


@dataclass
class SubScores:
    relevance: int = 0
    recency: int = 0
    engagement: int = 0

    def to_dict(self):
        return {"relevance": self.relevance, "recency": self.recency, "engagement": self.engagement}


@dataclass
class RedditItem:
    id: str; title: str; url: str; subreddit: str
    date: Optional[str] = None; date_confidence: str = "low"
    engagement: Optional[Engagement] = None
    top_comments: List[Comment] = field(default_factory=list)
    comment_insights: List[str] = field(default_factory=list)
    relevance: float = 0.5; why_relevant: str = ""
    subs: SubScores = field(default_factory=SubScores); score: int = 0

    def to_dict(self):
        return {
            "id": self.id, "title": self.title, "url": self.url,
            "subreddit": self.subreddit, "date": self.date,
            "date_confidence": self.date_confidence,
            "engagement": self.engagement.to_dict() if self.engagement else None,
            "top_comments": [c.to_dict() for c in self.top_comments],
            "comment_insights": self.comment_insights,
            "relevance": self.relevance, "why_relevant": self.why_relevant,
            "subs": self.subs.to_dict(), "score": self.score,
        }


@dataclass
class XItem:
    id: str; text: str; url: str; author_handle: str
    date: Optional[str] = None; date_confidence: str = "low"
    engagement: Optional[Engagement] = None
    relevance: float = 0.5; why_relevant: str = ""
    subs: SubScores = field(default_factory=SubScores); score: int = 0

    def to_dict(self):
        return {
            "id": self.id, "text": self.text, "url": self.url,
            "author_handle": self.author_handle, "date": self.date,
            "date_confidence": self.date_confidence,
            "engagement": self.engagement.to_dict() if self.engagement else None,
            "relevance": self.relevance, "why_relevant": self.why_relevant,
            "subs": self.subs.to_dict(), "score": self.score,
        }


# ---------------------------------------------------------------------------
# Model selection
# ---------------------------------------------------------------------------

OPENAI_FALLBACK = "gpt-4o"
XAI_DEFAULT = "grok-4-1-fast"


def _select_openai_model(api_key: str) -> str:
    try:
        resp = _http_get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15,
        )
        models = resp.get("data", [])
        candidates = [
            m for m in models
            if re.match(r"^gpt-5(\.\d+)*$", m.get("id", "").lower())
            and not any(x in m.get("id", "").lower() for x in ("mini", "nano", "preview", "turbo"))
        ]
        if candidates:
            candidates.sort(
                key=lambda m: (
                    tuple(int(x) for x in re.search(r"(\d+(?:\.\d+)*)", m["id"]).group(1).split(".")),
                    m.get("created", 0),
                ),
                reverse=True,
            )
            return candidates[0]["id"]
    except Exception:
        pass
    return OPENAI_FALLBACK


def _select_xai_model() -> str:
    return XAI_DEFAULT


# ---------------------------------------------------------------------------
# OpenAI Reddit search
# ---------------------------------------------------------------------------

REDDIT_SEARCH_PROMPT = """Find Reddit discussion threads about: {topic}

STEP 1: EXTRACT THE CORE SUBJECT
Get the MAIN NOUN/PRODUCT/TOPIC:
- "best nano banana prompting practices" -> "nano banana"
- "killer features of clawdbot" -> "clawdbot"
DO NOT include "best", "top", "tips", "practices", "features" in your search.

STEP 2: SEARCH BROADLY
Search for the core subject on reddit.com.

STEP 3: INCLUDE ALL MATCHES
- Include ALL threads about the core subject
- Set date to "YYYY-MM-DD" if you can determine it, otherwise null
- DO NOT pre-filter aggressively

REQUIRED: URLs must contain "/r/" AND "/comments/"
Find {min_items}-{max_items} threads. Return MORE rather than fewer.

Return JSON:
{{
  "items": [
    {{
      "title": "Thread title",
      "url": "https://www.reddit.com/r/sub/comments/xyz/title/",
      "subreddit": "subreddit_name",
      "date": "YYYY-MM-DD or null",
      "why_relevant": "Why relevant",
      "relevance": 0.85
    }}
  ]
}}"""

DEPTH_REDDIT = {"quick": (15, 25), "default": (30, 50), "deep": (70, 100)}


def _extract_core_subject(topic: str) -> str:
    noise = {"best", "top", "how", "to", "tips", "for", "practices", "features",
             "killer", "guide", "tutorial", "recommendations", "advice",
             "prompting", "using", "with", "the", "of", "in", "on"}
    words = topic.lower().split()
    result = [w for w in words if w not in noise]
    return " ".join(result[:3]) or topic


def _search_reddit(api_key: str, model: str, topic: str, from_date: str, to_date: str, depth: str = "default"):
    mn, mx = DEPTH_REDDIT.get(depth, DEPTH_REDDIT["default"])
    timeout = 90 if depth == "quick" else 120 if depth == "default" else 180
    payload = {
        "model": model,
        "tools": [{"type": "web_search", "filters": {"allowed_domains": ["reddit.com"]}}],
        "include": ["web_search_call.action.sources"],
        "input": REDDIT_SEARCH_PROMPT.format(topic=topic, from_date=from_date, to_date=to_date, min_items=mn, max_items=mx),
    }
    return _http_post(
        "https://api.openai.com/v1/responses", payload,
        headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
    )


def _parse_reddit_response(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    if "error" in response and response["error"]:
        return []
    output_text = ""
    if "output" in response:
        output = response["output"]
        if isinstance(output, str):
            output_text = output
        elif isinstance(output, list):
            for item in output:
                if isinstance(item, dict):
                    if item.get("type") == "message":
                        for c in item.get("content", []):
                            if isinstance(c, dict) and c.get("type") == "output_text":
                                output_text = c.get("text", "")
                                break
                    elif "text" in item:
                        output_text = item["text"]
                if output_text:
                    break
    if not output_text and "choices" in response:
        for ch in response["choices"]:
            if "message" in ch:
                output_text = ch["message"].get("content", "")
                break
    if not output_text:
        return []
    m = re.search(r'\{[\s\S]*"items"[\s\S]*\}', output_text)
    if not m:
        return []
    try:
        data = json.loads(m.group())
    except json.JSONDecodeError:
        return []
    clean = []
    for i, it in enumerate(data.get("items", [])):
        if not isinstance(it, dict):
            continue
        url = it.get("url", "")
        if not url or "reddit.com" not in url:
            continue
        ci = {
            "id": f"R{i+1}", "title": str(it.get("title", "")).strip(),
            "url": url, "subreddit": str(it.get("subreddit", "")).strip().lstrip("r/"),
            "date": it.get("date"), "why_relevant": str(it.get("why_relevant", "")).strip(),
            "relevance": min(1.0, max(0.0, float(it.get("relevance", 0.5)))),
        }
        if ci["date"] and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(ci["date"])):
            ci["date"] = None
        clean.append(ci)
    return clean


# ---------------------------------------------------------------------------
# xAI X search
# ---------------------------------------------------------------------------

X_SEARCH_PROMPT = """You have access to real-time X (Twitter) data. Search for posts about: {topic}

Focus on posts from {from_date} to {to_date}. Find {min_items}-{max_items} high-quality, relevant posts.

IMPORTANT: Return ONLY valid JSON in this exact format, no other text:
{{
  "items": [
    {{
      "text": "Post text content (truncated if long)",
      "url": "https://x.com/user/status/...",
      "author_handle": "username",
      "date": "YYYY-MM-DD or null if unknown",
      "engagement": {{"likes": 100, "reposts": 25, "replies": 15, "quotes": 5}},
      "why_relevant": "Brief explanation",
      "relevance": 0.85
    }}
  ]
}}

Rules:
- relevance is 0.0 to 1.0
- date must be YYYY-MM-DD format or null
- Prefer posts with substantive content"""

DEPTH_X = {"quick": (8, 12), "default": (20, 30), "deep": (40, 60)}


def _search_x(api_key: str, model: str, topic: str, from_date: str, to_date: str, depth: str = "default"):
    mn, mx = DEPTH_X.get(depth, DEPTH_X["default"])
    timeout = 90 if depth == "quick" else 120 if depth == "default" else 180
    payload = {
        "model": model,
        "tools": [{"type": "x_search"}],
        "input": [{"role": "user", "content": X_SEARCH_PROMPT.format(
            topic=topic, from_date=from_date, to_date=to_date, min_items=mn, max_items=mx,
        )}],
    }
    return _http_post(
        "https://api.x.ai/v1/responses", payload,
        headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
    )


def _parse_x_response(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    if "error" in response and response["error"]:
        return []
    output_text = ""
    if "output" in response:
        output = response["output"]
        if isinstance(output, str):
            output_text = output
        elif isinstance(output, list):
            for item in output:
                if isinstance(item, dict):
                    if item.get("type") == "message":
                        for c in item.get("content", []):
                            if isinstance(c, dict) and c.get("type") == "output_text":
                                output_text = c.get("text", "")
                                break
                    elif "text" in item:
                        output_text = item["text"]
                if output_text:
                    break
    if not output_text and "choices" in response:
        for ch in response["choices"]:
            if "message" in ch:
                output_text = ch["message"].get("content", "")
                break
    if not output_text:
        return []
    m = re.search(r'\{[\s\S]*"items"[\s\S]*\}', output_text)
    if not m:
        return []
    try:
        data = json.loads(m.group())
    except json.JSONDecodeError:
        return []
    clean = []
    for i, it in enumerate(data.get("items", [])):
        if not isinstance(it, dict):
            continue
        url = it.get("url", "")
        if not url:
            continue
        engagement = None
        eng_raw = it.get("engagement")
        if isinstance(eng_raw, dict):
            engagement = {
                "likes": int(eng_raw.get("likes", 0)) if eng_raw.get("likes") else None,
                "reposts": int(eng_raw.get("reposts", 0)) if eng_raw.get("reposts") else None,
                "replies": int(eng_raw.get("replies", 0)) if eng_raw.get("replies") else None,
                "quotes": int(eng_raw.get("quotes", 0)) if eng_raw.get("quotes") else None,
            }
        ci = {
            "id": f"X{i+1}", "text": str(it.get("text", "")).strip()[:500],
            "url": url, "author_handle": str(it.get("author_handle", "")).strip().lstrip("@"),
            "date": it.get("date"), "engagement": engagement,
            "why_relevant": str(it.get("why_relevant", "")).strip(),
            "relevance": min(1.0, max(0.0, float(it.get("relevance", 0.5)))),
        }
        if ci["date"] and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(ci["date"])):
            ci["date"] = None
        clean.append(ci)
    return clean


# ---------------------------------------------------------------------------
# Reddit enrichment
# ---------------------------------------------------------------------------

def _enrich_reddit_item(item: Dict[str, Any]) -> Dict[str, Any]:
    url = item.get("url", "")
    try:
        parsed = urlparse(url)
        if "reddit.com" not in parsed.netloc:
            return item
        data = _get_reddit_json(parsed.path)
    except Exception:
        return item
    if not isinstance(data, list) or len(data) < 1:
        return item
    # Submission
    children = data[0].get("data", {}).get("children", [])
    if children:
        sub = children[0].get("data", {})
        item["engagement"] = {
            "score": sub.get("score"),
            "num_comments": sub.get("num_comments"),
            "upvote_ratio": sub.get("upvote_ratio"),
        }
        created = sub.get("created_utc")
        if created:
            item["date"] = _timestamp_to_date(created)
    # Comments
    comments = []
    if len(data) >= 2:
        for child in data[1].get("data", {}).get("children", []):
            if child.get("kind") != "t1":
                continue
            cd = child.get("data", {})
            if not cd.get("body"):
                continue
            comments.append({
                "score": cd.get("score", 0),
                "created_utc": cd.get("created_utc"),
                "author": cd.get("author", "[deleted]"),
                "body": cd.get("body", "")[:300],
                "permalink": cd.get("permalink"),
            })
    # Top comments
    valid = [c for c in comments if c.get("author") not in ("[deleted]", "[removed]")]
    valid.sort(key=lambda c: c.get("score", 0), reverse=True)
    top = valid[:10]
    item["top_comments"] = []
    for c in top:
        pl = c.get("permalink", "")
        item["top_comments"].append({
            "score": c.get("score", 0),
            "date": _timestamp_to_date(c.get("created_utc")),
            "author": c.get("author", ""),
            "excerpt": c.get("body", "")[:200],
            "url": f"https://reddit.com{pl}" if pl else "",
        })
    # Insights
    insights = []
    skip_re = [r"^(this|same|agreed|exactly|yep|nope|yes|no|thanks|thank you)\.?$", r"^lol|lmao|haha", r"^\[deleted\]", r"^\[removed\]"]
    for c in top[:14]:
        body = c.get("body", "").strip()
        if not body or len(body) < 30:
            continue
        if any(re.match(p, body.lower()) for p in skip_re):
            continue
        snippet = body[:150]
        if len(body) > 150:
            for idx, ch in enumerate(snippet):
                if ch in ".!?" and idx > 50:
                    snippet = snippet[:idx + 1]
                    break
            else:
                snippet = snippet.rstrip() + "..."
        insights.append(snippet)
        if len(insights) >= 7:
            break
    item["comment_insights"] = insights
    return item


# ---------------------------------------------------------------------------
# Normalize
# ---------------------------------------------------------------------------

def _normalize_reddit(items: List[Dict], from_date: str, to_date: str) -> List[RedditItem]:
    out = []
    for it in items:
        eng = None
        er = it.get("engagement")
        if isinstance(er, dict):
            eng = Engagement(score=er.get("score"), num_comments=er.get("num_comments"), upvote_ratio=er.get("upvote_ratio"))
        tc = []
        for c in it.get("top_comments", []):
            tc.append(Comment(score=c.get("score", 0), date=c.get("date"), author=c.get("author", ""), excerpt=c.get("excerpt", ""), url=c.get("url", "")))
        out.append(RedditItem(
            id=it.get("id", ""), title=it.get("title", ""), url=it.get("url", ""),
            subreddit=it.get("subreddit", ""), date=it.get("date"),
            date_confidence=_get_date_confidence(it.get("date"), from_date, to_date),
            engagement=eng, top_comments=tc, comment_insights=it.get("comment_insights", []),
            relevance=it.get("relevance", 0.5), why_relevant=it.get("why_relevant", ""),
        ))
    return out


def _normalize_x(items: List[Dict], from_date: str, to_date: str) -> List[XItem]:
    out = []
    for it in items:
        eng = None
        er = it.get("engagement")
        if isinstance(er, dict):
            eng = Engagement(likes=er.get("likes"), reposts=er.get("reposts"), replies=er.get("replies"), quotes=er.get("quotes"))
        out.append(XItem(
            id=it.get("id", ""), text=it.get("text", ""), url=it.get("url", ""),
            author_handle=it.get("author_handle", ""), date=it.get("date"),
            date_confidence=_get_date_confidence(it.get("date"), from_date, to_date),
            engagement=eng, relevance=it.get("relevance", 0.5), why_relevant=it.get("why_relevant", ""),
        ))
    return out


# ---------------------------------------------------------------------------
# Date filtering
# ---------------------------------------------------------------------------

def _filter_by_date(items, from_date: str, to_date: str):
    out = []
    for it in items:
        if it.date is None:
            out.append(it)
        elif from_date <= it.date <= to_date:
            out.append(it)
    return out


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

W_REL, W_REC, W_ENG = 0.45, 0.25, 0.30
DEFAULT_ENG = 35
UNK_ENG_PENALTY = 10


def _log1p(x):
    if x is None or x < 0:
        return 0.0
    return math.log1p(x)


def _normalize_to_100(vals):
    valid = [v for v in vals if v is not None]
    if not valid:
        return [None if v is None else 50 for v in vals]
    mn, mx = min(valid), max(valid)
    rng = mx - mn
    if rng == 0:
        return [None if v is None else 50 for v in vals]
    return [None if v is None else ((v - mn) / rng) * 100 for v in vals]


def _reddit_eng_raw(eng: Optional[Engagement]) -> Optional[float]:
    if eng is None or (eng.score is None and eng.num_comments is None):
        return None
    return 0.55 * _log1p(eng.score) + 0.40 * _log1p(eng.num_comments) + 0.05 * ((eng.upvote_ratio or 0.5) * 10)


def _x_eng_raw(eng: Optional[Engagement]) -> Optional[float]:
    if eng is None or (eng.likes is None and eng.reposts is None):
        return None
    return 0.55 * _log1p(eng.likes) + 0.25 * _log1p(eng.reposts) + 0.15 * _log1p(eng.replies) + 0.05 * _log1p(eng.quotes)


def _score_items(items, eng_fn):
    if not items:
        return items
    raws = [eng_fn(it.engagement) for it in items]
    normed = _normalize_to_100(raws)
    for i, it in enumerate(items):
        rel = int(it.relevance * 100)
        rec = _recency_score(it.date)
        eng = int(normed[i]) if normed[i] is not None else DEFAULT_ENG
        it.subs = SubScores(relevance=rel, recency=rec, engagement=eng)
        overall = W_REL * rel + W_REC * rec + W_ENG * eng
        if raws[i] is None:
            overall -= UNK_ENG_PENALTY
        if it.date_confidence == "low":
            overall -= 10
        elif it.date_confidence == "med":
            overall -= 5
        it.score = max(0, min(100, int(overall)))
    return items


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------

def _normalize_text(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _ngrams(text: str, n: int = 3) -> Set[str]:
    text = _normalize_text(text)
    if len(text) < n:
        return {text}
    return {text[i:i + n] for i in range(len(text) - n + 1)}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _dedupe(items, text_fn, threshold: float = 0.7):
    if len(items) <= 1:
        return items
    grams = [_ngrams(text_fn(it)) for it in items]
    remove = set()
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if _jaccard(grams[i], grams[j]) >= threshold:
                remove.add(j if items[i].score >= items[j].score else i)
    return [it for idx, it in enumerate(items) if idx not in remove]


# ---------------------------------------------------------------------------
# Rendering helpers for Streamlit
# ---------------------------------------------------------------------------

def _render_reddit_card(item: RedditItem):
    eng_parts = []
    if item.engagement:
        if item.engagement.score is not None:
            eng_parts.append(f"{item.engagement.score} pts")
        if item.engagement.num_comments is not None:
            eng_parts.append(f"{item.engagement.num_comments} comments")
    eng_str = " | ".join(eng_parts) if eng_parts else "no engagement data"
    date_str = item.date or "unknown date"

    st.markdown(f"**{item.id}** &mdash; r/{item.subreddit} &mdash; {date_str} &mdash; score **{item.score}**/100")
    st.markdown(f"[{item.title}]({item.url})")
    st.caption(f"{eng_str} &mdash; *{item.why_relevant}*")
    if item.comment_insights:
        with st.expander("Top comment insights"):
            for ins in item.comment_insights[:5]:
                st.markdown(f"- {ins}")


def _render_x_card(item: XItem):
    eng_parts = []
    if item.engagement:
        if item.engagement.likes is not None:
            eng_parts.append(f"{item.engagement.likes} likes")
        if item.engagement.reposts is not None:
            eng_parts.append(f"{item.engagement.reposts} reposts")
    eng_str = " | ".join(eng_parts) if eng_parts else "no engagement data"
    date_str = item.date or "unknown date"

    st.markdown(f"**{item.id}** &mdash; @{item.author_handle} &mdash; {date_str} &mdash; score **{item.score}**/100")
    st.markdown(f"> {item.text[:300]}")
    st.caption(f"[link]({item.url}) &mdash; {eng_str} &mdash; *{item.why_relevant}*")


# ---------------------------------------------------------------------------
# Main research pipeline (sequential, no threads)
# ---------------------------------------------------------------------------

def run_pipeline(topic: str, depth: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """Run the full research pipeline and return results dict."""
    from_date, to_date = _get_date_range(30)
    has_openai = bool(config.get("OPENAI_API_KEY"))
    has_xai = bool(config.get("XAI_API_KEY"))

    results: Dict[str, Any] = {
        "reddit": [], "x": [],
        "reddit_error": None, "x_error": None,
        "from_date": from_date, "to_date": to_date,
        "openai_model": None, "xai_model": None,
    }

    # --- Reddit ---
    if has_openai:
        model = _select_openai_model(config["OPENAI_API_KEY"])
        results["openai_model"] = model
        st.text("Searching Reddit...")
        try:
            raw = _search_reddit(config["OPENAI_API_KEY"], model, topic, from_date, to_date, depth)
            items = _parse_reddit_response(raw)
            # Retry with simpler query if sparse
            if len(items) < 5:
                core = _extract_core_subject(topic)
                if core.lower() != topic.lower():
                    try:
                        raw2 = _search_reddit(config["OPENAI_API_KEY"], model, core, from_date, to_date, depth)
                        items2 = _parse_reddit_response(raw2)
                        urls = {it.get("url") for it in items}
                        for it in items2:
                            if it.get("url") not in urls:
                                items.append(it)
                    except Exception:
                        pass
            # Enrich
            st.text(f"Enriching {len(items)} Reddit threads...")
            prog = st.progress(0)
            for i, it in enumerate(items):
                items[i] = _enrich_reddit_item(it)
                prog.progress((i + 1) / max(len(items), 1))
            prog.empty()
            results["reddit_raw"] = items
        except HTTPError as e:
            results["reddit_error"] = str(e)
        except Exception as e:
            results["reddit_error"] = f"{type(e).__name__}: {e}"

    # --- X ---
    if has_xai:
        model = _select_xai_model()
        results["xai_model"] = model
        st.text("Searching X...")
        try:
            raw = _search_x(config["XAI_API_KEY"], model, topic, from_date, to_date, depth)
            results["x_raw"] = _parse_x_response(raw)
        except HTTPError as e:
            results["x_error"] = str(e)
        except Exception as e:
            results["x_error"] = f"{type(e).__name__}: {e}"

    # --- Normalize, filter, score, sort, dedupe ---
    st.text("Processing results...")
    reddit_items = _normalize_reddit(results.get("reddit_raw", []), from_date, to_date)
    x_items = _normalize_x(results.get("x_raw", []), from_date, to_date)

    reddit_items = _filter_by_date(reddit_items, from_date, to_date)
    x_items = _filter_by_date(x_items, from_date, to_date)

    _score_items(reddit_items, _reddit_eng_raw)
    _score_items(x_items, _x_eng_raw)

    reddit_items.sort(key=lambda it: -it.score)
    x_items.sort(key=lambda it: -it.score)

    reddit_items = _dedupe(reddit_items, lambda it: it.title)
    x_items = _dedupe(x_items, lambda it: it.text)

    results["reddit"] = reddit_items
    results["x"] = x_items
    return results


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

st.set_page_config(page_title="last30days", page_icon="🔍", layout="wide")
st.title("last30days")
st.caption("Research any topic from the last 30 days using Reddit + X")

# Sidebar config
with st.sidebar:
    st.header("Settings")
    depth = st.selectbox("Research depth", ["quick", "default", "deep"], index=1)
    st.markdown("---")
    st.markdown("**API key status**")
    cfg = _get_config()
    st.markdown(f"- OpenAI: {'configured' if cfg.get('OPENAI_API_KEY') else 'missing'}")
    st.markdown(f"- xAI: {'configured' if cfg.get('XAI_API_KEY') else 'missing'}")
    if not cfg.get("OPENAI_API_KEY") and not cfg.get("XAI_API_KEY"):
        st.warning("No API keys found. Configure Snowflake Secrets — see SNOWFLAKE_SETUP.md.")

# Main input
topic = st.text_input("What do you want to research?", placeholder="e.g. Claude Code tips and tricks")

if st.button("Research", type="primary", disabled=not topic):
    if not cfg.get("OPENAI_API_KEY") and not cfg.get("XAI_API_KEY"):
        st.error("No API keys configured. Add Snowflake Secrets for openai_api_key and/or xai_api_key.")
    else:
        with st.spinner("Researching..."):
            results = run_pipeline(topic, depth, cfg)

        st.session_state["results"] = results
        st.session_state["topic"] = topic

# Display results
if "results" in st.session_state:
    res = st.session_state["results"]
    topic_display = st.session_state.get("topic", "")

    st.markdown(f"## Results: {topic_display}")
    st.markdown(f"**Date range:** {res['from_date']} to {res['to_date']}")

    col_info = []
    if res.get("openai_model"):
        col_info.append(f"OpenAI model: `{res['openai_model']}`")
    if res.get("xai_model"):
        col_info.append(f"xAI model: `{res['xai_model']}`")
    if col_info:
        st.caption(" | ".join(col_info))

    # Errors
    if res.get("reddit_error"):
        st.error(f"Reddit error: {res['reddit_error']}")
    if res.get("x_error"):
        st.error(f"X error: {res['x_error']}")

    # Tabs
    reddit_items = res.get("reddit", [])
    x_items = res.get("x", [])

    tab_names = []
    if reddit_items or res.get("reddit_error"):
        tab_names.append(f"Reddit ({len(reddit_items)})")
    if x_items or res.get("x_error"):
        tab_names.append(f"X ({len(x_items)})")
    tab_names.append("JSON")

    tabs = st.tabs(tab_names)
    tab_idx = 0

    if reddit_items or res.get("reddit_error"):
        with tabs[tab_idx]:
            if not reddit_items:
                st.info("No Reddit results found.")
            for it in reddit_items[:20]:
                _render_reddit_card(it)
                st.markdown("---")
        tab_idx += 1

    if x_items or res.get("x_error"):
        with tabs[tab_idx]:
            if not x_items:
                st.info("No X results found.")
            for it in x_items[:20]:
                _render_x_card(it)
                st.markdown("---")
        tab_idx += 1

    # JSON tab
    with tabs[tab_idx]:
        export = {
            "topic": topic_display,
            "from_date": res["from_date"],
            "to_date": res["to_date"],
            "reddit": [it.to_dict() for it in reddit_items],
            "x": [it.to_dict() for it in x_items],
        }
        st.json(export)
