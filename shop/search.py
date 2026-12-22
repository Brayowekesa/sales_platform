"""Product search: finds what customers mean, not only what they type.

The same rules on PostgreSQL and SQLite. Every word must match a product (in any order), where a word matches
its plural or singular ("kettles"), a word written joined or apart ("t shirt", "tshirt", "smart phone"), or a
common other name for the same thing ("sneakers" = shoes). Words are looked for in the name, category,
description, and the sizes and colours on offer. Products on sale only, in-stock items first, then best match.

Nothing found? A misspelt word is replaced by the closest word used in the shop ("kettel" -> "kettle"), and
after that products matching only some of the words are shown, clearly labelled as close matches.

Searches with no real match are counted per day (search_misses), so the owner sees what people look for.
"""
import difflib
import re
from dataclasses import dataclass, field

from shop.categories import ON_SALE

MAX_WORDS = 8
# Words that say nothing about the product. Ignored, unless they are all the customer typed.
FILLER = frozenset('a an the and or for of in on with to my me i want need buy get cheap cheapest best good nice '
                   'price prices cost sale online shop kenya'.split())
SAME_THING = (
    ('phone', 'smartphone', 'cellphone', 'mobile'),
    ('tv', 'television'),
    ('fridge', 'refrigerator'),
    ('headphone', 'earphone', 'earbud', 'headset'),
    ('speaker', 'woofer', 'subwoofer'),
    ('shoe', 'sneaker', 'trainer', 'footwear'),
    ('tshirt', 'tee', 't shirt'),
    ('trouser', 'pant'),
    ('sweater', 'jumper', 'pullover'),
    ('sofa', 'couch'),
    ('torch', 'flashlight'),
    ('flask', 'thermos'),
    ('backpack', 'rucksack'),
    ('cooker', 'stove'),
)
SORTS = {'price_low': 'price ASC, ', 'price_high': 'price DESC, '}      # fixed SQL, chosen by key

# How well one word matches a product
IN_NAME, OTHER_NAME, INSIDE_NAME, IN_CATEGORY, IN_DETAILS = 8, 6, 4, 3, 1


@dataclass
class Found:
    total: int = 0
    rows: list = field(default_factory=list)
    corrected: str = ''       # what was searched instead of a misspelt query
    partial: bool = False     # only some of the words match
    page: int = 1
    finished: str = ''        # suggest(): the half-typed query with its last word finished


def words_of(text):
    return re.findall(r'[^\W_]+', re.sub("['’]", '', (text or '').lower()))       # men's = mens


def _singular(word):
    """The shortest form to look for: a match on its beginning finds the plural too."""
    if len(word) > 4 and word.endswith('ies'):
        return word[:-3]                                   # batteries, battery -> batter
    if len(word) > 4 and re.search(r'(?:s|x|z|ch|sh)es$', word):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith('ss') else word


def _query_words(query):
    text = re.sub(r'\b(?:t|tee)[\s-]?shirt', 'tshirt', (query or '').lower())
    words = list(dict.fromkeys(words_of(text)))[:MAX_WORDS]
    return [w for w in words if w not in FILLER] or words


def _other_names(word):
    for group in SAME_THING:
        if word in group:
            return [w for w in group if w != word]
    return []


def _squash(column):
    """SQL: the text in lower case with punctuation as spaces and a space in front, so '% word' means "a word starts with"."""
    sql = f"replace(replace(lower(COALESCE({column}, '')), '''', ''), '’', '')"
    for ch in '-/(),.:+"&#':
        sql = f"replace({sql}, '{ch}', ' ')"
    return f"(' ' || {sql})"


def _word_score(words, i):
    """(SQL, params): how well word i matches the product row, 0 when it doesn't."""
    word = _singular(words[i])
    joined = [words[i - 1] + word] if i else []
    joined += [words[i] + _singular(words[i + 1])] if i + 1 < len(words) else []
    joined = [j for j in joined if len(j) > 3]              # "smart phone" also finds "smartphone"
    cases, params = [], []

    def when(score, *tests):
        if tests:
            cases.append('WHEN ' + ' OR '.join(sql for sql, _ in tests) + f' THEN {score}')
            params.extend(p for _, p in tests)
    when(IN_NAME, ('s_name LIKE ?', f'% {word}%'), *[('s_name LIKE ?', f'% {j}%') for j in joined])
    when(OTHER_NAME, *[('s_name LIKE ?', f'% {w}%') for w in _other_names(word)])
    if len(word) > 3:
        when(INSIDE_NAME, ('s_name LIKE ?', f'%{word}%'), *([("replace(s_name, ' ', '') LIKE ?", f'%{word}%')] if len(word) > 4 else []))
    when(IN_CATEGORY, ('s_category LIKE ?', f'% {word}%'))
    when(IN_DETAILS, *[('s_details LIKE ?', f'% {w}%') for w in (word, *joined)],
         (f"EXISTS (SELECT 1 FROM product_variants v WHERE v.product_id = p.id AND v.is_active = 1 AND "
          f"({_squash('v.colour')} || {_squash('v.size')}) LIKE ?)", f'% {word}%'))
    return 'CASE ' + ' '.join(cases) + ' ELSE 0 END', params


def _run(conn, words, sort, limit, page, partial=False):
    scores = [_word_score(words, i) for i in range(len(words))]
    columns = ', '.join(f'{sql} AS s_{i}' for i, (sql, _) in enumerate(scores))
    params = [p for _, ps in scores for p in ps]
    every = [f's_{i}' for i in range(len(words))]
    if partial:           # a word in the name or category; short words and descriptions would match almost anything
        good = [f's_{i} >= {IN_CATEGORY}' for i, w in enumerate(words) if len(w) > 2]
        if not good:
            return Found()
        where = ' OR '.join(good)
        best = ' + '.join(f'(CASE WHEN {g} THEN 1 ELSE 0 END)' for g in good) + ' DESC, '
    else:
        where, best = ' AND '.join(f'{s} > 0' for s in every), ''
    # MATERIALIZED: tidy each product's text once, not again for every word
    ids = [r['id'] for r in conn.execute(f'''
        WITH p AS MATERIALIZED (SELECT id, name, price, stock, {_squash('name')} AS s_name, {_squash('category')} AS s_category,
                                       {_squash('description')} AS s_details FROM products WHERE {ON_SALE}),
             ranked AS MATERIALIZED (SELECT id, name, price, stock, {columns} FROM p)
        SELECT id FROM ranked WHERE {where}
        ORDER BY (CASE WHEN stock > 0 THEN 0 ELSE 1 END), {SORTS.get(sort, '')}{best}{' + '.join(every)} DESC, name, id''', params).fetchall()]
    if not ids:
        return Found()
    page = min(page, (len(ids) + limit - 1) // limit)       # past the end: the last page
    shown = ids[(page - 1) * limit:page * limit]
    rows = {r['id']: dict(r) for r in conn.execute(
        f"SELECT * FROM products WHERE id IN ({','.join('?' * len(shown))})", shown).fetchall()}
    return Found(len(ids), [rows[i] for i in shown if i in rows], partial=partial, page=page)


def _correct(conn, words):
    """The words with misspelt ones replaced by the closest word used in the shop."""
    names, known = {w for group in SAME_THING for w in group}, set()
    for r in conn.execute(f'SELECT name, category, description FROM products WHERE {ON_SALE}').fetchall():
        parts = words_of(r['name']) + words_of(r['category'])
        names.update(w for w in parts if len(w) > 3 and not w.isdigit())
        known.update(parts, words_of(r['description']), (a + b for a, b in zip(parts, parts[1:])))
    known |= names
    fixed = []
    for word in words:
        stem = _singular(word)
        if len(word) > 3 and not any(c.isdigit() for c in word) and not any(k.startswith(stem) for k in known):
            close = difflib.get_close_matches(word, sorted(names), n=1, cutoff=0.8 if len(word) < 6 else 0.75)
            word = close[0] if close else word
        fixed.append(word)
    return fixed


def find(conn, query, limit, page=1, sort='best'):
    """What to show for a search box query (see Found)."""
    words = _query_words(query)
    if not words:
        return Found()
    found = _run(conn, words, sort, limit, page)
    if found.total:
        return found
    fixed = _correct(conn, words)
    if fixed != words:
        found = _run(conn, fixed, sort, limit, page)
        if found.total:
            found.corrected = ' '.join(fixed)
            return found
    return _run(conn, fixed, sort, limit, page, partial=True) if len(words) > 1 else found


def suggest(conn, query, limit):
    """find() while the customer is still typing. The last word may be the start of another name for something the
    shop has: "ph" (phone) finds Smartphone, "sneak" (sneaker) finds Running Shoes."""
    words = _query_words(query)
    if not words:
        return Found()
    found = _run(conn, words, 'best', limit, 1)
    if found.total:
        return found
    for name in (w for group in SAME_THING for w in group):
        if name.startswith(words[-1]) and name != words[-1]:
            found = _run(conn, words[:-1] + [name], 'best', limit, 1)
            if found.total:
                found.finished = ' '.join(words[:-1] + [name])
                return found
    return find(conn, query, limit)


def matching_categories(names, query):
    """The categories whose name has a word starting with each word typed: "kitch" -> Home & Kitchen."""
    words = [_singular(w) for w in _query_words(query)]
    return [n for n in names if words and all(any(part.startswith(w) for part in words_of(n)) for w in words)]


def record_miss(conn, query, day):
    term = ' '.join(query.lower().split())[:60]
    if words_of(term):
        conn.execute('''INSERT INTO search_misses (term, day, searches) VALUES (?, ?, 1)
                        ON CONFLICT (term, day) DO UPDATE SET searches = search_misses.searches + 1''', (term, day))


def top_misses(conn, start_day, end_day, limit=15):
    return [dict(r) for r in conn.execute('''SELECT term, SUM(searches) AS searches FROM search_misses
                                             WHERE day >= ? AND day <= ? GROUP BY term
                                             ORDER BY SUM(searches) DESC, term LIMIT ?''',
                                          (start_day, end_day, limit)).fetchall()]
