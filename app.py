import os
import re
import glob
import math
import zlib
import shutil
import random
import tempfile
import importlib.util
import subprocess
import streamlit as st

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DECKS_DIR = os.path.join(BASE_DIR, "decks")
LOGO_PATH = os.path.join(BASE_DIR, "cofo-logo.jpg")
HAS_ST_PDF = hasattr(st, "pdf") and importlib.util.find_spec("streamlit_pdf") is not None

st.set_page_config(
    page_title="Lexicon Quiz & Exam Generator",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "📝",
    layout="wide",
)


# ---------------------------------------------------------------------------
# 1. Agnostic Deck Discovery & Parser (decks/*.txt)
# ---------------------------------------------------------------------------
def extract_deck_metadata(text: str, fallback_title: str) -> dict:
    meta = {
        "title": fallback_title,
        "course": "Course – Quiz / Exam",
        "institution": "Institution Name",
    }
    for raw_line in text.splitlines()[:25]:
        m = re.match(r"^#\s*(Title|Course|Institution)\s*:\s*(.+)$", raw_line.strip(), re.IGNORECASE)
        if m:
            meta[m.group(1).lower()] = m.group(2).strip()
    return meta


def discover_decks() -> dict:
    """Return {display_label: file_path} for valid decks in decks/ (or root fallback)."""
    candidates = []
    if os.path.isdir(DECKS_DIR):
        candidates.extend(sorted(glob.glob(os.path.join(DECKS_DIR, "*.txt"))))
    for p in sorted(glob.glob(os.path.join(BASE_DIR, "*.txt"))):
        if os.path.basename(p).lower() not in {"requirements.txt", "packages.txt"}:
            candidates.append(p)

    decks = {}
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                sample = f.read(4000)
            if "===" in sample and "|" in sample:
                stem_name = os.path.splitext(os.path.basename(path))[0].replace("_", " ").replace("-", " ").title()
                meta = extract_deck_metadata(sample, stem_name)
                label = meta["title"]
                if label in decks:
                    label = f"{label} ({os.path.basename(path)})"
                decks[label] = path
        except OSError:
            pass
    return decks


@st.cache_data
def parse_deck_txt(text: str):
    entries = []
    current_unit = "General"
    current_topic = ""

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("#", "%")):
            continue
        if stripped.startswith("===") and stripped.endswith("==="):
            current_unit = stripped.strip("=").strip()
        elif stripped.startswith("---") and stripped.endswith("---"):
            current_topic = stripped.strip("-").strip()
        elif "|" in stripped:
            term, definition = stripped.split("|", 1)
            term, definition = term.strip(), definition.strip()
            if term and definition:
                entries.append(
                    {
                        "unit": current_unit,
                        "topic": current_topic,
                        "term": term,
                        "definition": definition,
                    }
                )
    return entries


# ---------------------------------------------------------------------------
# 2. Subject-Agnostic Phrasing & Distractor Engine
# ---------------------------------------------------------------------------
LEADING_TAG_RE = re.compile(r"^\s*(?:\[([^\]]+)\]\s*:?|\(([^)]+)\)\s*:?)\s*")

GENERIC_WORDS = {
    "force", "energy", "motion", "unit", "number", "numbers", "law", "laws",
    "principle", "theory", "model", "method", "system", "state", "mass", "wave",
    "field", "charge", "bond", "group", "rule", "rules", "effect", "process",
    "point", "value", "scale", "constant", "matter", "light", "order", "event",
}


def split_symbol_tag(definition: str):
    m = LEADING_TAG_RE.match(definition)
    if not m:
        return "", definition.strip()
    tag = (m.group(1) or m.group(2) or "").strip()
    return tag, definition[m.end():].strip()


def format_term_with_tag(term: str, tag: str, include_tag: bool) -> str:
    if not include_tag or not tag:
        return term
    if "=" in tag or len(tag) > 16 or "measured in" in tag.lower():
        return term
    return f"{term} [{tag}]"


def is_likely_plural(term: str) -> bool:
    last = term.strip().split()[-1].lower()
    if last.endswith(("ss", "us", "is", "sis", "ics", "tus", "gas")):
        return False
    return last.endswith("s")


def stem_leaks_term(term: str, stem: str) -> bool:
    stem_low = stem.lower()
    term_low = term.lower()
    if term_low in stem_low:
        return True
    for word in re.findall(r"[a-z]{5,}", term_low):
        if word not in GENERIC_WORDS and re.search(rf"\b{re.escape(word)}\b", stem_low):
            return True
    return False


def smart_def_to_stem(term: str, clean_def: str, rng: random.Random) -> str:
    body = clean_def.strip()
    body_no_dot = body[:-1] if body.endswith(".") else body
    verb = "are" if is_likely_plural(term) else "is"

    m_si = re.match(r"^The SI base unit (?:of|for)\s+([^;]+);\s*(.+)$", body_no_dot, re.IGNORECASE)
    if m_si:
        qty, rest = m_si.group(1).strip(), m_si.group(2).strip()
        return f"Which SI base unit is used for {qty} and {rest[0].lower() + rest[1:]}?"

    m_pref = re.match(r"^A metric prefix (?:meaning|representing)\s+(.+)$", body_no_dot, re.IGNORECASE)
    if m_pref:
        return f"Which metric prefix represents {m_pref.group(1).strip()}?"

    m_rule = re.match(
        r"^The\s+(?:[A-Za-z-]+\s+){0,3}(law|principle|rule|theory|model|theorem|doctrine|treaty)\s+"
        r"(?:stating|saying|defining|that)\s+(?:that\s+)?(.+)$",
        body_no_dot,
        re.IGNORECASE,
    )
    if m_rule:
        noun, rest = m_rule.group(1).lower(), m_rule.group(2).strip()
        return f"Which {noun} states that {rest[0].lower() + rest[1:]}?"

    m_named = re.match(r"^The (Law of [^:]+):\s*(.+)$", body_no_dot)
    if m_named:
        rest = m_named.group(2).strip()
        return f"Which law states that {rest[0].lower() + rest[1:]}?"

    if re.match(r"^How\s+", body_no_dot, re.IGNORECASE):
        return f"{body_no_dot} is the definition of:"

    if re.match(r"^(A|An|The|Values|Zeros|Atoms|Electrons|Energy|Motion)\s+", body_no_dot):
        return rng.choice([f"{body_no_dot} {verb} known as:", f"{body_no_dot} {verb} referred to as:"])

    starts_upper = body_no_dot.startswith(("SI ", "DNA", "RNA", "$"))
    lowered = body_no_dot if starts_upper else (body_no_dot[0].lower() + body_no_dot[1:])
    return f"Which key term is best defined as: {lowered}?"


def smart_term_to_stem(term_display: str, rng: random.Random) -> str:
    return rng.choice(
        [
            f"Which of the following best describes **{term_display}**?",
            f"Which of the following is the correct definition of **{term_display}**?",
        ]
    )


def pick_distractors(card, pool_entries, n_distractors: int, difficulty: str, rng: random.Random):
    current_key = card["term"].lower()
    current_unit = card["unit"]
    current_topic = card["topic"]
    word_count = len(card["term"].split())
    is_multi_word = word_count > 1

    candidates = {}
    for entry in pool_entries:
        t = entry["term"]
        k = t.lower()
        if k == current_key:
            continue
        tag, clean_def = split_symbol_tag(entry["definition"])
        same_unit = entry["unit"] == current_unit
        same_topic = same_unit and (entry["topic"] == current_topic)
        if k not in candidates:
            candidates[k] = {
                "term": t,
                "tag": tag,
                "clean_def": clean_def,
                "same_topic": same_topic,
                "same_unit": same_unit,
            }
        else:
            candidates[k]["same_topic"] |= same_topic
            candidates[k]["same_unit"] |= same_unit

    all_cands = list(candidates.values())
    same_topic_list = [c for c in all_cands if c["same_topic"]]
    same_unit_list = [c for c in all_cands if c["same_unit"]]
    diff_unit_list = [c for c in all_cands if not c["same_unit"]]

    if difficulty == "Easy":
        active_pool = diff_unit_list if len(diff_unit_list) >= n_distractors else all_cands
    elif difficulty == "Hard":
        if len(same_topic_list) >= n_distractors:
            active_pool = same_topic_list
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
            w = 0.4 if item["same_topic"] else (0.8 if item["same_unit"] else 2.5)
        elif difficulty == "Hard":
            w = 10.0 if item["same_topic"] else (2.5 if item["same_unit"] else 0.2)
            if (t_words > 1) == is_multi_word:
                w *= 2.4
            if abs(t_words - word_count) <= 1:
                w *= 1.6
        else:
            w = 6.0 if item["same_topic"] else (2.0 if item["same_unit"] else 0.5)
            if (t_words > 1) == is_multi_word:
                w *= 1.8
            if abs(t_words - word_count) <= 1:
                w *= 1.3
        scored.append((rng.random() ** (1.0 / w), item))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:n_distractors]]


def build_questions(selected_cards, all_entries, difficulty: str, q_style: str, n_choices: int, smart_phrasing: bool, seed: int):
    rng = random.Random(seed)
    questions = []
    last_correct_idx = None

    for idx, card in enumerate(selected_cards, start=1):
        tag, clean_def = split_symbol_tag(card["definition"])

        if q_style == "Short Answer (Blank)":
            fmt = "short"
        elif q_style == "Definition -> Term (MC)":
            fmt = "def_to_term"
        elif q_style == "Term -> Definition (MC)":
            fmt = "term_to_def"
        else:
            prob_t2d = 0.15 if difficulty == "Easy" else (0.25 if difficulty == "Medium" else 0.35)
            fmt = "term_to_def" if (stem_leaks_term(card["term"], clean_def) or rng.random() < prob_t2d) else "def_to_term"

        if fmt == "short":
            stem_src = card["definition"] if difficulty == "Easy" else clean_def
            stem = smart_def_to_stem(card["term"], stem_src, rng) if smart_phrasing else stem_src
            questions.append(
                {
                    "num": idx,
                    "format": "short",
                    "term": card["term"],
                    "unit": card["unit"],
                    "topic": card["topic"],
                    "stem": stem,
                    "choices": [],
                    "correct_index": 0,
                    "answer_text": format_term_with_tag(card["term"], tag, include_tag=True),
                }
            )
            continue

        distractors = pick_distractors(card, all_entries, n_choices - 1, difficulty, rng)

        if fmt == "def_to_term":
            include_symbol = difficulty != "Hard"
            stem_body = f"[{tag}] {clean_def}" if (difficulty == "Easy" and tag and "=" not in tag and len(tag) <= 10) else clean_def
            stem = smart_def_to_stem(card["term"], stem_body, rng) if smart_phrasing else f"Which key term is defined as: {stem_body}"
            choice_items = [(format_term_with_tag(card["term"], tag, include_symbol), True)] + [
                (format_term_with_tag(d["term"], d["tag"], include_symbol), False) for d in distractors
            ]
        else:
            term_display = format_term_with_tag(card["term"], tag, include_tag=(difficulty != "Hard"))
            stem = smart_term_to_stem(term_display, rng) if smart_phrasing else f"Which of the following best describes **{term_display}**?"
            choice_items = [(clean_def, True)] + [(d["clean_def"], False) for d in distractors]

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
                "topic": card["topic"],
                "stem": stem,
                "choices": [text for text, _ in choice_items],
                "correct_index": correct_idx,
                "answer_text": choice_items[correct_idx][0],
            }
        )

    return questions


# ---------------------------------------------------------------------------
# 3. Markdown -> Safe LaTeX Converter & Typeset PDF Builder
# ---------------------------------------------------------------------------
UNICODE_TEXT_REPLACEMENTS = {
    "—": "---", "–": "--", "’": "'", "‘": "`", "“": "``", "”": "''",
    "…": r"\dots{}", "→": r"$\rightarrow$", "·": r"$\cdot$", "×": r"$\times$",
    "±": r"$\pm$", "≥": r"$\ge$", "≤": r"$\le$", "≠": r"$\neq$", "∝": r"$\propto$",
    "°": r"$^\circ$", "Å": r"\r{A}", "Λ": r"$\Lambda$", "λ": r"$\lambda$",
    "μ": r"$\mu$", "µ": r"$\mu$", "σ": r"$\sigma$", "ν": r"$\nu$", "ω": r"$\omega$",
    "ϕ": r"$\phi$", "φ": r"$\phi$", "χ": r"$\chi$", "γ": r"$\gamma$", "α": r"$\alpha$",
    "β": r"$\beta$", "Δ": r"$\Delta$", "Σ": r"$\Sigma$", "↑": r"$\uparrow$", "↓": r"$\downarrow$",
    "≡": r"$\equiv$", "≲": r"$\lesssim$", "≳": r"$\gtrsim$",
}


def escape_plain_text_for_latex(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", text)
    text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"\\textit{\1}", text)
    text = re.sub(r"`([^`]+?)`", r"\\texttt{\1}", text)

    out, i = [], 0
    while i < len(text):
        m_cmd = re.match(r"\\(textbf|textit|texttt)\{", text[i:])
        if m_cmd:
            out.append(m_cmd.group(0))
            i += len(m_cmd.group(0))
            continue
        ch = text[i]
        if ch in UNICODE_TEXT_REPLACEMENTS:
            out.append(UNICODE_TEXT_REPLACEMENTS[ch])
        elif ch in {"&", "%", "#", "_"}:
            out.append(f"\\{ch}")
        elif ch == "~":
            out.append(r"\textasciitilde{}")
        elif ch == "^":
            out.append(r"\textasciicircum{}")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def md_to_latex(text: str) -> str:
    parts = re.split(r"(\$\$.*?\$\$|\$[^\$]+?\$)", text)
    converted = []
    for part in parts:
        if part.startswith("$") and part.endswith("$"):
            converted.append(part.replace("Å", r"\text{\r{A}}").replace("µ", r"\mu "))
        else:
            converted.append(escape_plain_text_for_latex(part))
    return "".join(converted)


def build_latex_document(
    questions: list,
    institution: str,
    course_header: str,
    quiz_title: str,
    start_time: str,
    end_time: str,
    start_page: int,
    show_rubric: bool,
    compact_grid: bool,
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
            use_grid = (
                compact_grid
                and len(q["choices"]) == 4
                and max(len(re.sub(r"[\$\*\\]", "", c)) for c in q["choices"]) <= 26
            )
            if use_grid:
                cells = []
                for i, c_text in enumerate(q["choices"]):
                    bubble = r"\filledbubble" if (answer_key and i == q["correct_index"]) else r"\emptybubble"
                    cells.append((bubble, letters[i], md_to_latex(c_text)))
                choices_block = (
                    "  \\par\\vspace{0.30em plus 0.12em minus 0.10em}\n"
                    "  \\hspace*{0.18in}\\begin{tabular}{@{}c@{\\hspace{0.7em}}l@{\\hspace{0.4em}}p{2.18in}@{\\hspace{1.2em}}c@{\\hspace{0.7em}}l@{\\hspace{0.4em}}p{2.18in}@{}}\n"
                    f"    {cells[0][0]} & ({cells[0][1]}) & {cells[0][2]} & {cells[1][0]} & ({cells[1][1]}) & {cells[1][2]} \\\\\n"
                    f"    {cells[2][0]} & ({cells[2][1]}) & {cells[2][2]} & {cells[3][0]} & ({cells[3][1]}) & {cells[3][2]} \\\\\n"
                    "  \\end{tabular}\n"
                )
            else:
                rows = []
                for i, c_text in enumerate(q["choices"]):
                    bubble = r"\filledbubble" if (answer_key and i == q["correct_index"]) else r"\emptybubble"
                    rows.append(rf"      {bubble} & ({letters[i]}) & {md_to_latex(c_text)} \\")
                choices_block = (
                    "  \\par\\vspace{0.30em plus 0.12em minus 0.10em}\n"
                    "  \\hspace*{0.18in}\\begin{tabular}{@{}c@{\\hspace{1.05em}}l@{\\hspace{0.45em}}p{5.20in}@{}}\n"
                    + "\n".join(rows)
                    + "\n  \\end{tabular}\n"
                )
        else:
            if answer_key:
                choices_block = (
                    rf"  \par\vspace{{0.35em plus 0.10em minus 0.08em}}\hspace*{{0.18in}}\textbf{{Answer:}} {md_to_latex(q['answer_text'])}"
                    + "\n"
                )
            else:
                choices_block = (
                    "  \\par\\vspace{0.55em plus 0.15em minus 0.10em}\n"
                    "  \\hspace*{0.18in}\\textbf{Answer:} \\rule{4.6in}{0.4pt}\n"
                )

        q_blocks.append(
            "\\noindent\\begin{minipage}{\\textwidth}\n"
            f"\\begin{{qitem}}{{{q['num']}}}\n"
            f"{stem_tex}\n"
            f"{choices_block}"
            "\\end{qitem}\n"
            "\\end{minipage}"
        )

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


def build_bubble_sheet_latex(
    questions: list,
    institution: str,
    course_header: str,
    quiz_title: str,
    form_label: str,
    show_rubric: bool,
    answer_key: bool,
) -> str:
    title_suffix = " -- Answer Sheet (KEY)" if answer_key else " -- Answer Sheet"
    inst_tex = md_to_latex(institution)
    course_tex = md_to_latex(course_header)
    title_tex = md_to_latex(quiz_title + title_suffix)
    form_tex = md_to_latex(form_label.strip()) if form_label.strip() else ""

    letters = ["A", "B", "C", "D", "E"]
    mc_counts = [len(q["choices"]) for q in questions if q["format"] == "mc"]
    n_cols_choices = max(mc_counts) if mc_counts else 4

    # Smart Layout: fit on 1 page whenever possible (up to 175 Qs for <=4 choices, 140 Qs for 5 choices)
    n_q = len(questions)
    max_cols = 5 if n_cols_choices <= 4 else 4
    chosen_layout = None
    for max_rows in (25, 30, 35):
        for cols in range(1, max_cols + 1):
            if n_q <= cols * max_rows:
                rows_val = max(5, math.ceil((n_q / cols) / 5) * 5) if n_q > 5 else max(1, n_q)
                chosen_layout = (cols, min(rows_val, max_rows))
                break
        if chosen_layout is not None:
            break
    if chosen_layout is None:
        chosen_layout = (max_cols, 35)

    cols_per_page, rows_per_col = chosen_layout

    # Adapt vertical rhythm slightly for taller columns (30 or 35 rows) so everything stays on 1 page
    if rows_per_col <= 25:
        arr_stretch, five_gap = "1.20", "0.38em"
    elif rows_per_col <= 30:
        arr_stretch, five_gap = "1.14", "0.32em"
    else:
        arr_stretch, five_gap = "1.06", "0.26em"

    rubric_note = (
        r"\noindent\small\textbf{Directions:} Completely fill in the bubble(s) for each question. "
        r"(Up to two bubbles may be filled for partial credit per exam rubric.)"
        if show_rubric
        else r"\noindent\small\textbf{Directions:} Use pencil or dark ink to completely fill in the best choice for each question."
    )

    col_tables = []
    col_spec = "@{}r@{\\hspace{0.55em}}" + "@{\\hspace{0.42em}}".join(["c"] * n_cols_choices) + "@{}"
    header_cells = ["\\textbf{\\#}"] + [f"\\textbf{{{letters[i]}}}" for i in range(n_cols_choices)]
    header_line = " & ".join(header_cells) + r" \\ \hline"

    blank_rule_w = "0.75in" if cols_per_page >= 4 else "1.15in"
    key_col_w = "0.80in" if cols_per_page >= 4 else "1.20in"

    for start in range(0, len(questions), rows_per_col):
        chunk = questions[start : start + rows_per_col]
        row_lines = [header_line]
        for idx_in_col, q in enumerate(chunk, start=1):
            is_five_break = (idx_in_col % 5 == 0) and (idx_in_col < len(chunk))
            end_cmd = rf" \\[{five_gap}]" if is_five_break else r" \\"
            if q["format"] == "mc":
                cells = [f"\\textbf{{{q['num']}.}}"]
                for i in range(n_cols_choices):
                    if i < len(q["choices"]):
                        b = r"\filledbubble" if (answer_key and i == q["correct_index"]) else r"\emptybubble"
                        cells.append(b)
                    else:
                        cells.append("")
                row_lines.append("  " + " & ".join(cells) + end_cmd)
            else:
                if answer_key:
                    ans = md_to_latex(q["answer_text"])
                    row_lines.append(
                        f"  \\textbf{{{q['num']}.}} & \\multicolumn{{{n_cols_choices}}}{{p{{{key_col_w}}}}}{{{ans}}}{end_cmd}"
                    )
                else:
                    row_lines.append(
                        f"  \\textbf{{{q['num']}.}} & \\multicolumn{{{n_cols_choices}}}{{l}}{{\\rule{{{blank_rule_w}}}{{0.4pt}}}}{end_cmd}"
                    )

        col_tables.append(
            f"\\begin{{tabular}}[t]{{{col_spec}}}\n"
            + "\n".join(row_lines)
            + "\n\\end{tabular}"
        )

    gap_map = {1: "", 2: r"\hspace{0.70in}", 3: r"\hspace{0.55in}", 4: r"\hspace{0.40in}", 5: r"\hspace{0.30in}"}
    page_blocks = []
    for p_start in range(0, len(col_tables), cols_per_page):
        p_cols = col_tables[p_start : p_start + cols_per_page]
        gap = gap_map.get(len(p_cols), r"\hspace{0.35in}")
        page_blocks.append(
            "\\begin{center}\n" + f"\n{gap}\n".join(p_cols) + "\n\\end{center}"
        )

    grid_body = "\n\\newpage\n".join(page_blocks)
    form_line = rf"\textbf{{FORM:}} {form_tex} \quad " if form_tex else ""

    return rf"""\documentclass[10pt,letterpaper]{{article}}
\usepackage[utf8]{{inputenc}}
\usepackage[T1]{{fontenc}}
\usepackage{{lmodern}}
\usepackage{{microtype}}
\usepackage{{amsmath,amssymb}}
\usepackage[nointegrals]{{wasysym}}
\usepackage{{geometry}}
\usepackage{{fancyhdr}}

\geometry{{letterpaper, top=0.55in, bottom=0.55in, left=0.55in, right=0.55in, headheight=14pt, headsep=12pt}}

\newcommand{{\emptybubble}}{{\raisebox{{-0.12ex}}{{\Circle}}}}
\newcommand{{\filledbubble}}{{\raisebox{{-0.12ex}}{{\CIRCLE}}}}

\pagestyle{{fancy}}
\fancyhf{{}}
\fancyhead[L]{{{inst_tex}}}
\fancyhead[R]{{{course_tex}}}
\fancyfoot[R]{{Page \thepage}}
\renewcommand{{\headrulewidth}}{{0.4pt}}
\renewcommand{{\footrulewidth}}{{0pt}}

\setlength{{\parindent}}{{0pt}}
\renewcommand{{\arraystretch}}{{{arr_stretch}}}

\begin{{document}}

\noindent
\begin{{minipage}}[t]{{0.74\textwidth}}
  {{\Large\bfseries {title_tex}}}\\[0.55em]
  \textbf{{NAME:}} \rule{{2.85in}}{{0.4pt}}\\[0.50em]
  \textbf{{STUDENT ID:}} \rule{{1.35in}}{{0.4pt}} \quad {form_line}\textbf{{DATE:}} \rule{{0.80in}}{{0.4pt}}
\end{{minipage}}%
\hfill
\begin{{minipage}}[t]{{0.23\textwidth}}
  \raggedleft
  \fbox{{\parbox{{1.38in}}{{\centering\vspace{{0.22em}}\textbf{{SCORE}}\\[0.50em]\rule{{0.58in}}{{0.4pt}} / \rule{{0.42in}}{{0.4pt}}\vspace{{0.22em}}}}}}
\end{{minipage}}

\vspace{{0.55em}}
{rubric_note}
\vspace{{0.30em}}
\noindent\rule{{\linewidth}}{{0.4pt}}
\vspace{{0.30em}}

{grid_body}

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


def clear_compiled_pdfs():
    for k in ("student_pdf", "key_pdf", "bubble_pdf", "bubble_key_pdf", "pdf_err"):
        st.session_state.pop(k, None)


# ---------------------------------------------------------------------------
# 4. Streamlit UI
# ---------------------------------------------------------------------------
decks = discover_decks()

with st.sidebar:
    st.header("1. Course Deck")
    uploaded = st.file_uploader("Upload custom deck (.txt)", type=["txt"])

    if uploaded is not None:
        deck_id = f"upload:{uploaded.name}"
        txt_content = uploaded.read().decode("utf-8")
        meta = extract_deck_metadata(txt_content, os.path.splitext(uploaded.name)[0].title())
    elif decks:
        chosen_deck_name = st.selectbox("Select Deck", list(decks.keys()))
        deck_path = decks[chosen_deck_name]
        deck_id = f"file:{deck_path}"
        with open(deck_path, "r", encoding="utf-8") as f:
            txt_content = f.read()
        meta = extract_deck_metadata(txt_content, chosen_deck_name)
    else:
        st.info("Add `.txt` decks into `decks/` or upload one above.")
        st.stop()

    all_entries = parse_deck_txt(txt_content)
    if not all_entries:
        st.error("No `Term | Definition` entries found in this deck.")
        st.stop()

    unit_names = list(dict.fromkeys(e["unit"] for e in all_entries))
    topic_names = list(dict.fromkeys(e["topic"] for e in all_entries if e["topic"]))
    st.caption(f"📚 **{meta['title']}** · {len(all_entries)} terms · {len(unit_names)} units")

    # Auto-sync default headers when switching decks
    if st.session_state.get("loaded_deck_id") != deck_id:
        st.session_state.inst_input = meta["institution"]
        st.session_state.course_input = meta["course"]
        st.session_state.loaded_deck_id = deck_id
        clear_compiled_pdfs()

    st.divider()
    st.header("2. Header & Layout")
    institution = st.text_input("Left Header", key="inst_input")
    course_header = st.text_input("Right Header", key="course_input")
    quiz_title = st.text_input("Quiz / Exam Title", "Unit Quiz - 01")
    c1, c2 = st.columns(2)
    start_time = c1.text_input("Start Time", "8:00 AM")
    end_time = c2.text_input("End Time", "8:20 AM")
    c3, c4 = st.columns(2)
    start_page = c3.number_input("Start Page", min_value=1, value=1, step=1)
    form_label = c4.text_input("Form Version", "Form A")
    show_form_in_header = st.checkbox("Append Form version to right header", value=False)
    show_rubric = st.checkbox("Include partial-credit bubble rubric", value=True)
    compact_grid = st.checkbox("Use 2×2 grid for short choices", value=True)
    include_bubble_sheet = st.checkbox("Include Scantron-style bubble sheet", value=True)

    st.divider()
    st.header("3. Scope, Length & Difficulty")
    scope_options = ["All Units", "By Unit"] + (["By Topic / Day"] if topic_names else [])
    scope_mode = st.radio("Scope", scope_options)

    selected_units = set(unit_names)
    selected_topics = set(topic_names)

    if scope_mode == "By Unit":
        picked_units = st.multiselect("Units", options=unit_names, default=[unit_names[0]])
        selected_units = set(picked_units)
    elif scope_mode == "By Topic / Day":
        if len(topic_names) == 1:
            selected_topics = {topic_names[0]}
            st.caption(f"📘 {topic_names[0]}")
        else:
            start_idx, end_idx = st.select_slider(
                "Topic Range",
                options=list(range(len(topic_names))),
                value=(0, min(4, len(topic_names) - 1)),
                format_func=lambda i: topic_names[i].split(":")[0],
            )
            selected_topics = set(topic_names[start_idx : end_idx + 1])
            st.caption(f"📘 {topic_names[start_idx]} → {topic_names[end_idx]}")

    dedup = st.checkbox("Deduplicate repeated terms", value=True)
    balance_topics = st.checkbox("Balance questions evenly across topics", value=True)

    filtered_deck = []
    seen = set()
    for e in all_entries:
        if scope_mode == "By Topic / Day" and e["topic"] not in selected_topics:
            continue
        if scope_mode != "By Topic / Day" and e["unit"] not in selected_units:
            continue
        k = e["term"].lower()
        if dedup and k in seen:
            continue
        seen.add(k)
        filtered_deck.append(e)

    if not filtered_deck:
        st.warning("Select at least one unit or topic.")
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


# ---------------------------------------------------------------------------
# 5. Sampling & State Sync
# ---------------------------------------------------------------------------
def sample_cards(deck, count: int, balanced: bool, seed_val: int):
    rng = random.Random(seed_val)
    if not balanced:
        chosen = list(deck)
        rng.shuffle(chosen)
        return chosen[:count]

    buckets_map = {}
    for card in deck:
        buckets_map.setdefault(card["topic"] or card["unit"], []).append(card)
    buckets = list(buckets_map.values())
    for b in buckets:
        rng.shuffle(b)
    rng.shuffle(buckets)

    picked = []
    while len(picked) < count and any(buckets):
        for b in buckets:
            if b and len(picked) < count:
                picked.append(b.pop())
    return picked


seed = zlib.crc32(f"{deck_id}:{form_label}".encode("utf-8"))
gen_key = (
    deck_id,
    scope_mode,
    tuple(sorted(selected_topics)) if scope_mode == "By Topic / Day" else tuple(sorted(selected_units)),
    dedup,
    balance_topics,
    num_questions,
    difficulty,
    q_style,
    n_choices,
    smart_phrasing,
    seed,
)

if st.session_state.get("gen_key") != gen_key:
    chosen_cards = sample_cards(filtered_deck, num_questions, balance_topics, seed)
    st.session_state.questions = build_questions(
        chosen_cards, all_entries, difficulty, q_style, n_choices, smart_phrasing, seed
    )
    st.session_state.gen_key = gen_key
    st.session_state.manual_bump = 0
    clear_compiled_pdfs()

effective_course_header = f"{course_header} ({form_label})" if (show_form_in_header and form_label.strip()) else course_header

# Top Title Bar
col_title, col_btn = st.columns([4, 1])
with col_title:
    st.title(f"📝 {meta['title']} — Exam Generator")
with col_btn:
    st.write("")
    if st.button("🎲 Reshuffle", use_container_width=True):
        st.session_state.manual_bump = st.session_state.get("manual_bump", 0) + 1
        bump_seed = seed + st.session_state.manual_bump
        chosen_cards = sample_cards(filtered_deck, num_questions, balance_topics, bump_seed)
        st.session_state.questions = build_questions(
            chosen_cards, all_entries, difficulty, q_style, n_choices, smart_phrasing, bump_seed
        )
        clear_compiled_pdfs()
        st.rerun()

letters = ["A", "B", "C", "D", "E"]
bump_tag = st.session_state.get("manual_bump", 0)

tab_preview, tab_edit = st.tabs(["📄 Preview & Export PDF", f"✏️ Edit Questions ({len(st.session_state.questions)})"])

with tab_edit:
    st.caption("Any edits made here appear immediately in the exported PDF and LaTeX source.")
    for q in st.session_state.questions:
        with st.expander(f"Q. {q['num']} — {q['term']} ({q['topic'] or q['unit']})"):
            new_stem = st.text_area("Stem", value=q["stem"], key=f"stem_{q['num']}_{gen_key}_{bump_tag}")
            if new_stem != q["stem"]:
                q["stem"] = new_stem
                clear_compiled_pdfs()
            if q["format"] == "mc":
                for c_i, c_val in enumerate(q["choices"]):
                    prefix = "✅ " if c_i == q["correct_index"] else ""
                    new_c = st.text_input(
                        f"{prefix}Choice ({letters[c_i]})",
                        value=c_val,
                        key=f"choice_{q['num']}_{c_i}_{gen_key}_{bump_tag}",
                    )
                    if new_c != q["choices"][c_i]:
                        q["choices"][c_i] = new_c
                        if c_i == q["correct_index"]:
                            q["answer_text"] = new_c
                        clear_compiled_pdfs()

with tab_preview:
    student_tex = build_latex_document(
        st.session_state.questions,
        institution,
        effective_course_header,
        quiz_title,
        start_time,
        end_time,
        int(start_page),
        show_rubric,
        compact_grid,
        answer_key=False,
    )
    key_tex = build_latex_document(
        st.session_state.questions,
        institution,
        effective_course_header,
        quiz_title,
        start_time,
        end_time,
        int(start_page),
        show_rubric,
        compact_grid,
        answer_key=True,
    )

    if include_bubble_sheet:
        bubble_tex = build_bubble_sheet_latex(
            st.session_state.questions,
            institution,
            effective_course_header,
            quiz_title,
            form_label,
            show_rubric,
            answer_key=False,
        )
        bubble_key_tex = build_bubble_sheet_latex(
            st.session_state.questions,
            institution,
            effective_course_header,
            quiz_title,
            form_label,
            show_rubric,
            answer_key=True,
        )

    compile_label = (
        "📄 Compile Exam, Key & Bubble Sheet PDFs"
        if include_bubble_sheet
        else "📄 Compile Student PDF & Answer Key PDF"
    )
    if st.button(compile_label, type="primary", use_container_width=True):
        with st.spinner("Compiling LaTeX..."):
            s_pdf, s_err = compile_latex_to_pdf(student_tex)
            k_pdf, k_err = compile_latex_to_pdf(key_tex)
            st.session_state.student_pdf = s_pdf
            st.session_state.key_pdf = k_pdf
            err = s_err or k_err
            if include_bubble_sheet:
                b_pdf, b_err = compile_latex_to_pdf(bubble_tex)
                bk_pdf, bk_err = compile_latex_to_pdf(bubble_key_tex)
                st.session_state.bubble_pdf = b_pdf
                st.session_state.bubble_key_pdf = bk_pdf
                err = err or b_err or bk_err
            st.session_state.pdf_err = err

    if st.session_state.get("pdf_err"):
        st.warning(st.session_state["pdf_err"])

    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", quiz_title).strip("_") or "quiz"
    d1, d2, d3, d4 = st.columns(4)
    with d1:
        if st.session_state.get("student_pdf"):
            st.download_button("⬇️ Student Quiz (.pdf)", st.session_state["student_pdf"], f"{safe_slug}.pdf", "application/pdf", use_container_width=True)
    with d2:
        if st.session_state.get("key_pdf"):
            st.download_button("⬇️ Answer Key (.pdf)", st.session_state["key_pdf"], f"{safe_slug}_KEY.pdf", "application/pdf", use_container_width=True)
    with d3:
        st.download_button("⬇️ Student LaTeX (.tex)", student_tex, f"{safe_slug}.tex", "text/plain", use_container_width=True)
    with d4:
        st.download_button("⬇️ Key LaTeX (.tex)", key_tex, f"{safe_slug}_KEY.tex", "text/plain", use_container_width=True)

    if include_bubble_sheet:
        b1, b2, b3, b4 = st.columns(4)
        with b1:
            if st.session_state.get("bubble_pdf"):
                st.download_button("⬇️ Bubble Sheet (.pdf)", st.session_state["bubble_pdf"], f"{safe_slug}_BUBBLES.pdf", "application/pdf", use_container_width=True)
        with b2:
            if st.session_state.get("bubble_key_pdf"):
                st.download_button("⬇️ Bubble Key (.pdf)", st.session_state["bubble_key_pdf"], f"{safe_slug}_BUBBLES_KEY.pdf", "application/pdf", use_container_width=True)
        with b3:
            st.download_button("⬇️ Bubble LaTeX (.tex)", bubble_tex, f"{safe_slug}_BUBBLES.tex", "text/plain", use_container_width=True)
        with b4:
            st.download_button("⬇️ Bubble Key LaTeX (.tex)", bubble_key_tex, f"{safe_slug}_BUBBLES_KEY.tex", "text/plain", use_container_width=True)

    # Quick-grade strip
    quick_key = "  ·  ".join(
        f"**{q['num']}:** {letters[q['correct_index']]}" if q["format"] == "mc" else f"**{q['num']}:** {q['term']}"
        for q in st.session_state.questions
    )
    st.info(f"**Quick Answer Key:** {quick_key}")

    if HAS_ST_PDF and (st.session_state.get("student_pdf") or st.session_state.get("bubble_pdf")):
        with st.expander("👁️ Inline PDF Preview", expanded=True):
            if st.session_state.get("student_pdf") and st.session_state.get("bubble_pdf"):
                p_tab1, p_tab2 = st.tabs(["Exam PDF", "Bubble Sheet PDF"])
                with p_tab1:
                    st.pdf(st.session_state["student_pdf"], height=650)
                with p_tab2:
                    st.pdf(st.session_state["bubble_pdf"], height=650)
            elif st.session_state.get("student_pdf"):
                st.pdf(st.session_state["student_pdf"], height=650)
            elif st.session_state.get("bubble_pdf"):
                st.pdf(st.session_state["bubble_pdf"], height=650)

    # Clean math-rendered card preview
    for q in st.session_state.questions:
        with st.container(border=True):
            st.caption(f"{q['unit']}" + (f" · {q['topic']}" if q["topic"] else ""))
            st.markdown(f"**Q. {q['num']}** &nbsp; {q['stem']}")
            if q["format"] == "mc":
                for i, c_val in enumerate(q["choices"]):
                    marker = "✅" if i == q["correct_index"] else "○"
                    st.markdown(f"&nbsp;&nbsp;&nbsp;&nbsp;{marker} **({letters[i]})** {c_val}")
            else:
                st.markdown(f"&nbsp;&nbsp;&nbsp;&nbsp;✅ **Answer:** {q['answer_text']}")