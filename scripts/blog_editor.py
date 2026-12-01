#!/usr/bin/env python3
"""Automated blog editor for niquit.app.

Architecture (per topic):
  1. ONE shared research call     -> universal numbered facts with sources + tiers,
                                      detects which langs need local context
  2. Targeted local searches      -> only for languages that actually need
                                      country-specific data
  3. 5 parallel write calls       -> each gets shared facts + its local addon
  4. 5 parallel audit calls       -> independent, search-backed fact + source audit
                                      per language file (see AUDIT_SYSTEM)
  5. Cross-language consistency   -> after all 5 languages exist, flag any fact
                                      whose named source disagrees across languages
  6. Self-correction + escalation -> up to 2 search-backed attempts to re-attribute
                                      (or remove) each flagged citation; unresolved
                                      Tier-3 or UNK findings open a GitHub Issue
"""

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import anthropic
import yaml
from slugify import slugify

import pipeline_status
from link_validator import validate_links

# -- paths --------------------------------------------------------------------

REPO_ROOT    = Path(__file__).parent.parent
BLOG_DIR     = REPO_ROOT / 'src' / 'content' / 'blog'
IMAGES_DIR   = REPO_ROOT / 'public' / 'images' / 'blog'
BACKLOG_PATH = REPO_ROOT / 'BLOG_TOPIC_BACKLOG.md'
VOICE_GUIDE  = REPO_ROOT / 'docs' / 'CONTENT_VOICE_GUIDE.md'
AUDIT_DIR    = REPO_ROOT / 'docs' / 'fact-audits'

# -- config ---------------------------------------------------------------------

RESEARCH_MODEL = 'claude-haiku-4-5'   # research + audit + fix: speed and cost
WRITE_MODEL    = 'claude-sonnet-5'    # article writing: quality matters

BATCH_SIZE = int(os.environ.get('BATCH_SIZE', '3'))  # topics per run

LANGUAGES = ['en', 'ru', 'de', 'es', 'fr']

LANG_LABELS = {
    'en': 'English-speaking audience (global)',
    'ru': 'Russian-speaking audience (Russia)',
    'de': 'German-speaking audience (Germany, Austria, Switzerland)',
    'es': 'Spanish-speaking audience (Spain and Latin America)',
    'fr': 'French-speaking audience (France and Francophone countries)',
}

LANG_NAMES = {
    'en': 'English',
    'ru': 'Russian (Русский)',
    'de': 'German (Deutsch)',
    'es': 'Spanish (Español)',
    'fr': 'French (Français)',
}

CLUSTER_ICONS = {
    'A': '\U0001f343',
    'B': '\U0001f4a8',
    'C': '\U0001f6ac',
    'D': '\U0001f3af',
    'E': '\U0001f9e0',
    'F': '❤️',
    'G': '⚡',
    'H': '\U0001f52e',
}

# Short category kicker shown on each cover (ТЗ: cards were reading as
# duplicated/generic - every topic in a cluster shared the exact same emoji
# with no other visual distinction). Cluster is a real topical grouping
# (see BLOG_TOPIC_BACKLOG.md), not just a batch id, so it doubles as a label.
CLUSTER_LABELS = {
    'A': 'NICOTINE POUCHES',
    'B': 'VAPING',
    'C': 'QUITTING SMOKING',
    'D': 'MULTI-PRODUCT',
    'E': 'TRIGGERS & MIND',
    'F': 'BODY & COST',
    'G': 'SURVIVAL GUIDE',
    'H': 'MYTHS',
}

# Per-topic icon, keyed by the stable topic id from BLOG_TOPIC_BACKLOG.md.
# CLUSTER_ICONS above is now only the fallback for a topic id not yet listed
# here (e.g. a brand-new topic before this map is updated) - every topic
# actually in the backlog gets its own icon so 4 covers in the same cluster
# no longer look identical.
TOPIC_ICONS = {
    'A-01': '\U0001f50d', 'A-02': '\U0001f5fa', 'A-03': '⚖️', 'A-04': '⚠️',
    'B-01': '\U0001f9ed', 'B-02': '\U0001f52c', 'B-03': '\U0001f517', 'B-04': '\U0001f94a',
    'C-01': '❄️', 'C-02': '\U0001f4c5', 'C-03': '\U0001f32a️', 'C-04': '\U0001f504',
    'D-01': '\U0001f500', 'D-02': '\U0001f9ec', 'D-03': '\U0001f9e9',
    'E-01': '⏱️', 'E-02': '\U0001f30a', 'E-03': '\U0001f525', 'E-04': '\U0001f300',
    'F-01': '\U0001fac1', 'F-02': '\U0001f9e0', 'F-03': '\U0001f4b8',
    'G-01': '⏳', 'G-02': '⏰', 'G-03': '\U0001f9d8',
    'H-01': '\U0001f4ad', 'H-02': '\U0001f6ab', 'H-03': '❓',
}

NAVY  = '#0A1A33'
PANEL = '#0F2244'
CORAL = '#FF6B5C'
CYAN  = '#35C6D8'

# -- blocked sources (Tier 3, hard block, never cite regardless of convenience) --
# Rule: never cite a site that sells nicotine products OR is a competing quit app.
# Source: AI_EDITOR_SOURCE_VETTING_SPEC.md
# This is a fast, free, pre-write filter. The independent post-write audit below
# (AUDIT_SYSTEM) is what actually catches names not on this fixed list.

BLOCKED_SOURCES: list[str] = [
    # Nicotine retailers
    'juicefly', 'juicefly.com',
    # Competing quit apps / products
    'quitwithjones', 'jones quit', 'jones quit app', 'quit with jones',
    'quitnic',        # competing app, not the 2021 Bonevski RCT in Nicotine & Tobacco Research
    'smoke free app', 'smokefreeglobal',
    'kwit app', 'kwit.app',
    'tobaccostopswithme', 'tobacco stops with me',  # nicotine sales / quit-product hybrid
    'the ex program', 'ex program',   # Truth Initiative's own cessation app, not the org itself
    'villa treatment center',         # for-profit rehab clinic, content written to attract clients
    'ethra',                          # harm-reduction advocacy group's own self-selected survey
    'charlie health',                 # for-profit telehealth mental-health treatment provider
    'quit smoking advisor',           # affiliate site monetizing quit-program comparisons
    'quit smoking community',         # The EX Program's own community page
    "allen carr's easyway", 'allen carr easyway', 'allen carr\'s easy way',  # paid quit-smoking program
    # Found cited in published articles during the 2026-10-10 source audit:
    'northerner', 'hitsnus',                        # snus / pouch retailers
    'nectr energy', 'nicorette', 'nicozon',         # sell pouches, NRT or related products
    'vaping360', 'vapor technology association',    # vape affiliate site, vape industry trade group
    'smoke tracker', 'thevapequit', 'craving toolkit',  # competing quit apps / programs
    'drug test panels',                             # sells drug tests
    # Not sources at all (encyclopedia, AI search, AI content farms, symptom-checker app):
    'wikipedia', 'consensus academic', 'consensus.app', 'scienceinsights', 'science insights',
    'biology insights', 'massivebio', 'apollo health', 'ubie health', 'neurolaunch',
    'the neuro times', 'neuroscience research institute',
    # Retailers and an AI health site found cited in the A-13 draft (2026-12-01 review):
    'pouchspot', 'snusoutlet', 'haypp', 'august ai',
]

# Human-readable names for the same entries (matched case-insensitively in research text).
BLOCKED_SOURCE_PATTERNS: list[str] = [s.lower() for s in BLOCKED_SOURCES]


def check_blocked_sources(text: str) -> list[str]:
    """Scan research text for blocked Tier-3 sources.
    Returns list of blocked names found; empty list = clean.
    """
    lower = text.lower()
    return [pat for pat in BLOCKED_SOURCE_PATTERNS if pat in lower]


# -- mechanical style rules (no AI, binary pass/fail) --------------------------
# These are checked by code after writing, before saving.
# Source: CONTENT_VOICE_GUIDE.md section 2 (em-dash) and section 4 (banned patterns).

EM_DASH_RE = re.compile(r'\s*—\s*')  # always auto-fixed, never flagged

BANNED_PHRASES: dict[str, list[str]] = {
    'en': [
        "in today's world",
        "in this article, we will",
        "in this article we will",
        "let's dive into",
        "let's explore",
        "on one hand",
        "so remember:",
        "it is worth noting",
        "it's worth noting",
    ],
    'ru': [
        "в современном мире",
        "в этой статье мы рассмотрим",
        "в данной статье",
        "давайте разберёмся",
        "давайте рассмотрим",
        "с одной стороны",
        "таким образом,",   # as filler; trailing comma avoids false positives
    ],
    'de': [
        "heutzutage",
        "in diesem artikel",
        "in diesem artikel werden wir",
        "auf der einen seite",
        "zusammenfassend lässt sich sagen",
    ],
    'es': [
        "en el mundo actual",
        "en este artículo",
        "en este artículo vamos a",
        "por un lado",
        "en resumen,",
    ],
    'fr': [
        "de nos jours",
        "dans cet article",
        "d'un côté",
        "en conclusion,",
        "pour conclure,",
    ],
}


def fix_em_dashes(text: str) -> tuple[str, int]:
    """Auto-replace em-dashes with commas. Returns (fixed_text, count_replaced)."""
    fixed, n = EM_DASH_RE.subn(', ', text)
    return fixed, n


def style_check(text: str, lang: str) -> list[str]:
    """Code-only check (no AI, no cost). Returns list of violations; empty = passed.
    Em-dash is NOT checked here; it is auto-fixed before this call.
    Only banned phrases require flagging (they need a rewrite, not a simple sub).
    """
    lower = text.lower()
    return [
        f'banned phrase: "{phrase}"'
        for phrase in BANNED_PHRASES.get(lang, [])
        if phrase in lower
    ]


# Source: CONTENT_VOICE_GUIDE.md body-length requirement.
WORD_COUNT_MIN = 800
WORD_COUNT_MAX = 1200


def word_count_check(text: str) -> list[str]:
    """Code-only check (no AI, no cost). Flags drafts outside the required word range.
    Catches silent short-generation failures (e.g. a language coming back at a fraction
    of the required length) that would otherwise only surface on manual review.
    """
    count = len(text.split())
    if count < WORD_COUNT_MIN or count > WORD_COUNT_MAX:
        return [f'word count {count} outside required {WORD_COUNT_MIN}-{WORD_COUNT_MAX} range']
    return []


# -- backlog --------------------------------------------------------------------

BACKLOG_RE = re.compile(r'<!--BACKLOG\n(.*?)BACKLOG-->', re.DOTALL)


def load_backlog() -> list[dict]:
    content = BACKLOG_PATH.read_text(encoding='utf-8')
    m = BACKLOG_RE.search(content)
    if not m:
        raise RuntimeError(f'No <!--BACKLOG ... BACKLOG--> block in {BACKLOG_PATH}')
    return yaml.safe_load(m.group(1))['topics']


def save_backlog(topics: list[dict]) -> None:
    def _normalize(obj):
        if isinstance(obj, (datetime.date, datetime.datetime)):
            return obj.isoformat()
        if isinstance(obj, dict):
            return {k: _normalize(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_normalize(v) for v in obj]
        return obj

    normalized = _normalize(topics)
    new_yaml = yaml.dump(
        {'topics': normalized},
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    content = BACKLOG_PATH.read_text(encoding='utf-8')
    new_block = f'<!--BACKLOG\n{new_yaml}BACKLOG-->'
    new_content = BACKLOG_RE.sub(new_block, content, count=1)
    BACKLOG_PATH.write_text(new_content, encoding='utf-8')


# -- git helpers ----------------------------------------------------------------
# Shared by blog_editor.py itself and by retro_audit.py / steps456_existing.py
# (which import these from here). Committing and pushing after each unit of
# work, not once at the end, matters because a later crash must not lose
# earlier, already-finished, already-paid-for work: this is exactly what
# happened to blog_editor.py's own regular run on 2026-07-27, where topics
# E-03 and E-04 drafted successfully but were never pushed because the whole
# script exited(1) when the third topic (F-01) failed, and the workflow's
# single end-of-run commit step wasn't even `if: always()`.

def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['git', *args], cwd=REPO_ROOT, capture_output=True, text=True,
    )


def _configure_git_identity(bot_name: str = 'Blog Editor Bot') -> None:
    _git('config', 'user.name', bot_name)
    _git('config', 'user.email', 'jelissei.levin@gmail.com')


def commit_and_push(paths: list[str], message: str) -> bool:
    """Stage and commit exactly the given paths, then push. Returns True if a
    commit was made and pushed (or there was nothing new to commit), False if
    git itself failed.
    """
    add = _git('add', *paths)
    if add.returncode != 0:
        print(f'  WARNING: git add failed: {add.stderr.strip()}', file=sys.stderr)
        return False

    diff = _git('diff', '--cached', '--quiet')
    if diff.returncode == 0:
        print('  (nothing new to commit)', flush=True)
        return True

    commit = _git('commit', '-m', message)
    if commit.returncode != 0:
        print(f'  WARNING: git commit failed: {commit.stderr.strip()}', file=sys.stderr)
        return False

    pull = _git('pull', '--rebase', 'origin', 'master')
    if pull.returncode != 0:
        print(f'  WARNING: git pull --rebase failed: {pull.stderr.strip()}', file=sys.stderr)
        return False

    push = _git('push')
    if push.returncode != 0:
        print(f'  WARNING: git push failed: {push.stderr.strip()}', file=sys.stderr)
        return False

    print(f'  committed and pushed: {message}', flush=True)
    return True


def get_published_articles(topics: list[dict]) -> list[dict]:
    """Return list of published articles for internal linking."""
    return [
        {'title_en': t['title_en'], 'slug': slugify(t['title_en'])}
        for t in topics if t.get('status') == 'published'
    ]


def get_cluster_prior_articles(topics: list[dict], cluster: str, current_id: str) -> list[str]:
    """Return titles of already-drafted/published articles in the same cluster."""
    return [
        t['title_en']
        for t in topics
        if t.get('cluster') == cluster
        and t.get('status') in ('drafted', 'published')
        and t['id'] != current_id
    ]


# -- SVG cover --------------------------------------------------------------------

def generate_svg(topic_id: str, cluster: str) -> str:
    seed   = int(hashlib.md5(topic_id.encode()).hexdigest()[:8], 16)
    ox     = (seed % 41) - 20
    oy     = ((seed >> 8) % 41) - 20
    rot    = ((seed >> 16) % 31) - 15
    icon   = TOPIC_ICONS.get(topic_id) or CLUSTER_ICONS.get(cluster, '\U0001f4dd')
    # XML-escape: two of the eight labels contain a literal "&" ("TRIGGERS &
    # MIND", "BODY & COST"), which is invalid unescaped inside SVG/XML text
    # and silently breaks the whole file (browsers just show a broken image,
    # no console error) - caught by rendering the covers, not by the build.
    label  = CLUSTER_LABELS.get(cluster, '').replace('&', '&amp;')
    cx, cy = 600 + ox, 315 + oy
    label_svg = (
        f'  <rect x="80" y="72" width="{len(label) * 11 + 28}" height="34" rx="17"\n'
        f'        fill="{CYAN}22" stroke="{CYAN}4d"/>\n'
        f'  <text x="94" y="94" font-family="monospace" font-size="13" font-weight="600"\n'
        f'        letter-spacing="1.5" fill="{CYAN}">{label}</text>\n'
    ) if label else ''
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630">\n'
        f'  <defs>\n'
        f'    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1" gradientUnits="objectBoundingBox">\n'
        f'      <stop offset="0%" stop-color="{NAVY}"/>\n'
        f'      <stop offset="100%" stop-color="{PANEL}"/>\n'
        f'    </linearGradient>\n'
        f'  </defs>\n'
        f'  <rect width="1200" height="630" fill="url(#bg)"/>\n'
        f'  <text x="{cx}" y="{cy}" font-size="420" text-anchor="middle"\n'
        f'        dominant-baseline="middle" opacity="0.10"\n'
        f'        transform="rotate({rot},{cx},{cy})">{icon}</text>\n'
        f'{label_svg}'
        f'  <rect x="80" y="120" width="5" height="390" fill="{CORAL}" rx="2.5"/>\n'
        f'  <rect x="0" y="600" width="1200" height="30" fill="{CORAL}" opacity="0.18"/>\n'
        f'</svg>'
    )


# -- retry helper -----------------------------------------------------------------

def with_retries(fn, *args, max_attempts: int = 3, **kwargs):
    """Call fn(*args, **kwargs) up to max_attempts times with exponential backoff."""
    for attempt in range(max_attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if attempt < max_attempts - 1:
                wait = 2 ** attempt  # 1s, 2s
                print(f'  [retry {attempt + 1}/{max_attempts - 1}] {exc}, retrying in {wait}s', flush=True)
                time.sleep(wait)
            else:
                raise


# -- Claude calls -------------------------------------------------------------------

RESEARCH_SYSTEM = (
    'You are a content researcher for a health blog about quitting nicotine.\n\n'
    'SOURCE TIER RULES (apply before including any source):\n\n'
    'TIER 1, preferred, cite as primary:\n'
    '  Government health agencies: CDC, FDA, NIH, PubMed/PMC, WHO, NHS, gov.uk, EU equivalents.\n'
    '  Peer-reviewed journals directly: Nicotine & Tobacco Research, Addiction, JAMA, Cochrane, Lancet, BMJ.\n'
    '  Major academic medical centers: Cleveland Clinic, Mayo Clinic, Johns Hopkins, UCSF Health.\n\n'
    'TIER 2, usable as one of several voices, never as sole source for a key figure:\n'
    '  Mass health media with editorial oversight: WebMD, Healthline, Medical News Today.\n'
    '  Rehabilitation/treatment centers (their content is marketing copy, not research).\n'
    '  Science-pop sites summarising others\' studies.\n\n'
    'TIER 3, HARD BLOCK. Never cite, regardless of how convenient the fact:\n'
    '  ANY site that sells nicotine products (signs: shopping cart, buy button, product prices, '
    'age verification on purchase, delivery page).\n'
    '  ANY site that is itself a competing quit-nicotine app or product (signs: App Store/Google Play '
    'links, describes itself as "app to quit smoking/vaping/pouches").\n'
    '  Explicit block list: Juicefly, juicefly.com, Quit With Jones, quitwithjones.com, '
    'Jones Quit App, QuitNic app (not the Bonevski et al. 2021 RCT in Nicotine & Tobacco Research), '
    'Tobacco Stops With Me, Smoke Free app, Kwit app, The EX Program (Truth Initiative\'s own '
    'cessation app, note that the organization itself is Tier 1, this product is not), Villa '
    'Treatment Center, ETHRA (a harm-reduction advocacy group\'s own self-selected survey, not an '
    'independent source), Charlie Health, Quit Smoking Advisor, Quit Smoking Community, '
    'Allen Carr\'s Easyway.\n\n'
    'MANDATORY SOURCING RULES:\n'
    '- Every specific number must be verified by at least 2 independent TIER 1 or TIER 2 sources.\n'
    '- If sources disagree, report a range (e.g. "300,000-400,000"), not a single figure.\n'
    '- Format every fact as: [the fact] [Source: Name, Year | Tier: 1/2]\n'
    '- If a fact is only found on a Tier 3 source, search for it via a Tier 1 source instead. '
    'If not found, omit the fact entirely, absence of a figure is better than a bad source.\n'
    '- Legal/regulatory facts must include: [as of SOURCE_DATE], these change.\n\n'
    'Summarize in English regardless of target audience.'
)


def research_shared(client: anthropic.Anthropic, topic_title: str) -> tuple[str, list[str]]:
    """One web search call for universal facts across all languages.
    Returns (facts_with_sources, list_of_langs_needing_local_research).
    Facts are numbered (F1, F2, ...) so the post-write audit and the cross-language
    consistency check can both refer to "the same fact" by a stable id.
    """
    resp = client.messages.create(
        model=RESEARCH_MODEL,
        max_tokens=2048,
        tools=[{
            'type': 'web_search_20260209',
            'name': 'web_search',
            'max_uses': 3,
            'allowed_callers': ['direct'],
        }],
        system=RESEARCH_SYSTEM,
        messages=[{
            'role': 'user',
            'content': (
                f'Research universal facts for a blog article on: {topic_title}\n\n'
                'Gather statistics, mechanisms, scientific findings, and current data '
                'useful for someone wanting to quit nicotine. '
                'Format each fact as a numbered line, starting at F1 then F2, F3, and so on: '
                '"F1. [the fact]. [Source: Name, Year | Tier: 1/2]". '
                'Each fact must include source name, year, and tier.\n\n'
                'On the final line, write exactly:\n'
                'NEEDS_LOCAL_RESEARCH: [comma-separated language codes from en/ru/de/es/fr that '
                'GENUINELY need a separate country-specific search because this topic has a real '
                'local dimension the universal facts above do not already cover, such as local '
                'prices, local prevalence figures, or local legal/regulatory status. Do NOT list a '
                'language for universal physiology, psychology, withdrawal, or general how-to '
                'topics where the facts are the same everywhere, that just spends a search for '
                'nothing. Default to "none" unless a language clearly needs country-specific data.]'
            ),
        }],
    )
    parts = [b.text for b in resp.content if hasattr(b, 'text') and b.text]
    full_text = '\n\n'.join(parts) if parts else '(No research returned)'

    langs_for_local: list[str] = []
    for line in full_text.split('\n'):
        if line.strip().startswith('NEEDS_LOCAL_RESEARCH:'):
            codes = line.split(':', 1)[1].strip()
            if codes.lower() != 'none':
                langs_for_local = [c.strip() for c in codes.split(',') if c.strip() in LANGUAGES]
    return full_text, langs_for_local


def research_lang_specific(
    client: anthropic.Anthropic,
    topic_title: str,
    lang: str,
    shared_facts: str,
) -> str:
    """Targeted additional search for country/region-specific context, only if needed."""
    resp = client.messages.create(
        model=RESEARCH_MODEL,
        max_tokens=1024,
        tools=[{
            'type': 'web_search_20260209',
            'name': 'web_search',
            'max_uses': 2,
            'allowed_callers': ['direct'],
        }],
        system=RESEARCH_SYSTEM,
        messages=[{
            'role': 'user',
            'content': (
                f'Topic: {topic_title}\n'
                f'Target audience: {LANG_LABELS[lang]}\n\n'
                f'Universal facts already gathered:\n{shared_facts[:600]}...\n\n'
                f'Find ONLY what is specific to the {LANG_NAMES[lang]} audience and '
                'NOT covered above: local legal/regulatory status, local statistics that '
                'differ meaningfully from global numbers, cultural context. '
                'Each fact with source name and year. Skip what is already in the universal facts.'
            ),
        }],
    )
    parts = [b.text for b in resp.content if hasattr(b, 'text') and b.text]
    return '\n\n'.join(parts) if parts else ''


# -- step 4: independent, search-backed fact + source audit -----------------------

AUDIT_SYSTEM = (
    'You are an independent fact and source auditor for a health blog about quitting nicotine. '
    'You did not write this article, treat it with fresh scrutiny rather than confirming it.\n\n'
    'PART 1, fact accuracy: compare every specific number, percentage, statistic, and legal claim '
    'in the article against the research facts provided (each numbered F1, F2, and so on). '
    'For each claim: VERIFIED (matches, note the fact number), DISCREPANCY (article differs from '
    'research, show both), or UNVERIFIED (not present in the research facts at all).\n\n'
    'PART 2, source tier, for EVERY named source cited in the article, not just ones tied to a '
    'numbered fact:\n'
    'TIER 1: government health agencies (CDC, FDA, NIH, PubMed/PMC, WHO, NHS, gov.uk, EU equivalents), '
    'peer-reviewed journals by name (Nicotine & Tobacco Research, Addiction, JAMA, Cochrane, Lancet, '
    'BMJ), major academic medical centers (Cleveland Clinic, Mayo Clinic, Johns Hopkins, UCSF Health).\n'
    'TIER 2: mass health media with editorial oversight (WebMD, Healthline, Medical News Today), '
    'named explicitly as one voice among several, never the sole source of a key figure.\n'
    'TIER 3, hard block: any site that sells nicotine products (cart, buy button, price, age '
    'verification, delivery page) or is itself a competing quit-nicotine app or product (App Store, '
    'Google Play links, self-describes as an app or program to quit smoking, vaping, or pouches). '
    'Known examples: Juicefly, Quit With Jones, QuitNic app, Tobacco Stops With Me, Smoke Free app, '
    'Kwit app, The EX Program, Villa Treatment Center, ETHRA, Charlie Health, Quit Smoking Advisor, '
    'Quit Smoking Community, Allen Carr\'s Easyway.\n\n'
    'You have NO web access, do not attempt to look anything up. Classify each source only from '
    'what is in front of you: the article, the research facts above, and the well-known names '
    'listed here. A cited source counts as verifiable ONLY if it is one of these: named in the '
    'research facts above (those were already vetted with real searches at research time), or an '
    'obvious well-known Tier 1 name (a government health agency, a named peer-reviewed journal, or '
    'a named major academic medical center from the lists above), or a well-known Tier 2 mass '
    'health media outlet from the list above. Any cited source that is NONE of these, an '
    'unfamiliar name that does not appear in the research facts and that you cannot place with '
    'confidence among the well-known names, you MUST NOT guess is fine: mark its tier UNK and flag '
    'it with a short reason such as flag:unverified-source. A separate verification step downstream '
    'will do the actual web search on it, once. This is distinct from Tier 3, an unfamiliar source '
    'is not necessarily a competitor, it may simply be one that cannot be confirmed here, but it is '
    'flagged the same way. When in doubt, flag rather than pass.\n\n'
    'Output BOTH of the following, in this order. The machine-readable block comes FIRST, before '
    'any prose or reasoning about individual sources, and the human-readable table comes second. '
    'This order matters: if your response is ever cut short, the machine-readable block is the '
    'part that must survive intact, the prose table is a nice-to-have summary on top of it, not '
    'the other way around. Do not write scratch notes, a numbered list of sources to check, or any '
    'other prose before the machine-readable block, do that reasoning silently and only write it '
    'out, if at all, after the block is already complete.\n\n'
    'First, a machine-readable block, exactly in this format, one line per sentence in the article '
    'that names a source (whether or not it is tied to a numbered fact):\n'
    '===SOURCE_TABLE===\n'
    'fact_id|source_name|tier|status|exact_quote\n'
    '===END_SOURCE_TABLE===\n\n'
    'Where fact_id is the F-number this claim traces back to in the research facts, or NONE if the '
    'claim is not tied to a numbered fact; tier is 1, 2, 3, or UNK; status is exactly "ok" if there '
    'is no issue, or "flag:short-reason-no-spaces" if tier is 3 or UNK; and exact_quote is the '
    'verbatim sentence from the article containing the citation, copied exactly, not paraphrased '
    '(this is used to locate and fix the sentence programmatically). Use the literal pipe character '
    '| as the field separator and do not use it inside any field. Every named source in the article '
    'must appear as its own row in this block, a source only discussed in prose afterward and never '
    'given a row here will be treated as never audited at all, not as implicitly fine.\n\n'
    'Second, after the block is fully closed with ===END_SOURCE_TABLE===, a compact markdown table '
    'for a human to skim, columns: | Claim in article | Status | Source Tier | Source / Note |. '
    'Flag any Tier 3 or UNK source with a BLOCKED note. If you run low on space, shorten or drop '
    'this second table entirely rather than the first block.'
)

SOURCE_TABLE_RE = re.compile(
    r'===SOURCE_TABLE===\s*\n(.*?)\n===END_SOURCE_TABLE===',
    re.DOTALL,
)


def parse_source_table(audit_text: str) -> list[dict]:
    """Parse the machine-readable source table block from an audit response.
    Format per line: fact_id|source_name|tier|status|quote
    Returns [] if the block is missing or malformed; callers must treat that as
    "could not verify", not as "everything is fine".
    """
    m = SOURCE_TABLE_RE.search(audit_text)
    if not m:
        return []
    rows = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith('fact_id') or line.startswith('#'):
            continue
        parts = line.split('|', 4)
        if len(parts) != 5:
            continue
        fact_id, source_name, tier, status, quote = (p.strip() for p in parts)
        rows.append({
            'fact_id': fact_id,
            'source_name': source_name,
            'tier': tier,
            'status': status,
            'quote': quote.strip('"'),
        })
    return rows


def audit_article(
    client: anthropic.Anthropic,
    article_text: str,
    research_facts: str,
) -> tuple[str, list[dict]]:
    """Independent fact + source audit, classification only, NO web search.
    Checks every number against the provided research facts, and classifies every
    cited source by membership: is it named in the research facts, or a well-known
    tier-listed name? Anything it cannot place there is flagged UNK for the single
    deduplicated verification step (run_source_verification_pipeline) to actually
    search, once per run instead of once per language. Moving the per-language audit
    search out of here is the bulk of this pipeline's web-search cost reduction.
    Returns (human_readable_report, parsed_source_table).

    Raises RuntimeError if the response was cut off by the token limit, or if it
    produced substantial text but no parseable source table at all. Both are the
    same underlying failure this project already hit once for real: a truncated
    or malformed response silently parses to an empty table, which reads as "0
    flagged, all clean" instead of "this audit never actually completed." Callers
    (with_retries) should retry rather than accept that as a real answer.
    """
    resp = client.messages.create(
        model=RESEARCH_MODEL,
        max_tokens=4096,
        # No web_search tool on purpose: the audit now classifies sources purely by
        # membership in the research facts and the well-known tier lists in
        # AUDIT_SYSTEM, and flags anything it cannot place as UNK. The one place a
        # source is actually searched is the deduplicated verification step below,
        # once per run rather than once per language. This is the main cost cut.
        system=AUDIT_SYSTEM,
        messages=[{
            'role': 'user',
            'content': (
                f'RESEARCH FACTS PROVIDED TO WRITER:\n{research_facts}\n\n'
                f'---\n\nARTICLE TEXT:\n{article_text}'
            ),
        }],
    )
    parts = [b.text for b in resp.content if hasattr(b, 'text') and b.text]
    full_text = '\n'.join(parts) if parts else '(Audit failed to produce output)'

    if resp.stop_reason == 'max_tokens':
        raise RuntimeError(
            'audit_article response was cut off by the token limit before the '
            'source table could close, findings would silently be lost if accepted'
        )

    source_table = parse_source_table(full_text)
    if not source_table and len(full_text) > 200:
        raise RuntimeError(
            'audit_article produced substantial output but no parseable source '
            'table, likely a malformed or truncated ===SOURCE_TABLE=== block'
        )

    return full_text, source_table


# -- step 6: search-backed self-correction ------------------------------------------

FIX_SYSTEM = (
    'You are fixing a single flagged source citation in a nicotine-cessation blog article, '
    'written in {lang_name}. Find the primary source for the exact same factual claim, verified '
    'via web_search, not from memory. Prefer a source ALREADY cited elsewhere in the article below '
    'over introducing a new name, if it genuinely supports the same claim. The underlying fact '
    'itself must not change, only who it is attributed to.\n\n'
    'Do all your searching and reasoning first. Once you have your conclusion, output a final '
    'answer block in EXACTLY this form, as the very last thing in your response, nothing after it:\n\n'
    '===FIX_ANSWER===\n'
    '<single sentence, or REMOVE>\n'
    '===END_FIX_ANSWER===\n\n'
    'If you found a legitimate Tier 1 or Tier 2 source, per the standard tier rules for this '
    'project (government health agencies, named peer-reviewed journals, major academic medical '
    'centers, or mass health media as one of several voices) that actually supports this specific '
    'claim, the line between the markers must be ONLY the corrected sentence, written in '
    '{lang_name}, ready to directly replace the flagged sentence in the article verbatim: one '
    'complete, self-contained sentence starting with a capital letter, no preamble, no line '
    'breaks, no quotation marks, not a fragment that continues from where the flagged quote used '
    'to end. If after searching you cannot find any legitimate primary source for this specific '
    'claim, the line between the markers must be exactly: REMOVE\n\n'
    'Anything between the markers that is not a single complete clean sentence (or REMOVE) is '
    'discarded automatically and treated as if you had said REMOVE, so keep your reasoning and '
    'search narration entirely outside the block.'
)


FIX_ANSWER_RE = re.compile(r'===FIX_ANSWER===\s*(.*?)\s*===END_FIX_ANSWER===', re.DOTALL)


def find_replacement_source(
    client: anthropic.Anthropic,
    lang: str,
    flagged_quote: str,
    flagged_source: str,
    article_text: str,
) -> str:
    """Search-equipped fix attempt for a single flagged citation.
    Returns either a corrected sentence, or the literal string 'REMOVE'.
    """
    resp = client.messages.create(
        model=RESEARCH_MODEL,
        max_tokens=1024,
        tools=[{
            'type': 'web_search_20260209',
            'name': 'web_search',
            'max_uses': 3,
            'allowed_callers': ['direct'],
        }],
        system=FIX_SYSTEM.format(lang_name=LANG_NAMES[lang]),
        messages=[{
            'role': 'user',
            'content': (
                f'Flagged sentence (exact quote): "{flagged_quote}"\n'
                f'Flagged source: {flagged_source}\n\n'
                f'Full article, for finding a source already used elsewhere in it:\n{article_text}'
            ),
        }],
    )
    full_text = '\n'.join(b.text for b in resp.content if hasattr(b, 'text') and b.text)
    m = FIX_ANSWER_RE.search(full_text)
    if not m:
        return full_text.strip() or 'REMOVE'
    return m.group(1).strip() or 'REMOVE'


FIX_RESPONSE_MAX_CHARS = 400


FIX_CONTINUATION_PUNCTUATION = ',;:)]}’”»'


def _looks_like_clean_sentence(text: str) -> bool:
    """Structural check for whether a fix response is a single ready-to-insert
    sentence rather than a reasoning trace or a sentence fragment. Checks shape
    (no line breaks, a plausible sentence length, doesn't open mid-sentence),
    not specific phrases, a phrase blacklist is a losing game against wording
    the model hasn't used yet. The line-break and length checks target a
    multi-paragraph reasoning trace spliced verbatim into a live draft because
    it wasn't the literal string REMOVE, which already corrupted two article
    files in this project before this check existed. The leading-punctuation
    check targets a subtler variant of the same problem found in real testing
    of the first fix: a short, single-line response that is not actually a
    complete sentence, only the tail of one (e.g. starting with ", followed by
    ..."), which passes the first two checks but would still splice into
    broken, duplicated prose. Anything that doesn't clearly qualify as a
    complete sentence gets discarded, never salvaged. Also requires a capitalized
    start and terminal punctuation at the end: a lowercase, unpunctuated fragment
    like "according to Frontiers in Neuroscience 2025" passed every check above but
    is not actually a sentence, splicing it in merged two sentences into a
    run-on with no period between them (why-do-i-always-want-a-cigarette's RU
    file, 2026-07-25).
    """
    stripped = text.strip()
    if not stripped:
        return False
    if '\n' in stripped:
        return False
    if len(stripped) > FIX_RESPONSE_MAX_CHARS:
        return False
    if stripped[0] in FIX_CONTINUATION_PUNCTUATION:
        return False
    if not (stripped[0].isupper() or stripped[0].isdigit()):
        return False
    if stripped[-1] not in '.!?”"\'»':
        return False
    return True


def find_replacement_source_with_attempts(
    client: anthropic.Anthropic,
    lang: str,
    flagged_quote: str,
    flagged_source: str,
    article_text: str,
    max_attempts: int = 2,
) -> tuple[str, bool]:
    """Up to max_attempts independent search-backed tries to find a real replacement
    source for the same fact. Returns (result, malformed_seen).

    result is either a validated single-sentence replacement or the literal string
    'REMOVE'; it is never anything else, regardless of what the model actually said,
    a response that fails _looks_like_clean_sentence is treated as this attempt
    answering REMOVE rather than being applied as-is.

    malformed_seen is True if any attempt's response was discarded for failing that
    shape check, so the caller can record that a REMOVE was forced by a validation
    rejection rather than the model reaching a genuine "no source exists" conclusion
    on a well-formed answer, useful signal for a human spot-checking the report.

    A single attempt answering REMOVE (validated or forced) is not the final word
    either, a second independent search may still turn up a legitimate source, only
    give up after every attempt agrees or fails validation.
    """
    malformed_seen = False
    last = 'REMOVE'
    for attempt in range(max_attempts):
        try:
            raw = find_replacement_source(client, lang, flagged_quote, flagged_source, article_text)
        except Exception as exc:
            print(f'  [fix attempt {attempt + 1}/{max_attempts}] search failed: {exc}', flush=True)
            last = 'REMOVE'
            continue

        candidate = raw.strip()
        if candidate.upper() == 'REMOVE':
            last = 'REMOVE'
            continue
        if _looks_like_clean_sentence(candidate):
            return candidate, malformed_seen

        malformed_seen = True
        print(
            f'  [fix attempt {attempt + 1}/{max_attempts}] response rejected, not a single clean '
            f'sentence ({len(candidate)} chars, {"contains" if chr(10) in candidate else "no"} line '
            f'breaks), treating this attempt as REMOVE',
            flush=True,
        )
        last = 'REMOVE'
    return last, malformed_seen


REWORD_SYSTEM = (
    'You are correcting the SOURCE ATTRIBUTION of one sentence in a nicotine-cessation blog '
    'article written in {lang_name}. The same factual claim in a parallel-language version of this '
    'article has already been verified and corrected to credit a specific legitimate source. Your '
    'job is narrow: rewrite the flagged {lang_name} sentence so it credits that SAME verified '
    'source, in natural {lang_name}. Keep the sentence native, it is not a translation, and keep '
    'the fact and any numbers exactly as they already are in the flagged sentence, change ONLY '
    'which source the sentence credits. Do NOT introduce a different source, and do NOT rely on '
    'web search or outside knowledge, use only the verified correction shown to you.\n\n'
    'Output EXACTLY this, as the very last thing in your response, nothing after it:\n\n'
    '===FIX_ANSWER===\n'
    '<single {lang_name} sentence, or REMOVE>\n'
    '===END_FIX_ANSWER===\n\n'
    'If the verified correction removed the source entirely or is itself REMOVE, output REMOVE. '
    'Anything between the markers that is not one complete clean sentence (or REMOVE) is discarded '
    'automatically and treated as REMOVE, so keep any reasoning outside the block.'
)


def reword_source_without_search(
    client: anthropic.Anthropic,
    lang: str,
    flagged_quote: str,
    flagged_source: str,
    reference_fix: str,
) -> str:
    """No-search reword of a single flagged sentence in `lang`, given the already
    verified correction (`reference_fix`, the corrected sentence produced for another
    language of the SAME fact). This is how one search-backed verdict is applied
    across every language that shares a fact, instead of paying for an independent web
    search per language. Returns a corrected sentence or the literal string 'REMOVE'.

    Deliberately has NO web_search tool and is not handed the full article: it only
    transfers an already-decided source onto this language's sentence, so it is a
    cheap, token-only call. A malformed answer is caught by the same
    _looks_like_clean_sentence gate the searched fix uses; the caller falls back to a
    real per-language searched fix whenever this does not return a clean sentence, so
    it can only ever save cost, never degrade a fix.
    """
    if reference_fix.strip().upper() == 'REMOVE':
        return 'REMOVE'
    resp = client.messages.create(
        model=RESEARCH_MODEL,
        max_tokens=1024,
        system=REWORD_SYSTEM.format(lang_name=LANG_NAMES[lang]),
        messages=[{
            'role': 'user',
            'content': (
                f'Flagged {LANG_NAMES[lang]} sentence (exact quote): "{flagged_quote}"\n'
                f'Its currently credited source, flagged as not verifiable here: {flagged_source}\n\n'
                f'The verified correction for this same claim, which shows the source to credit:\n'
                f'"{reference_fix}"'
            ),
        }],
    )
    full_text = '\n'.join(b.text for b in resp.content if hasattr(b, 'text') and b.text)
    m = FIX_ANSWER_RE.search(full_text)
    if not m:
        return full_text.strip() or 'REMOVE'
    return m.group(1).strip() or 'REMOVE'


def split_frontmatter(article_text: str) -> tuple[str, str]:
    """Split a saved draft file into (frontmatter_block_including_dashes, body)."""
    m = re.match(r'(---\n.*?\n---\n)\n*(.*)', article_text, re.DOTALL)
    if not m:
        return '', article_text
    return m.group(1), m.group(2)


def _looks_like_full_sentence(quote: str) -> bool:
    """Heuristic: does this quote already span a whole sentence (starts capitalized,
    ends with terminal punctuation), or is it a bare fragment like an attribution
    phrase ("according to X (2026)")? Used by apply_quote_fix to decide whether a
    full-sentence replacement can safely overwrite it in place, or the matched span
    needs widening to the whole enclosing sentence first.
    """
    q = quote.strip()
    if not q:
        return False
    return q[0].isupper() and q[-1] in '.!?”"\'»'


def _is_sentence_boundary(text: str, idx: int) -> bool:
    """Is text[idx] a real sentence-ending character, as opposed to a decimal point
    inside a number like "2.4"? A naive '.' check treats the dot in "2.4 times the
    odds" as a sentence end, which spliced a replacement mid-number ("2.4 times the
    odds" -> ".4 times the odds") in i-quit-cigarettes-but-started-vaping's EN file
    on 2026-07-25.
    """
    ch = text[idx]
    if ch in '!?\n':
        return True
    if ch == '.':
        before = text[idx - 1] if idx > 0 else ''
        after = text[idx + 1] if idx + 1 < len(text) else ''
        return not (before.isdigit() and after.isdigit())
    return False


def _expand_to_sentence(body: str, start: int, end: int) -> tuple[int, int]:
    """Widen a matched span to the boundaries of the sentence containing it."""
    left = start
    while left > 0 and not _is_sentence_boundary(body, left - 1):
        left -= 1
    while left < start and body[left] in ' \t':
        left += 1

    right = end
    n = len(body)
    while right < n and not _is_sentence_boundary(body, right):
        right += 1
    if right < n and body[right] in '.!?':
        right += 1
    return left, right


def apply_quote_fix(body: str, old_quote: str, new_text: str) -> tuple[str, bool]:
    """Replace old_quote with new_text inside body (or delete it if new_text is REMOVE).
    Tries an exact match first, falls back to a whitespace/non-breaking-space-tolerant
    match, since quotes copied by a model can differ from the source file only in
    whitespace.

    If new_text is a real replacement (not REMOVE) and old_quote is only a fragment
    of a sentence (e.g. a bare "according to X (2026)" attribution) rather than a
    full sentence, the matched span is widened to the whole enclosing sentence
    first: find_replacement_source always returns a complete, self-contained
    sentence, and splicing that into a fragment-sized gap corrupts the surrounding
    prose (this happened for real in why-nicotine-cravings-feel-so-urgent's EN
    audit on 2026-07-25, duplicating a sentence). REMOVE is left untouched, deleting
    just the fragment is already safe.

    Returns (new_body, applied).
    """
    replacement = '' if new_text.strip().upper() == 'REMOVE' else new_text

    idx = body.find(old_quote)
    if idx != -1:
        start, end = idx, idx + len(old_quote)
    else:
        pattern = re.escape(old_quote)
        pattern = re.sub(r'(?:\\ )+', r'[\\s\\u00a0]+', pattern)
        m = re.search(pattern, body)
        if not m:
            return body, False
        start, end = m.start(), m.end()

    if replacement and not _looks_like_full_sentence(old_quote):
        start, end = _expand_to_sentence(body, start, end)

    return body[:start] + replacement + body[end:], True


def _reload_and_fix(out_path: Path, old_quote: str, new_text: str) -> bool:
    """Re-read the saved draft from disk (it may have been touched by an earlier fix
    in this same run), apply the fix to its body only, and write it back if applied.
    """
    current = out_path.read_text(encoding='utf-8')
    frontmatter, body = split_frontmatter(current)
    new_body, applied = apply_quote_fix(body, old_quote, new_text)
    if applied:
        out_path.write_text(frontmatter + '\n' + new_body.strip() + '\n', encoding='utf-8')
    return applied


def _line_number_of(text: str, needle: str) -> int | None:
    idx = text.find(needle)
    if idx == -1:
        return None
    return text.count('\n', 0, idx) + 1


# -- step 5: cross-language consistency --------------------------------------------

_SOURCE_NAME_YEAR_RE = re.compile(r'[,(]\s*\d{4}\s*\)?\s*$')


def _normalize_source_name(name: str) -> str:
    """Strip a trailing ', 2022' / '(2022)' year suffix and collapse whitespace, so
    the same source named with or without a year doesn't look like a different one.
    """
    n = _SOURCE_NAME_YEAR_RE.sub('', name.strip().lower()).strip()
    return re.sub(r'\s+', ' ', n)


def _names_equivalent(a: str, b: str) -> bool:
    """Same organization named at different levels of detail (e.g. 'University of
    Wisconsin' vs 'University of Wisconsin Center for Tobacco Research') counts as
    equivalent, not a mismatch: one name containing the other, after year-stripping,
    is the actual pattern behind every false-positive this project has hit so far
    (F16, F7 in does-smoking-actually-reduce-stress's 2026-07-25 remediation), each
    one triggering a full search-backed re-verification, and once nearly costing a
    genuinely correct Tier 1 citation, for two names that were never in disagreement.
    A real mismatch (e.g. "Quit Smoking Advisor" vs "Quit Smoking Community") shares
    no such containment and is still flagged normally.
    """
    return a == b or a in b or b in a


def cross_language_consistency(lang_tables: dict[str, list[dict]]) -> list[dict]:
    """Flag facts where 2+ languages each cite a NAMED source for the same fact_id, but
    the names do not all match, either in count or in the specific name at equal count.
    Does not flag a language simply not citing a fact at all; that is a coverage
    difference, out of scope here, only disagreement among languages that DO name a
    source for the same fact is flagged. This rule was checked against every real
    incident found in this project's audit history before being adopted: the dominant
    real pattern is one differing name per language at equal count (e.g. "Quit Smoking
    Advisor" in one language, "Quit Smoking Community" in another, for the same claim),
    not a difference in how many sources are named.

    Note this is a secondary check only: a genuinely bad source (wrong tier, doesn't
    exist) is still caught independently by that language's own per-audit flag,
    regardless of what this function decides, so treating same-organization name
    variants as non-mismatches here does not weaken that protection.
    """
    by_fact: dict[str, dict[str, dict]] = {}
    for lang, rows in lang_tables.items():
        for row in rows:
            fact_id = row.get('fact_id', 'NONE')
            if not fact_id or fact_id.upper() == 'NONE':
                continue
            by_fact.setdefault(fact_id, {})[lang] = row

    findings = []
    for fact_id, per_lang in by_fact.items():
        if len(per_lang) < 2:
            continue
        normalized = [_normalize_source_name(row['source_name']) for row in per_lang.values()]
        mismatch = any(
            not _names_equivalent(normalized[i], normalized[j])
            for i in range(len(normalized))
            for j in range(i + 1, len(normalized))
        )
        if mismatch:
            findings.append({
                'fact_id': fact_id,
                'per_lang': per_lang,  # {lang: row}
            })
    return findings


# -- step 6: escalation ------------------------------------------------------------

def create_github_issue(title: str, body: str) -> str | None:
    """Create a GitHub issue via the REST API using the Actions-provided GITHUB_TOKEN.
    Never raises, a failed escalation should not crash the whole run, it is only logged.
    Returns the issue URL, or None if it could not be created.
    """
    token = os.environ.get('GITHUB_TOKEN')
    repo  = os.environ.get('GITHUB_REPOSITORY')
    if not token or not repo:
        print(
            f'WARNING: cannot create GitHub issue (missing GITHUB_TOKEN/GITHUB_REPOSITORY). '
            f'Title would have been: {title}',
            file=sys.stderr,
        )
        return None

    req = urllib.request.Request(
        f'https://api.github.com/repos/{repo}/issues',
        data=json.dumps({'title': title, 'body': body}).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json',
            'X-GitHub-Api-Version': '2022-11-28',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return data.get('html_url')
    except urllib.error.URLError as exc:
        print(f'WARNING: failed to create GitHub issue: {exc}', file=sys.stderr)
        return None


# -- pilot-run tracking -------------------------------------------------------------
# The first few topics to go through steps 4-6 are marked as pilot runs in their
# report so a human can manually spot-check correctness and actual added API cost
# before trusting this fully, per the operator's explicit request. The log itself
# (with per-attempt dates and whether each counted) lives in pipeline_status.py,
# shared with publisher.py so PIPELINE_STATUS.md can show the same history.

PILOT_RUN_TARGET = pipeline_status.PILOT_RUN_TARGET


# -- steps 4-6 orchestration --------------------------------------------------------

def run_source_verification_pipeline(
    client: anthropic.Anthropic,
    article_slug: str,
    lang_results: dict[str, dict],
    today: datetime.date,
) -> dict:
    """Steps 4-6: cross-language consistency check, then source repair, then GitHub
    Issue escalation for any Tier-3 or UNK finding still unresolved. Repair is
    deduplicated across languages: each (fact_id, source) shared by 2+ languages is
    searched once on a representative language and the verdict transferred to the
    rest (a REMOVE broadcast, or a no-search reword of the replacement), with a
    single search-backed per-language attempt as the fallback for everything else.
    Returns a summary dict used to build the report file.
    """
    lang_tables = {lang: r['source_table'] for lang, r in lang_results.items()}
    cross_findings = cross_language_consistency(lang_tables)
    cross_fact_ids = {f['fact_id'] for f in cross_findings}

    # Build the worklist: (lang, row) for every row needing a look.
    worklist: list[tuple[str, dict]] = []
    seen: set[tuple[str, str]] = set()

    def _add(lang: str, row: dict) -> None:
        key = (lang, row['quote'])
        if key not in seen:
            seen.add(key)
            worklist.append((lang, row))

    for lang, rows in lang_tables.items():
        for row in rows:
            if row.get('status', '').startswith('flag:'):
                _add(lang, row)
            elif row.get('fact_id') in cross_fact_ids:
                # Not independently flagged by its own language's audit, but involved
                # in a real cross-language disagreement, a per-language audit call can
                # be fooled into rubber-stamping a bad source (this is exactly how
                # QuitNic got VERIFIED earlier in this project's history), so every
                # participant in a confirmed disagreement gets a second, search-backed
                # look too, not only the ones already self-flagged.
                _add(lang, row)

    fixed: list[dict] = []
    unresolved: list[dict] = []

    def _record_for(lang: str, row: dict) -> dict:
        return {
            'lang': lang,
            'fact_id': row.get('fact_id'),
            'source_name': row['source_name'],
            'tier': row.get('tier'),
            'quote': row['quote'],
        }

    def _apply_and_record(lang: str, row: dict, result: str, malformed: bool) -> bool:
        """Apply one fix result to a language's saved file and, if it landed, append a
        record to `fixed`. Returns whether it was applied, so the caller can decide to
        mark the row handled or leave it to a later attempt."""
        if not _reload_and_fix(lang_results[lang]['out_path'], row['quote'], result):
            return False
        record = _record_for(lang, row)
        if result.strip().upper() == 'REMOVE':
            record['resolution'] = (
                'removed (model response failed validation, treated as no source found)'
                if malformed else 'removed'
            )
        else:
            record['resolution'] = f'reattributed: {result.strip()}'
        fixed.append(record)
        print(f'[{lang}] fixed flagged source "{row["source_name"]}": {record["resolution"]}', flush=True)
        return True

    # -- deduplicated cross-language pre-pass --------------------------------------
    # The same fabricated or unverifiable source, on the same fact, shows up in
    # several languages of one topic at once (e.g. "Science Insights" flagged for the
    # same claim in en/de/ru/fr in a single run). Fixing each independently pays for
    # the same web search 3-5 times over. Instead: for each (fact_id, source) group
    # with 2+ languages, search ONCE on a representative language, then broadcast a
    # REMOVE verdict to the rest for free, or transfer a found replacement onto them
    # with a cheap no-search reword. Everything here is guarded: a group that errors,
    # or a member the reword cannot cleanly fix, is left unhandled and picked up by
    # the proven per-language loop below, so this can only cost less, never produce a
    # worse fix than before.
    handled: set[tuple[str, str]] = set()
    try:
        groups: dict[tuple[str, str], list[tuple[str, dict]]] = {}
        for lang, row in worklist:
            fid = (row.get('fact_id') or 'NONE').strip()
            if not fid or fid.upper() == 'NONE':
                continue
            groups.setdefault((fid, _normalize_source_name(row['source_name'])), []).append((lang, row))

        for key, members in groups.items():
            if len(members) < 2:
                continue
            try:
                rep_lang, rep_row = next((m for m in members if m[0] == 'en'), members[0])
                rep_text = lang_results[rep_lang]['out_path'].read_text(encoding='utf-8')
                result, malformed = find_replacement_source_with_attempts(
                    client, rep_lang, rep_row['quote'], rep_row['source_name'], rep_text,
                    max_attempts=1,
                )
                if not _apply_and_record(rep_lang, rep_row, result, malformed):
                    # Representative could not even be located in its own file; do not
                    # guess for the rest, leave the whole group to the loop below.
                    continue
                handled.add((rep_lang, rep_row['quote']))

                is_remove = result.strip().upper() == 'REMOVE'
                for lang, row in members:
                    if lang == rep_lang and row['quote'] == rep_row['quote']:
                        continue
                    if is_remove:
                        # "No legitimate source exists" is language-independent; apply
                        # it to this language's own sentence with no extra search.
                        if _apply_and_record(lang, row, 'REMOVE', malformed):
                            handled.add((lang, row['quote']))
                        continue
                    reworded = reword_source_without_search(
                        client, lang, row['quote'], row['source_name'], result,
                    ).strip()
                    if reworded.upper() == 'REMOVE':
                        if _apply_and_record(lang, row, 'REMOVE', True):
                            handled.add((lang, row['quote']))
                    elif _looks_like_clean_sentence(reworded):
                        if _apply_and_record(lang, row, reworded, False):
                            handled.add((lang, row['quote']))
                    # else: leave unhandled -> real per-language searched fix below
            except Exception as exc:
                print(f'  [dedup group {key}] failed, leaving to per-language fix: {exc}', flush=True)
    except Exception as exc:
        print(f'  [dedup pre-pass] disabled this run, per-language fix for all: {exc}', flush=True)
        handled = set()

    # -- per-language fix (and the fallback for anything the pre-pass left) ---------
    for lang, row in worklist:
        if (lang, row['quote']) in handled:
            continue
        out_path = lang_results[lang]['out_path']
        article_text = out_path.read_text(encoding='utf-8')

        result, malformed = find_replacement_source_with_attempts(
            client, lang, row['quote'], row['source_name'], article_text,
            max_attempts=1,
        )
        if _apply_and_record(lang, row, result, malformed):
            continue
        record = _record_for(lang, row)
        record['error'] = 'could not locate the flagged sentence in the saved file'
        unresolved.append(record)
        print(f'[{lang}] COULD NOT FIX flagged source "{row["source_name"]}": {record["error"]}', flush=True)

    # Escalate unresolved Tier-3 (hard block) and UNK (could not confirm the source
    # exists or is relevant) findings alike. Both are "no legitimate source, and the
    # automated fix could not even remove the line" states, a fact with an unconfirmed
    # source left silently live in a report nobody reads is exactly the risk this
    # pipeline exists to close (e.g. the Best Fast Food Franchise incident this project
    # already had). Unresolved Tier-2 findings (a real, named, lower-quality source that
    # just couldn't be swapped) are recorded in the report but don't escalate.
    escalated: list[str] = []
    for record in unresolved:
        tier = record.get('tier')
        if tier not in ('3', 'UNK'):
            continue
        out_path = lang_results[record['lang']]['out_path']
        current_text = out_path.read_text(encoding='utf-8')
        line_no = _line_number_of(current_text, record['quote'])
        tier_label = 'Tier 3, hard block' if tier == '3' else 'UNK, could not confirm source exists or is relevant'
        title = f'[blog-pipeline] Unresolved {tier} source in {article_slug} ({record["lang"]})'
        body = (
            f'Article: `{out_path.relative_to(REPO_ROOT)}`\n'
            f'Line: {line_no if line_no else "not found, the quote may no longer match the file exactly"}\n\n'
            f'Flagged source: **{record["source_name"]}** ({tier_label})\n\n'
            f'Flagged sentence:\n> {record["quote"]}\n\n'
            f'What was already tried: an automated, search-backed fix attempt was made and did '
            f'not resolve cleanly ({record["error"]}). This needs a manual edit.\n'
        )
        issue_url = create_github_issue(title, body)
        if issue_url:
            escalated.append(issue_url)
            print(f'Escalated to {issue_url}', flush=True)

    pilot_count = pipeline_status.record_pilot_run(article_slug, today)
    return {
        'cross_language_findings': cross_findings,
        'fixed': fixed,
        'unresolved': unresolved,
        'escalated_issues': escalated,
        'pilot_run_number': pilot_count if pilot_count <= PILOT_RUN_TARGET else None,
    }


def write_source_verification_report(article_slug: str, report: dict, today: datetime.date) -> None:
    lines = [f'# Source verification report: {article_slug}', f'Generated: {today.isoformat()}', '']

    if report['pilot_run_number']:
        lines += [
            f'PILOT RUN {report["pilot_run_number"]}/{PILOT_RUN_TARGET}: this topic went through '
             'the new independent source-verification and self-correction pipeline for the first '
             f'{PILOT_RUN_TARGET} times since it was deployed. Please manually spot-check this '
             'article\'s sources and compare the actual added API cost in the console before '
             'relying on this fully.',
            '',
        ]

    lines.append(f'Cross-language mismatches found: {len(report["cross_language_findings"])}')
    for f in report['cross_language_findings']:
        names = {lang: row['source_name'] for lang, row in f['per_lang'].items()}
        lines.append(f'- {f["fact_id"]}: {names}')
    lines.append('')

    lines.append(f'Fixed automatically: {len(report["fixed"])}')
    for r in report['fixed']:
        lines.append(f'- [{r["lang"]}] "{r["source_name"]}" -> {r["resolution"]}')
    lines.append('')

    lines.append(f'Unresolved: {len(report["unresolved"])}')
    for r in report['unresolved']:
        lines.append(f'- [{r["lang"]}] "{r["source_name"]}" (tier {r["tier"]}): {r["error"]}')
    lines.append('')

    if report['escalated_issues']:
        lines.append('Escalated to GitHub Issues:')
        for url in report['escalated_issues']:
            lines.append(f'- {url}')

    out = AUDIT_DIR / article_slug / '_source_verification_report.md'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'Source verification report saved: {out.relative_to(REPO_ROOT)}', flush=True)


def write_meta_description(client: anthropic.Anthropic, title: str, body: str, lang: str) -> str:
    """One short, cheap call for a meta description when the writer skipped it.

    Falls back to whole opening sentences under the budget (never a cut
    sentence with '...') if the call fails or returns something unusable.
    """
    try:
        resp = client.messages.create(
            model=RESEARCH_MODEL,
            max_tokens=200,
            messages=[{
                'role': 'user',
                'content': (
                    f'Write the search-result meta description for this article, in {LANG_NAMES[lang]}, '
                    'written natively, 120-155 characters. State what the reader learns (the answer, '
                    'not a teaser). No quotes, no ellipsis, no em or en dashes. Output only the '
                    f'description.\n\nTitle: {title}\n\nArticle:\n{body[:6000]}'
                ),
            }],
        )
        blocks = [b for b in resp.content if b.type == 'text']
        desc = blocks[0].text.strip().strip('"').strip() if blocks else ''
        if 70 <= len(desc) <= 160 and not desc.endswith(('...', '…')) and not re.search('[—–]', desc):
            return desc
    except Exception as e:  # noqa: BLE001, a missing description must never fail the article
        print(f'  [{lang}] meta description call failed, using opening sentences: {e}')

    paras = [p.strip() for p in body.split('\n\n') if p.strip() and not p.startswith(('#', '>'))]
    desc = ''
    for sentence in re.split(r'(?<=[.!?])\s+', paras[0] if paras else ''):
        if len(desc) + len(sentence) + 1 > 155:
            break
        desc = f'{desc} {sentence}'.strip()
    return desc


def write_article(
    client: anthropic.Anthropic,
    topic_title: str,
    lang: str,
    shared_facts: str,
    lang_specific_facts: str,
    voice_guide_text: str,
    published_articles: list[dict],
    cluster_prior_articles: list[str],
) -> tuple[str, str, str]:
    facts_section = f'## Universal research facts (use ONLY these, do not add others):\n{shared_facts}'
    if lang_specific_facts:
        facts_section += f'\n\n## Additional {LANG_NAMES[lang]}-specific facts:\n{lang_specific_facts}'

    link_prefix = '/blog/' if lang == 'en' else f'/{lang}/blog/'
    links_context = ''
    if published_articles:
        links_list = '\n'.join(
            f'- {a["title_en"]} ({link_prefix}{a["slug"]})' for a in published_articles
        )
        links_context = (
            '\n\nALREADY PUBLISHED ARTICLES, link to these naturally where relevant. '
            f'Use the exact URL shown in parentheses (always starts with "{link_prefix}", '
            'never translate or shorten it, never invent your own slug):\n'
            f'{links_list}'
        )

    dedup_context = ''
    if cluster_prior_articles:
        prior_list = '\n'.join(f'- {t}' for t in cluster_prior_articles)
        dedup_context = (
            f'\n\nARTICLES ALREADY WRITTEN IN THIS CLUSTER, '
            f'do NOT re-explain the same basics; link to them instead:\n{prior_list}'
        )

    resp = client.messages.create(
        model=WRITE_MODEL,
        # 800-1200 words plus title/description/citations fits in 4096 tokens
        # for English, but not reliably for de/ru: both tokenize noticeably
        # less efficiently per word (German compounding, Cyrillic BPE splits),
        # and both hit real, repeated truncation on 2026-08-10 (topic F-03,
        # failed twice, de and ru truncating on every attempt including after
        # the existing retry-on-truncation logic used up its retries). Doubled
        # for headroom; still a small fraction of what Sonnet 5 supports, and
        # a ceiling, not a target, so it does not change cost for articles
        # that were already finishing under the old limit.
        max_tokens=8192,
        system=[{
            'type': 'text',
            'text': voice_guide_text,
            'cache_control': {'type': 'ephemeral'},
        }],
        messages=[{
            'role': 'user',
            'content': (
                f'Write a blog article about: {topic_title}\n'
                f'Language: {LANG_NAMES[lang]}\n\n'
                f'{facts_section}'
                f'{links_context}'
                f'{dedup_context}\n\n'
                'Output format (exactly):\n'
                '1. Line 1: # [Article title in target language]\n'
                '2. Line 2: > [SEO meta description, 120-155 chars, in target language]\n'
                '3. Blank line, then full article body (800-1200 words)\n\n'
                f'Write natively in {LANG_NAMES[lang]}. Not a translation. '
                'Apply all rules from the system prompt.\n\n'
                'SOURCES, CRITICAL: an automated fact audit runs on what you write, and '
                'every invented or misattributed source it catches is expensive to search '
                'for and fix afterwards. So get it right the first time:\n'
                '- Every statistic, number, and named source must come from the research '
                'facts above. Attribute each claim to the EXACT source named in the fact it '
                'came from, copied as written (if the fact says "[Source: Cleveland Clinic, '
                '2026]", cite Cleveland Clinic, not a paraphrase and not a different name).\n'
                '- NEVER invent, guess, or half-remember a source. If a source name does not '
                'appear verbatim in the research facts above, do not write it at all.\n'
                '- If you want to state something the research facts do not cover, either '
                'leave it out or write it as general knowledge with no named source. A '
                'sentence with no source is fine, a sentence with a made-up source is not.'
            ),
        }],
    )

    text_blocks = [b.text for b in resp.content if b.type == 'text']
    if not text_blocks:
        raise RuntimeError(f'API returned no text block for [{lang}] write call')
    text = text_blocks[0].strip()

    if resp.stop_reason == 'max_tokens':
        raise RuntimeError(
            f'write_article response for [{lang}] was cut off by the token limit, '
            'the saved article would be an unusable fragment'
        )

    title_m = re.search(r'^#\s+(.+)$', text, re.MULTILINE)
    title   = title_m.group(1).strip() if title_m else topic_title

    desc_m      = re.search(r'^>\s+(.+)$', text, re.MULTILINE)
    description = desc_m.group(1).strip() if desc_m else ''
    body = re.sub(r'^#\s+.+\n?', '', text, count=1)
    body = re.sub(r'^>\s+.+\n?', '', body, count=1)
    body = body.strip()

    if not description:
        # The model sometimes omits the '> description' line. The old fallback
        # cut the opening paragraph and appended '...', which shipped as the
        # search snippet on 7 published pages (found 2026-10-21): a story
        # opener cut mid-thought gets no clicks. Ask for a real one instead.
        description = write_meta_description(client, title, body, lang)

    # A near-miss on the 800-1200 target is a style_check finding, not fatal (the
    # article is still usable and gets flagged for review). But a fraction of that,
    # like the 30-word fragment [de] produced for F-01 on 2026-08-03, is not "short",
    # it's a broken generation: passing it on to the audit step wastes a full audit
    # call trying to fact-check a sentence that was never finished, then fails there
    # instead, so the real problem never gets a retry where it would actually help.
    if len(body.split()) < WORD_COUNT_MIN // 2:
        raise RuntimeError(
            f'write_article response for [{lang}] is only {len(body.split())} words, '
            f'far short of the {WORD_COUNT_MIN}-{WORD_COUNT_MAX} target, treating as a '
            'failed generation rather than passing a broken draft on to the audit step'
        )

    # Structural link gate (2026-08-04): the model has now invented a wrong
    # domain (niquit.netlify.app) and dropped the (url) off a [text] link
    # entirely, in different articles, on different days, despite an explicit
    # URL being handed to it in the prompt above. Retrying the write call
    # catches the one-off cases; anything that survives every retry fails the
    # topic cleanly here rather than reaching the audit step or, worse, ever
    # getting committed. This is the draft-time half of a two-gate check -
    # publisher.py runs the same validator again right before going live, to
    # also catch a link broken by a manual edit after this point.
    link_problems = validate_links(body, lang, BLOG_DIR, require_published=False)
    if link_problems:
        raise RuntimeError(
            f'write_article response for [{lang}] has {len(link_problems)} bad link(s): '
            + '; '.join(link_problems)
        )

    return title, description, body


# -- frontmatter --------------------------------------------------------------------

def build_frontmatter(
    title: str,
    description: str,
    today: datetime.date,
    lang: str,
    slug: str,
    cluster: str,
    style_violations: list[str] | None = None,
) -> str:
    t = title.replace('"', '\\"')
    d = description.replace('"', '\\"')
    lines = [
        '---',
        f'title: "{t}"',
        f'description: "{d}"',
        f'publishDate: {today.isoformat()}',
        f'lang: {lang}',
        'draft: true',
        f'heroImage: /images/blog/{slug}.svg',
        f'cluster: {cluster}',
    ]
    if style_violations:
        # style_check() messages embed the offending phrase in literal quotes
        # (e.g. 'banned phrase: "d'un côté"'), which breaks this line's own
        # YAML double-quoted string if left unescaped, exactly like title/
        # description above. Unescaped, this doesn't fail loudly at draft
        # time, it silently produces invalid YAML that only breaks later, at
        # build time, for every article, not just this one (2026-08-03,
        # fr/quitting-nicotine-and-anxiety-what-is-normal-and-what-to-do).
        issues = '; '.join(style_violations).replace('"', '\\"')
        lines.append(f'style_check: "failed, {issues}"')
    lines.append('---')
    return '\n'.join(lines)


# -- per-language pipeline (runs in parallel) ---------------------------------------

def process_language(
    lang: str,
    client: anthropic.Anthropic,
    topic_title: str,
    shared_facts: str,
    lang_specific: dict[str, str],
    voice_guide_txt: str,
    article_slug: str,
    today: datetime.date,
    published_articles: list[dict],
    cluster_prior_articles: list[str],
    cluster: str,
) -> dict:
    lang_specific_facts = lang_specific.get(lang, '')

    print(f'[{lang}] writing...', flush=True)
    title, description, body = with_retries(
        write_article,
        client, topic_title, lang, shared_facts, lang_specific_facts,
        voice_guide_txt, published_articles, cluster_prior_articles,
    )

    # Auto-fix em-dashes (no judgment needed).
    body, dash_count = fix_em_dashes(body)
    if dash_count:
        print(f'[{lang}] auto-fixed {dash_count} em-dash(es).', flush=True)

    # Mechanical style check (banned phrases + word count), code only, no AI, no extra cost.
    violations = style_check(body, lang) + word_count_check(body)
    if violations:
        print(f'[{lang}] STYLE CHECK FAILED: {violations}', flush=True)
    else:
        print(f'[{lang}] style check passed.', flush=True)

    frontmatter  = build_frontmatter(title, description, today, lang, article_slug, cluster, violations or None)
    article_text = frontmatter + '\n\n' + body + '\n'

    out_dir = BLOG_DIR / lang
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{article_slug}.md'
    out_path.write_text(article_text, encoding='utf-8')
    print(f'[{lang}] saved: {out_path.relative_to(REPO_ROOT)}', flush=True)

    # Step 4: independent, search-backed fact + source audit.
    print(f'[{lang}] auditing facts and sources...', flush=True)
    research_for_audit = shared_facts
    if lang_specific_facts:
        research_for_audit += f'\n\n{lang_specific_facts}'

    audit_report, source_table = with_retries(audit_article, client, article_text, research_for_audit)

    audit_dir = AUDIT_DIR / article_slug
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_path = audit_dir / f'{lang}.md'
    audit_path.write_text(
        f'# Fact Audit: {article_slug} ({lang.upper()})\n'
        f'Generated: {today.isoformat()}\n\n'
        f'{audit_report}\n',
        encoding='utf-8',
    )
    print(f'[{lang}] audit saved: {audit_path.relative_to(REPO_ROOT)}', flush=True)

    return {
        'lang': lang,
        'out_path': out_path,
        'source_table': source_table,
    }


# -- main -----------------------------------------------------------------------------

def draft_one(
    client: anthropic.Anthropic,
    voice_guide_txt: str,
    today: datetime.date,
) -> str | None:
    """Draft the next topic needing work. Returns topic_id or None if nothing to do.

    Prefers resuming an 'in_progress' topic (one or more languages already
    written, audited, and committed by an earlier, later-interrupted run) over
    starting a new 'pending' one, so a topic left half-finished by a crash gets
    picked back up before anything else. See the 2026-09-14 incident: D-04 had
    en/es/de fully written and audited (paid for, real API cost) when the
    account ran out of balance mid-[ru]-audit; the topic was reset straight to
    'pending' and every already-finished language was thrown away with it,
    because nothing below language granularity was ever tracked or committed.
    completed_langs on the topic entry is that missing granularity.
    """
    topics = load_backlog()
    topic  = next((t for t in topics if t.get('status') == 'in_progress'), None)
    resuming = topic is not None
    if not topic:
        topic = next((t for t in topics if t.get('status') == 'pending'), None)
    if not topic:
        return None

    topic_id        = topic['id']
    topic_title     = topic['title_en']
    cluster         = topic['cluster']
    article_slug    = slugify(topic_title)
    completed_langs = list(topic.get('completed_langs', []))

    print(f'Topic  : {topic_id}, {topic_title}')
    print(f'Slug   : {article_slug}')
    print(f'Cluster: {cluster}')
    if resuming:
        print(f'Resuming: {completed_langs or "(none)"} already done and committed, '
              f'finishing {[l for l in LANGUAGES if l not in completed_langs]}')

    # Context for internal links + cluster dedup
    published_articles     = get_published_articles(topics)
    cluster_prior_articles = get_cluster_prior_articles(topics, cluster, topic_id)
    if cluster_prior_articles:
        print(f'Cluster prior articles: {cluster_prior_articles}')

    # SVG cover, deterministic, no API call. Only write it once, harmless either
    # way since generate_svg(topic_id, cluster) is pure and always regenerates
    # the identical file, but skipping avoids a needless disk write on resume.
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    svg_path = IMAGES_DIR / f'{article_slug}.svg'
    if not svg_path.exists():
        svg_path.write_text(generate_svg(topic_id, cluster), encoding='utf-8')
        print(f'SVG    : {svg_path.relative_to(REPO_ROOT)}')

    # 1. ONE shared research call (not per-language). Redone even on resume:
    # it is one cheap Haiku call, far less than the cost of a single write+audit,
    # so redoing it to keep this function simple (no need to persist and reload
    # research text across runs) is the right trade.
    print('\nResearching (shared, 1 call)...', flush=True)
    shared_facts, langs_for_local = research_shared(client, topic_title)
    print(f'Shared research done. Local research needed: {langs_for_local or ["none"]}', flush=True)

    # Deterministic Tier-3 source check, blocks before any article is written.
    blocked_found = check_blocked_sources(shared_facts)
    if blocked_found:
        print(
            f'WARNING: Tier-3 (blocked) sources detected in research: {blocked_found}\n'
            'These will NOT be passed to the writer. Stripping mentions from research text.',
            flush=True,
        )
        for pat in blocked_found:
            # Remove sentences containing the blocked source so the writer never sees them.
            sentences = shared_facts.split('. ')
            shared_facts = '. '.join(
                s for s in sentences if pat not in s.lower()
            )

    remaining_langs = [l for l in LANGUAGES if l not in completed_langs]

    # 2. Targeted local searches, only for languages that still need writing.
    # No point paying for local context on a language already fully done.
    lang_specific: dict[str, str] = {}
    for lang in langs_for_local:
        if lang not in remaining_langs:
            continue
        print(f'Researching local context [{lang}]...', flush=True)
        extra = research_lang_specific(client, topic_title, lang, shared_facts)
        if extra:
            lang_specific[lang] = extra
            print(f'Local context [{lang}] done.', flush=True)

    # Mark in_progress so concurrent runs skip this topic. If we're already
    # resuming an in_progress topic this is already set; don't touch it again.
    if not resuming:
        topic['status'] = 'in_progress'
        save_backlog(topics)

    # Reload the already-committed languages' results from disk rather than
    # redoing them. The audit .md file already contains the machine-readable
    # ===SOURCE_TABLE=== block written by process_language(); re-parsing it
    # with the same parser reconstructs exactly what steps 5-6 need, no new
    # file format required.
    lang_results: dict[str, dict] = {}
    for lang in completed_langs:
        out_path   = BLOG_DIR / lang / f'{article_slug}.md'
        audit_path = AUDIT_DIR / article_slug / f'{lang}.md'
        if out_path.exists() and audit_path.exists():
            lang_results[lang] = {
                'lang': lang,
                'out_path': out_path,
                'source_table': parse_source_table(audit_path.read_text(encoding='utf-8')),
            }
        else:
            # Backlog says this language is done but its files are missing
            # (shouldn't happen, defensive only): treat it as not done rather
            # than silently skipping it out of the final cross-language check.
            print(f'WARNING: [{lang}] marked completed but files missing, redoing it.', file=sys.stderr)
            remaining_langs.append(lang)

    # 3. Write + audit only the languages not already finished, in parallel.
    # Each one is committed and pushed the moment IT finishes (not batched
    # until every language is done): this is exactly the gap that lost D-04's
    # already-paid-for en/es/de work on 2026-09-14 when ru/fr failed mid-audit
    # and nothing below full-topic granularity was ever saved.
    with ThreadPoolExecutor(max_workers=len(remaining_langs) or 1) as executor:
        futures = {
            executor.submit(
                process_language,
                lang, client, topic_title, shared_facts, lang_specific,
                voice_guide_txt, article_slug, today, published_articles, cluster_prior_articles,
                cluster,
            ): lang
            for lang in remaining_langs
        }
        errors = []
        for future in as_completed(futures):
            lang = futures[future]
            try:
                lang_results[lang] = future.result()
            except Exception as exc:
                errors.append((lang, exc))
                continue

            # Commit this one language right now, from the main thread (as_completed
            # yields futures one at a time here, so this is never concurrent with
            # itself), so a sibling language failing after this point cannot take
            # this already-finished, already-paid-for one down with it.
            topics_now = load_backlog()
            t = next(t for t in topics_now if t['id'] == topic_id)
            t['completed_langs'] = sorted(set(t.get('completed_langs', [])) | {lang})
            save_backlog(topics_now)
            commit_and_push(
                [
                    f'src/content/blog/{lang}/{article_slug}.md',
                    f'docs/fact-audits/{article_slug}/{lang}.md',
                    'BLOG_TOPIC_BACKLOG.md',
                ],
                message=f'blog: draft {topic_id} [{lang}]',
            )

    if errors:
        for lang, exc in errors:
            print(f'ERROR [{lang}]: {exc}', file=sys.stderr)
        # Deliberately NOT resetting status to 'pending' here (that line used to
        # sit right here and is exactly what threw away D-04's en/es/de on
        # 2026-09-14). Status stays 'in_progress' with whatever completed_langs
        # was just committed above, so the next run resumes this same topic
        # instead of redoing already-finished, already-paid-for languages.
        raise RuntimeError(f'Failed to draft {topic_id}, {len(errors)} language(s) still failing')

    # 5-6. Cross-language consistency, self-correction, escalation.
    print('\nRunning cross-language consistency check and self-correction...', flush=True)
    report = run_source_verification_pipeline(client, article_slug, lang_results, today)
    write_source_verification_report(article_slug, report, today)

    # Mark drafted
    topics = load_backlog()
    topic  = next(t for t in topics if t['id'] == topic_id)
    topic['status'] = 'drafted'
    topic.setdefault('published', {})
    topic.pop('completed_langs', None)
    save_backlog(topics)

    # Commit and push this topic right now, not batched at the end of the run,
    # so a later topic in the same batch crashing does not lose this one too.
    paths = [f'src/content/blog/{lang}/{article_slug}.md' for lang in LANGUAGES]
    paths += [f'docs/fact-audits/{article_slug}/{lang}.md' for lang in LANGUAGES]
    paths += [
        f'docs/fact-audits/{article_slug}/_source_verification_report.md',
        f'public/images/blog/{article_slug}.svg',
        'BLOG_TOPIC_BACKLOG.md',
        'docs/fact-audits/_pilot_runs_log.json',
    ]
    commit_and_push(paths, message=f'blog: draft {topic_id}')

    print(f'Done   : {topic_id} drafted in {len(LANGUAGES)} languages.')
    return topic_id


def main() -> None:
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        print('ERROR: ANTHROPIC_API_KEY is not set.', file=sys.stderr)
        sys.exit(1)

    client          = anthropic.Anthropic(api_key=api_key)
    voice_guide_txt = VOICE_GUIDE.read_text(encoding='utf-8')
    today           = datetime.date.today()

    _configure_git_identity()

    drafted_ids: list[str] = []
    failed_ids: list[str] = []
    try:
        for i in range(BATCH_SIZE):
            print(f'\n-- Batch {i + 1}/{BATCH_SIZE} --------------------------------')
            try:
                topic_id = draft_one(client, voice_guide_txt, today)
            except RuntimeError as exc:
                # One topic failing (e.g. the audit never producing a parseable
                # source table after retries) must not cost the rest of the
                # batch: each topic already committed and pushed the moment it
                # finished, so there is nothing to lose by moving on. Losing
                # already-completed, already-paid-for topics to one later
                # failure is exactly what happened on 2026-07-27 (E-03, E-04
                # drafted fine, F-01 failed, and the old sys.exit(1) here threw
                # away the whole run before this per-topic commit existed).
                print(f'ERROR: {exc}', file=sys.stderr)
                failed_ids.append(str(exc))
                continue
            if topic_id is None:
                print('No pending topics remaining.')
                break
            drafted_ids.append(topic_id)

        if not drafted_ids and not failed_ids:
            print('Nothing drafted. Exiting.')
            sys.exit(0)

        gh_env = os.environ.get('GITHUB_ENV')
        if gh_env:
            # Slugs of only the topics that actually finished, so the workflow's
            # backstop commit step can stage exactly those files. Without this it
            # falls back to `git add`-ing the whole content tree, which sweeps up
            # partial/broken drafts left on disk by a topic that failed partway
            # (e.g. F-01's 30-word [de] fragment on 2026-08-03) even though that
            # topic's status was correctly reset to 'pending' in the backlog.
            topics_now     = load_backlog()
            drafted_slugs  = [
                slugify(t['title_en']) for t in topics_now if t['id'] in drafted_ids
            ]
            with open(gh_env, 'a', encoding='utf-8') as f:
                f.write(f'DRAFTED_IDS={",".join(drafted_ids)}\n')
                f.write(f'DRAFTED_SLUGS={",".join(drafted_slugs)}\n')

        print(f'\nTotal drafted: {len(drafted_ids)} topic(s): {", ".join(drafted_ids)}')
        if failed_ids:
            print(f'Failed    : {len(failed_ids)} topic(s):', file=sys.stderr)
            for msg in failed_ids:
                print(f'  - {msg}', file=sys.stderr)
            # Surface failure to CI (so it's still visible) only after every
            # already-successful topic this run is safely committed and pushed.
            sys.exit(1)
    finally:
        # Regenerate PIPELINE_STATUS.md from current backlog + logs, every run,
        # success or early exit alike, so the status file never goes stale.
        pipeline_status.write_pipeline_status()


if __name__ == '__main__':
    main()
