import io
import json
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
import streamlit as st
from google import genai
from google.genai import types
from gtts import gTTS
from supabase import create_client

# ---------------------------------------------------------------------------
# 1. Page Configuration & Timezone
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Campus Helpdesk & Study Agent",
    page_icon="🎓",
    layout="centered",
    initial_sidebar_state="expanded",
)

IST = timezone(timedelta(hours=5, minutes=30))
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.1-flash-lite"]
CHANNELS = [
    "General",
    "Physics Cycle (A–J)",
    "Chemistry Cycle (K–U)",
    "Study Doubts",
    "Exams & Labs",
]

# ---------------------------------------------------------------------------
# 2. Base Custom CSS
# ---------------------------------------------------------------------------
st.markdown(
    """
    <style>
        footer {visibility: hidden;}

        section[data-testid="stSidebar"] .stButton > button {
            justify-content: flex-start;
            text-align: left;
            border-radius: 10px;
            padding: 0.45rem 0.75rem;
            font-size: 0.9rem;
        }

        .welcome-box {
            text-align: center;
            padding: 2.5rem 1rem 1.5rem 1rem;
        }
        .welcome-box h1 {
            font-size: 2.1rem;
            font-weight: 700;
            margin-bottom: 0.4rem;
        }
        .welcome-box p {
            opacity: 0.75;
            font-size: 1rem;
        }

        .status-badge {
            font-size: 0.78rem;
            padding: 0.35rem 0.65rem;
            border-radius: 8px;
            border: 1px solid rgba(128, 128, 128, 0.25);
            opacity: 0.85;
            margin-bottom: 0.75rem;
        }

        .user-pill {
            font-size: 0.82rem;
            padding: 0.45rem 0.65rem;
            border-radius: 10px;
            background: rgba(128, 128, 128, 0.12);
            margin-bottom: 0.65rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------------
# 3. Cached Clients & Campus Knowledge Base
# ---------------------------------------------------------------------------
@st.cache_resource
def get_gemini_client():
    return genai.Client(api_key=st.secrets["GEMINI_API_KEY"])

@st.cache_resource
def get_supabase():
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"])

@st.cache_data
def load_static_data():
    with open("campus_data.json", "r", encoding="utf-8") as f:
        campus = json.load(f)
    with open("timetables.json", "r", encoding="utf-8") as f:
        timetables = json.load(f)
    return campus, timetables

client = get_gemini_client()
supabase = get_supabase()
campus_data, timetables_data = load_static_data()

# ---------------------------------------------------------------------------
# 4. Google Sign-In Gate
# ---------------------------------------------------------------------------
if not st.user.is_logged_in:
    st.markdown(
        """
        <div class="welcome-box">
            <h1>🎓 Campus Helpdesk & Tutor</h1>
            <p>Sign in with Google to save your AI chats, track deadlines, and join campus chat.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        st.button(
            "🔐 Sign in with Google",
            on_click=st.login,
            type="primary",
            use_container_width=True,
        )
    st.stop()

user_email = st.user.email
user_name = getattr(st.user, "name", None) or user_email.split("@")[0]

# ---------------------------------------------------------------------------
# 5. Supabase Database Helpers
# ---------------------------------------------------------------------------
def load_user_chats(email: str) -> dict:
    chats_res = (
        supabase.table("chats")
        .select("*")
        .eq("user_email", email)
        .order("updated_at", desc=False)
        .execute()
    )
    rows = chats_res.data or []
    chats = {
        r["chat_id"]: {
            "title": r["title"],
            "created_at": r["created_at"],
            "messages": [],
        }
        for r in rows
    }
    if chats:
        msgs_res = (
            supabase.table("messages")
            .select("chat_id, role, content")
            .in_("chat_id", list(chats.keys()))
            .order("id", desc=False)
            .execute()
        )
        for m in msgs_res.data or []:
            if m["chat_id"] in chats:
                chats[m["chat_id"]]["messages"].append(
                    {"role": m["role"], "content": m["content"]}
                )
    return chats

def db_upsert_chat(chat_id: str, email: str, title: str, created_at: str):
    supabase.table("chats").upsert(
        {
            "chat_id": chat_id,
            "user_email": email,
            "title": title,
            "created_at": created_at,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    ).execute()

def db_add_message(chat_id: str, role: str, content: str):
    supabase.table("messages").insert(
        {"chat_id": chat_id, "role": role, "content": content}
    ).execute()

def db_delete_chat(chat_id: str):
    supabase.table("chats").delete().eq("chat_id", chat_id).execute()

def db_clear_all_chats(email: str):
    supabase.table("chats").delete().eq("user_email", email).execute()

def load_deadlines(email: str, chosen_section: str) -> list:
    personal = (
        supabase.table("deadlines")
        .select("*")
        .eq("user_email", email)
        .eq("scope", "personal")
        .execute()
        .data
        or []
    )
    shared = (
        supabase.table("deadlines")
        .select("*")
        .eq("scope", "shared")
        .execute()
        .data
        or []
    )
    # Filter shared deadlines by section if the user picked one
    if chosen_section != "Auto-detect":
        shared = [
            d for d in shared if d.get("section") in ("All", "", None, chosen_section)
        ]

    combined = personal + shared
    combined.sort(key=lambda d: (d.get("completed", False), d["due_date"], d.get("due_time", "09:00")))
    return combined

def db_add_deadline(payload: dict):
    supabase.table("deadlines").insert(payload).execute()

def db_toggle_deadline(deadline_id: int, new_state: bool):
    supabase.table("deadlines").update({"completed": new_state}).eq("id", deadline_id).execute()

def db_delete_deadline(deadline_id: int, email: str):
    supabase.table("deadlines").delete().eq("id", deadline_id).eq("user_email", email).execute()

def load_community_messages(channel: str, limit: int = 80) -> list:
    res = (
        supabase.table("community_messages")
        .select("*")
        .eq("channel", channel)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    return list(reversed(res.data or []))

def db_post_community_message(channel: str, email: str, author: str, section: str, content: str):
    supabase.table("community_messages").insert(
        {
            "channel": channel,
            "user_email": email,
            "author_name": author,
            "section": section,
            "content": content,
        }
    ).execute()

def db_delete_community_message(msg_id: int, email: str):
    supabase.table("community_messages").delete().eq("id", msg_id).eq("user_email", email).execute()

# ---------------------------------------------------------------------------
# 6. Utility Helpers (Prompt Builder, Audio, ICS Export, Formatting)
# ---------------------------------------------------------------------------
def build_system_prompt(user_text: str, chosen_section: str, upcoming_deadlines: list) -> str:
    sec = None
    if chosen_section != "Auto-detect":
        sec = chosen_section
    else:
        match = re.search(
            r"\b(?:section|sec)\s*([a-u])\b|\b([a-u])\s*(?:section|sec)\b",
            user_text,
            re.IGNORECASE,
        )
        if match:
            sec = (match.group(1) or match.group(2)).upper()

    if sec and sec in timetables_data["sections"]:
        tt_context = {
            "section": sec,
            "details": timetables_data["sections"][sec],
            "course_codes": timetables_data["course_codes"],
        }
    else:
        tt_context = {
            "available_sections": {
                k: f"{v['branch']} ({v['cycle']}, Room {v['room']})"
                for k, v in timetables_data["sections"].items()
            },
            "note": "Ask the student which section (A–U) they belong to if they want a full timetable.",
        }

    # Include next 10 active deadlines so the AI can answer reminder questions
    active_deadlines = [
        {
            "title": d["title"],
            "subject": d.get("subject", ""),
            "due_date": d["due_date"],
            "due_time": d.get("due_time", ""),
            "scope": d["scope"],
            "section": d.get("section", "All"),
        }
        for d in upcoming_deadlines
        if not d.get("completed", False)
    ][:10]

    today_str = datetime.now(IST).strftime("%A, %B %d, %Y")

    return f"""
You are a friendly, helpful college senior acting as a Campus Helpdesk and Academic Tutor.
Today's date is {today_str}.

TONE & STYLE:
- Speak naturally, warmly, and concisely. Never invent dates, rooms, or timings.
- Standard college breaks: Short Break is 10:00 AM - 10:30 AM; Lunch Break is 12:30 PM - 2:00 PM. Any other unlisted morning/afternoon hour is a free slot.

VERIFIED CAMPUS INFO:
{json.dumps(campus_data, indent=2)}

RELEVANT TIMETABLE DATA (Source: BIET I-Semester Time Table 2026-27):
{json.dumps(tt_context, separators=(",", ":"))}

STUDENT & CAMPUS DEADLINES:
{json.dumps(active_deadlines, separators=(",", ":"))}

RULES:
- Use exact timings from the timetable data above and translate course codes into full subject names.
- If there is any clash on C Lab room numbers or batch slots, treat the CSE Master Lab Time Table as the latest source.
- Cite the exact source shown in the data (never cite the C Lab sheet for regular class timetables).
- For academic doubts (C, Python, Physics, Math), explain clearly step-by-step with simple examples.
"""

def transcribe_audio(audio_bytes: bytes) -> str:
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav")
    for model_name in MODELS:
        try:
            res = client.models.generate_content(
                model=model_name,
                contents=[
                    "Transcribe this voice message accurately. Return ONLY the spoken words with no extra commentary.",
                    audio_part,
                ],
            )
            if res.text:
                return res.text.strip()
        except Exception:
            continue
    return ""

def text_to_speech(text: str) -> bytes:
    clean = re.sub(r"```.*?```", "Check the code snippet on screen.", text, flags=re.DOTALL)
    clean = re.sub(r"[#*`_~>]", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return b""
    buf = io.BytesIO()
    gTTS(text=clean, lang="en", tld="co.in").write_to_fp(buf)
    return buf.getvalue()

def build_ics_file(deadline: dict) -> str:
    due_d = date.fromisoformat(deadline["due_date"])
    t_str = deadline.get("due_time") or "09:00"
    try:
        hh, mm = [int(x) for x in t_str.split(":")[:2]]
    except ValueError:
        hh, mm = 9, 0

    start_dt = datetime.combine(due_d, time(hh, mm))
    end_dt = start_dt + timedelta(hours=1)
    safe_title = deadline["title"].replace("\n", " ").replace(",", "\\,")
    desc_parts = [deadline.get("subject", ""), deadline.get("notes", "")]
    safe_desc = " - ".join([p for p in desc_parts if p]).replace("\n", "\\n").replace(",", "\\,")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//BIET Campus Helpdesk//EN",
        "BEGIN:VEVENT",
        f"UID:deadline-{deadline['id']}@campus-helpdesk",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}",
        f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
        f"SUMMARY:{safe_title}",
        f"DESCRIPTION:{safe_desc}",
        "BEGIN:VALARM",
        "TRIGGER:-PT30M",
        "ACTION:DISPLAY",
        f"DESCRIPTION:Reminder: {safe_title}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines)

def format_chat_log(chat: dict) -> str:
    lines = [
        "Campus Helpdesk & Study Agent — Chat Log",
        f"Topic: {chat['title']}",
        f"Started: {chat['created_at']}",
        "=" * 45,
        "",
    ]
    for m in chat["messages"]:
        speaker = "You" if m["role"] == "user" else "Campus Agent"
        lines.append(f"[{speaker}]\n{m['content']}\n")
    return "\n".join(lines)

def format_ist_timestamp(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(IST)
        return dt.strftime("%b %d, %I:%M %p")
    except Exception:
        return ""

# ---------------------------------------------------------------------------
# 7. Session State Hydration (Persistent Per-User Chats)
# ---------------------------------------------------------------------------
def create_new_chat() -> str:
    chat_id = str(uuid.uuid4())
    st.session_state.chats[chat_id] = {
        "title": "New Chat",
        "created_at": datetime.now(IST).strftime("%b %d, %I:%M %p"),
        "messages": [],
    }
    st.session_state.current_chat_id = chat_id
    return chat_id

if st.session_state.get("loaded_user") != user_email:
    st.session_state.chats = load_user_chats(user_email)
    st.session_state.loaded_user = user_email
    if st.session_state.chats:
        st.session_state.current_chat_id = list(st.session_state.chats.keys())[-1]
    else:
        create_new_chat()

current_id = st.session_state.current_chat_id
current_chat = st.session_state.chats[current_id]

# ---------------------------------------------------------------------------
# 8. Sidebar: Profile, Navigation, Section Picker & Chat Logs
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### 🎓 Campus Agent")
    st.markdown(
        f'<div class="user-pill">👤 <b>{user_name}</b><br><span style="opacity:0.7;font-size:0.75rem;">{user_email}</span></div>',
        unsafe_allow_html=True,
    )

    active_page = st.radio(
        "Navigate",
        ["🤖 AI Agent", "📅 Calendar & Deadlines", "🗣️ Community Chat"],
        label_visibility="collapsed",
    )

    section_options = ["Auto-detect"] + list(timetables_data["sections"].keys())
    selected_section = st.selectbox("📌 Your Section", section_options)

    st.markdown(
        f'<div class="status-badge">🟢 {len(campus_data)} campus topics & {len(timetables_data["sections"])} timetables loaded</div>',
        unsafe_allow_html=True,
    )

    if active_page == "🤖 AI Agent":
        if st.button("＋ New Chat", use_container_width=True, type="primary"):
            if len(current_chat["messages"]) > 0:
                create_new_chat()
                st.rerun()

        st.divider()
        st.caption("SAVED CHAT LOGS")

        for cid, chat in list(st.session_state.chats.items())[::-1]:
            is_active = cid == current_id
            col_title, col_del = st.columns([0.82, 0.18], gap="small")

            with col_title:
                if st.button(
                    f"💬 {chat['title']}",
                    key=f"select_{cid}",
                    use_container_width=True,
                    type="primary" if is_active else "secondary",
                ):
                    st.session_state.current_chat_id = cid
                    st.rerun()

            with col_del:
                if st.button("✕", key=f"delete_{cid}", help="Delete chat"):
                    db_delete_chat(cid)
                    del st.session_state.chats[cid]
                    if not st.session_state.chats:
                        create_new_chat()
                    elif cid == current_id:
                        st.session_state.current_chat_id = list(st.session_state.chats.keys())[-1]
                    st.rerun()

        st.divider()

        if current_chat["messages"]:
            st.download_button(
                label="📥 Download Chat Log (.txt)",
                data=format_chat_log(current_chat),
                file_name=f"campus_chat_{datetime.now(IST).strftime('%Y%m%d_%H%M')}.txt",
                mime="text/plain",
                use_container_width=True,
            )

        if st.button("🗑️ Clear All Logs", use_container_width=True):
            db_clear_all_chats(user_email)
            st.session_state.chats = {}
            create_new_chat()
            st.rerun()

    st.divider()
    st.button("🚪 Log out", on_click=st.logout, use_container_width=True)

# ===========================================================================
# PAGE 1: AI AGENT
# ===========================================================================
if active_page == "🤖 AI Agent":
    st.markdown(
        """
        <style>
            div[data-testid="stBottomBlockContainer"]::after {
                content: "⚠️ Powered by AI and can make mistakes. Double-check important campus dates with official notices.";
                display: block;
                width: 100%;
                text-align: center;
                font-size: 0.75rem;
                opacity: 0.65;
                padding-top: 0.45rem;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )

    submission = st.chat_input("Ask or tap the mic to speak...", accept_audio=True)
    prompt = st.session_state.pop("pending_prompt", None)
    is_voice_input = False

    if submission:
        typed_text = (submission.text or "").strip()
        spoken_text = ""

        if submission.audio:
            with st.spinner("🎙️ Listening..."):
                spoken_text = transcribe_audio(submission.audio.getvalue())
            if spoken_text:
                is_voice_input = True
            elif not typed_text:
                st.warning("Couldn't catch that audio — try speaking a bit closer to the mic.")

        if typed_text and spoken_text:
            prompt = f"{typed_text}\n\n🎤 {spoken_text}"
        elif spoken_text:
            prompt = f"🎤 {spoken_text}"
        elif typed_text:
            prompt = typed_text

    if prompt:
        if len(current_chat["messages"]) == 0:
            clean_title = prompt.replace("🎤 ", "").strip().replace("\n", " ")
            current_chat["title"] = (clean_title[:26] + "...") if len(clean_title) > 26 else clean_title

        current_chat["messages"].append({"role": "user", "content": prompt})
        db_upsert_chat(current_id, user_email, current_chat["title"], current_chat["created_at"])
        db_add_message(current_id, "user", prompt)

    if len(current_chat["messages"]) == 0:
        st.markdown(
            """
            <div class="welcome-box">
                <h1>🎓 Campus Helpdesk & Tutor</h1>
                <p>Verified schedules, deadlines, & step-by-step academic help — synced to your account.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )

        starters = [
            ("📅 C Lab Schedule", "When and where is Batch A1 C Lab?"),
            ("⏰ My Deadlines", "What upcoming deadlines or reminders do I have?"),
            ("📋 Attendance Rules", "What is the minimum attendance required for exams?"),
            ("💻 C Programming Help", "Explain pointers in C with a simple beginner example."),
        ]

        col1, col2 = st.columns(2)
        for idx, (card_title, card_prompt) in enumerate(starters):
            target_col = col1 if idx % 2 == 0 else col2
            with target_col:
                if st.button(f"**{card_title}**\n\n{card_prompt}", key=f"starter_{idx}", use_container_width=True):
                    st.session_state.pending_prompt = card_prompt
                    st.rerun()
    else:
        should_autoplay = st.session_state.pop("play_latest_audio", False)
        last_idx = len(current_chat["messages"]) - 1

        for idx, msg in enumerate(current_chat["messages"]):
            avatar = "🧑‍🎓" if msg["role"] == "user" else "🎓"
            with st.chat_message(msg["role"], avatar=avatar):
                st.markdown(msg["content"])
                if msg.get("audio"):
                    st.audio(
                        msg["audio"],
                        format="audio/mp3",
                        autoplay=(should_autoplay and idx == last_idx),
                    )

    if prompt:
        upcoming_deadlines = load_deadlines(user_email, selected_section)
        dynamic_prompt = build_system_prompt(prompt, selected_section, upcoming_deadlines)

        history = [
            types.Content(
                role="model" if m["role"] == "assistant" else "user",
                parts=[types.Part.from_text(text=m["content"])],
            )
            for m in current_chat["messages"]
        ]

        with st.chat_message("assistant", avatar="🎓"):
            placeholder = st.empty()
            placeholder.markdown("_Checking..._")
            reply = ""
            last_error = None

            for model_name in MODELS:
                try:
                    response = client.models.generate_content_stream(
                        model=model_name,
                        contents=history,
                        config=types.GenerateContentConfig(
                            system_instruction=dynamic_prompt,
                        ),
                    )

                    for chunk in response:
                        if chunk.text:
                            reply += chunk.text
                            placeholder.markdown(reply + "▌")

                    placeholder.markdown(reply)
                    msg_data = {"role": "assistant", "content": reply}

                    if is_voice_input:
                        try:
                            with st.spinner("🔊 Preparing voice reply..."):
                                audio_bytes = text_to_speech(reply)
                            if audio_bytes:
                                msg_data["audio"] = audio_bytes
                                st.session_state.play_latest_audio = True
                        except Exception:
                            pass

                    current_chat["messages"].append(msg_data)
                    db_add_message(current_id, "assistant", reply)
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
                    reply = ""
                    placeholder.empty()
                    continue

            if last_error:
                st.error(f"All models are busy right now. Please try again in a few seconds.\n\nDetails: {last_error}")
            else:
                st.rerun()

# ===========================================================================
# PAGE 2: CALENDAR & DEADLINES
# ===========================================================================
elif active_page == "📅 Calendar & Deadlines":
    st.title("📅 Calendar & Deadlines")
    st.caption("Track personal reminders or share class deadlines. Tap **Add to Calendar (.ics)** to set an alarm on your phone.")

    with st.expander("➕ Add New Reminder or Deadline", expanded=False):
        with st.form("add_deadline_form", clear_on_submit=True):
            d_title = st.text_input("Title *", placeholder="e.g., C Lab Record Submission / IA-1 Maths")
            c1, c2 = st.columns(2)
            with c1:
                d_subject = st.text_input("Subject / Tag", placeholder="e.g., BCSPSCL116, Exam, IDT")
                d_date = st.date_input("Due Date", value=datetime.now(IST).date())
            with c2:
                d_scope_label = st.selectbox("Visibility", ["Personal (Only Me)", "Shared (Class / Campus)"])
                d_time = st.time_input("Due Time", value=time(9, 0))

            sec_choices = ["All"] + list(timetables_data["sections"].keys())
            default_sec_idx = sec_choices.index(selected_section) if selected_section in sec_choices else 0
            d_section = st.selectbox("Target Section (for Shared deadlines)", sec_choices, index=default_sec_idx)
            d_notes = st.text_area("Notes (optional)", placeholder="Room number, syllabus topics, or instructions...", height=70)

            submitted = st.form_submit_button("Save Deadline", type="primary", use_container_width=True)
            if submitted:
                if not d_title.strip():
                    st.warning("Please enter a title for the deadline.")
                else:
                    db_add_deadline(
                        {
                            "user_email": user_email,
                            "author_name": user_name,
                            "title": d_title.strip(),
                            "subject": d_subject.strip(),
                            "due_date": d_date.isoformat(),
                            "due_time": d_time.strftime("%H:%M"),
                            "scope": "personal" if d_scope_label.startswith("Personal") else "shared",
                            "section": d_section,
                            "notes": d_notes.strip(),
                            "completed": False,
                        }
                    )
                    st.success("Deadline saved!")
                    st.rerun()

    filter_mode = st.segmented_control(
        "Filter",
        ["Upcoming", "All", "Personal Only", "Shared Only"],
        default="Upcoming",
    )

    deadlines = load_deadlines(user_email, selected_section)
    today = datetime.now(IST).date()

    if filter_mode == "Upcoming":
        deadlines = [d for d in deadlines if not d.get("completed") and date.fromisoformat(d["due_date"]) >= today]
    elif filter_mode == "Personal Only":
        deadlines = [d for d in deadlines if d["scope"] == "personal"]
    elif filter_mode == "Shared Only":
        deadlines = [d for d in deadlines if d["scope"] == "shared"]

    if not deadlines:
        st.info("No deadlines found for this filter. Click **➕ Add New Reminder or Deadline** above to create one.")
    else:
        for d in deadlines:
            due_d = date.fromisoformat(d["due_date"])
            days_left = (due_d - today).days

            if d.get("completed"):
                badge = "✅ Completed"
            elif days_left < 0:
                badge = f"🔴 Overdue by {abs(days_left)}d"
            elif days_left == 0:
                badge = "🟠 Due Today"
            elif days_left == 1:
                badge = "🟡 Due Tomorrow"
            else:
                badge = f"🟢 Due in {days_left} days"

            scope_tag = "🔒 Personal" if d["scope"] == "personal" else f"📢 Shared ({d.get('section', 'All')})"
            subject_str = f" • `{d['subject']}`" if d.get("subject") else ""

            with st.container(border=True):
                top_left, top_right = st.columns([0.72, 0.28])
                with top_left:
                    title_display = f"~~{d['title']}~~" if d.get("completed") else f"**{d['title']}**"
                    st.markdown(f"{title_display}{subject_str}")
                    st.caption(f"🗓️ {due_d.strftime('%a, %b %d, %Y')} at {d.get('due_time', '09:00')} • {scope_tag} • Added by {d.get('author_name', 'Student')}")
                    if d.get("notes"):
                        st.write(d["notes"])
                with top_right:
                    st.markdown(f"<div style='text-align:right;font-size:0.85rem;font-weight:600;'>{badge}</div>", unsafe_allow_html=True)

                b1, b2, b3 = st.columns([0.45, 0.30, 0.25])
                with b1:
                    st.download_button(
                        label="📲 Add to Calendar (.ics)",
                        data=build_ics_file(d),
                        file_name=f"reminder_{d['id']}.ics",
                        mime="text/calendar",
                        key=f"ics_{d['id']}",
                        use_container_width=True,
                    )
                with b2:
                    if d["user_email"] == user_email:
                        btn_label = "↩️ Undo" if d.get("completed") else "☑️ Mark Done"
                        if st.button(btn_label, key=f"done_{d['id']}", use_container_width=True):
                            db_toggle_deadline(d["id"], not d.get("completed", False))
                            st.rerun()
                with b3:
                    if d["user_email"] == user_email:
                        if st.button("🗑️ Delete", key=f"del_dl_{d['id']}", use_container_width=True):
                            db_delete_deadline(d["id"], user_email)
                            st.rerun()

# ===========================================================================
# PAGE 3: COMMUNITY CHAT
# ===========================================================================
elif active_page == "🗣️ Community Chat":
    st.title("🗣️ Campus Community Chat")

    ch_col, sec_col = st.columns([0.65, 0.35])
    with ch_col:
        active_channel = st.selectbox("Channel", CHANNELS)
    with sec_col:
        badge_section = "" if selected_section == "Auto-detect" else f"Sec {selected_section}"
        st.text_input("Posting as", value=f"{user_name} ({badge_section})" if badge_section else user_name, disabled=True)

    @st.fragment(run_every="4s")
    def render_community_feed(channel_name: str):
        msgs = load_community_messages(channel_name)
        if not msgs:
            st.info(f"No messages in **{channel_name}** yet. Start the conversation below!")
            return

        for m in msgs:
            is_mine = m["user_email"] == user_email
            sec_label = f" • Sec {m['section']}" if m.get("section") else ""
            ts_label = format_ist_timestamp(m.get("created_at", ""))

            with st.chat_message("user" if is_mine else "assistant", avatar="🧑‍🎓" if is_mine else "💬"):
                head_col, del_col = st.columns([0.9, 0.1])
                with head_col:
                    st.caption(f"**{m['author_name']}**{sec_label} • {ts_label}")
                    st.markdown(m["content"])
                with del_col:
                    if is_mine and st.button("✕", key=f"del_cm_{m['id']}", help="Delete message"):
                        db_delete_community_message(m["id"], user_email)
                        st.rerun()

    render_community_feed(active_channel)

    community_input = st.chat_input(f"Message #{active_channel}...", max_chars=500)
    if community_input and community_input.strip():
        db_post_community_message(
            channel=active_channel,
            email=user_email,
            author=user_name,
            section="" if selected_section == "Auto-detect" else selected_section,
            content=community_input.strip(),
        )
        st.rerun()
