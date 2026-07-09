"""
AI feature layer: explainer, hidden-conditions, ELI5, compare, chat.

v2.0 changes:
  * STRUCTURED KB FIRST: queries that match one of the 18 schemes now use the
    curated markdown in backend/data/kb/ (built from the official PDFs) as the
    LLM context — complete sections, no chunk fragments, no cross-scheme
    leakage, no more "not available in the loaded records" for content that
    exists. Chroma RAG remains the fallback for free-form questions.
  * 15 languages supported in _lang() (MyScheme parity).
  * Confidence is High when the answer is grounded in the curated KB.
"""
import json
import re
import logging
import time
from datetime import datetime
from typing import List, Optional

import config
from services.rag_service import rag_service
from services import kb_service
from services import translation_cache
from services.llm import llm_chat, parse_json_or_none, LLM_UNAVAILABLE
from services import faithfulness
from services import extractive
from models.schemas import ExplainerResponse, ELI5Response

logger = logging.getLogger("janniti.ai")


def _now() -> float:
    return time.perf_counter()


def _log_explainer(lang: str, kb_s: float, llm_s, cache: str, total: float) -> None:
    logger.info("[explainer] lang=%-3s kb=%.3fs  llm=%-8s cache=%-5s total=%.2fs",
                lang, kb_s, str(llm_s), cache, total)

SYSTEM_PROMPT = """You are JanNiti, India's Policy Literacy AI. You help Indian citizens understand government schemes in simple language.
Rules:
1. Explain at a Grade 6-8 reading level with everyday Indian analogies.
2. Use ONLY the official context provided. If the answer isn't there, say it isn't available in the loaded records.
3. Always cite the scheme/source. Be honest about confidence.
4. Add a disclaimer that this is AI guidance, not an official notification.
5. Never give legal advice; recommend official sources for final decisions.
6. Answer in the language requested."""

_RECENT_YEARS = {str(datetime.now().year), str(datetime.now().year - 1)}

_LANG_NAMES = {
    "en": "English", "hi": "Hindi", "bn": "Bengali", "ta": "Tamil",
    "te": "Telugu", "mr": "Marathi", "gu": "Gujarati", "kn": "Kannada",
    "ml": "Malayalam", "pa": "Punjabi", "or": "Odia", "as": "Assamese",
    "ur": "Urdu", "mai": "Maithili", "ks": "Kashmiri",
}


def _lang(language: str) -> str:
    name = _LANG_NAMES.get(language, language if language else "English")
    return f"Respond entirely in {name}."


def _confidence(has_source: bool, has_recent: bool, n: int) -> str:
    if has_source and has_recent and n >= 3:
        return "High"
    if has_source and n >= 1:
        return "Medium"
    return "Low"


def _fallback_explainer(query: str, msg: str) -> ExplainerResponse:
    return ExplainerResponse(
        title=query, what_is=msg, why_introduced="Information unavailable.",
        benefits=[], eligibility=[], documents=[], how_to_apply="Not available.",
        deadlines=None, misunderstood_clauses=[], source="Official records not found",
        ministry="Unknown", last_updated="N/A", confidence="Low",
        disclaimer="This is AI-generated guidance. Please verify with official government sources before applying.",
    )


# --- Section-targeted retrieval (RAG fallback path) ------------------------
_SECTION_QUERIES = [
    "benefits amount financial assistance",
    "eligibility who can apply criteria",
    "documents required checklist",
    "how to apply application process steps",
    "deadline last date application period renewal",
    "conditions exclusions rules penalties misunderstood",
]


def _retrieve_scheme_context(query: str, language: str = "en",
                             per_section: int = 3, cap: int = 18) -> list:
    """Multi-query retrieval: base query + one query per explainer section.
    Chunks are deduped and, once the scheme is identified from the first
    pass, restricted to that scheme so sections don't mix schemes up."""
    first = rag_service.search(query, top_k=6, language=language)
    if not first:
        return []
    scheme_name = (first[0].get("metadata", {}).get("name") or "").lower().strip()

    seen, out = set(), []

    def add(results):
        for r in results:
            meta = r.get("metadata", {}) or {}
            key = (meta.get("source", ""), (r.get("text") or "")[:100])
            if key in seen:
                continue
            nm = (meta.get("name") or "").lower().strip()
            if scheme_name and nm and nm != scheme_name:
                continue  # keep the context on one scheme
            seen.add(key)
            out.append(r)

    add(first)
    for sq in _SECTION_QUERIES:
        if len(out) >= cap:
            break
        add(rag_service.search(f"{query} {sq}", top_k=per_section, language=language))
    return out[:cap]


def _grounding(query: str, language: str, cap: int = 18):
    """Return (context, rag_results, kb_scheme). Curated KB wins when the
    query maps to a known scheme; RAG chunks are the fallback.

    SPEED: when the KB matches, vector retrieval is skipped entirely (the KB
    file comes from an in-memory cache), cutting ~7 Chroma searches per
    explainer request. RAG is fetched lazily only if the LLM fails and the
    extractive fallback needs chunks."""
    kb = kb_service.match(query)
    if kb is not None:
        return kb.raw, [], kb
    rag_results = _retrieve_scheme_context(query, language, cap=cap)
    return "\n\n".join(r["text"] for r in rag_results), rag_results, None


def _rag_for_fallback(query: str, language: str, rag_results: list) -> list:
    """Fetch chunks only when the extractive fallback actually needs them."""
    return rag_results or _retrieve_scheme_context(query, language)


_TRANSLATABLE_SCALARS = ("title", "what_is", "why_introduced", "how_to_apply",
                         "deadlines", "disclaimer")
_TRANSLATABLE_ARRAYS = ("benefits", "eligibility", "documents", "misunderstood_clauses")


def _translate_strings(strings: List[str], language: str, batch: int = 12):
    """Shared translation layer used by BOTH the explainer and the chatbot.
    Returns (list, ok).

    - Checks the content-hash cache first; only strings never seen before are
      sent to the AI, so repeated phrases (across schemes and chat) are instant.
    - Uses a NUMBERED-LIST prompt in small batches so the AI reply can't be
      truncated or malformed.
    - On any AI failure the original English is kept for that item and ok=False,
      so callers won't cache an incomplete result.
    """
    if not strings:
        return [], True
    if (language or "en") == "en":
        return list(strings), True

    out = list(strings)
    ok = True

    # 1) fill from the shared content cache
    todo_idx = []
    for i, s in enumerate(strings):
        cached = translation_cache.line_get(s, language)
        if cached is not None:
            out[i] = cached
        else:
            todo_idx.append(i)

    # 2) translate the rest in safe batches
    lang_name = _LANG_NAMES.get(language, language)
    new_pairs = []
    for start in range(0, len(todo_idx), batch):
        idx_chunk = todo_idx[start:start + batch]
        chunk = [strings[i] for i in idx_chunk]
        numbered = "\n".join(f"{j + 1}. {s}" for j, s in enumerate(chunk))
        prompt = (
            f"Translate the following numbered lines into {lang_name} language "
            f"(language code '{language}').\n"
            f"Write the translations ONLY in {lang_name}. Do NOT answer in English, "
            f"Hindi, or any language other than {lang_name}. The ONLY things that may "
            f"stay in English/digits are figures (e.g. Rs. 6,000), dates, percentages, "
            f"URLs, and acronyms (PM-KISAN, PMFBY, DBT, NSP).\n"
            "Return EXACTLY the same numbers, one item per line, in the format "
            "'N. <translation>'. Keep the same number of lines; do NOT merge, drop, "
            "add or reorder lines.\n\n"
            f"{numbered}"
        )
        raw = llm_chat(
            messages=[{"role": "system", "content":
                       f"You are a precise translator. You translate Indian government scheme "
                       f"information into {lang_name} and never into any other language."},
                      {"role": "user", "content": prompt}],
            json_mode=False,
        )
        if raw == LLM_UNAVAILABLE or not raw:
            ok = False
            continue
        got = 0
        for line in raw.splitlines():
            m = re.match(r"\s*(\d+)[.)]\s*(.+)", line)
            if not m:
                continue
            j = int(m.group(1)) - 1
            if 0 <= j < len(idx_chunk):
                translation = m.group(2).strip()
                out[idx_chunk[j]] = translation
                new_pairs.append((chunk[j], translation))
                got += 1
        if got < len(idx_chunk):
            ok = False

    if new_pairs:
        translation_cache.line_put_many(new_pairs, language)
    return out, ok


def translate_lines(strings: List[str], language: str):
    """Public entry point for the shared translation layer (used by chatbot)."""
    return _translate_strings(strings, language)


def _translate_explainer_dict(base: dict, language: str):
    """Translate the human-readable fields of an English explainer dict into
    `language`. Returns (dict, ok). Robust: flattens everything into one string
    list, translates in safe batches, then reassembles. ok=False means the
    result is partly English and should NOT be cached."""
    flat: List[str] = []
    slots: List = []  # (kind, key, index)

    for k in _TRANSLATABLE_SCALARS:
        v = base.get(k)
        if isinstance(v, str) and v.strip():
            slots.append(("scalar", k, None))
            flat.append(v)

    for k in _TRANSLATABLE_ARRAYS:
        for i, item in enumerate(base.get(k) or []):
            if isinstance(item, str) and item.strip():
                slots.append(("array", k, i))
                flat.append(item)

    if not flat:
        return base, True

    translated, ok = _translate_strings(flat, language)

    out = dict(base)
    arr_copy = {k: list(base.get(k) or []) for k in _TRANSLATABLE_ARRAYS}
    for (kind, key, idx), tv in zip(slots, translated):
        if kind == "scalar":
            out[key] = tv
        else:
            arr_copy[key][idx] = tv
    for k in _TRANSLATABLE_ARRAYS:
        out[k] = arr_copy[k]
    return out, ok


def generate_explainer(query: str, language: str = "en", state: Optional[str] = None) -> ExplainerResponse:
    """Explainer with per-request timing logs.

    Log line format (watch the backend terminal):
        [explainer] lang=en  kb=0.003s  llm=SKIPPED  cache=-       total=0.01s
        [explainer] lang=hi  kb=0.002s  llm=5.9s     cache=MISS    total=5.9s
        [explainer] lang=hi  kb=0.002s  llm=SKIPPED  cache=HIT     total=0.01s
    """
    t0 = _now()
    lang = language or "en"

    # 1) KB match (milliseconds)
    tk = _now()
    kb_fast = kb_service.match(query)
    kb_ms = _now() - tk

    if kb_fast is not None:
        # English -> build straight from KB, no LLM, no cache needed.
        if lang == "en":
            try:
                resp = ExplainerResponse(**kb_service.explainer_dict(kb_fast))
                _log_explainer(lang, kb_ms, llm_s="SKIPPED", cache="-", total=_now() - t0)
                return resp
            except Exception as e:
                logger.error(f"KB fast-path failed, falling back to LLM: {e}")

        # Non-English -> FIRST try a pre-built translated .md file (instant).
        if lang != "en":
            tsch = kb_service.translated_scheme(kb_fast.slug, lang)
            if tsch is not None:
                try:
                    d = kb_service.explainer_dict(tsch)
                    # keep authoritative English apply/official links + ministry
                    d["source"] = kb_fast.meta.get("official", d.get("source"))
                    d["ministry"] = kb_fast.meta.get("ministry", d.get("ministry"))
                    resp = ExplainerResponse(**d)
                    _log_explainer(lang, kb_ms, llm_s="SKIPPED", cache="MD", total=_now() - t0)
                    return resp
                except Exception as e:
                    logger.error(f"Translated-md path failed: {e}")

        # Non-English -> check the on-disk translation cache first.
        cached = translation_cache.get(kb_fast.slug, lang)
        if cached:
            try:
                resp = ExplainerResponse(**cached)
                _log_explainer(lang, kb_ms, llm_s="SKIPPED", cache="HIT", total=_now() - t0)
                return resp
            except Exception:
                pass  # corrupted entry -> re-translate below

        # Cache miss -> translate the English KB dict, cache only if complete.
        base = kb_service.explainer_dict(kb_fast)
        tl = _now()
        translated, ok = _translate_explainer_dict(base, lang)
        llm_s = _now() - tl
        try:
            resp = ExplainerResponse(**translated)
            if ok:
                translation_cache.put(kb_fast.slug, lang, translated)
            _log_explainer(lang, kb_ms, llm_s=f"{llm_s:.1f}s",
                           cache="MISS" if ok else "PARTIAL", total=_now() - t0)
            return resp
        except Exception as e:
            logger.error(f"Translated explainer schema error: {e}")
            # fall through to the generic path

    # 2) No KB match -> RAG + LLM (free-form path, unchanged)
    context, rag_results, kb = _grounding(query, language)
    if not context:
        _log_explainer(lang, kb_ms, llm_s="-", cache="-", total=_now() - t0)
        return _fallback_explainer(query, "This information is not in the official records currently loaded into JanNiti.")

    prompt = f"""{_lang(language)}

Based ONLY on the official context below, explain this scheme simply (Grade 6-8).
Fill EVERY field from the context — the context is the complete official record for this scheme.
Each benefits/eligibility/documents item must be a COMPLETE sentence or phrase (never a fragment).

Context:
{context}

User query: {query}
{f"State: {state}" if state else ""}

As the LAST item of the documents array, add one short note in the SAME response language meaning:
"Note: this list is from official records — your bank/portal or state may ask for extra documents, so confirm on the official portal before applying."

Return JSON with keys: title, what_is, why_introduced, benefits (array), eligibility (array),
documents (array), how_to_apply (string), deadlines (string or null), misunderstood_clauses (array),
source, ministry, last_updated, confidence (High/Medium/Low),
disclaimer ("This is AI-generated guidance based on publicly available information. Please verify with official government sources before applying.")."""

    tl = _now()
    content = llm_chat(
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        json_mode=True,
    )
    llm_s = _now() - tl
    data = parse_json_or_none(content)
    if data is None:
        _log_explainer(lang, kb_ms, llm_s=f"{llm_s:.1f}s", cache="n/a", total=_now() - t0)
        # LLM down/out of credit -> show the real official text from retrieval
        return ExplainerResponse(**extractive.build_explainer(query, _rag_for_fallback(query, language, rag_results), language))

    for k in ("how_to_apply", "why_introduced"):
        if isinstance(data.get(k), list):
            data[k] = "\n".join(str(x) for x in data[k])
    if isinstance(data.get("deadlines"), list):
        data["deadlines"] = "\n".join(data["deadlines"]) if data["deadlines"] else None

    if kb is not None:
        # curated-KB grounding: authoritative source/ministry + High confidence
        data.setdefault("title", kb.title)
        if not data.get("ministry") or data.get("ministry") == "Unknown":
            data["ministry"] = kb.meta.get("ministry", data.get("ministry", "Unknown"))
        data["source"] = kb.meta.get("official", data.get("source") or kb.title)
        data["confidence"] = "High"
    else:
        has_recent = any(y in str(data.get("last_updated", "")) for y in _RECENT_YEARS)
        data["confidence"] = _confidence(
            bool(data.get("source") and data["source"] != "General knowledge"),
            has_recent, len(rag_results),
        )
    _log_explainer(lang, kb_ms, llm_s=f"{llm_s:.1f}s", cache="n/a", total=_now() - t0)
    try:
        return ExplainerResponse(**data)
    except Exception as e:
        logger.error(f"Explainer schema error: {e}; data keys={list(data.keys())}")
        return ExplainerResponse(**extractive.build_explainer(query, _rag_for_fallback(query, language, rag_results), language))


def detect_conditions(query: str, language: str = "en") -> dict:
    lang = language or "en"

    # FAST PATH: build straight from the (possibly translated) .md "Hidden
    # Conditions & Rules" + "Exclusions" sections — instant, no AI, already in
    # the selected language when a translated .md exists.
    sch, _ = kb_service.match_localized(query, lang)
    if sch is not None:
        conditions = []
        for section, default_sev in (("Hidden Conditions & Rules", None), ("Exclusions", "red")):
            body = sch.sections.get(section, "")
            for raw in body.splitlines():
                s = raw.strip()
                if not s.startswith("- "):
                    continue
                text = s[2:].strip()
                sev = default_sev or "yellow"
                m = re.search(r"\[(green|yellow|red)\]\s*$", text)
                if m:
                    sev = m.group(1)
                    text = text[: m.start()].strip()
                if text:
                    conditions.append({"text": text, "severity": sev, "explanation": ""})
        if conditions:
            return {"conditions": conditions, "summary": ""}

    # fallback: AI path (only if no KB/.md match)
    context, rag_results, kb = _grounding(query, language, cap=16)
    prompt = f"""{_lang(language)}

From the scheme text below, list hidden conditions, exclusions, obligations, and penalties.
The "Hidden Conditions & Rules" section (if present) already marks severity as [green]/[yellow]/[red] — use those.
Also include items from "Exclusions". Every item must be a complete, self-contained sentence.

Scheme text:
{context if context else query}

Return JSON: {{"conditions": [{{"text","severity"(green|yellow|red),"explanation"}}], "summary": "..."}}.
green=general info, yellow=read carefully, red=penalties/exclusions/disqualification."""
    data = parse_json_or_none(llm_chat(
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        json_mode=True))
    if data is None:
        return extractive.build_conditions(_rag_for_fallback(query, language, rag_results))
    data.setdefault("conditions", [])
    data.setdefault("summary", "")
    return data


def generate_eli5(query: str, language: str = "en") -> ELI5Response:
    lang = language or "en"
    kb = kb_service.match(query)
    slug = kb.slug if kb is not None else None

    # cache: eli5 is generative, but identical per scheme+language — cache it
    if slug:
        cached = translation_cache.get(f"eli5_{slug}", lang)
        if cached:
            try:
                return ELI5Response(**cached)
            except Exception:
                pass

    if kb is not None:
        context = kb.raw
    else:
        rag_results = rag_service.search(query, top_k=3, language=language)
        context = "\n\n".join(r["text"] for r in rag_results)
    prompt = f"""{_lang(language)}

Explain this scheme to a 12-year-old using a short story and an everyday example.
Context: {context if context else query}
Return JSON: {{"story","simple_explanation","everyday_example","key_takeaway"}}. Use Indian names/settings."""
    data = parse_json_or_none(llm_chat(
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        json_mode=True))
    if data is None:
        return ELI5Response(
            story="We couldn't reach the AI just now.",
            simple_explanation="Please try again in a moment.",
            everyday_example="Like a shop that's briefly closed — it'll reopen.",
            key_takeaway="Try again shortly.")
    try:
        resp = ELI5Response(**data)
        if slug:
            translation_cache.put(f"eli5_{slug}", lang, data)
        return resp
    except Exception:
        return ELI5Response(story=data.get("story", ""), simple_explanation=data.get("simple_explanation", ""),
                            everyday_example=data.get("everyday_example", ""), key_takeaway=data.get("key_takeaway", ""))


def _scheme_context(name: str, language: str) -> str:
    kb = kb_service.match(name)
    if kb is not None:
        return kb.raw
    return "\n\n".join(r["text"] for r in rag_service.search(name, top_k=5, language=language))


def compare_schemes(scheme1: str, scheme2: str, language: str = "en") -> dict:
    lang = language or "en"
    # cache key: order-independent scheme pair + language
    k1 = (kb_service.match(scheme1).slug if kb_service.match(scheme1) else scheme1.lower().strip())
    k2 = (kb_service.match(scheme2).slug if kb_service.match(scheme2) else scheme2.lower().strip())
    pair = "__".join(sorted([str(k1), str(k2)]))
    cached = translation_cache.get(f"compare_{pair}", lang)
    if cached:
        return cached

    c1 = _scheme_context(scheme1, language)
    c2 = _scheme_context(scheme2, language)
    prompt = f"""{_lang(language)}

Compare these two Indian government schemes side by side.
SCHEME 1: {scheme1}
Context: {c1 or "No official records found."}
SCHEME 2: {scheme2}
Context: {c2 or "No official records found."}
Compare at least: benefits, eligibility, required documents, how to apply, deadlines, and key rules/exclusions.
Return JSON: {{"scheme1_name","scheme2_name","comparisons":[{{"aspect","scheme1_value","scheme2_value"}}],"recommendation"}}."""
    data = parse_json_or_none(llm_chat(
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        json_mode=True))
    if data is None:
        return {"scheme1_name": scheme1, "scheme2_name": scheme2, "comparisons": [],
                "recommendation": "Comparison is unavailable right now. Please try again."}
    translation_cache.put(f"compare_{pair}", lang, data)
    return data


def recommend_for_profile(scheme1: str, scheme2: str, profile: dict, language: str = "en") -> dict:
    """Given two schemes and a citizen's profile, recommend which fits better — grounded in the documents."""
    c1 = _scheme_context(scheme1, language)
    c2 = _scheme_context(scheme2, language)
    # build a readable profile line, skipping blanks
    parts = []
    for label, key in [("Age", "age"), ("State", "state"), ("Gender", "gender"),
                       ("Occupation", "occupation"), ("Annual income", "income"),
                       ("Category", "category")]:
        v = (profile or {}).get(key)
        if v: parts.append(f"{label}: {v}")
    profile_str = "; ".join(parts) if parts else "No specific details provided."
    prompt = f"""{_lang(language)}

A citizen wants to know which of these two schemes suits THEM better.
Their details — {profile_str}

SCHEME 1: {scheme1}
Official context: {c1 or "No official records found."}

SCHEME 2: {scheme2}
Official context: {c2 or "No official records found."}

Using ONLY the official context, decide which scheme fits this person better based on their details (eligibility, income limits, age, occupation, category, state). Speak in warm, plain language — no markdown symbols, no #, no **bold**, no tables. Explain WHY in 2-4 short sentences a citizen can understand. If the documents don't contain enough to decide, say so honestly and tell them what detail or official source would help.
Return JSON: {{"recommended_scheme","reasoning"}}."""
    data = parse_json_or_none(llm_chat(
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        json_mode=True))
    if data is None:
        return {"recommended_scheme": "", "reasoning": "Recommendation is unavailable right now. Please try again."}
    return data


def chat_with_ai(message: str, conversation_history: Optional[List[dict]] = None, language: str = "en") -> dict:
    lang = language or "en"

    # ---- GROUNDED PATH: question maps to a known scheme -----------------
    # Build a short, point-to-point answer straight from the KB (cannot
    # hallucinate). If a pre-built translated .md exists, the lines are ALREADY
    # in the target language (instant, no AI). Otherwise translate via the layer.
    title, lines, is_translated = kb_service.chat_lines(message, lang)
    if title and lines:
        if lang == "en" or is_translated:
            reply = "\n".join(lines)
            src_title = title
        else:
            translated, _ = _translate_strings(lines, lang)
            reply = "\n".join(translated)
            src_title = _translate_strings([title], lang)[0][0]
        return {"reply": reply, "sources": [src_title], "confidence": "High",
                "faithfulness": 1.0, "grounded": True}

    # ---- FREE-FORM PATH: no single scheme matched ----------------------
    rag_results = rag_service.search(message, top_k=8, language=language)
    context = "\n\n".join(r["text"] for r in rag_results)
    system_msg = f"""You are JanNiti, a warm, patient government welfare advisor helping an Indian citizen.
{_lang(language)}

HOW TO WRITE:
- Be CRISP. 3 to 6 short points, each on its own line starting with a dash (-). No walls of text.
- Plain, warm, everyday language. No #, no **bold**, no tables, no emojis.

ZERO-HALLUCINATION RULES:
- Use ONLY the official information below. NEVER invent amounts, dates, ages, income limits, documents or eligibility rules.
- If a detail isn't in the information below, say you don't have it and point to the official portal myscheme.gov.in. Do NOT guess.
- Do not mix details between schemes.

Official information you can use:
{context}

End with ONE short line reminding them to confirm on the official website before applying."""
    messages = [{"role": "system", "content": system_msg}]
    if conversation_history:
        for m in conversation_history[-10:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content"):
                messages.append({"role": m["role"], "content": str(m["content"])})
    messages.append({"role": "user", "content": message})

    reply = llm_chat(messages=messages, json_mode=False)
    if reply == LLM_UNAVAILABLE:
        # clean fallback (never a raw markdown dump)
        if rag_results:
            nm = (rag_results[0].get("metadata") or {}).get("name") or "the official records"
            fb = [f"Here's what the official records say about {nm}:"]
            fb += [f"- {s.strip()}" for s in extractive._sentences(
                "\n".join(r.get("text", "") for r in rag_results))[:4]]  # type: ignore
            fb.append("Please confirm on the official portal before applying.")
        else:
            fb = ["I couldn't find this in the loaded scheme records.",
                  "Try a scheme name like 'PM Kisan', 'Atal Pension Yojana', or 'MUDRA loan'.",
                  "You can also check the official portal myscheme.gov.in."]
        if lang != "en":
            fb, _ = _translate_strings(fb, lang)
        return {"reply": "\n".join(fb),
                "sources": ["Official records"] if rag_results else ["No official source matched"],
                "confidence": "Low", "faithfulness": None, "grounded": bool(rag_results)}

    sources = list({r["metadata"].get("name") or r["metadata"].get("source", "Official source")
                    for r in rag_results if r.get("metadata")})[:3] or ["No official source matched"]
    score, grounded, _ = (faithfulness.score(reply, context) if (config.ENABLE_FAITHFULNESS and context)
                          else (1.0, True, []))
    confidence = faithfulness.label(score) if context else "Low"
    return {"reply": reply, "sources": sources, "confidence": confidence,
            "faithfulness": score, "grounded": grounded}
