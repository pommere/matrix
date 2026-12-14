import os
import re
import glob
import json
import zlib
import shutil
import random
import tempfile
import subprocess
import streamlit as st

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGO_PATH = os.path.join(BASE_DIR, "cofo-logo.jpg")

st.set_page_config(
    page_title="PHY 10x4 Quiz & Exam Generator",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "📝",
    layout="wide",
)


# ---------------------------------------------------------------------------
# 1. Vocab Parser (Compatible with vocab.txt)
# ---------------------------------------------------------------------------
@st.cache_data
def parse_vocab_txt(text: str):
    entries = []
    current_unit = "General"
    current_day = ""
    current_day_num = None
    skip_continuations = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("#", "%")):
            if not raw_line.startswith((" ", "\t")) and "|" in stripped:
                skip_continuations = True
            continue

        if stripped.startswith("===") and stripped.endswith("==="):
            current_unit = stripped.strip("=").strip()
            skip_continuations = False
        elif stripped.startswith("---") and stripped.endswith("---"):
            current_day = stripped.strip("-").strip()
            m_day = re.match(r"Day\s+(\d+)", current_day)
            current_day_num = int(m_day.group(1)) if m_day else None
            skip_continuations = False
        elif raw_line.startswith((" ", "\t")):
            if skip_continuations or not entries:
                continue
            prev_def = entries[-1]["definition"]
            entries[-1]["definition"] = f"{prev_def}\n{stripped}" if prev_def else stripped
        elif "|" in stripped:
            skip_continuations = False
            term, definition = stripped.split("|", 1)
            entries.append(
                {
                    "unit": current_unit,
                    "day": current_day,
                    "day_num": current_day_num,
                    "term": term.strip(),
                    "definition": definition.strip(),
                    "is_summary_only": definition.strip() == "",
                }
            )
    return entries


def find_local_vocab_file():
    preferred = os.path.join(BASE_DIR, "vocab.txt")
    if os.path.exists(preferred):
        return preferred
    for path in sorted(glob.glob(os.path.join(BASE_DIR, "*.txt")) + glob.glob("*.txt")):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                sample = f.read(4000)
            if "===" in sample and "|" in sample:
                return path
        except OSError:
            pass
    return None


# ---------------------------------------------------------------------------
# 2. Definition Cleaning, Condensing & Leak Protection
# ---------------------------------------------------------------------------
LEADING_TAG_RE = re.compile(r"^\s*(?:\[([^\]]+)\]\s*:?|\(([^)]+)\)\s*:?)\s*")


def split_symbol_tag(definition: str):
    """Return (leading_tag, primary_single_line_def, full_def)."""
    lines = [ln.strip() for ln in definition.splitlines() if ln.strip()]
    first_line = lines[0] if lines else ""
    m = LEADING_TAG_RE.match(first_line)
    if not m:
        return "", first_line, definition.strip()
    tag = (m.group(1) or m.group(2) or "").strip()
    rest_first = first_line[m.end():].strip()
    rest_full = "\n".join([rest_first] + lines[1:]).strip()
    return tag, rest_first, rest_full


def strip_example_parens(text: str) -> str:
    """Safely strip '(e.g., ...)' or '(such as ...)' even with nested parens like copper(II)."""
    triggers = ("(e.g.", "(eg.", "(such as", "(for example")
    out = []
    i = 0
    n = len(text)
    while i < n:
        lower_slice = text[i:].lower()
        if any(lower_slice.startswith(t) for t in triggers):
            depth = 0
            j = i
            while j < n:
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            # Remove preceding space if any
            if out and out[-1] == " ":
                out.pop()
            i = j
            continue
        out.append(text[i])
        i += 1
    return re.sub(r"\s{2,}", " ", "".join(out)).strip()


def condense_definition(primary_def: str, max_len: int = 120) -> str:
    """Shorten a definition cleanly for concise Term -> Definition MC choices."""
    s = strip_example_parens(primary_def)
    # Trim secondary commentary after semicolon if the first clause is already substantive
    if ";" in s:
        before, _ = s.split(";", 1)
        # Only split if math $...$ signs are balanced in the first half
        if len(before.strip()) >= 35 and before.count("$") % 2 == 0:
            s = before.strip()

    s = re.sub(r"\s+([.,;:])", r"\1", s).strip()
    if s and s[-1] not in ".?!":
        s += "."
    if len(s) > max_len:
        # Try stripping trailing ", often ..." or ", which ..."
        s_short = re.sub(r",\s+(?:often|usually|typically|commonly|meaning)\b[^.]*\.$", ".", s)
        if len(s_short) <= max_len:
            return s_short
    return s


def format_term_with_tag(term: str, tag: str, include_tag: bool) -> str:
    if not include_tag or not tag:
        return term
    if "=" in tag or len(tag) > 18 or "measured in" in tag.lower():
        return term
    return f"{term} [{tag}]"


def is_likely_plural(term: str) -> bool:
    last = term.strip().split()[-1].lower()
    if last.endswith(("ss", "us", "is", "sis", "ics", "tus", "gas")):
        return False
    return last.endswith("s")


GENERIC_WORDS = {
    "force", "energy", "motion", "unit", "number", "numbers", "law", "laws",
    "principle", "theory", "model", "method", "system", "state", "mass", "wave",
    "field", "charge", "bond", "group", "rule", "rules", "effect", "process",
    "point", "value", "scale", "constant", "matter", "light", "atomic", "nuclear",
    "chemical", "electric", "magnetic", "thermal", "potential", "kinetic",
}


def stem_leaks_term(term: str, stem: str) -> bool:
    """Detect if the stem accidentally contains the target term or a giveaway word from it."""
    stem_low = stem.lower()
    term_low = term.lower()
    if term_low in stem_low:
        return True
    for word in re.findall(r"[a-z]{5,}", term_low):
        if word not in GENERIC_WORDS and re.search(rf"\b{re.escape(word)}\b", stem_low):
            return True
    return False


# ---------------------------------------------------------------------------
# 3. Smart Grammar-Aware Phrasing Engine
# ---------------------------------------------------------------------------
def smart_def_to_stem(term: str, primary_def: str, full_def: str, rng: random.Random) -> str:
    if not primary_def and "\n" in full_def:
        return f"Which key term corresponds to the following summary?\n\n{full_def}"

    body = primary_def.strip()
    body_no_dot = body[:-1] if body.endswith(".") else body
    verb = "are" if is_likely_plural(term) else "is"

    m_si = re.match(r"^The SI base unit (?:of|for)\s+([^;]+);\s*(.+)$", body_no_dot, re.IGNORECASE)
    if m_si:
        qty, rest = m_si.group(1).strip(), m_si.group(2).strip()
        return f"Which SI base unit is used for {qty} and {rest[0].lower() + rest[1:]}?"

    m_der = re.match(r"^The derived unit of\s+([^;(]+)(\([^)]+\))?;\s*(.+)$", body_no_dot, re.IGNORECASE)
    if m_der:
        qty = m_der.group(1).strip()
        rest = m_der.group(3).strip()
        return f"Which derived unit measures {qty} and {rest[0].lower() + rest[1:]}?"

    m_pref = re.match(r"^A metric prefix representing\s+(.+)$", body_no_dot, re.IGNORECASE)
    if m_pref:
        rest = m_pref.group(1).strip().replace("; ", ", ")
        return f"Which metric prefix represents {rest}?"

    m_law = re.match(
        r"^The\s+(?:[A-Za-z-]+\s+){0,3}(law|principle|rule|theory|model)\s+(?:stating|saying|defining)\s+(?:that\s+)?(.+)$",
        body_no_dot,
        re.IGNORECASE,
    )
    if m_law:
        noun, rest = m_law.group(1).lower(), m_law.group(2).strip()
        return f"Which {noun} states that {rest[0].lower() + rest[1:]}?"

    m_named_law = re.match(r"^The (Law of [^:]+):\s*(.+)$", body_no_dot)
    if m_named_law:
        rest = m_named_law.group(2).strip()
        return f"Which law states that {rest[0].lower() + rest[1:]}?"

    if re.match(r"^How\s+", body_no_dot, re.IGNORECASE):
        return f"{body_no_dot} is the definition of:"

    m_planet = re.match(r"^The (\w+ planet from the Sun)(?:[^;]*);\s*(.+)$", body_no_dot, re.IGNORECASE)
    if m_planet:
        rest = m_planet.group(2).strip()
        return f"Which world is the {m_planet.group(1).lower()}, described as {rest[0].lower() + rest[1:]}?"

    if re.match(r"^(A|An|The|Values|Zeros|Atoms|Electrons|Energy|Motion)\s+", body_no_dot):
        return rng.choice([f"{body_no_dot} {verb} known as:", f"{body_no_dot} {verb} referred to as:"])

    starts_acronym = body_no_dot.startswith(("SI ", "DNA", "RNA", "$"))
    lowered = body_no_dot if starts_acronym else (body_no_dot[0].lower() + body_no_dot[1:])
    return f"Which key term is best defined as: {lowered}?"


def smart_term_to_stem(term_display: str, rng: random.Random) -> str:
    return rng.choice(
        [
            f"Which of the following best describes **{term_display}**?",
            f"Which of the following is the correct definition of **{term_display}**?",
        ]
    )


# ---------------------------------------------------------------------------
# 4. Distractor & Question Builder
# ---------------------------------------------------------------------------
def pick_distractors(
    card,
    pool_entries,
    n_distractors: int,
    difficulty: str,
    rng: random.Random,
    require_short_defs: bool = False,
):
    current_term = card["term"]
    current_key = current_term.lower()
    current_unit = card["unit"]
    current_day = card["day"]
    word_count = len(current_term.split())
    is_multi_word = word_count > 1

    candidates = {}
    for entry in pool_entries:
        t = entry["term"]
        k = t.lower()
        if k == current_key or entry.get("is_summary_only"):
            continue
        tag, primary_def, _ = split_symbol_tag(entry["definition"])
        condensed = condense_definition(primary_def)
        if require_short_defs and (not condensed or len(condensed) > 135):
            continue

        same_unit = entry["unit"] == current_unit
        same_day = same_unit and (entry["day"] == current_day)
        if k not in candidates:
            candidates[k] = {
                "term": t,
                "tag": tag,
                "primary_def": primary_def,
                "condensed_def": condensed,
                "same_day": same_day,
                "same_unit": same_unit,
            }
        else:
            candidates[k]["same_day"] |= same_day
            candidates[k]["same_unit"] |= same_unit

    all_cands = list(candidates.values())
    same_day_list = [c for c in all_cands if c["same_day"]]
    same_unit_list = [c for c in all_cands if c["same_unit"]]
    diff_unit_list = [c for c in all_cands if not c["same_unit"]]

    if difficulty == "Easy":
        active_pool = diff_unit_list if len(diff_unit_list) >= n_distractors else all_cands
    elif difficulty == "Hard":
        if len(same_day_list) >= n_distractors:
            active_pool = same_day_list
        elif len(same_unit_list) >= n_distractors:
            active_pool = same_unit_list
        else:
            active_pool = all_cands
    else:
        active_pool = same_unit_list if len(same_unit_list) >= n_distractors else all_cands

    scored = []
    for item in active_pool:
        t_words = len(item["term"].split())
        if difficulty == "Easy":
            w = 0.4 if item["same_day"] else (0.8 if item["same_unit"] else 2.5)
        elif difficulty == "Hard":
            w = 10.0 if item["same_day"] else (2.5 if item["same_unit"] else 0.2)
            if (t_words > 1) == is_multi_word:
                w *= 2.4
            if abs(t_words - word_count) <= 1:
                w *= 1.6
        else:
            w = 6.0 if item["same_day"] else (2.0 if item["same_unit"] else 0.5)
            if (t_words > 1) == is_multi_word:
                w *= 1.8
            if abs(t_words - word_count) <= 1:
                w *= 1.3
        scored.append((rng.random() ** (1.0 / w), item))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:n_distractors]]


def build_questions(
    selected_cards,
    all_entries,
    difficulty: str,
    q_style: str,
    n_choices: int,
    smart_phrasing: bool,
    concise_choices: bool,
    seed: int,
):
    rng = random.Random(seed)
    questions = []
    last_correct_idx = None

    for idx, card in enumerate(selected_cards, start=1):
        tag, primary_def, full_def = split_symbol_tag(card["definition"])
        condensed = condense_definition(primary_def) if concise_choices else primary_def
        can_use_term_to_def = bool(condensed) and len(condensed) <= 130

        # Auto-pick format
        if q_style == "Short Answer (Blank)":
            fmt = "short"
        elif q_style == "Definition -> Term (MC)":
            fmt = "def_to_term"
        elif q_style == "Term -> Definition (MC)":
            fmt = "term_to_def" if can_use_term_to_def else "def_to_term"
        else:  # Mixed (mostly concise Def -> Term like Unit Quiz - 01)
            prob_t2d = 0.15 if difficulty == "Easy" else (0.25 if difficulty == "Medium" else 0.35)
            if can_use_term_to_def and (stem_leaks_term(card["term"], primary_def) or rng.random() < prob_t2d):
                fmt = "term_to_def"
            else:
                fmt = "def_to_term"

        if fmt == "short":
            stem_src = card["definition"].splitlines()[0] if difficulty == "Easy" else primary_def
            stem = (
                smart_def_to_stem(card["term"], stem_src, full_def, rng)
                if smart_phrasing
                else f"Identify the key term defined below:\n\n{stem_src}"
            )
            questions.append(
                {
                    "num": idx,
                    "format": "short",
                    "term": card["term"],
                    "unit": card["unit"],
                    "day": card["day"],
                    "stem": stem,
                    "choices": [],
                    "correct_index": 0,
                    "answer_text": format_term_with_tag(card["term"], tag, include_tag=True),
                }
            )
            continue

        if fmt == "def_to_term":
            distractors = pick_distractors(card, all_entries, n_choices - 1, difficulty, rng, require_short_defs=False)
            include_symbol_in_choices = difficulty != "Hard"
            stem_body = primary_def
            if concise_choices:
                stem_body = strip_example_parens(stem_body)
            if difficulty == "Easy" and tag and "=" not in tag and len(tag) <= 10:
                stem_body = f"[{tag}] {stem_body}"

            stem = (
                smart_def_to_stem(card["term"], stem_body, full_def, rng)
                if smart_phrasing
                else f"Which key term is defined as: {stem_body}"
            )
            correct_label = format_term_with_tag(card["term"], tag, include_symbol_in_choices)
            choice_items = [(correct_label, True)] + [
                (format_term_with_tag(d["term"], d["tag"], include_symbol_in_choices), False)
                for d in distractors
            ]
        else:  # term_to_def with concise definitions
            distractors = pick_distractors(
                card, all_entries, n_choices - 1, difficulty, rng, require_short_defs=concise_choices
            )
            term_display = format_term_with_tag(card["term"], tag, include_tag=(difficulty != "Hard"))
            stem = (
                smart_term_to_stem(term_display, rng)
                if smart_phrasing
                else f"Which of the following best describes **{term_display}**?"
            )
            choice_items = [(condensed, True)] + [
                (d["condensed_def"] if concise_choices else d["primary_def"], False)
                for d in distractors
            ]

        rng.shuffle(choice_items)
        correct_idx = next(i for i, (_, ok) in enumerate(choice_items) if ok)
        if last_correct_idx is not None and len(choice_items) > 1 and correct_idx == last_correct_idx:
            swap_idx = rng.choice([i for i in range(len(choice_items)) if i != last_correct_idx])
            choice_items[correct_idx], choice_items[swap_idx] = choice_items[swap_idx], choice_items[correct_idx]
            correct_idx = swap_idx

        last_correct_idx = correct_idx
        questions.append(
            {
                "num": idx,
                "format": "mc",
                "term": card["term"],
                "unit": card["unit"],
                "day": card["day"],
                "stem": stem,
                "choices": [text for text, _ in choice_items],
                "correct_index": correct_idx,
                "answer_text": choice_items[correct_idx][0],
            }
        )

    return questions


# ---------------------------------------------------------------------------
# 5. Markdown -> Safe LaTeX Converter & Crisp Local-Style PDF Builder
# ---------------------------------------------------------------------------
UNICODE_TEXT_REPLACEMENTS = {
    "—": "---",
    "–": "--",
    "’": "'",
    "‘": "`",
    "“": "``",
    "”": "''",
    "…": r"\dots{}",
    "→": r"$\rightarrow$",
    "·": r"$\cdot$",
    "×": r"$\times$",
    "±": r"$\pm$",
    "≥": r"$\ge$",
    "≤": r"$\le$",
    "≠": r"$\neq$",
    "∝": r"$\propto$",
    "°": r"$^\circ$",
    "Å": r"\r{A}",
    "Λ": r"$\Lambda$",
    "λ": r"$\lambda$",
    "μ": r"$\mu$",
    "µ": r"$\mu$",
    "σ": r"$\sigma$",
    "ν": r"$\nu$",
    "ω": r"$\omega$",
    "ϕ": r"$\phi$",
    "φ": r"$\phi$",
    "χ": r"$\chi$",
    "γ": r"$\gamma$",
    "α": r"$\alpha$",
    "β": r"$\beta$",
    "Δ": r"$\Delta$",
    "Σ": r"$\Sigma$",
    "↑": r"$\uparrow$",
    "↓": r"$\downarrow$",
    "≡": r"$\equiv$",
}


def escape_plain_text_for_latex(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", text)
    text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"\\textit{\1}", text)
    text = re.sub(r"`([^`]+?)`", r"\\texttt{\1}", text)

    out = []
    i = 0
    while i < len(text):
        m_cmd = re.match(r"\\(textbf|textit|texttt)\{", text[i:])
        if m_cmd:
            out.append(m_cmd.group(0))
            i += len(m_cmd.group(0))
            continue

        ch = text[i]
        if ch in UNICODE_TEXT_REPLACEMENTS:
            out.append(UNICODE_TEXT_REPLACEMENTS[ch])
        elif ch == "&":
            out.append(r"\&")
        elif ch == "%":
            out.append(r"\%")
        elif ch == "#":
            out.append(r"\#")
        elif ch == "_":
            out.append(r"\_")
        elif ch == "~":
            out.append(r"\textasciitilde{}")
        elif ch == "^":
            out.append(r"\textasciicircum{}")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def md_to_latex(text: str) -> str:
    lines = text.splitlines()
    rendered_blocks = []
    bullets = []

    def convert_line(line: str) -> str:
        parts = re.split(r"(\$\$.*?\$\$|\$[^\$]+?\$)", line)
        converted = []
        for part in parts:
            if part.startswith("$") and part.endswith("$"):
                safe_math = part.replace("Å", r"\text{\r{A}}").replace("µ", r"\mu ")
                converted.append(safe_math)
            else:
                converted.append(escape_plain_text_for_latex(part))
        return "".join(converted)

    for line in lines:
        m_bullet = re.match(r"^\s*-\s+(.*)$", line)
        if m_bullet:
            bullets.append(convert_line(m_bullet.group(1)))
        else:
            if bullets:
                items = "\n".join(rf"  \item {b}" for b in bullets)
                rendered_blocks.append("\\begin{itemize}\n" + items + "\n\\end{itemize}")
                bullets = []
            if line.strip():
                rendered_blocks.append(convert_line(line))

    if bullets:
        items = "\n".join(rf"  \item {b}" for b in bullets)
        rendered_blocks.append("\\begin{itemize}\n" + items + "\n\\end{itemize}")

    return "\n\n".join(rendered_blocks)


def build_latex_document(
    questions: list,
    institution: str,
    course_header: str,
    quiz_title: str,
    start_time: str,
    end_time: str,
    start_page: int,
    show_rubric: bool,
    answer_key: bool,
) -> str:
    title_suffix = " -- Answer Key" if answer_key else ""
    inst_tex = md_to_latex(institution)
    course_tex = md_to_latex(course_header)
    title_tex = md_to_latex(quiz_title + title_suffix)
    start_tex = md_to_latex(start_time)
    end_tex = md_to_latex(end_time)

    rubric_tex = ""
    if show_rubric:
        rubric_tex = r"""
\noindent Multiple Choice Questions (MCQs): \textit{Completely} filling in a single correct answer \emptybubble\emptybubble\filledbubble\emptybubble\ adds \textbf{2 points}. You may \textit{fill in} up to two answers \filledbubble\emptybubble\filledbubble\emptybubble\ to demonstrate partial knowledge, but a correct answer adds only \textbf{1 point}. \textit{Filling} in an incorrect answer results in \textbf{0 points}. \textit{Filling} in more than two answers \filledbubble\filledbubble\filledbubble\emptybubble\ results in \textbf{0 points}.
"""

    q_blocks = []
    letters = ["A", "B", "C", "D", "E"]
    for q in questions:
        stem_tex = md_to_latex(q["stem"])
        if q["format"] == "mc":
            choice_rows = []
            for i, choice_text in enumerate(q["choices"]):
                lbl = letters[i]
                bubble = r"\filledbubble" if (answer_key and i == q["correct_index"]) else r"\emptybubble"
                c_tex = md_to_latex(choice_text)
                choice_rows.append(rf"      {bubble} & ({lbl}) & {c_tex} \\")
            choices_block = (
                "  \\par\\vspace{0.30em plus 0.12em minus 0.10em}\n"
                "  \\hspace*{0.18in}\\begin{tabular}{@{}c@{\\hspace{1.05em}}l@{\\hspace{0.45em}}p{5.20in}@{}}\n"
                + "\n".join(choice_rows)
                + "\n  \\end{tabular}\n"
            )
        else:
            if answer_key:
                ans_tex = md_to_latex(q["answer_text"])
                choices_block = (
                    rf"  \par\vspace{{0.35em plus 0.10em minus 0.08em}}\hspace*{{0.18in}}\textbf{{Answer:}} {ans_tex}"
                    + "\n"
                )
            else:
                choices_block = (
                    "  \\par\\vspace{0.55em plus 0.15em minus 0.10em}\n"
                    "  \\hspace*{0.18in}\\textbf{Answer:} \\rule{4.6in}{0.4pt}\n"
                )

        q_block = (
            "\\noindent\\begin{minipage}{\\textwidth}\n"
            f"\\begin{{qitem}}{{{q['num']}}}\n"
            + stem_tex
            + "\n"
            + choices_block
            + "\\end{qitem}\n"
            "\\end{minipage}"
        )
        q_blocks.append(q_block)

    questions_body = "\n\\par\\vspace{0.80em plus 2.0em minus 0.32em}\n".join(q_blocks)

    return rf"""\documentclass[11pt,letterpaper]{{article}}
\usepackage[utf8]{{inputenc}}
\usepackage[T1]{{fontenc}}
\usepackage{{lmodern}}
\usepackage{{microtype}}
\usepackage{{amsmath,amssymb}}
\usepackage[nointegrals]{{wasysym}}
\usepackage{{geometry}}
\usepackage{{fancyhdr}}

\geometry{{letterpaper, top=0.80in, bottom=0.80in, left=0.85in, right=0.85in, headheight=15pt, headsep=18pt}}

\newcommand{{\emptybubble}}{{\raisebox{{-0.12ex}}{{\Circle}}}}
\newcommand{{\filledbubble}}{{\raisebox{{-0.12ex}}{{\CIRCLE}}}}

\newenvironment{{qitem}}[1]{{%
  \begin{{list}}{{}}{{%
    \setlength{{\leftmargin}}{{0.56in}}%
    \setlength{{\labelwidth}}{{0.46in}}%
    \setlength{{\labelsep}}{{0.10in}}%
    \setlength{{\topsep}}{{0pt}}%
    \setlength{{\partopsep}}{{0pt}}%
    \setlength{{\itemsep}}{{0pt}}%
    \setlength{{\parsep}}{{0.2em}}%
  }}%
  \item[\textbf{{Q. #1}}\hfill]%
}}{{%
  \end{{list}}%
}}

\pagestyle{{fancy}}
\fancyhf{{}}
\fancyhead[L]{{{inst_tex}}}
\fancyhead[R]{{{course_tex}}}
\fancyfoot[R]{{\thepage}}
\renewcommand{{\headrulewidth}}{{0.4pt}}
\renewcommand{{\footrulewidth}}{{0pt}}

\setlength{{\parindent}}{{0pt}}
\setlength{{\parskip}}{{0pt}}
\renewcommand{{\arraystretch}}{{1.14}}
\flushbottom
\setcounter{{page}}{{{start_page}}}

\begin{{document}}

\begin{{center}}
{{\LARGE\bfseries {title_tex}}}\\[0.75em]
\textbf{{NAME:}} \rule{{2.1in}}{{0.4pt}} \qquad \textbf{{STUDENT ID:}} \rule{{2.1in}}{{0.4pt}}\\[0.55em]
\textbf{{Start Time:}} {start_tex} \qquad \textbf{{End Time:}} {end_tex}
\end{{center}}

\vspace{{0.20em plus 0.10em minus 0.08em}}
{rubric_tex}
\vspace{{0.25em plus 0.10em minus 0.08em}}
\noindent\rule{{\linewidth}}{{0.4pt}}
\vspace{{0.55em plus 0.35em minus 0.15em}}

{questions_body}

\end{{document}}
"""


def compile_latex_to_pdf(tex_source: str):
    pdflatex_bin = shutil.which("pdflatex")
    if not pdflatex_bin:
        return None, "pdflatex is not installed in this environment. You can still download the .tex file."

    with tempfile.TemporaryDirectory() as tmpdir:
        tex_path = os.path.join(tmpdir, "quiz.tex")
        with open(tex_path, "w", encoding="utf-8") as f:
            f.write(tex_source)

        proc = subprocess.run(
            [pdflatex_bin, "-interaction=nonstopmode", "-halt-on-error", "quiz.tex"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        pdf_path = os.path.join(tmpdir, "quiz.pdf")
        if proc.returncode != 0 or not os.path.exists(pdf_path):
            log_tail = "\n".join(proc.stdout.splitlines()[-25:])
            return None, f"LaTeX compilation failed:\n{log_tail}"

        with open(pdf_path, "rb") as f:
            return f.read(), None


# ---------------------------------------------------------------------------
# 6. Streamlit UI
# ---------------------------------------------------------------------------
st.title("📝 PHY 10x4 Printable Quiz & Exam Generator")
st.caption("Zero API keys required: smart grammar-aware phrasing, concise choices, and crisp Type 1 LaTeX PDFs.")

local_file = find_local_vocab_file()
txt_content = None
if local_file:
    with open(local_file, "r", encoding="utf-8") as f:
        txt_content = f.read()
else:
    uploaded = st.file_uploader("Upload `vocab.txt`", type=["txt"])
    if uploaded is not None:
        txt_content = uploaded.read().decode("utf-8")

if not txt_content:
    st.info("Place `vocab.txt` in the repo root (or upload it above) to begin.")
    st.stop()

all_entries = parse_vocab_txt(txt_content)
unit_names = list(dict.fromkeys(e["unit"] for e in all_entries))
day_map = {}
for e in all_entries:
    if e.get("day_num") is not None and e["day_num"] not in day_map:
        day_map[e["day_num"]] = e["day"]
available_days = list(day_map.keys())

with st.sidebar:
    st.header("1. Header & Layout")
    institution = st.text_input("Left Header", "College of the Ozarks")
    course_header = st.text_input("Right Header", "PHY 10x4 – Quiz / Exam")
    quiz_title = st.text_input("Quiz / Exam Title", "Unit Quiz - 01")
    c1, c2 = st.columns(2)
    start_time = c1.text_input("Start Time", "8:00 AM")
    end_time = c2.text_input("End Time", "8:20 AM")
    start_page = st.number_input("Starting Page #", min_value=1, value=1, step=1)
    show_rubric = st.checkbox("Include partial-credit bubble rubric", value=True)

    st.divider()
    st.header("2. Scope, Length & Difficulty")
    scope_mode = st.radio("Scope", ["All (Units 1–5)", "By Unit", "By Day(s)"])
    selected_units = unit_names
    selected_days = set(available_days)

    if scope_mode == "By Unit":
        selected_units = st.multiselect("Units", options=unit_names, default=[unit_names[0]])
    elif scope_mode == "By Day(s)" and available_days:
        start_d, end_d = st.select_slider(
            "Day Range",
            options=available_days,
            value=(available_days[0], available_days[min(4, len(available_days) - 1)]),
            format_func=lambda d: f"Day {d}",
        )
        selected_days = {d for d in available_days if start_d <= d <= end_d}

    dedup = st.checkbox("Deduplicate repeated terms", value=True)
    exclude_summary_lists = st.checkbox(
        "Skip multi-bullet summary cards",
        value=True,
        help="Skips entries like 'The Laws of Thermodynamics' or 'Heat Transfer Methods' whose bullet lists can spoil the answer.",
    )
    balance_days = st.checkbox("Balance questions evenly across days", value=True)

    filtered_deck = []
    seen = set()
    for e in all_entries:
        if exclude_summary_lists and e.get("is_summary_only"):
            continue
        if scope_mode == "By Day(s)" and e.get("day_num") not in selected_days:
            continue
        if scope_mode != "By Day(s)" and e["unit"] not in selected_units:
            continue
        k = e["term"].lower()
        if dedup and k in seen:
            continue
        seen.add(k)
        filtered_deck.append(e)

    if not filtered_deck:
        st.error("No terms match the selected filter.")
        st.stop()

    max_q = len(filtered_deck)
    num_questions = st.slider("Number of Questions", 1, max_q, min(15, max_q))
    difficulty = st.select_slider("Difficulty", options=["Easy", "Medium", "Hard"], value="Medium")
    q_style = st.selectbox(
        "Question Format",
        ["Mixed", "Definition -> Term (MC)", "Term -> Definition (MC)", "Short Answer (Blank)"],
    )
    n_choices = st.radio("Choices per MC Question", [3, 4, 5], index=1, horizontal=True)
    smart_phrasing = st.toggle("Smart Phrasing Rewrite", value=True)
    concise_choices = st.toggle(
        "Keep Choices Concise",
        value=True,
        help="Strips (e.g., ...) bloat and secondary semicolon clauses so choices stay short and scannable.",
    )
    form_label = st.text_input("Form / Seed Label", "Form A", help="Use Form B, Form C, etc. for alternate shuffled versions.")
    seed = zlib.crc32(form_label.encode("utf-8"))


def sample_cards(deck, count: int, balanced: bool, seed_val: int):
    rng = random.Random(seed_val)
    if not balanced:
        chosen = list(deck)
        rng.shuffle(chosen)
        return chosen[:count]

    by_day = {}
    for card in deck:
        by_day.setdefault(card["day"] or card["unit"], []).append(card)
    buckets = list(by_day.values())
    for b in buckets:
        rng.shuffle(b)
    rng.shuffle(buckets)

    picked = []
    while len(picked) < count and any(buckets):
        for b in buckets:
            if b and len(picked) < count:
                picked.append(b.pop())
    return picked


gen_key = (
    scope_mode,
    tuple(sorted(selected_days)) if scope_mode == "By Day(s)" else tuple(selected_units),
    dedup,
    exclude_summary_lists,
    balance_days,
    num_questions,
    difficulty,
    q_style,
    n_choices,
    smart_phrasing,
    concise_choices,
    seed,
)

if st.session_state.get("gen_key") != gen_key:
    chosen_cards = sample_cards(filtered_deck, num_questions, balance_days, seed)
    st.session_state.questions = build_questions(
        chosen_cards, all_entries, difficulty, q_style, n_choices, smart_phrasing, concise_choices, seed
    )
    st.session_state.gen_key = gen_key
    st.session_state.manual_bump = 0

if st.button("🎲 Reshuffle Questions & Distractors"):
    st.session_state.manual_bump = st.session_state.get("manual_bump", 0) + 1
    bump_seed = seed + st.session_state.manual_bump
    chosen_cards = sample_cards(filtered_deck, num_questions, balance_days, bump_seed)
    st.session_state.questions = build_questions(
        chosen_cards, all_entries, difficulty, q_style, n_choices, smart_phrasing, concise_choices, bump_seed
    )
    st.rerun()

# ---------------------------------------------------------------------------
# 7. Optional Free Web-Chat Polish (Copy/Paste JSON - No API Key)
# ---------------------------------------------------------------------------
with st.expander("✨ Optional: Polish Stems via Any Free Web AI Chat (No API Key Needed)"):
    export_payload = [
        {
            "num": q["num"],
            "term": q["term"],
            "stem": q["stem"],
            "choices": q["choices"],
            "correct_index": q["correct_index"],
        }
        for q in st.session_state.questions
    ]
    prompt_text = (
        "Rewrite ONLY the 'stem' (and shorten/grammar-align 'choices' without changing their order or meaning) "
        "for this university physics quiz. Keep all $...$ LaTeX math untouched, never leak 'term' in definition-to-term stems, "
        "and return ONLY valid JSON in the exact same list structure:\n\n"
        + json.dumps(export_payload, indent=2, ensure_ascii=False)
    )
    st.code(prompt_text, language="json")
    pasted_json = st.text_area("Paste returned JSON here to apply:", height=140)
    if st.button("Apply Pasted JSON"):
        try:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", pasted_json.strip())
            parsed = json.loads(cleaned)
            by_num = {item["num"]: item for item in parsed}
            for q in st.session_state.questions:
                if q["num"] in by_num:
                    item = by_num[q["num"]]
                    if item.get("stem"):
                        q["stem"] = item["stem"].strip()
                    if q["format"] == "mc" and len(item.get("choices", [])) == len(q["choices"]):
                        q["choices"] = [c.strip() for c in item["choices"]]
                        q["answer_text"] = q["choices"][q["correct_index"]]
            st.success("Applied polished questions! Preview updated below.")
            st.rerun()
        except Exception as ex:
            st.error(f"Could not parse JSON: {ex}")

# ---------------------------------------------------------------------------
# 8. Editable Preview & PDF Export
# ---------------------------------------------------------------------------
st.subheader(f"Preview & Fine-Tune ({len(st.session_state.questions)} Questions)")
letters = ["A", "B", "C", "D", "E"]
bump_tag = st.session_state.get("manual_bump", 0)

for idx, q in enumerate(st.session_state.questions):
    with st.expander(f"Q. {q['num']} — {q['term']} ({q['day'] or q['unit']})", expanded=(idx < 2)):
        q["stem"] = st.text_area("Question Stem", value=q["stem"], key=f"stem_{q['num']}_{gen_key}_{bump_tag}")
        if q["format"] == "mc":
            for c_i, c_val in enumerate(q["choices"]):
                prefix = "✅ " if c_i == q["correct_index"] else ""
                q["choices"][c_i] = st.text_input(
                    f"{prefix}Choice ({letters[c_i]})",
                    value=c_val,
                    key=f"choice_{q['num']}_{c_i}_{gen_key}_{bump_tag}",
                )

st.divider()
st.subheader("Compile & Download")

student_tex = build_latex_document(
    st.session_state.questions,
    institution,
    course_header,
    quiz_title,
    start_time,
    end_time,
    int(start_page),
    show_rubric,
    answer_key=False,
)
key_tex = build_latex_document(
    st.session_state.questions,
    institution,
    course_header,
    quiz_title,
    start_time,
    end_time,
    int(start_page),
    show_rubric,
    answer_key=True,
)

if st.button("📄 Compile Student PDF & Answer Key PDF", type="primary", use_container_width=True):
    with st.spinner("Running pdflatex..."):
        s_pdf, s_err = compile_latex_to_pdf(student_tex)
        k_pdf, k_err = compile_latex_to_pdf(key_tex)
        st.session_state.student_pdf = s_pdf
        st.session_state.key_pdf = k_pdf
        st.session_state.pdf_err = s_err or k_err

if st.session_state.get("pdf_err"):
    st.warning(st.session_state["pdf_err"])

safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", quiz_title).strip("_") or "quiz"
d1, d2, d3, d4 = st.columns(4)

with d1:
    if st.session_state.get("student_pdf"):
        st.download_button(
            "⬇️ Student Quiz (.pdf)",
            data=st.session_state["student_pdf"],
            file_name=f"{safe_slug}.pdf",
            mime="application/pdf",
            use_container_width=True,
        )
with d2:
    if st.session_state.get("key_pdf"):
        st.download_button(
            "⬇️ Answer Key (.pdf)",
            data=st.session_state["key_pdf"],
            file_name=f"{safe_slug}_KEY.pdf",
            mime="application/pdf",
            use_container_width=True,
        )
with d3:
    st.download_button(
        "⬇️ Student LaTeX (.tex)",
        data=student_tex,
        file_name=f"{safe_slug}.tex",
        mime="text/plain",
        use_container_width=True,
    )
with d4:
    st.download_button(
        "⬇️ Key LaTeX (.tex)",
        data=key_tex,
        file_name=f"{safe_slug}_KEY.tex",
        mime="text/plain",
        use_container_width=True,
    )