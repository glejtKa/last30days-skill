"""
Last 30 Days Research - Streamlit App

Searches Reddit and X for recent discussions on any topic.
Deploy on Streamlit Community Cloud with password protection.
"""

import sys
from pathlib import Path

# Add scripts directory to path so we can import the existing library
SCRIPT_DIR = Path(__file__).parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import streamlit as st
from lib import dates, dedupe, env, models, normalize, render, schema, score
from scripts.last30days import run_research

# ---------------------------------------------------------------------------
# Password protection
# ---------------------------------------------------------------------------

def check_password() -> bool:
    """Return True if the user has entered the correct password."""
    # If no password configured in secrets, skip protection
    if "password" not in st.secrets:
        return True

    if "authenticated" not in st.session_state:
        st.session_state.authenticated = False

    if st.session_state.authenticated:
        return True

    st.title("Last 30 Days Research")
    pwd = st.text_input("Password", type="password")
    if st.button("Login"):
        if pwd == st.secrets["password"]:
            st.session_state.authenticated = True
            st.rerun()
        else:
            st.error("Incorrect password")
    return False


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def get_config_from_secrets() -> dict:
    """Build config dict from Streamlit secrets (mirrors env.get_config)."""
    return {
        "OPENAI_API_KEY": st.secrets.get("OPENAI_API_KEY", None),
        "XAI_API_KEY": st.secrets.get("XAI_API_KEY", None),
        "OPENAI_MODEL_POLICY": st.secrets.get("OPENAI_MODEL_POLICY", "auto"),
        "OPENAI_MODEL_PIN": st.secrets.get("OPENAI_MODEL_PIN", None),
        "XAI_MODEL_POLICY": st.secrets.get("XAI_MODEL_POLICY", "latest"),
        "XAI_MODEL_PIN": st.secrets.get("XAI_MODEL_PIN", None),
    }


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def render_reddit_item(item: schema.RedditItem):
    """Render a single Reddit item as Streamlit elements."""
    eng_parts = []
    if item.engagement:
        if item.engagement.score is not None:
            eng_parts.append(f"{item.engagement.score} pts")
        if item.engagement.num_comments is not None:
            eng_parts.append(f"{item.engagement.num_comments} comments")
    eng_str = " | ".join(eng_parts) if eng_parts else ""

    date_str = item.date or "date unknown"
    st.markdown(
        f"**[{item.title}]({item.url})**  \n"
        f"r/{item.subreddit} · {date_str} · Score: {item.score}/100"
        + (f" · {eng_str}" if eng_str else "")
    )
    st.caption(item.why_relevant)
    if item.comment_insights:
        for insight in item.comment_insights[:3]:
            st.markdown(f"- {insight}")


def render_x_item(item: schema.XItem):
    """Render a single X item as Streamlit elements."""
    eng_parts = []
    if item.engagement:
        if item.engagement.likes is not None:
            eng_parts.append(f"{item.engagement.likes} likes")
        if item.engagement.reposts is not None:
            eng_parts.append(f"{item.engagement.reposts} reposts")
    eng_str = " | ".join(eng_parts) if eng_parts else ""

    date_str = item.date or "date unknown"
    st.markdown(
        f"**[@{item.author_handle}]({item.url})**  \n"
        f"{date_str} · Score: {item.score}/100"
        + (f" · {eng_str}" if eng_str else "")
    )
    st.markdown(f"> {item.text[:300]}{'...' if len(item.text) > 300 else ''}")
    st.caption(item.why_relevant)


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------

def main():
    st.set_page_config(page_title="Last 30 Days Research", page_icon="🔍", layout="wide")

    if not check_password():
        return

    st.title("Last 30 Days Research")
    st.caption("Search Reddit & X for what people are saying about any topic in the last 30 days")

    # --- Sidebar settings ---
    with st.sidebar:
        st.header("Settings")
        depth = st.selectbox("Research depth", ["default", "quick", "deep"], index=0)
        sources_option = st.selectbox("Sources", ["auto", "reddit", "x", "both"], index=0)
        max_items = st.slider("Max results per source", 5, 30, 15)

        # Show which API keys are configured
        config = get_config_from_secrets()
        st.divider()
        st.subheader("API Keys")
        if config.get("OPENAI_API_KEY"):
            st.success("OpenAI key configured (Reddit)")
        else:
            st.warning("No OpenAI key (no Reddit)")
        if config.get("XAI_API_KEY"):
            st.success("xAI key configured (X)")
        else:
            st.warning("No xAI key (no X)")

        st.caption("Set API keys in Streamlit secrets")

    # --- Main input ---
    topic = st.text_input("What topic do you want to research?", placeholder="e.g. cursor ai, shadcn ui, ...")

    if st.button("Research", type="primary", disabled=not topic):
        config = get_config_from_secrets()
        available = env.get_available_sources(config)
        sources, error = env.validate_sources(sources_option, available)

        if error and "WebSearch fallback" not in (error or ""):
            st.error(error)
            return

        if sources == "web":
            st.warning("No API keys configured. Add OPENAI_API_KEY and/or XAI_API_KEY in Streamlit secrets to enable Reddit/X search.")
            return

        from_date, to_date = dates.get_date_range(30)
        selected_models = models.get_models(config)

        # Run research with a spinner
        with st.spinner("Searching Reddit & X... this can take 30-60 seconds"):
            (reddit_items, x_items, web_needed,
             raw_openai, raw_xai, raw_reddit_enriched,
             reddit_error, x_error) = run_research(
                topic, sources, config, selected_models,
                from_date, to_date, depth=depth, mock=False
            )

        # Process results (same pipeline as CLI)
        normalized_reddit = normalize.normalize_reddit_items(reddit_items, from_date, to_date)
        normalized_x = normalize.normalize_x_items(x_items, from_date, to_date)
        filtered_reddit = normalize.filter_by_date_range(normalized_reddit, from_date, to_date)
        filtered_x = normalize.filter_by_date_range(normalized_x, from_date, to_date)
        scored_reddit = score.score_reddit_items(filtered_reddit)
        scored_x = score.score_x_items(filtered_x)
        sorted_reddit = score.sort_items(scored_reddit)
        sorted_x = score.sort_items(scored_x)
        deduped_reddit = dedupe.dedupe_reddit(sorted_reddit)
        deduped_x = dedupe.dedupe_x(sorted_x)

        # Build report
        mode_map = {"both": "both", "reddit": "reddit-only", "x": "x-only", "all": "all"}
        mode = mode_map.get(sources, sources)
        report = schema.create_report(topic, from_date, to_date, mode,
                                       selected_models.get("openai"),
                                       selected_models.get("xai"))
        report.reddit = deduped_reddit
        report.x = deduped_x
        report.reddit_error = reddit_error
        report.x_error = x_error

        # Store in session state so results persist
        st.session_state.report = report
        st.session_state.max_items = max_items

    # --- Display results ---
    if "report" in st.session_state:
        report = st.session_state.report
        limit = st.session_state.get("max_items", 15)

        st.divider()
        st.subheader(f"Results: {report.topic}")
        st.caption(f"{report.range_from} to {report.range_to} · Mode: {report.mode}")

        col1, col2 = st.columns(2)

        with col1:
            st.markdown("### Reddit")
            if report.reddit_error:
                st.error(report.reddit_error)
            elif not report.reddit:
                st.info("No Reddit results found")
            else:
                st.caption(f"{len(report.reddit)} threads found")
                for item in report.reddit[:limit]:
                    render_reddit_item(item)
                    st.divider()

        with col2:
            st.markdown("### X")
            if report.x_error:
                st.error(report.x_error)
            elif not report.x:
                st.info("No X results found")
            else:
                st.caption(f"{len(report.x)} posts found")
                for item in report.x[:limit]:
                    render_x_item(item)
                    st.divider()

        # Downloadable markdown report
        md_report = render.render_full_report(report)
        st.download_button("Download full report (Markdown)", md_report,
                          file_name=f"last30days_{report.topic.replace(' ', '_')}.md",
                          mime="text/markdown")


if __name__ == "__main__":
    main()
