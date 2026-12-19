"""
Beautiful summary viewer with multiple output formats.
"""
import json
import re
from html import escape
from pathlib import Path
from typing import Optional
from dataclasses import dataclass

from rich.console import Console
from rich.panel import Panel
from rich.markdown import Markdown
from rich.table import Table
from rich.tree import Tree
from rich.text import Text
from rich import box
from markdown_it import MarkdownIt

from config import DATA_DIR

HTML_EXPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


@dataclass
class KeyPoint:
    topic: str
    summary: str
    original_quote: str
    timestamp: str = ""


@dataclass
class Summary:
    episode_id: str
    title: str
    overview: str
    key_points: list
    topics: list
    takeaways: list


def normalize_summary_markdown(value: str) -> str:
    """Keep Chinese emphasis readable without changing quoted/code evidence."""
    parts = re.split(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)', value)
    for index in range(0, len(parts), 2):
        parts[index] = re.sub(r'(?<!\\)\*\*(?=\S)([^*\n]+?)([，。；：！？、,.!?;:]+)\*\*(?=[^\W_])',
                              r'**\1**\2', parts[index])
    return ''.join(parts)


def load_summary(episode_id: str) -> Optional[Summary]:
    """Load a summary from file."""
    summary_path = DATA_DIR / "summaries" / f"{episode_id}.json"
    if not summary_path.exists():
        return None
    
    with open(summary_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    
    key_points = [
        KeyPoint(
            topic=kp.get("topic", ""),
            summary=kp.get("summary", ""),
            original_quote=kp.get("original_quote", ""),
            timestamp=kp.get("timestamp", ""),
        )
        for kp in data.get("key_points", [])
    ]
    
    return Summary(
        episode_id=data.get("episode_id", episode_id),
        title=data.get("title", ""),
        overview=data.get("overview", ""),
        key_points=key_points,
        topics=data.get("topics", []),
        takeaways=data.get("takeaways", []),
    )


def display_summary_rich(summary: Summary, console: Console):
    """Display summary with beautiful Rich formatting."""
    
    # Title
    console.print()
    console.print(Panel(
        Text(summary.title, style="bold white", justify="center"),
        title="📻 Podcast Summary",
        title_align="left",
        border_style="blue",
        padding=(1, 2),
    ))
    
    # Overview
    console.print()
    console.print(Panel(
        summary.overview,
        title="📝 Overview",
        title_align="left",
        border_style="green",
        padding=(1, 2),
    ))
    
    # Topics as a horizontal list
    console.print()
    topics_text = Text()
    for i, topic in enumerate(summary.topics):
        if i > 0:
            topics_text.append("  •  ", style="dim")
        topics_text.append(topic, style="cyan")
    console.print(Panel(
        topics_text,
        title="🏷️ Topics",
        title_align="left",
        border_style="cyan",
        padding=(0, 2),
    ))
    
    # Key Points grouped by topic
    console.print()
    console.print("[bold magenta]💡 Key Points[/bold magenta]")
    console.print()
    
    # Group key points by topic
    topics_map = {}
    for kp in summary.key_points:
        if kp.topic not in topics_map:
            topics_map[kp.topic] = []
        topics_map[kp.topic].append(kp)
    
    for topic, points in topics_map.items():
        # Topic header
        console.print(f"  [bold cyan]▸ {topic}[/bold cyan]")
        console.print()
        
        for i, kp in enumerate(points, 1):
            # Summary
            console.print(f"    [white]{kp.summary}[/white]")
            
            # Original quote (truncated if too long)
            if kp.original_quote:
                quote = kp.original_quote
                if len(quote) > 200:
                    quote = quote[:200] + "..."
                console.print(f"    [dim italic]「{quote}」[/dim italic]")
            
            console.print()
    
    # Takeaways
    console.print(Panel(
        "\n".join(f"✓ {t}" for t in summary.takeaways),
        title="🎯 Takeaways",
        title_align="left",
        border_style="yellow",
        padding=(1, 2),
    ))
    
    console.print()


def display_summary_compact(summary: Summary, console: Console):
    """Display a compact version of the summary."""
    
    console.print(f"\n[bold]{summary.title}[/bold]\n")
    console.print(summary.overview)
    
    console.print("\n[bold]Key Points:[/bold]")
    for i, kp in enumerate(summary.key_points, 1):
        console.print(f"  {i}. {kp.summary}")
    
    console.print("\n[bold]Takeaways:[/bold]")
    for t in summary.takeaways:
        console.print(f"  • {t}")


def export_markdown(summary: Summary) -> str:
    """Export summary as Markdown."""
    lines = []
    
    # Title
    lines.append(f"# {summary.title}")
    lines.append("")
    
    # Overview
    lines.append("## Overview")
    lines.append("")
    lines.append(normalize_summary_markdown(summary.overview))
    lines.append("")
    
    # Topics
    lines.append("## Topics")
    lines.append("")
    for topic in summary.topics:
        lines.append(f"- {topic}")
    lines.append("")
    
    # Key Points grouped by topic
    lines.append("## Key Points")
    lines.append("")
    
    # Group by topic
    topics_map = {}
    for kp in summary.key_points:
        if kp.topic not in topics_map:
            topics_map[kp.topic] = []
        topics_map[kp.topic].append(kp)
    
    for topic, points in topics_map.items():
        lines.append(f"### {topic}")
        lines.append("")
        
        for kp in points:
            lines.append(normalize_summary_markdown(kp.summary))
            lines.append("")
            if kp.original_quote:
                if kp.timestamp:
                    lines.append(f"Source · {kp.timestamp}")
                    lines.append("")
                lines.extend(f"> {line}" for line in kp.original_quote.splitlines())
                lines.append("")
    
    # Takeaways
    lines.append("## Takeaways")
    lines.append("")
    for t in summary.takeaways:
        lines.append(f"- ✓ {normalize_summary_markdown(t)}")
    lines.append("")
    
    return "\n".join(lines)


# The sandboxed export cannot load the app's styles or run scripts. Keep a
# standalone Classic default and use the reader tokens supplied by the app.
_EXPORT_STYLE = """
:root {
    color-scheme: dark;
    --ui-bg: #0f172a; --ui-text: #e2e8f0; --ui-secondary: #b0bdcf;
    --ui-border: #2e3c52; --ui-accent: #b7c1ff; --ui-surface: #1b2534;
    --prose: #c4cdda; --measure: 820px;
    --sans: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
    --publication-serif: Georgia, 'Times New Roman', 'Noto Serif SC', 'Songti SC', 'Noto Serif CJK SC', serif;
}
:root[data-theme="light"] {
    color-scheme: light;
    --ui-bg: #f5f7fb; --ui-text: #253247; --ui-secondary: #526176;
    --ui-border: #dbe2ec; --ui-accent: #5148ae; --ui-surface: #edf1f7;
    --prose: #344156;
}
:root[data-design="editorial"] { --measure: 760px; --prose: var(--ui-text); }
* { box-sizing: border-box; }
body {
    margin: 0; padding: 36px 24px 72px; overflow-wrap: anywhere;
    font: 16px/1.8 var(--sans); background: var(--ui-bg); color: var(--prose);
}
main { max-width: var(--measure); margin: auto; }
nav { display: none; }
@media (min-width: 1171px) {
    body:has(nav) { display: grid; grid-template-columns: 180px var(--measure); gap: 40px; justify-content: center; }
    main { margin: 0 auto; width: 100%; min-width: 0; }
    nav { display: block; position: sticky; top: 24px; align-self: start; max-height: calc(100vh - 48px); overflow: auto; font: 12px/1.65 var(--sans); }
    nav strong { display: block; margin: 0 10px 14px; }
    nav a { display: block; padding: 8px 10px; color: var(--ui-secondary); text-decoration: none; border-left: 2px solid transparent; }
    nav a:hover, nav a:focus-visible { color: var(--ui-accent); border-color: currentColor; background: var(--ui-surface); }
}
h1, h2, h3, h4, strong { color: var(--ui-text); }
h1 { margin: 12px 0 18px; font-size: 27px; letter-spacing: -.025em; line-height: 1.5; }
h2, h3 { font-size: 20px; font-weight: 600; line-height: 1.65; margin: 0 0 16px; }
h3 { margin: 24px 0 20px; }
h4 { font-size: 17px; margin: 20px 0 12px; }
.meta, .number, summary { font: 12px/1.65 var(--sans); color: var(--ui-secondary); }
.number { color: var(--ui-accent); margin-right: 12px; }
header, section, .topic-section { padding-bottom: 24px; margin-bottom: 28px; border-bottom: 1px solid var(--ui-border); scroll-margin-top: 24px; }
.core { border: 0; border-left: 2px solid var(--ui-accent); padding: 0 0 0 22px; }
.core h2 { color: var(--ui-accent); font-size: 14px; }
.key-point + .key-point { margin-top: 28px; }
p, ul, ol { margin: 0 0 1em; }
p:last-child, ul:last-child, ol:last-child { margin-bottom: 0; }
ul, ol { padding-left: 1.4em; }
li + li { margin-top: 12px; }
a, li::marker { color: var(--ui-accent); }
a:focus-visible, summary:focus-visible { outline: 2px solid var(--ui-accent); outline-offset: 3px; }
table { display: block; overflow-x: auto; border-collapse: collapse; margin: 1em 0; font-size: .9em; }
th, td { min-width: 100px; border: 1px solid var(--ui-border); padding: 8px 12px; text-align: left; }
th, pre, .quote { background: var(--ui-surface); }
pre { overflow: auto; padding: 16px; }
[data-theme="light"] pre { color: #111; }
.quote { margin-top: 12px; border-radius: 9px; }
summary { font-size: 13px; padding: 12px 16px; cursor: pointer; }
summary:hover { color: var(--ui-accent); }
blockquote { color: var(--ui-secondary); border-left: 2px solid var(--ui-accent); margin: 12px 0; padding-left: 14px; }
.quote blockquote { white-space: pre-wrap; font: 14px/1.85 var(--sans); margin: 0 16px; }
.quote[open] { padding-bottom: 16px; }
[data-design="editorial"] body { font: 18px/2 var(--publication-serif); }
[data-design="editorial"] h1 { font-size: 40px; letter-spacing: -.7px; font-weight: 600; }
[data-design="editorial"] :is(h2,h3) { font-size: 25px; }
[data-design="editorial"] h4 { font-size: 21px; }
[data-design="editorial"] .quote { border-radius: 3px; }
[data-design="editorial"] .core { border: 0; border-bottom: 1px solid var(--ui-border); padding: 0 0 24px; }
[data-design="editorial"] .core h2 { font-size: 14px; }
@media (max-width: 767px) {
    body { padding: 22px 20px 48px; }
    h1 { font-size: 24px; }
    [data-design="editorial"] body { font-size: 17px; }
    [data-design="editorial"] h1 { font-size: 31px; line-height: 1.55; }
    [data-design="editorial"] :is(h2,h3) { font-size: 23px; }
}
"""


def export_html(summary: Summary) -> str:
    """Render a standalone reader with escaped source text and no scripts."""
    markdown = MarkdownIt('commonmark', {'html': False}).enable('table')

    def render(value):
        return markdown.render(normalize_summary_markdown(value))

    intro = re.fullmatch(r'\s*### (?:核心结论|Key conclusions)\s*\r?\n(.*?)^### (?:节目概览|Episode overview)\s*\r?\n(.*)',
                         summary.overview, re.M | re.S)
    overview = intro[2].strip() if intro else summary.overview.strip()
    contents, body = [], []

    def section(anchor, label, content):
        if not content.strip():
            return
        contents.append(f'<a href="#{anchor}">{escape(label)}</a>')
        body.append(f'<section class="{anchor}" id="{anchor}"><h2>{escape(label)}</h2>{content}</section>')

    if intro:
        section('core', '核心结论', render(intro[1].strip()))
    section('overview', 'Overview', render(overview))

    # Follow the reader's chapter order, including unlisted points.
    groups = {topic: [] for topic in summary.topics}
    for point in summary.key_points:
        groups.setdefault(point.topic, []).append(point)
    chapters = [(topic, points) for topic, points in groups.items() if points]
    if chapters:
        body.append('<h2>Key Points by Topic</h2>')
    for number, (topic, points) in enumerate(chapters, 1):
        contents.append(f'<a href="#topic-{number}">{escape(topic)}</a>')
        body.append(f'<section class="topic-section" id="topic-{number}">'
                    f'<h3><span class="number">{number:02}</span>{escape(topic)}</h3>')
        for point in points:
            body.append(f'<div class="key-point"><div class="summary">{render(point.summary)}</div>')
            if point.original_quote:
                time = ' · ' + escape(point.timestamp) if point.timestamp else ''
                body.append(f'<details class="quote"><summary>查看转写原话{time}</summary>'
                            f'<blockquote>{escape(point.original_quote)}</blockquote></details>')
            body.append('</div>')
        body.append('</section>')

    items = ''.join(f'<li>{render(text)}</li>' for text in summary.takeaways if text.strip())
    if items:
        section('takeaways', 'Takeaways', f'<ul>{items}</ul>')
    nav = '<nav aria-label="Contents"><strong>Contents</strong>' + ''.join(contents) + '</nav>' if contents else ''
    return f'''<!DOCTYPE html>
<html lang="zh">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="Content-Security-Policy" content="{HTML_EXPORT_CSP}">
    <meta name="referrer" content="no-referrer">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{escape(summary.title)}</title>
    <style>{_EXPORT_STYLE}</style>
</head>
<body>
    {nav}
    <main>
        <header><div class="meta">Podcast summary</div><h1>{escape(summary.title)}</h1></header>
        {''.join(body)}
    </main>
</body>
</html>
'''


def list_summaries() -> list:
    """List all available summaries."""
    summaries_dir = DATA_DIR / "summaries"
    if not summaries_dir.exists():
        return []
    
    summaries = []
    for path in summaries_dir.glob("*.json"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                summaries.append({
                    "id": path.stem,
                    "title": data.get("title", "Unknown"),
                    "topics_count": len(data.get("topics", [])),
                    "key_points_count": len(data.get("key_points", [])),
                })
        except:
            pass
    
    return summaries
