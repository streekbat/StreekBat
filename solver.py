import html
import os
import re
from groq import Groq


def _html_to_text(raw_html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_html or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_code(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()

    blocks = re.findall(r"```[^\n]*\r?\n(.*?)```", text, re.DOTALL)
    if blocks:
        sol_blocks = [b.strip() for b in blocks if "Solution" in b]
        candidates = sol_blocks or [b.strip() for b in blocks if b.strip()]
        code = max(candidates, key=len) if candidates else ""
    else:
        code = re.sub(r"^```[^\n]*\r?\n?", "", text).strip()
        code = re.sub(r"\r?\n?```$", "", code).strip()

    code = re.split(r"\n\s*if\s+__name__\s*==", code)[0].strip()
    return code


def _is_valid_code(code: str, starter_code: str) -> bool:
    if not code or len(code) < 20:
        return False
    if "class Solution" in (starter_code or "") and "Solution" not in code:
        return False
    return True


def _call_groq(client: Groq, model: str, prompt: str) -> str:
    resp = client.chat.completions.create(
        model=model,
        temperature=0.2,
        max_tokens=8192,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are an expert competitive programmer (Codeforces Grandmaster level). "
                    "Always analyze constraints first and pick an asymptotically optimal algorithm. "
                    "Output ONLY valid, compilable LeetCode Solution class code inside one code block, "
                    "with zero explanation or driver code."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    )
    raw = resp.choices[0].message.content or ""
    return _clean_code(raw)


def _generate_with_fallback(prompt: str, starter_code: str, title: str) -> str:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise ValueError("GROQ_API_KEY missing in .env")

    client = Groq(api_key=api_key)
    primary_model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    fallback_model = os.getenv("GROQ_FALLBACK_MODEL", "llama-3.3-70b-versatile").strip()

    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)
    else:
        models_to_try.append(primary_model)

    last_code = ""
    for idx, m in enumerate(models_to_try):
        try:
            code = _call_groq(client, m, prompt)
            if _is_valid_code(code, starter_code):
                return code
            last_code = code
        except Exception:
            if idx == len(models_to_try) - 1:
                raise

    raise RuntimeError(
        f"Groq returned empty or invalid solution for '{title}' (len={len(last_code)}). Refusing to submit."
    )


def generate_styled_solution(
    title: str,
    problem_html: str,
    starter_code: str,
    lang: str,
    style_notes: str,
) -> str:
    problem_text = _html_to_text(problem_html)
    prompt = f"""
Solve this LeetCode problem in {lang}.

Title: {title}
Problem Description:
{problem_text}

Starter Code (keep exact class and method signature):
{starter_code}

Strict Rules:
- Analyze the constraints carefully and use an asymptotically optimal algorithm (avoid O(n^3) when n <= 1000; eliminate extra DP dimensions or use prefix sums/convex hull/math tricks where needed).
- Output ONLY the LeetCode class/function code matching the starter code inside a single fenced code block.
- NEVER include if __name__ == "__main__", sys.stdin, input(), print(), or test/driver code.
- Follow this personal style: {style_notes}
- Do NOT write any comments or docstrings.
- Watch for 64-bit integer overflow (use long long in C++ where appropriate).
"""
    return _generate_with_fallback(prompt, starter_code, title)


def repair_solution(
    title: str,
    problem_html: str,
    starter_code: str,
    lang: str,
    style_notes: str,
    previous_code: str,
    verdict: str,
    feedback: str,
) -> str:
    problem_text = _html_to_text(problem_html)
    tle_hint = ""
    if "Time Limit" in (verdict or ""):
        tle_hint = (
            "- CRITICAL: The previous solution hit Time Limit Exceeded. Do NOT make minor constant tweaks—"
            "redesign the algorithm or DP state to achieve a strictly lower asymptotic time complexity "
            "(for example, eliminate the subarray-count dimension by distributing future-cost contributions directly into the transition).\n"
        )

    prompt = f"""
Fix this failed LeetCode solution in {lang}.

Title: {title}
Problem Description:
{problem_text}

Starter Code (keep exact class and method signature):
{starter_code}

Previous Failed Code:
{previous_code}

Failure Verdict: {verdict}
Exact Judge Feedback:
{feedback}

Strict Rules:
{tle_hint}- Fix the root cause completely and verify edge cases and integer overflow.
- Output ONLY the corrected LeetCode class/function code inside a single fenced code block.
- NEVER include if __name__ == "__main__", sys.stdin, input(), print(), or test/driver code.
- Follow this personal style: {style_notes}
- Do NOT write any comments or docstrings.
"""
    return _generate_with_fallback(prompt, starter_code, title)
