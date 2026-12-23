import ast
import re
from typing import Optional
from urllib.parse import quote

import requests

REQUEST_TIMEOUT = 10
HTTPS = "https" + "://"
RAW_GH_BASE = HTTPS + "raw.githubusercontent.com"
LC_BASE = HTTPS + "leetcode.com"
LC_GRAPHQL = LC_BASE + "/graphql"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

LANG_META = {
    "python3": {
        "doocs_file": "Solution.py",
        "walkccc_ext": "py",
        "lc_tag": "python3",
        "fence_tags": {"python3", "python", "py"},
    },
    "cpp": {
        "doocs_file": "Solution.cpp",
        "walkccc_ext": "cpp",
        "lc_tag": "cpp",
        "fence_tags": {"cpp", "c++", "cc"},
    },
    "java": {
        "doocs_file": "Solution.java",
        "walkccc_ext": "java",
        "lc_tag": "java",
        "fence_tags": {"java"},
    },
}

CONTROL_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "return", "sizeof",
    "class", "struct", "synchronized", "else", "do", "try",
}

BRUTE_FORCE_MARKERS = ("brute force", "bruteforce", "tle", "time limit exceeded", "naive approach")


def _strip_comments_and_strings(code: str) -> str:
    pattern = re.compile(
        r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
        re.DOTALL,
    )
    return pattern.sub("", code)


def _balanced_braces(code: str) -> bool:
    cleaned = _strip_comments_and_strings(code)
    depth = 0
    seen_open = False
    for ch in cleaned:
        if ch == "{":
            depth += 1
            seen_open = True
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return seen_open and depth == 0


def _split_top_level_params(params_str: str) -> list[str]:
    """Split Python parameter lists by top-level commas (ignores commas inside Dict[str, int], etc.)."""
    params = []
    buf = []
    depth = 0
    for ch in params_str or "":
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                params.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        params.append(tail)
    return params


def _unescape_lc_markdown(text: str) -> str:
    """Decode LeetCode Discuss literal \\n / \\t sequences without corrupting code string literals."""
    if not text or "\n" in text or "\\n" not in text:
        return text

    def _repl(m: re.Match) -> str:
        seq = m.group(0)
        if seq == "\\\\":
            return "\\"
        if seq == "\\n":
            return "\n"
        if seq == "\\t":
            return "\t"
        if seq == "\\r":
            return ""
        return seq

    return re.sub(r"\\\\|\\n|\\t|\\r", _repl, text)


def _clean_code(code: str, lang: str) -> str:
    text = (code or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_+-]*\s*\n", "", text)
        text = re.sub(r"\n```$", "", text).strip()
    if lang == "java":
        text = re.sub(r"^\s*package\s+[^;]+;\s*\n?", "", text, flags=re.M).strip()
    return text


def validate_solution_against_starter(code: str, starter_code: str, lang: str) -> tuple[bool, str]:
    """Verify external code syntactically and structurally matches today's LeetCode starter snippet."""
    cleaned = _clean_code(code, lang)
    if len(cleaned) < 25:
        return False, "code too short"

    if lang == "python3":
        try:
            tree = ast.parse(cleaned)
        except SyntaxError as err:
            return False, f"python syntax error: {err.msg}"

        starter_classes = re.findall(r"^\s*class\s+([A-Za-z_]\w*)", starter_code or "", re.M)
        starter_methods = [
            (m.group(1), _split_top_level_params(m.group(2)))
            for m in re.finditer(r"^\s*def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", starter_code or "", re.M)
        ]

        class_defs = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        for cls_name in starter_classes:
            if cls_name not in class_defs:
                return False, f"missing class {cls_name}"

        target_node = class_defs.get(starter_classes[0]) if starter_classes else tree
        fn_map = {
            n.name: n
            for n in getattr(target_node, "body", [])
            if isinstance(n, ast.FunctionDef)
        }

        for method_name, expected_params in starter_methods:
            fn = fn_map.get(method_name)
            if not fn:
                return False, f"missing method {method_name}"

            if len(fn.body) == 1:
                only = fn.body[0]
                if isinstance(only, ast.Pass):
                    return False, f"stub method {method_name}"
                if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
                    return False, f"ellipsis stub {method_name}"

            expected_arity = len(expected_params)
            total_args = len(fn.args.posonlyargs) + len(fn.args.args)
            required_args = total_args - len(fn.args.defaults)
            if fn.args.vararg is None and not (required_args <= expected_arity <= total_args):
                return False, f"arity mismatch for {method_name}: expected {expected_arity}, got {required_args}..{total_args}"

        return True, "ok"

    if lang in ("cpp", "java"):
        if lang == "cpp" and re.search(r"\bint\s+main\s*\(", cleaned):
            return False, "contains int main()"
        if lang == "java" and re.search(r"\bpublic\s+static\s+void\s+main\s*\(", cleaned):
            return False, "contains java main()"
        if not _balanced_braces(cleaned):
            return False, "unbalanced braces"

        starter_clean = _strip_comments_and_strings(starter_code or "")
        starter_classes = re.findall(r"\bclass\s+([A-Za-z_]\w*)", starter_clean)
        for cls_name in starter_classes:
            if not re.search(rf"\bclass\s+{re.escape(cls_name)}\b", cleaned):
                return False, f"missing class {cls_name}"

        starter_methods = [
            name
            for name in re.findall(r"\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?\{", starter_clean)
            if name not in CONTROL_KEYWORDS
        ]
        cleaned_no_comments = _strip_comments_and_strings(cleaned)
        for method_name in starter_methods:
            if not re.search(rf"\b{re.escape(method_name)}\s*\(", cleaned_no_comments):
                return False, f"missing method {method_name}"

        return True, "ok"

    return False, f"unsupported lang {lang}"


def _http_get_text(url: str, retries: int = 2) -> Optional[str]:
    for _ in range(max(1, retries)):
        try:
            res = requests.get(
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
            )
            if res.status_code == 200 and res.text.strip():
                return res.text
            if res.status_code == 404:
                return None
        except Exception:
            continue
    return None


def _title_variants(title: str) -> list[str]:
    base = (title or "").strip()
    sanitized = re.sub(r'[?:/*<>|"]', "", base).strip()
    variants = [base]
    if sanitized and sanitized != base:
        variants.append(sanitized)
    return variants


def fetch_from_doocs(frontend_id: str, title: str, lang: str, starter_code: str) -> Optional[dict]:
    meta = LANG_META.get(lang)
    if not meta or not frontend_id or not str(frontend_id).isdigit():
        return None

    fid = int(frontend_id)
    bucket_start = (fid // 100) * 100
    bucket = f"{bucket_start:04d}-{bucket_start + 99:04d}"
    num4 = f"{fid:04d}"

    for title_var in _title_variants(title):
        folder = quote(f"{num4}.{title_var}", safe="")
        url = f"{RAW_GH_BASE}/doocs/leetcode/main/solution/{bucket}/{folder}/{meta['doocs_file']}"
        raw = _http_get_text(url)
        if not raw:
            continue
        cleaned = _clean_code(raw, lang)
        ok, _ = validate_solution_against_starter(cleaned, starter_code, lang)
        if ok:
            return {"code": cleaned, "source": "doocs", "url": url}
    return None


def fetch_from_walkccc(frontend_id: str, title: str, lang: str, starter_code: str) -> Optional[dict]:
    meta = LANG_META.get(lang)
    if not meta or not frontend_id or not str(frontend_id).isdigit():
        return None

    fid = int(frontend_id)
    num4 = f"{fid:04d}"
    ext = meta["walkccc_ext"]

    for title_var in _title_variants(title):
        candidates = [
            f"{RAW_GH_BASE}/walkccc/LeetCode/main/solutions/{quote(f'{fid}. {title_var}', safe='')}/{fid}.{ext}",
            f"{RAW_GH_BASE}/walkccc/LeetCode/main/solutions/{quote(f'{num4}. {title_var}', safe='')}/{num4}.{ext}",
        ]
        for url in candidates:
            raw = _http_get_text(url)
            if not raw:
                continue
            cleaned = _clean_code(raw, lang)
            ok, _ = validate_solution_against_starter(cleaned, starter_code, lang)
            if ok:
                return {"code": cleaned, "source": "walkccc", "url": url}
    return None


def _extract_ranked_blocks(markdown: str, lang: str) -> list[str]:
    """Extract language-matching fenced blocks, preferring final/optimal blocks over brute-force ones."""
    text = _unescape_lc_markdown(markdown or "")
    allowed = LANG_META[lang]["fence_tags"]
    matches = list(re.finditer(r"```([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)```", text, re.DOTALL))
    preferred: list[str] = []
    fallback: list[str] = []

    for m in reversed(matches):
        fence_lang = (m.group(1) or "").strip().lower()
        body = m.group(2).strip()
        if not body:
            continue
        if fence_lang and fence_lang not in allowed:
            continue

        preceding = (text[max(0, m.start() - 220) : m.start()] or "").lower()
        is_brute = any(marker in preceding for marker in BRUTE_FORCE_MARKERS)

        if fence_lang in allowed and not is_brute:
            preferred.append(body)
        else:
            fallback.append(body)

    return preferred + fallback


def fetch_from_leetcode_community(slug: str, lang: str, starter_code: str, max_posts: int = 4) -> Optional[dict]:
    meta = LANG_META.get(lang)
    if not meta or not slug:
        return None

    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Origin": LC_BASE,
        "Referer": f"{LC_BASE}/problems/{slug}/solutions/",
    }

    list_payload = {
        "query": """
        query ugcArticleSolutionArticles(
          $questionSlug: String!,
          $orderBy: ArticleOrderByEnum,
          $tagSlugs: [String!],
          $skip: Int,
          $first: Int
        ) {
          ugcArticleSolutionArticles(
            questionSlug: $questionSlug
            orderBy: $orderBy
            tagSlugs: $tagSlugs
            skip: $skip
            first: $first
          ) {
            edges {
              node {
                topicId
                title
              }
            }
          }
        }
        """,
        "variables": {
            "questionSlug": slug,
            "orderBy": "MOST_VOTES",
            "tagSlugs": [meta["lc_tag"]],
            "skip": 0,
            "first": max_posts,
        },
    }

    try:
        res = requests.post(LC_GRAPHQL, json=list_payload, headers=headers, timeout=REQUEST_TIMEOUT)
        if res.status_code != 200:
            return None
        edges = (((res.json().get("data") or {}).get("ugcArticleSolutionArticles") or {}).get("edges") or [])
    except Exception:
        return None

    detail_query = """
    query ugcArticleSolutionArticle($topicId: ID!) {
      ugcArticleSolutionArticle(topicId: $topicId) {
        topicId
        title
        content
      }
    }
    """

    for edge in edges[:max_posts]:
        node = (edge or {}).get("node") or {}
        topic_id = node.get("topicId")
        if not topic_id:
            continue
        try:
            d_res = requests.post(
                LC_GRAPHQL,
                json={"query": detail_query, "variables": {"topicId": str(topic_id)}},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if d_res.status_code != 200:
                continue
            article = (d_res.json().get("data") or {}).get("ugcArticleSolutionArticle") or {}
            content = article.get("content") or ""
        except Exception:
            continue

        for block in _extract_ranked_blocks(content, lang):
            cleaned = _clean_code(block, lang)
            ok, _ = validate_solution_against_starter(cleaned, starter_code, lang)
            if ok:
                return {
                    "code": cleaned,
                    "source": "leetcode_community",
                    "url": f"{LC_BASE}/problems/{slug}/solutions/{topic_id}/",
                }

    return None


def fetch_public_accepted_solution(
    frontend_id: str,
    title: str,
    slug: str,
    lang: str,
    starter_code: str,
) -> Optional[dict]:
    """Tier 1 (doocs -> walkccc) then Tier 2 (LeetCode Community), validated against starter_code."""
    for fetcher in (
        lambda: fetch_from_doocs(frontend_id, title, lang, starter_code),
        lambda: fetch_from_walkccc(frontend_id, title, lang, starter_code),
        lambda: fetch_from_leetcode_community(slug, lang, starter_code),
    ):
        found = fetcher()
        if found:
            return found
    return None
