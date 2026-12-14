import os
import re
import glob
import base64
import random
import streamlit as st

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGO_PATH = os.path.join(BASE_DIR, "cofo-logo.jpg")

st.set_page_config(
    page_title="Physics Lexicon Quiz",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "⚛️",
    layout="centered",
    initial_sidebar_state="collapsed",
)

# ---------------------------------------------------------------------------
# 1. Plain-Text Vocab Parser (vocab.txt)
# ---------------------------------------------------------------------------
@st.cache_data
def parse_vocab_txt(text):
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
                }
            )

    return entries


def find_local_vocab_file():
    preferred = os.path.join(BASE_DIR, "vocab.txt")
    if os.path.exists(preferred):
        return preferred
    candidates = sorted(glob.glob(os.path.join(BASE_DIR, "*.txt")) + glob.glob("*.txt"))
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                sample = f.read(4000)
            if "===" in sample and "|" in sample:
                return path
        except OSError:
            pass
    return None


# ---------------------------------------------------------------------------
# 2. Multiple-Choice Distractor Builder
# ---------------------------------------------------------------------------
def make_multiple_choice_options(current_card, pool_entries, avoid_pos=None):
    """Return 4 shuffled choices with fresh, believable distractors and varied answer letters."""
    current_term = current_card["term"]
    current_key = current_term.lower()
    current_unit = current_card["unit"]
    current_day = current_card["day"]
    word_count = len(current_term.split())
    is_multi_word = word_count > 1

    # Deduplicate candidate terms and tag their relation to the target card
    candidates = {}
    for entry in pool_entries:
        t = entry["term"]
        k = t.lower()
        if k == current_key:
            continue
        same_unit = entry["unit"] == current_unit
        same_day = same_unit and (entry["day"] == current_day)
        if k not in candidates:
            candidates[k] = {"term": t, "same_day": same_day, "same_unit": same_unit}
        else:
            candidates[k]["same_day"] |= same_day
            candidates[k]["same_unit"] |= same_unit

    # Stay inside the same unit whenever it has at least 3 distractors
    same_unit_list = [c for c in candidates.values() if c["same_unit"]]
    active_pool = same_unit_list if len(same_unit_list) >= 3 else list(candidates.values())

    # Weighted random sampling without replacement (Efraimidis–Spirakis)
    scored = []
    for item in active_pool:
        t = item["term"]
        t_words = len(t.split())
        w = 6.0 if item["same_day"] else (2.0 if item["same_unit"] else 0.5)
        if (t_words > 1) == is_multi_word:
            w *= 1.8
        if abs(t_words - word_count) <= 1:
            w *= 1.3
        scored.append((random.random() ** (1.0 / w), t))

    scored.sort(key=lambda x: x[0], reverse=True)
    distractors = [t for _, t in scored[:3]]

    choices = [current_term] + distractors
    random.shuffle(choices)

    # Avoid putting the correct answer on the exact same letter twice in a row
    if avoid_pos is not None and len(choices) > 1 and choices.index(current_term) == avoid_pos:
        other_idx = random.choice([i for i in range(len(choices)) if i != avoid_pos])
        choices[avoid_pos], choices[other_idx] = choices[other_idx], choices[avoid_pos]

    return choices


# ---------------------------------------------------------------------------
# 3. Styling & Session State
# ---------------------------------------------------------------------------
st.markdown(
    """
    <style>
    .unit-badge {
        font-size: 0.80rem;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        opacity: 0.75;
        margin-bottom: 0.4rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def init_state():
    defaults = {
        "drawn_ids": [],
        "current_card_idx": None,
        "current_choices": [],
        "last_correct_idx": None,
        "draw_count": 0,
        "answered": False,
        "selected_choice": None,
        "score": 0,
        "played": 0,
        "streak": 0,
        "history": [],
        "filter_key": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def reset_deck():
    st.session_state.drawn_ids = []
    st.session_state.current_card_idx = None
    st.session_state.current_choices = []
    st.session_state.last_correct_idx = None
    st.session_state.answered = False
    st.session_state.selected_choice = None


init_state()

# ---------------------------------------------------------------------------
# 4. Header & Load Vocab Deck
# ---------------------------------------------------------------------------
logo_html = ""
if os.path.exists(LOGO_PATH):
    with open(LOGO_PATH, "rb") as img_file:
        logo_b64 = base64.b64encode(img_file.read()).decode()
    logo_html = (
        f'<img src="data:image/jpeg;base64,{logo_b64}" '
        f'style="height: clamp(34px, 9vw, 48px); width: auto; border-radius: 8px; flex-shrink: 0;" />'
    )
else:
    logo_html = '<span style="font-size: clamp(1.6rem, 7vw, 2.4rem); line-height: 1;">⚛️</span>'

st.markdown(
    f"""
    <div style="display: flex; align-items: center; gap: clamp(10px, 2.5vw, 14px); margin-bottom: 0.25rem;">
        {logo_html}
        <h1 style="font-size: clamp(1.2rem, 5vw, 2.2rem); line-height: 1.15; margin: 0; padding: 0;">
            Physics Lexicon Quiz
        </h1>
    </div>
    """,
    unsafe_allow_html=True,
)

st.caption("Choose your units or days, read the definition, and pick the matching term!")

local_file = find_local_vocab_file()
txt_content = None

if local_file:
    with open(local_file, "r", encoding="utf-8") as f:
        txt_content = f.read()
else:
    uploaded = st.file_uploader("Upload your `vocab.txt` file to load the deck", type=["txt"])
    if uploaded is not None:
        txt_content = uploaded.read().decode("utf-8")

if not txt_content:
    st.info("Place `vocab.txt` in the same folder as `app.py` (or upload it above) to begin.")
    st.stop()

all_entries = parse_vocab_txt(txt_content)
if not all_entries:
    st.error("Could not find any `Term | Definition` entries in the file.")
    st.stop()

unit_names = list(dict.fromkeys(e["unit"] for e in all_entries))
day_map = {}
for e in all_entries:
    d_num = e.get("day_num")
    if d_num is not None and d_num not in day_map:
        day_map[d_num] = e["day"]
available_days = list(day_map.keys())

# ---------------------------------------------------------------------------
# 5. Scope Selector (All / By Unit / By Day or Day Range) & Deck Controls
# ---------------------------------------------------------------------------
with st.expander("⚙️ Select Units / Days & Deck Settings", expanded=(st.session_state.current_card_idx is None)):
    scope_options = ["All (Units 1–5)", "By Unit"]
    if available_days:
        scope_options.append("By Day(s)")

    mode = st.radio("Deck Scope", scope_options, horizontal=True)

    selected_units = unit_names
    selected_days = set(available_days)

    if mode == "By Unit":
        selected_units = st.multiselect(
            "Pick one or more units:",
            options=unit_names,
            default=[unit_names[0]],
        )
    elif mode == "By Day(s)":
        single_day = st.toggle("Single day only", value=False)

        if single_day or len(available_days) == 1:
            picked = st.select_slider(
                "Slide to choose a day:",
                options=available_days,
                value=available_days[0],
                format_func=lambda d: f"Day {d}",
                key="day_single_slider",
            )
            selected_days = {picked}
            st.caption(f"📘 **{day_map[picked]}**")
        else:
            default_end = available_days[min(2, len(available_days) - 1)]  # Defaults to Day 1–3
            start_d, end_d = st.select_slider(
                "Slide to choose a day range:",
                options=available_days,
                value=(available_days[0], default_end),
                format_func=lambda d: f"Day {d}",
                key="day_range_slider",
            )
            selected_days = {d for d in available_days if start_d <= d <= end_d}
            if start_d == end_d:
                st.caption(f"📘 **{day_map[start_d]}**")
            else:
                st.caption(
                    f"📘 **{day_map[start_d]}** → **{day_map[end_d]}** ({len(selected_days)} days)"
                )

    dedup = st.checkbox(
        "Avoid duplicate term names across units",
        value=True,
        help="Merges terms that appear in more than one day (e.g., Photon, Mole, Work).",
    )

if mode == "By Unit" and not selected_units:
    st.warning("Select at least one unit above to build your deck.")
    st.stop()

filtered_deck = []
seen_terms = set()
for entry in all_entries:
    if mode == "By Day(s)":
        if entry.get("day_num") not in selected_days:
            continue
    else:
        if entry["unit"] not in selected_units:
            continue

    key = entry["term"].lower()
    if dedup and key in seen_terms:
        continue
    seen_terms.add(key)
    filtered_deck.append(entry)

new_filter_key = (
    mode,
    tuple(sorted(selected_days)) if mode == "By Day(s)" else tuple(selected_units),
    dedup,
)
if st.session_state.filter_key != new_filter_key:
    st.session_state.filter_key = new_filter_key
    reset_deck()

total_cards = len(filtered_deck)
remaining_indices = [i for i in range(total_cards) if i not in st.session_state.drawn_ids]


def draw_next_card():
    avail = [i for i in range(total_cards) if i not in st.session_state.drawn_ids]
    if not avail:
        st.session_state.current_card_idx = None
        return
    chosen = random.choice(avail)
    card = filtered_deck[chosen]
    choices = make_multiple_choice_options(
        card, all_entries, avoid_pos=st.session_state.last_correct_idx
    )
    st.session_state.drawn_ids.append(chosen)
    st.session_state.current_card_idx = chosen
    st.session_state.current_choices = choices
    st.session_state.last_correct_idx = choices.index(card["term"])
    st.session_state.draw_count += 1
    st.session_state.answered = False
    st.session_state.selected_choice = None


col_info, col_reset = st.columns([3, 1])
with col_info:
    st.markdown(f"**Deck:** `{len(remaining_indices)} / {total_cards}` cards remaining")
with col_reset:
    if st.button("🔄 Reset", use_container_width=True):
        reset_deck()
        st.rerun()

if st.session_state.current_card_idx is None:
    if not remaining_indices:
        st.success("🎉 You completed every card in this deck! Tap **Reset** above to shuffle and play again.")
    else:
        if st.button("🎲 Draw First Card", type="primary", use_container_width=True):
            draw_next_card()
            st.rerun()

# ---------------------------------------------------------------------------
# 6. Active Question Card & Multiple Choice
# ---------------------------------------------------------------------------
if st.session_state.current_card_idx is not None:
    card = filtered_deck[st.session_state.current_card_idx]
    choices = st.session_state.current_choices

    with st.container(border=True):
        st.markdown(
            f'<div class="unit-badge">{card["unit"]} · {card["day"]}</div>',
            unsafe_allow_html=True,
        )
        st.markdown(card["definition"])

    st.markdown("**Select the matching term:**")
    labels = ["A", "B", "C", "D"]

    for lbl, choice in zip(labels, choices):
        btn_label = f"{lbl}.  {choice}"
        if st.session_state.answered:
            if choice == card["term"]:
                btn_label = f"✅ {btn_label}"
            elif choice == st.session_state.selected_choice:
                btn_label = f"❌ {btn_label}"

        if st.button(
            btn_label,
            key=f"choice_{st.session_state.draw_count}_{lbl}",
            use_container_width=True,
            disabled=st.session_state.answered,
        ):
            st.session_state.answered = True
            st.session_state.selected_choice = choice
            st.session_state.played += 1
            if choice == card["term"]:
                st.session_state.score += 1
                st.session_state.streak += 1
                st.session_state.history.append((card["term"], "✅"))
            else:
                st.session_state.streak = 0
                st.session_state.history.append((card["term"], f"❌ (picked {choice})"))
            st.rerun()

    if st.session_state.answered:
        if st.session_state.selected_choice == card["term"]:
            st.success(f"Correct! **{card['term']}** (Streak: {st.session_state.streak} 🔥)")
        else:
            st.error(f"Not quite — the correct answer is **{card['term']}**.")

        if remaining_indices:
            if st.button("🎲 Next Card", type="primary", use_container_width=True):
                draw_next_card()
                st.rerun()
        else:
            st.success("🎉 You've reached the end of the deck! Tap **Reset** to play again.")

# ---------------------------------------------------------------------------
# 7. Scoreboard & History
# ---------------------------------------------------------------------------
st.divider()
accuracy = (
    f"{round(100 * st.session_state.score / st.session_state.played)}%"
    if st.session_state.played > 0
    else "—"
)
m1, m2, m3 = st.columns(3)
m1.metric("Score", f"{st.session_state.score} / {st.session_state.played}")
m2.metric("Accuracy", accuracy)
m3.metric("Streak 🔥", st.session_state.streak)

if st.session_state.history:
    with st.expander(f"📜 Words Reviewed This Session ({len(st.session_state.history)})"):
        for term, status in reversed(st.session_state.history):
            st.write(f"{status} **{term}**")