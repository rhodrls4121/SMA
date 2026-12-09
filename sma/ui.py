import gradio as gr


def build_theme():
    return gr.themes.Soft(
        primary_hue="blue",
        neutral_hue="slate",
        font=("Pretendard", "Noto Sans KR", "Malgun Gothic", "system-ui", "sans-serif"),
    ).set(
        body_background_fill="#f5f7fb", body_background_fill_dark="#0d1220",
        body_text_color="#17233a", body_text_color_dark="#ebf1fb",
        body_text_color_subdued="#53627a", body_text_color_subdued_dark="#a4b1c6",
        background_fill_primary="#ffffff", background_fill_primary_dark="#151d2d",
        background_fill_secondary="#f0f4fa", background_fill_secondary_dark="#1b2639",
        border_color_primary="#dce4f0", border_color_primary_dark="#344158",
        color_accent="#245ac7", color_accent_soft="#e8f0ff", color_accent_soft_dark="#233d6b",
        block_background_fill="#ffffff", block_background_fill_dark="#151d2d",
        block_label_background_fill="#edf3ff", block_label_background_fill_dark="#263c60",
        block_label_text_color="#32518b", block_label_text_color_dark="#cfdef9",
        input_background_fill="#ffffff", input_background_fill_dark="#111827",
        input_border_color="#dce4f0", input_border_color_dark="#3d4a61",
        input_shadow="none", input_shadow_focus="none",
        link_text_color="#214daf", link_text_color_dark="#a9c6ff",
        button_primary_background_fill="#245ac7", button_primary_background_fill_dark="#315dcc",
        button_primary_background_fill_hover="#1b469f", button_primary_background_fill_hover_dark="#2851b6",
        button_secondary_background_fill="#ffffff", button_secondary_background_fill_dark="#1b2639",
        button_secondary_background_fill_hover="#eff4ff", button_secondary_background_fill_hover_dark="#2a3a55",
        button_primary_shadow="none", button_secondary_shadow="none",
    )


CSS = """
.gradio-container { max-width: 1320px !important; padding: clamp(12px, 2.2vw, 28px) !important; }
#sma-header { align-items: center; gap: 14px; padding: 16px 24px; }
#sma-header, .sma-panel {
    background: var(--background-fill-primary);
    border: 1px solid var(--border-color-primary);
    border-radius: 18px;
    box-shadow: 0 8px 26px rgb(15 32 60 / 5%);
}
#masthead h1 { margin: 0 0 5px; font-size: clamp(1.55rem, 3vw, 2.15rem); font-weight: 750; }
#masthead p, #providers p { margin: 0; color: var(--body-text-color-subdued); }
#providers { font-size: .85rem; word-break: keep-all; overflow-wrap: anywhere; }
#sma-theme-control { flex: 0 0 auto !important; align-self: center; width: auto; }
#sma-theme-button {
    min-width: 108px; min-height: 36px; padding: 6px 13px; border-radius: 999px;
    border: 1px solid var(--border-color-primary); color: var(--body-text-color);
    background: var(--background-fill-secondary); cursor: pointer; font-weight: 650;
}
#sma-theme-button:hover, #sma-theme-button[aria-pressed="true"] { background: var(--color-accent-soft); }
#sma-theme-button:focus-visible { outline: 2px solid var(--color-accent); outline-offset: 3px; }
#sma-calendar-controls { align-items: center; padding: 0 3px; }
#sma-calendar-controls p { margin: 0; color: var(--body-text-color-subdued); }
#sma-calendar-login { min-height: 36px; padding: 7px 14px; white-space: nowrap; }
#sma-workspace { align-items: flex-start; gap: 18px; }
.sma-panel { padding: clamp(14px, 2vw, 22px); }
#preview { align-self: flex-start; }
#preview h2 { margin: 0; font-size: 1.2rem; }
#sma-preview-title, #sma-examples { overflow: visible; }
#draft-summary {
    padding: 14px 16px; border: 1px solid var(--border-color-primary); border-radius: 12px;
    background: var(--background-fill-secondary);
}
#draft-summary h3 { margin-top: 0; }
#draft-summary blockquote { padding: 8px 12px; border-inline-start: 3px solid var(--color-accent); }
#draft-summary p { margin-block: 0 8px; }
#schedule-chat button:is([aria-label="대화 지우기"], [title="대화 지우기"],
                        [aria-label="Clear chat"], [title="Clear chat"]) { display: none !important; }
@media (max-width: 640px) {
    #sma-header { padding: 14px 16px; }
    #sma-header, .sma-panel { border-radius: 13px; }
    #sma-workspace { gap: 12px; }
}
"""

HEAD = """
<meta name="google" content="notranslate">
<script>
(() => {
    document.documentElement.lang = 'ko';
    document.documentElement.setAttribute('translate', 'no');
    const preference = 'sma-color-theme';
    const isTheme = (value) => value === 'light' || value === 'dark';
    let saved;
    try { saved = localStorage.getItem(preference); } catch {}
    const url = new URL(location.href);
    const requested = url.searchParams.get('__theme');
    let theme = isTheme(requested) ? requested : isTheme(saved) ? saved : 'light';
    function updateTheme() {
        url.searchParams.set('__theme', theme);
        history.replaceState(history.state, '', url);
        document.body?.classList.toggle('dark', theme === 'dark');
        document.getElementById('sma-theme-button')?.setAttribute('aria-pressed', String(theme === 'dark'));
    }
    updateTheme();
    const mount = new MutationObserver(() => {
        if (!document.getElementById('sma-theme-button')) return;
        updateTheme();
        mount.disconnect();
    });
    mount.observe(document.documentElement, {childList: true, subtree: true});
    document.addEventListener('click', (event) => {
        if (!event.target.closest?.('#sma-theme-button')) return;
        theme = theme === 'dark' ? 'light' : 'dark';
        try { localStorage.setItem(preference, theme); } catch {}
        updateTheme();
    });
})();
</script>
"""
